from __future__ import annotations

import csv
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

from PySide6.QtCore import QThread, Signal, Qt, QUrl
from PySide6.QtGui import QColor, QIcon
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QLineEdit, QPushButton,
    QFileDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QProgressBar,
    QTextEdit, QMessageBox, QGroupBox, QCheckBox,
    QTableWidget, QTableWidgetItem, QHeaderView, QDialog,
    QDialogButtonBox, QComboBox, QListWidget, QListWidgetItem, QAbstractItemView,
    QRadioButton,
)

APP_VERSION = "0.11.0"
CHUNK_SIZE = 4 *  1024 * 1024
DATA_DIR = Path.home() / ".local" / "share" / "ultracopy"
DB_PATH = DATA_DIR / "history.sqlite3"

STAGING_PREFIX = ".ultracopy-staging-"
# 作成直後（ロック取得前）の一時領域を誤って消さないための猶予（秒）
STALE_STAGING_MIN_AGE = 60

_DIR_OPEN_FLAGS = (
    os.O_RDONLY | os.O_DIRECTORY
    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)


# fsync をこのエラーで拒否するファイルシステムでは、書き込み確定を保証できない。
# （データ自体は書き込まれているため、警告を出して処理は続ける）
FSYNC_UNSUPPORTED_ERRORS = {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}

# syncfs が書き込みエラーを正しく報告するのは Linux 5.8 以降。
SYNCFS_MIN_KERNEL = (5, 8)


def kernel_version() -> tuple[int, int]:
    """実行中の Linux カーネルの (メジャー, マイナー) を返す。"""
    try:
        parts = os.uname().release.split(".")
        return int(parts[0]), int("".join(c for c in parts[1] if c.isdigit()) or 0)
    except (ValueError, IndexError):
        return (0, 0)


def syncfs(fd: int) -> None:
    """fd があるファイルシステム全体の書き込みをディスクに確定させる。"""
    libc = ctypes.CDLL(None, use_errno=True)
    function = getattr(libc, "syncfs", None)
    if function is None:
        raise OSError(errno.ENOSYS, "syncfs を利用できません")
    function.argtypes = [ctypes.c_int]
    function.restype = ctypes.c_int
    ctypes.set_errno(0)
    if function(fd) != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number))


def syncfs_available() -> bool:
    if kernel_version() < SYNCFS_MIN_KERNEL:
        return False
    try:
        return getattr(ctypes.CDLL(None), "syncfs", None) is not None
    except OSError:
        return False


RESULT_SUCCESS = "成功"
RESULT_SKIPPED_EXISTING = "スキップ（同名あり）"
RESULT_MOVED = "移動"
RESULT_MOVED_PARTIAL = "移動（一部を元に残した）"
RESULT_NO_MATCH = "該当なし"

# 同名の項目があるときの扱い
CONFLICT_STOP = "stop"      # コピーせずにエラーとして止める（既定）
CONFLICT_RENAME = "rename"  # 「名前 (2)」のように番号を付けてコピーする
CONFLICT_SKIP = "skip"      # その項目はコピーしない
CONFLICT_OVERWRITE = "overwrite"  # 上書きする（ファイルは置き換え、フォルダーは統合して中の同名を上書き）


def numbered_name(name: str, number: int) -> str:
    """「写真.jpg」→「写真 (2).jpg」、「フォルダー」→「フォルダー (2)」。

    先頭の「.」（隠しファイル）は拡張子として扱わない。
    """
    prefix, rest = (".", name[1:]) if name.startswith(".") else ("", name)
    stem, dot, extension = rest.rpartition(".")
    if not dot or not stem or not extension:
        return f"{name} ({number})"
    return f"{prefix}{stem} ({number}).{extension}"


# ファイルの種類で絞り込むときの、種類ごとの拡張子
FILE_TYPE_GROUPS = {
    "写真": ("jpg", "jpeg", "png", "gif", "heic", "heif", "webp", "bmp",
             "tif", "tiff", "avif", "dng", "cr2", "cr3", "nef", "arw", "orf", "rw2", "raf"),
    "動画": ("mp4", "mov", "mkv", "avi", "webm", "m4v", "mts", "m2ts", "3gp",
             "wmv", "mpg", "mpeg", "flv"),
    "音楽": ("mp3", "flac", "wav", "ogg", "oga", "m4a", "aac", "opus", "wma",
             "aiff", "aif", "alac"),
    "文書": ("pdf", "doc", "docx", "odt", "xls", "xlsx", "ods", "ppt", "pptx",
             "odp", "txt", "md", "rtf", "csv"),
}

LAYOUT_KEEP = "keep"  # 元のフォルダー構成を保つ
LAYOUT_FLAT = "flat"  # 1つのフォルダーにまとめる


def parse_extensions(text: str) -> set[str]:
    """「zip, .ISO  tar.gz」→ {"zip", "iso", "tar.gz"}"""
    result = set()
    for part in text.replace("、", ",").replace(";", ",").replace(" ", ",").split(","):
        part = part.strip().lstrip("*").lstrip(".").lower()
        if part:
            result.add(part)
    return result


class FileFilter:
    """拡張子でファイルを選ぶ（大文字・小文字は区別しない）。"""

    def __init__(self, extensions, label: str = ""):
        self.extensions = {e.lower().lstrip(".") for e in extensions if e}
        self.label = label

    def matches(self, name: str) -> bool:
        lower = name.lower()
        # 「tar.gz」のように点を含む拡張子にも対応する
        return any(lower.endswith("." + ext) and len(lower) > len(ext) + 1
                   for ext in self.extensions)

    def describe(self) -> str:
        shown = " ".join(f".{e}" for e in sorted(self.extensions)[:12])
        more = f" ほか{len(self.extensions) - 12}種類" if len(self.extensions) > 12 else ""
        return f"{self.label}（{shown}{more}）" if self.label else f"{shown}{more}"


class NoMatch(Exception):
    """絞り込みの対象になるファイルが1つもない。"""


class SkipItem(Exception):
    """同名の項目があるため、この項目をコピーしない。"""
RESULT_SUCCESS_WITH_SKIPS = "成功（スキップあり）"
# 完了メッセージに並べる件数の上限（履歴には SKIP_HISTORY_LIMIT 件まで記録）
SKIP_MESSAGE_LIMIT = 10
SKIP_HISTORY_LIMIT = 1000


def special_file_kind(mode: int) -> str:
    """コピーしない特殊ファイルの種類を、利用者向けの言葉で返す。"""
    if stat.S_ISFIFO(mode):
        return "名前付きパイプ（FIFO）"
    if stat.S_ISSOCK(mode):
        return "ソケット"
    if stat.S_ISCHR(mode):
        return "キャラクターデバイス"
    if stat.S_ISBLK(mode):
        return "ブロックデバイス"
    return "不明な種類"


def format_skipped(skipped: list[tuple[str, str]], limit: int) -> str:
    """スキップした項目の一覧を文字列にする。limit を超えた分は件数だけ示す。"""
    lines = [f"・{kind}: {path}" for path, kind in skipped[:limit]]
    if len(skipped) > limit:
        lines.append(f"・ほか {len(skipped) - limit:,} 件")
    return "\n".join(lines)


def walk_directories(parent_fd: int, name: str, visit, leave=None,
                      prepare=None, ignore_errors: bool = False) -> None:
    """parent_fd 内のフォルダー name 以下を、再帰を使わずにたどる。

    - visit(fd): フォルダーを開いた直後に呼ばれ、たどる子フォルダー名のリストを返す
    - leave(fd, parent_fd, name): 中身をすべてたどった後に呼ばれる（深い階層から順）
    - prepare(parent_fd, name): フォルダーを開く前に呼ばれる
    - ignore_errors: 開けない子フォルダーを飛ばす（容量の見積もりなど）

    同時に開いているフォルダーは最大2個で、階層の深さに関係しない。
    親に戻るときは「..」で戻り、元の親と同じフォルダーであることを確かめる。
    パスの長さの上限（4096 バイト）にも影響されない。
    """
    if prepare:
        prepare(parent_fd, name)
    fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
    stack = []
    try:
        st = os.fstat(fd)
        stack.append([name, (st.st_dev, st.st_ino), list(visit(fd)), 0])
        while stack:
            frame = stack[-1]
            if frame[3] < len(frame[2]):
                child = frame[2][frame[3]]
                frame[3] += 1
                try:
                    if prepare:
                        prepare(fd, child)
                    child_fd = os.open(child, _DIR_OPEN_FLAGS, dir_fd=fd)
                except OSError:
                    if ignore_errors:
                        continue
                    raise
                os.close(fd)
                fd = child_fd
                st = os.fstat(fd)
                stack.append([child, (st.st_dev, st.st_ino), list(visit(fd)), 0])
                continue

            stack.pop()
            up = None
            if stack:
                up = os.open("..", _DIR_OPEN_FLAGS, dir_fd=fd)
                up_stat = os.fstat(up)
                if (up_stat.st_dev, up_stat.st_ino) != stack[-1][1]:
                    os.close(up)
                    raise OSError(
                        errno.ESTALE,
                        "たどっている途中でフォルダーが別の場所へ移動されました",
                        frame[0],
                    )
            try:
                if leave:
                    leave(fd, up if up is not None else parent_fd, frame[0])
            finally:
                os.close(fd)
                fd = up
    finally:
        if fd is not None:
            os.close(fd)


def remove_tree_at(parent_fd: int, name: str) -> None:
    """parent_fd 内の name を、シンボリックリンクを辿らずに削除する。

    shutil.rmtree(dir_fd=...) は Python 3.11 以降でしか使えないため自前で実装する。
    読み取り専用（0555 や 0000）のフォルダーも、所有者として書き込み権限を
    付け直してから中身を削除する。階層がどれだけ深くても動作する。
    """
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return

    def prepare(pfd, child):
        child_stat = os.stat(child, dir_fd=pfd, follow_symlinks=False)
        if not stat.S_ISDIR(child_stat.st_mode):
            raise OSError(errno.ENOTDIR, "削除中にフォルダーが置き換えられました", child)
        mode = stat.S_IMODE(child_stat.st_mode)
        if mode & 0o700 != 0o700:
            os.chmod(child, mode | 0o700, dir_fd=pfd)

    def visit(fd):
        directories = []
        with os.scandir(fd) as it:
            entries = list(it)
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                directories.append(entry.name)
            else:
                os.unlink(entry.name, dir_fd=fd)
        return directories

    def leave(fd, pfd, child):
        os.rmdir(child, dir_fd=pfd)

    walk_directories(parent_fd, name, visit, leave, prepare)


_IGNORED_XATTR_ERRORS = (errno.EPERM, errno.ENOTSUP, errno.ENODATA, errno.EINVAL)


class AnchoredPath(type(Path())):
    """フォルダーの FD に固定されたコピー元のパス。

    表示・比較（str() や ==）では元のパスと同じに振る舞うが、OS の関数に
    渡されるときは /proc/self/fd/<フォルダーのFD>/<名前> になる。
    このためパスの途中のフォルダーが差し替えられても、最初に開いた
    フォルダーの中だけを参照する（openat 相当）。名前自体の差し替えは、
    呼び出し側の O_NOFOLLOW や follow_symlinks=False で防ぐ。
    """

    @classmethod
    def at(cls, display_path, dir_fd: int) -> "AnchoredPath":
        anchored = cls(display_path)
        anchored._anchor_fd = dir_fd
        return anchored

    def __fspath__(self):
        anchor_fd = getattr(self, "_anchor_fd", None)
        if anchor_fd is None:
            # 派生パス（親・子）は固定されていないため、OS に渡してはならない。
            raise RuntimeError(f"FDに固定されていないコピー元パスです: {self}")
        return f"/proc/self/fd/{anchor_fd}/{self.name}"


class DirectoryMetadata:
    """コピー元フォルダーの属性（日時・拡張属性・権限）を FD から読み取った控え。"""

    def __init__(self, dir_fd: int):
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise IOError("コピー元フォルダーではありません")
        self.atime_ns = st.st_atime_ns
        self.mtime_ns = st.st_mtime_ns
        self.mode = stat.S_IMODE(st.st_mode)
        self.xattrs = []
        try:
            names = os.listxattr(dir_fd)
        except OSError as exc:
            if exc.errno not in (errno.ENOTSUP, errno.ENODATA, errno.EINVAL):
                raise
            names = []
        for name in names:
            try:
                self.xattrs.append((name, os.getxattr(dir_fd, name)))
            except OSError as exc:
                if exc.errno not in _IGNORED_XATTR_ERRORS:
                    raise

    def apply_to_fd(self, dst_fd: int) -> None:
        """shutil.copystat と同じ順序（日時→拡張属性→権限）で適用する。"""
        os.utime(dst_fd, ns=(self.atime_ns, self.mtime_ns))
        for name, value in self.xattrs:
            try:
                os.setxattr(dst_fd, name, value)
            except OSError as exc:
                if exc.errno not in _IGNORED_XATTR_ERRORS:
                    raise
        os.chmod(dst_fd, self.mode)


def find_stale_staging(destination_parent: Path) -> list[tuple[str, int]]:
    """異常終了で残った一時コピー領域を探す。

    使用中の一時領域はコピー処理がロック（flock）を保持しているため対象外。
    自分が所有するものだけを返す。戻り値は (名前, 合計バイト数) のリスト。
    """
    found = []
    now = time.time()
    try:
        parent_fd = os.open(destination_parent, _DIR_OPEN_FLAGS)
    except OSError:
        return found
    try:
        with os.scandir(parent_fd) as it:
            names = [
                e.name for e in it
                if e.name.startswith(STAGING_PREFIX)
                and e.is_dir(follow_symlinks=False)
            ]
        for name in names:
            try:
                st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError:
                continue
            if st.st_uid != os.getuid():
                continue
            if now - st.st_mtime < STALE_STAGING_MIN_AGE:
                continue
            if not _staging_is_unlocked(parent_fd, name):
                continue
            found.append((name, _tree_size_at(parent_fd, name)))
    finally:
        os.close(parent_fd)
    return found


def _staging_is_unlocked(parent_fd: int, name: str) -> bool:
    try:
        fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
    except OSError:
        # 0000 などで開けない場合は、ロックされていない（使用中ではない）。
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError:
        return True
    finally:
        os.close(fd)  # ロックも同時に解放される
    return True


def _tree_size_at(parent_fd: int, name: str) -> int:
    total = 0

    def visit(fd):
        nonlocal total
        directories = []
        with os.scandir(fd) as it:
            entries = list(it)
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    directories.append(entry.name)
                else:
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
        return directories

    try:
        walk_directories(parent_fd, name, visit, ignore_errors=True)
    except OSError:
        pass
    return total


def remove_stale_staging(destination_parent: Path, names: list[str]) -> list[str]:
    """find_stale_staging で見つけた一時領域を削除する。失敗したものの説明を返す。"""
    errors = []
    parent_fd = os.open(destination_parent, _DIR_OPEN_FLAGS)
    try:
        for name in names:
            if not name.startswith(STAGING_PREFIX) or "/" in name:
                continue
            # 削除直前にも、使用中でないことを確認する。
            if not _staging_is_unlocked(parent_fd, name):
                errors.append(f"{name}: 使用中のため削除しません")
                continue
            try:
                remove_tree_at(parent_fd, name)
            except OSError as exc:
                errors.append(f"{name}: {exc}")
    finally:
        os.close(parent_fd)
    return errors


def init_history_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS copy_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                source TEXT NOT NULL,
                destination TEXT NOT NULL,
                result TEXT NOT NULL,
                bytes_copied INTEGER NOT NULL,
                elapsed_seconds REAL NOT NULL,
                verification TEXT NOT NULL,
                details TEXT NOT NULL
            )
        """)
        # 救出モードで読めなかったファイル（あとで再挑戦するため）
        db.execute("""
            CREATE TABLE IF NOT EXISTS unreadable_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                history_id INTEGER NOT NULL,
                source TEXT NOT NULL,
                dest_parent TEXT NOT NULL,
                resolved INTEGER NOT NULL DEFAULT 0
            )
        """)


def record_history(source: Path, destination: Path, result: str,
                   bytes_copied: int, elapsed: float,
                   verification: str, details: str, unreadable=None):
    """履歴を1件書く。unreadable: [(コピー元のファイル, 本来のコピー先フォルダー), ...]"""
    try:
        init_history_db()
        with sqlite3.connect(DB_PATH) as db:
            cursor = db.execute(
                """INSERT INTO copy_history
                   (started_at, source, destination, result, bytes_copied,
                    elapsed_seconds, verification, details)
                   VALUES (datetime('now','localtime'),?,?,?,?,?,?,?)""",
                (str(source), str(destination), result, bytes_copied,
                 elapsed, verification, details),
            )
            history_id = cursor.lastrowid
            if unreadable:
                db.executemany(
                    "INSERT INTO unreadable_files (history_id, source, dest_parent) VALUES (?,?,?)",
                    [(history_id, str(src), str(parent)) for src, parent in unreadable])
            return history_id
    except Exception:
        # History failure must not turn a successful copy into a failed copy.
        return None


def load_unreadable(history_id=None) -> list[tuple]:
    """まだ再挑戦で救えていない「読めなかったファイル」: [(id, history_id, source, dest_parent), ...]"""
    if not DB_PATH.exists():
        return []
    try:
        init_history_db()
        with sqlite3.connect(DB_PATH) as db:
            sql = "SELECT id, history_id, source, dest_parent FROM unreadable_files WHERE resolved = 0"
            args = ()
            if history_id is not None:
                sql += " AND history_id = ?"
                args = (history_id,)
            return db.execute(sql + " ORDER BY id", args).fetchall()
    except sqlite3.Error:
        return []


def mark_unreadable_resolved(row_ids) -> None:
    try:
        with sqlite3.connect(DB_PATH) as db:
            db.executemany("UPDATE unreadable_files SET resolved = 1 WHERE id = ?",
                           [(i,) for i in row_ids])
    except sqlite3.Error:
        pass


def scan_source(source: Path) -> tuple[int, int]:
    """Count regular files and bytes without following symbolic links."""
    count, total, _ = scan_source_detail(source)
    return count, total


class ScanStopped(Exception):
    """容量の見積もりを途中でやめた。"""


def scan_source_detail(source: Path, matches=None, should_stop=None) -> tuple[int, int, int]:
    """(ファイル数, 合計サイズ, 必要な容量の下限) を返す。

    should_stop: 呼ぶと True を返すとき、ScanStopped を送って途中でやめる。

    必要な容量の下限は、実際に使われているブロック（穴の部分は数えない）の合計で、
    ハードリンクされたファイルは1回だけ数える。
    """
    count = total = allocated = 0
    seen = set()

    def add(st):
        nonlocal count, total, allocated
        count += 1
        total += st.st_size
        key = (st.st_dev, st.st_ino)
        if st.st_nlink > 1:
            if key in seen:
                return
            seen.add(key)
        allocated += min(st.st_blocks * 512, st.st_size)

    try:
        st = os.stat(source, follow_symlinks=False)
    except OSError:
        return 0, 0, 0
    if stat.S_ISLNK(st.st_mode):
        return 0, 0, 0
    if stat.S_ISREG(st.st_mode):
        if matches is None or matches(source.name):
            add(st)
        return count, total, allocated
    def visit(fd):
        if should_stop is not None and should_stop():
            raise ScanStopped()
        directories = []
        with os.scandir(fd) as it:
            entries = list(it)
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    directories.append(entry.name)
                elif entry.is_file(follow_symlinks=False):
                    if matches is None or matches(entry.name):
                        add(entry.stat(follow_symlinks=False))
            except OSError:
                continue
        return directories

    # 再帰を使わず、パスの長さにも影響されない方法でたどる。
    try:
        parent_fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return count, total, allocated
    try:
        walk_directories(parent_fd, source.name, visit, ignore_errors=True)
    except OSError:
        pass
    finally:
        os.close(parent_fd)
    return count, total, allocated


def describe_size_for_compare(path: Path, matches=None) -> str:
    """同名スキップのときに並べて見せる「大きさ」の説明。"""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return "不明"
    if stat.S_ISLNK(st.st_mode):
        return "シンボリックリンク"
    count, total, _ = scan_source_detail(path, matches)
    if stat.S_ISDIR(st.st_mode):
        return f"{count:,} 件・{total:,} バイト"
    return f"{total:,} バイト"


# 読み取りの失敗（ディスクの劣化・取り出しなど）を表す errno
READ_FAILURE_ERRNOS = {errno.EIO, getattr(errno, "ENOMEDIUM", 123)}


def read_failure_errno(exc):
    """例外（とその原因）が読み書きの失敗なら errno を返す。"""
    seen = 0
    while exc is not None and seen < 5:
        if isinstance(exc, OSError) and exc.errno in READ_FAILURE_ERRNOS:
            return exc.errno
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return None


def read_failure_advice(code) -> str:
    if code == getattr(errno, "ENOMEDIUM", 123):
        return ("\n\n【考えられる原因】ディスク（CD/DVD など）が取り出されたか、"
                "ドライブが読み取れない状態です。入れ直してから、もう一度お試しください。")
    return ("\n\n【考えられる原因】コピー元のディスク（CD/DVD・USBメモリなど）が"
            "劣化しているか、汚れや傷で読み取れない部分があるかもしれません。\n"
            "・ディスクの汚れを拭く、別のドライブやUSB差込口で試す、と読めることがあります。\n"
            "・UltraCopy の「救出モード」をオンにすると、読めないファイルだけ飛ばして、"
            "読める分をコピーできます。\n"
            "・ddrescue などの専用の道具で、読める所だけ取り出す方法があります"
            "（Ubuntu では「sudo apt install gddrescue」で入ります）。\n"
            "・まれに、コピー先のディスクの故障でも同じエラーになります。")


def source_is_read_only(path: Path) -> bool:
    """コピー元が書き込めない場所（CD/DVD、読み取り専用でつないだディスクなど）にあるか。"""
    try:
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
    except (OSError, AttributeError):
        return False


CONFLICT_LABELS = {CONFLICT_OVERWRITE: "上書き", CONFLICT_RENAME: "名前を変えてコピー",
                   CONFLICT_SKIP: "コピーしない"}


def describe_item_for_conflict(path: Path) -> str:
    """同名の確認で見せる「種類・大きさ・更新日時」。"""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return "不明"
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
    if stat.S_ISDIR(st.st_mode):
        count, total, _ = scan_source_detail(path)
        return f"フォルダー（{count:,} 件・{total:,} バイト）、更新 {when}"
    if stat.S_ISLNK(st.st_mode):
        return f"シンボリックリンク、更新 {when}"
    return f"{st.st_size:,} バイト、更新 {when}"


def settings_path() -> Path:
    return DATA_DIR / "settings.json"


def load_settings_file() -> dict:
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings_file(data: dict) -> None:
    """設定を保存する（書きかけで壊れないよう、別名に書いてから置き換える）。"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = settings_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, settings_path())
    except OSError:
        pass


def check_free_space(destination_parent: Path, required: int) -> None:
    """コピー先の空き容量が明らかに足りない場合は、コピー前にエラーにする。"""
    try:
        vfs = os.statvfs(destination_parent)
    except OSError:
        return
    available = vfs.f_bavail * vfs.f_frsize
    if required > available:
        raise OSError(
            errno.ENOSPC,
            "コピー先の空き容量が足りません"
            f"（必要: {format_bytes(required)} 以上 / 空き: {format_bytes(available)}）",
            str(destination_parent),
        )


def format_bytes(value: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:,.1f} {unit}"
        value /= 1024


def sha256_file(path: Path, checkpoint) -> str:
    digest = hashlib.sha256()
    # シンボリックリンクを辿らず、FIFO などでも待ち続けない開き方をする。
    fd = os.open(
        path,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
    )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise IOError(f"通常ファイルではないためハッシュを計算できません: {path}")
        os.set_blocking(fd, True)
        stream = os.fdopen(fd, "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise
    with stream:
        while True:
            checkpoint()
            block = stream.read(CHUNK_SIZE)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


# コピー先を読み直したときの方法
READ_DIRECT = "direct"            # O_DIRECT：キャッシュを通さずストレージから読んだ
READ_CACHE_DROPPED = "dropped"    # キャッシュを捨てたことを確認してから読んだ
READ_CACHE_POSSIBLE = "cache"     # キャッシュから読んだ可能性を否定できない

VERIFIED_FROM_STORAGE = "SHA-256検証済み"
VERIFIED_MAYBE_CACHE = "SHA-256検証済み（一部キャッシュ経由の可能性あり）"

_OWNER_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def open_own_file_readonly(path, extra_flags: int = 0) -> int:
    """自分が作ったコピー先ファイルを読み取り用に開く。

    コピー元の権限によっては、所有者に読み取り権限がない（例: 0204）。
    その場合は一時的に所有者の読み取り権限を付けて開き、すぐ元に戻す。
    （権限の確認は開く時点だけなので、開いた後は元の権限でも読める）
    非公開のステージング領域内のファイルにだけ使うこと。
    """
    try:
        fd = os.open(path, _OWNER_READ_FLAGS | extra_flags)
    except PermissionError:
        st = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise
        mode = stat.S_IMODE(st.st_mode)
        os.chmod(path, mode | stat.S_IRUSR)
        try:
            fd = os.open(path, _OWNER_READ_FLAGS | extra_flags)
        finally:
            os.chmod(path, mode)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise IOError(f"通常ファイルではありません: {path}")
        os.set_blocking(fd, True)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _resident_pages(fd: int, size: int):
    """ファイルのうちページキャッシュに残っているページ数を返す（不明なら None）。"""
    if size == 0:
        return 0
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mmap.restype = ctypes.c_void_p
        libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, ctypes.c_long]
        libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
        page = os.sysconf("SC_PAGE_SIZE")
        window = 1024 * 1024 * 1024  # 1 GiB ずつ調べる
        map_failed = ctypes.c_void_p(-1).value
        resident = 0
        offset = 0
        while offset < size:
            length = min(window, size - offset)
            addr = libc.mmap(None, length, 0x1, 0x01, fd, offset)  # PROT_READ, MAP_SHARED
            if addr in (None, map_failed):
                return None
            try:
                vec = (ctypes.c_ubyte * ((length + page - 1) // page))()
                if libc.mincore(addr, length, vec) != 0:
                    return None
                resident += sum(b & 1 for b in vec)
            finally:
                libc.munmap(addr, length)
            offset += length
        return resident
    except (OSError, AttributeError, ValueError):
        return None


_direct_buffers = threading.local()


def _direct_io_buffer():
    """O_DIRECT 用のページ境界に揃ったバッファ（スレッドごとに1つを使い回す）。"""
    buffer = getattr(_direct_buffers, "buffer", None)
    if buffer is None:
        import mmap
        buffer = mmap.mmap(-1, CHUNK_SIZE)
        _direct_buffers.buffer = buffer
    return buffer


def sha256_file_from_storage(path, checkpoint) -> tuple[str, str]:
    """コピー先をページキャッシュではなくストレージから読み直してハッシュを計算する。

    1. O_DIRECT で読む（キャッシュを通らない）
    2. O_DIRECT 非対応なら、キャッシュを捨て（posix_fadvise DONTNEED）、
       mincore で本当に捨てられたことを確かめてから読む
    3. 確かめられなければ READ_CACHE_POSSIBLE として報告する
    戻り値は (ハッシュ値, 読み方)。
    （O_DIRECT の読み込みは、未書き込みのデータを先にディスクへ書き出してから読む。
      2 の方法では、捨てられるのは書き込み済みのキャッシュだけなので、先に
      fdatasync でこのファイルのデータを書き出す）
    """
    digest = hashlib.sha256()

    fd = None
    try:
        fd = open_own_file_readonly(path, getattr(os, "O_DIRECT", 0))
    except OSError as exc:
        if exc.errno != errno.EINVAL or not hasattr(os, "O_DIRECT"):
            raise

    if fd is not None:
        buffer = _direct_io_buffer()
        try:
            size = os.fstat(fd).st_size
            done = 0
            first = True
            # ファイルサイズ分を読んだら終わる（末尾の確認のためだけに
            # もう一度ディスクを読むと、小さいファイルでは時間が倍になる）。
            while done < size:
                checkpoint()
                try:
                    count = os.readv(fd, [buffer])
                except OSError as exc:
                    if first and exc.errno == errno.EINVAL:
                        break  # このファイルシステムは O_DIRECT 読み込み非対応
                    raise
                first = False
                if count == 0:
                    break  # 想定より短い（ステージング内のファイルでは通常起きない）
                digest.update(memoryview(buffer)[:count])
                done += count
            else:
                return digest.hexdigest(), READ_DIRECT
            if not first:
                return digest.hexdigest(), READ_DIRECT
        finally:
            os.close(fd)
        digest = hashlib.sha256()

    fd = open_own_file_readonly(path)
    try:
        size = os.fstat(fd).st_size
        try:
            os.fdatasync(fd)
        except OSError as exc:
            if exc.errno not in FSYNC_UNSUPPORTED_ERRORS:
                raise
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass
        method = (
            READ_CACHE_DROPPED if _resident_pages(fd, size) == 0
            else READ_CACHE_POSSIBLE
        )
        while True:
            checkpoint()
            block = os.read(fd, CHUNK_SIZE)
            if not block:
                break
            digest.update(block)
        return digest.hexdigest(), method
    finally:
        os.close(fd)


def publish_without_overwrite(
    staged: Path,
    target: Path,
    staged_dir_fd: int,
    target_dir_fd: int,
    on_fallback=None,
) -> tuple[int, int]:
    """Publish relative to pinned directory FDs without replacing a target."""
    # 公開関数内でも、指定された親ディレクトリと保持FDの同一性を確認する。
    current_parent_stat = target.parent.stat()
    target_fd_stat = os.fstat(target_dir_fd)

    if not stat.S_ISDIR(current_parent_stat.st_mode):
        raise NotADirectoryError(
            errno.ENOTDIR,
            "コピー先の親パスがディレクトリではありません",
            str(target.parent),
        )

    if (
        current_parent_stat.st_dev != target_fd_stat.st_dev
        or current_parent_stat.st_ino != target_fd_stat.st_ino
    ):
        # 親ディレクトリ削除によってステージング領域も消失した場合は、
        # 置換エラーではなく、ステージング領域の消失として通知する。
        os.stat(
            staged.name,
            dir_fd=staged_dir_fd,
            follow_symlinks=False,
        )
        raise RuntimeError(
            "コピー先ディレクトリが公開処理中に置き換えられました"
        )

    staged_stat = os.stat(
        staged.name,
        dir_fd=staged_dir_fd,
        follow_symlinks=False,
    )

    staged_name = os.fsencode(staged.name)
    target_name = os.fsencode(target.name)
    identity = (staged_stat.st_dev, staged_stat.st_ino)

    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)

    # 1. glibc の renameat2 関数（glibc 2.28 以降）
    if renameat2 is not None:
        renameat2.argtypes = [
            ctypes.c_int, ctypes.c_char_p,
            ctypes.c_int, ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int

        ctypes.set_errno(0)
        result = renameat2(
            staged_dir_fd, staged_name,
            target_dir_fd, target_name,
            RENAME_NOREPLACE,
        )
        if result == 0:
            return identity
        error_number = ctypes.get_errno()
        if error_number == errno.EINVAL:
            # ファイルシステムが RENAME_NOREPLACE に対応していない。
            # システムコールでも結果は同じなので、代わりの方法へ進む。
            return _publish_fallback(
                staged, target, staged_dir_fd, target_dir_fd,
                staged_stat, on_fallback,
                "このファイルシステムは上書き防止付きの移動に対応していません",
            )
        if error_number != errno.ENOSYS:
            raise OSError(error_number, os.strerror(error_number), str(target))

    # 2. glibc に関数がない（古い glibc）か ENOSYS の場合は、システムコールを直接呼ぶ。
    #    番号は CPU の種類ごとに異なるため、確実に分かるものだけを使う。
    number = renameat2_syscall_number(
        os.uname().machine, ctypes.sizeof(ctypes.c_void_p) * 8
    )
    syscall = getattr(libc, "syscall", None)
    if number is not None and syscall is not None:
        syscall.restype = ctypes.c_long
        ctypes.set_errno(0)
        result = syscall(
            ctypes.c_long(number),
            ctypes.c_int(staged_dir_fd),
            ctypes.c_char_p(staged_name),
            ctypes.c_int(target_dir_fd),
            ctypes.c_char_p(target_name),
            ctypes.c_uint(RENAME_NOREPLACE),
        )
        if result == 0:
            return identity
        error_number = ctypes.get_errno()
        if error_number not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(error_number, os.strerror(error_number), str(target))
        reason = (
            "このファイルシステムは上書き防止付きの移動に対応していません"
            if error_number == errno.EINVAL
            else "カーネルが上書き防止付きの移動（renameat2）に対応していません"
        )
    else:
        reason = "上書き防止付きの移動（renameat2）を呼び出せない環境です"

    return _publish_fallback(
        staged, target, staged_dir_fd, target_dir_fd,
        staged_stat, on_fallback, reason,
    )


RENAME_NOREPLACE = 1

# renameat2 のシステムコール番号（Linux の各 CPU 向けの値）。
# 64ビットの CPU でも、32ビット版の Python からは 32ビットの番号を使う必要がある。
_RENAMEAT2_SYSCALL_NUMBERS = {
    ("x86_64", 64): 316,
    ("x86_64", 32): 353,     # 64ビットカーネル上の 32ビット x86
    ("i386", 32): 353,
    ("i686", 32): 353,
    ("aarch64", 64): 276,
    ("arm64", 64): 276,
    ("aarch64", 32): 382,    # 64ビットカーネル上の 32ビット ARM
    ("armv7l", 32): 382,
    ("armv6l", 32): 382,
    ("riscv64", 64): 276,
    ("loongarch64", 64): 276,
    ("ppc64le", 64): 357,
    ("ppc64", 64): 357,
    ("s390x", 64): 347,
}


def renameat2_syscall_number(machine: str, pointer_bits: int):
    """renameat2 のシステムコール番号を返す。分からない環境では None。

    誤った番号を呼ぶと別のシステムコールが実行されてしまうため、
    確実に分かっている組み合わせ以外は使わない。
    """
    return _RENAMEAT2_SYSCALL_NUMBERS.get((machine, pointer_bits))


_LINK_UNSUPPORTED_ERRORS = {
    errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.EXDEV,
}


def _publish_fallback(staged, target, staged_dir_fd, target_dir_fd,
                      staged_stat, on_fallback, reason):
    """RENAME_NOREPLACE が使えない場合の、上書きしない公開方法。

    ファイル・シンボリックリンク: ハードリンクを作ってから一時側を消す
      （作成先に同名があれば link が EEXIST で失敗するため上書きしない）。
      ハードリンクを作れない場合は、名前の予約による方法を使う。
    フォルダー: 名前の予約による方法を使う。
    """
    identity = (staged_stat.st_dev, staged_stat.st_ino)

    if not stat.S_ISDIR(staged_stat.st_mode):
        try:
            os.link(
                staged.name, target.name,
                src_dir_fd=staged_dir_fd, dst_dir_fd=target_dir_fd,
                follow_symlinks=False,
            )
        except OSError as exc:
            if exc.errno not in _LINK_UNSUPPORTED_ERRORS:
                raise
        else:
            if on_fallback:
                on_fallback(f"{reason}。ハードリンク方式で公開しました: {target}")
            try:
                os.unlink(staged.name, dir_fd=staged_dir_fd)
            except OSError:
                pass  # 一時側に残った名前は、一時コピー領域の清掃で削除される
            return identity

    _publish_by_reservation(staged, target, staged_dir_fd, target_dir_fd,
                            stat.S_ISDIR(staged_stat.st_mode))
    if on_fallback:
        on_fallback(f"{reason}。名前を予約する方式で公開しました: {target}")
    return identity


def _publish_by_reservation(staged, target, staged_dir_fd, target_dir_fd,
                            is_dir: bool) -> None:
    """名前を予約してから置き換える、上書きしない公開方法。

    1. 公開先に空のフォルダー（または空のファイル）を排他的に作る。
       同名の項目が既にあれば、ここで失敗する（上書きしない）。
    2. 予約した項目がそのままであることを確かめてから、rename で置き換える。
       フォルダーの場合、予約に他の何かが入れられていれば rename 自体が
       失敗する（空でないフォルダーは置き換えられない）。
    """
    if is_dir:
        os.mkdir(target.name, 0o700, dir_fd=target_dir_fd)
    else:
        fd = os.open(
            target.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=target_dir_fd,
        )
        os.close(fd)
    reserved = os.stat(target.name, dir_fd=target_dir_fd, follow_symlinks=False)
    reserved_id = (reserved.st_dev, reserved.st_ino)

    try:
        current = os.stat(target.name, dir_fd=target_dir_fd, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != reserved_id or (
            not is_dir and current.st_size != 0
        ):
            raise FileExistsError(
                errno.EEXIST, "公開先の予約が他の処理に置き換えられました", str(target)
            )
        os.rename(
            staged.name, target.name,
            src_dir_fd=staged_dir_fd, dst_dir_fd=target_dir_fd,
        )
    except BaseException:
        # 予約がまだ自分のものなら取り消す。
        try:
            current = os.stat(target.name, dir_fd=target_dir_fd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) == reserved_id:
                if is_dir:
                    os.rmdir(target.name, dir_fd=target_dir_fd)
                else:
                    os.unlink(target.name, dir_fd=target_dir_fd)
        except OSError:
            pass
        raise


class CopyWorker(QThread):
    progress = Signal(object, object, float, str)
    log = Signal(str)
    completed = Signal(str)
    failed = Signal(str)

    def __init__(self, source: Path, destination_parent: Path, verify: bool,
                 conflict: str = CONFLICT_STOP, move: bool = False,
                 file_filter: "FileFilter | None" = None,
                 layout: str = LAYOUT_KEEP, remove_empty_dirs: bool = False,
                 writable_from_readonly: bool = False, rescue: bool = False):
        super().__init__()
        self.source = source
        # 救出モード: 読み取りエラー（EIO）のファイルを飛ばして、読める分だけコピーする。
        # 移動では使わない（読めなかったファイルを元から消さないことを単純に保つため）。
        self.rescue = rescue and not move
        self.unreadable_items: list[tuple[str, str]] = []
        # 書き込めない場所（CD/DVD など）からのコピーでは、コピー先の
        # ファイル・フォルダーに所有者の書き込み権限を付ける（鍵付きにしない）
        self.writable_from_readonly = writable_from_readonly
        self.add_owner_write = False
        self.destination_parent = destination_parent
        self.verify = verify
        # 同名の項目があるときの扱い（CONFLICT_STOP / RENAME / SKIP）
        self.conflict = conflict
        # 移動モード: コピー・検証・書き込み確定が成功した項目だけ、元を削除する
        self.move = move
        # 結果（待ち行列の集計用）: "success" / "skipped" / "canceled" / "error"
        self.outcome = None
        self.result_message = ""
        self.target = None
        # 移動モード用: コピー元の (dev, ino) → 検証が終わった時点の状態
        self._move_records = {}
        self._source_root_id = None
        self.move_deleted = 0
        self.move_kept: list[str] = []
        self.move_kept_dirs = 0
        # ファイルの種類で絞り込む（None なら全部）
        self.file_filter = file_filter
        # 絞り込むとき、1つのフォルダーにまとめるか（LAYOUT_FLAT）、構成を保つか
        self.layout = layout
        # 移動で空になったサブフォルダーを削除するか（絞り込むときだけ）
        self.remove_empty_dirs = remove_empty_dirs
        self.copied_files = 0          # コピーした通常ファイルの数
        self.removed_empty_dirs = 0    # 削除した空のサブフォルダーの数
        self.no_match = False
        self.skip_sizes = None         # 同名スキップ: (既存の大きさ, コピー元の大きさ)
        self._overwrite = False        # 同名の項目を上書き（統合）する
        self.overwritten = 0           # 上書きしたファイルの数
        self.merge_renamed = 0         # 統合で、種類が違うため名前を変えた数
        self._flat_names = []          # まとめるとき: (一時領域での名前, 元の名前)
        self.flat_renamed = 0          # まとめるとき: 名前を変えて公開した数
        self._cancel = False
        self._paused = False
        self.total_bytes = 0
        self.done_bytes = 0
        self.started_at = 0.0
        self._verification_result = "未実施"
        self._history_written = False
        # ハードリンク: (dev, ino) → (ステージング内の相対位置, 表示用パス)
        self._hardlink_map = {}
        # コピー先フォルダーの (dev, ino) → コピー元フォルダーの属性の控え
        self._dir_metadata = {}
        self._root_dst_id = None
        self._staging_dir_fd = None
        self._tree_root_name = None
        self._tree_names = None
        # コピーしなかった特殊ファイルの (表示用パス, 種類) の一覧
        self.skipped_items: list[tuple[str, str]] = []
        # ディスクへの書き込み確定（fsync）の状況
        self.fsync_count = 0
        self.syncfs_count = 0
        self.durability_degraded = False
        # True: ファイル・フォルダーごとの fsync をやめ、公開前に syncfs で一括確定する
        self.batch_sync = False
        # 検証でコピー先を読み直した方法ごとの件数
        self.read_methods: dict[str, int] = {}
        self._copy_buffer = None
        self._use_cfr = True
        # copy_file_range が使えないと分かったか（EXDEV なら以降のファイルでも使わない）
        self._cfr_unavailable = False
        self._cfr_fallback_logged = False
        self._last_progress_at = 0.0
        self._cache_warning_shown = False
        self.current_stage = "コピー準備"
        self.current_item = str(source)

    def cancel(self):
        self._cancel = True
        self._paused = False

    def pause(self):
        self._paused = True

    def resume(self):
        self._paused = False

    def _checkpoint(self):
        while self._paused and not self._cancel:
            time.sleep(0.1)
        if self._cancel:
            raise InterruptedError("ユーザーによって中止されました。")

    PROGRESS_INTERVAL = 0.1  # 進捗表示の更新間隔（秒）

    def _emit_progress(self, current: Path):
        # 高速なSSDでは数千回/秒になるため、画面の更新は間隔を空ける。
        now = time.monotonic()
        if now - self._last_progress_at < self.PROGRESS_INTERVAL:
            return
        self._last_progress_at = now
        elapsed = max(now - self.started_at, 0.001)
        self.progress.emit(self.done_bytes, self.total_bytes,
                           self.done_bytes / elapsed, str(current))

    def _open_source_stream(self, src_path: Path):
        """Open the originally identified regular file without following symlinks."""
        flags = os.O_RDONLY
        flags |= getattr(os, "O_CLOEXEC", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        # 通常ファイルが FIFO に差し替えられても、開く時点で待ち続けないようにする。
        flags |= getattr(os, "O_NONBLOCK", 0)

        source_fd = os.open(src_path, flags)
        try:
            opened_stat = os.fstat(source_fd)

            if not stat.S_ISREG(opened_stat.st_mode):
                raise IOError(f"コピー元が通常ファイルではありません: {src_path}")
            os.set_blocking(source_fd, True)

            expected = getattr(self, "_expected_source_identity", None)
            actual = (opened_stat.st_dev, opened_stat.st_ino)

            if expected is not None and actual != expected:
                raise IOError(
                    f"コピー開始前にコピー元ファイルが置き換えられました: {src_path}"
                )

            stream = os.fdopen(source_fd, "rb", buffering=0)
            source_fd = -1
            return stream
        finally:
            if source_fd >= 0:
                os.close(source_fd)

    def _check_source_identity(self, src_path: Path):
        """Reject a source path that no longer identifies the original file."""
        try:
            current_stat = os.stat(src_path, follow_symlinks=False)
        except OSError as exc:
            raise IOError(
                f"コピー元ファイルを確認できません: {src_path}"
            ) from exc

        expected = getattr(self, "_expected_source_identity", None)
        actual = (current_stat.st_dev, current_stat.st_ino)

        if (
            not stat.S_ISREG(current_stat.st_mode)
            or expected is None
            or actual != expected
        ):
            raise IOError(
                f"処理中にコピー元ファイルが置き換えられました: {src_path}"
            )

    @staticmethod
    def _create_destination_stream(dst_path: Path):
        """非公開のステージング領域内に、新しいファイルを排他的に作成する。"""
        flags = (
            os.O_WRONLY | os.O_CREAT | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(dst_path, flags, 0o600)
        return os.fdopen(fd, "wb", buffering=0)

    def _copy_stream(self, src_path: Path, dst_path: Path):
        """ファイルの中身をコピーする。

        - 穴（スパース領域）は書かずに飛ばし、コピー先でも穴のまま残す
          （仮想マシンのディスクイメージなどが実サイズまで膨らまないように）
        - データ部分は copy_file_range を優先し、使えなければ read/write に切り替える
        """
        self.current_stage = "データ転送"
        self.current_item = str(src_path)
        with self._open_source_stream(src_path) as src, self._create_destination_stream(dst_path) as dst:
            src_fd, dst_fd = src.fileno(), dst.fileno()
            self._use_cfr = hasattr(os, "copy_file_range") and not self._cfr_unavailable
            position = 0
            for start, length in self._data_segments(src_fd):
                if start > position:
                    # 穴の部分は書かない（進捗だけ進める）
                    self.done_bytes += start - position
                    self._emit_progress(src_path)
                os.lseek(src_fd, start, os.SEEK_SET)
                os.lseek(dst_fd, start, os.SEEK_SET)
                position = start + self._copy_range(
                    src_path, src_fd, dst_fd, length
                )
            # 末尾が穴の場合や、穴だけのファイルは、長さだけ合わせる
            size = os.fstat(src_fd).st_size
            if size > position:
                os.ftruncate(dst_fd, size)
                self.done_bytes += size - position
                self._emit_progress(src_path)
            dst.flush()
            # ディスクへの書き込み確定（fsync）は、日時・権限の設定後に
            # _fsync_file でまとめて行う（属性も含めて確定させるため）。

    @staticmethod
    def _data_segments(fd: int):
        """ファイルのデータ部分を (開始位置, 長さ) で順に返す。長さ None は末尾まで。

        SEEK_DATA/SEEK_HOLE に対応していないファイルシステムでは、
        ファイル全体を1つのデータ部分として扱う。
        """
        seek_data = getattr(os, "SEEK_DATA", None)
        seek_hole = getattr(os, "SEEK_HOLE", None)
        if seek_data is None or seek_hole is None:
            yield 0, None
            return
        offset = 0
        while True:
            try:
                data = os.lseek(fd, offset, seek_data)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    return  # これ以降はデータなし（末尾まで穴）
                if offset == 0 and exc.errno in (errno.EINVAL, errno.EOPNOTSUPP):
                    yield 0, None
                    return
                raise
            hole = os.lseek(fd, data, seek_hole)
            if hole <= data:
                return
            yield data, hole - data
            offset = hole

    def _copy_range(self, src_path: Path, src_fd: int, dst_fd: int, length):
        """現在位置から length バイト（None なら末尾まで）コピーし、コピーした量を返す。"""
        copied_total = 0
        while length is None or copied_total < length:
            self._checkpoint()
            want = CHUNK_SIZE if length is None else min(CHUNK_SIZE, length - copied_total)
            if self._use_cfr:
                try:
                    copied = os.copy_file_range(src_fd, dst_fd, want)
                except OSError as exc:
                    fallback_errors = {
                        errno.EXDEV, errno.EINVAL, errno.ENOSYS,
                        errno.EOPNOTSUPP, errno.EPERM, errno.ENOTSUP,
                    }
                    if exc.errno not in fallback_errors:
                        raise
                    if exc.errno == errno.EXDEV:
                        # 別のディスクどうし: 以降のファイルでも試さない
                        self._cfr_unavailable = True
                    if not self._cfr_fallback_logged:
                        # 1回のコピー（コピー元とコピー先の組み合わせ）につき1回だけ知らせる
                        self._cfr_fallback_logged = True
                        reason = ("コピー元とコピー先が別のディスクのため"
                                  if exc.errno == errno.EXDEV else f"{exc}")
                        self.log.emit(
                            f"お知らせ: 高速コピー（copy_file_range）が使えないため、"
                            f"通常の読み書きでコピーします（{reason}）。安全性は変わりません。"
                        )
                    self._use_cfr = False
                    continue
                if copied == 0:
                    break  # 末尾に達した（コピー中に短くなった場合を含む）
                copied_total += copied
                self.done_bytes += copied
                self._emit_progress(src_path)
                continue

            # 通常コピー：読み込み用のバッファを使い回す
            buffer = self._buffer()
            count = os.readv(src_fd, [memoryview(buffer)[:want]])
            if count == 0:
                break
            view = memoryview(buffer)[:count]
            while view:
                self._checkpoint()
                written = os.write(dst_fd, view)
                if written <= 0:
                    raise OSError("コピー先への書き込みが進みません。")
                self.done_bytes += written
                view = view[written:]
            copied_total += count
            self._emit_progress(src_path)
        return copied_total

    def _buffer(self) -> bytearray:
        if self._copy_buffer is None:
            self._copy_buffer = bytearray(CHUNK_SIZE)
        return self._copy_buffer

    def _copy_file(self, src: Path, dst: Path) -> bool:
        """1つのファイルをコピーする。救出モードで読めずに飛ばしたときは False を返す。"""
        if not self.rescue:
            self._copy_file_inner(src, dst)
            return True
        done_before = self.done_bytes
        try:
            self._copy_file_inner(src, dst)
            return True
        except OSError as exc:
            if read_failure_errno(exc) != errno.EIO:
                raise
            code = exc.errno if isinstance(exc, OSError) and exc.errno else errno.EIO
        # 途中まで書いたコピー先は消す（一時領域の中なので、ほかに影響しない）
        try:
            os.unlink(dst)
        except FileNotFoundError:
            pass
        try:
            size = os.stat(src, follow_symlinks=False).st_size
        except OSError:
            size = 0
        self.done_bytes = max(self.done_bytes, done_before + size)
        self.unreadable_items.append((str(src), f"読み取りエラー（Errno {code}）"))
        self.log.emit(f"救出モード: 読めないため飛ばしました: {src}")
        self._emit_progress(src)
        return False

    def _copy_file_inner(self, src: Path, dst: Path):
        self.current_stage = "ファイル処理"
        self.current_item = str(src)
        self._checkpoint()

        if src.is_symlink():
            os.symlink(os.readlink(src), dst)
            self._record_for_move(src)
            self.log.emit(f"シンボリックリンクを複製（リンク先は追跡しません）: {src}")
            return

        # シンボリックリンクを辿らずに識別情報を取得する。
        source_stat = os.stat(src, follow_symlinks=False)
        if not stat.S_ISREG(source_stat.st_mode):
            raise IOError(f"コピー元が通常ファイルではありません: {src}")
        self._expected_source_identity = (
            source_stat.st_dev,
            source_stat.st_ino,
        )
        hardlink_key = (source_stat.st_dev, source_stat.st_ino)

        # 同じinodeをすでにコピーしている場合は、そのコピー先へリンクする。
        first_parent_fd = None
        if source_stat.st_nlink > 1 and hardlink_key in self._hardlink_map:
            parts, first_display = self._hardlink_map[hardlink_key]
            first_parent_fd = self._open_staged_parent(parts)
            first_destination = AnchoredPath.at(first_display, first_parent_fd)
        try:
            if first_parent_fd is not None:
                self.current_stage = "ハードリンク処理"
                self.current_item = str(src)
                self._checkpoint()

                self._check_source_identity(src)

                if self.verify:
                    self.current_stage = "SHA-256検証"

                    self._check_source_identity(src)
                    source_hash_before = sha256_file(
                        src, self._checkpoint
                    )
                    self._check_source_identity(src)

                    destination_hash = self._hash_destination(
                        first_destination
                    )

                    self._check_source_identity(src)
                    source_hash_after = sha256_file(
                        src, self._checkpoint
                    )
                    self._check_source_identity(src)

                    if not (
                        source_hash_before
                        == destination_hash
                        == source_hash_after
                    ):
                        raise IOError(
                            f"ハードリンク元のSHA-256検証不一致: {src}"
                        )

                    self.log.emit(
                        f"ハードリンク元のSHA-256検証 OK: {src.name}"
                    )

                self.current_stage = "ハードリンク作成"
                self.current_item = str(src)
                self._checkpoint()
                self._check_source_identity(src)
                try:
                    os.link(first_destination, dst)
                    self._record_for_move(src)
                    self.copied_files += 1
                    self.done_bytes += source_stat.st_size
                    self._emit_progress(src)
                    self.log.emit(
                        f"ハードリンクを再現: {src} → {first_destination}"
                    )
                    return
                except OSError as exc:
                    fallback_errors = {
                        errno.EPERM,
                        errno.EOPNOTSUPP,
                        errno.ENOTSUP,
                        errno.EXDEV,
                        errno.EMLINK,
                    }
                    if exc.errno not in fallback_errors:
                        raise
                    self.log.emit(
                        f"ハードリンク非対応のため通常コピーに切替: {src} ({exc})"
                    )
        finally:
            if first_parent_fd is not None:
                os.close(first_parent_fd)

        # ステージング領域は自分専用の非公開フォルダーなので、ファイルごとの
        # 一時ファイルは作らず、最終的な名前で直接作成する。
        # これにより、検証したファイルそのものが公開され、日時・権限も保たれる。
        # 途中で失敗した場合は、ステージング領域ごと削除される。
        self._copy_stream(src, dst)

        self.current_stage = "属性コピー"
        self.current_item = str(src)
        self._check_source_identity(src)
        shutil.copystat(src, dst, follow_symlinks=False)
        self._check_source_identity(src)
        if self.add_owner_write:
            self._add_owner_write(dst)

        # 中身と日時・権限をまとめてディスクに確定させる。
        self.current_stage = "書き込み確定"
        self._fsync_file(dst)

        if self.verify:
            self.current_stage = "SHA-256検証"
            self.current_item = str(src)
            self._checkpoint()
            self._check_source_identity(src)
            source_hash_before = sha256_file(
                src, self._checkpoint
            )
            self._check_source_identity(src)

            # コピー先はキャッシュではなくストレージから読み直す。
            destination_hash = self._hash_destination(dst)

            self._check_source_identity(src)
            source_hash_after = sha256_file(
                src, self._checkpoint
            )
            self._check_source_identity(src)

            if not (
                source_hash_before
                == destination_hash
                == source_hash_after
            ):
                raise IOError(f"SHA-256検証不一致: {src}")

            self.log.emit(
                f"SHA-256検証 OK: {src.name} "
                f"({source_hash_before[:16]}…)"
            )

        self._check_source_identity(src)
        # 移動モード用に、検証が終わった時点の状態を控える。
        self._record_for_move(src)
        self.copied_files += 1

        # 最初のコピーが正常に完了した後で対応関係を記録する。
        if source_stat.st_nlink > 1:
            self._hardlink_map[hardlink_key] = (self._staged_parts(dst.name), str(dst))

    def _copy_tree(self, src: AnchoredPath, dst: Path):
        """コピー元をフォルダーの FD を基準にたどってコピーする。

        - 再帰を使わない（Python の再帰の上限に関係なく、何階層でもたどれる）
        - 開いているフォルダーは、コピー元・コピー先とも常に現在の1つだけ
          （開けるファイル数の上限に関係しない）。親へは「..」で戻り、
          元の親と同じフォルダーであることを確かめる
        - コピー先もフォルダーの FD を基準に作る（パスの長さの上限 4096 バイトに
          関係しない）
        - src は親フォルダーの FD に固定された AnchoredPath。パスの途中の
          フォルダーが差し替えられても、コピー元のツリーの外は読まない
        """
        self.current_stage = "フォルダー処理"
        self.current_item = str(src)
        self._checkpoint()

        src_stat = os.stat(src, follow_symlinks=False)
        if stat.S_ISLNK(src_stat.st_mode):
            os.symlink(os.readlink(src), dst)
            self._record_for_move(src)
            return
        if stat.S_ISREG(src_stat.st_mode):
            self._copy_file(src, dst)
            return
        if not stat.S_ISDIR(src_stat.st_mode):
            raise IOError(f"未対応の種類のファイルです: {src}")
        self._source_root_id = (src_stat.st_dev, src_stat.st_ino)

        # 表示用のパス。フォルダーに入るたびに名前を足し、出るたびに戻す
        # （毎回組み立て直すと、深い階層で時間が階層数の2乗に比例して増えるため）。
        src_display = str(src)
        dst_display = str(dst)
        display_lengths = []
        src_fd = dst_fd = None
        try:
            src_fd = self._open_source_dir(src, src_stat)
            # 作成時は所有者のみ読み書き可能にしておく。本来の権限は、
            # すべての中身をコピーし終えてから _apply_directory_metadata で設定する。
            # （途中で読み取り専用にすると、失敗時の清掃や公開ができなくなるため）
            os.mkdir(dst, 0o700)
            dst_fd = os.open(dst, _DIR_OPEN_FLAGS)
            self._tree_root_name = dst.name
            self._tree_names = names = []   # ルートからの相対位置（フォルダー名の並び）
            stack = [self._new_frame(src_fd, dst_fd)]

            while True:
                frame = stack[-1]
                if frame["index"] < len(frame["entries"]):
                    name, kind = frame["entries"][frame["index"]]
                    frame["index"] += 1
                    self._checkpoint()
                    child_src = AnchoredPath.at(f"{src_display}/{name}", src_fd)
                    child_dst = AnchoredPath.at(f"{dst_display}/{name}", dst_fd)

                    if self.file_filter is not None and kind != "dir":
                        # 絞り込むときは、選んだ種類の通常ファイルだけを対象にする。
                        # それ以外（対象外のファイル・リンク・特殊ファイル）は黙って除く。
                        if kind != "file" or not self.file_filter.matches(name):
                            continue
                    if kind in ("link", "file"):
                        self._copy_file(child_src, child_dst)
                        continue
                    if kind != "dir":
                        self.skipped_items.append((str(child_src), kind))
                        self.log.emit(f"未対応の特殊ファイルをスキップ（{kind}）: {child_src}")
                        continue

                    # 子フォルダーへ進む
                    self.current_stage = "フォルダー処理"
                    self.current_item = str(child_src)
                    child_stat = os.stat(child_src, follow_symlinks=False)
                    if not stat.S_ISDIR(child_stat.st_mode):
                        # 一覧を取得した後に種類が変わった
                        if stat.S_ISLNK(child_stat.st_mode) or stat.S_ISREG(child_stat.st_mode):
                            self._copy_file(child_src, child_dst)
                            continue
                        raise IOError(f"未対応の種類のファイルです: {child_src}")
                    child_src_fd = self._open_source_dir(child_src, child_stat)
                    try:
                        os.mkdir(name, 0o700, dir_fd=dst_fd)
                        child_dst_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=dst_fd)
                    except BaseException:
                        os.close(child_src_fd)
                        raise
                    os.close(src_fd)
                    os.close(dst_fd)
                    src_fd, dst_fd = child_src_fd, child_dst_fd
                    names.append(name)
                    display_lengths.append((len(src_display), len(dst_display)))
                    src_display = f"{src_display}/{name}"
                    dst_display = f"{dst_display}/{name}"
                    stack.append(self._new_frame(src_fd, dst_fd))
                    continue

                # このフォルダーの中身をすべてコピーし終えた
                metadata = DirectoryMetadata(src_fd)
                if self.add_owner_write:
                    metadata.mode |= stat.S_IWUSR
                self._dir_metadata[frame["dst_id"]] = metadata
                stack.pop()
                if not stack:
                    self._root_dst_id = frame["dst_id"]
                    break
                parent_src = self._open_parent(src_fd, stack[-1]["src_id"], "コピー元")
                try:
                    parent_dst = self._open_parent(dst_fd, stack[-1]["dst_id"], "コピー先")
                except BaseException:
                    os.close(parent_src)
                    raise
                os.close(src_fd)
                os.close(dst_fd)
                src_fd, dst_fd = parent_src, parent_dst
                names.pop()
                src_length, dst_length = display_lengths.pop()
                src_display = src_display[:src_length]
                dst_display = dst_display[:dst_length]
        finally:
            if src_fd is not None:
                os.close(src_fd)
            if dst_fd is not None:
                os.close(dst_fd)
            self._tree_names = None

    # ---- ファイルの種類で絞り込むとき -----------------------------------

    def _copy_flat(self, src: AnchoredPath, flat_dir: Path) -> None:
        """フォルダー src の中から選んだ種類のファイルを探し、flat_dir に集める。

        フォルダーのたどり方は _copy_tree と同じ（再帰なし・FD 基準・
        同時に開くフォルダーは一定数）。集めた先での名前が重なる場合は、
        一時領域の中で「名前 (2)」のように変えておき、公開するときに
        コピー先の名前と照らし合わせて決め直す。
        """
        self.current_stage = "ファイルを探してコピー"
        os.mkdir(flat_dir, 0o700)
        flat_fd = os.open(flat_dir, _DIR_OPEN_FLAGS)
        used = set()
        src_fd = None
        self._tree_root_name = flat_dir.name
        self._tree_names = []  # ハードリンクの記録用（集めた先は1階層）
        try:
            root_stat = os.stat(src, follow_symlinks=False)
            self._source_root_id = (root_stat.st_dev, root_stat.st_ino)
            src_fd = self._open_source_dir(src, root_stat)
            src_display = str(src)
            display_lengths = []
            st = os.fstat(src_fd)
            stack = [{"src_id": (st.st_dev, st.st_ino),
                      "entries": self._list_source(src_fd), "index": 0}]
            while True:
                frame = stack[-1]
                if frame["index"] < len(frame["entries"]):
                    name, kind = frame["entries"][frame["index"]]
                    frame["index"] += 1
                    self._checkpoint()
                    child_src = AnchoredPath.at(f"{src_display}/{name}", src_fd)
                    if kind == "file":
                        if not self.file_filter.matches(name):
                            continue
                        staged_name = name
                        number = 2
                        while staged_name in used:
                            staged_name = numbered_name(name, number)
                            number += 1
                        used.add(staged_name)
                        self._flat_names.append((staged_name, name))
                        child_dst = AnchoredPath.at(f"{flat_dir}/{staged_name}", flat_fd)
                        if not self._copy_file(child_src, child_dst):
                            self._flat_names.pop()
                        continue
                    if kind != "dir":
                        continue
                    child_stat = os.stat(child_src, follow_symlinks=False)
                    if not stat.S_ISDIR(child_stat.st_mode):
                        continue
                    child_fd = self._open_source_dir(child_src, child_stat)
                    os.close(src_fd)
                    src_fd = child_fd
                    self._tree_names = []
                    display_lengths.append(len(src_display))
                    src_display = f"{src_display}/{name}"
                    st = os.fstat(src_fd)
                    stack.append({"src_id": (st.st_dev, st.st_ino),
                                  "entries": self._list_source(src_fd), "index": 0})
                    continue
                stack.pop()
                if not stack:
                    break
                parent = self._open_parent(src_fd, stack[-1]["src_id"], "コピー元")
                os.close(src_fd)
                src_fd = parent
                src_display = src_display[:display_lengths.pop()]
        finally:
            if src_fd is not None:
                os.close(src_fd)
            os.close(flat_fd)
            self._tree_names = None

    def _prune_empty_staged_dirs(self, staged_root: Path) -> None:
        """構成を保って絞り込んだとき、対象のファイルがなく空になったフォルダーを除く。"""
        root_id = self._root_dst_id

        def visit(fd):
            with os.scandir(fd) as it:
                return [e.name for e in it if e.is_dir(follow_symlinks=False)]

        def leave(fd, parent_fd, name):
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) == root_id:
                return
            with os.scandir(fd) as it:
                empty = next(it, None) is None
            if empty:
                os.rmdir(name, dir_fd=parent_fd)

        walk_directories(self._staging_dir_fd, staged_root.name, visit, leave)

    def _publish_flat(self, flat_dir: Path, flat_fd: int, target_dir_fd: int) -> None:
        """集めたファイルを1つずつ、上書きせずにコピー先へ公開する。

        コピー先に同じ名前があれば「名前 (2)」「名前 (3)」… の空いている名前にする。
        公開は RENAME_NOREPLACE（またはそれと同じく上書きしない方法）で行うので、
        名前を確かめてから公開するまでの間に同名の項目ができても上書きしない。
        """
        self.current_stage = "公開"
        for staged_name, original in self._flat_names:
            self._checkpoint()
            candidate, number = original, 2
            while True:
                try:
                    publish_without_overwrite(
                        flat_dir / staged_name,
                        self.destination_parent / candidate,
                        flat_fd, target_dir_fd, self.log.emit,
                    )
                    break
                except FileExistsError:
                    candidate = numbered_name(original, number)
                    number += 1
                    if number > 10000:
                        raise
            if candidate != original:
                self.flat_renamed += 1
                self.log.emit(f"同じ名前があるため、名前を変えました: {original} → {candidate}")

    # ---- 上書き・統合 ----------------------------------------------------

    def _publish_overwrite(self, staged_target, target, staged_dir_fd, target_dir_fd, root_dir_fd):
        """同名の項目を上書きして公開する。

        ファイルどうしは rename で置き換える（途中の状態が見えない、一瞬の置き換え）。
        フォルダーどうしは統合する: ないものは上書きせずに置き、同名のファイルは置き換える。
        種類が違う（ファイルとフォルダー）ときは上書きできないので、名前を変えて置く。
        """
        self.current_stage = "公開（上書き）"
        name = target.name
        src_is_dir = root_dir_fd is not None
        try:
            existing = os.stat(name, dir_fd=target_dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and src_is_dir and stat.S_ISDIR(existing.st_mode):
            dst_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=target_dir_fd)
            try:
                self._merge_tree(root_dir_fd, dst_fd, target)
            finally:
                os.close(dst_fd)
            self.log.emit(f"フォルダーを統合しました（上書きしたファイル {self.overwritten:,} 件）: {target}")
            return
        if existing is not None and not src_is_dir and not stat.S_ISDIR(existing.st_mode):
            os.rename(staged_target.name, name, src_dir_fd=staged_dir_fd, dst_dir_fd=target_dir_fd)
            self.overwritten += 1
            self.log.emit(f"上書きしました: {target}")
            return
        if existing is not None:
            target = self._free_target_name(lambda n: self._exists_at(target_dir_fd, n))
            self.log.emit(f"ファイルとフォルダーで種類が違うため上書きできません。"
                          f"名前を変えてコピーします: {target.name}")
            self.target = target
        publish_without_overwrite(staged_target, target, staged_dir_fd, target_dir_fd, self.log.emit)
        if src_is_dir:
            root_metadata = self._root_directory_metadata(staged_target)
            if root_metadata is not None:
                root_metadata.apply_to_fd(root_dir_fd)

    def _merge_tree(self, src_root_fd: int, dst_root_fd: int, dst_root: Path) -> None:
        """一時領域のフォルダー（src）の中身を、既存のフォルダー（dst）へ統合する。

        深い階層でもファイル記述子を使いすぎないよう、フォルダーは1つずつ開いて閉じる。
        """
        pending = [()]
        while pending:
            parts = pending.pop()
            src_fd = self._open_relative(src_root_fd, parts)
            try:
                dst_fd = self._open_relative(dst_root_fd, parts)
            except OSError:
                os.close(src_fd)
                raise
            dst_dir = dst_root.joinpath(*parts)
            try:
                for name in sorted(os.listdir(src_fd)):
                    self._checkpoint()
                    self.current_item = str(dst_dir / name)
                    s = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                    try:
                        d = os.stat(name, dir_fd=dst_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        d = None
                    if d is None:
                        publish_without_overwrite(Path(name), dst_dir / name, src_fd, dst_fd, self.log.emit)
                    elif stat.S_ISDIR(s.st_mode) and stat.S_ISDIR(d.st_mode):
                        pending.append(parts + (name,))
                    elif not stat.S_ISDIR(s.st_mode) and not stat.S_ISDIR(d.st_mode):
                        os.rename(name, name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
                        self.overwritten += 1
                    else:
                        for number in range(2, 10000):
                            new_name = numbered_name(name, number)
                            if not self._exists_at(dst_fd, new_name):
                                break
                        os.rename(name, new_name, src_dir_fd=src_fd, dst_dir_fd=src_fd)
                        publish_without_overwrite(Path(new_name), dst_dir / new_name,
                                                  src_fd, dst_fd, self.log.emit)
                        self.merge_renamed += 1
                        self.log.emit(f"種類が違うため名前を変えて置きました: {dst_dir / new_name}")
                self._fsync(dst_fd, str(dst_dir))
            finally:
                os.close(src_fd)
                os.close(dst_fd)

    @staticmethod
    def _open_relative(root_fd: int, parts) -> int:
        """root_fd から parts を1段ずつ（シンボリックリンクを辿らずに）開く。"""
        fd = os.dup(root_fd)
        try:
            for part in parts:
                child = os.open(part, _DIR_OPEN_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    # ---- 同名の項目があるとき ------------------------------------------

    def _free_target_name(self, exists) -> Path:
        """「名前 (2)」「名前 (3)」… のうち、まだ使われていない名前を返す。"""
        for number in range(2, 10000):
            name = numbered_name(self.source.name, number)
            if not exists(name):
                return self.destination_parent / name
        raise FileExistsError(f"空いている名前が見つかりません: {self.source.name}")

    @staticmethod
    def _exists_at(dir_fd: int, name: str) -> bool:
        try:
            os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False

    # ---- 移動モード ---------------------------------------------------

    def _record_for_move(self, src) -> None:
        """検証が終わった時点のコピー元の状態を控える（移動モードのみ）。

        内容を書き換えると更新日時（mtime）と状態変更日時（ctime）が変わる。
        ctime は利用者が自由に設定できないため、削除の直前に比べることで、
        検証の後に変更されたファイルを確実に見分けられる。
        """
        if not self.move:
            return
        st = os.stat(src, follow_symlinks=False)
        self._move_records[(st.st_dev, st.st_ino)] = (
            stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns,
            st.st_ctime_ns, st.st_nlink,
        )

    def _delete_moved_source(self, parent_fd: int) -> None:
        """コピーと検証が終わり、その後変化していない項目だけをコピー元から削除する。

        - 検証の後に内容・日時が変わったファイル、後から追加されたファイル、
          コピーしなかった特殊ファイルは削除せずに残す
        - フォルダーは、中身がすべて削除できて空になったときだけ削除する
        - シンボリックリンクは辿らない（リンク自体だけを削除する）
        """
        unlinked = {}  # (dev, ino) → この処理で削除した名前の数（ハードリンク用）
        filtering = self.file_filter is not None
        deleted_in = []  # フォルダーごとの「中で削除した数」（深さの順）

        def unchanged(st) -> bool:
            key = (st.st_dev, st.st_ino)
            record = self._move_records.get(key)
            if record is None:
                return False
            kind, size, mtime, ctime, nlink = record
            if (stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns) != (kind, size, mtime):
                return False
            ours = unlinked.get(key, 0)
            if ours == 0:
                return st.st_ctime_ns == ctime and st.st_nlink == nlink
            # 同じ実体の別の名前を削除すると ctime が変わるため、リンク数で確かめる。
            return st.st_nlink == nlink - ours

        def remove(dir_fd: int, name: str, display: str) -> None:
            self._checkpoint()
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            if not unchanged(st):
                kind = stat.S_IFMT(st.st_mode)
                if filtering:
                    # 絞り込むときは、選んだ種類の通常ファイルで、変更・追加されたものだけ報告する。
                    # 対象外のファイルは、もともと移動しないので黙って残す。
                    if kind == stat.S_IFREG and self.file_filter.matches(name):
                        self.move_kept.append(display)
                    return
                if (st.st_dev, st.st_ino) in self._move_records or kind in (stat.S_IFREG, stat.S_IFLNK):
                    self.move_kept.append(display)
                # それ以外（FIFO など）は、コピーしなかった特殊ファイルとして別に報告済み
                return
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError as exc:
                # 権限がないなど。コピーは完了しているので、元に残して報告する。
                self.move_kept.append(f"{display}（削除できません: {exc.strerror}）")
                return
            key = (st.st_dev, st.st_ino)
            unlinked[key] = unlinked.get(key, 0) + 1
            self.move_deleted += 1
            if deleted_in:
                deleted_in[-1] += 1

        name = self.source.name
        try:
            root = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return  # 既に他の処理で削除されている（削除するものがない）
        if not stat.S_ISDIR(root.st_mode):
            remove(parent_fd, name, str(self.source))
            return
        if (root.st_dev, root.st_ino) != self._source_root_id:
            self.move_kept.append(f"{self.source}（コピーの後にフォルダーが置き換えられたため）")
            return

        def visit(fd):
            deleted_in.append(0)
            base = os.readlink(f"/proc/self/fd/{fd}")
            directories = []
            with os.scandir(fd) as it:
                entries = list(it)
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    directories.append(entry.name)
                else:
                    remove(fd, entry.name, f"{base}/{entry.name}")
            return directories

        def leave(fd, pfd, dname):
            deleted_here = deleted_in.pop()
            if deleted_in:
                deleted_in[-1] += deleted_here  # 親フォルダーにも数える
            if filtering:
                # 絞り込むとき: 選んだフォルダー自体は残す。サブフォルダーは、
                # 設定がオンで、今回の移動で中身を削除して空になったものだけ削除する。
                is_root = not deleted_in
                if is_root or not self.remove_empty_dirs or deleted_here == 0:
                    return
                with os.scandir(fd) as it:
                    if next(it, None) is not None:
                        return
                try:
                    os.rmdir(dname, dir_fd=pfd)
                    self.removed_empty_dirs += 1
                except OSError:
                    pass
                return
            try:
                os.rmdir(dname, dir_fd=pfd)
            except OSError:
                self.move_kept_dirs += 1  # 中身が残っているフォルダー

        walk_directories(parent_fd, name, visit, leave, ignore_errors=True)

    def _finish_move(self, target: Path, summary: str) -> None:
        """移動モードの完了メッセージと履歴。"""
        kept = len(self.move_kept)
        lines = [
            f"移動しました。\n{target}\n\n{summary}",
            f"コピー元から削除: {self.move_deleted:,} 件",
        ]
        details = [f"移動完了（コピー元から {self.move_deleted:,} 件を削除）"]
        if self.skipped_items:
            lines.append(
                f"\n■ コピーできない種類のため元に残した特殊ファイル（{len(self.skipped_items):,} 件）\n"
                f"{format_skipped(self.skipped_items, SKIP_MESSAGE_LIMIT)}"
            )
            details.append(
                f"コピーしなかった特殊ファイル:\n"
                f"{format_skipped(self.skipped_items, SKIP_HISTORY_LIMIT)}"
            )
        if kept:
            shown = "\n".join(f"・{p}" for p in self.move_kept[:SKIP_MESSAGE_LIMIT])
            more = f"\n・ほか {kept - SKIP_MESSAGE_LIMIT:,} 件" if kept > SKIP_MESSAGE_LIMIT else ""
            lines.append(
                f"\n■ コピーの後に変更されたなどの理由で、元に残した項目（{kept:,} 件）\n"
                f"{shown}{more}\n（コピー先には、変更前の内容がコピーされています）"
            )
            details.append(
                "元に残した項目:\n" + "\n".join(f"・{p}" for p in self.move_kept[:SKIP_HISTORY_LIMIT])
            )
        if self.move_kept_dirs:
            lines.append(f"中身が残っているため、元に残したフォルダー: {self.move_kept_dirs:,} 個")
        partial = bool(kept or self.skipped_items or self.move_kept_dirs)
        self._write_history(
            RESULT_MOVED_PARTIAL if partial else RESULT_MOVED, target, "\n".join(details)
        )
        self.completed.emit("\n".join(lines))

    def _open_source_dir(self, src: AnchoredPath, expected_stat) -> int:
        """コピー元フォルダーを O_NOFOLLOW で開き、確認した実体と同じか確かめる。"""
        fd = os.open(src, _DIR_OPEN_FLAGS)
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (expected_stat.st_dev, expected_stat.st_ino):
            os.close(fd)
            raise IOError(f"処理中にコピー元フォルダーが置き換えられました: {src}")
        return fd

    @staticmethod
    def _open_parent(fd: int, expected_id, side: str) -> int:
        """「..」で親フォルダーへ戻り、元の親と同じフォルダーであることを確かめる。"""
        parent = os.open("..", _DIR_OPEN_FLAGS, dir_fd=fd)
        st = os.fstat(parent)
        if (st.st_dev, st.st_ino) != expected_id:
            os.close(parent)
            raise IOError(f"処理中に{side}のフォルダーが別の場所へ移動されました")
        return parent

    def _new_frame(self, src_fd: int, dst_fd: int) -> dict:
        src_st = os.fstat(src_fd)
        dst_st = os.fstat(dst_fd)
        return {
            "src_id": (src_st.st_dev, src_st.st_ino),
            "dst_id": (dst_st.st_dev, dst_st.st_ino),
            "entries": self._list_source(src_fd),
            "index": 0,
        }

    @staticmethod
    def _list_source(fd: int) -> list:
        """フォルダーの中身を (名前, 種類) の一覧にする。種類は開いている間に調べる。

        ファイルシステムに依存しない一定の順序（名前順）で処理する。
        ログの順番や、ハードリンクのどれを実体としてコピーするかが
        環境によって変わらないようにするため。
        """
        with os.scandir(fd) as it:
            entries = sorted(it, key=lambda entry: entry.name)
        result = []
        for entry in entries:
            if entry.is_symlink():
                kind = "link"
            elif entry.is_dir(follow_symlinks=False):
                kind = "dir"
            elif entry.is_file(follow_symlinks=False):
                kind = "file"
            else:
                try:
                    kind = special_file_kind(entry.stat(follow_symlinks=False).st_mode)
                except OSError:
                    kind = "不明な種類"
            result.append((entry.name, kind))
        return result

    def _staged_parts(self, name: str) -> tuple:
        """ステージング領域から見た相対位置（フォルダー名の並び）。"""
        if self._tree_names is None:
            return (name,)
        return (self._tree_root_name, *self._tree_names, name)

    def _open_staged_parent(self, parts: tuple) -> int:
        """ステージング領域内の項目の親フォルダーを開く（呼び出し側で閉じる）。"""
        fd = os.dup(self._staging_dir_fd)
        try:
            for component in parts[:-1]:
                child = os.open(component, _DIR_OPEN_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _fsync(self, fd: int, what: str) -> bool:
        """fd の内容をディスクに確定させる。

        ファイルシステムが fsync に対応していない場合（EINVAL など）は警告して
        False を返す。入出力エラーなど本当の失敗は例外として伝える。
        """
        try:
            os.fsync(fd)
            self.fsync_count += 1
            return True
        except OSError as exc:
            if exc.errno not in FSYNC_UNSUPPORTED_ERRORS:
                raise
            if not self.durability_degraded:
                self.log.emit(
                    "警告: このファイルシステムはディスクへの書き込み確定（fsync）に"
                    f"対応していません。停電時の安全性は保証できません: {what} ({exc})"
                )
            self.durability_degraded = True
            return False

    def _hash_destination(self, path: Path) -> str:
        """コピー先をストレージから読み直してハッシュを計算し、読み方を記録する。"""
        digest, method = sha256_file_from_storage(path, self._checkpoint)
        self.read_methods[method] = self.read_methods.get(method, 0) + 1
        if method == READ_CACHE_POSSIBLE and not self._cache_warning_shown:
            self._cache_warning_shown = True
            self.log.emit(
                "警告: このファイルシステムではキャッシュを通さない読み直しができず、"
                "検証がディスク上のデータではなくキャッシュを読んだ可能性があります: "
                f"{path}"
            )
        return digest

    def _verification_note(self) -> str:
        """完了メッセージ用：コピー先をどう読み直して照合したかの補足。"""
        if not self.verify or not self.read_methods:
            return ""
        if self.read_methods.get(READ_CACHE_POSSIBLE):
            return (
                f"\n  （{self.read_methods[READ_CACHE_POSSIBLE]:,} 件は、ディスクではなく"
                "キャッシュを読んだ可能性があります）"
            )
        return "\n  （コピー先はディスクから読み直して照合）"

    # None: 自動（Linux 5.8 以降なら一括確定）、True/False: 強制（試験用）
    BATCH_SYNC = None

    def _decide_sync_mode(self):
        if self.BATCH_SYNC is None:
            self.batch_sync = syncfs_available()
        else:
            self.batch_sync = bool(self.BATCH_SYNC)
        self.log.emit(
            "書き込み確定: "
            + ("公開前にファイルシステム単位で一括（syncfs）"
               if self.batch_sync else "ファイル・フォルダーごと（fsync）")
        )

    def _sync_staging(self, staging_fd: int) -> None:
        """一括モードで、公開前にステージング領域の内容をまとめて確定させる。

        中身・日時・権限・フォルダーの項目がすべてディスクに書かれる。
        入出力エラーは例外として伝わり、公開は行われない。
        """
        try:
            syncfs(staging_fd)
            self.syncfs_count += 1
        except OSError as exc:
            if exc.errno not in FSYNC_UNSUPPORTED_ERRORS | {errno.ENOSYS}:
                raise
            self.log.emit(
                "警告: このファイルシステムでは一括の書き込み確定（syncfs）が"
                f"できません。停電時の安全性は保証できません ({exc})"
            )
            self.durability_degraded = True

    def _fsync_file(self, path: Path) -> bool:
        if self.batch_sync:
            return True  # 公開前の syncfs でまとめて確定する
        # 所有者に読み取り権限がない場合も開けるようにする（例: 0204）。
        fd = open_own_file_readonly(path)
        try:
            return self._fsync(fd, str(path))
        finally:
            os.close(fd)

    def _apply_directory_metadata(self, root_dst: Path):
        """コピー元フォルダーの日時・権限などを、深い階層から順に設定する。

        公開対象のルートフォルダーは除く（公開後に FD 経由で設定する）。
        読み取り専用のルートフォルダーは、別のフォルダーへ移動（公開）
        できないためである。再帰を使わずにたどる。
        """
        if self._root_dst_id is None:
            return  # ルートがフォルダーではない
        self.current_stage = "フォルダー属性コピー"

        def visit(fd):
            self._checkpoint()
            with os.scandir(fd) as it:
                return [e.name for e in it if e.is_dir(follow_symlinks=False)]

        def leave(fd, parent_fd, name):
            st = os.fstat(fd)
            identity = (st.st_dev, st.st_ino)
            if identity == self._root_dst_id:
                return
            metadata = self._dir_metadata.get(identity)
            if metadata is None:
                return
            # 親へ戻る「..」は、権限を変える前に walk_directories が開いている。
            metadata.apply_to_fd(fd)
            # フォルダーの項目（ファイル名・リンク）と属性を確定させる。
            if not self.batch_sync:
                self._fsync(fd, name)

        walk_directories(self._staging_dir_fd, root_dst.name, visit, leave)

    def _root_directory_metadata(self, root_dst: Path):
        return self._dir_metadata.get(self._root_dst_id)

    def _skipped_note(self) -> str:
        """中止・エラー時の履歴に添える、それまでにスキップした項目の一覧。"""
        note = ""
        if self.skipped_items:
            note += (
                f"\n\n停止までにスキップした特殊ファイル（{len(self.skipped_items):,} 件）:\n"
                f"{format_skipped(self.skipped_items, SKIP_HISTORY_LIMIT)}"
            )
        if self.unreadable_items:
            note += (
                f"\n\n停止までに読めなかったファイル（{len(self.unreadable_items):,} 件）:\n"
                f"{format_skipped(self.unreadable_items, SKIP_HISTORY_LIMIT)}"
            )
        return note

    @staticmethod
    def _add_owner_write(dst) -> None:
        """コピーしたファイルを、自分で書き換え・削除できるようにする（u+w だけ）。"""
        mode = stat.S_IMODE(os.stat(dst, follow_symlinks=False).st_mode)
        if not mode & stat.S_IWUSR:
            os.chmod(dst, mode | stat.S_IWUSR)

    def _write_history(self, result: str, target: Path, details: str,
                       elapsed=None):
        if self._history_written:
            return
        if elapsed is None:
            elapsed = (max(time.monotonic() - self.started_at, 0.0)
                       if self.started_at else 0.0)
        unreadable = None
        if result in (RESULT_SUCCESS_WITH_SKIPS,) and self.unreadable_items:
            unreadable = self._unreadable_destinations(target)
        record_history(self.source, target, result, self.done_bytes,
                       elapsed, self._verification_result, details, unreadable)
        self._history_written = True

    def _unreadable_destinations(self, target: Path):
        """読めなかったファイルごとに、本来コピーされるはずだったフォルダーを返す。"""
        rows = []
        flat = self.layout == LAYOUT_FLAT and self.file_filter is not None
        for path, _ in self.unreadable_items:
            src = Path(path)
            if flat:
                rows.append((src, self.destination_parent))
                continue
            try:
                rel = src.parent.relative_to(self.source)
            except ValueError:
                continue
            rows.append((src, target / rel))
        return rows

    def run(self):
        target = self.destination_parent / self.source.name
        staging_parent = None
        staging_fd = None
        staging_dir_fd = None
        root_dir_fd = None
        source_parent_fd = None
        flat_fd = None
        try:
            self.started_at = time.monotonic()
            self.current_stage = "コピー前の確認"
            self.current_item = str(self.source)
            if not self.source.exists() and not self.source.is_symlink():
                raise FileNotFoundError(f"コピー元が見つかりません: {self.source}")
            if not self.destination_parent.is_dir():
                raise NotADirectoryError(f"コピー先フォルダーがありません: {self.destination_parent}")
            if self.move and not self.verify:
                raise ValueError("移動モードでは SHA-256 検証が必要です")
            source_lstat = os.stat(self.source, follow_symlinks=False)
            # 絞り込んで「1つのフォルダーにまとめる」ときは、ファイルを
            # コピー先フォルダーに直接入れる（フォルダーそのものは作らない）。
            flat = (self.file_filter is not None and self.layout == LAYOUT_FLAT
                    and stat.S_ISDIR(source_lstat.st_mode))
            if self.file_filter is not None and not stat.S_ISDIR(source_lstat.st_mode):
                if not (stat.S_ISREG(source_lstat.st_mode)
                        and self.file_filter.matches(self.source.name)):
                    raise NoMatch()
            if flat:
                target = self.destination_parent
            elif target.exists() or target.is_symlink():
                if self.conflict == CONFLICT_RENAME:
                    target = self._free_target_name(lambda n: os.path.lexists(
                        self.destination_parent / n))
                    self.log.emit(f"同名の項目があるため、名前を変えてコピーします: {target.name}")
                elif self.conflict == CONFLICT_OVERWRITE:
                    if target.exists() and os.path.samefile(target, self.source):
                        raise ValueError(
                            f"コピー元とコピー先が同じ場所のため、上書きできません: {target}")
                    self._overwrite = True
                    self.log.emit(
                        "同名の項目があるため、上書きします"
                        + ("（フォルダーは統合し、中の同名ファイルを上書き）" if target.is_dir() else "")
                        + f": {target}")
                elif self.conflict == CONFLICT_SKIP:
                    raise SkipItem(target)
                else:
                    raise FileExistsError(f"コピー先に同名の項目があります。上書きしません: {target}")
            self.target = target
            if self.rescue and not stat.S_ISDIR(source_lstat.st_mode):
                # 1つのファイルだけのコピーでは、読めなければそのままエラーにする
                self.rescue = False
            if self.writable_from_readonly and source_is_read_only(self.source):
                self.add_owner_write = True
                self.log.emit("コピー元は書き込めない場所（CD/DVD など）にあるため、"
                              "コピー先は自分で書き換えられるようにします（読み取り専用を外す）。")

            _, self.total_bytes, required_space = scan_source_detail(
                self.source, self.file_filter.matches if self.file_filter else None)
            # 何時間もコピーした後で容量不足になるのを避けるため、先に確認する。
            check_free_space(self.destination_parent, required_space)
            self.started_at = time.monotonic()

            # コピー先親ディレクトリのFDを取得する。
            staging_fd = os.open(
                self.destination_parent,
                os.O_RDONLY | os.O_DIRECTORY
            )

            # /proc/self/fd 経由で、取得済みFDが指すディレクトリに
            # ステージング領域を作成する。
            # 親ディレクトリのパスが置換されても作成先は変わらない。
            staging_fd_path = Path(f"/proc/self/fd/{staging_fd}")
            staging_parent = Path(tempfile.mkdtemp(
                prefix=STAGING_PREFIX,
                dir=str(staging_fd_path)
            ))

            # ステージングディレクトリ自身もFDで固定する。
            staging_dir_fd = os.open(
                staging_parent,
                os.O_RDONLY | os.O_DIRECTORY
            )

            # 使用中であることを示すロック。異常終了時はOSが自動で解放するため、
            # ロックされていない一時領域は「残骸」と判断できる。
            fcntl.flock(staging_dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._staging_dir_fd = staging_dir_fd

            # 現在のコピー先パスと、保持しているFDの参照先を比較する。
            # 一致しなければ、処理中に親ディレクトリが置換されている。
            destination_stat = self.destination_parent.stat()
            staging_fd_stat = os.fstat(staging_fd)

            if (
                destination_stat.st_dev != staging_fd_stat.st_dev
                or destination_stat.st_ino != staging_fd_stat.st_ino
            ):
                raise RuntimeError(
                    "コピー先ディレクトリが処理中に置き換えられました"
                )
            staged_target = staging_parent / self.source.name

            self.log.emit(f"コピー開始: {self.source} → {target}")
            self.log.emit("方式: copy_file_range優先、利用不可時は通常コピーへ切替")
            self.log.emit(f"SHA-256検証: {'有効' if self.verify else '無効'}")
            self.log.emit("安全対策: 一時領域でコピーし、完了後に上書きせず公開")
            # コピー元の親フォルダーを FD で固定し、以降はその FD を基準にたどる。
            # （利用者が指定したパスの解決はここで一度だけ行う）
            if not self.source.name or self.source.name in (".", ".."):
                raise ValueError(f"コピー元のパスが不正です: {self.source}")
            source_parent_fd = os.open(
                self.source.parent,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
            )
            anchored_source = AnchoredPath.at(self.source, source_parent_fd)

            self._decide_sync_mode()
            if flat:
                self._copy_flat(anchored_source, staged_target)
                if not self._flat_names:
                    raise NoMatch()
            else:
                self._copy_tree(anchored_source, staged_target)
                if self.file_filter is not None and self._root_dst_id is not None:
                    self._prune_empty_staged_dirs(staged_target)
                    if not self.copied_files:
                        raise NoMatch()
            self._apply_directory_metadata(staged_target)

            # ルートがフォルダーの場合、公開後に属性を設定するため FD を保持する。
            staged_stat = os.stat(
                staged_target.name,
                dir_fd=staging_dir_fd,
                follow_symlinks=False,
            )
            if flat:
                flat_fd = os.open(staged_target.name, _DIR_OPEN_FLAGS, dir_fd=staging_dir_fd)
                if not self.batch_sync:
                    self._fsync(flat_fd, str(staged_target))
            elif stat.S_ISDIR(staged_stat.st_mode):
                root_dir_fd = os.open(
                    staged_target.name, _DIR_OPEN_FLAGS, dir_fd=staging_dir_fd
                )
                # 公開する前に、ルートフォルダーの項目をディスクに確定させる。
                # （中のファイル・サブフォルダーは確定済み）
                if not self.batch_sync:
                    self.current_stage = "書き込み確定"
                    self._fsync(root_dir_fd, str(staged_target))

            if self.batch_sync:
                self.current_stage = "書き込み確定（一括）"
                self.current_item = str(staged_target)
                self._sync_staging(staging_fd)

            self.current_stage = "最終確認・公開"
            self.current_item = str(target)
            self._checkpoint()

            # 公開直前にもコピー先パスと保持FDの同一性を確認する。
            destination_stat = self.destination_parent.stat()
            staging_fd_stat = os.fstat(staging_fd)

            if (
                destination_stat.st_dev != staging_fd_stat.st_dev
                or destination_stat.st_ino != staging_fd_stat.st_ino
            ):
                raise RuntimeError(
                    "コピー先ディレクトリが公開直前に置き換えられました"
                )

            if flat:
                self._publish_flat(staged_target, flat_fd, staging_fd)
            elif self._overwrite:
                self._publish_overwrite(staged_target, target, staging_dir_fd, staging_fd, root_dir_fd)
                target = self.target
            else:
                while True:
                    try:
                        published_identity = publish_without_overwrite(
                            staged_target,
                            target,
                            staging_dir_fd,
                            staging_fd,
                            self.log.emit,  # 代わりの公開方法を使ったときの記録用
                        )
                        break
                    except FileExistsError:
                        # コピー中に、同じ名前の項目が他の処理で作られた。
                        # 公開は上書きしない方法で行うので、別の名前で試し直しても安全。
                        if self.conflict == CONFLICT_RENAME:
                            target = self._free_target_name(lambda n: self._exists_at(staging_fd, n))
                            self.target = target
                            self.log.emit(f"公開の直前に同名の項目ができたため、名前を変えます: {target.name}")
                            continue
                        if self.conflict == CONFLICT_SKIP:
                            raise SkipItem(target)
                        raise

                # 公開直後に、コピー先パスと保持FDの親ディレクトリが
                # 同一のディレクトリ実体を指していることを確認する。
                published_parent_stat = self.destination_parent.stat()
                published_parent_fd_stat = os.fstat(staging_fd)

                if (
                    published_parent_stat.st_dev != published_parent_fd_stat.st_dev
                    or published_parent_stat.st_ino != published_parent_fd_stat.st_ino
                ):
                    raise RuntimeError(
                        "コピー先ディレクトリが公開処理中に置き換えられました。"
                        "公開済みデータは移動先のディレクトリに残っている可能性があります。"
                    )

                # 公開先の実体が、公開前に確認したステージング対象と
                # 同一の inode であることを確認する。
                published_stat = os.stat(
                    target.name,
                    dir_fd=staging_fd,
                    follow_symlinks=False,
                )

                if (
                    published_stat.st_dev != published_identity[0]
                    or published_stat.st_ino != published_identity[1]
                ):
                    raise RuntimeError(
                        "公開先のファイルまたはフォルダーが公開直後の確認で置き換わりました"
                    )

                if root_dir_fd is not None:
                    # 公開までは所有者専用（0700）のまま。公開後に本来の属性を設定する。
                    self.current_stage = "フォルダー属性コピー（公開後）"
                    try:
                        root_metadata = self._root_directory_metadata(staged_target)
                        if root_metadata is None:
                            raise OSError(errno.ENOENT, "フォルダー属性の控えがありません")
                        root_metadata.apply_to_fd(root_dir_fd)
                        self._fsync(root_dir_fd, str(target))
                    except OSError as exc:
                        raise RuntimeError(
                            "コピーは公開済みですが、フォルダーの日時・権限の設定に"
                            f"失敗しました: {target} ({exc})"
                        ) from exc

            # 公開（rename）の結果をディスクに確定させる。これをしないと、
            # 直後の停電で、公開したはずのコピーが消えることがある。
            self.current_stage = "書き込み確定（公開後）"
            try:
                self._fsync(staging_fd, str(self.destination_parent))
                self._fsync(staging_dir_fd, str(staging_parent))
            except OSError as exc:
                raise RuntimeError(
                    "コピーは公開済みですが、ディスクへの書き込み確定に失敗しました。"
                    f"停電などで失われる可能性があります: {target} ({exc})"
                ) from exc

            if not self.verify:
                self._verification_result = "検証なし"
            elif self.read_methods.get(READ_CACHE_POSSIBLE):
                self._verification_result = VERIFIED_MAYBE_CACHE
            else:
                self._verification_result = VERIFIED_FROM_STORAGE

            if self.move:
                # コピー・検証・書き込み確定がすべて終わってから、元を削除する。
                self.current_stage = "コピー元の削除（移動）"
                self.current_item = str(self.source)
                self._delete_moved_source(source_parent_fd)

            elapsed = max(time.monotonic() - self.started_at, 0.001)
            self.progress.emit(self.done_bytes, self.total_bytes,
                               self.done_bytes / elapsed, "完了")
            durability = (
                "一部未確定（このファイルシステムは fsync に未対応）"
                if self.durability_degraded else "確定済み"
            )
            summary = (
                f"転送量: {self.done_bytes:,} bytes\n"
                f"所要時間: {elapsed:.2f} 秒\n検証: {self._verification_result}"
                f"{self._verification_note()}\n"
                f"ディスクへの書き込み: {durability}"
            )
            if self.file_filter is not None:
                summary += (
                    f"\n対象の種類: {self.file_filter.describe()}"
                    f"\nファイル数: {self.copied_files:,} 件"
                )
            if self._overwrite:
                summary += f"\n上書きしたファイル: {self.overwritten:,} 件"
                if self.merge_renamed:
                    summary += f"（種類が違うため名前を変えて置いたもの {self.merge_renamed:,} 件）"
            if flat:
                summary += f"\nまとめた場所: {self.destination_parent}"
                if self.flat_renamed:
                    summary += f"（同じ名前があったため、{self.flat_renamed:,} 件は名前を変えました）"
            if self.removed_empty_dirs:
                summary += f"\n空になったサブフォルダーを削除: {self.removed_empty_dirs:,} 個"
            self.outcome = "success"
            if self.move:
                self._finish_move(target, summary)
            elif self.unreadable_items:
                count = len(self.unreadable_items)
                special = (f"\n\n■ スキップした特殊ファイル（{len(self.skipped_items):,} 件）\n"
                           f"{format_skipped(self.skipped_items, SKIP_MESSAGE_LIMIT)}"
                           if self.skipped_items else "")
                self.log.emit(f"注意: 読めなかったため、コピーできなかったファイルが {count:,} 件あります。")
                self._write_history(
                    RESULT_SUCCESS_WITH_SKIPS, target,
                    f"救出モードでコピー（読めたファイル {self.copied_files:,} 件・"
                    f"読めなかったファイル {count:,} 件）\n"
                    f"読めなかったファイル:\n"
                    f"{format_skipped(self.unreadable_items, SKIP_HISTORY_LIMIT)}"
                    + (f"\nスキップした特殊ファイル:\n"
                       f"{format_skipped(self.skipped_items, SKIP_HISTORY_LIMIT)}"
                       if self.skipped_items else ""),
                )
                self.completed.emit(
                    f"救出モードで、読めた分だけコピーしました。\n{target}\n\n"
                    f"{summary}\n読めたファイル: {self.copied_files:,} 件\n\n"
                    f"■ 読めなかったため、コピーできなかったファイル（{count:,} 件）\n"
                    f"{format_skipped(self.unreadable_items, SKIP_MESSAGE_LIMIT)}"
                    f"{special}\n\n"
                    f"読めなかったファイルは、ディスクを拭く・別のドライブで試す、などの後に、"
                    f"「コピー履歴を表示」→「読めなかったファイルを再挑戦」で、"
                    f"その分だけもう一度コピーできます。"
                )
            elif self.skipped_items:
                count = len(self.skipped_items)
                self.log.emit(f"注意: コピーしなかった特殊ファイルが {count:,} 件あります。")
                self._write_history(
                    RESULT_SUCCESS_WITH_SKIPS, target,
                    f"コピー完了（特殊ファイル {count:,} 件はコピーしていません）\n"
                    f"スキップした項目:\n"
                    f"{format_skipped(self.skipped_items, SKIP_HISTORY_LIMIT)}",
                )
                self.completed.emit(
                    f"コピーが完了しましたが、コピーしなかった項目が "
                    f"{count:,} 件あります。\n{target}\n\n"
                    f"{summary}\n\n"
                    f"■ スキップした特殊ファイル（コピーできない種類のため）\n"
                    f"{format_skipped(self.skipped_items, SKIP_MESSAGE_LIMIT)}\n\n"
                    f"一覧はコピー履歴の詳細でも確認できます。"
                )
            else:
                self._write_history(
                    RESULT_SUCCESS, target,
                    "コピー完了" + (f"（上書きしたファイル {self.overwritten:,} 件）"
                                   if self._overwrite else ""))
                self.completed.emit(
                    f"コピーが完了しました。\n{target}\n\n{summary}"
                )
        except NoMatch:
            self.outcome = "skipped"
            self.no_match = True
            message = (f"対象の種類のファイルがなかったため、何もしませんでした。\n{self.source}\n"
                       f"対象: {self.file_filter.describe() if self.file_filter else ''}")
            self.log.emit(message.replace("\n", " "))
            self._write_history(RESULT_NO_MATCH, self.destination_parent, message, elapsed=0.0)
            self.completed.emit(message)
        except SkipItem:
            self.outcome = "skipped"
            matches = self.file_filter.matches if self.file_filter else None
            existing = describe_size_for_compare(target, matches)
            original = describe_size_for_compare(self.source, matches)
            self.skip_sizes = (existing, original)
            message = (f"同名の項目があるため、コピーしませんでした（スキップ）。\n{target}\n"
                       f"既存：{existing}／コピー元：{original}")
            if existing != original:
                message += ("\n※ 大きさが違います。既存のものは途中までしかコピーされていないか、"
                            "別の内容かもしれません。中身を確かめてください。")
            self.log.emit(message.replace("\n", " "))
            self._write_history(RESULT_SKIPPED_EXISTING, target, message, elapsed=0.0)
            self.result_message = message
            self.completed.emit(message)
        except InterruptedError as exc:
            self.outcome = "canceled"
            detail = (f"{exc}\n処理段階: {self.current_stage}"
                      f"\n対象: {self.current_item}")
            self.log.emit(detail)
            self._write_history("中止", target, detail + self._skipped_note())
            self.failed.emit(
                detail + "\n\n一時コピー領域の清掃を行います。"
            )
        except Exception as exc:
            self.outcome = "error"
            detail = (f"{type(exc).__name__}: {exc}"
                      f"\n処理段階: {self.current_stage}"
                      f"\n対象: {self.current_item}")
            code = read_failure_errno(exc)
            if code is not None:
                detail += read_failure_advice(code)
            self.log.emit("エラー詳細: " + detail.replace("\n\n", "\n"))
            self._write_history("エラー", target, detail + self._skipped_note())
            self.failed.emit(
                detail + "\n\n一時コピー領域の清掃を行います。"
            )
        finally:
            try:
                if root_dir_fd is not None:
                    os.close(root_dir_fd)
                if flat_fd is not None:
                    os.close(flat_fd)
                if source_parent_fd is not None:
                    os.close(source_parent_fd)
                if staging_parent is not None and staging_fd is not None:
                    try:
                        os.stat(
                            staging_parent.name,
                            dir_fd=staging_fd,
                            follow_symlinks=False,
                        )
                    except FileNotFoundError:
                        self.log.emit(
                            f"一時コピー領域は既に存在しないため清掃不要: "
                            f"{self.destination_parent / staging_parent.name}"
                        )
                    else:
                        try:
                            # 読み取り専用フォルダーも削除できる自前の削除処理。
                            # （Python 3.10 でも動作する）
                            remove_tree_at(staging_fd, staging_parent.name)
                            self.log.emit(
                                f"一時コピー領域の清掃に成功: {self.destination_parent / staging_parent.name}"
                            )
                        except OSError as cleanup_exc:
                            self.log.emit(
                                f"警告：一時コピー領域の清掃に失敗: "
                                f"{self.destination_parent / staging_parent.name} ({cleanup_exc})"
                            )
            finally:
                try:
                    if staging_dir_fd is not None:
                        os.close(staging_dir_fd)  # ロックも解放される
                finally:
                    if staging_fd is not None:
                        os.close(staging_fd)



# 履歴画面の「表示する件数」（None はすべて）
HISTORY_LIMIT_CHOICES = [("新しい500件", 500), ("新しい5,000件", 5000), ("すべて", None)]


def load_history(limit: int | None = 500) -> list[tuple]:
    """Load recent copy history without modifying the database."""
    if not DB_PATH.exists():
        return []

    with sqlite3.connect(DB_PATH) as db:
        return db.execute(
            """SELECT id, started_at, source, destination, result,
                      bytes_copied, elapsed_seconds, verification, details
               FROM copy_history
               ORDER BY id DESC
               LIMIT ?""",
            (-1 if limit is None else limit,),
        ).fetchall()


def count_history() -> int:
    if not DB_PATH.exists():
        return 0
    with sqlite3.connect(DB_PATH) as db:
        return db.execute("SELECT COUNT(*) FROM copy_history").fetchone()[0]


def format_elapsed_for_csv(value) -> str:
    """CSV の所要時間（秒）は小数点以下3桁までにする。"""
    try:
        return f"{float(value):.3f}"
    except (TypeError, ValueError):
        return ""


class QueueSizeScanner(QThread):
    """まとめてコピーする前に、全体の量（バイト数）を数える。

    光ディスクなどで、コピー中に別の読み取りが割り込んで遅くならないよう、
    コピーを始める前に数え終える。
    """
    item_sized = Signal(int, object)   # (順番, バイト数)

    def __init__(self, sources, matches=None):
        super().__init__()
        self.sources = list(sources)
        self.matches = matches
        self.sizes = [0] * len(self.sources)
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        for index, source in enumerate(self.sources):
            if self._stop:
                return
            try:
                _, total, _ = scan_source_detail(source, self.matches, lambda: self._stop)
            except ScanStopped:
                return
            except Exception:
                total = 0
            self.sizes[index] = total
            self.item_sized.emit(index, total)


def compare_trees(source: Path, backup: Path, use_hash: bool = False,
                  should_stop=None, on_progress=None) -> dict:
    """コピー元（source）とバックアップ（backup）を見比べる。

    返す dict:
      missing   … バックアップにないファイル（コピー元のパス, 本来のコピー先フォルダー）
      size_diff … 大きさが違う（相対パス, コピー元の大きさ, バックアップの大きさ）
      content_diff … 大きさは同じだが中身が違う（use_hash のときだけ）
      kind_diff … ファイルとフォルダーで種類が違う（相対パス）
      unreadable … コピー元が読めない（相対パス, 理由）
      extra     … バックアップにだけあるファイル（相対パス）
      same, files … 一致した数、調べたファイルの数
    """
    result = {"missing": [], "size_diff": [], "content_diff": [], "kind_diff": [],
              "unreadable": [], "extra": [], "same": 0, "files": 0, "use_hash": use_hash}

    def stop():
        if should_stop is not None and should_stop():
            raise ScanStopped()

    def digest(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb", buffering=0) as stream:
            while True:
                stop()
                block = stream.read(CHUNK_SIZE)
                if not block:
                    return h.hexdigest()
                h.update(block)

    def on_error(exc):
        rel = os.path.relpath(getattr(exc, "filename", "") or str(source), source)
        result["unreadable"].append((rel, f"フォルダーを読めません（{exc.strerror or exc}）"))

    for dirpath, dirnames, filenames in os.walk(source, onerror=on_error):
        stop()
        dirnames.sort()
        base = Path(dirpath)
        rel_dir = base.relative_to(source)
        for name in sorted(filenames):
            stop()
            src = base / name
            rel = rel_dir / name
            dst = backup / rel
            try:
                s = os.stat(src, follow_symlinks=False)
            except OSError as exc:
                result["unreadable"].append((str(rel), f"{exc.strerror or exc}"))
                continue
            if not stat.S_ISREG(s.st_mode):
                continue  # シンボリックリンク・特殊ファイルは比べない
            result["files"] += 1
            if on_progress is not None:
                on_progress(result["files"], str(rel))
            try:
                d = os.stat(dst, follow_symlinks=False)
            except FileNotFoundError:
                result["missing"].append((src, dst.parent))
                continue
            except NotADirectoryError:
                result["kind_diff"].append(str(rel))
                continue
            if not stat.S_ISREG(d.st_mode):
                result["kind_diff"].append(str(rel))
                continue
            if s.st_size != d.st_size:
                result["size_diff"].append((str(rel), s.st_size, d.st_size))
                continue
            if use_hash:
                try:
                    source_digest = digest(src)
                except OSError as exc:
                    result["unreadable"].append((str(rel), f"{exc.strerror or exc}"))
                    continue
                if source_digest != digest(dst):
                    result["content_diff"].append(str(rel))
                    continue
            result["same"] += 1

    # バックアップにだけあるファイル
    if backup.is_dir():
        for dirpath, dirnames, filenames in os.walk(backup):
            stop()
            dirnames.sort()
            rel_dir = Path(dirpath).relative_to(backup)
            for name in sorted(filenames):
                if not os.path.lexists(source / rel_dir / name):
                    result["extra"].append(str(rel_dir / name))
    return result


def format_compare_report(result: dict, source: Path, backup: Path, limit: int = 200) -> str:
    def section(title, items, fmt):
        if not items:
            return ""
        lines = [fmt(item) for item in items[:limit]]
        if len(items) > limit:
            lines.append(f"・ほか {len(items) - limit:,} 件")
        return f"\n■ {title}（{len(items):,} 件）\n" + "\n".join(lines) + "\n"

    problems = (len(result["missing"]) + len(result["size_diff"]) + len(result["content_diff"])
                + len(result["kind_diff"]) + len(result["unreadable"]))
    head = (f"コピー元: {source}\nバックアップ: {backup}\n"
            f"調べたファイル: {result['files']:,} 件 / 一致: {result['same']:,} 件"
            f"（{'大きさと中身（SHA-256）' if result['use_hash'] else '大きさ'}で比較）\n")
    if problems == 0:
        head += "\nすべてそろっています。" + ("" if result["use_hash"] else
                                             "（中身まで確かめるには「中身も比べる」をオンにしてください）")
        head += "\n"
    else:
        head += f"\n気になる点が {problems:,} 件あります。\n"
    return (head
            + section("バックアップにないファイル", result["missing"],
                      lambda m: f"・{Path(m[0]).relative_to(source)}")
            + section("大きさが違うファイル（途中までのコピーかもしれません）", result["size_diff"],
                      lambda m: f"・{m[0]}（コピー元 {m[1]:,} バイト／バックアップ {m[2]:,} バイト）")
            + section("中身が違うファイル", result["content_diff"], lambda m: f"・{m}")
            + section("ファイルとフォルダーで種類が違うもの", result["kind_diff"], lambda m: f"・{m}")
            + section("コピー元が読めないもの", result["unreadable"], lambda m: f"・{m[0]}（{m[1]}）")
            + section("バックアップにだけあるファイル（参考）", result["extra"], lambda m: f"・{m}"))


class CompareWorker(QThread):
    progress = Signal(int, str)
    done = Signal(object)

    def __init__(self, source: Path, backup: Path, use_hash: bool):
        super().__init__()
        self.source, self.backup, self.use_hash = source, backup, use_hash
        self._stop = False
        self.result = None
        self.error = None

    def stop(self):
        self._stop = True

    def run(self):
        try:
            self.result = compare_trees(self.source, self.backup, self.use_hash,
                                        lambda: self._stop, self.progress.emit)
        except ScanStopped:
            self.error = "中止しました。"
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
        self.done.emit(self.result)


class CompareDialog(QDialog):
    """バックアップ照合: コピー元とバックアップを見比べ、足りない分をコピーできる。"""

    def __init__(self, parent=None, source: str = "", backup: str = ""):
        super().__init__(parent)
        self.setWindowTitle("バックアップ照合 - UltraCopy")
        self.resize(820, 600)
        self.worker = None
        self.result = None
        self.copy_pairs = None
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "コピー元（CD/DVD など）と、そのバックアップ（コピー先のフォルダー）を見比べて、"
            "足りないファイルや大きさが違うファイルを探します。"))
        grid = QGridLayout()
        self.source_edit = QLineEdit(source)
        self.backup_edit = QLineEdit(backup)
        for row, (label, edit) in enumerate((("コピー元", self.source_edit),
                                             ("バックアップ", self.backup_edit))):
            grid.addWidget(QLabel(label), row, 0)
            grid.addWidget(edit, row, 1)
            browse = QPushButton("選ぶ…")
            browse.clicked.connect(lambda _=False, e=edit: self.browse(e))
            grid.addWidget(browse, row, 2)
        layout.addLayout(grid)
        self.hash_check = QCheckBox("中身も比べる（SHA-256。両方を全部読むので時間がかかります）")
        layout.addWidget(self.hash_check)
        buttons = QHBoxLayout()
        self.start_button = QPushButton("照合を始める")
        self.start_button.clicked.connect(self.start)
        self.stop_button = QPushButton("中止")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.status = QLabel("")
        layout.addWidget(self.status)
        self.report = QTextEdit()
        self.report.setReadOnly(True)
        layout.addWidget(self.report, 1)
        bottom = QHBoxLayout()
        self.copy_button = QPushButton("足りないファイルをコピーする")
        self.copy_button.setEnabled(False)
        self.copy_button.setToolTip("バックアップにないファイルだけを、本来の場所へコピー（検証つき）します。")
        self.copy_button.clicked.connect(self.copy_missing)
        close_button = QPushButton("閉じる")
        close_button.clicked.connect(self.reject)
        bottom.addWidget(self.copy_button)
        bottom.addStretch()
        bottom.addWidget(close_button)
        layout.addLayout(bottom)

    def browse(self, edit):
        chosen = QFileDialog.getExistingDirectory(self, "フォルダーを選ぶ", edit.text() or str(Path.home()))
        if chosen:
            edit.setText(chosen)

    def start(self):
        source = Path(self.source_edit.text().strip()).expanduser()
        backup = Path(self.backup_edit.text().strip()).expanduser()
        if not source.is_dir() or not backup.is_dir():
            QMessageBox.warning(self, "フォルダーを選んでください",
                                "コピー元とバックアップには、どちらも既存のフォルダーを選んでください。")
            return
        if source.resolve() == backup.resolve():
            QMessageBox.warning(self, "同じフォルダーです", "コピー元とバックアップが同じフォルダーです。")
            return
        self.result = None
        self.copy_button.setEnabled(False)
        self.report.clear()
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.status.setText("照合中…")
        self._paths = (source, backup)
        self.worker = CompareWorker(source, backup, self.hash_check.isChecked())
        self.worker.progress.connect(self.on_progress)
        self.worker.done.connect(self.on_done)
        self.worker.start()

    def stop(self):
        if self.worker is not None:
            self.worker.stop()

    def on_progress(self, count, current):
        self.status.setText(f"照合中… {count:,} 件目: {current}")

    def on_done(self, result):
        worker = self.worker
        if worker is not None:
            worker.wait()
        self.worker = None
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        if worker is not None and worker.error:
            self.status.setText(worker.error)
            return
        self.result = result
        source, backup = self._paths
        self.status.setText("照合が終わりました。")
        self.report.setPlainText(format_compare_report(result, source, backup))
        missing = len(result["missing"])
        self.copy_button.setText(f"足りないファイルをコピーする（{missing:,} 件）")
        self.copy_button.setEnabled(missing > 0)

    def copy_missing(self):
        if not self.result or not self.result["missing"]:
            return
        self.copy_pairs = list(self.result["missing"])
        self.accept()

    def closeEvent(self, event):
        if self.worker is not None and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait()
        event.accept()

    def reject(self):
        if self.worker is not None and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait()
        super().reject()


class HistoryDialog(QDialog):
    """Display saved copy history and the details of the selected record."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("UltraCopy - コピー履歴")
        self.resize(1150, 680)
        self.rows = []
        self.filtered_rows = []
        self.total_count = 0

        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("コピー履歴"))
        self.count_label = QLabel("")
        top.addWidget(self.count_label)
        top.addStretch()

        top.addWidget(QLabel("表示する件数:"))
        self.limit_combo = QComboBox()
        for label, limit in HISTORY_LIMIT_CHOICES:
            self.limit_combo.addItem(label, limit)
        self.limit_combo.currentIndexChanged.connect(self.load_records)
        top.addWidget(self.limit_combo)

        refresh_button = QPushButton("再読み込み")
        refresh_button.clicked.connect(self.load_records)
        top.addWidget(refresh_button)

        csv_button = QPushButton("CSV出力")
        csv_button.clicked.connect(self.export_csv)
        top.addWidget(csv_button)

        layout.addLayout(top)

        # 履歴検索・絞り込み
        filter_layout = QHBoxLayout()

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(
            "コピー元・コピー先を検索..."
        )
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.apply_filters)
        filter_layout.addWidget(self.search_edit, 3)

        self.result_filter = QComboBox()
        self.result_filter.addItems([
            "すべて", RESULT_SUCCESS, RESULT_SUCCESS_WITH_SKIPS, RESULT_MOVED,
            RESULT_MOVED_PARTIAL, RESULT_SKIPPED_EXISTING, RESULT_NO_MATCH, "エラー", "中止"
        ])
        self.result_filter.currentTextChanged.connect(
            self.apply_filters
        )
        filter_layout.addWidget(self.result_filter, 1)

        self.verification_filter = QComboBox()
        self.verification_filter.addItems([
            "すべて",
            VERIFIED_FROM_STORAGE,
            VERIFIED_MAYBE_CACHE,
            "検証なし",
            "未実施",
        ])
        self.verification_filter.currentTextChanged.connect(
            self.apply_filters
        )
        filter_layout.addWidget(self.verification_filter, 1)

        layout.addLayout(filter_layout)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels([
            "ID", "日時", "結果", "コピー元",
            "コピー先", "転送量", "所要時間", "検証"
        ])
        self.table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self.table.setSelectionMode(
            QTableWidget.SelectionMode.SingleSelection
        )
        self.table.setAlternatingRowColors(True)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)

        self.table.currentCellChanged.connect(
            self.show_selected_details
        )
        layout.addWidget(self.table, 3)

        layout.addWidget(QLabel("選択した履歴の詳細"))
        self.detail = QTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMaximumHeight(170)
        layout.addWidget(self.detail, 1)

        close_button = QPushButton("閉じる")
        close_button.clicked.connect(self.accept)
        bottom = QHBoxLayout()
        # 救出モードで読めなかったファイルを、あとで（別のドライブなどで）もう一度
        self.retry_rows = None
        self.retry_button = QPushButton("読めなかったファイルを再挑戦")
        self.retry_button.setToolTip(
            "救出モードで読めずに飛ばしたファイルだけを、本来のコピー先へもう一度コピーします。\n"
            "履歴を選ぶと、その履歴の分だけを再挑戦します。")
        self.retry_button.clicked.connect(self.request_retry)
        bottom.addWidget(self.retry_button)
        bottom.addStretch()
        bottom.addWidget(close_button)
        layout.addLayout(bottom)

        self.load_records()
        self.update_retry_button()

    @staticmethod
    def format_bytes(value):
        value = float(value)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if value < 1024 or unit == "TB":
                return f"{value:,.2f} {unit}"
            value /= 1024

    def load_records(self):
        """Reload all history records from SQLite."""
        limit = self.limit_combo.currentData()
        try:
            self.rows = load_history(limit)
            self.total_count = count_history()
        except Exception as exc:
            QMessageBox.warning(
                self, "履歴読み込みエラー", str(exc)
            )
            return

        self.apply_filters()

    def apply_filters(self, *_):
        """Filter history by path text, result, and verification."""
        keyword = self.search_edit.text().strip().casefold()
        result_filter = self.result_filter.currentText()
        verification_filter = self.verification_filter.currentText()

        filtered = []

        for record in self.rows:
            source = str(record[2])
            destination = str(record[3])
            result = str(record[4])
            verification = str(record[7])

            if keyword:
                searchable = f"{source} {destination}".casefold()
                if keyword not in searchable:
                    continue

            if result_filter != "すべて" and result != result_filter:
                continue

            if (
                verification_filter != "すべて"
                and verification != verification_filter
            ):
                continue

            filtered.append(record)

        self.filtered_rows = filtered
        shown = len(self.rows)
        if shown < self.total_count:
            text = f"（全 {self.total_count:,} 件のうち新しい {shown:,} 件を読み込み"
        else:
            text = f"（全 {self.total_count:,} 件"
        if len(filtered) != shown:
            text += f"、条件に合うもの {len(filtered):,} 件"
        self.count_label.setText(text + "）")

        # 件数が多くても速く表示できるよう、まとめて行を作ってから一度に描き直す。
        self.table.setUpdatesEnabled(False)
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        self.table.setRowCount(len(self.filtered_rows))

        for row_number, record in enumerate(self.filtered_rows):
            values = [
                str(record[0]),
                str(record[1]),
                str(record[4]),
                str(record[2]),
                str(record[3]),
                self.format_bytes(record[5]),
                f"{record[6]:.3f} 秒",
                str(record[7]),
            ]

            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                # 「成功（スキップあり）」は結果欄を注意色で表示する。
                if column == 2 and record[4] == RESULT_SUCCESS_WITH_SKIPS:
                    item.setForeground(QColor("#b36b00"))
                self.table.setItem(row_number, column, item)

        self.table.blockSignals(False)
        self.table.setUpdatesEnabled(True)

        if self.filtered_rows:
            self.table.selectRow(0)
            self.show_selected_details(0, 0, -1, -1)
        else:
            self.detail.setPlainText(
                "条件に一致するコピー履歴はありません。"
            )

    def export_csv(self):
        """Export currently filtered history records to a CSV file."""
        if not self.filtered_rows:
            QMessageBox.information(
                self,
                "CSV出力",
                "出力できる履歴がありません。"
            )
            return

        filename, _ = QFileDialog.getSaveFileName(
            self,
            "コピー履歴をCSV形式で保存",
            str(Path.home() / "コピー履歴.csv"),
            "CSVファイル (*.csv)"
        )

        if not filename:
            return

        if not filename.lower().endswith(".csv"):
            filename += ".csv"

        headers = [
            "ID",
            "日時",
            "結果",
            "コピー元",
            "コピー先",
            "転送量(bytes)",
            "所要時間(秒)",
            "検証",
            "詳細",
        ]

        try:
            with open(
                filename,
                "w",
                encoding="utf-8-sig",
                newline=""
            ) as file:
                writer = csv.writer(file)
                writer.writerow(headers)

                for record in self.filtered_rows:
                    writer.writerow([
                        record[0],
                        record[1],
                        record[4],
                        record[2],
                        record[3],
                        record[5],
                        format_elapsed_for_csv(record[6]),
                        record[7],
                        record[8],
                    ])

            QMessageBox.information(
                self,
                "CSV出力完了",
                f"{len(self.filtered_rows):,} 件の履歴を保存しました。\n"
                f"保存先:\n{filename}"
            )

        except Exception as exc:
            QMessageBox.critical(
                self,
                "CSV出力エラー",
                f"CSVファイルを保存できませんでした。\n{exc}"
            )

    def show_selected_details(
        self, current_row, current_column, previous_row, previous_column
    ):
        if current_row < 0 or current_row >= len(self.filtered_rows):
            return

        record = self.filtered_rows[current_row]
        self.update_retry_button(record[0])
        self.detail.setPlainText(
            f"履歴ID: {record[0]}\n"
            f"日時: {record[1]}\n"
            f"結果: {record[4]}\n"
            f"コピー元: {record[2]}\n"
            f"コピー先: {record[3]}\n"
            f"転送量: {self.format_bytes(record[5])}\n"
            f"所要時間: {record[6]:.3f} 秒\n"
            f"検証: {record[7]}\n"
            f"詳細:\n{record[8]}"
        )


    def update_retry_button(self, history_id=None):
        rows = load_unreadable(history_id) if history_id is not None else []
        if rows:
            self._retry_candidates = rows
            self.retry_button.setText(f"この履歴の読めなかったファイルを再挑戦（{len(rows):,} 件）")
        else:
            self._retry_candidates = load_unreadable()
            self.retry_button.setText(
                f"読めなかったファイルを再挑戦（すべて {len(self._retry_candidates):,} 件）")
        self.retry_button.setEnabled(bool(self._retry_candidates))

    def request_retry(self):
        if not self._retry_candidates:
            return
        self.retry_rows = list(self._retry_candidates)
        self.accept()


NAUTILUS_SCRIPTS_DIR = Path.home() / ".local" / "share" / "nautilus" / "scripts"
NAUTILUS_SCRIPT_NAME = "UltraCopy でコピー"
NAUTILUS_SCRIPT_MARKER = "# UltraCopy right-click script"
INSTALLED_DIR = Path("/usr/share/ultracopy")


def launch_command() -> str:
    """右クリックのスクリプトから UltraCopy を起動するコマンド。"""
    here = Path(__file__).resolve()
    if here.parent == INSTALLED_DIR:
        return "ultracopy"  # DEB でインストールした場合
    # ソースから起動している場合は、今使っている Python と main.py をそのまま使う
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(here))}"


def right_click_script_path() -> Path:
    return NAUTILUS_SCRIPTS_DIR / NAUTILUS_SCRIPT_NAME


def right_click_registered() -> bool:
    path = right_click_script_path()
    try:
        return NAUTILUS_SCRIPT_MARKER in path.read_text(encoding="utf-8")
    except OSError:
        return False


def register_right_click() -> Path:
    """ファイルアプリ（Nautilus）の右クリック →「スクリプト」に登録する。"""
    NAUTILUS_SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    path = right_click_script_path()
    if path.exists() and not right_click_registered():
        raise FileExistsError(f"同じ名前の別のスクリプトがあります: {path}")
    path.write_text(
        "#!/bin/sh\n"
        f"{NAUTILUS_SCRIPT_MARKER}\n"
        "# ファイルアプリで選んだ項目を UltraCopy のコピー元に入れて起動する。\n"
        "# UltraCopy の「右クリックメニューから外す」で削除できる。\n"
        f"exec {launch_command()} \"$@\"\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def unregister_right_click() -> None:
    if right_click_registered():
        right_click_script_path().unlink()


def paths_from_command_line(arguments: list[str]) -> list[Path]:
    """起動時に渡されたコピー元（右クリックのスクリプトなどから）。

    ファイルアプリのスクリプトでは、選んだ項目の完全なパスが環境変数
    NAUTILUS_SCRIPT_SELECTED_FILE_PATHS に1行ずつ入っているので、それを優先する。
    """
    selected = os.environ.get("NAUTILUS_SCRIPT_SELECTED_FILE_PATHS", "")
    candidates = [line for line in selected.split("\n") if line] or arguments
    paths = []
    for text in candidates:
        if text.startswith("file://"):
            text = QUrl(text).toLocalFile()
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        if path.exists() or path.is_symlink():
            paths.append(path)
    return paths


class DropLineEdit(QLineEdit):
    """フォルダーをドラッグ＆ドロップすると、そのパスが入る入力欄（コピー先用）。"""

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)

    def _folder(self, event):
        urls = event.mimeData().urls() if event.mimeData().hasUrls() else []
        if len(urls) == 1 and urls[0].isLocalFile():
            path = Path(urls[0].toLocalFile())
            if path.is_dir():
                return path
        return None

    def dragEnterEvent(self, event):
        if self._folder(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        folder = self._folder(event)
        if folder:
            self.setText(str(folder))
            event.acceptProposedAction()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"UltraCopy for Ubuntu {APP_VERSION}")
        self.resize(960, 900)
        self.setAcceptDrops(True)
        self.worker = None
        self.scanner = None
        self._finished_bytes = 0
        self._item_sizes = []
        self._queue_started_at = 0.0
        self._closing = False
        # 待ち行列
        self._queue: list[Path] = []
        self._queue_total = 0
        self._queue_index = 0
        self._cancel_queue = False
        self._results = []  # (コピー元, 結果, メッセージ, 公開先)
        self._last_message = ""
        self._run_settings = {}

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        title = QLabel("UltraCopy for Ubuntu")
        title.setStyleSheet("font-size: 23px; font-weight: bold;")
        subtitle = QLabel(f"Ver.{APP_VERSION} — 検証付きの安全なコピー・移動")
        root.addWidget(title)
        root.addWidget(subtitle)

        paths = QGroupBox("コピー設定")
        grid = QGridLayout(paths)

        self.source_list = QListWidget()
        self.source_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.source_list.setMinimumHeight(96)
        self.source_list.setToolTip("ファイルやフォルダーを、ここにドラッグ＆ドロップして追加できます")
        source_hint = QLabel("ファイルやフォルダーを、このウィンドウにドラッグ＆ドロップしても追加できます。")
        source_hint.setStyleSheet("color: #666;")
        source_buttons = QVBoxLayout()
        add_files_btn = QPushButton("ファイルを追加…")
        add_folder_btn = QPushButton("フォルダーを追加…")
        self.remove_btn = QPushButton("選んだ項目を外す")
        self.clear_btn = QPushButton("すべて外す")
        add_files_btn.clicked.connect(self.add_files)
        add_folder_btn.clicked.connect(self.add_folder)
        self.remove_btn.clicked.connect(self.remove_selected_sources)
        self.clear_btn.clicked.connect(self.clear_sources)
        for button in (add_files_btn, add_folder_btn, self.remove_btn, self.clear_btn):
            source_buttons.addWidget(button)
        source_buttons.addStretch()
        self._source_buttons = (add_files_btn, add_folder_btn, self.remove_btn, self.clear_btn)

        self.dest_edit = DropLineEdit()
        self.dest_edit.setPlaceholderText("コピー先の親フォルダー（フォルダーをドラッグ＆ドロップしても指定できます）")
        dest_btn = QPushButton("コピー先を選択…")
        dest_btn.clicked.connect(self.choose_dest)
        self._dest_btn = dest_btn

        grid.addWidget(QLabel("コピー元"), 0, 0, Qt.AlignmentFlag.AlignTop)
        grid.addWidget(self.source_list, 0, 1)
        grid.addLayout(source_buttons, 0, 2)
        grid.addWidget(source_hint, 1, 1, 1, 2)
        grid.addWidget(QLabel("コピー先"), 2, 0)
        grid.addWidget(self.dest_edit, 2, 1)
        grid.addWidget(dest_btn, 2, 2)
        self.verify_check = QCheckBox("コピー後にSHA-256でデータを検証する（推奨）")
        self.verify_check.setChecked(True)
        grid.addWidget(self.verify_check, 3, 1, 1, 2)
        self.move_check = QCheckBox(
            "移動する（コピーと検証が成功した項目だけ、コピー元から削除する）"
        )
        self.move_check.toggled.connect(self.move_toggled)
        grid.addWidget(self.move_check, 4, 1, 1, 2)
        self.writable_check = QCheckBox(
            "CD/DVD など書き込めない場所からコピーするときは、コピー先を書き換えられるようにする（鍵付きにしない）"
        )
        self.writable_check.setChecked(True)
        grid.addWidget(self.writable_check, 5, 1, 1, 2)
        self.rescue_check = QCheckBox(
            "救出モード: 読めないファイルは飛ばして、読める分だけコピーする（傷んだ CD/DVD 向け）"
        )
        self.rescue_check.setToolTip(
            "読み取りエラー（Errno 5）のファイルだけを飛ばし、残りはふつうどおりコピー・検証します。\n"
            "飛ばしたファイルは、完了メッセージとコピー履歴に一覧で出ます。移動では使えません。")
        grid.addWidget(self.rescue_check, 6, 1, 1, 2)
        root.addWidget(paths)

        # ファイルの種類で絞り込む
        self.filter_box = QGroupBox("ファイルの種類で絞り込む（フォルダーの中から、選んだ種類のファイルだけを集める）")
        self.filter_box.setCheckable(True)
        self.filter_box.setChecked(False)
        fl = QGridLayout(self.filter_box)
        types_row = QHBoxLayout()
        self.type_checks = {}
        for name, extensions in FILE_TYPE_GROUPS.items():
            check = QCheckBox(name)
            check.setToolTip(" ".join(f".{e}" for e in extensions))
            self.type_checks[name] = check
            types_row.addWidget(check)
        self.extra_ext_edit = QLineEdit()
        self.extra_ext_edit.setPlaceholderText("その他の拡張子（例: zip, iso）")
        types_row.addWidget(self.extra_ext_edit, 1)
        fl.addWidget(QLabel("種類"), 0, 0)
        fl.addLayout(types_row, 0, 1)
        self.layout_flat = QRadioButton("1つのフォルダーにまとめる（同じ名前は「名前 (2)」にして、上書きしない）")
        self.layout_keep = QRadioButton("元のフォルダー構成を保つ（対象のファイルがないフォルダーは作らない）")
        self.layout_flat.setChecked(True)
        fl.addWidget(QLabel("並べ方"), 1, 0)
        fl.addWidget(self.layout_flat, 1, 1)
        fl.addWidget(self.layout_keep, 2, 1)
        self.remove_empty_check = QCheckBox(
            "移動で空になったサブフォルダーを削除する（選んだフォルダー自体と、もともと空のフォルダーは残す）"
        )
        fl.addWidget(self.remove_empty_check, 3, 1)
        fl.addWidget(QLabel("サブフォルダーの中も探します。対象外のファイルはそのまま残ります。"), 4, 1)
        self.filter_box.toggled.connect(self.update_filter_controls)
        root.addWidget(self.filter_box)
        self.update_filter_controls()

        actions = QHBoxLayout()
        self.start_btn = QPushButton("コピー開始")
        self.pause_btn = QPushButton("一時停止")
        self.resume_btn = QPushButton("再開")
        self.cancel_btn = QPushButton("中止")
        self.pause_btn.setEnabled(False)
        self.resume_btn.setEnabled(False)
        self.cancel_btn.setEnabled(False)
        self.start_btn.clicked.connect(self.start_copy)
        self.pause_btn.clicked.connect(self.pause_copy)
        self.resume_btn.clicked.connect(self.resume_copy)
        self.cancel_btn.clicked.connect(self.cancel_copy)
        for button in (self.start_btn, self.pause_btn, self.resume_btn, self.cancel_btn):
            button.setMinimumHeight(38)
            actions.addWidget(button)
        root.addLayout(actions)

        history_row = QHBoxLayout()
        self.history_btn = QPushButton("コピー履歴を表示")
        self.history_btn.setMinimumHeight(34)
        self.history_btn.clicked.connect(self.show_history)
        self.right_click_btn = QPushButton()
        self.right_click_btn.setMinimumHeight(34)
        self.right_click_btn.clicked.connect(self.toggle_right_click)
        self.update_right_click_button()
        self.compare_btn = QPushButton("バックアップ照合")
        self.compare_btn.setMinimumHeight(34)
        self.compare_btn.setToolTip("コピー元とバックアップを見比べて、足りないファイルなどを探します。")
        self.compare_btn.clicked.connect(self.show_compare)
        history_row.addWidget(self.history_btn)
        history_row.addWidget(self.compare_btn)
        history_row.addWidget(self.right_click_btn)
        history_row.addStretch()
        root.addLayout(history_row)

        status = QGroupBox("進捗")
        sg = QGridLayout(status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.status_label = QLabel("待機中")
        # まとめてコピーするときの「今の項目」の進み具合
        self.item_label = QLabel("")
        self.item_label.setVisible(False)
        self.speed_label = QLabel("速度: —")
        self.bytes_label = QLabel("転送量: —")
        self.eta_label = QLabel("残り時間: —")
        sg.addWidget(self.progress, 0, 0, 1, 3)
        sg.addWidget(self.status_label, 1, 0, 1, 3)
        sg.addWidget(self.item_label, 2, 0, 1, 3)
        sg.addWidget(self.speed_label, 3, 0)
        sg.addWidget(self.bytes_label, 3, 1)
        sg.addWidget(self.eta_label, 3, 2)
        root.addWidget(status)

        root.addWidget(QLabel("処理ログ"))
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        root.addWidget(self.log_view, 1)
        note = QLabel(
            "安全機能: 同名の項目は、どうするか尋ねます（黙って上書きしません）。"
            "コピー先の一時領域にコピーして SHA-256 で検証し、"
            "ディスクへの書き込みを確定してから公開します。中止・エラー時は一時領域を自動で片付けます。"
            "移動では、検証の後に変更されていない項目だけをコピー元から削除します。"
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #8a5a00;")
        root.addWidget(note)
        self.load_settings()

    # ---- 設定を覚える --------------------------------------------------
    # 移動は、うっかり元を消さないよう、覚えずに毎回オフで始める。

    def load_settings(self) -> None:
        data = load_settings_file()
        for key, box in (("verify", self.verify_check), ("writable_from_readonly", self.writable_check),
                         ("rescue", self.rescue_check)):
            if isinstance(data.get(key), bool):
                box.setChecked(data[key])
        destination = data.get("destination")
        if isinstance(destination, str) and destination and Path(destination).is_dir():
            self.dest_edit.setText(destination)

    def save_settings(self) -> None:
        save_settings_file({
            "verify": self.verify_check.isChecked(),
            "writable_from_readonly": self.writable_check.isChecked(),
            "rescue": self.rescue_check.isChecked(),
            "destination": self.dest_edit.text().strip(),
        })

    # ---- コピー元の一覧 ----------------------------------------------

    def source_paths(self) -> list[Path]:
        return [Path(self.source_list.item(i).data(Qt.ItemDataRole.UserRole))
                for i in range(self.source_list.count())]

    def add_sources(self, paths) -> int:
        """コピー元を一覧に加える（同じものは重複させない）。加えた数を返す。"""
        existing = {str(p) for p in self.source_paths()}
        added = 0
        for path in paths:
            path = Path(os.path.abspath(Path(path).expanduser()))
            if str(path) in existing:
                continue
            label = f"📁 {path}" if path.is_dir() and not path.is_symlink() else f"📄 {path}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            self.source_list.addItem(item)
            existing.add(str(path))
            added += 1
        return added

    def add_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "コピー元のファイルを選択（複数選べます）")
        self.add_sources(paths)

    def add_folder(self):
        path = QFileDialog.getExistingDirectory(self, "コピー元のフォルダーを選択")
        if path:
            self.add_sources([path])

    def remove_selected_sources(self):
        for item in self.source_list.selectedItems():
            self.source_list.takeItem(self.source_list.row(item))

    def clear_sources(self):
        self.source_list.clear()

    @staticmethod
    def _dropped_paths(event) -> list[Path]:
        if not event.mimeData().hasUrls():
            return []
        return [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]

    def dragEnterEvent(self, event):
        if self._dropped_paths(event) and self.start_btn.isEnabled():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        paths = self._dropped_paths(event)
        if paths and self.start_btn.isEnabled():
            added = self.add_sources(paths)
            self.append_log(f"ドラッグ＆ドロップでコピー元を {added} 件追加しました。")
            event.acceptProposedAction()

    def choose_dest(self):
        path = QFileDialog.getExistingDirectory(self, "コピー先フォルダーを選択")
        if path:
            self.dest_edit.setText(path)

    def move_toggled(self, checked):
        # 移動では、検証に合格したことを確かめてから元を削除するため、検証は必須。
        if checked:
            self.verify_check.setChecked(True)
        self.verify_check.setEnabled(not checked)
        if hasattr(self, "rescue_check"):
            if checked:
                self.rescue_check.setChecked(False)
            self.rescue_check.setEnabled(not checked)
        self.start_btn.setText("移動開始" if checked else "コピー開始")
        if hasattr(self, "remove_empty_check"):
            self.update_filter_controls()

    def update_filter_controls(self, *args):
        # 空フォルダーの削除は、絞り込んで移動するときだけ意味がある
        enabled = self.filter_box.isChecked() and self.move_check.isChecked()
        self.remove_empty_check.setEnabled(enabled)
        if not enabled:
            self.remove_empty_check.setChecked(False)

    def current_file_filter(self):
        """画面の設定から絞り込みを作る。絞り込まないなら None、種類が空なら False。"""
        if not self.filter_box.isChecked():
            return None
        extensions, labels = set(), []
        for name, check in self.type_checks.items():
            if check.isChecked():
                extensions |= set(FILE_TYPE_GROUPS[name])
                labels.append(name)
        extra = parse_extensions(self.extra_ext_edit.text())
        if extra:
            extensions |= extra
            labels.append("その他")
        if not extensions:
            return False
        return FileFilter(extensions, "・".join(labels))

    # ---- 右クリックメニュー ------------------------------------------

    def update_right_click_button(self):
        self.right_click_btn.setText(
            "右クリックメニューから外す" if right_click_registered()
            else "ファイルアプリの右クリックに登録"
        )

    def toggle_right_click(self):
        try:
            if right_click_registered():
                unregister_right_click()
                QMessageBox.information(
                    self, "右クリックメニュー",
                    "ファイルアプリの右クリックメニューから外しました。")
            else:
                register_right_click()
                QMessageBox.information(
                    self, "右クリックメニュー",
                    "登録しました。\n\nファイルアプリでファイルやフォルダーを選んで右クリックし、"
                    "「スクリプト」→「UltraCopy でコピー」を選ぶと、"
                    "それをコピー元に入れた状態で UltraCopy が開きます。\n\n"
                    "メニューに出ないときは、ファイルアプリを一度閉じて開き直してください。")
        except OSError as exc:
            QMessageBox.warning(self, "右クリックメニュー", f"設定できませんでした: {exc}")
        self.update_right_click_button()

    # ---- 表示 ----------------------------------------------------------

    def show_compare(self):
        sources = self.source_paths()
        source = str(sources[0]) if sources else ""
        backup = ""
        dest = self.dest_edit.text().strip()
        if sources and dest:
            candidate = Path(dest).expanduser() / sources[0].name
            backup = str(candidate) if candidate.is_dir() else dest
        dialog = CompareDialog(self, source, backup)
        dialog.exec()
        if dialog.copy_pairs:
            rows = [(None, None, str(src), str(parent)) for src, parent in dialog.copy_pairs]
            self.start_retry(rows, title="バックアップに足りないファイルのコピー")

    def show_history(self):
        dialog = HistoryDialog(self)
        dialog.exec()
        if dialog.retry_rows:
            self.start_retry(dialog.retry_rows)

    def append_log(self, message):
        self.log_view.append(message)
        # 常に最新の行が見えるようにする
        bar = self.log_view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def overall_amounts(self, item_done=0, item_total=None):
        """全体の (済んだバイト数, 合計バイト数) を返す。

        終わった項目は実際に運んだ量で数える（スキップは 0、エラーは途中まで）。
        今の項目と、まだの項目は見積もり（今の項目はコピー側で数えた量）を使う。
        """
        current = self._queue_index - 1
        sizes = self._item_sizes
        if item_total is None:
            item_total = sizes[current] if 0 <= current < len(sizes) else 0
        pending = sum(sizes[current + 1:]) if current + 1 < len(sizes) else 0
        done = self._finished_bytes + item_done
        return done, self._finished_bytes + max(item_total, item_done) + pending

    def update_progress(self, done, total, speed, current):
        multi = self._queue_total > 1
        if multi:
            all_done, all_total = self.overall_amounts(done, total)
        else:
            all_done, all_total = done, total
        percent = all_done * 100 / all_total if all_total > 0 else 100.0
        self.progress.setValue(min(1000, int(percent * 10)))
        self.speed_label.setText(f"速度: {self.format_size(speed)}/秒")
        self.bytes_label.setText(
            f"転送量: {self.format_size(all_done)} / {self.format_size(all_total)}")
        if multi:
            item_percent = done * 100 / total if total > 0 else 100.0
            self.status_label.setText(
                f"全体 {percent:.1f}%（{self._queue_index}/{self._queue_total} 件目）")
            self.item_label.setText(
                f"今の項目: {item_percent:.1f}%（{self.format_size(done)} / "
                f"{self.format_size(total)}）  |  {current}")
            # 全体の残り時間は、始めてからの平均（検証の時間も含む）で見積もる
            elapsed = time.monotonic() - self._queue_started_at
            rate = all_done / elapsed if elapsed > 0 and all_done > 0 else 0
        else:
            self.status_label.setText(f"{percent:.1f}%  |  {current}")
            rate = speed
        remaining = max(all_total - all_done, 0)
        self.eta_label.setText(f"残り時間: {self.format_time(remaining / rate) if rate > 0 else '計算中'}")

    @staticmethod
    def format_size(value):
        value = float(value)
        for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
            if value < 1024 or unit == "TiB":
                return f"{value:.1f} {unit}"
            value /= 1024
        return f"{value:.1f} TiB"

    @staticmethod
    def format_time(seconds):
        seconds = int(seconds)
        h, rem = divmod(seconds, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    # ---- 開始前の確認 --------------------------------------------------

    def _check_sources(self, sources, destination):
        """コピーできない項目の説明の一覧を返す。"""
        problems = []
        for source in sources:
            if not source.exists() and not source.is_symlink():
                problems.append(f"・見つかりません: {source}")
                continue
            try:
                if source.resolve() == destination.resolve():
                    problems.append(f"・コピー先と同じです: {source}")
                elif source.is_dir() and destination.resolve().is_relative_to(source.resolve()):
                    problems.append(f"・コピー先がこのフォルダーの中にあります: {source}")
            except OSError as exc:
                problems.append(f"・確認できません: {source}（{exc}）")
        return problems

    def start_retry(self, rows, title: str = "読めなかったファイルの再挑戦") -> None:
        """救出モードで読めなかったファイルを、本来のコピー先へもう一度コピーする。"""
        if self.worker is not None and self.worker.isRunning():
            return
        found = [(row_id, Path(src), Path(parent)) for row_id, _, src, parent in rows
                 if os.path.lexists(src)]
        missing_parent = []
        for _, _, parent in found:
            if not parent.is_dir():
                # 絞り込みで空のフォルダーを作らなかった場合など。ここで作る。
                try:
                    parent.mkdir(parents=True, exist_ok=True)
                except OSError:
                    missing_parent.append(parent)
        if not found:
            QMessageBox.warning(
                self, "コピー元が見つかりません",
                f"コピーするファイル {len(rows):,} 件のコピー元が見つかりません。\n"
                "ディスク（CD/DVD など）を入れて、ファイルアプリで開いてから、もう一度お試しください。\n"
                "（ディスクの名前が前と同じなら、同じ場所に現れます）")
            return
        if missing_parent:
            QMessageBox.warning(self, "コピー先のフォルダーがありません",
                                "本来のコピー先のフォルダーが見つからないものがあります。\n"
                                + "\n".join(f"・{p}" for p in missing_parent[:SKIP_MESSAGE_LIMIT]))
            return
        self._retry_rows = {str(src): row_id for row_id, src, _ in found if row_id is not None}
        self._conflict_all = None
        self._run_settings = {
            "destination": found[0][2], "verify": self.verify_check.isChecked(),
            "conflict": CONFLICT_STOP, "move": False, "file_filter": None,
            "layout": LAYOUT_KEEP, "remove_empty_dirs": False,
            "writable_from_readonly": self.writable_check.isChecked(), "rescue": False,
        }
        self.append_log(
            f"──── {time.strftime('%Y-%m-%d %H:%M:%S')}  {title}"
            f"（{len(found)} 件"
            + (f"、コピー元が見つからない {len(rows) - len(found)} 件は除く" if len(found) < len(rows) else "")
            + "） ────")
        self._begin_queue([(src, parent) for _, src, parent in found])

    def _decide_conflict(self, source: Path, settings) -> str | None:
        """この項目のコピー先に同名があれば、扱いを決める（尋ねる）。中止なら None。"""
        chosen = getattr(self, "_conflict_all", None)
        destination = settings["destination"]
        file_filter = settings["file_filter"]
        flat = (file_filter and settings["layout"] == LAYOUT_FLAT
                and source.is_dir() and not source.is_symlink())
        target = destination / source.name
        if flat or not os.path.lexists(target):
            # 同名なし。コピー中に同名ができたときは、選んであればその扱いにする。
            return chosen or settings["conflict"]
        if chosen is not None:
            return chosen
        self._conflict_context = (source, target)
        answer = self._ask_conflict_mode([source.name])
        if isinstance(answer, tuple):
            mode, apply_all = answer
        else:
            mode, apply_all = answer, True
        if mode is not None and apply_all:
            self._conflict_all = mode
            self.append_log(f"同名の項目は、残りもすべて「{CONFLICT_LABELS.get(mode, mode)}」にします。")
        return mode

    def _ask_conflict_mode(self, conflicts):
        """同名の項目があるときの扱いを尋ねる。(扱い, 残りもすべて同じにするか) を返す。中止なら扱いは None。"""
        source, target = getattr(self, "_conflict_context", (None, None))
        is_dir = target is not None and target.is_dir() and not target.is_symlink()
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("同名の項目があります")
        detail = ""
        if source is not None:
            detail = (f"\n\n既存：{describe_item_for_conflict(target)}"
                      f"\nコピー元：{describe_item_for_conflict(source)}")
        remaining = len(self._queue)
        box.setText(
            f"コピー先に同じ名前の{'フォルダー' if is_dir else '項目'}があります。\n"
            f"{conflicts[0]}{detail}\n\nどうしますか？"
        )
        if is_dir:
            box.setInformativeText("「上書き」はフォルダーを統合します。中の同じ名前のファイルは"
                                   "コピー元のもので置き換え、ほかのファイルはそのまま残します。")
        overwrite = box.addButton("上書きする" if not is_dir else "統合して上書き",
                                  QMessageBox.ButtonRole.AcceptRole)
        rename = box.addButton("名前を変えてコピー（例: 写真 (2).jpg）", QMessageBox.ButtonRole.AcceptRole)
        skip = box.addButton("コピーしない", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("中止", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(rename)
        apply_all = None
        if remaining:
            apply_all = QCheckBox(f"このあと同じ名前の項目があったときも、すべて同じようにする（残り {remaining} 件）")
            box.setCheckBox(apply_all)
        box.exec()
        clicked = box.clickedButton()
        mode = {id(overwrite): CONFLICT_OVERWRITE, id(rename): CONFLICT_RENAME,
                id(skip): CONFLICT_SKIP}.get(id(clicked))
        return mode, bool(apply_all is not None and apply_all.isChecked())

    def start_copy(self):
        sources = self.source_paths()
        dst_text = self.dest_edit.text().strip()
        if not sources or not dst_text:
            QMessageBox.warning(self, "入力不足", "コピー元とコピー先を指定してください。")
            return
        destination = Path(dst_text).expanduser()
        if not destination.is_dir():
            QMessageBox.warning(self, "コピー先エラー", "コピー先には既存のフォルダーを指定してください。")
            return
        file_filter = self.current_file_filter()
        if file_filter is False:
            QMessageBox.warning(self, "種類を選んでください",
                                "「ファイルの種類で絞り込む」がオンです。写真・動画などの種類を選ぶか、"
                                "拡張子を入力してください。")
            return
        layout = LAYOUT_FLAT if self.layout_flat.isChecked() else LAYOUT_KEEP
        problems = self._check_sources(sources, destination)
        if problems:
            QMessageBox.warning(self, "コピー元エラー",
                                "次の項目はコピーできません。一覧から外してください。\n\n"
                                + "\n".join(problems))
            return

        # 同名の項目があるかは、項目ごとにコピーを始める直前に確かめて尋ねる
        # （一覧の中で名前が重なるものは、先の項目をコピーした後で同名になるため）。
        conflict_mode = CONFLICT_STOP
        self._conflict_all = None

        move = self.move_check.isChecked()
        if move:
            what = (f"選んだ種類（{file_filter.describe()}）のファイルだけを移動します。"
                    + ("空になったサブフォルダーは削除します。" if self.remove_empty_check.isChecked() else "")
                    + "\n\n") if file_filter else ""
            answer = QMessageBox.question(
                self, "移動の確認",
                f"{len(sources)} 件を移動します。\n{what}\n"
                "コピーと SHA-256 検証、ディスクへの書き込み確定がすべて成功した項目だけを、"
                "コピー元から削除します。検証の後に変更された項目は削除せずに残します。\n\n"
                "移動を始めますか？",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        self.offer_stale_staging_cleanup(destination)

        verify_enabled = self.verify_check.isChecked()
        self.append_log(
            f"──── {time.strftime('%Y-%m-%d %H:%M:%S')}  "
            f"{'移動' if move else 'コピー'}開始（{len(sources)} 件） ────"
        )
        self.append_log(
            f"SHA-256設定確認: チェックボックス={'ON' if verify_enabled else 'OFF'}"
        )
        self._run_settings = {
            "destination": destination, "verify": verify_enabled,
            "conflict": conflict_mode, "move": move,
            "file_filter": file_filter or None, "layout": layout,
            "remove_empty_dirs": self.remove_empty_check.isChecked(),
            "writable_from_readonly": self.writable_check.isChecked(),
            "rescue": self.rescue_check.isChecked() and not move,
        }
        if file_filter:
            self.append_log(
                f"絞り込み: {file_filter.describe()} / 並べ方: "
                + ("1つのフォルダーにまとめる" if layout == LAYOUT_FLAT else "元のフォルダー構成を保つ")
            )
        self._retry_rows = {}
        self.save_settings()
        self._begin_queue(sources, file_filter)

    def _begin_queue(self, items, file_filter=None):
        """待ち行列を始める。items はコピー元、または (コピー元, コピー先フォルダー)。"""
        sources = [item[0] if isinstance(item, tuple) else item for item in items]
        self._queue = list(items)
        self._queue_total = len(sources)
        self._queue_index = 0
        self._cancel_queue = False
        self._results = []
        self._finished_bytes = 0
        self._item_sizes = [0] * len(sources)
        self._queue_started_at = time.monotonic()
        self.set_running(True)
        self.progress.setValue(0)
        self.item_label.setText("")
        self.item_label.setVisible(len(sources) > 1)
        if len(sources) > 1:
            # 全体の量を先に数えてから始める
            self.pause_btn.setEnabled(False)
            self.status_label.setText(f"全体の量を計算中…（{len(sources)} 件）")
            self.bytes_label.setText("転送量: —")
            self.eta_label.setText("残り時間: —")
            self.scanner = QueueSizeScanner(
                sources, file_filter.matches if file_filter else None)
            self.scanner.item_sized.connect(self._on_item_sized)
            self.scanner.finished.connect(self._on_scan_finished)
            self.scanner.start()
        else:
            self._start_next()

    def _on_item_sized(self, index, total):
        if 0 <= index < len(self._item_sizes):
            self._item_sizes[index] = total
            known = sum(self._item_sizes[:index + 1])
            self.status_label.setText(
                f"全体の量を計算中…（{index + 1}/{self._queue_total} 件、"
                f"ここまで {self.format_size(known)}）")

    def _on_scan_finished(self):
        scanner = self.scanner
        if scanner is not None:
            scanner.wait()
            self._item_sizes = list(scanner.sizes)
        self.scanner = None
        if self._closing:
            self.close()
            return
        if not self._cancel_queue:
            self.append_log(f"全体の量: {self.format_size(sum(self._item_sizes))}"
                            f"（{self._queue_total} 件）")
            self.pause_btn.setEnabled(True)
        self._queue_started_at = time.monotonic()
        self._start_next()

    # ---- 待ち行列 ------------------------------------------------------

    def _start_next(self):
        if self._cancel_queue or not self._queue:
            self._finish_queue()
            return
        item = self._queue.pop(0)
        self._queue_index += 1
        settings = dict(self._run_settings)
        if isinstance(item, tuple):
            source, settings["destination"] = item
        else:
            source = item
        if self._queue_total > 1:
            self.append_log(f"── [{self._queue_index}/{self._queue_total}] {source}")
        conflict = self._decide_conflict(source, settings)
        if conflict is None:
            # 「中止」: この項目と残りはコピーしない
            self._queue.insert(0, item)
            self._queue_index -= 1
            self._cancel_queue = True
            self.append_log("同名の項目の確認で中止しました。")
            self.status_label.setText("中止しました（同名の項目の確認）")
            self._finish_queue()
            return
        self._last_message = ""
        self.worker = CopyWorker(
            source, settings["destination"], settings["verify"],
            conflict, settings["move"],
            settings["file_filter"], settings["layout"], settings["remove_empty_dirs"],
            settings.get("writable_from_readonly", False),
            settings.get("rescue", False),
        )
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.progress.connect(self.update_progress)
        self.worker.log.connect(self.append_log)
        self.worker.completed.connect(self._on_item_message)
        self.worker.failed.connect(self._on_item_message)
        if self._queue_total > 1:
            all_done, all_total = self.overall_amounts()
            self.progress.setValue(min(1000, int(all_done * 1000 / all_total)) if all_total else 0)
            self.status_label.setText(
                f"全体 {all_done * 100 / all_total if all_total else 0:.1f}%"
                f"（{self._queue_index}/{self._queue_total} 件目）")
            self.item_label.setText(f"今の項目: 準備中…  |  {source.name}")
        else:
            self.progress.setValue(0)
            self.status_label.setText("コピー準備中…")
        self.worker.start()

    def _on_item_message(self, message):
        self._last_message = message
        self.append_log(message.replace("\n", " | "))

    def _on_worker_finished(self):
        worker = self.worker
        # finished はスレッド終了の直前に送られるため、完全終了を待つ。
        if worker is not None:
            worker.wait()
        if self._closing:
            self.close()
            return
        if worker is None:
            return
        outcome = worker.outcome or "error"
        # 全体の進捗: 終わった項目は実際に運んだ量で数える
        self._finished_bytes += worker.done_bytes if outcome != "skipped" else 0
        self._results.append((worker, outcome, self._last_message))
        row_id = getattr(self, "_retry_rows", {}).get(str(worker.source))
        if row_id is not None and outcome == "success":
            # 再挑戦で読めた: 「読めなかったファイル」の一覧から外す
            mark_unreadable_resolved([row_id])
        if outcome == "canceled":
            self._cancel_queue = True
        self._start_next()

    def _finish_queue(self):
        self.set_running(False)
        not_started = len(self._queue)
        self._queue = []
        results = self._results
        if not results:
            return
        if self._queue_total > 1:
            # 終わったら、全体で実際に運んだ量を出す
            self.item_label.setText("")
            self.item_label.setVisible(False)
            self.bytes_label.setText(f"転送量: {self.format_size(self._finished_bytes)}（全体）")
            self.eta_label.setText(
                f"かかった時間: {self.format_time(time.monotonic() - self._queue_started_at)}")
        # 終わった項目（成功・スキップ）は一覧から外す。エラーや未実施の項目は、
        # やり直せるように残す。
        done = {str(w.source) for w, outcome, _ in results if outcome in ("success", "skipped")}
        for row in reversed(range(self.source_list.count())):
            if self.source_list.item(row).data(Qt.ItemDataRole.UserRole) in done:
                self.source_list.takeItem(row)

        if len(results) == 1 and not not_started:
            self._show_single_result(*results[0])
            return

        labels = {"success": "✓", "skipped": "－", "canceled": "■", "error": "✗"}
        counts = {key: sum(1 for _, o, _ in results if o == key) for key in labels}
        warnings = 0
        lines = []
        for worker, outcome, message in results:
            target = worker.target or (worker.destination_parent / worker.source.name)
            note = ""
            if outcome == "success":
                if worker.unreadable_items:
                    note = f"（読めなかったファイル {len(worker.unreadable_items):,} 件を飛ばしました）"
                    warnings += 1
                elif worker.skipped_items or worker.move_kept or worker.move_kept_dirs:
                    note = "（元に残した項目・コピーしなかった項目あり）"
                    warnings += 1
                elif worker.file_filter is not None:
                    note = f"（{worker.copied_files:,} 件）"
                elif target.name != worker.source.name:
                    note = f"（{target.name} として）"
            elif outcome == "skipped":
                note = ("（対象の種類のファイルなし）" if worker.no_match
                        else "（同名の項目があるためスキップ）")
            elif outcome == "error":
                note = "（エラー: " + message.splitlines()[0][:80] + "）" if message else "（エラー）"
            lines.append(f"{labels[outcome]} {worker.source.name}{note}")
        summary = (
            f"成功 {counts['success']} 件 / スキップ {counts['skipped']} 件 / "
            f"エラー {counts['error']} 件"
            + (f" / 中止 {counts['canceled']} 件" if counts["canceled"] else "")
            + (f" / 未実施 {not_started} 件" if not_started else "")
        )
        shown = "\n".join(lines[:20])
        if len(lines) > 20:
            shown += f"\n… ほか {len(lines) - 20} 件"
        message = f"{summary}\n\n{shown}\n\n各項目の詳しい結果は、処理ログとコピー履歴で確認できます。"
        self.status_label.setText(f"完了: {summary}")
        self.progress.setValue(1000 if counts["success"] == len(results) and not not_started else self.progress.value())
        self.append_log("集計: " + summary)
        if self._closing:
            return
        ok = counts["success"] == len(results) and not not_started and not warnings
        if ok:
            QMessageBox.information(self, "すべて完了", message)
        else:
            QMessageBox.warning(self, "完了（確認が必要な項目あり）", message)

    def _show_single_result(self, worker, outcome, message):
        if outcome in ("success", "skipped"):
            self.progress.setValue(1000)
            skipped = len(worker.skipped_items)
            unreadable = len(worker.unreadable_items)
            kept = len(worker.move_kept) + worker.move_kept_dirs
            if outcome == "skipped":
                self.status_label.setText(
                    "対象の種類のファイルなし" if worker.no_match else "スキップ（同名の項目あり）")
            elif unreadable:
                self.status_label.setText(f"完了（読めなかったファイル {unreadable:,} 件を飛ばしました）")
            elif skipped:
                self.status_label.setText(f"完了（コピーしなかった特殊ファイル {skipped:,} 件）")
            elif kept:
                self.status_label.setText("完了（元に残した項目あり）")
            else:
                self.status_label.setText("完了")
            if self._closing:
                return
            if outcome == "skipped":
                QMessageBox.information(self, "該当なし" if worker.no_match else "スキップ", message)
            elif unreadable:
                QMessageBox.warning(self, "救出コピー完了（読めないファイルあり）", message)
            elif skipped:
                # 見落とさないよう、通常の完了とは別のアイコン（注意）で表示する。
                QMessageBox.warning(self, "コピー完了（一部スキップ）", message)
            elif kept:
                QMessageBox.warning(self, "移動完了（一部を元に残しました）", message)
            else:
                QMessageBox.information(self, "移動完了" if worker.move else "コピー完了", message)
        else:
            self.status_label.setText("停止／エラー")
            if not self._closing:
                QMessageBox.warning(self, "コピー停止", message)

    # ---- 操作 ----------------------------------------------------------

    def pause_copy(self):
        if self.worker and self.worker.isRunning():
            self.worker.pause()
            self.pause_btn.setEnabled(False)
            self.resume_btn.setEnabled(True)
            self.status_label.setText("一時停止中")

    def resume_copy(self):
        if self.worker and self.worker.isRunning():
            self.worker.resume()
            self.pause_btn.setEnabled(True)
            self.resume_btn.setEnabled(False)

    def cancel_copy(self):
        if self.scanner is not None and self.scanner.isRunning():
            self._cancel_queue = True
            self._queue = []
            self.scanner.stop()
            self.status_label.setText("中止しました（まだコピーしていません）")
            return
        if self.worker and self.worker.isRunning():
            answer = QMessageBox.question(
                self, "中止",
                "中止しますか？\n今コピー中の項目は一時領域ごと片付けます。"
                "残りの項目はコピーしません（完了済みの項目はそのまま残ります）。")
            if answer == QMessageBox.StandardButton.Yes:
                self._cancel_queue = True
                self.worker.cancel()
                self.status_label.setText("中止処理中…")

    def set_running(self, running):
        self.start_btn.setEnabled(not running)
        self.pause_btn.setEnabled(running)
        self.resume_btn.setEnabled(False)
        self.cancel_btn.setEnabled(running)
        for widget in (*self._source_buttons, self._dest_btn, self.dest_edit,
                       self.move_check, self.writable_check, self.rescue_check,
                       self.source_list, self.filter_box):
            widget.setEnabled(not running)
        self.verify_check.setEnabled(not running and not self.move_check.isChecked())
        self.rescue_check.setEnabled(not running and not self.move_check.isChecked())

    def offer_stale_staging_cleanup(self, destination: Path):
        """前回の異常終了で残った一時コピー領域があれば、削除を提案する。"""
        try:
            stale = find_stale_staging(destination)
        except OSError:
            return
        if not stale:
            return

        total = sum(size for _, size in stale)
        names = "\n".join(f"・{name}" for name, _ in stale)
        answer = QMessageBox.question(
            self,
            "一時コピー領域の残り",
            "コピー先フォルダーに、以前の強制終了などで残った一時コピー領域が"
            f"{len(stale)}個あります（合計 {self.format_size(total)}）。\n\n"
            f"{names}\n\n"
            "削除しますか？（いま行うコピーには影響しません）",
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.append_log("残っていた一時コピー領域は削除せずに残しました。")
            return

        errors = remove_stale_staging(destination, [name for name, _ in stale])
        if errors:
            QMessageBox.warning(
                self, "一時コピー領域の削除",
                "一部を削除できませんでした。\n" + "\n".join(errors),
            )
        else:
            self.append_log(
                f"残っていた一時コピー領域を{len(stale)}個削除しました。"
            )

    def closeEvent(self, event):
        """コピー中にウィンドウを閉じた場合は、中止と清掃を待ってから終了する。"""
        if not self._closing:
            self.save_settings()
        if self.scanner is not None and self.scanner.isRunning():
            # まだコピーしていない（量を数えているだけ）ので、止めて待つだけでよい
            self._closing = True
            self._cancel_queue = True
            self.scanner.stop()
            self.scanner.wait()
            event.accept()
            return
        if self.worker is None or not self.worker.isRunning():
            event.accept()
            return

        if not self._closing:
            answer = QMessageBox.question(
                self,
                "コピー中",
                "コピー中です。中止して終了しますか？\n"
                "一時コピー領域を清掃してから終了します。",
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._closing = True
            self._cancel_queue = True
            self.worker.cancel()
            self.status_label.setText("中止して終了します…（一時コピー領域を清掃中）")
            self.setEnabled(False)

        # 実際の終了は _on_worker_finished から行う。
        event.ignore()


def main():
    if sys.version_info < (3, 10):
        sys.exit(
            "UltraCopy には Python 3.10 以上が必要です"
            f"（現在: {sys.version.split()[0]}）"
        )
    app = QApplication(sys.argv)
    app.setApplicationName("UltraCopy")
    # DEB でインストールした場合に、ドックやタスクバーに正しいアイコンと名前を
    # 表示するための設定（ultracopy.desktop と対応する）。
    app.setDesktopFileName("ultracopy")
    icon = QIcon.fromTheme("ultracopy")
    if not icon.isNull():
        app.setWindowIcon(icon)
    window = MainWindow()
    # 右クリックのスクリプトなどから渡されたコピー元を一覧に入れる
    window.add_sources(paths_from_command_line(app.arguments()[1:]))
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()

"""Ver.0.10.0：実機報告（写真DVD・Ubuntu DVD のコピー）を受けた改善の確認テスト。

A. 高速コピー（copy_file_range）が使えないお知らせは、1回のコピーにつき1回だけ
   - EXDEV（別のディスクどうし）なら、以降のファイルでは試さない
   - EINVAL などでも、お知らせは1回だけ
B. 同名でスキップした項目・対象なしの項目は、履歴の所要時間を 0 にする
   （前の値が残っていても、とんでもない秒数にならない）
C. 同名でスキップしたとき、既存とコピー元の大きさを並べて示す
   - 大きさが違えば注意を添える。同じなら添えない
D. 読み取りエラー（EIO・ENOMEDIUM）では、ディスクの劣化や ddrescue の案内を出す
   - 例外の原因（__cause__）をたどっても見つける。ほかのエラーには付けない
E. 履歴の CSV の所要時間は小数点以下3桁。件数を選んで読み込める（すべても可）
F. 全体の量の見積もりは途中でやめられる
H. CD/DVD など書き込めない場所からのコピーでは、コピー先を書き換えられるようにする
   （所有者の書き込み権限だけを足す。設定オフ・書き込める場所からのコピーでは権限をそのまま写す）
I. 救出モード: 読めない（EIO）ファイルだけ飛ばして、読める分をコピー・検証して公開する
   - 途中まで書いたコピー先は残さない。一覧を完了メッセージと履歴に出す
   - オフのとき・ディスクが取り出されたとき・ほかのエラーでは、これまでどおり止める
   - 1つのフォルダーにまとめるときも動く。移動では使わない
G. 画面: まとめてコピーのとき、バー・転送量は全体の数字で、今の項目は別の行
   （本物の PySide6 があるときだけ）
"""
from pathlib import Path
import errno
import os
import shutil
import sqlite3
import sys
import tempfile
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import main  # noqa: E402

RESULTS = []


def check(condition, description):
    print(f"[{'PASS' if condition else 'FAIL'}] {description}")
    RESULTS.append(bool(condition))


def run(source, destination, conflict=main.CONFLICT_STOP, file_filter=None, before_run=None):
    worker = main.CopyWorker(source, destination, True, conflict, False, file_filter)
    completed, failed, logs = [], [], []
    worker.completed.connect(completed.append)
    worker.failed.connect(failed.append)
    worker.log.connect(logs.append)
    if before_run:
        before_run(worker)
    worker.run()
    return worker, completed, failed, logs


def last_history():
    with sqlite3.connect(main.DB_PATH) as db:
        return db.execute(
            "SELECT result, elapsed_seconds, details FROM copy_history ORDER BY id DESC LIMIT 1"
        ).fetchone()


def make_files(root, count=5, size=2000):
    root.mkdir(parents=True)
    for i in range(count):
        (root / f"f{i}.bin").write_bytes(os.urandom(size))
    return root


def test_cfr_fallback(base):
    print("\n--- A. 高速コピーが使えないお知らせ ---")
    if not hasattr(os, "copy_file_range"):
        print("[INFO] copy_file_range がない環境のため省略します。")
        return
    for code, label in ((errno.EXDEV, "EXDEV"), (errno.EINVAL, "EINVAL")):
        src = make_files(base / f"a_src_{label}")
        dst = base / f"a_dst_{label}"
        dst.mkdir()
        calls = []

        def fake(*args, code=code, **kwargs):
            calls.append(1)
            raise OSError(code, os.strerror(code))

        with patch.object(os, "copy_file_range", fake):
            worker, completed, failed, logs = run(src, dst)
        notices = [m for m in logs if m.startswith("お知らせ: 高速コピー")]
        check(completed and not failed, f"{label}: 通常の読み書きでコピーが成功する")
        check(len(notices) == 1, f"{label}: お知らせは1回だけ（ファイル5個で {len(notices)} 回）")
        same = all((dst / src.name / p.name).read_bytes() == p.read_bytes() for p in src.iterdir())
        check(same, f"{label}: 中身が一致する")
        if code == errno.EXDEV:
            check(len(calls) == 1, f"EXDEV: 2つ目以降のファイルでは試さない（呼び出し {len(calls)} 回）")
            check("別のディスク" in notices[0], "EXDEV: 理由を分かりやすく書く")
        else:
            check(len(calls) == 5, f"EINVAL: ファイルごとには試す（呼び出し {len(calls)} 回）")


def test_skip_and_elapsed(base):
    print("\n--- B・C. 同名スキップの所要時間と大きさ ---")
    src = base / "b_src"
    src.mkdir()
    (src / "disc.iso").write_bytes(b"a" * 5000)
    dst = base / "b_dst"
    dst.mkdir()
    (dst / "disc.iso").write_bytes(b"a" * 1200)       # 途中までのコピー
    worker, completed, failed, logs = run(
        src / "disc.iso", dst, main.CONFLICT_SKIP,
        before_run=lambda w: setattr(w, "started_at", 1.0))   # 古い値が残っていても
    result, elapsed, details = last_history()
    check(worker.outcome == "skipped" and result == main.RESULT_SKIPPED_EXISTING, "同名の項目はスキップする")
    check(elapsed == 0.0, f"スキップの所要時間は 0 秒（{elapsed}）")
    check("既存：1,200 バイト／コピー元：5,000 バイト" in details, "既存とコピー元の大きさを並べる")
    check("大きさが違います" in details and "大きさが違います" in completed[0], "大きさが違えば注意を添える（履歴・完了メッセージ）")
    check((dst / "disc.iso").stat().st_size == 1200, "既存のファイルには触らない")

    (dst / "same.iso").write_bytes(b"b" * 3000)
    (src / "same.iso").write_bytes(b"c" * 3000)
    run(src / "same.iso", dst, main.CONFLICT_SKIP)
    _, _, details = last_history()
    check("既存：3,000 バイト／コピー元：3,000 バイト" in details and "大きさが違います" not in details,
          "大きさが同じなら注意は付けない")

    folder = src / "写真"
    folder.mkdir()
    (folder / "1.jpg").write_bytes(b"x" * 100)
    (folder / "2.jpg").write_bytes(b"y" * 50)
    (dst / "写真").mkdir()
    (dst / "写真" / "1.jpg").write_bytes(b"x" * 100)
    run(folder, dst, main.CONFLICT_SKIP)
    _, _, details = last_history()
    check("既存：1 件・100 バイト／コピー元：2 件・150 バイト" in details, "フォルダーは件数と合計の大きさで比べる")

    empty = base / "b_none"
    empty.mkdir()
    (empty / "memo.txt").write_text("m")
    photo = main.FileFilter(main.FILE_TYPE_GROUPS["写真"], "写真")
    worker, _, _, _ = run(empty, dst, file_filter=photo,
                          before_run=lambda w: setattr(w, "started_at", 1.0))
    result, elapsed, _ = last_history()
    check(result == main.RESULT_NO_MATCH and elapsed == 0.0, "対象なしの所要時間も 0 秒")

    src2 = make_files(base / "b_ok", 2)
    dst2 = base / "b_ok_dst"
    dst2.mkdir()
    run(src2, dst2)
    result, elapsed, _ = last_history()
    check(result == main.RESULT_SUCCESS and 0 < elapsed < 60, f"成功したコピーの所要時間はふつうに記録する（{elapsed:.3f} 秒）")


def test_read_error(base):
    print("\n--- D. 読み取りエラーの案内 ---")
    src = make_files(base / "d_src", 2, 200_000)

    def scenario(code, label):
        dst = base / f"d_dst_{label}"
        dst.mkdir()

        def bad_copy(self, *args, **kwargs):
            # データ転送の途中でディスクが読めなくなった
            raise OSError(code, os.strerror(code))

        with patch.object(main.CopyWorker, "_copy_range", bad_copy):
            worker, completed, failed, logs = run(src, dst)
        _, _, details = last_history()
        leftover = [p.name for p in dst.iterdir()]
        return worker, failed, details, leftover

    worker, failed, details, leftover = scenario(errno.EIO, "eio")
    check(worker.outcome == "error" and failed, "EIO はエラーになる")
    check("ddrescue" in failed[0] and "劣化" in failed[0], "EIO: 劣化と ddrescue を案内する（画面）")
    check("ddrescue" in details, "EIO: 履歴の詳細にも案内を残す")
    check(leftover == [], "EIO: 一時領域を片付ける")
    if hasattr(errno, "ENOMEDIUM"):
        worker, failed, details, _ = scenario(errno.ENOMEDIUM, "nomedium")
        check("取り出された" in failed[0], "ENOMEDIUM: ディスクの取り出しを案内する")

    wrapped = RuntimeError("wrap")
    wrapped.__cause__ = OSError(errno.EIO, "x")
    check(main.read_failure_errno(wrapped) == errno.EIO, "原因（__cause__）の EIO も見つける")
    check(main.read_failure_errno(OSError(errno.ENOSPC, "x")) is None, "容量不足などには案内を付けない")
    check(main.read_failure_errno(ValueError("x")) is None, "OSError でなければ付けない")


def test_history(base):
    print("\n--- E. 履歴の CSV と件数 ---")
    check(main.format_elapsed_for_csv(0.015517527000156406) == "0.016", "所要時間は小数点以下3桁")
    check(main.format_elapsed_for_csv(29949.538376387) == "29949.538", "大きな値も3桁")
    check(main.format_elapsed_for_csv(None) == "", "値がなければ空欄")
    with sqlite3.connect(main.DB_PATH) as db:
        db.executemany(
            """INSERT INTO copy_history (started_at, source, destination, result, bytes_copied,
               elapsed_seconds, verification, details) VALUES (datetime('now'),?,?,?,?,?,?,?)""",
            [(f"/s{i}", f"/d{i}", "成功", i, 0.1, "x", "") for i in range(700)])
    total = main.count_history()
    check(total >= 700, f"件数を数えられる（{total} 件）")
    check(len(main.load_history()) == 500, "ふだんは新しい500件を読み込む")
    check(len(main.load_history(None)) == total, "「すべて」なら全件を読み込む")
    newest = main.load_history(1)[0][0]
    with sqlite3.connect(main.DB_PATH) as db:
        check(newest == db.execute("SELECT MAX(id) FROM copy_history").fetchone()[0], "新しい順に読み込む")


def test_scan_stop(base):
    print("\n--- F. 全体の量の見積もりを止める ---")
    root = base / "f_src"
    for i in range(5):
        (root / f"d{i}").mkdir(parents=True)
        (root / f"d{i}" / "x").write_bytes(b"1" * 10)
    check(main.scan_source_detail(root)[1] == 50, "ふだんは最後まで数える")
    stopped = False
    try:
        main.scan_source_detail(root, None, lambda: True)
    except main.ScanStopped:
        stopped = True
    check(stopped, "止める指示があれば途中でやめる")
    scanner = main.QueueSizeScanner([root, root / "d0", base / "ない"])
    scanner.run()
    check(scanner.sizes == [50, 10, 0], f"項目ごとの量を数える（{scanner.sizes}）")


def mode_of(path):
    return oct(os.stat(path, follow_symlinks=False).st_mode & 0o7777)


def make_readonly_tree(root):
    (root / "100CANON").mkdir(parents=True)
    (root / "100CANON" / "IMG_0001.JPG").write_bytes(b"jpeg" * 100)
    (root / "readme.txt").write_text("disc")
    os.link(root / "readme.txt", root / "readme_link.txt")
    os.symlink("readme.txt", root / "sym")
    for p in (root / "100CANON" / "IMG_0001.JPG", root / "readme.txt"):
        p.chmod(0o444)
    (root / "100CANON").chmod(0o555)
    root.chmod(0o555)
    return root


def unlock(root):
    for dirpath, dirnames, filenames in os.walk(root):
        os.chmod(dirpath, 0o755)


def test_writable_from_readonly(base):
    print("\n--- H. 書き込めない場所からのコピー ---")
    src = make_readonly_tree(base / "h_src" / "デジカメ１")

    def copy(label, option, readonly):
        dst = base / f"h_dst_{label}"
        dst.mkdir()
        with patch.object(main, "source_is_read_only", lambda path: readonly):
            worker = main.CopyWorker(src, dst, True, writable_from_readonly=option)
            logs = []
            worker.log.connect(logs.append)
            worker.run()
        return worker, dst / src.name, logs

    worker, out, logs = copy("on", True, True)
    check(worker.outcome == "success", "書き込めない場所から、設定オンでコピーが成功する（検証つき）")
    check(mode_of(out) == "0o755" and mode_of(out / "100CANON") == "0o755",
          f"フォルダーは書き込めるようになる（{mode_of(out)}, {mode_of(out / '100CANON')}）")
    check(mode_of(out / "100CANON" / "IMG_0001.JPG") == "0o644" and mode_of(out / "readme.txt") == "0o644",
          "ファイルは所有者だけ書き込めるようになる（0o444 → 0o644）")
    check(os.stat(out / "readme.txt").st_ino == os.stat(out / "readme_link.txt").st_ino,
          "ハードリンクは保たれる")
    check(os.readlink(out / "sym") == "readme.txt", "シンボリックリンクはそのまま")
    check(any("読み取り専用を外す" in m for m in logs), "ログで知らせる")
    (out / "readme.txt").write_text("edit")
    tmp = out / "100CANON" / "new.txt"
    tmp.write_text("x")
    tmp.unlink()
    check(True, "コピー先のファイルを書き換え・フォルダーに追加削除できる")
    unlock(out)

    worker, out, logs = copy("off", False, True)
    check(worker.outcome == "success" and mode_of(out) == "0o555"
          and mode_of(out / "100CANON" / "IMG_0001.JPG") == "0o444",
          "設定オフなら、これまでどおり権限をそのまま写す")
    unlock(out)

    worker, out, logs = copy("rw", True, False)
    check(worker.outcome == "success" and mode_of(out / "readme.txt") == "0o444"
          and not any("読み取り専用を外す" in m for m in logs),
          "書き込める場所からのコピーでは、設定オンでも権限をそのまま写す")
    unlock(out)

    check(main.source_is_read_only(base) is False, "ふつうのディスクは書き込める場所と判定する")
    check(main.source_is_read_only(base / "ない") is False, "存在しない場所は書き込めない扱いにしない")
    if os.geteuid() == 0:
        mnt = base / "h_ro_mount"
        mnt.mkdir()
        if os.system(f"mount -t tmpfs tmpfs '{mnt}' 2>/dev/null") == 0:
            try:
                (mnt / "a.txt").write_text("a")
                (mnt / "a.txt").chmod(0o444)
                os.system(f"mount -o remount,ro '{mnt}'")
                check(main.source_is_read_only(mnt / "a.txt"), "本物の読み取り専用マウントを見分ける（root のときだけ）")
                dst = base / "h_dst_mount"
                dst.mkdir()
                worker = main.CopyWorker(mnt / "a.txt", dst, True, writable_from_readonly=True)
                worker.run()
                check(worker.outcome == "success" and mode_of(dst / "a.txt") == "0o644",
                      "読み取り専用マウントからのコピーで書き込めるようになる（root のときだけ）")
            finally:
                os.system(f"umount '{mnt}'")
    unlock(base / "h_src")


def test_rescue(base):
    print("\n--- I. 救出モード ---")
    src = base / "i_src" / "デジカメ２"
    (src / "京都" / "320CANON").mkdir(parents=True)
    (src / "九州" / "329CANON").mkdir(parents=True)
    for d, names in (("京都/320CANON", ("IMG_1.JPG", "IMG_2_bad.JPG", "IMG_3.JPG")),
                     ("九州/329CANON", ("IMG_4.JPG", "IMG_5_bad.JPG"))):
        for n in names:
            (src / d / n).write_bytes(os.urandom(300_000))
    real_stream = main.CopyWorker._copy_stream

    def flaky(code):
        def stream(self, src_path, dst_path):
            real_stream(self, src_path, dst_path)       # 途中まで（ここでは全部）書いてから
            if "bad" in str(src_path):
                raise OSError(code, os.strerror(code))  # 読み取りエラーになった
        return stream

    def go(label, rescue=True, code=errno.EIO, **kw):
        dst = base / f"i_dst_{label}"
        dst.mkdir()
        with patch.object(main.CopyWorker, "_copy_stream", flaky(code)):
            worker = main.CopyWorker(src if "source" not in kw else kw.pop("source"),
                                     dst, True, rescue=rescue, **kw)
            done, failed = [], []
            worker.completed.connect(done.append)
            worker.failed.connect(failed.append)
            worker.run()
        return worker, dst, done, failed

    worker, dst, done, failed = go("on")
    out = dst / src.name
    check(worker.outcome == "success" and not failed, "救出モード: 読めないファイルがあっても最後まで進む")
    check(sorted(p.name for p in out.rglob("*.JPG")) == ["IMG_1.JPG", "IMG_3.JPG", "IMG_4.JPG"],
          "読めたファイルだけが公開され、途中まで書いたファイルは残らない")
    same = all((out / p.relative_to(src)).read_bytes() == p.read_bytes()
               for p in src.rglob("*.JPG") if "bad" not in p.name)
    check(same, "読めたファイルの中身は一致する（検証済み）")
    check(len(worker.unreadable_items) == 2 and worker.copied_files == 3,
          f"読めなかったファイルを数える（{len(worker.unreadable_items)} 件）")
    check(done and "読めなかったため" in done[0] and "IMG_2_bad.JPG" in done[0],
          "完了メッセージに読めなかったファイルの一覧を出す")
    result, _, details = last_history()
    check(result == main.RESULT_SUCCESS_WITH_SKIPS and "IMG_5_bad.JPG" in details,
          "履歴は「成功（スキップあり）」で、詳細に一覧を残す")
    check(not [p for p in dst.iterdir() if p.name.startswith(main.STAGING_PREFIX)], "一時領域は残らない")

    worker, dst, done, failed = go("off", rescue=False)
    check(worker.outcome == "error" and list(dst.iterdir()) == [],
          "救出モードがオフなら、これまでどおり止めて何も公開しない")
    check(failed and "救出モード" in failed[0], "エラーの案内で救出モードを知らせる")

    if hasattr(errno, "ENOMEDIUM"):
        worker, dst, done, failed = go("nomedium", code=errno.ENOMEDIUM)
        check(worker.outcome == "error", "ディスクが取り出されたときは、救出モードでも止める")
    worker, dst, done, failed = go("nospc", code=errno.ENOSPC)
    check(worker.outcome == "error", "容量不足など、読み取り以外のエラーでは止める")

    photo = main.FileFilter(main.FILE_TYPE_GROUPS["写真"], "写真")
    worker, dst, done, failed = go("flat", file_filter=photo, layout=main.LAYOUT_FLAT)
    check(worker.outcome == "success" and sorted(p.name for p in dst.iterdir())
          == ["IMG_1.JPG", "IMG_3.JPG", "IMG_4.JPG"],
          "1つのフォルダーにまとめるときも、読めたファイルだけを集める")

    mover = main.CopyWorker(src, base, True, move=True, rescue=True)
    check(mover.rescue is False, "移動では救出モードを使わない")


def test_gui(base):
    print("\n--- G. 画面 ---")
    import PySide6
    if not hasattr(PySide6, "__version__"):
        print("[INFO] 本物の PySide6 がない環境のため省略します。")
        return
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import time
    from PySide6.QtWidgets import QApplication, QMessageBox

    shown = []
    saved = {k: getattr(QMessageBox, k) for k in ("information", "warning", "question")}
    QMessageBox.information = staticmethod(lambda p, t, m: shown.append(("information", t, m)))
    QMessageBox.warning = staticmethod(lambda p, t, m: shown.append(("warning", t, m)))
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
    app = QApplication.instance() or QApplication([])
    interval = main.CopyWorker.PROGRESS_INTERVAL
    main.CopyWorker.PROGRESS_INTERVAL = 0.0
    try:
        window = main.MainWindow()
        src = base / "g_src"
        for name, size in (("A", 300_000), ("B", 200_000), ("C", 100_000)):
            make_files(src / name, 1, size)
        dst = base / "g_dst"
        (dst / "B").mkdir(parents=True)
        (dst / "B" / "f0.bin").write_bytes(b"x" * 10)
        window._ask_conflict_mode = lambda conflicts: main.CONFLICT_SKIP
        samples = []
        real_update = window.update_progress

        def spy(*args):
            real_update(*args)
            samples.append((window.status_label.text(), window.item_label.text(),
                            window.bytes_label.text(), window.progress.value()))
        window.update_progress = spy
        real_start = window._start_next

        def start_next():
            real_start()
            if window.worker is not None and window._queue_total > 1:
                window.worker.progress.disconnect()
                window.worker.progress.connect(spy)
        window._start_next = start_next
        window.add_sources([src / "A", src / "B", src / "C"])
        window.dest_edit.setText(str(dst))
        window.start_copy()
        started = time.time()
        while not window.start_btn.isEnabled() and time.time() - started < 60:
            app.processEvents()
            time.sleep(0.005)
        app.processEvents()
        check(window._item_sizes == [300_000, 200_000, 100_000], "始める前に全体の量を数える")
        during_c = [s for s in samples if "3/3" in s[0]]
        check(bool(during_c) and during_c[-1][0].startswith("全体"), "バーの上の行は全体の割合と何件目か")
        check(bool(during_c) and during_c[-1][1].startswith("今の項目:"), "今の項目の進み具合は別の行")
        check(bool(during_c) and "390.6 KiB / 390.6 KiB" in during_c[-1][2],
              f"転送量は全体の数字（スキップ分は除く）: {during_c[-1][2] if during_c else ''}")
        values = [s[3] for s in samples]
        check(values == sorted(values), "全体のバーは戻らない")
        check("390.6 KiB（全体）" in window.bytes_label.text() and not window.item_label.isVisible(),
              "終わったら全体で運んだ量を示す")
        log = window.log_view.toPlainText()
        check("全体の量: 585.9 KiB（3 件）" in log, "全体の量をログに残す")
        check("既存：1 件・10 バイト／コピー元：1 件・200,000 バイト" in log, "スキップした項目の大きさの比較をログに出す")

        # 量を数えている間に中止できる
        window.update_progress = real_update
        dst2 = base / "g_dst2"
        dst2.mkdir()
        window.clear_sources()
        window.add_sources([src / "A", src / "C"])
        window.dest_edit.setText(str(dst2))
        hold = []
        real_scan = main.scan_source_detail

        def slow_scan(source, matches=None, should_stop=None):
            while should_stop is not None and not should_stop() and len(hold) < 2000:
                hold.append(1)
                time.sleep(0.001)
            if should_stop is not None and should_stop():
                raise main.ScanStopped()
            return real_scan(source, matches)
        main.scan_source_detail = slow_scan
        try:
            window.start_copy()
            app.processEvents()
            window.cancel_copy()
            started = time.time()
            while not window.start_btn.isEnabled() and time.time() - started < 30:
                app.processEvents()
                time.sleep(0.005)
            app.processEvents()
        finally:
            main.scan_source_detail = real_scan
        check(list(dst2.iterdir()) == [] and window.start_btn.isEnabled(),
              "量を数えている間に中止すると、何もコピーしない")

        # 履歴画面
        dialog = main.HistoryDialog(window)
        check(dialog.table.rowCount() == 500 and "新しい 500 件" in dialog.count_label.text(),
              "履歴画面: ふだんは新しい500件と全体の件数を示す")
        dialog.limit_combo.setCurrentIndex(dialog.limit_combo.count() - 1)
        check(dialog.table.rowCount() == main.count_history(), "履歴画面: 「すべて」で全件を表示する")
        check(window.writable_check.isChecked(), "「書き換えられるようにする」は最初からオン")
        check(not window.rescue_check.isChecked() and window.rescue_check.isEnabled(),
              "救出モードは最初はオフで、選べる")
        window.move_check.setChecked(True)
        check(not window.rescue_check.isEnabled(), "移動を選ぶと救出モードは選べない")
        window.move_check.setChecked(False)
    finally:
        main.CopyWorker.PROGRESS_INTERVAL = interval
        for key, value in saved.items():
            setattr(QMessageBox, key, value)


def main_test():
    print("=" * 72)
    print("UltraCopy Ver.0.10.0 実機報告を受けた改善の確認テスト")
    print("=" * 72)
    runs = PROJECT_ROOT / "tests" / "file_attributes" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="v0100_", dir=runs))
    main.DATA_DIR = base / "test_data"
    main.DB_PATH = main.DATA_DIR / "history.sqlite3"
    main.init_history_db()
    try:
        test_cfr_fallback(base)
        test_skip_and_elapsed(base)
        test_read_error(base)
        test_history(base)
        test_scan_stop(base)
        test_writable_from_readonly(base)
        test_rescue(base)
        test_gui(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    print("\n" + "=" * 72)
    print(f"結果: {sum(RESULTS)}/{len(RESULTS)} PASS")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main_test())

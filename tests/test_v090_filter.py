"""Ver.0.9.0：ファイルの種類で絞り込んでコピー・移動する機能の確認テスト。

A. 種類の指定（写真などのグループ、拡張子の入力、大文字・小文字）
B. 1つのフォルダーにまとめる
   - サブフォルダーの中も探し、選んだ種類だけを集める
   - 既存のファイルや、集めたもの同士で名前が重なっても上書きせず「名前 (2)」にする
   - 公開の直前に同じ名前のファイルができても上書きしない
C. 元のフォルダー構成を保つ（対象のないフォルダーは作らない）
D. 対象がないとき（フォルダー・ファイル）は何もしない
E. 進捗の合計と空き容量の見積もりは、対象のファイルだけで計算する
F. 絞り込んで移動
   - 対象外のファイルは削除も報告もしない
   - 検証の後に変更・追加された対象のファイルは元に残して報告する
   - 空になったサブフォルダー: 設定がオフなら残す、オンなら今回空になったものだけ削除
     （選んだフォルダー自体と、もともと空のフォルダーは残す）
   - 中止・公開の途中のエラーでは、コピー元を一切削除しない
G. 画面（本物の PySide6 があるときだけ）
"""
from pathlib import Path
import errno
import os
import shutil
import sys
import tempfile
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import main  # noqa: E402

RESULTS = []
PHOTO = main.FileFilter(main.FILE_TYPE_GROUPS["写真"], "写真")


def check(condition, description):
    print(f"[{'PASS' if condition else 'FAIL'}] {description}")
    RESULTS.append(bool(condition))


def run(source, destination, file_filter=PHOTO, layout=main.LAYOUT_FLAT, move=False,
        remove_empty_dirs=False, before_run=None, verify=True):
    worker = main.CopyWorker(source, destination, verify, main.CONFLICT_STOP, move,
                             file_filter, layout, remove_empty_dirs)
    completed, failed, progress = [], [], []
    worker.completed.connect(completed.append)
    worker.failed.connect(failed.append)
    worker.progress.connect(lambda *a: progress.append(a))
    if before_run:
        before_run(worker)
    worker.run()
    return worker, completed, failed, progress


def tree(path):
    path = Path(path)
    return sorted(str(p.relative_to(path)) for p in path.rglob("*"))


def staging_left(destination):
    return [p.name for p in Path(destination).iterdir() if p.name.startswith(main.STAGING_PREFIX)]


def make_source(root):
    (root / "旅行" / "北海道").mkdir(parents=True)
    (root / "旅行" / "沖縄").mkdir()
    (root / "書類").mkdir()
    (root / "もともと空").mkdir()
    (root / "旅行" / "北海道" / "IMG_0001.JPG").write_text("hokkaido")
    (root / "旅行" / "北海道" / "メモ.txt").write_text("memo")
    (root / "旅行" / "沖縄" / "IMG_0001.jpg").write_text("okinawa")
    (root / "書類" / "見積書.pdf").write_text("pdf")
    (root / "top.png").write_text("top")
    os.symlink("top.png", root / "link.png")
    os.mkfifo(root / "pipe.jpg")
    return root


def test_filter_definition():
    print("\n--- A. 種類の指定 ---")
    check(main.parse_extensions("zip, .ISO  *.tar.gz、Jpg") == {"zip", "iso", "tar.gz", "jpg"},
          "拡張子の入力（区切り・先頭の点・大文字）を読み取れる")
    check(PHOTO.matches("a.JPG") and PHOTO.matches("b.heic") and not PHOTO.matches("c.txt"),
          "写真グループは大文字・小文字を区別せずに選ぶ")
    check(not PHOTO.matches(".jpg") and not PHOTO.matches("jpg"), "拡張子だけの名前は選ばない")
    check(main.FileFilter({"tar.gz"}).matches("x.tar.gz"), "点を含む拡張子（tar.gz）も選べる")


def test_flat(base):
    print("\n--- B. 1つのフォルダーにまとめる ---")
    src = make_source(base / "b_src")
    dst = base / "b_dst"
    dst.mkdir()
    (dst / "top.png").write_text("EXISTING")
    worker, completed, failed, _ = run(src, dst)
    check(worker.outcome == "success" and not failed, "完了した")
    check(tree(dst) == ["IMG_0001.JPG", "IMG_0001.jpg", "top (2).png", "top.png"],
          f"写真だけをサブフォルダーの中からも集めた: {tree(dst)}")
    check((dst / "top.png").read_text() == "EXISTING" and (dst / "top (2).png").read_text() == "top",
          "既存のファイルは上書きせず、新しい方を top (2).png にした")
    check(worker.copied_files == 3 and worker.flat_renamed == 1, "件数と名前変更の数が正しい")
    message = completed[0] if completed else ""
    check("ファイル数: 3 件" in message and "まとめた場所" in message, "完了メッセージに件数と場所が出た")
    check(not staging_left(dst), "一時コピー領域が残っていない")
    check(tree(src) == tree(make_source(base / "b_ref")) , "コピーなのでコピー元は変わらない")

    print("  （集めたもの同士で名前が重なる）")
    src2 = base / "b2_src"
    for sub in ("a", "b", "c"):
        (src2 / sub).mkdir(parents=True)
        (src2 / sub / "same.jpg").write_text(sub)
    dst2 = base / "b2_dst"
    dst2.mkdir()
    run(src2, dst2)
    check(tree(dst2) == ["same (2).jpg", "same (3).jpg", "same.jpg"]
          and sorted((dst2 / n).read_text() for n in tree(dst2)) == ["a", "b", "c"],
          "同じ名前の3つが same.jpg / same (2).jpg / same (3).jpg になり、中身も全部ある")

    print("  （公開の直前に同じ名前ができる）")
    dst3 = base / "b3_dst"
    dst3.mkdir()
    original = main.publish_without_overwrite
    state = {"done": False}

    def appear_then_publish(staged, target, *args):
        if not state["done"]:
            state["done"] = True
            (dst3 / "same.jpg").write_text("APPEARED")
        return original(staged, target, *args)

    with patch.object(main, "publish_without_overwrite", appear_then_publish):
        worker, *_ = run(src2, dst3)
    check((dst3 / "same.jpg").read_text() == "APPEARED" and len(tree(dst3)) == 4,
          "直前にできたファイルを上書きせず、別の名前で公開した")


def test_keep(base):
    print("\n--- C. 元のフォルダー構成を保つ ---")
    src = make_source(base / "c_src")
    dst = base / "c_dst"
    dst.mkdir()
    worker, completed, failed, _ = run(src, dst, layout=main.LAYOUT_KEEP)
    check(tree(dst) == ["c_src", "c_src/top.png", "c_src/旅行", "c_src/旅行/北海道",
                        "c_src/旅行/北海道/IMG_0001.JPG", "c_src/旅行/沖縄",
                        "c_src/旅行/沖縄/IMG_0001.jpg"],
          f"写真のあるフォルダーだけが同じ構成で作られた: {tree(dst)}")


def test_no_match(base):
    print("\n--- D. 対象がないとき ---")
    src = base / "d_src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "a.txt").write_text("a")
    dst = base / "d_dst"
    dst.mkdir()
    for layout in (main.LAYOUT_FLAT, main.LAYOUT_KEEP):
        worker, completed, failed, _ = run(src, dst, layout=layout)
        check(worker.outcome == "skipped" and worker.no_match and not tree(dst),
              f"[{layout}] フォルダーに対象がなければ何も作らない")
    worker, *_ = run(src / "sub" / "a.txt", dst)
    check(worker.no_match and not tree(dst), "対象外のファイルを直接選んだ場合も何もしない")
    photo = base / "d_photo.jpg"
    photo.write_text("p")
    worker, *_ = run(photo, dst)
    check(worker.outcome == "success" and (dst / "d_photo.jpg").read_text() == "p",
          "対象のファイルを直接選んだ場合はコピーする")


def test_totals(base):
    print("\n--- E. 進捗の合計と空き容量 ---")
    src = base / "e_src"
    src.mkdir()
    (src / "big.iso").write_bytes(b"x" * 3_000_000)
    (src / "photo.jpg").write_bytes(b"p" * 1000)
    dst = base / "e_dst"
    dst.mkdir()
    worker, completed, failed, progress = run(src, dst)
    check(worker.total_bytes == 1000 and progress and progress[-1][1] == 1000,
          "進捗の合計は対象のファイル（1000 バイト）だけ")

    class Small:
        f_bavail, f_frsize = 2, 4096  # 8 KiB

    dst2 = base / "e_dst2"
    dst2.mkdir()
    with patch.object(main.os, "statvfs", return_value=Small()):
        worker, completed, failed, _ = run(src, dst2)
    check(worker.outcome == "success",
          "対象外の大きなファイルがあっても、空き容量は対象だけで判断する")


def test_move(base):
    print("\n--- F. 絞り込んで移動 ---")
    src = make_source(base / "f_src")
    dst = base / "f_dst"
    dst.mkdir()
    worker, completed, failed, _ = run(src, dst, move=True)
    check(worker.outcome == "success" and worker.move_deleted == 3, "写真3件を移動した")
    check(tree(src) == ["link.png", "pipe.jpg", "もともと空", "旅行", "旅行/北海道",
                        "旅行/北海道/メモ.txt", "旅行/沖縄", "書類", "書類/見積書.pdf"],
          f"対象外のファイル・リンク・特殊ファイルとフォルダーは残した: {tree(src)}")
    check(not worker.move_kept and not worker.skipped_items,
          "対象外のものは「元に残した」とも「スキップ」とも報告しない")
    check(completed and "コピー元から削除: 3 件" in completed[0], "削除した件数を報告した")

    print("  （空になったサブフォルダーを削除する）")
    src = make_source(base / "f2_src")
    dst = base / "f2_dst"
    dst.mkdir()
    worker, completed, *_ = run(src, dst, move=True, remove_empty_dirs=True)
    check(not (src / "旅行" / "沖縄").exists(), "今回空になった 旅行/沖縄 は削除した")
    check((src / "旅行" / "北海道").exists() and (src / "もともと空").exists() and src.exists(),
          "中身が残る 北海道、もともと空のフォルダー、選んだフォルダー自体は残した")
    check(worker.removed_empty_dirs == 1 and "空になったサブフォルダーを削除: 1 個" in completed[0],
          "削除したフォルダーの数を報告した")

    print("  （構成を保って移動し、空になったフォルダーを削除）")
    src = make_source(base / "f3_src")
    dst = base / "f3_dst"
    dst.mkdir()
    worker, *_ = run(src, dst, layout=main.LAYOUT_KEEP, move=True, remove_empty_dirs=True)
    check((dst / "f3_src" / "旅行" / "沖縄" / "IMG_0001.jpg").read_text() == "okinawa"
          and not (src / "旅行" / "沖縄").exists() and (src / "書類" / "見積書.pdf").exists(),
          "構成を保ってコピーし、元では空になったフォルダーだけ削除した")

    print("  （検証の後に変更・追加された写真）")
    src = make_source(base / "f4_src")
    dst = base / "f4_dst"
    dst.mkdir()

    def change_before_delete(worker):
        original = worker._delete_moved_source

        def wrapped(parent_fd):
            (src / "旅行" / "沖縄" / "IMG_0001.jpg").write_text("CHANGED")
            (src / "旅行" / "沖縄" / "new.jpg").write_text("ADDED")
            (src / "書類" / "追加.pdf").write_text("ADDED PDF")
            return original(parent_fd)

        worker._delete_moved_source = wrapped

    worker, completed, *_ = run(src, dst, move=True, remove_empty_dirs=True,
                                before_run=change_before_delete)
    kept = " ".join(worker.move_kept)
    check("IMG_0001.jpg" in kept and "new.jpg" in kept and "追加.pdf" not in kept,
          "変更・追加された写真だけを「元に残した」と報告した（PDF は対象外なので報告しない）")
    check((src / "旅行" / "沖縄" / "IMG_0001.jpg").read_text() == "CHANGED"
          and (src / "旅行" / "沖縄").exists(),
          "変更された写真とそのフォルダーは残した")

    print("  （中止・公開の途中のエラー）")
    src = make_source(base / "f5_src")
    before = tree(src)
    dst = base / "f5_dst"
    dst.mkdir()

    def cancel_on_second(worker):
        original = worker._copy_file

        def wrapped(s, d):
            if Path(str(s)).name == "IMG_0001.jpg":
                worker.cancel()
            return original(s, d)

        worker._copy_file = wrapped

    worker, *_ = run(src, dst, move=True, before_run=cancel_on_second)
    check(worker.outcome == "canceled" and tree(src) == before and not tree(dst),
          "中止したら、コピー元もコピー先も変わらない")

    original = main.publish_without_overwrite
    calls = {"n": 0}

    def fail_second(staged, target, *args):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(errno.EIO, "Input/output error (simulated)")
        return original(staged, target, *args)

    with patch.object(main, "publish_without_overwrite", fail_second):
        worker, completed, failed, _ = run(src, dst, move=True)
    check(worker.outcome == "error" and tree(src) == before,
          "公開の途中でエラーになったら、コピー元を一切削除しない")
    check(len(tree(dst)) == 1 and not staging_left(dst),
          "公開済みの1件は残り、残りは一時領域ごと片付けた")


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
    try:
        window = main.MainWindow()
        a = make_source(base / "g_カメラA")
        b = base / "g_カメラB"
        (b / "DCIM").mkdir(parents=True)
        (b / "DCIM" / "IMG_0001.jpg").write_text("B")
        (b / "DCIM" / "clip.mp4").write_text("v")
        dst = base / "g_dst"
        dst.mkdir()
        window.add_sources([a, b])
        window.dest_edit.setText(str(dst))
        window.filter_box.setChecked(True)
        window.start_copy()
        check(shown and shown[-1][1] == "種類を選んでください", "種類を選ばずに始めると注意が出る")
        window.type_checks["写真"].setChecked(True)
        check(not window.remove_empty_check.isEnabled(), "移動でないときは空フォルダーの設定は使えない")
        window.move_check.setChecked(True)
        check(window.remove_empty_check.isEnabled(), "絞り込んで移動するときは使える")
        window.start_copy()
        started = time.time()
        while not window.start_btn.isEnabled() and time.time() - started < 60:
            app.processEvents()
            time.sleep(0.01)
        app.processEvents()
        check(len(tree(dst)) == 4 and (b / "DCIM" / "clip.mp4").exists()
              and not (b / "DCIM" / "IMG_0001.jpg").exists(),
              "2つのフォルダーから写真だけを1つのフォルダーに移動した（動画は残る）")
        check(shown[-1][1] == "すべて完了" and "（3 件）" in shown[-1][2] and "（1 件）" in shown[-1][2],
              "集計にフォルダーごとの件数が出た")
        window.close()
    finally:
        for key, value in saved.items():
            setattr(QMessageBox, key, value)


def main_test():
    print("=" * 72)
    print("UltraCopy Ver.0.9.0 ファイルの種類で絞り込む機能の確認テスト")
    print("=" * 72)
    runs = PROJECT_ROOT / "tests" / "file_attributes" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="v090_", dir=runs))
    main.DATA_DIR = base / "test_data"
    main.DB_PATH = main.DATA_DIR / "history.sqlite3"
    try:
        test_filter_definition()
        test_flat(base)
        test_keep(base)
        test_no_match(base)
        test_totals(base)
        test_move(base)
        test_gui(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    print("\n" + "=" * 72)
    print(f"結果: {sum(RESULTS)}/{len(RESULTS)} PASS")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main_test())

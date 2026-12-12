"""Ver.0.11.0：同名時の上書き・読めなかった分の再挑戦・バックアップ照合・設定を覚える の確認テスト。

A. 上書き（CopyWorker）
   - ファイルは置き換える。フォルダーは統合し、中の同名ファイルだけ置き換え、ほかは残す
   - 深い階層の統合、ファイルとフォルダーで種類が違うときは名前を変えて置く
   - コピー元とコピー先が同じ場所なら上書きしない。移動でも正しく動く
B. 同名の確認（画面）: 項目ごとに尋ね、「すべて同じようにする」で以降は尋ねない
C. 読めなかった分だけ再挑戦: 本来のコピー先を記録し、あとでその分だけコピーし、済んだら一覧から外す
D. バックアップ照合: 足りない・大きさが違う・中身が違う・種類が違う・読めない・バックアップにだけある
E. 設定を覚える（移動は覚えない）
"""
from pathlib import Path
import errno
import os
import shutil
import sys
import tempfile
import time
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import main  # noqa: E402

RESULTS = []


def check(condition, description):
    print(f"[{'PASS' if condition else 'FAIL'}] {description}")
    RESULTS.append(bool(condition))


def run(source, destination, conflict=main.CONFLICT_OVERWRITE, **kw):
    worker = main.CopyWorker(source, destination, True, conflict, **kw)
    out = []
    worker.completed.connect(out.append)
    worker.failed.connect(out.append)
    worker.run()
    return worker, (out[-1] if out else "")


def staging_left(folder):
    return [p.name for p in folder.iterdir() if p.name.startswith(main.STAGING_PREFIX)]


def test_overwrite(base):
    print("\n--- A. 上書き ---")
    src, dst = base / "a_src", base / "a_dst"
    src.mkdir()
    dst.mkdir()
    (src / "memo.txt").write_text("新しい")
    (dst / "memo.txt").write_text("古い内容です")
    os.utime(dst / "memo.txt", (1, 1))
    worker, message = run(src / "memo.txt", dst)
    check(worker.outcome == "success" and (dst / "memo.txt").read_text() == "新しい",
          "ファイルを置き換える（検証つき）")
    check(worker.overwritten == 1 and "上書きしたファイル: 1 件" in message, "上書きした数を知らせる")
    check(staging_left(dst) == [], "一時領域は残らない")

    album = src / "アルバム"
    (album / "2005" / "京都").mkdir(parents=True)
    (album / "表紙.jpg").write_bytes(b"new-cover")
    (album / "2005" / "京都" / "IMG_1.JPG").write_bytes(b"new-1")
    (album / "2005" / "京都" / "IMG_2.JPG").write_bytes(b"new-2")
    (album / "x").write_bytes(b"file-x")
    old = dst / "アルバム"
    (old / "2005" / "京都").mkdir(parents=True)
    (old / "表紙.jpg").write_bytes(b"old-cover-longer")
    (old / "2005" / "京都" / "IMG_1.JPG").write_bytes(b"old-1")
    (old / "残す.txt").write_text("keep")
    (old / "x").mkdir()
    old_mode = 0o750
    old.chmod(old_mode)
    worker, message = run(album, dst)
    check(worker.outcome == "success", "フォルダーを統合する")
    check((old / "表紙.jpg").read_bytes() == b"new-cover"
          and (old / "2005" / "京都" / "IMG_1.JPG").read_bytes() == b"new-1",
          "中の同名ファイルはコピー元のもので置き換える")
    check((old / "2005" / "京都" / "IMG_2.JPG").read_bytes() == b"new-2", "ないファイルは加える")
    check((old / "残す.txt").read_text() == "keep", "コピー元にないファイルは残す")
    check((old / "x").is_dir() and (old / "x (2)").read_bytes() == b"file-x",
          "ファイルとフォルダーで種類が違うときは、名前を変えて置く")
    check(worker.overwritten == 2 and worker.merge_renamed == 1,
          f"上書き {worker.overwritten} 件・名前を変えた {worker.merge_renamed} 件を数える")
    check(old.stat().st_mode & 0o777 == old_mode, "既存のフォルダーの権限はそのまま")
    check(staging_left(dst) == [], "統合のあと一時領域は残らない")

    deep_src = src / "深い"
    path = deep_src
    for i in range(120):
        path = path / f"d{i % 10}"
    path.mkdir(parents=True)
    (path / "底.txt").write_text("new")
    deep_dst = dst / "深い"
    shutil.copytree(deep_src, deep_dst)
    (deep_dst.joinpath(*path.relative_to(deep_src).parts) / "底.txt").write_text("old")
    worker, _ = run(deep_src, dst)
    check(worker.outcome == "success"
          and (deep_dst.joinpath(*path.relative_to(deep_src).parts) / "底.txt").read_text() == "new",
          "深い階層（120段）でも統合できる")

    worker, message = run(src / "memo.txt", src)
    check(worker.outcome == "error" and "同じ場所" in message
          and (src / "memo.txt").read_text() == "新しい",
          "コピー元とコピー先が同じなら上書きしない")

    (src / "folder_vs_file").mkdir()
    (src / "folder_vs_file" / "a").write_text("a")
    (dst / "folder_vs_file").write_text("file")
    worker, _ = run(src / "folder_vs_file", dst)
    check(worker.outcome == "success" and (dst / "folder_vs_file").read_text() == "file"
          and (dst / "folder_vs_file (2)" / "a").read_text() == "a"
          and (dst / "folder_vs_file (2)").stat().st_mode & 0o700 == 0o700,
          "フォルダーを、同名のファイルの所へ: 名前を変えて置く")

    msrc = base / "a_move"
    msrc.mkdir()
    (msrc / "写真").mkdir()
    (msrc / "写真" / "1.jpg").write_bytes(b"moved")
    (dst / "写真").mkdir()
    (dst / "写真" / "1.jpg").write_bytes(b"before")
    (dst / "写真" / "2.jpg").write_bytes(b"other")
    worker, _ = run(msrc / "写真", dst, move=True)
    check(worker.outcome == "success" and not (msrc / "写真").exists()
          and (dst / "写真" / "1.jpg").read_bytes() == b"moved"
          and (dst / "写真" / "2.jpg").exists(),
          "移動でも上書き（統合）し、コピー元を削除する")

    result, _, details = last_history()
    check("上書き" in details or result == main.RESULT_MOVED, "履歴に残す")


def last_history():
    import sqlite3
    with sqlite3.connect(main.DB_PATH) as db:
        return db.execute(
            "SELECT result, elapsed_seconds, details FROM copy_history ORDER BY id DESC LIMIT 1"
        ).fetchone()


def flaky_stream():
    real = main.CopyWorker._copy_stream

    def stream(self, src, dst):
        real(self, src, dst)
        if "bad" in str(src):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
    return stream


def test_retry_records(base):
    print("\n--- C. 読めなかった分の記録 ---")
    disc = base / "c_disc" / "デジカメ２"
    (disc / "京都" / "320CANON").mkdir(parents=True)
    (disc / "京都" / "320CANON" / "IMG_1.JPG").write_bytes(b"1" * 1000)
    (disc / "京都" / "320CANON" / "IMG_2_bad.JPG").write_bytes(b"2" * 1000)
    (disc / "bad_top.JPG").write_bytes(b"3")
    dst = base / "c_dst"
    dst.mkdir()
    with patch.object(main.CopyWorker, "_copy_stream", flaky_stream()):
        worker, message = run(disc, dst, main.CONFLICT_STOP, rescue=True)
    rows = main.load_unreadable()
    targets = sorted((Path(src).name, parent) for _, _, src, parent in rows)
    check(worker.outcome == "success" and len(rows) == 2, "読めなかったファイルを記録する")
    check(targets == [("IMG_2_bad.JPG", str(dst / "デジカメ２" / "京都" / "320CANON")),
                      ("bad_top.JPG", str(dst / "デジカメ２"))],
          "本来のコピー先フォルダーも記録する")
    check("読めなかったファイルを再挑戦" in message, "完了メッセージで再挑戦の方法を知らせる")
    history_id = rows[0][1]
    check(len(main.load_unreadable(history_id)) == 2, "履歴ごとに取り出せる")
    main.mark_unreadable_resolved([rows[0][0]])
    check(len(main.load_unreadable()) == 1, "済んだものは一覧から外せる")
    main.mark_unreadable_resolved([r[0] for r in main.load_unreadable()])

    photo = main.FileFilter(main.FILE_TYPE_GROUPS["写真"], "写真")
    flat = base / "c_flat"
    flat.mkdir()
    with patch.object(main.CopyWorker, "_copy_stream", flaky_stream()):
        run(disc, flat, main.CONFLICT_STOP, rescue=True, file_filter=photo, layout=main.LAYOUT_FLAT)
    rows = main.load_unreadable()
    check(sorted(parent for _, _, _, parent in rows) == [str(flat), str(flat)],
          "1つのフォルダーにまとめたときは、そのフォルダーを記録する")
    main.mark_unreadable_resolved([r[0] for r in rows])

    single = base / "c_single"
    single.mkdir()
    with patch.object(main.CopyWorker, "_copy_stream", flaky_stream()):
        worker, _ = run(disc / "bad_top.JPG", single, main.CONFLICT_STOP, rescue=True)
    check(worker.outcome == "error" and main.load_unreadable() == [],
          "1つのファイルだけのコピーでは、読めなければエラーにする（記録しない）")


def test_compare(base):
    print("\n--- D. バックアップ照合 ---")
    src, bak = base / "d_src", base / "d_bak"
    (src / "a" / "b").mkdir(parents=True)
    (bak / "a" / "b").mkdir(parents=True)
    files = {"same.jpg": b"same", "a/b/missing.jpg": b"m", "a/short.jpg": b"full-size",
             "a/b/changed.jpg": b"AAAA", "kind": b"k", "bad.jpg": b"bad"}
    for rel, data in files.items():
        (src / rel).write_bytes(data)
    (bak / "same.jpg").write_bytes(b"same")
    (bak / "a" / "short.jpg").write_bytes(b"full")
    (bak / "a" / "b" / "changed.jpg").write_bytes(b"BBBB")
    (bak / "kind").mkdir()
    (bak / "bad.jpg").write_bytes(b"bad")
    (bak / "extra.txt").write_text("x")
    os.symlink("same.jpg", src / "link")

    result = main.compare_trees(src, bak)
    check(result["files"] == 6, f"通常のファイルを調べる（{result['files']} 件、リンクは除く）")
    check([Path(p).name for p, _ in result["missing"]] == ["missing.jpg"]
          and result["missing"][0][1] == bak / "a" / "b",
          "バックアップにないファイルと、その本来の場所")
    check(result["size_diff"] == [("a/short.jpg", 9, 4)], "大きさが違うファイル")
    check(result["kind_diff"] == ["kind"], "種類が違うもの")
    check(result["extra"] == ["extra.txt"], "バックアップにだけあるファイル")
    check(result["content_diff"] == [] and result["same"] == 3, "大きさだけなら、中身の違いは調べない")

    real_open = open

    def failing_open(path, *args, **kwargs):
        if str(path).endswith("bad.jpg") and str(path).startswith(str(src)):
            raise OSError(errno.EIO, "入力/出力エラーです")
        return real_open(path, *args, **kwargs)

    with patch("builtins.open", failing_open):
        result = main.compare_trees(src, bak, use_hash=True)
    check(result["content_diff"] == ["a/b/changed.jpg"], "中身も比べると、中身の違いが分かる")
    check(result["unreadable"] and result["unreadable"][0][0] == "bad.jpg", "読めないコピー元を知らせる")
    report = main.format_compare_report(result, src, bak)
    check("バックアップにないファイル（1 件）" in report and "コピー元 9 バイト／バックアップ 4 バイト" in report,
          "結果を分かりやすい文で示す")
    ok_src = base / "d_ok"
    ok_src.mkdir()
    (ok_src / "x").write_text("1")
    ok_bak = base / "d_okbak"
    shutil.copytree(ok_src, ok_bak)
    check("すべてそろっています" in main.format_compare_report(main.compare_trees(ok_src, ok_bak), ok_src, ok_bak),
          "そろっていれば、そう伝える")
    stopped = False
    try:
        main.compare_trees(src, bak, should_stop=lambda: True)
    except main.ScanStopped:
        stopped = True
    check(stopped, "途中でやめられる")


def test_gui(base):
    print("\n--- B・C・D・E. 画面 ---")
    import PySide6
    if not hasattr(PySide6, "__version__"):
        print("[INFO] 本物の PySide6 がない環境のため省略します。")
        return
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox

    shown = []
    saved = {k: getattr(QMessageBox, k) for k in ("information", "warning", "question", "exec")}
    QMessageBox.information = staticmethod(lambda p, t, m: shown.append(("information", t, m)))
    QMessageBox.warning = staticmethod(lambda p, t, m: shown.append(("warning", t, m)))
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
    app = QApplication.instance() or QApplication([])

    def wait(window, limit=60):
        started = time.time()
        while not window.start_btn.isEnabled() and time.time() - started < limit:
            app.processEvents()
            time.sleep(0.005)
        app.processEvents()

    try:
        # B. 項目ごとに尋ね、「すべて同じようにする」で以降は尋ねない
        window = main.MainWindow()
        src, dst = base / "g_src", base / "g_dst"
        src.mkdir()
        dst.mkdir()
        for n in ("1.txt", "2.txt", "3.txt"):
            (src / n).write_text("new " + n)
            (dst / n).write_text("old")
        answers = [(main.CONFLICT_OVERWRITE, False), (main.CONFLICT_SKIP, True)]
        asked = []

        def ask(conflicts):
            asked.append(conflicts[0])
            return answers.pop(0)
        window._ask_conflict_mode = ask
        window.add_sources([src / "1.txt", src / "2.txt", src / "3.txt"])
        window.dest_edit.setText(str(dst))
        window.start_copy()
        wait(window)
        check(asked == ["1.txt", "2.txt"], f"同名の項目ごとに尋ね、「すべて」の後は尋ねない（{asked}）")
        check((dst / "1.txt").read_text() == "new 1.txt" and (dst / "2.txt").read_text() == "old"
              and (dst / "3.txt").read_text() == "old",
              "1件目は上書き、2件目以降はコピーしない")

        # 本物の確認画面: ボタンと「すべて同じようにする」
        seen = {}

        def fake_exec(box):
            seen["buttons"] = [b.text() for b in box.buttons()]
            seen["text"] = box.text()
            seen["checkbox"] = box.checkBox().text() if box.checkBox() else ""
            if box.checkBox():
                box.checkBox().setChecked(True)
            [b for b in box.buttons() if b.text() == "名前を変えてコピー（例: 写真 (2).jpg）"][0].click()
            return 0
        QMessageBox.exec = fake_exec
        del window._ask_conflict_mode
        window.clear_sources()
        window.add_sources([src / "1.txt", src / "3.txt"])
        window.start_copy()
        wait(window)
        check({"上書きする", "名前を変えてコピー（例: 写真 (2).jpg）", "コピーしない", "中止"}
              <= set(seen.get("buttons", [])), "確認画面に 上書き・名前を変える・コピーしない・中止 がある")
        check("既存：" in seen.get("text", "") and "コピー元：" in seen.get("text", ""),
              "確認画面で既存とコピー元の大きさ・日時を見せる")
        check("すべて同じようにする" in seen.get("checkbox", ""), "「すべて同じようにする」を選べる")
        check(sorted(p.name for p in dst.iterdir()) == ["1 (2).txt", "1.txt", "2.txt", "3 (2).txt", "3.txt"],
              "「すべて」を選ぶと、残りも同じ扱い（名前を変える）になる")

        (dst / "フォルダー").mkdir()
        (src / "フォルダー").mkdir()
        (src / "フォルダー" / "a.txt").write_text("a")

        def fake_exec_folder(box):
            seen["folder_buttons"] = [b.text() for b in box.buttons()]
            [b for b in box.buttons() if b.text() == "中止"][0].click()
            return 0
        QMessageBox.exec = fake_exec_folder
        window.clear_sources()
        window.add_sources([src / "フォルダー"])
        window.start_copy()
        wait(window)
        check("統合して上書き" in seen.get("folder_buttons", []), "フォルダーのときは「統合して上書き」")
        check(not (dst / "フォルダー" / "a.txt").exists() and window.start_btn.isEnabled(),
              "「中止」なら何もコピーしない")
        QMessageBox.exec = saved["exec"]

        # C. 再挑戦
        disc = base / "g_disc" / "デジカメ２"
        (disc / "320CANON").mkdir(parents=True)
        (disc / "320CANON" / "IMG_1.JPG").write_bytes(b"1" * 5000)
        (disc / "320CANON" / "IMG_2_bad.JPG").write_bytes(b"2" * 5000)
        rdst = base / "g_rescue"
        rdst.mkdir()
        window.clear_sources()
        window.add_sources([disc])
        window.dest_edit.setText(str(rdst))
        window.rescue_check.setChecked(True)
        with patch.object(main.CopyWorker, "_copy_stream", flaky_stream()):
            window.start_copy()
            wait(window)
        check(not (rdst / "デジカメ２" / "320CANON" / "IMG_2_bad.JPG").exists()
              and len(main.load_unreadable()) == 1, "救出モードで飛ばし、記録した")
        dialog = main.HistoryDialog(window)
        check(dialog.retry_button.isEnabled() and "1 件" in dialog.retry_button.text(),
              f"履歴画面に再挑戦のボタン（{dialog.retry_button.text()}）")
        dialog.request_retry()
        window.start_retry(dialog.retry_rows)   # 新しいドライブでは読める
        wait(window)
        check((rdst / "デジカメ２" / "320CANON" / "IMG_2_bad.JPG").read_bytes() == b"2" * 5000,
              "再挑戦で、読めなかったファイルだけを本来の場所へコピーした")
        check(main.load_unreadable() == [], "再挑戦で読めたものは一覧から外れる")
        dialog = main.HistoryDialog(window)
        check(not dialog.retry_button.isEnabled(), "再挑戦するものがなければボタンは押せない")

        gone = [(None, None, str(base / "ない.jpg"), str(rdst))]
        before = len(shown)
        window.start_retry(gone)
        check(len(shown) == before + 1 and "見つかりません" in shown[-1][2],
              "コピー元が見つからないとき（ディスクが入っていない）は知らせる")

        # D. 照合して、足りない分をコピー
        bak = rdst / "デジカメ２"
        (bak / "320CANON" / "IMG_1.JPG").unlink()
        compare = main.CompareDialog(window, str(disc), str(bak))
        compare.start()
        started = time.time()
        while compare.worker is not None and time.time() - started < 30:
            app.processEvents()
            time.sleep(0.005)
        app.processEvents()
        check("バックアップにないファイル（1 件）" in compare.report.toPlainText()
              and compare.copy_button.isEnabled(), "照合画面で足りないファイルが分かる")
        compare.copy_missing()
        window.start_retry([(None, None, str(s), str(p)) for s, p in compare.copy_pairs],
                           title="バックアップに足りないファイルのコピー")
        wait(window)
        check((bak / "320CANON" / "IMG_1.JPG").read_bytes() == b"1" * 5000,
              "足りないファイルをコピーした")
        check("すべてそろっています" in main.format_compare_report(main.compare_trees(disc, bak), disc, bak),
              "コピーの後は、すべてそろう")
        check(window.compare_btn.text() == "バックアップ照合", "メイン画面に「バックアップ照合」ボタン")

        # E. 設定を覚える
        window.verify_check.setChecked(False)
        window.writable_check.setChecked(False)
        window.rescue_check.setChecked(True)
        window.dest_edit.setText(str(rdst))
        window.move_check.setChecked(True)
        window.close()
        app.processEvents()
        again = main.MainWindow()
        check(not again.writable_check.isChecked() and again.dest_edit.text() == str(rdst),
              "次に起動したときも、チェックとコピー先を覚えている")
        check(not again.move_check.isChecked(), "移動は覚えない（毎回オフで始める）")
        again.close()
        main.settings_path().write_text("{壊れた")
        third = main.MainWindow()
        check(third.writable_check.isChecked(), "設定ファイルが壊れていても、ふつうに起動する")
        third.close()
    finally:
        for key, value in saved.items():
            setattr(QMessageBox, key, value)


def main_test():
    print("=" * 72)
    print("UltraCopy Ver.0.11.0 新機能の確認テスト")
    print("=" * 72)
    runs = PROJECT_ROOT / "tests" / "file_attributes" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="v0110_", dir=runs))
    main.DATA_DIR = base / "test_data"
    main.DB_PATH = main.DATA_DIR / "history.sqlite3"
    main.init_history_db()
    try:
        test_overwrite(base)
        test_retry_records(base)
        test_compare(base)
        test_gui(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    print("\n" + "=" * 72)
    print(f"結果: {sum(RESULTS)}/{len(RESULTS)} PASS")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main_test())

"""Ver.0.8.0 の新機能の確認テスト。

A. 同名の項目があるとき
   - 名前を変えてコピー（「名前 (2)」、(2) も使われていれば (3)）。既存の項目は変わらない
   - スキップ（コピーせず、一時コピー領域も残らない）
   - 止める（従来どおりエラー）
   - コピー中に同名の項目ができた場合も、上書きせずに名前を変える／スキップする
B. 移動モード
   - フォルダー・ファイル・シンボリックリンク・ハードリンクを移動できる
   - 検証の後に変更されたファイル、後から追加されたファイルは元に残す
   - コピーできない特殊ファイルは元に残し、フォルダーも残す
   - 削除できない項目（読み取り専用のフォルダー内）は元に残して報告する
   - 検証なしの移動は断る。エラー・中止のときはコピー元を一切削除しない
C. 右クリック（ファイルアプリのスクリプト）と、起動時に渡されたコピー元
D. 画面（本物の PySide6 があるときだけ）: ドラッグ＆ドロップ、待ち行列、移動
"""
from pathlib import Path
import errno
import os
import shutil
import sqlite3
import stat
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import main  # noqa: E402

RESULTS = []


def check(condition, description):
    print(f"[{'PASS' if condition else 'FAIL'}] {description}")
    RESULTS.append(bool(condition))


def run_worker(source, destination, verify=True, conflict=main.CONFLICT_STOP,
               move=False, before_run=None):
    worker = main.CopyWorker(source, destination, verify, conflict, move)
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
            "SELECT result, details FROM copy_history ORDER BY id DESC LIMIT 1"
        ).fetchone()


def staging_left(destination):
    return [p.name for p in Path(destination).iterdir()
            if p.name.startswith(main.STAGING_PREFIX)]


def tree(path):
    path = Path(path)
    return sorted(str(p.relative_to(path)) for p in path.rglob("*"))


def test_names():
    print("\n--- A0. 番号付きの名前 ---")
    cases = {
        "写真.jpg": "写真 (2).jpg", "フォルダー": "フォルダー (2)",
        ".bashrc": ".bashrc (2)", ".config.json": ".config (2).json",
    }
    for name, expected in cases.items():
        check(main.numbered_name(name, 2) == expected, f"{name} → {expected}")


def test_conflicts(base):
    print("\n--- A. 同名の項目があるとき ---")
    src = base / "a" / "写真.jpg"
    src.parent.mkdir()
    src.write_text("NEW")
    dst = base / "a_dst"
    dst.mkdir()
    (dst / "写真.jpg").write_text("OLD")

    worker, completed, failed, _ = run_worker(src, dst, conflict=main.CONFLICT_RENAME)
    check(worker.outcome == "success" and (dst / "写真 (2).jpg").read_text() == "NEW",
          "名前を変えてコピー: 写真 (2).jpg ができた")
    worker, *_ = run_worker(src, dst, conflict=main.CONFLICT_RENAME)
    check((dst / "写真 (3).jpg").read_text() == "NEW", "(2) が使われていれば (3) になる")
    check((dst / "写真.jpg").read_text() == "OLD", "既存の項目は変わっていない")

    worker, completed, failed, _ = run_worker(src, dst, conflict=main.CONFLICT_SKIP)
    result, _ = last_history()
    check(worker.outcome == "skipped" and completed and not failed,
          "スキップ: コピーせずに完了した")
    check(result == main.RESULT_SKIPPED_EXISTING, f"履歴の結果が「{result}」")
    check(sorted(p.name for p in dst.iterdir()) == ["写真 (2).jpg", "写真 (3).jpg", "写真.jpg"],
          "スキップでは何も増えず、一時コピー領域も残っていない")

    worker, completed, failed, _ = run_worker(src, dst)
    check(worker.outcome == "error" and failed and (dst / "写真.jpg").read_text() == "OLD",
          "止める（既定）: 従来どおりエラーで、既存の項目は変わらない")

    folder = base / "a" / "フォルダー"
    folder.mkdir()
    (folder / "x.txt").write_text("x")
    (dst / "フォルダー").mkdir()
    (dst / "フォルダー" / "keep.txt").write_text("keep")
    worker, *_ = run_worker(folder, dst, conflict=main.CONFLICT_RENAME)
    check((dst / "フォルダー (2)" / "x.txt").read_text() == "x"
          and tree(dst / "フォルダー") == ["keep.txt"],
          "フォルダーも フォルダー (2) としてコピーし、既存のフォルダーは変わらない")

    print("  （コピー中に同名の項目が作られた場合）")
    for mode, expected_outcome in ((main.CONFLICT_RENAME, "success"),
                                   (main.CONFLICT_SKIP, "skipped")):
        dst2 = base / f"a_race_{mode}"
        dst2.mkdir()
        original = main.publish_without_overwrite
        state = {"done": False}

        def appear_then_publish(staged, target, *args):
            if not state["done"]:
                state["done"] = True
                (dst2 / "写真.jpg").write_text("APPEARED")
            return original(staged, target, *args)

        main.publish_without_overwrite = appear_then_publish
        try:
            worker, completed, failed, _ = run_worker(src, dst2, conflict=mode)
        finally:
            main.publish_without_overwrite = original
        check(worker.outcome == expected_outcome
              and (dst2 / "写真.jpg").read_text() == "APPEARED",
              f"[{mode}] 公開の直前にできた項目を上書きしなかった（結果: {worker.outcome}）")
        if mode == main.CONFLICT_RENAME:
            check((dst2 / "写真 (2).jpg").read_text() == "NEW", "[rename] 写真 (2).jpg として公開した")
        check(not staging_left(dst2), f"[{mode}] 一時コピー領域が残っていない")


def make_move_source(root):
    (root / "sub" / "deep").mkdir(parents=True)
    (root / "a.txt").write_text("A")
    (root / "sub" / "b.txt").write_text("B")
    (root / "sub" / "deep" / "c.txt").write_text("C")
    os.link(root / "a.txt", root / "sub" / "a_link.txt")
    os.symlink("../a.txt", root / "sub" / "rel_link")
    return root


def test_move(base):
    print("\n--- B. 移動モード ---")
    outside = base / "outside_target.txt"
    outside.write_text("OUTSIDE")
    src = make_move_source(base / "b_src")
    os.symlink(outside, src / "abs_link")
    expected = tree(src)
    dst = base / "b_dst"
    dst.mkdir()
    worker, completed, failed, _ = run_worker(src, dst, move=True)
    check(worker.outcome == "success" and completed and not failed, "フォルダーを移動できた")
    check(tree(dst / "b_src") == expected, "コピー先に全項目がある")
    check(not src.exists(), "コピー元のフォルダーは削除された")
    out = dst / "b_src"
    check(os.stat(out / "a.txt").st_ino == os.stat(out / "sub" / "a_link.txt").st_ino,
          "ハードリンクは移動先でも同じ実体")
    check(outside.read_text() == "OUTSIDE", "シンボリックリンクの先（外部）は削除していない")
    result, _ = last_history()
    check(result == main.RESULT_MOVED, f"履歴の結果が「{result}」")
    check(completed and completed[0].startswith("移動しました"), "完了メッセージは「移動しました」")

    print("  （検証の後に変更・追加された場合）")
    src = make_move_source(base / "b2_src")
    dst = base / "b2_dst"
    dst.mkdir()

    def modify_before_delete(worker):
        original = worker._delete_moved_source

        def wrapped(parent_fd):
            (src / "sub" / "b.txt").write_text("CHANGED AFTER VERIFY")
            (src / "sub" / "deep" / "new.txt").write_text("ADDED AFTER COPY")
            return original(parent_fd)

        worker._delete_moved_source = wrapped

    worker, completed, failed, _ = run_worker(src, dst, move=True, before_run=modify_before_delete)
    message = completed[0] if completed else ""
    check(worker.outcome == "success", "移動は完了扱い（コピーは成功している）")
    check((src / "sub" / "b.txt").read_text() == "CHANGED AFTER VERIFY"
          and (src / "sub" / "deep" / "new.txt").exists(),
          "変更されたファイルと、後から追加されたファイルは元に残した")
    check((dst / "b2_src" / "sub" / "b.txt").read_text() == "B",
          "コピー先には変更前（検証済み）の内容がある")
    check(not (src / "a.txt").exists() and not (src / "sub" / "deep" / "c.txt").exists(),
          "変更されていないファイルは削除された")
    check("b.txt" in message and "new.txt" in message and "元に残した" in message,
          "完了メッセージに、元に残した項目が出た")
    result, _ = last_history()
    check(result == main.RESULT_MOVED_PARTIAL, f"履歴の結果が「{result}」")

    print("  （コピーできない特殊ファイル）")
    src = base / "b3_src"
    src.mkdir()
    (src / "f.txt").write_text("F")
    os.mkfifo(src / "pipe")
    dst = base / "b3_dst"
    dst.mkdir()
    worker, completed, *_ = run_worker(src, dst, move=True)
    check(tree(src) == ["pipe"] and not (src / "f.txt").exists(),
          "FIFO は元に残し、フォルダーも残した（ファイルは移動）")
    check(not worker.move_kept and worker.skipped_items, "FIFO はスキップとして1回だけ報告された")

    print("  （ファイル1つ・シンボリックリンク1つ）")
    single = base / "single.txt"
    single.write_text("S")
    dst = base / "b4_dst"
    dst.mkdir()
    run_worker(single, dst, move=True)
    check(not single.exists() and (dst / "single.txt").read_text() == "S", "ファイル1つを移動できた")
    link = base / "single_link"
    os.symlink(outside, link)
    run_worker(link, dst, move=True)
    check(not os.path.lexists(link) and os.readlink(dst / "single_link") == str(outside)
          and outside.exists(), "シンボリックリンク1つを移動できた（リンク先は残る）")

    print("  （削除できない場所）")
    if os.geteuid() == 0:
        print("[INFO] root は読み取り専用のフォルダーからも削除できるため省略します。")
    else:
        src = base / "b5_src"
        (src / "ro").mkdir(parents=True)
        (src / "ro" / "x.txt").write_text("X")
        os.chmod(src / "ro", 0o555)
        dst = base / "b5_dst"
        dst.mkdir()
        worker, completed, failed, _ = run_worker(src, dst, move=True)
        check(worker.outcome == "success" and (dst / "b5_src" / "ro" / "x.txt").exists(),
              "コピーは完了した")
        check((src / "ro" / "x.txt").exists() and any("削除できません" in k for k in worker.move_kept),
              "削除できないファイルは元に残し、理由とともに報告した")
        os.chmod(src / "ro", 0o755)

    print("  （安全のための制限）")
    src = make_move_source(base / "b6_src")
    before = tree(src)
    dst = base / "b6_dst"
    dst.mkdir()
    worker, completed, failed, _ = run_worker(src, dst, verify=False, move=True)
    check(failed and tree(src) == before, "検証なしの移動は断り、何も削除しない")

    def fail_publish(*args):
        raise OSError(errno.EIO, "Input/output error (simulated)")

    original = main.publish_without_overwrite
    main.publish_without_overwrite = fail_publish
    try:
        worker, completed, failed, _ = run_worker(src, dst, move=True)
    finally:
        main.publish_without_overwrite = original
    check(failed and tree(src) == before, "公開でエラーになったら、コピー元を一切削除しない")

    def cancel_midway(worker):
        original_copy = worker._copy_file

        def wrapped(s, d):
            if Path(str(s)).name == "c.txt":
                worker.cancel()
            return original_copy(s, d)

        worker._copy_file = wrapped

    worker, completed, failed, _ = run_worker(src, dst, move=True, before_run=cancel_midway)
    check(worker.outcome == "canceled" and tree(src) == before,
          "中止したら、コピー元を一切削除しない")
    check(not staging_left(dst) and not (dst / "b6_src").exists(), "コピー先にも何も残らない")


def test_right_click(base):
    print("\n--- C. 右クリックと起動時の引数 ---")
    original_dir = main.NAUTILUS_SCRIPTS_DIR
    main.NAUTILUS_SCRIPTS_DIR = base / "scripts"
    try:
        path = main.register_right_click()
        check(path.exists() and stat.S_IMODE(path.stat().st_mode) == 0o755
              and main.right_click_registered(), "登録すると実行できるスクリプトができる")
        text = path.read_text()
        check('"$@"' in text and main.launch_command() in text, "選んだ項目を UltraCopy に渡す")
        main.unregister_right_click()
        check(not path.exists() and not main.right_click_registered(), "外すと削除される")

        path.write_text("#!/bin/sh\necho other\n")
        try:
            main.register_right_click()
            refused = False
        except FileExistsError:
            refused = True
        main.unregister_right_click()
        check(refused and path.read_text() == "#!/bin/sh\necho other\n",
              "同じ名前の別のスクリプトは上書きも削除もしない")
    finally:
        main.NAUTILUS_SCRIPTS_DIR = original_dir

    a = base / "c_a.txt"
    a.write_text("a")
    folder = base / "c フォルダー"
    folder.mkdir()
    os.environ["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = f"{a}\n{folder}\n"
    try:
        paths = main.paths_from_command_line(["ignored"])
    finally:
        del os.environ["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"]
    check(paths == [a, folder], "ファイルアプリが渡す選択項目（空白を含む名前も）を受け取れる")
    cwd = os.getcwd()
    os.chdir(base)
    try:
        paths = main.paths_from_command_line(["c_a.txt", "no_such_file", f"file://{folder}"])
    finally:
        os.chdir(cwd)
    check(paths == [a, folder], "相対パス・file:// を受け取り、存在しないものは除く")


def test_gui(base):
    print("\n--- D. 画面 ---")
    import PySide6
    if not hasattr(PySide6, "__version__"):
        print("[INFO] 本物の PySide6 がない環境のため省略します。")
        return
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import time
    from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PySide6.QtGui import QDropEvent
    from PySide6.QtWidgets import QApplication, QMessageBox

    shown = []
    saved = {k: getattr(QMessageBox, k) for k in ("information", "warning", "question")}
    QMessageBox.information = staticmethod(lambda p, t, m: shown.append(("information", t, m)))
    QMessageBox.warning = staticmethod(lambda p, t, m: shown.append(("warning", t, m)))
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
    app = QApplication.instance() or QApplication([])
    try:
        window = main.MainWindow()

        def wait():
            started = time.time()
            while not window.start_btn.isEnabled() and time.time() - started < 60:
                app.processEvents()
                time.sleep(0.01)
            app.processEvents()

        src = base / "d_src"
        src.mkdir()
        for name in ("1.txt", "2.txt"):
            (src / name).write_text(name)
        (src / "dir").mkdir()
        (src / "dir" / "3.txt").write_text("3")
        dst = base / "d_dst"
        dst.mkdir()
        (dst / "1.txt").write_text("OLD")

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(src / n)) for n in ("1.txt", "2.txt", "dir")])
        window.dropEvent(QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime,
                                    Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        check(window.source_list.count() == 3, "ドラッグ＆ドロップで3件追加された")
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(dst))])
        window.dest_edit.dropEvent(QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime,
                                              Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        check(window.dest_edit.text() == str(dst), "コピー先の欄にフォルダーをドロップできた")

        window._ask_conflict_mode = lambda conflicts: main.CONFLICT_RENAME
        window.start_copy()
        wait()
        check(sorted(p.name for p in dst.iterdir()) == ["1 (2).txt", "1.txt", "2.txt", "dir"],
              "待ち行列で3件を順にコピーし、同名は名前を変えた")
        check(shown and shown[-1][1] == "すべて完了" and "成功 3 件" in shown[-1][2],
              "最後に集計を表示した")
        check(window.source_list.count() == 0, "終わった項目は一覧から外れた")
        bar = window.log_view.verticalScrollBar()
        check("──── " in window.log_view.toPlainText() and bar.value() == bar.maximum(),
              "ログに区切りが入り、最新の行まで表示されている")

        move_src = base / "d_move"
        move_src.mkdir()
        (move_src / "m.txt").write_text("M")
        dst2 = base / "d_dst2"
        dst2.mkdir()
        window.add_sources([move_src / "m.txt"])
        window.dest_edit.setText(str(dst2))
        window.move_check.setChecked(True)
        check(window.verify_check.isChecked() and not window.verify_check.isEnabled(),
              "移動にすると検証が必須になる")
        window.start_copy()
        wait()
        check(not (move_src / "m.txt").exists() and (dst2 / "m.txt").read_text() == "M",
              "画面から移動できた")
        window.close()
    finally:
        for key, value in saved.items():
            setattr(QMessageBox, key, value)


def main_test():
    print("=" * 72)
    print("UltraCopy Ver.0.8.0 新機能の確認テスト")
    print("=" * 72)
    runs = PROJECT_ROOT / "tests" / "file_attributes" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="v080_", dir=runs))
    main.DATA_DIR = base / "test_data"
    main.DB_PATH = main.DATA_DIR / "history.sqlite3"
    try:
        test_names()
        test_conflicts(base)
        test_move(base)
        test_right_click(base)
        test_gui(base)
    finally:
        for root, dirs, _ in os.walk(base):
            for d in dirs:
                try:
                    os.chmod(os.path.join(root, d), 0o755)
                except OSError:
                    pass
        shutil.rmtree(base, ignore_errors=True)
    print("\n" + "=" * 72)
    print(f"結果: {sum(RESULTS)}/{len(RESULTS)} PASS")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main_test())

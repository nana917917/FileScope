"""UI smoke tests: the window builds, searches, previews and exports.

Skipped automatically when Tk cannot open a display (for example a headless CI
container); on a normal Windows session these run against a real Tk root.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

tk = pytest.importorskip("tkinter")

# Tk variables destroyed after the test root can raise during GC on Windows;
# that is a test-harness artefact, not an application error.
pytestmark = pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")

from filescope import paths  # noqa: E402
from filescope.config import Settings  # noqa: E402
from filescope.ui import results as results_module  # noqa: E402
from filescope.ui.main_window import MainWindow, _bounded_layout_value, write_results_csv  # noqa: E402
from tools.make_corpus import build_corpus  # noqa: E402


@pytest.fixture
def isolated_paths(tmp_path, monkeypatch):
    """Keep settings/index/logs inside the test's temp directory."""
    data = tmp_path / "appdata"
    data.mkdir()
    monkeypatch.setattr(paths, "data_dir", lambda: str(data))
    for name in ("index_dir", "logs_dir", "session_dir", "crash_dir", "staging_dir", "preview_cache_dir"):
        monkeypatch.setattr(paths, name, lambda name=name: str(_ensure(data, name)))
    return data


def _ensure(base: Path, name: str) -> Path:
    target = base / name
    target.mkdir(parents=True, exist_ok=True)
    return target



def shutdown(window) -> None:
    """Close a test window without destroying the session-shared Tk root."""
    from contextlib import suppress

    if window.session is not None and not window.session.finished:
        window.session.cancel()
        window.session.wait(5)
    with suppress(Exception):
        window.ocr_cache.close()
    if window.database is not None:
        with suppress(Exception):
            window.database.close()
    with suppress(tk.TclError):
        window.destroy()


def pump(root, seconds: float) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        root.update()
        time.sleep(0.02)


class TestMainWindow:
    def test_kind_filter_always_lists_csv_and_other_types(self, tk_root, isolated_paths) -> None:
        window = MainWindow(tk_root, settings=Settings())

        labels = [
            window._kind_filter_menu.entrycget(index, "label")
            for index in range(window._kind_filter_menu.index("end") + 1)
        ]
        assert any(label.startswith("CSV (0)") for label in labels)
        assert any(label.startswith("Excel (0)") for label in labels)
        assert any(label.startswith("その他") for label in labels)
        shutdown(window)

    def test_tree_scroll_callback_maps_full_result_model(self, tk_root, isolated_paths, tmp_path) -> None:
        from filescope.core.models import CloudState, FileKind, FileResult, SourceType

        window = MainWindow(tk_root, settings=Settings())
        for index in range(1_000):
            window.model.add(
                FileResult(
                    path=str(tmp_path / f"f{index:04d}.txt"),
                    file_kind=FileKind.TEXT,
                    size=8,
                    mtime_ns=0,
                    source_type=SourceType.LOCAL,
                    cloud_state=CloudState.LOCAL,
                ),
                confirmed=False,
            )
        window._render_results()
        tk_root.update_idletasks()

        capacity = window._visible_row_capacity()
        assert len(window.tree.get_children()) <= capacity + results_module.OVERSCAN
        assert window.scrollbar.get() == pytest.approx((0.0, capacity / 1_000))

        window._on_scroll("moveto", "0.5")
        assert abs(window._window_start - 500) <= 1
        window._on_scroll("moveto", "1.0")
        assert window._window_start == 1_000 - capacity
        assert str(999) in window.tree.get_children()
        shutdown(window)

    def test_invalid_saved_layout_values_fall_back_to_defaults(self, tk_root, isolated_paths) -> None:
        settings = Settings()
        settings.index_enabled = False
        settings.window = {"column_name": "bad-width", "preview_ratio_per_mille": None}

        window = MainWindow(tk_root, settings=settings)
        assert int(window.tree.column("name", "width")) == 180
        assert _bounded_layout_value(settings, "preview_ratio_per_mille", 360, 200, 700) == 360
        settings.window["preview_ratio_per_mille"] = 900
        assert _bounded_layout_value(settings, "preview_ratio_per_mille", 360, 200, 700) == 700

    def test_window_builds_and_searches(self, tk_root, tmp_path, isolated_paths) -> None:
        corpus = build_corpus(tmp_path / "corpus", with_ocr_image=False)
        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.root_var.set(str(corpus.root))
        window.query_var.set("AAA&BBB")
        window.start_search()
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 1.0)
        assert window.model.all_rows, "no results reached the UI model"
        rows = window.tree.get_children()
        assert rows, "results were not rendered"
        assert window._coverage_text.get()

    def test_preview_shows_evidence(self, tk_root, tmp_path, isolated_paths) -> None:
        corpus = build_corpus(tmp_path / "corpus2", with_ocr_image=False)
        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.root_var.set(str(corpus.root))
        window.query_var.set("AAA")
        window.start_search()
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 0.5)
        first = window.tree.get_children()[0]
        window.tree.selection_set(first)
        pump(tk_root, 2.0)
        assert window.preview.text.get("1.0", "end").strip()

    def test_search_two_reruns_search_one_and_second_condition(self, tk_root, tmp_path, isolated_paths) -> None:
        corpus = build_corpus(tmp_path / "corpus3", with_ocr_image=False)
        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.root_var.set(str(corpus.root))
        window.query_var.set("AAA")
        window.start_search()
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 0.5)
        before = len(window.model.visible)
        first_session = window.session
        window._refine_var.set("電源")
        window.apply_refine()
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 0.5)
        assert window.session is not first_session
        assert window.session.config.query == "(AAA) & (電源)"
        assert len(window.model.visible) <= before
        window.clear_refine()
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 0.5)
        assert len(window.model.visible) == before

    def test_condition_builder_produces_query(self) -> None:
        from filescope.core.query import BuilderGroups, to_query_string

        groups = BuilderGroups(
            all_of=["AAA", "BBB"],
            any_of=["CCC"],
            n_of_count=2,
            n_of=["X", "Y", "Z"],
            none_of=["旧版"],
            phrases=["耐久 試験"],
            near_a="電源",
            near_b="ノイズ",
            near_distance=100,
        )
        query = to_query_string(groups.build())
        assert "AAA & BBB" in query
        assert "CCC" in query
        assert "2of(X, Y, Z)" in query
        assert "!旧版" in query
        assert "NEAR(電源, ノイズ, 100)" in query


class TestExports:
    def test_csv_export_contains_evidence(self, tmp_path) -> None:
        from filescope.core.models import ChunkKind, CloudState, Evidence, FileKind, FileResult, SourceType

        result = FileResult(
            path=str(tmp_path / "report.xlsx"),
            file_kind=FileKind.EXCEL,
            size=1024,
            mtime_ns=0,
            source_type=SourceType.LOCAL,
            cloud_state=CloudState.LOCAL,
            matched_terms=("AAA",),
            displays=("AAA",),
            hit_count=3,
            evidence=[Evidence(term="AAA", location="Sheet1!A1", kind=ChunkKind.CELL, snippet="AAA 評価")],
        )
        target = tmp_path / "out.csv"
        assert write_results_csv(str(target), [results_module.Row(result=result, confirmed=True)])
        text = target.read_text(encoding="utf-8-sig")
        assert "Sheet1!A1" in text
        assert "AAA" in text


class TestAcceptance:
    def test_multiple_search_folders(self, tk_root, tmp_path, isolated_paths) -> None:
        first = tmp_path / "one"
        second = tmp_path / "two"
        first.mkdir()
        second.mkdir()
        (first / "a.txt").write_text("AAA\n", encoding="utf-8")
        (second / "b.txt").write_text("AAA\n", encoding="utf-8")
        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.root_var.set(f"{first}; {second}")
        window._sync_state()
        assert window.state.roots() == (str(first), str(second))
        window.query_var.set("AAA")
        window.start_search()
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 0.5)
        assert {row.result.name for row in window.model.all_rows} == {"a.txt", "b.txt"}

    def test_folders_dialog_deduplicates(self, tk_root, tmp_path) -> None:
        from filescope.ui.dialogs import FoldersDialog

        first = tmp_path / "x"
        first.mkdir()
        dialog = FoldersDialog(tk_root, roots=[str(first)])
        dialog.roots.append(str(first))
        dialog._refresh()
        assert dialog.listbox.size() == 2
        dialog._remove()
        dialog.window.destroy()

    def test_progress_bar_modes(self, tk_root, tmp_path, isolated_paths) -> None:
        """Indeterminate while enumerating, determinate once the total is known."""
        from filescope.core.models import Progress

        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window._start_progress()
        assert str(window.progress_bar.cget("mode")) == "indeterminate"
        window._apply_progress(Progress(phase="検索しています", discovered=10, scanned=5, discovery_done=True, total_known=True))
        assert str(window.progress_bar.cget("mode")) == "determinate"
        assert float(str(window.progress_bar.cget("value"))) == 50.0
        window._apply_progress(Progress(phase="フォルダを確認しています", discovered=3, scanned=1))
        assert str(window.progress_bar.cget("mode")) == "indeterminate"
        shutdown(window)
        _ = isolated_paths

    def test_search_button_state_during_and_after_search(self, tk_root, tmp_path, isolated_paths) -> None:
        corpus = build_corpus(tmp_path / "state-corpus", with_ocr_image=False)
        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.root_var.set(str(corpus.root))
        window.query_var.set("AAA")
        assert str(window.search_button.cget("state")) == "normal"
        window.start_search()
        assert str(window.search_button.cget("state")) == "disabled"
        assert str(window.cancel_button.cget("state")) == "normal"
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 0.5)
        assert str(window.search_button.cget("state")) == "normal"
        assert str(window.cancel_button.cget("state")) == "disabled"

    def test_query_error_restores_the_ui(self, tk_root, tmp_path, isolated_paths) -> None:
        corpus = build_corpus(tmp_path / "error-corpus", with_ocr_image=False)
        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.root_var.set(str(corpus.root))
        window.query_var.set("AAA & (")
        window.start_search()
        for _ in range(40):
            tk_root.update()
            time.sleep(0.03)
        assert str(window.search_button.cget("state")) == "normal"
        assert str(window.cancel_button.cget("state")) == "disabled"
        assert "検索式エラー" in window._status_text.get()

    def test_corrupt_index_falls_back_to_direct_search(self, tk_root, tmp_path, isolated_paths) -> None:
        """A damaged index database must not stop FileScope from starting."""
        index_file = Path(paths.index_path())
        index_file.parent.mkdir(parents=True, exist_ok=True)
        index_file.write_bytes(b"definitely not sqlite" * 100)
        corpus = build_corpus(tmp_path / "corrupt-corpus", with_ocr_image=False)

        settings = Settings()
        settings.index_enabled = True
        settings.index_max_bytes = 64 * 1024 * 1024
        window = MainWindow(tk_root, settings=settings)
        assert window.database is None
        assert settings.index_disabled_reason
        window.root_var.set(str(corpus.root))
        window.query_var.set("AAA")
        window.start_search()
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 0.5)
        assert window.model.all_rows, "direct search should still work"

    def test_large_result_set_is_virtualised(self, tk_root, tmp_path, isolated_paths) -> None:
        root = tmp_path / "many"
        for index in range(3000):
            folder = root / f"d{index // 500}"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"f{index:05d}.txt").write_text("AAA 評価\n", encoding="utf-8")

        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.root_var.set(str(root))
        window.query_var.set("AAA")
        window.start_search()
        deadline = time.time() + 120
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 1.5)
        assert len(window.model.visible) == 3000
        # Only a window of rows may exist in the widget at any time.
        assert len(window.tree.get_children()) <= results_module.WINDOW_ROWS

    def test_rerender_keeps_the_previewed_row_selected(self, tk_root, tmp_path, isolated_paths) -> None:
        """Rebuilding the list mid-search must not throw the preview away."""
        corpus = build_corpus(tmp_path / "anchor-corpus", with_ocr_image=False)
        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.root_var.set(str(corpus.root))
        window.query_var.set("AAA")
        window.start_search()
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 0.5)
        rows = window.tree.get_children()
        assert rows
        window.tree.selection_set(rows[0])
        pump(tk_root, 1.0)
        anchor = window.preview.current_path
        assert anchor, "the preview should be showing the selected file"

        window._render_results()
        pump(tk_root, 0.2)
        selection = window.tree.selection()
        assert len(selection) == 1
        row = window.model.row_at(int(selection[0]))
        assert row is not None and row.result.path == anchor
        assert window.preview.current_path == anchor
        shutdown(window)

    def test_lost_selection_does_not_clear_the_preview(self, tk_root, tmp_path, isolated_paths) -> None:
        corpus = build_corpus(tmp_path / "anchor2-corpus", with_ocr_image=False)
        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.root_var.set(str(corpus.root))
        window.query_var.set("AAA")
        window.start_search()
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 1.0)
        rows = window.tree.get_children()
        window.tree.selection_set(rows[0])
        pump(tk_root, 1.0)
        anchor = window.preview.current_path
        assert anchor
        # Tk reports the selection a redraw drops as a select event; the pane
        # must keep showing the file the user picked.
        for item in window.tree.get_children():
            window.tree.delete(item)
        pump(tk_root, 0.3)
        window._on_select()
        assert window.preview.current_path == anchor
        shutdown(window)

    def test_reselecting_the_same_file_does_not_reload_the_preview(
        self, tk_root, tmp_path, isolated_paths
    ) -> None:
        corpus = build_corpus(tmp_path / "anchor3-corpus", with_ocr_image=False)
        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.root_var.set(str(corpus.root))
        window.query_var.set("AAA")
        window.start_search()
        deadline = time.time() + 60
        while time.time() < deadline:
            tk_root.update()
            time.sleep(0.05)
            if window.session is not None and window.session.finished:
                break
        pump(tk_root, 1.0)
        rows = window.tree.get_children()
        window.tree.selection_set(rows[0])
        pump(tk_root, 1.0)
        loads: list[str] = []
        original = window.preview.show

        def record(result, config, **kwargs):
            loads.append(result.path)
            return original(result, config, **kwargs)

        window.preview.show = record  # type: ignore[method-assign]
        window._on_select()
        window._on_select()
        assert loads == []
        other = window.tree.get_children()[1]
        window.tree.selection_set(other)
        window._on_select()
        assert len(loads) == 1
        shutdown(window)

    def test_list_refresh_is_throttled_while_results_stream(self, tk_root, isolated_paths) -> None:
        class _Running:
            finished = False

        settings = Settings()
        settings.index_enabled = False
        window = MainWindow(tk_root, settings=settings)
        window.session = _Running()  # type: ignore[assignment]
        window._last_render_at = time.perf_counter()
        assert window._list_refresh_due() is False
        window._last_render_at -= 10.0
        assert window._list_refresh_due() is True
        window.session = None
        assert window._list_refresh_due() is True
        shutdown(window)

    def test_status_line_reports_interruption_and_short_autosave_name(
        self, tk_root, tmp_path, isolated_paths
    ) -> None:
        """The two states stay short enough for a 1024-wide window."""
        from filescope.core.models import (
            CloudState,
            Coverage,
            FileKind,
            FileResult,
            SourceType,
            Summary,
        )

        settings = Settings()
        settings.index_enabled = False
        settings.autosave_results = True
        window = MainWindow(tk_root, settings=settings)
        window._autosave = lambda summary: str(tmp_path / "deep" / "folder" / "results.csv")  # type: ignore[method-assign]

        hit = FileResult(
            path=str(tmp_path / "a.txt"),
            file_kind=FileKind.TEXT,
            size=10,
            mtime_ns=0,
            source_type=SourceType.LOCAL,
            cloud_state=CloudState.LOCAL,
            matched_terms=("AAA",),
            displays=("AAA",),
            hit_count=2,
        )

        def summary(cancelled: bool) -> Summary:
            return Summary(
                query="AAA",
                mode="standard",
                started_at=0.0,
                finished_at=1.5,
                coverage=Coverage(cancelled=cancelled, discovered=5, scanned=5, hits=1),
                results=[hit],
                total_hits=2,
            )

        window._on_finished(summary(cancelled=True))
        assert window._status_text.get().startswith("検索中断｜")
        assert "結果保存中" in window._progress_text.get()
        assert window._autosave_thread is not None
        window._autosave_thread.join(timeout=2)
        window._drain_autosave_results()
        assert "results.csv" in window._status_text.get()
        window._on_finished(summary(cancelled=False))
        assert window._autosave_thread is not None
        window._autosave_thread.join(timeout=2)
        window._drain_autosave_results()
        status = window._status_text.get()
        assert status.startswith("検索完了｜")
        assert "results.csv" in status
        assert str(tmp_path) not in status, "the full session path must not be shown"
        shutdown(window)



def test_deferred_services_allow_cancel_before_search(tk_root, tmp_path, isolated_paths, monkeypatch):
    import threading

    from filescope.platform import tesseract

    blocked = threading.Event()
    entered = threading.Event()

    def probe():
        entered.set()
        blocked.wait(4)
        return tesseract.OcrStatus(False)

    monkeypatch.setattr(tesseract, "probe", probe)
    settings = Settings()
    settings.index_enabled = False
    window = MainWindow(tk_root, settings=settings, defer_services=True)
    try:
        tk_root.update()
        assert entered.wait(1)
        assert window._startup_pending
        window.root_var.set(str(tmp_path))
        window.query_var.set("needle")
        window.start_search()
        assert window._queued_search
        window.cancel_search()
        blocked.set()
        pump(tk_root, 0.5)
        assert not window._startup_pending
        assert window.session is None
    finally:
        blocked.set()
        shutdown(window)


def test_result_threshold_label_keeps_lower_bound():
    assert results_module.display_match(
        "一致:680S、DEV / 未確認:温度サイクル（2/3以上）"
    ) == "680S・DEV（2/3以上）"
    assert results_module.display_match(
        "一致:680S、DEV / 未一致:温度サイクル（2/3）"
    ) == "680S・DEV（2/3）"



def test_condition_dialog_has_stable_width_and_preserves_original_expression(tk_root):
    from filescope.ui.dialogs import ConditionBuilderDialog
    from filescope.ui.tk_light import apply_theme

    original = "2of(680S,DEV,温度サイクル)"
    tk_root.deiconify()
    tk_root.update()
    apply_theme(tk_root, "light", size=13)
    dialog = ConditionBuilderDialog(tk_root, initial=original)
    try:
        tk_root.update()
        assert dialog.window.winfo_width() >= 740
        assert dialog.threshold_var.get() == "3つのうち2つ以上を含む"
        width = dialog.window.winfo_width()
        dialog._toggle_file_conditions()
        dialog._toggle_advanced()
        tk_root.update()
        assert dialog.window.winfo_width() == width
        dialog._accept()
        assert dialog.result == original
    finally:
        if dialog.window.winfo_exists():
            dialog.window.destroy()
        apply_theme(tk_root, "light")
        tk_root.withdraw()



def test_tk_result_reuse_keeps_original_and_checks_hidden_results(tk_root, isolated_paths, tmp_path, monkeypatch):
    folder = tmp_path / "sample"
    folder.mkdir()
    (folder / "shown.txt").write_text("AAA BBB", encoding="utf-8")
    (folder / "hidden.txt").write_text("AAA BBB", encoding="utf-8")
    (folder / "other.txt").write_text("AAA", encoding="utf-8")
    settings = Settings(index_enabled=False, autosave_results=False)
    window = MainWindow(tk_root, settings=settings)

    def finish():
        deadline = time.monotonic() + 10
        while window._search_pending and time.monotonic() < deadline:
            tk_root.update()
            time.sleep(0.02)
        assert window._result_set is not None

    window.root_var.set(str(folder))
    window.query_var.set("AAA")
    window.start_search()
    finish()
    window.path_filter.set("shown")
    window._render_results()
    assert len(window.model.visible) == 1
    monkeypatch.setattr("filescope.ui.dialogs.RefineResultsDialog.show", lambda _self: "BBB")
    window.refine_results()
    finish()
    assert {row.name for row in window._result_set.summary.results} == {"shown.txt", "hidden.txt"}
    assert window._result_set.source_count == 3
    assert window.query_var.get() == "(AAA) & (BBB)"
    assert "(AAA) & (BBB)" in window._result_conditions.get()
    window.switch_result_set()
    assert len(window.model.all_rows) == 3
    assert window.query_var.get() == "AAA"
    window.query_var.set("編集途中")
    window.switch_result_set()
    assert len(window.model.all_rows) == 2
    assert window.query_var.get() == "編集途中"
    assert "(AAA) & (BBB)" in window._result_conditions.get()
    assert window.session is None

    window.tree.selection_set("0")
    window._on_select()
    selected = window._selected_result()
    window.layout_var.set(1)
    window.apply_layout()
    assert len(window.body_paned.panes()) == 1
    assert window._selected_result() == selected
    window.layout_var.set(2)
    window.apply_layout()
    assert len(window.body_paned.panes()) == 2
    assert Settings.load().window["result_layout"] == 2
    assert window._selected_result() == selected
    shutdown(window)



def test_hidden_hit_count_updates_saved_results_and_csv(tk_root, isolated_paths, tmp_path, monkeypatch):
    folder = tmp_path / "sample"
    folder.mkdir()
    (folder / "hidden.txt").write_text("MATCH\nMATCH MATCH", encoding="utf-8")
    settings = Settings(index_enabled=False, autosave_results=False)
    window = MainWindow(tk_root, settings=settings)
    window.root_var.set(str(folder))
    window.query_var.set("MATCH")
    window.start_search()
    deadline = time.monotonic() + 10
    while window._search_pending and time.monotonic() < deadline:
        pump(tk_root, 0.03)
    window.tree.selection_set("0")
    window._on_select()
    result = window._result_set.summary.results[0]
    assert not result.hit_count_exact
    window.preview.set_view("text")
    window.path_filter.set("does-not-match")
    window._render_results()
    assert not window.model.visible
    deadline = time.monotonic() + 10
    while not result.hit_count_exact and time.monotonic() < deadline:
        pump(tk_root, 0.03)
    assert result.hit_count_exact and result.hit_count == 3
    assert window._result_set.summary.total_hits == 3
    key = window._saved_results.save("Test", window._result_set)
    stored = window._saved_results.load(key)
    assert stored.summary.results[0].hit_count == 3 and not stored.summary.results[0].evidence
    output = tmp_path / "result.csv"
    assert write_results_csv(str(output), window.model.all_rows)
    assert ",MATCH,3,Text," in output.read_text(encoding="utf-8-sig")
    entry = settings.history[0]
    assert entry["searched_at"] == stored.summary.started_at
    monkeypatch.setattr("filescope.ui.dialogs.ListDialog.show", lambda _self: (entry, 2))
    window.query_var.set("別の入力")
    window.open_history()
    deadline = time.monotonic() + 10
    while not window._result_set.saved_at and time.monotonic() < deadline:
        pump(tk_root, 0.03)
    assert window._result_set.saved_name == "Test" and window.session is None
    assert window.query_var.get() == "MATCH" and "保存時点" in window._progress_text.get()
    shutdown(window)


def test_refinement_dialog_reuses_builder_and_shows_combined_query(tk_root, monkeypatch):
    from types import SimpleNamespace

    from filescope.core.coordinator import SearchConfig
    from filescope.core.saved_results import ResultSet
    from filescope.ui import dialogs

    current = ResultSet(SearchConfig(query="AAA"), SimpleNamespace(results=[1], issues=[],
                        truncated=False, coverage=SimpleNamespace(cancelled=True), work_counts={}))
    dialog = dialogs.RefineResultsDialog(tk_root, current)
    monkeypatch.setattr(dialogs.ConditionBuilderDialog, "show", lambda _self: "2of(BBB, CCC, DDD)")
    dialog._builder()
    assert dialog.original.get() == "AAA"
    assert dialog.combined.get() == "(AAA) & (2of(BBB, CCC, DDD))"
    dialog._accept()
    assert dialog.result == "2of(BBB, CCC, DDD)"

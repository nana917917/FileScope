"""Preview race tests (spec sections 26-27).

Selecting A then B then C must end with C's content: a slow A must never
overwrite the pane, and the phase-2 callback must report the file it analysed.
"""

from __future__ import annotations

import gc
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from filescope.config import Settings
from filescope.core.models import Chunk, ChunkKind, CloudState, FileKind, FileResult, SourceType
from filescope.ui.preview import PreviewContent, PreviewPane
from filescope.ui.state import UiState

tk = pytest.importorskip("tkinter")
pytestmark = pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")


def make_result(tmp_path, name: str) -> FileResult:
    path = tmp_path / name
    path.write_text(f"{name} body\n", encoding="utf-8")
    return FileResult(
        path=str(path),
        file_kind=FileKind.TEXT,
        size=path.stat().st_size,
        mtime_ns=path.stat().st_mtime_ns,
        source_type=SourceType.LOCAL,
        cloud_state=CloudState.LOCAL,
        matched_terms=(name,),
        displays=(name,),
        hit_count=1,
        hit_count_exact=False,
    )


def test_stale_preview_result_is_dropped(tk_session_root, tmp_path) -> None:
    root = tk_session_root
    pane = PreviewPane(root)
    config = UiState(root=str(tmp_path)).to_config(Settings())
    slow = make_result(tmp_path, "slow.txt")
    skipped = make_result(tmp_path, "skipped.txt")
    fast = make_result(tmp_path, "fast.txt")
    started = threading.Event()
    calls = []

    def build(entry, _options, _chunks, _cancel):
        calls.append(entry.name)
        if entry.name == slow.name:
            started.set()
            time.sleep(0.5)
        return PreviewContent(title=entry.name, lines=[entry.name + " body"], locations=["1行"])

    pane._build = build
    pane.show(slow, config)
    assert pane._worker is None
    pane.set_view("text")
    assert started.wait(2)
    pane.show(skipped, config)
    pane.set_view("text")
    pane.show(fast, config)
    pane.set_view("text")
    deadline = time.time() + 5
    while time.time() < deadline:
        root.update()
        if "fast.txt body" in pane.text.get("1.0", "end"):
            break
        time.sleep(0.05)
    assert "fast.txt body" in pane.text.get("1.0", "end")
    assert pane.title_var.get() == "fast.txt"
    assert calls == ["slow.txt", "fast.txt"]
    pane.stop()
    pane.destroy()


def test_phase2_callback_carries_its_own_file(tmp_path) -> None:
    """_on_preview_chunks must use the analysed file, not the current selection."""
    from filescope.ui.main_window import MainWindow

    class Fake:
        _on_preview_chunks = MainWindow._on_preview_chunks
        _current_matcher = MainWindow._current_matcher

        def __init__(self) -> None:
            import queue

            self._full_scan_queue = queue.Queue()
            self.state = UiState(query="AAA")

    fake = Fake()
    analysed = make_result(tmp_path, "analysed.txt")
    selected_now = make_result(tmp_path, "selected.txt")
    fake._on_preview_chunks(  # type: ignore[attr-defined]
        analysed, [Chunk(text="AAA AAA", kind=ChunkKind.LINE, location="1行")],
        1, fake._current_matcher(),
    )
    generation, result, hits, _evidence, _terms, _displays = fake._full_scan_queue.get_nowait()
    assert generation == 1
    assert result is analysed
    assert hits == 2
    assert selected_now.path != result.path


def test_stale_phase2_cannot_update_new_search(tmp_path):
    import queue
    from types import SimpleNamespace

    from filescope.ui.main_window import MainWindow

    old = make_result(tmp_path, "same.txt")
    new = make_result(tmp_path, "same.txt")
    pending = queue.Queue()
    pending.put((1, old, 99, [], ("old",), ("old",)))
    fake = SimpleNamespace(_full_scan_queue=pending, _search_generation=2,
                           model=SimpleNamespace(visible=[SimpleNamespace(result=new)]))
    assert not MainWindow._apply_full_scan_updates(fake)
    assert new.hit_count == 1
    assert new.matched_terms == ("same.txt",)


def test_issue_open_runs_off_ui_thread_and_returns_failure(monkeypatch):
    import queue
    from types import SimpleNamespace

    from filescope.ui.main_window import MainWindow

    ui_thread = threading.get_ident()
    seen = []
    monkeypatch.setattr("filescope.ui.main_window.shell.open_path",
                        lambda path: (seen.append(threading.get_ident()) or (False, "denied")))
    fake = SimpleNamespace(_issue_action_queue=queue.Queue())
    MainWindow._run_issue_action(fake, "file", r"\\server\share\locked.txt")
    action, path, ok, error = fake._issue_action_queue.get(timeout=5)
    assert seen and seen[0] != ui_thread
    assert (action, path, ok, error) == ("file", r"\\server\share\locked.txt", False, "denied")



def test_pdf_renders_only_after_request_and_reports_actual_page_count(tk_session_root, tmp_path):
    from filescope.core.scanner import refresh_entry
    from tools.make_corpus import write_text_pdf

    # Collect any Tk widget cycles from preceding tests on the Tk thread.
    gc.collect()
    path = tmp_path / "demo.pdf"
    write_text_pdf(path, ["FIRST", "SECOND"])
    entry = refresh_entry(str(path))
    result = FileResult(path=str(path), file_kind=FileKind.PDF, size=entry.size,
                        mtime_ns=entry.mtime_ns, source_type=entry.source_type, cloud_state=entry.cloud_state)
    pane = PreviewPane(tk_session_root)
    pane.pack()
    pane.show(result, UiState().to_config(Settings()))
    assert pane._worker is None and pane._photo is None
    pane.set_view("image")
    deadline = time.monotonic() + 15
    while pane._photo is None and time.monotonic() < deadline:
        tk_session_root.update()
        time.sleep(0.02)
    canvas_info = [
        pane.canvas.itemcget(item, "text") for item in pane.canvas.find_all()
        if pane.canvas.type(item) == "text"
    ]
    assert pane._photo is not None and pane._pages == 2, canvas_info
    pane.stop()
    pane.destroy()

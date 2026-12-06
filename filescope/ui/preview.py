"""Preview pane: evidence for the selected file, built on demand.

Phase 2 of the JIT design: extraction happens only for the selected file, and
only the page the user is looking at is rendered. Nothing is generated for
files the user never selects. v5.1 adds the page-image view for PDFs
(spec sections 14-15 of the v5.1 brief).
"""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from collections import OrderedDict
from contextlib import closing, suppress
from dataclasses import dataclass, field
from tkinter import ttk

from ..core.models import ChunkKind, CloudState, FileEntry, FileKind, FileResult
from ..core.scanner import refresh_entry
from ..errors import StopExtraction
from ..extractors import extract
from ..extractors.base import ExtractOptions, Sink
from ..logging_setup import get_logger

log = get_logger("preview")

MAX_PREVIEW_CHARS = 40_000
MAX_PREVIEW_HIGHLIGHTS = 1_000
MAX_PREVIEW_SCAN_CHARS = 8_000_000
MAX_PREVIEW_SCAN_CHUNKS = 50_000
CACHE_LIMIT = 8
MAX_PIXELS = 12_000_000          # one page stays well under ~48MB
PAGE_CACHE_LIMIT = 3
ZOOM_STEPS = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0)


@dataclass
class PreviewContent:
    title: str
    lines: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    note: str = ""
    pages: int = 0
    complete: bool = False
    reusable: bool = False


class PreviewPane(ttk.Frame):
    def __init__(self, master, *, on_status=None, on_open=None) -> None:
        super().__init__(master)
        self.on_status = on_status
        self._cache: OrderedDict[tuple, PreviewContent] = OrderedDict()
        self._page_cache: OrderedDict[tuple, tuple[object, int]] = OrderedDict()
        self._match_indexes: list[str] = []
        self._match_index = 0
        self._token = 0
        self._current: FileResult | None = None
        self._config = None
        self._search_text = ""
        self._on_chunks = None
        self._pending: queue.Queue = queue.Queue()
        self._pending_pages: queue.Queue = queue.Queue()
        self._view = "text"
        self._page = 1
        self._pages = 0
        self._zoom = 1.0
        self._photo = None
        self._requested_page = None
        self._next_job = None
        self._worker: threading.Thread | None = None
        self._cancel_load = threading.Event()
        self._ocr_cache = None
        self._ocr_available = False

        self._on_open = on_open
        self._body_preview = None
        self._build_header()
        self._build_view_switch()
        self._build_text_view()
        self._build_image_view()
        self._poll_job = self.after(120, self._poll_pending)
        self._set_text("結果を選ぶと、ここに根拠（セル・ページ・段落）が表示されます。")

    # ------------------------------------------------------------ building
    def _build_header(self) -> None:
        header = ttk.Frame(self)
        header.pack(fill="x", padx=4, pady=(4, 2))
        self.title_var = tk.StringVar(value="プレビュー")
        self.filename_label = ttk.Label(header, textvariable=self.title_var, style="Section.TLabel")
        self.filename_label.pack(fill="x", anchor="w")
        header.bind("<Configure>", lambda event: self.filename_label.configure(wraplength=max(event.width - 8, 80)))
        controls = ttk.Frame(self)
        controls.pack(fill="x", padx=4, pady=(2, 0))
        if self._on_open is not None:
            ttk.Button(controls, text="原本を開く", command=self._on_open).pack(side="left", padx=(0, 3))
        self.match_var = tk.StringVar(value="")
        ttk.Button(controls, text="前へ", width=5, command=lambda: self.step(-1)).pack(side="left", padx=2)
        ttk.Button(controls, text="次へ", width=5, command=lambda: self.step(1)).pack(side="left", padx=2)
        ttk.Label(controls, textvariable=self.match_var, style="Muted.TLabel").pack(side="right", padx=4)
        modes = ttk.Frame(self)
        modes.pack(fill="x", padx=4, pady=3)
        self.view_choice = tk.StringVar(value="evidence")
        for label, value in (("一致箇所", "evidence"), ("本文", "text")):
            ttk.Radiobutton(modes, text=label, variable=self.view_choice, value=value,
                            command=lambda mode=value: self.set_view(mode)).pack(side="left", padx=(0, 8))
        self.info_var = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.info_var, style="Muted.TLabel").pack(anchor="w", padx=5)

    def _build_view_switch(self) -> None:
        self.view_bar = ttk.Frame(self)
        self.image_button = ttk.Button(self.view_bar, text="PDF画像", width=8, command=lambda: self.set_view("image"))
        self.image_button.pack(side="left", padx=3)
        self.page_prev = ttk.Button(
            self.view_bar, text="◀", width=3, command=lambda: self.change_page(-1), state="disabled"
        )
        self.page_prev.pack(side="left", padx=(8, 0))
        self.page_var = tk.StringVar(value="")
        ttk.Label(self.view_bar, textvariable=self.page_var).pack(side="left", padx=4)
        self.page_next = ttk.Button(
            self.view_bar, text="▶", width=3, command=lambda: self.change_page(1), state="disabled"
        )
        self.page_next.pack(side="left")
        ttk.Button(self.view_bar, text="拡大", width=5, command=lambda: self.change_zoom(1)).pack(
            side="left", padx=(10, 2)
        )
        ttk.Button(self.view_bar, text="縮小", width=5, command=lambda: self.change_zoom(-1)).pack(side="left")
        self.zoom_var = tk.StringVar(value="")
        ttk.Label(self.view_bar, textvariable=self.zoom_var, style="Muted.TLabel").pack(side="left", padx=4)
        self.view_bar.pack_forget()          # only shown for documents with pages

    def _build_text_view(self) -> None:
        self.text_frame = ttk.Frame(self)
        self.text_frame.pack(fill="both", expand=True, padx=(4, 0), pady=(0, 4))
        self.text = tk.Text(
            self.text_frame, wrap="word", height=20, width=46, undo=False, font="TkTextFont"
        )
        scroll = ttk.Scrollbar(self.text_frame, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set, state="disabled")
        self.text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.text.tag_configure("hit", background="#ffe680", foreground="#202020")
        self.text.tag_configure("current", background="#ffb347", foreground="#202020")
        self.text.tag_configure("location", foreground="#28795c")
        self.text.tag_configure("note", foreground="#777777")

    def _build_image_view(self) -> None:
        self.image_frame = ttk.Frame(self)
        self.canvas = tk.Canvas(self.image_frame, background=ttk.Style(self).lookup("Treeview", "background"), highlightthickness=0)
        hbar = ttk.Scrollbar(self.image_frame, orient="horizontal", command=self.canvas.xview)
        vbar = ttk.Scrollbar(self.image_frame, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=hbar.set, yscrollcommand=vbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")
        self.image_frame.rowconfigure(0, weight=1)
        self.image_frame.columnconfigure(0, weight=1)
        self.image_frame.pack_forget()

    # ------------------------------------------------------------- public
    def show(self, result: FileResult, config, *, search_text: str = "", on_chunks=None,
             ocr_cache=None, ocr_available: bool = False) -> None:
        self._invalidate()
        self._current = result
        self._config = config
        self._search_text = search_text
        self._on_chunks = on_chunks
        self._ocr_cache = ocr_cache
        self._ocr_available = ocr_available
        self._body_preview = None
        self._view = "evidence"
        self.view_choice.set("evidence")
        self._show_text_view()
        self._render_selected()

    def _invalidate(self) -> None:
        self._token += 1
        self._requested_page = None
        self._next_job = None
        self._cancel_load.set()
        self._cancel_load = threading.Event()

    def _schedule_load(self, target, *args) -> None:
        self._next_job = target, args
        self._launch_latest()

    def _launch_latest(self) -> None:
        if self._next_job is None or (self._worker is not None and self._worker.is_alive()):
            return
        target, args = self._next_job
        self._next_job = None
        self._worker = threading.Thread(target=target, args=args, name="filescope-preview", daemon=True)
        self._worker.start()

    def clear(self) -> None:
        self._invalidate()
        self._current = None
        self._body_preview = None
        self._match_indexes = []
        self.title_var.set("プレビュー")
        self.match_var.set("")
        self.info_var.set("")
        self.view_bar.pack_forget()
        self._set_text("結果を選ぶと、ここに根拠（セル・ページ・段落）が表示されます。")
        self._show_text_view()

    @property
    def current_path(self) -> str:
        """Path of the file currently shown (empty when the pane is cleared)."""
        return self._current.path if self._current is not None else ""

    def step(self, direction: int) -> None:
        if not self._match_indexes:
            return
        self._match_index = (self._match_index + direction) % len(self._match_indexes)
        self._focus_current()

    def stop(self) -> None:
        """Cancel pending timers so shutdown stays quiet."""
        self._invalidate()
        with suppress(tk.TclError):
            self.after_cancel(self._poll_job)

    # ------------------------------------------------------------ page view
    def set_view(self, view: str) -> None:
        if self._current is None:
            return
        self._invalidate()
        self._view = view
        self.view_choice.set(view)
        if view == "image":
            self._show_image_view()
            self._request_page()
            return
        self._show_text_view()
        if view == "text":
            self._body_preview = None
        self._render_selected()
        if view == "text":
            self._request_body()

    def _show_text_view(self) -> None:
        self.image_frame.pack_forget()
        self.text_frame.pack(fill="both", expand=True, padx=(4, 0), pady=(0, 4))

    def _show_image_view(self) -> None:
        self.text_frame.pack_forget()
        self.image_frame.pack(fill="both", expand=True, padx=(4, 0), pady=(0, 4))

    def change_page(self, delta: int) -> None:
        if self._pages <= 0:
            return
        target = min(max(1, self._page + delta), self._pages)
        if target == self._page:
            return
        self._page = target
        self.set_view("image")

    def change_zoom(self, direction: int) -> None:
        try:
            index = ZOOM_STEPS.index(self._zoom)
        except ValueError:
            index = 2
        index = min(max(0, index + direction), len(ZOOM_STEPS) - 1)
        self._zoom = ZOOM_STEPS[index]
        if self._view == "image":
            self._request_page()

    def _update_page_controls(self) -> None:
        if self._pages > 0 and self._current and self._current.file_kind is FileKind.PDF:
            current_frame = self.image_frame if self.image_frame.winfo_manager() else self.text_frame
            self.view_bar.pack(fill="x", padx=4, pady=(2, 2), before=current_frame)
            total = f" / {self._pages}" if self._view == "image" else ""
            self.page_var.set(f"{self._page}{total}ページ")
            self.zoom_var.set(f"{self._zoom * 100:.0f}%")
            self.page_prev.configure(state="normal" if self._page > 1 else "disabled")
            self.page_next.configure(state="normal" if self._page < self._pages else "disabled")
            self.image_button.configure(state="normal" if self._pdf_renderable() else "disabled")
        else:
            self.view_bar.pack_forget()

    def _pdf_renderable(self) -> bool:
        """Respect the search's cloud policy: never hydrate just for a preview."""
        if self._current is None:
            return False
        if self._current.cloud_state is not CloudState.ONLINE_ONLY:
            return True
        return self._config.online_files_policy == "fetch"

    def _request_page(self) -> None:
        if self._current is None or self._pages <= 0:
            return
        if not self._pdf_renderable():
            self._draw_note("オンライン専用ファイルのため画像表示は行いません（検索時の取得設定に従います）")
            return
        result = self._current
        key = (result.path, result.size, result.mtime_ns, self._page, self._zoom)
        self._requested_page = key
        self._draw_note("ページを読み込んでいます…")
        self._schedule_load(
            self._render_page, self._token, key, self._entry_for(result), self._page, self._zoom,
            self._config.online_files_policy, self._cache_value(self._page_cache, key),
        )

    def _render_page(self, token, key, entry, page, zoom, policy, cached) -> None:
        try:
            self._verify_entry(entry, policy)
            if cached is not None:
                image, pages = cached
            else:
                import pypdfium2 as pdfium

                from ..extractors.pdf import pdfium_lock

                with pdfium_lock, pdfium.PdfDocument(entry.path) as document:
                    pages = len(document)
                    with closing(document[page - 1]) as pdf_page, closing(pdf_page.render(scale=zoom * 1.5)) as bitmap:
                        image = bitmap.to_pil().copy()
                if image.width * image.height > MAX_PIXELS:
                    ratio = (MAX_PIXELS / (image.width * image.height)) ** 0.5
                    image = image.resize((max(1, int(image.width * ratio)), max(1, int(image.height * ratio))))
                self._verify_entry(entry, policy)
        except (OSError, ValueError) as exc:
            self._pending_pages.put((token, key, None, 0, str(exc)))
        except Exception as exc:
            self._pending_pages.put((token, key, None, 0, f"ページ画像を作成できませんでした（{type(exc).__name__}）"))
        else:
            self._pending_pages.put((token, key, image, pages, ""))

    def _show_photo(self, image) -> None:
        from PIL import ImageTk
        if image is None:
            self._draw_note("ページ画像を作成できませんでした")
            return
        self._photo = ImageTk.PhotoImage(image)   # keep a reference for Tk
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self._photo)
        self.canvas.configure(scrollregion=(0, 0, image.width, image.height))
        self.canvas.yview_moveto(0)

    def _draw_note(self, text: str) -> None:
        self.canvas.delete("all")
        self.canvas.create_text(12, 12, anchor="nw", text=text, fill="#666", width=320)
        self.canvas.configure(scrollregion=(0, 0, 340, 80))

    # ------------------------------------------------------------ loading
    def _entry_for(self, result: FileResult) -> FileEntry:
        return FileEntry(
            path=result.path,
            size=result.size,
            mtime_ns=result.mtime_ns,
            extension=os.path.splitext(result.path)[1].lower(),
            source_type=result.source_type,
            cloud_state=result.cloud_state,
        )

    @staticmethod
    def _cache_value(cache, key):
        value = cache.get(key)
        if value is not None:
            cache.move_to_end(key)
        return value

    def _verify_entry(self, entry: FileEntry, policy: str) -> None:
        current = refresh_entry(entry.path)
        if (current.size, current.mtime_ns) != (entry.size, entry.mtime_ns):
            raise ValueError("検索時からファイルが更新されています。再検索して確認してください。")
        if current.cloud_state is CloudState.ONLINE_ONLY and policy != "fetch":
            raise ValueError("オンライン専用ファイルです。取得設定を確認してください。")

    def _request_body(self) -> None:
        config = self._config
        result = self._current
        options = ExtractOptions(
            limits=config.limits,
            ocr_mode="off" if config.mode == "fast" and not result.from_index else config.pdf_ocr_mode,
            ocr_languages=config.ocr_languages,
            search_formula=config.search_formula,
            include_archives=config.include_archives,
            ocr_cache=self._ocr_cache,
            ocr_available=self._ocr_available,
        )
        key = (result.path, result.size, result.mtime_ns, options.ocr_mode, options.ocr_languages,
               options.search_formula, options.include_archives, repr(options.limits), options.ocr_available)
        cached = self._cache_value(self._cache, key) if result.hit_count_exact or not self._on_chunks else None
        self._schedule_load(
            self._load, self._token, key, self._entry_for(result), options, self._on_chunks,
            result, config.online_files_policy, cached, self._cancel_load,
        )

    def _load(self, token, key, entry, options, on_chunks, result, policy, cached, cancel) -> None:
        chunks: list = []
        ocr_writes: list[tuple] = []
        try:
            self._verify_entry(entry, policy)
            if cancel.is_set():
                return
            content = cached
            if content is None:
                from dataclasses import replace

                options = replace(options, ocr_cache_write=lambda *args: ocr_writes.append(args))
                content = self._build(entry, options, chunks, cancel)
                self._verify_entry(entry, policy)
                if options.ocr_cache is not None:
                    for args in ocr_writes:
                        options.ocr_cache.put(*args)
        except OSError:
            content = PreviewContent(result.name, note="原本が見つからないか、アクセスできません。")
        except ValueError as exc:
            content = PreviewContent(result.name, note=str(exc))
        except Exception as exc:
            log.debug("preview failed: %s", type(exc).__name__)
            content = PreviewContent(result.name, note="本文を読み込めませんでした。")
        if cancel.is_set():
            return
        if on_chunks is not None and content.complete and chunks:
            try:
                on_chunks(result, chunks)
            except Exception as exc:
                log.debug("preview callback failed: %s", type(exc).__name__)
        self._pending.put((token, key, content))

    def _poll_pending(self) -> None:
        while True:
            try:
                token, key, content = self._pending.get_nowait()
            except queue.Empty:
                break
            self._apply(token, key, content)
        while True:
            try:
                token, key, image, pages, error = self._pending_pages.get_nowait()
            except queue.Empty:
                break
            if token != self._token or key != self._requested_page or self._view != "image":
                continue
            if error:
                self._draw_note(error)
                continue
            self._pages = pages
            self._update_page_controls()
            self._page_cache[key] = image, pages
            while len(self._page_cache) > PAGE_CACHE_LIMIT:
                self._page_cache.popitem(last=False)
            self._show_photo(image)
        self._launch_latest()
        self._poll_job = self.after(100, self._poll_pending)

    def _apply(self, token: int, key: tuple, content: PreviewContent) -> None:
        if token != self._token or self._view != "text":
            return
        if content.reusable:
            self._cache[key] = content
            while len(self._cache) > CACHE_LIMIT:
                self._cache.popitem(last=False)
        self._body_preview = content
        self._render_selected()

    def _render_selected(self) -> None:
        result = self._current
        if result is None:
            return
        body = self._body_preview
        if self._view == "evidence":
            evidence = result.evidence[:100]
            lines = []
            locations = []
            remaining = MAX_PREVIEW_CHARS
            seen = set()
            for hit in evidence:
                key = (hit.location, hit.snippet)
                if key in seen:
                    continue
                seen.add(key)
                if remaining <= 0:
                    break
                snippet = hit.snippet[:remaining]
                lines.append(snippet)
                locations.append(hit.location)
                remaining -= len(snippet)
            content = PreviewContent(
                title=result.name, lines=lines, locations=locations,
                note=("取得済みの一致箇所です。本文を選ぶと原本を確認します。" if lines
                      else "保存された一致箇所はありません。原本を確認するには「本文」を選びます。"),
            )
        else:
            content = body or PreviewContent(
                title=result.name, lines=[], locations=[], note="本文を読み込み中…",
            )
        self._render(content, result)

    def _build(self, entry: FileEntry, options: ExtractOptions, chunks: list, cancel=None) -> PreviewContent:
        size = 0

        def collect(chunk):
            nonlocal size
            size += len(chunk.text)
            if size > MAX_PREVIEW_SCAN_CHARS or len(chunks) >= MAX_PREVIEW_SCAN_CHUNKS:
                raise StopExtraction("preview limit")
            chunks.append(chunk)

        try:
            result = extract(entry, entry.path, Sink(collect, cancel), options)
        except StopExtraction:
            result = None
        complete = bool(result and not (result.warnings or result.truncated or result.skipped))
        lines: list[str] = []
        locations: list[str] = []
        pages = 0
        total = 0
        if entry.extension.casefold() == ".pdf":
            pages = max((page_of(chunk.location) for chunk in chunks), default=0)
        for chunk in chunks:
            for line in str(chunk.text).splitlines() or [""]:
                if not line.strip():
                    continue
                snippet = line[:max(0, MAX_PREVIEW_CHARS - total)]
                lines.append(snippet)
                locations.append(chunk.location)
                total += len(snippet) + 1
                if total >= MAX_PREVIEW_CHARS:
                    break
            if total >= MAX_PREVIEW_CHARS:
                lines.append("…（以降省略）")
                locations.append("")
                break
        note = "" if complete else "本文の一部を表示しています。Hit数は確定できません。"
        if not lines and complete:
            note = "本文テキストが見つかりませんでした（スキャンPDFはOCR設定を確認してください）"
        return PreviewContent(
            title=os.path.basename(entry.path),
            lines=lines,
            locations=locations,
            note=note,
            pages=pages,
            complete=complete,
            reusable=complete,
        )

    # ------------------------------------------------------------ rendering
    def _render(self, content: PreviewContent, result: FileResult) -> None:
        self.title_var.set(content.title)
        self.info_var.set(info_line(result, content))
        self._pages = 0
        if result.file_kind is FileKind.PDF:
            page_hits = [page_of(hit.location) for hit in result.evidence
                         if hit.kind in (ChunkKind.PAGE, ChunkKind.OCR)]
            self._pages = max(content.pages, max(page_hits, default=1), 1)
            self._page = next((page for page in page_hits if page > 0), 1)
        self._update_page_controls()
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        terms = list(result.matched_terms) or ([self._search_text] if self._search_text else [])
        self._match_indexes = []
        last_location = ""
        for line, location in zip(content.lines, content.locations, strict=False):
            if location and location != last_location:
                self.text.insert("end", f"{location}\n", ("location",))
                last_location = location
            if len(self._match_indexes) >= MAX_PREVIEW_HIGHLIGHTS:
                self.text.insert("end", line + "\n")
                continue
            start_index = self.text.index("end-1c")
            self.text.insert("end", line + "\n")
            end_index = self.text.index("end-1c")
            for term in terms:
                if not term:
                    continue
                _highlight(self.text, start_index, end_index, term, self._match_indexes)
                if len(self._match_indexes) >= MAX_PREVIEW_HIGHLIGHTS:
                    break
        if len(self._match_indexes) >= MAX_PREVIEW_HIGHLIGHTS:
            self.text.insert("end", "一致箇所の強調は先頭1,000件まで表示します。\n", ("note",))
        if content.note:
            self.text.insert("end", content.note + "\n", ("note",))
        self.text.configure(state="disabled")
        self._match_index = 0
        self._focus_current()
        # A PDF opens in text view (fast); the page image stays one click away.


    def _focus_current(self) -> None:
        if not self._match_indexes:
            self.match_var.set("一致 0")
            return
        self.text.tag_remove("current", "1.0", "end")
        index = self._match_indexes[self._match_index]
        self.text.tag_add("current", index, f"{index}+1c")
        self.text.see(index)
        self.match_var.set(f"一致 {self._match_index + 1}/{len(self._match_indexes)}")

    def _set_text(self, value: str) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        if value:
            self.text.insert("end", value)
        self.text.configure(state="disabled")


def info_line(result: FileResult, content: PreviewContent) -> str:
    parts = [result.file_kind.value, _size(result.size)]
    if content.pages and result.file_kind is FileKind.PDF:
        parts.append(f"{content.pages}ページ")
    if result.matched_terms:
        parts.append("一致: " + " / ".join(result.matched_terms[:6]))
    return " ｜ ".join(part for part in parts if part)


def page_of(location: str) -> int:
    """Extract the page number from labels such as ``12ページ [OCR]``."""
    if not location:
        return 0
    digits = ""
    for char in location:
        if char.isdigit():
            digits += char
        elif digits:
            break
    return int(digits) if digits else 0


def _size(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{value}B"


def _highlight(text: tk.Text, start: str, end: str, term: str, found: list[str]) -> None:
    """Highlight every occurrence of ``term`` between two indexes."""
    position = start
    while len(found) < MAX_PREVIEW_HIGHLIGHTS:
        position = text.search(term, position, stopindex=end, nocase=True)
        if not position:
            break
        text.tag_add("hit", position, f"{position}+{len(term)}c")
        found.append(position)
        position = f"{position}+{max(1, len(term))}c"

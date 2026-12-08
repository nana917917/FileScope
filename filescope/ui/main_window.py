"""Main window: search form, file-centric results, preview, facets, coverage."""

from __future__ import annotations

import csv
import os
import queue
import sqlite3
import threading
import time
import tkinter as tk
from contextlib import suppress
from copy import copy
from dataclasses import replace
from tkinter import filedialog, messagebox, simpledialog, ttk

from .. import paths
from ..config import (
    MODE_DESCRIPTIONS,
    MODE_LABELS,
    OCR_MODE_LABELS,
    ONLINE_POLICY_LABELS,
    Settings,
)
from ..core import events
from ..core.coordinator import SearchSession
from ..core.models import (
    CLOUD_LABELS,
    SOURCE_LABELS,
    FileKind,
    FileResult,
    SourceType,
)
from ..core.paths import normalized_key
from ..core.query import describe_query, parse_query
from ..core.saved_results import NON_FILE_ISSUES, ResultSet, SavedResults, merge_retry
from ..core.scanner import refresh_entry
from ..diagnostics import collect as collect_diagnostics
from ..errors import QuerySyntaxError
from ..index.database import IndexDatabase
from ..logging_setup import get_logger
from ..ocr_cache import OcrCache
from ..platform import shell
from ..platform import tesseract as tesseract_module
from ..platform.tempfiles import purge_stale
from . import dialogs
from . import results as results_module
from .preview import PreviewPane
from .state import (
    UiState,
    apply_filters,
    apply_preset,
    display_kind,
    preset_from_state,
    record_history,
)

log = get_logger("ui")

DRAIN_MS = 200
#: While a search is running the UI drains more often: the events are cheap to
#: consume and the list only redraws when results actually arrived.
DRAIN_ACTIVE_MS = 100
DRAIN_BUDGET_SECONDS = 0.012
FULL_SCAN_BUDGET_SECONDS = 0.006
#: Rebuilding the result list costs ~15-30 ms per 1,000s of visible rows, so it
#: is capped while results stream in. Progress counters still update on every
#: drain; the list catches up at the end of the search.
LIST_REFRESH_MS = 400
MAX_ISSUE_ROWS = 500

#: One row rhythm for the whole form, so inputs, labels and buttons line up.
FORM_PAD_Y = 5
BTN_PAD = (9, 4)
#: Accent used for the primary action (matches the OCR highlight already used
#: in the result list, so no new colour enters the palette).
PRIMARY_BG = "#1f5f8b"
PRIMARY_ACTIVE_BG = "#17496b"


class MainWindow(ttk.Frame):
    def __init__(self, master: tk.Tk, *, settings: Settings, ocr_status=None, defer_services=False) -> None:
        super().__init__(master)
        self.master = master
        self.settings = settings
        self.state = UiState.from_settings(settings)
        self._startup_pending = defer_services
        self._queued_search = False
        self._startup_lock = threading.Lock()
        self._startup_result = None
        self._closing = False
        self.ocr_status = ocr_status or (
            tesseract_module.OcrStatus(False, message="OCRを確認中") if defer_services else tesseract_module.probe()
        )
        self.model = results_module.ResultModel()
        self.session: SearchSession | None = None
        self._result_set: ResultSet | None = None
        self._other_result_set: ResultSet | None = None
        self._search_pending = False
        self._condition_job = None
        self._run_scope = "all"
        self._run_origin: ResultSet | None = None
        self._run_form: dict | None = None
        self._retry_settings = ""
        self._saved_results = SavedResults()
        self._saved_queue: queue.Queue = queue.Queue()
        self._result_roots: tuple[str, ...] = ()
        self.database: IndexDatabase | None = None
        self.ocr_cache = OcrCache()
        self._coverage_text = tk.StringVar(value="")
        self._result_count_text = tk.StringVar(value="")
        self._status_text = tk.StringVar(value="")
        self._progress_text = tk.StringVar(value="待機中")
        self._index_text = tk.StringVar(value="")
        self._refine_var = tk.StringVar(value="")
        self._kind_filter_vars: dict[str, tk.BooleanVar] = {}
        self._kind_filter_button: ttk.Menubutton | None = None
        self._issue_rows = 0
        self._issue_counts: dict[str, int] = {}
        self._window_start = 0
        self._rendered_capacity = 0
        self._last_render_at = 0.0
        self._full_scan_queue: queue.Queue = queue.Queue()
        self._issue_action_queue: queue.Queue = queue.Queue()
        self._autosave_result_queue: queue.Queue = queue.Queue()
        self._autosave_thread: threading.Thread | None = None
        self._search_generation = 0
        self.query_font = "TkTextFont"

        self.pack(fill="both", expand=True)
        self._build_menu()
        self._build_form()
        self._build_body()
        self._rebuild_facets()
        self._build_status()
        self._bind_keys()
        if defer_services:
            self._index_text.set("索引を確認中")
            self.ocr_label.configure(text="OCRを確認中")
            self.after_idle(self._start_services)
        else:
            self._open_index()
            self._update_index_label()
        self._drain_job = self.after(DRAIN_MS, self._drain_events)

    def _start_services(self) -> None:
        max_bytes = self.settings.index_max_bytes if self.settings.index_enabled else 0

        def prepare():
            database = None
            error = ""
            started = time.perf_counter()
            ocr = tesseract_module.OcrStatus(False, message="OCR確認に失敗しました")
            try:
                ocr = tesseract_module.probe()
            except Exception:
                log.warning("startup OCR probe failed")
            ocr_time = time.perf_counter()
            status = None
            try:
                if max_bytes > 0:
                    database = IndexDatabase(paths.index_path(), max_bytes=max_bytes)
                    status = database.status()
            except Exception as exc:
                error = type(exc).__name__
            with self._startup_lock:
                if self._closing:
                    if database is not None:
                        database.close()
                    return
                self._startup_result = ocr, database, status, error, max_bytes
            log.info("startup services: ocr=%.3fs index=%.3fs", ocr_time - started, time.perf_counter() - ocr_time)
            purge_stale()

        threading.Thread(target=prepare, daemon=True, name="filescope-startup").start()

    def _apply_startup_result(self) -> None:
        with self._startup_lock:
            result = self._startup_result
            self._startup_result = None
        if result is None:
            return
        self.ocr_status, self.database, status, error, prepared_size = result
        current_size = self.settings.index_max_bytes if self.settings.index_enabled else 0
        if prepared_size != current_size:
            if self.database is not None:
                self.database.close()
                self.database = None
            self._start_services()
            return
        self._startup_pending = False
        self.settings.index_disabled_reason = error
        self.ocr_label.configure(text=f"OCR: {self.ocr_status.language_expression or '未導入'}")
        self._index_text.set(
            f"索引: {status.files:,}ファイル / {human_size(status.size_bytes)}" if status is not None
            else ("索引: 確認エラー" if error else "索引: OFF")
        )
        if self._queued_search:
            self._queued_search = False
            self.after_idle(self.start_search)

    # ------------------------------------------------------------- building
    def _build_menu(self) -> None:
        menu = tk.Menu(self.master)
        file_menu = tk.Menu(menu, tearoff=0)
        file_menu.add_command(label="検索結果を名前を付けて保存…", command=self.save_search_results)
        file_menu.add_command(label="保存済み結果を開く・削除…", command=self.open_saved_results)
        file_menu.add_separator()
        file_menu.add_command(label="結果をCSV保存…", command=self.export_csv, accelerator="Ctrl+S")
        file_menu.add_command(label="検索条件をプリセット保存…", command=self.save_preset)
        file_menu.add_separator()
        file_menu.add_command(label="終了", command=self.on_close)
        menu.add_cascade(label="ファイル", menu=file_menu)

        search = tk.Menu(menu, tearoff=False)
        search.add_command(label="検索履歴…", command=self.open_history)
        search.add_command(label="プリセット…", command=self.open_presets)
        search.add_command(label="同じ条件でフォルダー全体を再検索", command=self.rerun_saved_query)
        search.add_command(label="問題のあるファイルを再試行…", command=self.retry_issues)
        search.add_command(label="検索時間と対象範囲…", command=self.show_search_timing)
        menu.add_cascade(label="検索", menu=search)

        appearance = tk.Menu(menu, tearoff=False)
        appearance.add_command(label="テーマと表示密度…", command=self.open_appearance)
        self.layout_var = tk.IntVar(value=_bounded_layout_value(self.settings, "result_layout", 0, 0, 2))
        for value, label in enumerate(("標準", "一覧重視", "プレビュー重視")):
            appearance.add_radiobutton(label=label, variable=self.layout_var, value=value, command=self.apply_layout)
        self.term_colors_var = tk.BooleanVar(value=bool(self.settings.window.get("term_colors", 1)))
        appearance.add_checkbutton(label="一致語を色分け", variable=self.term_colors_var, command=self.apply_term_colors)
        appearance.add_separator()
        appearance.add_command(label="一覧レイアウトを初期化", command=self.reset_result_layout)
        menu.add_cascade(label="表示", menu=appearance)

        settings = tk.Menu(menu, tearoff=False)
        settings.add_command(label="詳細設定…", command=self.open_settings, accelerator="Ctrl+D")
        settings.add_command(label="索引の状態…", command=self.open_index_status, accelerator="Ctrl+I")
        settings.add_command(label="診断情報…", command=self.open_diagnostics)
        menu.add_cascade(label="設定", menu=settings)

        help_menu = tk.Menu(menu, tearoff=0)
        help_menu.add_command(label="キーボードショートカット", command=self.open_shortcuts)
        help_menu.add_command(label="Privacy / 外部送信について", command=self.show_privacy)
        menu.add_cascade(label="ヘルプ", menu=help_menu)
        self.master.configure(menu=menu)

    def _build_form(self) -> None:
        """Search form.

        Laid out with grid weights so the folder and query fields always use the
        full window width: the inputs stretch, the buttons keep a fixed size.
        Every button shares one padding so the rows keep the same height, and
        検索開始 is the only control drawn with an accent colour.
        """
        style = ttk.Style(self)
        style.configure("TButton", padding=BTN_PAD)
        # A slightly thicker sash makes the list/preview boundary visible.
        with suppress(tk.TclError):
            style.configure("Sash", sashthickness=8, gripcount=0)

        form = ttk.Frame(self, padding=(14, 9, 14, 3))
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="検索場所").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.root_var = tk.StringVar(value=self.state.root)
        self.root_combo = ttk.Combobox(form, textvariable=self.root_var, values=self.settings.recent_roots)
        self.root_combo.grid(row=0, column=1, sticky="ew", pady=(2, 0))
        folder_buttons = ttk.Frame(form)
        folder_buttons.grid(row=0, column=2, sticky="e", padx=(8, 0), pady=(2, 0))
        ttk.Button(folder_buttons, text="参照", width=6, command=self.choose_root).pack(side="left")
        ttk.Button(folder_buttons, text="＋追加", width=7, command=self.add_root).pack(side="left", padx=4)
        ttk.Button(folder_buttons, text="一覧", width=6, command=self.open_folders).pack(side="left")

        ttk.Label(form, text="検索文字").grid(
            row=1, column=0, sticky="w", padx=(0, 6), pady=(FORM_PAD_Y, 0)
        )
        self.query_var = tk.StringVar(value=self.state.query)
        query_entry = ttk.Entry(form, textvariable=self.query_var, font=self.query_font)
        query_entry.grid(row=1, column=1, sticky="ew", pady=(FORM_PAD_Y, 0))
        query_entry.bind("<Return>", lambda _event: self.start_search())
        self.query_entry = query_entry
        # The primary action uses a classic button: the Windows ttk theme ignores
        # background colours, and 検索開始 is the one control that must stand out.
        self.search_button = tk.Button(
            form,
            text="検索開始",
            command=self.start_search,
            font="TkDefaultFont",
            background=PRIMARY_BG,
            foreground="#ffffff",
            activebackground=PRIMARY_ACTIVE_BG,
            activeforeground="#ffffff",
            disabledforeground="#e6e6e6",
            padx=16,
            pady=4,
            relief="raised",
            borderwidth=1,
            highlightthickness=0,
            cursor="hand2",
        )
        self.search_button.grid(row=1, column=2, sticky="e", padx=(8, 0), pady=(FORM_PAD_Y, 0))

        self.advanced_search = ttk.Frame(self, padding=(14, 4))
        self.advanced_search.columnconfigure(1, weight=1)
        ttk.Label(self.advanced_search, text="除外語").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.exclude_var = tk.StringVar(value=self.state.exclude_query)
        ttk.Entry(self.advanced_search, textvariable=self.exclude_var).grid(row=0, column=1, sticky="ew")
        mode_row = ttk.Frame(self.advanced_search)
        mode_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.mode_var = tk.StringVar(value=self.state.mode)
        mode_frame = ttk.Frame(mode_row)
        mode_frame.pack(side="left")
        ttk.Label(mode_frame, text="検索モード", style="Section.TLabel").pack(side="left", padx=(0, 6))
        for mode in ("fast", "standard", "full"):
            ttk.Radiobutton(
                mode_frame,
                text=MODE_LABELS[mode],
                value=mode,
                variable=self.mode_var,
                command=self._update_mode_hint,
            ).pack(side="left", padx=(0, 6))
        self.mode_hint = ttk.Label(mode_row, text=MODE_DESCRIPTIONS[self.state.mode], style="Muted.TLabel")
        self.mode_hint.pack(side="left", padx=12)

        exact = ttk.Frame(self, padding=(14, 4, 14, 4))
        exact.pack(fill="x")
        self.kind_vars = {
            "excel": tk.BooleanVar(value=self.state.include_excel),
            "pdf": tk.BooleanVar(value=self.state.include_pdf),
            "word": tk.BooleanVar(value=self.state.include_word),
            "ppt": tk.BooleanVar(value=self.state.include_powerpoint),
            "text": tk.BooleanVar(value=self.state.include_text),
            "unknown": tk.BooleanVar(value=self.state.include_unknown_text),
        }
        self.search_toolbar = exact
        target = ttk.Menubutton(exact, text="対象形式")
        target_menu = tk.Menu(target, tearoff=False)
        target.configure(menu=target_menu)
        target.pack(side="left", padx=4)
        for key, label in (
            ("excel", "Excel"),
            ("pdf", "PDF"),
            ("word", "Word"),
            ("ppt", "PPT"),
            ("text", "Text（CSV含む）"),
            ("unknown", "未知形式"),
        ):
            target_menu.add_checkbutton(label=label, variable=self.kind_vars[key])
        ttk.Button(exact, text="条件を作る…", command=self.open_condition_builder).pack(side="left", padx=4)
        ttk.Button(exact, text="検索オプション", command=lambda: self._toggle_section(
            self.advanced_search, before=self.search_toolbar)).pack(side="left", padx=4)
        self.cancel_button = ttk.Button(exact, text="中断", command=self.cancel_search, state="disabled")
        self.cancel_button.pack(side="left", padx=4)
        self.pause_button = ttk.Button(exact, text="一時停止", command=self.toggle_pause, state="disabled")
        self.pause_button.pack(side="left", padx=4)
        self.context_text = tk.StringVar()
        ttk.Label(exact, textvariable=self.context_text, style="Muted.TLabel").pack(side="left", padx=8)
        for variable in (self.mode_var, self.exclude_var, self._refine_var):
            variable.trace_add("write", self._update_search_context)
        self._update_search_context()
        self._condition_text = tk.StringVar()
        meaning = ttk.Label(self, textvariable=self._condition_text, style="Muted.TLabel", padding=(16, 0, 16, 5))
        meaning.pack(fill="x")
        meaning.bind("<Configure>", lambda event: meaning.configure(wraplength=max(320, event.width - 32)))
        for variable in (self.query_var, self.exclude_var, self._refine_var):
            variable.trace_add("write", self._schedule_condition_meaning)
        self._schedule_condition_meaning()
        actions = exact
        self.ocr_label = ttk.Label(
            actions,
            text=(
                f"OCR: {self.ocr_status.language_expression or '利用可'}"
                if self.ocr_status.ready
                else "OCR: 未導入（クリックで診断）"
            ),
            style="Muted.TLabel",
        )
        self.ocr_label.pack(side="right", padx=10)
        self.ocr_label.bind("<Button-1>", lambda _e: self.open_diagnostics())
        ttk.Label(actions, textvariable=self._index_text, style="Muted.TLabel").pack(side="right", padx=6)

    @staticmethod
    def _toggle_section(frame, *, before=None):
        if frame.winfo_manager():
            frame.pack_forget()
        elif before is not None:
            frame.pack(fill="x", before=before, pady=(0, 4))
        else:
            frame.pack(fill="x")

    def _update_search_context(self, *_args):
        labels = [MODE_LABELS.get(self.mode_var.get(), self.mode_var.get())]
        if self.exclude_var.get().strip():
            labels.append("除外語あり")
        if self.state.refine_text.strip():
            labels.append("追加条件あり")
        elif self._refine_var.get().strip():
            labels.append("追加条件未適用")
        if self.state.part_number_mode:
            labels.append("品番検索")
        self.context_text.set(" · ".join(labels))

    def _schedule_condition_meaning(self, *_args) -> None:
        if self._condition_job is not None:
            self.after_cancel(self._condition_job)
        self._condition_job = self.after(160, self._show_condition_meaning)

    def _show_condition_meaning(self) -> None:
        self._condition_job = None
        state = replace(self.state, query=self.query_var.get(), exclude_query=self.exclude_var.get())
        query = state.combined_query()
        self._condition_text.set(describe_query(query, state.legacy_operator))

    def _schedule_filter(self, *_args):
        if self._filter_job is not None:
            self.after_cancel(self._filter_job)

        def apply():
            self._filter_job = None
            self._render_results()

        self._filter_job = self.after(160, apply)

    def open_appearance(self):
        from .tk_light import THEMES, apply_theme

        dialog = dialogs.Dialog(self.master, "テーマと表示密度", width=410, height=230)
        body = ttk.Frame(dialog, padding=18)
        body.pack(fill="both", expand=True)
        theme = tk.StringVar(value=THEMES.get(self.settings.theme, "ライト"))
        compact = tk.BooleanVar(value=bool(self.settings.window.get("compact_rows", 0)))
        size = tk.IntVar(value=_bounded_layout_value(self.settings, "font_size", 10, 9, 16))
        ttk.Label(body, text="テーマ").grid(row=0, column=0, sticky="w", padx=(0, 14), pady=5)
        ttk.Combobox(body, values=tuple(THEMES.values()), textvariable=theme, state="readonly").grid(row=0, column=1)
        ttk.Label(body, text="文字サイズ").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Spinbox(body, from_=9, to=16, textvariable=size, width=6).grid(row=1, column=1, sticky="w")
        ttk.Checkbutton(body, text="一覧をコンパクトにする", variable=compact).grid(row=2, column=1, sticky="w", pady=5)

        def accept():
            try:
                font_size = max(9, min(16, size.get()))
            except tk.TclError:
                font_size = 10
            self.settings.theme = next(key for key, value in THEMES.items() if value == theme.get())
            self.settings.window["font_size"] = font_size
            self.settings.window["compact_rows"] = int(compact.get())
            self.settings.save()
            apply_theme(self.master, self.settings.theme, size=font_size, compact=compact.get())
            self._apply_result_colors()
            self._fill_window(self._window_start)
            dialog._close(True)

        ttk.Button(body, text="適用", command=accept).grid(row=3, column=1, sticky="e", pady=12)
        dialog.show()

    def _build_body(self) -> None:
        ttk.Separator(self, orient="horizontal").pack(fill="x", padx=8, pady=(4, 0))
        body = ttk.Panedwindow(self, orient="horizontal")
        body.pack(fill="both", expand=True, padx=8, pady=4)
        self.body_paned = body
        self._sash_placed = False

        left = ttk.Frame(body)
        # The ttk sash is nearly invisible on the Windows theme, so the preview
        # side carries its own 1px edge; the pane stays draggable as before.
        right_edge = tk.Frame(body, highlightbackground="#c9c9c9", highlightthickness=0)
        right = ttk.Frame(right_edge)
        right.pack(fill="both", expand=True, padx=(1, 0))
        right_edge.configure(highlightthickness=1)
        body.add(left, weight=3)
        body.add(right_edge, weight=2)
        self._preview_container = right_edge

        results_bar = ttk.Frame(left)
        results_bar.pack(fill="x", pady=(0, 4))
        ttk.Label(results_bar, text="検索結果", style="Section.TLabel").pack(side="left")
        ttk.Label(results_bar, textvariable=self._result_count_text, style="Muted.TLabel").pack(side="left", padx=8)
        add_search = ttk.Menubutton(results_bar, text="追加検索")
        add_search.pack(side="left", padx=4)
        add_menu = tk.Menu(add_search, tearoff=False)
        add_menu.add_command(label="表示だけ絞り込む", command=lambda: self.path_filter_entry.focus_set())
        add_menu.add_command(label="結果内検索…", command=self.refine_results)
        add_menu.add_command(label="追加条件でフォルダー全体を再検索", command=lambda: self._toggle_section(
            self.refine_frame, before=self.facet_frame))
        add_menu.add_separator()
        add_menu.add_command(label="元の結果・結果内検索の切り替え", command=self.switch_result_set)
        add_search.configure(menu=add_menu)
        self._result_conditions = tk.StringVar()
        self._result_context_row = ttk.Frame(left)
        ttk.Button(self._result_context_row, text="条件・時間…", command=self.show_search_timing).pack(side="right")
        result_context = ttk.Label(self._result_context_row, textvariable=self._result_conditions, style="Muted.TLabel")
        result_context.pack(side="left", fill="x", expand=True)
        result_context.bind("<Configure>", lambda event: result_context.configure(wraplength=max(120, event.width - 8)))
        self.refine_frame = ttk.Frame(left)
        ttk.Label(self.refine_frame, text="追加条件（本文も再検索）").pack(side="left")
        entry = ttk.Entry(self.refine_frame, textvariable=self._refine_var)
        entry.pack(side="left", fill="x", expand=True, padx=6)
        entry.bind("<Return>", lambda _event: self.apply_refine())
        ttk.Button(self.refine_frame, text="再検索", command=self.apply_refine).pack(side="left")
        ttk.Button(self.refine_frame, text="解除", command=self.clear_refine).pack(side="left", padx=4)

        self.facet_frame = ttk.LabelFrame(left, text="結果の絞り込み", padding=4)
        self.facet_frame.pack(fill="x", pady=(0, 4))
        self.facet_inner = ttk.Frame(self.facet_frame)
        self.facet_inner.pack(fill="x")
        kind_button = ttk.Menubutton(self.facet_inner, text="種類: すべて")
        kind_button.pack(side="left", padx=2)
        kind_menu = tk.Menu(kind_button, tearoff=False)
        kind_button.configure(menu=kind_menu)
        self._kind_filter_button = kind_button
        self._kind_filter_menu = kind_menu
        self._kind_filter_vars = {}
        self._kind_filter_options = ("Excel", "CSV", "PDF", "Word", "PPT", "Text", "Archive", "?")
        kind_labels = {"Archive": "その他（Archive）", "?": "その他（未知形式）"}
        self._kind_filter_labels = kind_labels
        for kind in self._kind_filter_options:
            var = tk.BooleanVar(value=kind in self.state.facet_kinds)
            self._kind_filter_vars[kind] = var
            kind_menu.add_checkbutton(
                label=kind_labels.get(kind, kind),
                variable=var,
                command=lambda value=kind: self._toggle_facet("kind", value),
            )
        self.path_filter = tk.StringVar()
        ttk.Label(self.facet_inner, text="名前・パス").pack(side="left", padx=(5, 2))
        self.path_filter_entry = ttk.Entry(self.facet_inner, textvariable=self.path_filter, width=13)
        self.path_filter_entry.pack(side="left", padx=(0, 4))
        self._filter_job = None
        self.path_filter.trace_add("write", self._schedule_filter)
        self.source_facet_frame = ttk.Frame(self.facet_inner)
        self.source_facet_frame.pack(side="left", fill="x", expand=True)
        ttk.Button(self.facet_inner, text="解除", command=self.clear_facets).pack(side="right", padx=6)

        review_button = ttk.Menubutton(results_bar, text="一覧操作")
        review_button.pack(side="right", padx=2)
        review_menu = tk.Menu(review_button, tearoff=False)
        review_button.configure(menu=review_menu)
        review_menu.add_command(label="次の未確認資料", command=self.next_unconfirmed)
        review_menu.add_command(label="確認済みを切り替え", command=self.toggle_confirmed)
        self.review_filter = tk.StringVar(value="all")
        for label, value in (("すべて表示", "all"), ("未確認だけ表示", "new"), ("確認済みだけ表示", "done")):
            review_menu.add_radiobutton(label=label, value=value, variable=self.review_filter,
                                        command=self.apply_review_filter)
        review_menu.add_separator()
        for label, scope in (("選択行", "selected"), ("表示中", "visible"), ("すべて", "all")):
            review_menu.add_command(label=f"{label}をExcel向けにコピー", command=lambda s=scope: self.copy_results(s))
        column_button = ttk.Menubutton(results_bar, text="列表示")
        column_button.pack(side="right", padx=4)
        column_menu = tk.Menu(column_button, tearoff=False)
        column_button.configure(menu=column_menu)
        self._column_vars = {}
        default_columns = {"confirmed", "name", "displays", "hits", "kind", "path"}
        for key, label, _width in results_module.COLUMNS:
            var = tk.BooleanVar(value=bool(self.settings.window.get(
                f"show_column_{key}", int(key in default_columns))))
            self._column_vars[key] = var
            column_menu.add_checkbutton(label=label, variable=var, command=self._update_columns)

        tree_area = ttk.Frame(left)
        tree_area.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(
            tree_area,
            columns=tuple(key for key, _l, _w in results_module.COLUMNS),
            show="tree headings",
            selectmode="browse",
        )
        self.tree.column("#0", width=25, minwidth=25, stretch=False)
        from .tk_light import document_icons

        self.document_icons = document_icons(self.tree)
        for key, label, width in results_module.COLUMNS:
            self.tree.heading(key, text=label, command=lambda column=key: self.sort_by(column))
            if getattr(self.winfo_toplevel(), "filescope_light", False):
                width = self._result_width(key, width)
            saved_width = _bounded_layout_value(self.settings, f"column_{key}", width, 24, 2000)
            self.tree.column(key, width=saved_width, anchor="w", stretch=(key in ("name", "displays")))
        self._update_columns()
        self._apply_result_colors()

        self.scrollbar = ttk.Scrollbar(tree_area, orient="vertical", command=self._on_scroll)
        self.hscrollbar = ttk.Scrollbar(tree_area, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=self._on_tree_scroll, xscrollcommand=self.hscrollbar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.scrollbar.grid(row=0, column=1, sticky="ns")
        self.hscrollbar.grid(row=1, column=0, sticky="ew")
        tree_area.rowconfigure(0, weight=1)
        tree_area.columnconfigure(0, weight=1)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda _event: self.open_selected())
        self.tree.bind("<Button-3>", self._show_context_menu)
        self.tree.bind("<MouseWheel>", self._on_wheel)
        self.tree.bind("<Prior>", lambda _event: self._scroll_pages(-1))
        self.tree.bind("<Next>", lambda _event: self._scroll_pages(1))
        self.tree.bind("<Home>", lambda _event: self._scroll_to_edge(False))
        self.tree.bind("<End>", lambda _event: self._scroll_to_edge(True))
        self.tree.bind("<Up>", lambda _event: self._move_selection(-1))
        self.tree.bind("<Down>", lambda _event: self._move_selection(1))
        self.tree.bind("<Configure>", self._on_tree_configure)

        self.issue_summary = tk.StringVar(value="問題の記録 0件")
        ttk.Button(left, textvariable=self.issue_summary,
                   command=lambda: self._toggle_section(self.issues_frame)).pack(anchor="w", pady=(4, 0))
        issues_frame = ttk.LabelFrame(left, text="問題 / 未検索", padding=4)
        self.issues_frame = issues_frame
        self.issue_tree = ttk.Treeview(
            issues_frame, columns=("severity", "code", "path", "message"), show="headings", height=3
        )
        for key, label, width in (
            ("severity", "種別", 60),
            ("code", "コード", 120),
            ("path", "ファイル", 260),
            ("message", "内容", 420),
        ):
            self.issue_tree.heading(key, text=label)
            self.issue_tree.column(key, width=width, anchor="w", stretch=(key == "message"))
        self.issue_tree.tag_configure("issue_error", foreground="#a94442")
        self.issue_tree.tag_configure("issue_warn", foreground="#8a6d3b")
        self.issue_tree.tag_configure("issue_skip", foreground="#5a5a5a")
        self.issue_tree.pack(fill="x")
        self.issue_tree.bind("<Double-1>", lambda _event: self._open_issue_file())
        self.issue_tree.bind("<Button-3>", self._show_issue_context_menu)

        self.preview = PreviewPane(right, on_open=self.open_selected)
        self.preview.pack(fill="both", expand=True)
        self.preview.multi_color = self.term_colors_var.get()
        self.apply_layout(persist=False)
        # Without an explicit sash position the result pane (whose requested
        # width is the sum of its columns) can squeeze the preview to zero width.
        self.after(150, self._place_sash)
        body.bind("<Configure>", self._on_body_configure)

    @staticmethod
    def _result_width(key, default):
        return {"name": 285, "displays": 210, "path": 124}.get(key, default)

    def reset_result_layout(self):
        for key, _label, width in results_module.COLUMNS:
            value = self._result_width(key, width)
            self.tree.column(key, width=value)
            self.settings.window[f"column_{key}"] = value
            self._column_vars[key].set(key in {"confirmed", "name", "displays", "hits", "kind", "path"})
        self.settings.window["preview_ratio_per_mille"] = 370
        self.layout_var.set(0)
        self.apply_layout(persist=False)
        self._update_columns()
        self._place_sash(force=True)
        self.settings.save()

    def apply_term_colors(self) -> None:
        self.preview.multi_color = self.term_colors_var.get()
        self.settings.window["term_colors"] = int(self.term_colors_var.get())
        self.settings.save()
        self.preview.refresh_highlights()

    def apply_layout(self, *, persist: bool = True) -> None:
        mode = self.layout_var.get()
        visible = str(self._preview_container) in self.body_paned.panes()
        if mode == 1 and visible:
            self.body_paned.forget(self._preview_container)
        elif mode != 1 and not visible:
            self.body_paned.add(self._preview_container, weight=2)
        self.settings.window["result_layout"] = mode
        self._sash_placed = False
        self._place_sash(force=True)
        if persist:
            self.settings.save()

    def _place_sash(self, *, force: bool = False) -> None:
        if self.layout_var.get() == 1:
            return
        try:
            width = self.body_paned.winfo_width()
            if width < 400:
                return
            try:
                right_width = self.body_paned.winfo_width() - self.body_paned.sashpos(0)
            except tk.TclError:
                right_width = 0
            if not force and self._sash_placed and right_width >= 220:
                return
            ratio = _bounded_layout_value(self.settings, "preview_ratio_per_mille", 360, 200, 700) / 1000
            target = max(420, int(width * (1 - ratio)))
            if self.layout_var.get() == 2:
                target = max(265, int(width * 0.37))
            self.body_paned.sashpos(0, min(target, width - 300))
            self._sash_placed = True
        except tk.TclError:
            return

    def _on_body_configure(self, _event=None) -> None:
        # Only repair a collapsed preview; never fight a user-dragged sash.
        self.after(60, lambda: self._place_sash(force=False))

    def _build_status(self) -> None:
        """Progress bar + counters + the two status lines (v5.1 spec sections 11-12)."""
        bar = ttk.Frame(self, padding=(8, 2, 8, 6))
        bar.pack(fill="x")
        self.progress_bar = ttk.Progressbar(bar, mode="indeterminate", length=180)
        self.progress_bar.pack(side="left")
        ttk.Label(bar, textvariable=self._progress_text).pack(side="left", padx=10)
        def status_changed(*_args):
            value = self._status_text.get()
            if " / 自動保存:" in value:
                value = value.split(" / 自動保存:", 1)[1].strip()
            elif value == self._progress_text.get() or value.startswith(("検索完了", "検索終了", "検索中断")):
                value = ""
            status.configure(text=value)

        status = ttk.Label(bar, style="Muted.TLabel")
        status.pack(side="right")
        self._status_text.trace_add("write", status_changed)
        self._progress_text.trace_add("write", status_changed)
        ttk.Label(bar, text="外部送信なし / ローカル処理", style="Muted.TLabel").pack(side="right", padx=12)
        # Coverage answers "did it look at everything?" and stays on its own
        # line so it never competes with the progress line above.
        ttk.Label(self, textvariable=self._coverage_text, style="Muted.TLabel", padding=(8, 0, 8, 4)).pack(
            anchor="w"
        )

    def _bind_keys(self) -> None:
        self.master.bind("<Control-l>", lambda _e: self.query_entry.focus_set())
        self.master.bind("<Control-b>", lambda _e: self.open_condition_builder())
        self.master.bind("<Control-d>", lambda _e: self.open_settings())
        self.master.bind("<Control-i>", lambda _e: self.open_index_status())
        self.master.bind("<Control-s>", lambda _e: self.export_csv())
        self.master.bind("<F5>", lambda _e: self.start_search())
        self.master.bind("<F3>", lambda _e: self.preview.step(1))
        self.master.bind("<Shift-F3>", lambda _e: self.preview.step(-1))
        self.master.bind("<Control-f>", lambda _e: self._focus_preview_search())
        self.master.bind("<Control-Return>", lambda _e: self.reveal_selected())
        self.master.bind("<Escape>", lambda _e: self._on_escape())
        # Space toggles 確認済み only while the result list has focus; binding it
        # on the window would fire while the user types a space in the search box.
        self.tree.bind("<space>", lambda _e: (self.toggle_confirmed(), "break")[1])
        self.master.bind("<Control-Shift-C>", lambda _e: self.toggle_confirmed())

    # ------------------------------------------------------------- search
    def _sync_state(self) -> None:
        self.state.root = self.root_var.get().strip()
        self.state.query = self.query_var.get()
        self.state.exclude_query = self.exclude_var.get()
        self.state.mode = self.mode_var.get()
        self.state.include_excel = bool(self.kind_vars["excel"].get())
        self.state.include_pdf = bool(self.kind_vars["pdf"].get())
        self.state.include_word = bool(self.kind_vars["word"].get())
        self.state.include_powerpoint = bool(self.kind_vars["ppt"].get())
        self.state.include_text = bool(self.kind_vars["text"].get())
        self.state.include_unknown_text = bool(self.kind_vars["unknown"].get())

    def start_search(self) -> None:
        self._sync_state()
        roots = self.state.roots()
        if not roots:
            messagebox.showinfo("検索場所", "検索するフォルダを指定してください。")
            return
        # Avoid stat'ing roots on Tk: SMB and cloud-backed paths can block.
        # Discovery reports unavailable roots in the issue list.
        if not self.state.combined_query().strip():
            messagebox.showinfo("検索条件", "検索語またはメタ条件を指定してください。")
            return
        if self._startup_pending:
            self._queued_search = True
            self._progress_text.set("検索準備中 · OCRと索引を確認しています")
            self.cancel_button.configure(state="normal")
            return
        config = self.state.to_config(self.settings)
        try:
            parse_query(config.query, legacy_operator=config.legacy_operator)
        except QuerySyntaxError as exc:
            messagebox.showerror("検索式エラー", exc.message, parent=self.master)
            self._set_status(f"検索式エラー: {exc.message}")
            self.query_entry.focus_set()
            self.query_entry.selection_range(0, "end")
            return
        if self._search_busy():
            return
        for root in roots:
            self.settings.remember_root(root)
        self.root_combo.configure(values=self.settings.recent_roots)
        self._launch_search(config, form=preset_from_state(self.state, ""))

    def _search_busy(self) -> bool:
        if self._startup_pending or self._search_pending or (
            self.session is not None and not self.session.finished
        ):
            self._set_status("検索の準備または実行中です")
            return True
        return False

    def _launch_search(self, config, *, targets=None, scope="all", origin=None, form=None) -> None:
        self._search_generation += 1
        self._search_pending = True
        self._run_scope = scope
        self._run_origin = origin
        self._run_form = form
        if scope == "all":
            self._other_result_set = None
        self._result_set = None
        self._result_context_row.pack_forget()
        self.model.clear()
        self._window_start = 0
        self._clear_issues()
        self._render_results()
        self.preview.clear()
        self._status_text.set("")
        self._progress_text.set("検索準備中" if targets is None else f"指定ファイル {len(targets):,}件を確認中")
        self._start_progress()
        self.search_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.pause_button.configure(state="normal", text="一時停止")
        self._result_roots = config.roots
        self.session = SearchSession(config, target_paths=targets, database=self.database,
                                     ocr_cache=self.ocr_cache, ocr_available=self.ocr_status.ready)
        self.session.start()
        self._wake_drain()

    def _wake_drain(self) -> None:
        """Run the pending drain now instead of waiting for its timer."""
        with suppress(tk.TclError, ValueError):
            self.after_cancel(self._drain_job)
        self._drain_events()

    def cancel_search(self) -> None:
        if self._queued_search:
            self._queued_search = False
            self._progress_text.set("検索中断")
            self.cancel_button.configure(state="disabled")
            return
        if self.session is not None:
            self.session.cancel()
            self._progress_text.set("中断処理中…")

    def toggle_pause(self) -> None:
        if self.session is None:
            return
        paused = not self.session.paused
        self.session.set_paused(paused)
        self.pause_button.configure(text="再開" if paused else "一時停止")
        self._progress_text.set(
            f"一時停止中｜{self.session.coverage.scanned:,}件処理済み｜{self.session.coverage.hits:,}資料一致"
            if paused else "検索を再開しています…"
        )

    def _on_escape(self) -> None:
        if self.session is not None and not self.session.finished:
            self.cancel_search()
        else:
            self.master.destroy()

    def _update_mode_hint(self) -> None:
        self.mode_hint.configure(text=MODE_DESCRIPTIONS.get(self.mode_var.get(), ""))

    # -------------------------------------------------------------- events
    def _drain_events(self) -> None:
        """Coalesce UI updates while draining backend events."""
        if self._startup_pending:
            self._apply_startup_result()
        session = self.session
        needs_render = False
        if session is not None:
            processed = 0
            deadline = time.perf_counter() + DRAIN_BUDGET_SECONDS
            confirmed = self.settings.confirmed_set()
            while processed < 2000 and time.perf_counter() < deadline:
                try:
                    event = session.events.get_nowait()
                except queue.Empty:
                    break
                processed += 1
                if isinstance(event, events.ResultAdded):
                    self.model.add(
                        event.result,
                        confirmed=normalized_key(event.result.path) in confirmed,
                    )
                    needs_render = True
                elif isinstance(event, events.IssueAdded):
                    self._add_issue(event.issue)
                elif isinstance(event, events.Progressed):
                    self._apply_progress(event.progress)
                elif isinstance(event, events.CoverageChanged):
                    self._coverage_text.set(event.coverage.line())
                elif isinstance(event, events.QueryFailed):
                    self._search_pending = False
                    messagebox.showerror("検索式エラー", event.message)
                    self._stop_progress()
                    self._finish_buttons()
                    self._status_text.set(f"検索式エラー: {event.message}")
                    self._progress_text.set("検索エラー｜検索条件を確認してください")
                    self.query_entry.focus_set()
                    self.query_entry.selection_range(0, "end")
                elif isinstance(event, events.Finished):
                    self._on_finished(event.summary)
                    # ``_on_finished`` renders once with every result already in
                    # the model, so the throttled refresh above is not needed.
                    needs_render = False
            if self._search_pending and session.finished and session.summary and session.events.empty():
                self._on_finished(session.summary)
                needs_render = False
        self._drain_issue_action_results()
        self._drain_autosave_results()
        self._drain_saved_results()
        # Phase-2 updates only touch their own rows, so the selection and the
        # scroll position are preserved.
        self._apply_full_scan_updates()
        if needs_render:
            self._status_count()
            if self._list_refresh_due():
                self._render_results()
        self._drain_job = self.after(self._drain_interval(), self._drain_events)

    def _list_refresh_due(self) -> bool:
        """Throttle list rebuilds while results stream in (never at the end)."""
        if self.session is None or self.session.finished:
            return True
        return (time.perf_counter() - self._last_render_at) * 1000 >= LIST_REFRESH_MS

    def _drain_interval(self) -> int:
        """Drain more often while a search is running so results show up sooner."""
        if (session := self.session) and not session.finished:
            return DRAIN_ACTIVE_MS
        return DRAIN_MS

    def _on_finished(self, summary) -> None:
        self._search_pending = False
        scope, origin = self._run_scope, self._run_origin
        self._run_scope, self._run_origin = "all", None
        config = self.session.config if self.session else self.state.to_config(self.settings)
        summary.total_hits = sum(item.hit_count for item in summary.results)
        result_set = ResultSet(config, summary)
        self._finish_buttons()
        self._stop_progress()
        if scope == "retry" and origin is not None:
            merged = merge_retry(origin, summary, self.session.target_paths, settings=self._retry_settings)
            self._install_result_set(merged)
            if merged is origin:
                reason = "結果上限" if summary.truncated else "中断"
                self._set_status(f"再試行を終了（{reason}）｜元の結果を表示中")
            else:
                self._set_status(f"再試行 {summary.coverage.discovered:,}資料｜問題記録 {len(summary.issues):,}件")
            return
        if scope == "refine" and origin is not None:
            self._other_result_set = origin
            result_set = replace(
                result_set, scope="refine", source_count=len(origin.summary.results),
                source_limited=origin.incomplete or origin.source_limited,
            )
        self._result_set = result_set
        if scope == "refine" and origin is not None:
            self._sync_form_if_shown(origin.config, config)
        self._show_result_context(result_set)
        if len(self.model.all_rows) != len(summary.results):
            self.model.clear()
            confirmed = self.settings.confirmed_set()
            for row in summary.results:
                self.model.add(row, confirmed=normalized_key(row.path) in confirmed)
        status = self._result_set_status(result_set)
        self._rebuild_facets()
        self._render_results()
        if scope == "all":
            record_history(self.settings, config, len(summary.results), summary.elapsed, self._run_form,
                           searched_at=summary.started_at)
            self.settings.save()
        self._status_text.set(status)
        if scope == "all" and self.settings.autosave_results and summary.results:
            generation = self._search_generation
            self._progress_text.set(f"{status}｜結果保存中")
            self._autosave_thread = threading.Thread(
                target=self._autosave_worker,
                args=(generation, summary),
                daemon=True,
                name="filescope-autosave",
            )
            self._autosave_thread.start()
        else:
            self._progress_text.set(status)
        self._update_index_label()

    def _autosave_worker(self, generation: int, summary) -> None:
        """Write the final CSV away from Tk, then hand back a small status event."""
        try:
            path = self._autosave(summary)
            self._autosave_result_queue.put((generation, path, ""))
        except Exception as exc:  # keep a failed optional save from losing search completion
            log.warning("result autosave failed: %s", type(exc).__name__)
            self._autosave_result_queue.put((generation, "", type(exc).__name__))

    def _drain_autosave_results(self) -> None:
        while True:
            try:
                generation, path, error = self._autosave_result_queue.get_nowait()
            except queue.Empty:
                return
            if generation != self._search_generation:
                continue
            status = self._status_text.get()
            if path:
                status += f" / 自動保存: {os.path.basename(path)}"
            else:
                status += f" / 自動保存に失敗{f'（{error}）' if error else ''}"
            self._status_text.set(status)
            if self.session is not None and self.session.summary is not None:
                self._progress_text.set(status)

    # ----------------------------------------------------------- progress
    def _start_progress(self) -> None:
        """Indeterminate until the total file count is known (no fake percent)."""
        with suppress(tk.TclError):
            self.progress_bar.stop()
            self.progress_bar.configure(mode="indeterminate", maximum=100, value=0)
            self.progress_bar.start(60)

    def _stop_progress(self) -> None:
        with suppress(tk.TclError):
            self.progress_bar.stop()
            self.progress_bar.configure(mode="determinate", value=0)

    def _apply_progress(self, progress) -> None:
        self._progress_text.set(progress.line())
        with suppress(tk.TclError):
            fraction = progress.fraction
            if fraction is None:
                if self.progress_bar.cget("mode") != "indeterminate":
                    self.progress_bar.stop()
                    self.progress_bar.configure(mode="indeterminate")
                    self.progress_bar.start(60)
                return
            self.progress_bar.stop()
            if self.progress_bar.cget("mode") != "determinate":
                self.progress_bar.configure(mode="determinate", maximum=100)
            self.progress_bar.configure(value=fraction * 100)

    def _finish_buttons(self) -> None:
        self.search_button.configure(state="normal")
        self.cancel_button.configure(state="disabled")
        self.pause_button.configure(state="disabled", text="一時停止")

    def _set_status(self, message: str) -> None:
        self._status_text.set(message)

    def _add_issue(self, issue) -> None:
        self._issue_rows += 1
        severity = issue.severity.value
        self._issue_counts[severity] = self._issue_counts.get(severity, 0) + 1
        counts = " / ".join(
            f"{label} {self._issue_counts[key]:,}"
            for key, label in (("skip", "スキップ"), ("warn", "警告"), ("error", "エラー"))
            if self._issue_counts.get(key)
        )
        self.issue_summary.set(f"問題の記録 {self._issue_rows:,}件（{counts}）")
        if self._issue_rows > MAX_ISSUE_ROWS:
            return
        self.issue_tree.insert(
            "",
            "end",
            values=(issue.severity.value.upper(), issue.code, issue.path, issue.message),
            tags=(f"issue_{issue.severity.value}",),
        )

    def _clear_issues(self) -> None:
        for item in self.issue_tree.get_children():
            self.issue_tree.delete(item)
        self._issue_rows = 0
        self._issue_counts.clear()
        self.issue_summary.set("問題の記録 0件")
        self.issues_frame.pack_forget()

    # ------------------------------------------------------------- results
    def _update_columns(self) -> None:
        visible = [key for key, _label, _width in results_module.COLUMNS
                   if self._column_vars[key].get()]
        if not visible:
            self._column_vars["name"].set(True)
            visible = ["name"]
        self.tree.configure(displaycolumns=visible)
        for key, var in self._column_vars.items():
            self.settings.window[f"show_column_{key}"] = int(var.get())

    def _apply_result_colors(self):
        dark = self.settings.theme == "dark"
        for tag, options in results_module.TAGS.items():
            colors = dict(options)
            if dark and tag == "odd":
                colors["background"] = "#202733"
            if dark and tag in ("confirmed", "ocr"):
                colors["foreground"] = "#b7c9de"
            self.tree.tag_configure(tag, **colors)

    def _visible_rows(self) -> list:
        rows = apply_filters(self.model.all_rows, self.state, self.settings.confirmed_set())
        word = self.path_filter.get().strip().casefold()
        return [row for row in rows if word in row.result.path.casefold()] if word else rows

    def _render_results(self) -> None:
        self._last_render_at = time.perf_counter()
        rows = self._visible_rows()
        self.model.apply_view(rows)
        self._fill_window(self._window_start)
        self._status_count()

    def _status_count(self) -> None:
        total = len(self.model.all_rows)
        shown = len(self.model.visible)
        self._result_count_text.set(f"{total:,}資料一致" + (f" / {shown:,}資料表示" if shown != total else ""))

    def _fill_window(self, start: int) -> None:
        total = len(self.model.visible)
        capacity = self._visible_row_capacity()
        self._rendered_capacity = capacity
        start, window_end = results_module.visible_window(total, start, capacity)
        self._window_start = start
        selected = self._selected_result()
        anchor = selected.path if selected is not None else self.preview.current_path
        restore = ""
        for item in self.tree.get_children():
            self.tree.delete(item)
        for index, row in self.model.window(start, window_end):
            self.tree.insert(
                "",
                "end",
                iid=str(index),
                image=self.document_icons.get(display_kind(row.result), self.document_icons["?"]),
                values=results_module.values_for(row, self.ocr_status.ready, self._result_roots),
                tags=results_module.row_tags(row, index),
            )
            if anchor and row.result.path == anchor:
                restore = str(index)
        if restore:
            self.tree.selection_set(restore)
        self.scrollbar.set(*results_module.scrollbar_fractions(total, start, capacity))

    def _visible_row_capacity(self) -> int:
        """Estimate rows that fit in the current widget, rather than its cache window."""
        height = self.tree.winfo_height()
        if height <= 1:
            return max(1, int(self.tree.cget("height")))
        row_height = 0
        first_row_y = 0
        children = self.tree.get_children("")
        if children:
            box = self.tree.bbox(children[0])
            if box:
                first_row_y = box[1]
                row_height = box[3]
        if row_height <= 0:
            try:
                import tkinter.font as tkfont
                row_height = tkfont.nametofont("TkDefaultFont").metrics("linespace") + 6
            except tk.TclError:
                row_height = 20
        # Treeview height includes the column-heading band. Subtract its real
        # offset when rows exist; before first render, approximate one row.
        heading_height = first_row_y or row_height
        available = max(1, height - heading_height)
        return max(1, min(results_module.WINDOW_ROWS, available // max(1, row_height)))

    def _on_tree_configure(self, _event=None) -> None:
        if self.model.visible and self._visible_row_capacity() != self._rendered_capacity:
            self.after_idle(lambda: self._fill_window(self._window_start))

    def _scroll_pages(self, direction: int) -> str:
        self._fill_window(self._window_start + direction * self._visible_row_capacity())
        return "break"

    def _scroll_to_edge(self, end: bool) -> str:
        target = max(0, len(self.model.visible) - self._visible_row_capacity()) if end else 0
        self._fill_window(target)
        return "break"

    def _move_selection(self, direction: int) -> str:
        total = len(self.model.visible)
        if not total:
            return "break"
        selected = self._selected_result()
        current = next((i for i, row in enumerate(self.model.visible)
                        if selected is not None and row.result is selected), self._window_start)
        target = max(0, min(total - 1, current + direction))
        if target < self._window_start or target >= self._window_start + self._visible_row_capacity():
            self._fill_window(target)
        iid = str(target)
        if iid in self.tree.get_children(""):
            self.tree.selection_set(iid)
            self.tree.focus(iid)
            self.tree.see(iid)
            self._on_select()
        return "break"

    def _on_scroll(self, *args) -> None:
        total = max(1, len(self.model.visible))
        if args[0] == "moveto":
            start = int(float(args[1]) * total)
            self._fill_window(start)
        elif args[0] == "scroll":
            amount, what = int(args[1]), args[2]
            step = self._visible_row_capacity() if what == "pages" else 3
            self._fill_window(self._window_start + amount * step)

    def _on_tree_scroll(self, first: str, last: str) -> None:
        # Keep the scrollbar tied to the model, not to the visible window.
        total = len(self.model.visible)
        self.scrollbar.set(*results_module.scrollbar_fractions(
            total, self._window_start, self._visible_row_capacity()
        ))

    def _on_wheel(self, event) -> None:
        total = len(self.model.visible)
        if total <= self._visible_row_capacity():
            return
        units = max(1, abs(int(event.delta)) // 120)
        delta = -3 * units if event.delta > 0 else 3 * units
        self._fill_window(self._window_start + delta)
        return "break"

    def _refresh_row(self, index: int) -> None:
        row = self.model.row_at(index)
        if row is None or str(index) not in self.tree.get_children():
            return
        self.tree.item(
            str(index),
            values=results_module.values_for(row, self.ocr_status.ready, self._result_roots),
            tags=results_module.row_tags(row, index),
        )

    def sort_by(self, column: str) -> None:
        if self.model.sort_column == column:
            self.model.sort_descending = not self.model.sort_descending
        else:
            self.model.sort_column = column
            self.model.sort_descending = column in ("hits", "modified", "size", "relevance")
        self.state.sort_column = self.model.sort_column
        self.state.sort_descending = self.model.sort_descending
        self._render_results()

    def _selected_result(self) -> FileResult | None:
        selection = self.tree.selection()
        if not selection:
            return None
        row = self.model.row_at(int(selection[0]))
        return row.result if row else None

    def _on_select(self, _event=None) -> None:
        result = self._selected_result()
        if result is None:
            # A redraw during a search clears the Treeview selection, and Tk
            # reports that asynchronously as a select event. Keep showing the
            # file the user picked instead of flashing empty; a new search
            # clears the pane explicitly.
            return
        if result.path == self.preview.current_path:
            # Already displayed: do not restart the (expensive) load.
            return
        config = self._result_set.config if self._result_set else (
            self.session.config if self.session is not None else self.state.to_config(self.settings)
        )
        generation = self._search_generation
        matcher = self.session.matcher if self.session is not None else self._matcher_for(config)
        self.preview.show(
            result, config,
            ocr_cache=self.ocr_cache, ocr_available=self.ocr_status.ready,
            on_chunks=lambda item, chunks: self._on_preview_chunks(item, chunks, generation, matcher, config.roots),
        )

    def _on_preview_chunks(self, result, chunks, generation, matcher, roots=()) -> None:
        """Worker-thread callback: compute the exact hit set for one file.

        ``result`` is the file the chunks belong to (not whatever row happens to
        be selected now), so a fast A->B->C click sequence cannot write A's hits
        onto C's row.
        """
        if result.hit_count_exact:
            return
        if matcher is None:
            return
        from ..core.matcher import Outcome, RuntimeFlags
        from ..core.models import Chunk, ChunkKind, FileEntry

        entry = FileEntry(
            path=result.path,
            size=result.size,
            mtime_ns=result.mtime_ns,
            extension=os.path.splitext(result.path)[1].lower(),
            source_type=result.source_type,
            cloud_state=result.cloud_state,
        )
        state = matcher.make_state(entry, count_all=True,
                                   flags=RuntimeFlags(confirmed=result.confirmed, roots=roots))
        state.feed(Chunk(result.name, ChunkKind.NAME, "ファイル名"))
        state.feed(Chunk(result.directory, ChunkKind.PATH, "フォルダ"))
        for chunk in chunks:
            state.feed(chunk)
        if state.finish() is Outcome.ACCEPT:
            self._full_scan_queue.put(
                (
                    generation,
                    result,
                    state.hit_count,
                    state.evidence(),
                    state.matched_terms(),
                    state.displays(),
                )
            )

    def _current_matcher(self):
        return MainWindow._matcher_for(self.state.to_config(getattr(self, "settings", Settings())))

    @staticmethod
    def _matcher_for(config):
        from ..core.matcher import MatchOptions, QueryMatcher

        try:
            node = parse_query(config.query, legacy_operator=config.legacy_operator)
        except QuerySyntaxError:
            return None
        return QueryMatcher(node, MatchOptions(
            case_sensitive=config.case_sensitive, ignore_width=config.ignore_width,
            part_number_mode=config.part_number_mode, include_path_names=config.search_path_names,
        ))

    def _apply_full_scan_updates(self) -> bool:
        """UI-thread application of the phase-2 results."""
        updated = False
        deadline = time.perf_counter() + FULL_SCAN_BUDGET_SECONDS
        while time.perf_counter() < deadline:
            try:
                generation, result, hits, evidence, terms, displays = self._full_scan_queue.get_nowait()
            except queue.Empty:
                break
            if generation != self._search_generation or not self.model.contains_result(result):
                continue
            delta = hits - result.hit_count
            result.__dict__.update(hit_count=hits, hit_count_exact=True, evidence=list(evidence),
                                   matched_terms=tuple(terms), displays=tuple(displays))
            if self._result_set:
                self._result_set.summary.total_hits += delta
            updated = True
        if updated:
            self._render_results()
            self.preview.refresh_highlights()
        return updated

    def _selected_issue_path(self) -> str:
        selected = self.issue_tree.selection()
        if not selected:
            return ""
        values = self.issue_tree.item(selected[0], "values")
        return str(values[2]) if len(values) > 2 else ""

    def _show_issue_context_menu(self, event) -> None:
        row = self.issue_tree.identify_row(event.y)
        if row:
            self.issue_tree.selection_set(row)
        else:
            self.issue_tree.selection_remove(self.issue_tree.selection())
            return "break"
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="ファイルを開く", command=self._open_issue_file)
        menu.add_command(label="フォルダーを開く", command=self._reveal_issue_folder)
        menu.add_command(label="パスをコピー", command=self._copy_issue_path)
        menu.add_command(label="この問題ファイルを再試行…", command=lambda: self.retry_issues(
            selected=self._selected_issue_path()))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _open_issue_file(self) -> None:
        path = self._selected_issue_path()
        if path:
            self._run_issue_action("file", path)

    def _reveal_issue_folder(self) -> None:
        path = self._selected_issue_path()
        if path:
            self._run_issue_action("folder", os.path.dirname(path))

    def _run_issue_action(self, action: str, path: str) -> None:
        def run() -> None:
            if action == "file":
                ok, error = shell.open_path(path)
            else:
                ok, error = shell.open_path(path)
            self._issue_action_queue.put((action, path, ok, error))

        threading.Thread(target=run, daemon=True, name="filescope-issue-action").start()

    def _drain_issue_action_results(self) -> None:
        try:
            action, path, ok, error = self._issue_action_queue.get_nowait()
        except queue.Empty:
            return
        if not ok:
            target = "フォルダー" if action in ("folder", "reveal") else "ファイル"
            detail = error or "アクセスできないか、対象が見つかりません。"
            messagebox.showerror("開けません", f"{target}を開けませんでした。\n{path}\n\n{detail}", parent=self.master)

    def _copy_issue_path(self) -> None:
        path = self._selected_issue_path()
        if path:
            self.clipboard_clear()
            self.clipboard_append(path)

    # ------------------------------------------------------------- facets
    def _rebuild_facets(self) -> None:
        for child in self.source_facet_frame.winfo_children():
            child.destroy()
        counts_kind: dict[str, int] = {}
        counts_source: dict[str, int] = {}
        ocr_count = 0
        for row in self.model.all_rows:
            result = row.result
            kind = display_kind(result)
            counts_kind[kind] = counts_kind.get(kind, 0) + 1
            counts_source[result.source_type.value] = counts_source.get(result.source_type.value, 0) + 1
            if result.ocr_pages:
                ocr_count += 1
        selected_kinds = self.state.facet_kinds
        for kind, var in self._kind_filter_vars.items():
            var.set(kind in selected_kinds)
        if self._kind_filter_button is not None:
            active = len(selected_kinds)
            self._kind_filter_button.configure(text=f"種類: {active}件選択" if active else "種類: すべて")
        for index, kind in enumerate(self._kind_filter_options):
            label = self._kind_filter_labels.get(kind, kind)
            self._kind_filter_menu.entryconfigure(index, label=f"{label} ({counts_kind.get(kind, 0):,})")
        for source, count in sorted(counts_source.items(), key=lambda item: -item[1]):
            label = f"{SOURCE_LABELS.get(SourceType(source), source)} {count}"
            ttk.Button(
                self.source_facet_frame,
                text=label,
                width=len(label) + 2,
                command=lambda value=source: self._toggle_facet("source", value),
            ).pack(side="left", padx=2)
        if ocr_count:
            ttk.Button(
                self.source_facet_frame,
                text=f"OCRのみ {ocr_count}",
                command=self._toggle_ocr_facet,
            ).pack(side="left", padx=2)

    def _toggle_facet(self, group: str, value: str) -> None:
        target = self.state.facet_kinds if group == "kind" else self.state.facet_sources
        if value in target:
            target.discard(value)
        else:
            target.add(value)
        if group == "kind" and self._kind_filter_button is not None:
            active = len(self.state.facet_kinds)
            self._kind_filter_button.configure(text=f"種類: {active}件選択" if active else "種類: すべて")
            self._kind_filter_vars[value].set(value in self.state.facet_kinds)
        self._sync_state()
        self._render_results()

    def _toggle_ocr_facet(self) -> None:
        self.state.facet_ocr = not self.state.facet_ocr
        self._render_results()

    def clear_facets(self) -> None:
        self.path_filter.set("")
        self.state.facet_kinds.clear()
        self.state.facet_sources.clear()
        self.state.facet_ocr = False
        self.state.confirmed_only = False
        self.state.unconfirmed_only = False
        self.review_filter.set("all")
        for var in self._kind_filter_vars.values():
            var.set(False)
        if self._kind_filter_button is not None:
            self._kind_filter_button.configure(text="種類: すべて")
        self._render_results()

    def apply_refine(self) -> None:
        self.state.refine_text = self._refine_var.get()
        self._update_search_context()
        self._schedule_condition_meaning()
        self.start_search()

    def clear_refine(self) -> None:
        self._refine_var.set("")
        self.state.refine_text = ""
        self._update_search_context()
        self._schedule_condition_meaning()
        self.start_search()

    # ----------------------------------------------------------- saved results
    def _sync_form_if_shown(self, old, new) -> None:
        self._sync_state()
        draft = self.state.to_config(self.settings)
        if (draft.roots, draft.query, draft.mode, draft.legacy_operator) == (
            old.roots, old.query, old.mode, old.legacy_operator
        ):
            self.state.load_search_config(new)
            self._apply_state_to_form()

    def _show_result_context(self, result_set) -> None:
        config = result_set.config
        query = config.query if len(config.query) <= 120 else config.query[:117] + "…"
        meaning = describe_query(config.query, config.legacy_operator)
        root = config.roots[0] if config.roots else ""
        if len(root) > 58:
            root = "…" + root[-57:]
        if len(config.roots) > 1:
            root += f" ほか{len(config.roots) - 1}か所"
        text = f"表示結果の条件｜{MODE_LABELS.get(config.mode, config.mode)}｜{query}"
        if root:
            text += f"｜{root}"
        if meaning and not meaning.startswith("詳細条件："):
            text += "\n" + meaning
        self._result_conditions.set(text)
        if not self._result_context_row.winfo_manager():
            self._result_context_row.pack(fill="x", pady=(0, 4), before=self.facet_frame)
        coverage = result_set.summary.coverage
        if result_set.retry_coverage:
            self._coverage_text.set(f"元の検索｜{coverage.line()}  ｜  直近の再試行 {result_set.retry_coverage.discovered:,}資料")
        else:
            self._coverage_text.set(coverage.line())

    def _result_set_status(self, result_set: ResultSet) -> str:
        summary = result_set.summary
        if summary.truncated:
            label = "検索終了（結果上限）"
        elif summary.coverage.cancelled:
            label = "検索中断"
        elif result_set.retry_coverage:
            label = "再試行を反映した結果"
        elif result_set.incomplete:
            label = "検索終了（一部未確認あり）"
        else:
            label = "検索完了"
        parts = [label, f"{len(summary.results):,}資料一致", f"{summary.elapsed:.1f}秒"]
        if result_set.scope == "refine":
            parts.insert(0, f"結果内検索（元の一致 {result_set.source_count:,}件"
                         f"{'・元の結果に未確認あり' if result_set.source_limited else ''}）")
        if summary.work_counts.get("fast_pdf_direct"):
            parts.append("高速：直接読込のPDFはOCRなし")
        if result_set.retried_count:
            parts.append(f"現在の問題記録 {len(summary.issues):,}件")
        if summary.coverage.issues_omitted or result_set.retry_omitted:
            parts.append("問題記録上限・未記録あり")
        if result_set.saved_at:
            at = time.strftime("%Y-%m-%d %H:%M", time.localtime(summary.started_at))
            parts.insert(0, f"保存時点の結果「{result_set.saved_name}」｜検索日時 {at}")
        return "｜".join(parts)

    def _install_result_set(self, result_set: ResultSet) -> None:
        self._search_generation += 1
        self.session = None
        self._result_set = result_set
        self._result_roots = result_set.config.roots
        self._window_start = 0
        self.preview.clear()
        self.model.clear()
        self._clear_issues()
        confirmed = self.settings.confirmed_set()
        for row in result_set.summary.results:
            self.model.add(row, confirmed=normalized_key(row.path) in confirmed)
        for issue in result_set.summary.issues:
            self._add_issue(issue)
        self._rebuild_facets()
        self._render_results()
        self._show_result_context(result_set)
        status = self._result_set_status(result_set)
        self._progress_text.set(status)
        self._status_text.set(status)

    def refine_results(self) -> None:
        if self._search_busy():
            return
        current = self._result_set
        if current is None or not current.summary.results:
            messagebox.showinfo("結果内検索", "先に検索するか、保存済み結果を開いてください。", parent=self.master)
            return
        additional = dialogs.RefineResultsDialog(self.master, current).show()
        if not additional or not additional.strip():
            return
        config = replace(current.refinement(additional.strip()), confirmed=frozenset(self.settings.confirmed_set()))
        try:
            parse_query(additional, legacy_operator=config.legacy_operator)
            parse_query(config.query, legacy_operator=config.legacy_operator)
        except QuerySyntaxError as exc:
            messagebox.showerror("検索式エラー", exc.message, parent=self.master)
            return
        self._launch_search(config, targets=tuple(row.path for row in current.summary.results),
                            scope="refine", origin=current)

    def switch_result_set(self) -> None:
        if self._search_busy() or self._result_set is None or self._other_result_set is None:
            return
        previous = self._other_result_set
        self._sync_form_if_shown(self._result_set.config, previous.config)
        self._other_result_set = self._result_set
        self._install_result_set(previous)

    def rerun_saved_query(self) -> None:
        if self._search_busy() or self._result_set is None:
            return
        config = self._result_set.config
        if not messagebox.askyesno("全体を再検索", "この結果の検索式と設定で、検索場所の全体を検索しますか？",
                                   parent=self.master):
            return
        self._launch_search(replace(config, confirmed=frozenset(self.settings.confirmed_set())))

    def retry_issues(self, *, selected: str = "") -> None:
        if self._search_busy() or self._result_set is None:
            return
        current = self._result_set
        targets = tuple({
            normalized_key(issue.path): issue.path for issue in current.summary.issues
            if issue.path and issue.code not in NON_FILE_ISSUES
            and (not selected or normalized_key(issue.path) == normalized_key(selected))
        }.values())
        if not targets:
            messagebox.showinfo("問題ファイルの再試行",
                                "再試行できるファイルはありません。フォルダーの探索エラーは全体検索で確認できます。",
                                parent=self.master)
            return
        config = replace(current.config, limits=replace(self.settings.limits),
                         online_files_policy=self.state.online_files_policy,
                         confirmed=frozenset(self.settings.confirmed_set()))
        changes = []
        limit_labels = {"office_max_bytes": "Office", "pdf_max_bytes": "PDF", "text_max_bytes": "Text",
                        "unknown_text_max_bytes": "未知形式", "archive_max_bytes": "アーカイブ"}
        for field, previous in vars(current.config.limits).items():
            value = getattr(config.limits, field)
            if value != previous:
                title = limit_labels.get(field, field)
                values = f"{human_size(previous)} → {human_size(value)}" if field.endswith("_bytes") else f"{previous} → {value}"
                changes.append(f"{title}上限  {values}")
        old_policy = ONLINE_POLICY_LABELS[current.config.online_files_policy]
        new_policy = ONLINE_POLICY_LABELS[config.online_files_policy]
        changes.append(f"オンライン専用  {old_policy}" + (f" → {new_policy}" if new_policy != old_policy else "（検索時と同じ）"))
        if config.limits == current.config.limits:
            changes.insert(0, "サイズ上限は検索時と同じ")
        retry_settings = "\n".join(changes)
        if not messagebox.askyesno(
            "問題ファイルの再試行",
            f"記録されている問題ファイル {len(targets):,}件を元の条件で確認します。"
            f"\n\n{retry_settings}\n\nフォルダーの探索エラーは全体検索で確認できます。",
            parent=self.master,
        ):
            return
        self._retry_settings = retry_settings
        self._launch_search(config, targets=targets, scope="retry", origin=current)

    def _start_saved_task(self, action: str, method, *args, **kwargs) -> None:
        generation = self._search_generation

        def run():
            try:
                value = method(*args, **kwargs)
                self._saved_queue.put((action, generation, value, ""))
            except Exception as exc:
                self._saved_queue.put((action, generation, None, type(exc).__name__))

        threading.Thread(target=run, name="filescope-saved-results", daemon=True).start()

    def _drain_saved_results(self) -> None:
        while True:
            try:
                action, generation, value, error = self._saved_queue.get_nowait()
            except queue.Empty:
                return
            if generation != self._search_generation:
                continue
            if error:
                messagebox.showerror("保存済み結果", f"操作に失敗しました（{error}）", parent=self.master)
            elif action == "load" and not self._search_busy():
                self._other_result_set = None
                self._install_result_set(value)
                self.state.load_search_config(value.config)
                self._apply_state_to_form()
            elif action == "save":
                self._set_status("検索結果をローカルに保存しました")
            elif action == "delete":
                self._set_status("保存済み結果を削除しました")

    def save_search_results(self) -> None:
        if self._search_busy() or self._result_set is None:
            return
        current = self._result_set
        initial = time.strftime("検索結果 %Y-%m-%d %H:%M", time.localtime(current.summary.started_at))
        choice = dialogs.SaveResultsDialog(self.master, initial).show()
        if choice:
            name, evidence = choice
            self._start_saved_task("save", self._saved_results.save, name, current, include_evidence=evidence)

    def open_saved_results(self) -> None:
        if self._search_busy():
            return
        try:
            metadata = {entry[0]: entry for entry in self._saved_results.list()}
            storage = self._saved_results.size_bytes()
            entries = [
                (f"{name}   {time.strftime('%Y-%m-%d %H:%M', time.localtime(at))}   {count:,}資料", key)
                for key, name, at, count in metadata.values()
            ]
        except Exception as exc:
            messagebox.showerror("保存済み結果", f"一覧を読み込めません（{type(exc).__name__}）", parent=self.master)
            return
        choice = dialogs.ListDialog(self.master, title="保存済み結果", entries=entries, searchable=True,
                                    accept_label="結果を開く", alternate="削除…",
                                    detail=f"{len(entries):,}件｜ローカル保存領域 {human_size(storage)}",
                                    orderings={
                                        "検索日時が新しい順": lambda key: (-metadata[key][2], -key),
                                        "保存名順": lambda key: metadata[key][1].casefold(),
                                        "一致資料数が多い順": lambda key: -metadata[key][3],
                                    },
                                    empty_message="保存済み結果はありません").show()
        if choice is None:
            return
        key, delete = choice
        if not delete:
            self._start_saved_task("load", self._saved_results.load, key)
        elif messagebox.askyesno("保存済み結果の削除", "選んだ保存済み結果を削除しますか？", parent=self.master):
            self._start_saved_task("delete", self._saved_results.delete, key)

    def show_search_timing(self) -> None:
        if self._result_set is None:
            return
        current = self._result_set
        summary = current.summary
        labels = {
            "discovery": "対象の探索・メタデータ取得", "index_candidates": "索引候補生成",
            "index_read": "索引の確認・検索", "read": "Text等の読込・抽出",
            "office": "Office読込・本文抽出", "pdf": "PDF読込・本文抽出（OCRを含む）",
            "smb_copy": "SMBからのコピー", "ocr_render": "OCR画像化", "ocr": "OCR実行",
            "ocr_cache_read": "OCRキャッシュ確認", "ocr_cache_maintenance": "OCRキャッシュ整理",
            "index_write": "索引登録",
        }
        lines = [self._result_set_status(current), "", f"検索式  {current.config.query}",
                 f"検索モード  {MODE_LABELS.get(current.config.mode, current.config.mode)}",
                 "検索場所  " + " / ".join(current.config.roots), "", summary.coverage.line(),
                 "", f"実際の経過時間  {summary.elapsed:.2f}秒",
                 "処理別の累計時間（並列処理・内訳の重複を含む）"]
        lines.extend(f"{labels[key]}  {summary.timings[key]:.2f}秒" for key in labels if key in summary.timings)
        lines.append(f"OCR実行 {summary.work_counts.get('ocr_runs', 0):,}ページ / "
                     f"OCRキャッシュ利用 {summary.work_counts.get('ocr_cache_hits', 0):,}ページ")
        messagebox.showinfo("検索時間と対象範囲", "\n".join(lines), parent=self.master)

    # ------------------------------------------------------------ actions
    def open_selected(self) -> None:
        result = self._selected_result()
        if result is not None:
            self._selected_file_action(result, "file")

    def reveal_selected(self) -> None:
        result = self._selected_result()
        if result is not None:
            self._selected_file_action(result, "reveal")

    def open_excel_cell(self) -> None:
        result = self._selected_result()
        if result is None:
            return
        if result.file_kind is FileKind.EXCEL:
            for hit in result.evidence:
                if "!" in hit.location:
                    sheet, cell = hit.location.rsplit("!", 1)
                    self._selected_file_action(result, "cell", sheet=sheet, cell=cell)
                    return
        self._selected_file_action(result, "file")

    def _selected_file_action(self, result: FileResult, action: str, *, sheet: str = "", cell: str = "") -> None:
        from_snapshot = bool(self._result_set and self._result_set.saved_at)

        def run():
            if from_snapshot or action == "cell":
                try:
                    entry = refresh_entry(result.path)
                except OSError:
                    self._issue_action_queue.put((action, result.path, False, "原本が見つからないかアクセスできません。"))
                    return
                if action != "reveal" and (entry.size, entry.mtime_ns) != (result.size, result.mtime_ns):
                    self._issue_action_queue.put((action, result.path, False, "ファイルが更新されています。再検索して確認してください。"))
                    return
            if action == "reveal":
                success, error = shell.reveal_in_explorer(result.path)
            elif action == "cell":
                success, error = shell.open_excel_cell(result.path, sheet, cell)
                if not success:
                    success, error = shell.open_path(result.path)
            else:
                success, error = shell.open_path(result.path)
            self._issue_action_queue.put((action, result.path, success, error))

        threading.Thread(target=run, daemon=True, name="filescope-open-result").start()

    def copy_path(self) -> None:
        result = self._selected_result()
        if result is None:
            return
        self.master.clipboard_clear()
        self.master.clipboard_append(result.path)
        self._status_text.set("パスをコピーしました")

    def copy_content(self) -> None:
        result = self._selected_result()
        if result is None:
            return
        self.master.clipboard_clear()
        self.master.clipboard_append(results_module.copy_text_for(result))
        self._status_text.set("根拠テキストをコピーしました")

    def apply_review_filter(self) -> None:
        value = self.review_filter.get()
        self.state.confirmed_only = value == "done"
        self.state.unconfirmed_only = value == "new"
        self._render_results()

    def next_unconfirmed(self) -> None:
        rows = self.model.visible
        if not rows:
            return
        selection = self.tree.selection()
        start = int(selection[0]) + 1 if selection else 0
        for offset in range(len(rows)):
            index = (start + offset) % len(rows)
            if not rows[index].confirmed:
                self._fill_window(index)
                if self.tree.exists(str(index)):
                    self.tree.selection_set(str(index))
                    self.tree.focus(str(index))
                    self.tree.see(str(index))
                return
        self._set_status("表示中の未確認資料はありません")

    def copy_results(self, scope: str) -> None:
        if scope == "selected":
            selected = self._selected_result()
            items = [selected] if selected else []
        else:
            rows = self.model.visible if scope == "visible" else self.model.all_rows
            items = [row.result for row in rows]
        if items:
            self.clipboard_clear()
            self.clipboard_append(results_module.results_tsv(items))
            self._set_status(f"{len(items):,}資料をコピーしました")

    def show_same_name(self) -> None:
        selected = self._selected_result()
        if selected is None:
            return
        items = [row.result for row in self.model.all_rows if row.result.name.casefold() == selected.name.casefold()]
        dialog = dialogs.Dialog(self.master, "同名ファイルを確認", width=785, height=390)
        body = ttk.Frame(dialog, padding=10)
        body.pack(fill="both", expand=True)
        text = tk.Text(body, wrap="word", font="TkTextFont", padx=9, pady=7)
        text.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(body, orient="vertical", command=text.yview)
        scroll.pack(side="right", fill="y")
        text.configure(yscrollcommand=scroll.set)
        text.insert("end", f"{selected.name}（{len(items):,}件）\n")
        for item in items:
            text.insert("end", f"\n{item.directory}\n"
                        f"{results_module.format_time(item.mtime_ns)}　{results_module.format_size(item.size)}　"
                        f"Hit {results_module.hits_text(item)}\n{results_module.match_text(item)}\n")
        text.configure(state="disabled")
        ttk.Button(dialog, text="閉じる", command=dialog._cancel).pack(anchor="e", padx=10, pady=7)
        dialog.show()

    def toggle_confirmed(self) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        index = int(selection[0])
        row = self.model.row_at(index)
        if row is None:
            return
        key = normalized_key(row.result.path)
        confirmed = set(self.settings.confirmed_paths)
        if key in self.settings.confirmed_set():
            confirmed = {path for path in confirmed if normalized_key(path) != key}
            row.confirmed = False
        else:
            confirmed.add(row.result.path)
            row.confirmed = True
        self.settings.confirmed_paths = sorted(confirmed)
        self.settings.save()
        if self.state.confirmed_only or self.state.unconfirmed_only:
            self._render_results()
        else:
            self._refresh_row(index)

    def exclude_selected(self) -> None:
        result = self._selected_result()
        if result is None:
            return
        rows = [row for row in self.model.all_rows if row.result.path != result.path]
        self.model.all_rows = rows
        self._render_results()

    def search_this_folder(self) -> None:
        result = self._selected_result()
        if result is None:
            return
        self.root_var.set(result.directory)
        self._sync_state()
        self.start_search()

    def show_result_details(self):
        result = self._selected_result()
        if result is None:
            return
        dialog = dialogs.Dialog(self.master, "検索結果の詳細", width=670, height=320)
        text = tk.Text(dialog, wrap="word", font="TkTextFont", padx=12, pady=12)
        text.pack(fill="both", expand=True)
        conditions = "\n".join(result.displays)
        text.insert("end", f"{result.name}\n\n{conditions}\n\n{result.path}")
        text.configure(state="disabled")
        ttk.Button(dialog, text="閉じる", command=dialog._cancel).pack(anchor="e", padx=12, pady=8)
        dialog.show()

    def _show_context_menu(self, event) -> None:
        row_id = self.tree.identify_row(event.y)
        if row_id:
            self.tree.selection_set(row_id)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="開く", command=self.open_selected)
        menu.add_command(label="フォルダを開く", command=self.reveal_selected)
        menu.add_command(label="Excelの該当セルを開く", command=self.open_excel_cell)
        menu.add_separator()
        menu.add_command(label="ファイル名・一致条件・パスの全文…", command=self.show_result_details)
        menu.add_command(label="パスをコピー", command=self.copy_path)
        menu.add_command(label="一致内容をコピー", command=self.copy_content)
        menu.add_command(label="選択行をExcel向けにコピー", command=lambda: self.copy_results("selected"))
        menu.add_command(label="同名ファイルを確認…", command=self.show_same_name)
        menu.add_separator()
        menu.add_command(label="確認済みを切り替え", command=self.toggle_confirmed)
        menu.add_command(label="結果から除外", command=self.exclude_selected)
        menu.add_separator()
        menu.add_command(label="このフォルダだけ再検索", command=self.search_this_folder)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ------------------------------------------------------- dialogs & IO
    def choose_root(self) -> None:
        initial = self.root_var.get() or os.path.expanduser("~")
        chosen = filedialog.askdirectory(initialdir=initial, title="検索するフォルダ")
        if chosen:
            self.root_var.set(os.path.normpath(chosen))
            self._sync_state()
            self.settings.remember_root(chosen)
            self.root_combo.configure(values=self.settings.recent_roots)
            self._set_status(f"検索場所を設定しました: {chosen}")

    def add_root(self) -> None:
        """Append another folder to the search location (V4 multi-folder search)."""
        current = self.state.roots() if self.state.root else ()
        initial = current[0] if current else os.path.expanduser("~")
        chosen = filedialog.askdirectory(initialdir=initial, title="検索場所に追加するフォルダ")
        if not chosen:
            return
        chosen = os.path.normpath(chosen)
        existing = {os.path.normcase(path) for path in current}
        if os.path.normcase(chosen) in existing:
            self._set_status("すでに追加されています")
            return
        self.root_var.set("; ".join([*current, chosen]))
        self._sync_state()
        self.settings.remember_root(chosen)
        self.root_combo.configure(values=self.settings.recent_roots)
        self._set_status(f"検索場所を追加しました（{len(current) + 1}フォルダ）")

    def open_folders(self) -> None:
        dialog = dialogs.FoldersDialog(self.master, roots=list(self.state.roots()))
        roots = dialog.show()
        if roots is None:
            return
        self.root_var.set("; ".join(roots))
        self._sync_state()
        for root in roots:
            self.settings.remember_root(root)
        self.root_combo.configure(values=self.settings.recent_roots)
        self._set_status(f"検索場所: {len(roots)}フォルダ")

    def open_condition_builder(self) -> None:
        dialog = dialogs.ConditionBuilderDialog(
            self.master, initial=self.query_var.get(), legacy_operator=self.state.legacy_operator
        )
        query = dialog.show()
        if query:
            self.query_var.set(query)
            self._sync_state()
            self.query_entry.focus_set()

    def open_settings(self) -> None:
        dialog = dialogs.AdvancedSettingsDialog(
            self.master, state=self.state, settings=self.settings, ocr_message=self.ocr_status.message
        )
        if dialog.show():
            self.mode_var.set(self.state.mode)
            self._update_mode_hint()
            self._sync_state()
            self._update_search_context()
            if not self._startup_pending:
                self._open_index()
                self._update_index_label()

    def open_index_status(self) -> None:
        dialogs.IndexStatusDialog(self.master, database=self.database, roots=(self.state.root,)).show()
        self._update_index_label()

    def open_diagnostics(self) -> None:
        size = self.database.size_bytes() if self.database is not None else 0
        files = 0
        if self.database is not None:
            try:
                files = self.database.known_count()
            except Exception:
                files = 0
        dialogs.DiagnosticsDialog(
            self.master,
            index_path=paths.index_path(),
            index_size=size,
            index_files=files,
        ).show()

    def open_shortcuts(self) -> None:
        dialogs.ShortcutsDialog(self.master).show()

    def show_privacy(self) -> None:
        messagebox.showinfo(
            "Privacy",
            "FileScopeは検索語や本文を外部のAI/API/クラウドへ送信しません。\n"
            "OCRも全文索引もこのPC内で処理します。\n"
            "OneDrive/SharePoint同期フォルダでは、Windows/OneDrive自身がファイルを取得する通信が発生します。\n"
            f"設定・索引・ログ: {paths.data_dir()}",
        )

    def save_preset(self) -> None:
        from tkinter import simpledialog

        name = simpledialog.askstring("プリセット保存", "プリセット名を入力してください", parent=self.master)
        if not name:
            return
        self._sync_state()
        self.settings.presets = [
            preset for preset in self.settings.presets if preset.get("name") != name
        ]
        self.settings.presets.append(preset_from_state(self.state, name))
        self.settings.save()
        self._status_text.set(f"プリセット「{name}」を保存しました")

    def open_presets(self) -> None:
        entries = [(preset.get("name", "?"), preset) for preset in self.settings.presets]
        dialog = dialogs.ListDialog(
            self.master, title="プリセット", entries=entries, empty_message="プリセットがありません"
        )
        preset = dialog.show()
        if preset:
            apply_preset(self.state, preset)
            self._apply_state_to_form()
            self._status_text.set(f"プリセット「{preset.get('name')}」を読み込みました")

    def open_history(self) -> None:
        saved = {}
        if os.path.isfile(self._saved_results.path):
            with suppress(OSError, sqlite3.Error):
                for key, _name, searched_at, _count in self._saved_results.list():
                    saved.setdefault(searched_at, key)
        entries = [
            (f"{entry.get('at', '')}   {entry.get('query', '')}   {entry.get('hits', 0):,}資料   "
             f"{MODE_LABELS.get(entry.get('mode'), '')}   {entry.get('root', '')}"
             + ("   [保存済み]" if entry.get("searched_at") in saved else ""), entry)
            for entry in self.settings.history
        ]
        choice = dialogs.ListDialog(
            self.master, title="検索履歴", entries=entries, empty_message="履歴がありません",
            searchable=True, accept_label="条件を復元", alternate="再検索",
            extra="保存済み結果を開く" if any(entry.get("searched_at") in saved for entry in self.settings.history) else "",
        ).show()
        if choice is None:
            return
        entry, rerun = choice
        if rerun == 2:
            key = saved.get(entry.get("searched_at"))
            if key is None:
                messagebox.showinfo("検索履歴", "この検索の保存済み結果はありません。", parent=self.master)
            elif not self._search_busy():
                self._start_saved_task("load", self._saved_results.load, key)
            return
        if isinstance(entry.get("form"), dict):
            apply_preset(self.state, entry["form"])
        else:
            self.state.query = entry.get("query", "")
            self.state.exclude_query = ""
            self.state.refine_text = ""
            self.state.root = entry.get("root") or self.state.root
            mode = entry.get("mode")
            if mode in MODE_LABELS:
                self.state.mode = mode
        self._apply_state_to_form()
        if rerun:
            self.start_search()
        else:
            self._set_status("履歴の検索条件を復元しました")

    def _apply_state_to_form(self) -> None:
        self.root_var.set(self.state.root)
        self.query_var.set(self.state.query)
        self._refine_var.set(self.state.refine_text)
        self.exclude_var.set(self.state.exclude_query)
        self.mode_var.set(self.state.mode)
        self.kind_vars["excel"].set(self.state.include_excel)
        self.kind_vars["pdf"].set(self.state.include_pdf)
        self.kind_vars["word"].set(self.state.include_word)
        self.kind_vars["ppt"].set(self.state.include_powerpoint)
        self.kind_vars["text"].set(self.state.include_text)
        self.kind_vars["unknown"].set(self.state.include_unknown_text)
        self._update_mode_hint()
        self._schedule_condition_meaning()

    def _focus_preview_search(self) -> None:
        term = simpledialog.askstring("プレビュー内検索", "プレビュー内で検索する語", parent=self.master)
        if not term:
            return
        result = self._selected_result()
        if result is None:
            return
        self._on_select()
        self.preview.set_find_term(term)

    # ------------------------------------------------------------ exports
    def export_csv(self) -> None:
        if not self.model.visible:
            messagebox.showinfo("CSV保存", "結果がありません。")
            return
        path = filedialog.asksaveasfilename(
            title="結果をCSV保存",
            defaultextension=".csv",
            initialfile="filescope_results.csv",
            filetypes=[("CSV", "*.csv"), ("すべて", "*.*")],
        )
        if not path:
            return
        if write_results_csv(path, self.model.visible):
            self._status_text.set(f"CSV保存: {path}")
        else:
            messagebox.showerror("CSV保存", "保存に失敗しました。")

    def _autosave(self, summary) -> str:
        try:
            directory = paths.session_dir()
            stamp = __import__("time").strftime("%Y%m%d-%H%M%S")
            path = os.path.join(directory, f"results-{stamp}.csv")
            rows = [results_module.Row(result=r, confirmed=False) for r in summary.results]
            if write_results_csv(path, rows[:100000]):
                return path
        except OSError as exc:
            log.debug("autosave failed: %s", exc)
        return ""

    # -------------------------------------------------------------- index
    def _open_index(self) -> None:
        if not self.settings.index_enabled or self.settings.index_max_bytes <= 0:
            if self.database is not None:
                self.database.close()
                self.database = None
            return
        if self.database is not None:
            return
        try:
            self.database = IndexDatabase(paths.index_path(), max_bytes=self.settings.index_max_bytes)
        except Exception as exc:
            log.warning("index unavailable: %s", exc)
            self.settings.index_disabled_reason = str(exc)
            self.database = None
            self.settings.save()

    def _index_active(self) -> bool:
        return self.database is not None

    def _update_index_label(self) -> None:
        if self.database is None:
            reason = self.settings.index_disabled_reason
            self._index_text.set(f"索引: OFF{'' if not reason else '（' + reason[:40] + '）'}")
            return
        try:
            status = self.database.status()
        except Exception as exc:
            self._index_text.set(f"索引: エラー（{type(exc).__name__}）")
            return
        self._index_text.set(
            f"索引: {status.files:,}ファイル / {human_size(status.size_bytes)}"
            + ("（容量上限で新規停止）" if status.message else "")
        )

    def on_close(self) -> None:
        with self._startup_lock:
            self._closing = True
            startup_result = self._startup_result
            self._startup_result = None
        if startup_result is not None and startup_result[1] is not None:
            startup_result[1].close()
        try:
            # Cancel the timer callbacks first: a pending `after` firing after
            # destroy() prints Tcl "invalid command name" noise.
            with suppress(tk.TclError):
                self.after_cancel(self._drain_job)
            if self._autosave_thread is not None and self._autosave_thread.is_alive():
                self._autosave_thread.join(timeout=3)
            self.preview.stop()
            if self.session is not None and not self.session.finished:
                self.session.cancel()
                self.session.wait(5)
            self._sync_state()
            width = max(1, self.body_paned.winfo_width())
            with suppress(tk.TclError, ValueError):
                if self.layout_var.get() == 0:
                    self.settings.window["preview_ratio_per_mille"] = round(
                        (width - self.body_paned.sashpos(0)) / width * 1000
                    )
            for key, _label, _default_width in results_module.COLUMNS:
                with suppress(tk.TclError, ValueError):
                    self.settings.window[f"column_{key}"] = int(self.tree.column(key, "width"))
            self.state.save_to(self.settings)
            self.settings.save()
            if self.database is not None:
                self.database.close()
            self.ocr_cache.close()
        finally:
            self.master.destroy()


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f}{unit}"
        value /= 1024
    return f"{size}B"


def _bounded_layout_value(settings: Settings, key: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(settings.window.get(key, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def write_results_csv(path: str, rows) -> bool:
    """File-centric CSV with the evidence for each matched condition."""
    try:
        with open(path, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                ["済", "ファイル", "一致条件", "Hit数", "種類", "更新日時", "サイズ",
                 "Source", "OCR", "場所", "根拠", "Path"]
            )
            for row in rows:
                result = copy(row.result)
                evidence = result.evidence[0] if result.evidence else None
                writer.writerow(
                    [
                        "✓" if row.confirmed else "",
                        result.name,
                        results_module.match_text(result),
                        f"{result.hit_count}+" if not result.hit_count_exact else result.hit_count,
                        result.file_kind.value,
                        results_module.format_time(result.mtime_ns),
                        results_module.format_size(result.size),
                        f"{SOURCE_LABELS.get(result.source_type, '?')} {CLOUD_LABELS.get(result.cloud_state, '')}".strip(),
                        result.ocr_pages or "",
                        evidence.location if evidence else "",
                        evidence.snippet if evidence else "",
                        result.path,
                    ]
                )
        return True
    except OSError as exc:
        log.warning("csv export failed: %s", exc)
        return False


_ = (OCR_MODE_LABELS, ONLINE_POLICY_LABELS, collect_diagnostics)

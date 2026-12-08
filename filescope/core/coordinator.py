"""Search pipeline (spec sections 11, 12, 27, 49, 61).

    discovery -> metadata pre-filter -> cloud state -> index/cache
              -> extraction queue -> matcher -> results -> UI events

Design rules that the code below enforces:

* bounded queues and a fixed worker set (no thread per file/future explosion),
* a dedicated lane for PDF/OCR so one huge scan cannot block everything,
* no file IO on the UI thread,
* JIT: stop reading as soon as the condition is provably satisfied, unless the
  file must be read to the end (NOT / confirmed: / ocr:) or is being indexed,
* honest coverage counters and a separate issue stream.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace

from ..config import ResourceLimits
from ..errors import Issue, QuerySyntaxError, Severity, StopExtraction
from ..extractors import extract, extractor_for
from ..extractors.base import ExtractOptions, Sink
from ..index.database import IndexDatabase, extraction_fingerprint
from ..index.search import IndexSearcher
from ..logging_setup import get_logger
from ..ocr_cache import OcrCache
from ..platform import onedrive, tempfiles
from . import events
from .matcher import MatchOptions, Outcome, QueryMatcher, RuntimeFlags
from .models import (
    Chunk,
    ChunkKind,
    CloudState,
    Coverage,
    FileEntry,
    FileKind,
    FileResult,
    Progress,
    SourceType,
    Summary,
)
from .paths import classify_kind, normalized_key
from .query import parse_query
from .scanner import iter_entries, refresh_entry

log = get_logger("pipeline")

QUEUE_SIZE = 2048
EVENT_QUEUE_SIZE = 8192
MAX_ISSUES = 2000
MAX_RESULTS = 200_000
MAX_INDEX_TRACKED_KEYS = 400_000


@dataclass
class SearchConfig:
    roots: tuple[str, ...] = ()
    query: str = ""
    exclude_query: str = ""
    legacy_operator: str = "OR"
    mode: str = "standard"
    case_sensitive: bool = False
    ignore_width: bool = True
    part_number_mode: bool = False
    include_subfolders: bool = True
    include_excel: bool = True
    include_pdf: bool = True
    include_word: bool = True
    include_powerpoint: bool = True
    include_text: bool = True
    include_unknown_text: bool = True
    include_archives: bool = False
    search_path_names: bool = True
    search_formula: bool = True
    pdf_ocr_mode: str = "auto"
    ocr_languages: str = "jpn+eng"
    online_files_policy: str = "auto"
    stage_remote_files: bool = True
    workers: int = 4
    confirmed: frozenset[str] = frozenset()
    limits: ResourceLimits = field(default_factory=ResourceLimits)
    index_enabled: bool = True
    index_max_bytes: int = 0
    max_results: int = MAX_RESULTS
    max_issues: int = MAX_ISSUES

    def included_kinds(self) -> frozenset[FileKind]:
        kinds = set()
        if self.include_excel:
            kinds.add(FileKind.EXCEL)
        if self.include_pdf:
            kinds.add(FileKind.PDF)
        if self.include_word:
            kinds.add(FileKind.WORD)
        if self.include_powerpoint:
            kinds.add(FileKind.POWERPOINT)
        if self.include_text:
            kinds.add(FileKind.TEXT)
        if self.include_archives:
            kinds.add(FileKind.ARCHIVE)
        if self.include_unknown_text:
            kinds.add(FileKind.UNKNOWN)
        return frozenset(kinds)


class SearchSession:
    """One search run. Safe to construct on the UI thread; work happens elsewhere."""

    def __init__(
        self,
        config: SearchConfig,
        *,
        events_queue: queue.Queue[object] | None = None,
        target_paths: tuple[str, ...] | None = None,
        database: IndexDatabase | None = None,
        ocr_cache: OcrCache | None = None,
        ocr_available: bool = False,
    ) -> None:
        self.config = config
        self.target_paths = target_paths
        self.events: queue.Queue = events_queue or queue.Queue(maxsize=EVENT_QUEUE_SIZE)
        self.database = database if config.index_enabled else None
        self.ocr_cache = ocr_cache
        self.ocr_available = ocr_available

        self.cancel_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._temp = tempfiles.TempManager(
            reserve_bytes=config.limits.temp_free_reserve_bytes,
            max_stage_bytes=config.limits.remote_stage_max_bytes,
        )
        self.coverage = Coverage()
        self._lock = threading.Lock()
        # Index reads are pure Python + sqlite3 fetches. They cannot overlap
        # usefully (the GIL serialises them) but they *can* make each other much
        # slower: measured on an 8-core host, serving 2,000 small files from a
        # warm index took 0.52 s with one worker and 1.70 s with four, while
        # burning 5x the CPU. One worker at a time inside the index is
        # therefore both faster and cheaper; file extraction keeps using the
        # full pool.
        self._index_lock = threading.Lock()
        self._results: list[FileResult] = []
        self._issues: list[Issue] = []
        self._threads: list[threading.Thread] = []
        self._general_queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self._pdf_queue: queue.Queue = queue.Queue(maxsize=256)
        self._index_candidates: set[str] | None = None
        self._timings: dict[str, float] = {}
        self._work_counts: dict[str, int] = {}
        self._searcher: IndexSearcher | None = None
        self._session_started = 0.0
        self._last_progress = 0.0
        self._folders_scanned = 0
        self._discovery_done = False
        self._pdf_active = False
        self._index_active = False
        self._last_scanned_at = 0
        self._last_file_finished = 0.0
        self._active_files: dict[int, tuple[str, float, str]] = {}
        self._finished = threading.Event()
        self.summary: Summary | None = None
        self.matcher: QueryMatcher | None = None
        self._query_error: QuerySyntaxError | None = None
        self._removed_index_rows = 0

    # ------------------------------------------------------------- control
    def start(self) -> None:
        try:
            node = parse_query(self.config.query, legacy_operator=self.config.legacy_operator)
        except QuerySyntaxError as exc:
            self._query_error = exc
            self.events.put(events.QueryFailed(message=exc.message, position=exc.position, query=self.config.query))
            self._finished.set()
            return
        except Exception as exc:  # never leave the UI waiting on an unhandled error
            log.exception("query preparation failed: %s", exc)
            self._query_error = QuerySyntaxError(
                f"検索式を準備できませんでした（{type(exc).__name__}）。条件を簡単にしてもう一度お試しください", 0
            )
            self.events.put(
                events.QueryFailed(
                    message=self._query_error.message,
                    position=0,
                    query=self.config.query,
                )
            )
            self._finished.set()
            return

        self.matcher = QueryMatcher(
            node,
            MatchOptions(
                case_sensitive=self.config.case_sensitive,
                ignore_width=self.config.ignore_width,
                part_number_mode=self.config.part_number_mode,
                include_path_names=self.config.search_path_names,
            ),
        )
        self._session_started = time.time()
        if self.database is not None:
            # Anything that changes extracted text must invalidate stored rows,
            # otherwise an indexed search could disagree with a direct one.
            self.database.extractor_version = extraction_fingerprint(
                search_formula=self.config.search_formula,
                include_archives=self.config.include_archives,
                ocr_mode=self.config.pdf_ocr_mode,
                ocr_languages=self.config.ocr_languages,
            )
        self.events.put(events.Started(query=self.config.query, mode=self.config.mode, roots=self.config.roots))
        general_workers = max(1, self.config.workers)
        self._threads.append(threading.Thread(target=self._enumerate, name="filescope-discovery", daemon=True))
        for index in range(general_workers):
            self._threads.append(
                threading.Thread(target=self._worker, name=f"filescope-worker-{index}", daemon=True)
            )
        self._threads.append(threading.Thread(target=self._pdf_worker, name="filescope-pdf", daemon=True))
        monitor = threading.Thread(target=self._monitor, name="filescope-monitor", daemon=True)
        for thread in self._threads:
            thread.start()
        monitor.start()
        self._monitor_thread = monitor

    def cancel(self) -> None:
        self.cancel_event.set()
        self._pause_event.set()

    def set_paused(self, paused: bool) -> None:
        if paused and not self.cancel_event.is_set():
            self._pause_event.clear()
        else:
            self._pause_event.set()

    @property
    def paused(self) -> bool:
        return not self._pause_event.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._finished.wait(timeout)

    @property
    def finished(self) -> bool:
        return self._finished.is_set()

    @property
    def results(self) -> list[FileResult]:
        return self._results

    @property
    def issues(self) -> list[Issue]:
        return self._issues

    # ------------------------------------------------------------ internals
    @contextmanager
    def _measure(self, stage: str):
        start = time.perf_counter()
        try:
            yield
        finally:
            with self._lock:
                self._timings[stage] = self._timings.get(stage, 0.0) + time.perf_counter() - start

    def _count(self, key: str) -> None:
        with self._lock:
            self._work_counts[key] = self._work_counts.get(key, 0) + 1

    def _prepare_index_candidates(self) -> None:
        if self.database is None or self.matcher is None:
            return
        if self.config.mode == "full":
            return
        try:
            searcher = IndexSearcher(self.database, self.matcher)
            with self._measure("index_candidates"):
                entries = searcher.candidate_files()
                if entries is not None:
                    self._index_candidates = {normalized_key(entry.path) for entry in entries}
        except Exception as exc:  # index problems must never stop a search
            log.warning("index candidate generation failed: %s", exc)
            return

    def _enumerate(self) -> None:
        try:
            # Candidate generation may scan a large SQLite index. It must finish
            # before discovery dispatches entries, but need not block Tk.
            if self.target_paths is not None:
                self._enumerate_targets()
                return
            if not self.cancel_event.is_set():
                self._prepare_index_candidates()
            per_root_keys: dict[str, set[str]] = {}
            dispatched: set[str] = set()
            for root in self.config.roots:
                if self.cancel_event.is_set():
                    break
                keys = per_root_keys.setdefault(root, set())
                complete = True
                with self._lock:
                    self._folders_scanned += 1
                for item in self._discover(
                    root,
                    include_subfolders=self.config.include_subfolders,
                    cancel=self.cancel_event,
                ):
                    if self.cancel_event.is_set():
                        complete = False
                        break
                    if isinstance(item, Issue):
                        complete = False
                        self._add_issue(item)
                        continue
                    key = normalized_key(item.path)
                    if len(keys) < MAX_INDEX_TRACKED_KEYS:
                        keys.add(key)
                    else:
                        # Too many files to prove which index rows are stale;
                        # deleting them would be worse than leaving them.
                        complete = False
                    if key in dispatched:
                        continue
                    dispatched.add(key)
                    with self._lock:
                        self.coverage.discovered += 1
                        discovered = self.coverage.discovered
                    if discovered % 500 == 0:
                        self.events.put(events.Discovered(count=discovered, root=root))
                        self._touch_progress()
                    self._dispatch(item)
                self._cleanup_index(root, keys, complete=complete)
        except Exception as exc:
            log.exception("discovery failed")
            self._add_issue(Issue("", "scan-dir", f"探索エラー: {type(exc).__name__}", Severity.ERROR))
        finally:
            with self._lock:
                self._discovery_done = True
            self._touch_progress(force=True)
            if not self.cancel_event.is_set():
                for _ in range(max(1, self.config.workers)):
                    self._general_queue.put(_SENTINEL)
                self._pdf_queue.put(_SENTINEL)

    def _enumerate_targets(self) -> None:
        seen = set()
        for path in self.target_paths:
            self._pause_event.wait()
            if self.cancel_event.is_set():
                return
            key = normalized_key(path)
            if key in seen:
                continue
            seen.add(key)
            with self._lock:
                self.coverage.discovered += 1
            try:
                with self._measure("discovery"):
                    entry = refresh_entry(path)
            except OSError:
                self._add_issue(Issue(
                    path, "target-unavailable", "ファイルが見つからないかアクセスできません", Severity.WARN
                ))
                continue
            self._dispatch(entry)

    def _discover(self, root: str, **kwargs):
        iterator = iter(iter_entries(root, **kwargs))
        while True:
            with self._measure("discovery"):
                item = next(iterator, None)
            if item is None:
                return
            yield item

    def _dispatch(self, entry: FileEntry) -> None:
        kind = classify_kind(entry.extension)
        if kind is FileKind.PDF:
            self._put(self._pdf_queue, entry)
        else:
            self._put(self._general_queue, entry)

    def _put(self, target: queue.Queue, entry: FileEntry) -> None:
        while not self.cancel_event.is_set():
            try:
                target.put(entry, timeout=0.2)
                return
            except queue.Full:
                continue

    def _worker(self) -> None:
        while True:
            try:
                item = self._general_queue.get(timeout=0.2)
            except queue.Empty:
                if self.cancel_event.is_set():
                    return
                continue
            if item is _SENTINEL:
                self._general_queue.task_done()
                return
            try:
                self._pause_event.wait()
                if self.cancel_event.is_set():
                    continue
                self._process(item)
            except Exception as exc:  # a broken file must never kill the worker
                log.exception("worker error for %s: %s", getattr(item, "path", "?"), exc)
                self._add_issue(
                    Issue(
                        path=getattr(item, "path", ""),
                        code="worker",
                        message=f"処理中に予期しないエラー: {type(exc).__name__}",
                        severity=Severity.ERROR,
                    )
                )
            finally:
                self._general_queue.task_done()

    def _pdf_worker(self) -> None:
        while True:
            try:
                item = self._pdf_queue.get(timeout=0.2)
            except queue.Empty:
                if self.cancel_event.is_set():
                    return
                continue
            if item is _SENTINEL:
                self._pdf_queue.task_done()
                return
            try:
                self._pause_event.wait()
                if self.cancel_event.is_set():
                    continue
                self._process(item)
            except Exception as exc:
                log.exception("pdf worker error for %s: %s", getattr(item, "path", "?"), exc)
                self._add_issue(
                    Issue(
                        path=getattr(item, "path", ""),
                        code="worker",
                        message=f"PDF処理中にエラー: {type(exc).__name__}",
                        severity=Severity.ERROR,
                    )
                )
            finally:
                self._pdf_queue.task_done()

    # ------------------------------------------------------------ per file
    def _process(self, entry: FileEntry) -> None:
        """Bookkeeping wrapper so the UI can show what is being worked on."""
        worker = threading.get_ident()
        kind = classify_kind(entry.extension).value
        with self._lock:
            self._active_files[worker] = (entry.path, time.time(), kind)
        try:
            self._process_file(entry)
        finally:
            with self._lock:
                self._active_files.pop(worker, None)
                self._last_file_finished = time.time()
            self._touch_progress()

    def _process_file(self, entry: FileEntry) -> None:
        kind = classify_kind(entry.extension)
        if kind not in self.config.included_kinds():
            with self._lock:
                self.coverage.skipped_type += 1
            if self.target_paths is not None:
                self._add_issue(Issue(entry.path, "target-type", "現在の対象形式では本文を確認できません", Severity.SKIP))
            return
        initial = self.matcher.make_state(entry, flags=self._flags(entry))
        if not initial.can_still_match():
            with self._lock:
                self.coverage.scanned += 1
            return
        if entry.size > self._size_limit(kind):
            with self._lock:
                self.coverage.skipped_size += 1
            self._add_issue(
                Issue(
                    path=entry.path,
                    code="size-limit",
                    message=f"サイズ上限を超えているため検索しません（{entry.size:,} bytes）",
                    severity=Severity.SKIP,
                )
            )
            return
        if extractor_for(entry, self._extract_options()) is None:
            # Nothing in FileScope can read this format (binaries, archives when
            # disabled, unsupported Office variants): skip without touching it.
            with self._lock:
                self.coverage.skipped_type += 1
            if self.target_paths is not None:
                self._add_issue(Issue(entry.path, "target-type", "現在の対象形式では本文を確認できません", Severity.SKIP))
            return

        key = normalized_key(entry.path)
        indexed = False
        if self.database is not None and self.config.mode != "full":
            with self._index_lock, self._measure("index_read"):
                indexed = self._indexed_and_current(entry)
        explicitly_skipped = (
            entry.cloud_state is CloudState.ONLINE_ONLY
            and (self.config.online_files_policy == "skip"
                 or (self.config.mode == "fast" and self.config.online_files_policy == "auto"))
        )

        if indexed and not explicitly_skipped:
            if self._index_candidates is not None and key not in self._index_candidates:
                # The index already proves this file cannot match this query.
                with self._lock:
                    self.coverage.indexed += 1
                    self.coverage.scanned += 1
                self._touch_progress()
                return
            # Serialised on purpose: see the note on ``_index_lock``.
            handled = False
            pending: FileResult | None = None
            with self._index_lock:
                with self._lock:
                    self._index_active = True
                try:
                    with self._measure("index_read"):
                        handled, pending = self._evaluate_from_index(entry, kind)
                finally:
                    with self._lock:
                        self._index_active = False
            if handled:
                # Publishing can wait on a full event queue, so it stays outside
                # the index lane: the next worker must not queue behind it.
                if pending is not None:
                    self._publish_result(pending)
                return

        decision = onedrive.decide(entry, mode=self.config.mode, policy=self.config.online_files_policy)
        if not decision.read_content:
            self._skip_online(entry, decision.reason)
            return
        self._read_and_match(entry, kind)

    def _skip_online(self, entry: FileEntry, reason: str) -> None:
        with self._lock:
            self.coverage.skipped_online += 1
            self.coverage.scanned += 1
        self._add_issue(Issue(entry.path, "online-only", reason, Severity.SKIP))

    def _size_limit(self, kind: FileKind) -> int:
        limits = self.config.limits
        if kind is FileKind.PDF:
            return limits.pdf_max_bytes
        if kind is FileKind.TEXT:
            return limits.text_max_bytes
        if kind is FileKind.UNKNOWN:
            return limits.unknown_text_max_bytes
        if kind is FileKind.ARCHIVE:
            return limits.archive_max_bytes
        return limits.office_max_bytes

    def _extract_options(self) -> ExtractOptions:
        return ExtractOptions(
            limits=self.config.limits,
            ocr_mode="off" if self.config.mode == "fast" else self.config.pdf_ocr_mode,
            ocr_languages=self.config.ocr_languages,
            search_formula=self.config.search_formula,
            include_archives=self.config.include_archives,
            ocr_cache=self.ocr_cache,
            ocr_available=self.ocr_available,
            measure=self._measure,
            count=self._count,
        )

    def _indexed_and_current(self, entry: FileEntry) -> bool:
        if self.database is None:
            return False
        try:
            return not self.database.needs_update(entry, ocr_language=self.config.ocr_languages)
        except Exception as exc:
            log.warning("index lookup failed for %s: %s", entry.path, exc)
            return False

    def _evaluate_from_index(
        self, entry: FileEntry, kind: FileKind
    ) -> tuple[bool, FileResult | None]:
        """Answer from the index.

        Returns ``(handled, result)``: ``handled`` is True when the index decided
        the file (so no extraction is needed), and ``result`` is the match to
        publish, which the caller does after releasing ``_index_lock``.
        """
        if self.database is None or self.matcher is None:
            return False, None
        if self._searcher is None:
            self._searcher = IndexSearcher(self.database, self.matcher)
        try:
            evaluated = self._searcher.evaluate(entry.path, entry, self._flags(entry))
        except Exception as exc:
            log.warning("index evaluation failed for %s: %s", entry.path, exc)
            return False, None
        if evaluated is None:
            return False, None
        with self._lock:
            self.coverage.indexed += 1
            self.coverage.scanned += 1
        outcome, state = evaluated
        result = None
        if outcome is Outcome.ACCEPT:
            result = self._build_result(
                entry, kind, state, from_index=True, ocr_pages=(state.ocr_hit and 1) or 0
            )
        self._touch_progress()
        return True, result

    def _flags(self, entry: FileEntry) -> RuntimeFlags:
        return RuntimeFlags(
            confirmed=normalized_key(entry.path) in self.config.confirmed,
            roots=self.config.roots,
        )

    def _read_and_match(self, entry: FileEntry, kind: FileKind) -> None:
        assert self.matcher is not None
        with self._lock:
            self._pdf_active = kind is FileKind.PDF
        try:
            self._read_and_match_inner(entry, kind)
        finally:
            with self._lock:
                self._pdf_active = False

    def _read_and_match_inner(self, entry: FileEntry, kind: FileKind) -> None:
        indexing = (
            self.database is not None and self.config.mode != "fast"
            and not self.database.capacity_reached
        )
        # A threshold decides inclusion early, but its label lists candidate
        # words beyond the minimum. Collect them through EOF in both paths.
        force_full = self.config.mode == "full" or self.matcher.has_threshold
        for attempt in range(2):
            try:
                entry = refresh_entry(entry.path, source_type=entry.source_type)
            except OSError:
                break
            before = (entry.size, entry.mtime_ns)
            decision = onedrive.decide(entry, mode=self.config.mode, policy=self.config.online_files_policy)
            if not decision.read_content:
                self._skip_online(entry, decision.reason)
                return
            if entry.size > self._size_limit(kind):
                self._process_file(entry)
                return
            state = self.matcher.make_state(entry, flags=self._flags(entry), count_all=force_full)
            if not state.can_still_match():
                with self._lock:
                    self.coverage.scanned += 1
                return
            buffered: list[Chunk] | None = [] if indexing else None
            pending_ocr: list[tuple] = []
            options = replace(self._extract_options(), ocr_cache_write=lambda *args, pending=pending_ocr: pending.append(args))
            partial_hits = False
            result = None

            def emit(chunk: Chunk, state=state, buffered=buffered) -> None:
                outcome = state.feed(chunk)
                if buffered is not None:
                    buffered.append(chunk)
                elif not force_full and outcome in (Outcome.ACCEPT, Outcome.REJECT):
                    raise StopExtraction("decided")

            sink = Sink(emit, self.cancel_event)
            body_started = False
            try:
                self._feed_name_and_path(sink, entry)
                if (buffered is None and not force_full and not self.matcher.requires_eof
                        and state.finish() is Outcome.ACCEPT):
                    partial_hits = True
                else:
                    body_started = True
                    if self.config.mode == "fast" and kind is FileKind.PDF:
                        self._count("fast_pdf_direct")
                    result = self._extract(entry, options, sink)
            except StopExtraction:
                if self.cancel_event.is_set():
                    return
                partial_hits = True

            if before != tempfiles.stat_signature(entry.path):
                if attempt == 0:
                    continue
                break
            if self.cancel_event.is_set():
                return

            ocr_pages = result.ocr_pages if result is not None else 0
            warnings = list(result.warnings) if result is not None else []
            incomplete = bool(result and (result.truncated or result.skipped or warnings))
            if result is not None and result.skipped and result.reason and not warnings:
                warnings.append(Issue(entry.path, "extract-skip", result.reason, Severity.SKIP))
            if result is not None and result.truncated and not warnings:
                warnings.append(Issue(entry.path, "extract-limit", "抽出上限まで確認しました"))
            if self.ocr_cache is not None:
                self.ocr_cache.put_many(pending_ocr)
            with self._lock:
                self.coverage.scanned += 1
                self.coverage.read += int(result is not None or body_started)
                self.coverage.ocr_pages += ocr_pages
            if buffered and not incomplete:
                self._store_index(entry, buffered, False)
            elif buffered and result is not None and result.skipped:
                self._store_index(entry, buffered, False, status="empty")
            self._store_issue_list(warnings)
            # A partial read cannot prove conditions such as NOT or ocr:false.
            if incomplete and self.matcher.requires_eof:
                return
            if partial_hits or incomplete or (not force_full and not self.matcher.requires_eof and state.hit_count > 0):
                state.hit_count_exact = False
            if state.finish() is Outcome.ACCEPT:
                self._emit_result(entry, kind, state, from_index=False, ocr_pages=ocr_pages)
            return

        self._add_issue(Issue(
            entry.path, "file-changed", "ファイルが更新されたかアクセスできなくなったため、本文を確認できませんでした"
        ))

    def _feed_name_and_path(self, sink: Sink, entry: FileEntry) -> None:
        sink.add(Chunk(text=entry.name, kind=ChunkKind.NAME, location="ファイル名"))
        sink.add(Chunk(text=entry.directory, kind=ChunkKind.PATH, location="フォルダ"))

    def _extract(self, entry: FileEntry, options: ExtractOptions, sink: Sink):
        ext = entry.extension
        remote = entry.source_type is SourceType.SMB
        stage = (
            self.config.stage_remote_files
            and remote
            and ext not in (".txt", ".csv", ".tsv", ".log", ".md")
        )
        stage_name = "pdf" if ext == ".pdf" else (
            "office" if classify_kind(ext) in (FileKind.EXCEL, FileKind.WORD, FileKind.POWERPOINT) else "read"
        )
        if not stage:
            with self._measure(stage_name):
                return extract(entry, entry.path, sink, options)
        with self._temp.staged_copy(
            entry.path, size=entry.size, suffix=ext, measure_copy=lambda: self._measure("smb_copy")
        ) as local_path, self._measure(stage_name):
            return extract(entry, local_path, sink, options)

    def _store_index(
        self, entry: FileEntry, chunks: list[Chunk], truncated: bool, *, status: str = "ok"
    ) -> None:
        if self.database is None:
            return
        try:
            with self._measure("index_write"):
                self.database.store_file(
                    entry,
                    chunks,
                    ocr_language=self.config.ocr_languages,
                    status=status,
                    truncated=truncated,
                )
        except Exception as exc:
            log.warning("index update failed for %s: %s", entry.path, exc)

    def _cleanup_index(self, root: str, discovered: set[str], *, complete: bool) -> None:
        """Delete index rows for files that no longer exist (spec section 15)."""
        if (self.database is None or not complete or self.cancel_event.is_set()
                or not self.config.include_subfolders):
            return
        if not discovered:
            return
        try:
            known = self.database.indexed_paths_under(root)
        except Exception as exc:
            log.warning("index cleanup lookup failed: %s", exc)
            return
        missing = [path for path in known if path not in discovered]
        if missing:
            self._removed_index_rows += self.database.remove_paths(missing)

    def _emit_result(
        self,
        entry: FileEntry,
        kind: FileKind,
        state,
        *,
        from_index: bool,
        ocr_pages: int,
    ) -> None:
        self._publish_result(
            self._build_result(
                entry, kind, state, from_index=from_index, ocr_pages=ocr_pages
            )
        )

    def _build_result(
        self,
        entry: FileEntry,
        kind: FileKind,
        state,
        *,
        from_index: bool,
        ocr_pages: int,
    ) -> FileResult:
        return FileResult(
            path=entry.path,
            file_kind=kind,
            size=entry.size,
            mtime_ns=entry.mtime_ns,
            source_type=entry.source_type,
            cloud_state=entry.cloud_state,
            matched_terms=state.matched_terms(),
            displays=state.displays(),
            hit_count=state.hit_count,
            hit_count_exact=state.hit_count_exact,
            evidence=state.evidence(),
            ocr_pages=ocr_pages,
            from_index=from_index,
            confirmed=normalized_key(entry.path) in self.config.confirmed,
            score=state.score(),
        )

    def _publish_result(self, result: FileResult) -> None:
        too_many = False
        with self._lock:
            if len(self._results) >= self.config.max_results:
                too_many = True
            else:
                self._results.append(result)
                self.coverage.hits += 1
        if too_many:
            self._add_issue(
                Issue(
                    path=result.path,
                    code="result-cap",
                    message=f"結果が上限（{self.config.max_results:,}件）に達したため以降を表示しません",
                    severity=Severity.WARN,
                )
            )
            self.cancel()
            return
        self._push(events.ResultAdded(result=result))

    def _add_issue(self, issue: Issue) -> None:
        with self._lock:
            if issue.severity is Severity.SKIP and issue.code not in ("online-only", "size-limit"):
                self.coverage.warnings += 1
            if issue.severity is Severity.ERROR:
                self.coverage.errors += 1
            elif issue.severity is Severity.WARN:
                self.coverage.warnings += 1
            if len(self._issues) >= self.config.max_issues:
                self.coverage.issues_omitted += 1
                return
            self._issues.append(issue)
        self._push(events.IssueAdded(issue=issue))

    def _store_issue_list(self, issues: list[Issue]) -> None:
        for issue in issues:
            self._add_issue(issue)

    def _touch_progress(self, force: bool = False) -> None:
        now = time.time()
        with self._lock:
            if not force and now - self._last_progress < 0.2:
                return
            self._last_progress = now
            if self.coverage.scanned != self._last_scanned_at:
                self._last_scanned_at = self.coverage.scanned
                self._last_file_finished = now
            active_file = ""
            active_kind = ""
            if self._active_files:
                path, started, kind = max(self._active_files.values(), key=lambda item: item[1])
                active_file = os.path.basename(path)
                active_kind = kind
                stalled = now - started
            else:
                stalled = now - self._last_file_finished if self._last_file_finished else 0.0
            progress = Progress(
                phase=self._phase_locked(),
                discovered=self.coverage.discovered,
                scanned=self.coverage.scanned,
                hit_files=self.coverage.hits,
                folders_scanned=self._folders_scanned,
                discovery_done=self._discovery_done,
                total_known=self._discovery_done,
                active_file=active_file,
                active_kind=active_kind,
                stalled_seconds=max(0.0, stalled),
            )
            coverage = replace(self.coverage)
        self._push(events.Progressed(progress=progress), droppable=True)
        self._push(events.CoverageChanged(coverage=coverage), droppable=True)

    def _phase_locked(self) -> str:
        """Coarse phase label; never claims progress it cannot prove."""
        if self.cancel_event.is_set():
            return "中断しています"
        if not self._pause_event.is_set():
            return "一時停止中"
        if not self._discovery_done:
            return "対象ファイルを確認しています" if self.target_paths is not None else "フォルダを確認しています"
        if self._pdf_active:
            return "PDFの文字を読み取っています"
        if self._index_active:
            return "保存済みの検索情報を確認しています"
        return "ファイル探索終了・本文検索中"

    def _push(self, event: object, *, droppable: bool = False) -> None:
        """Push an event; progress events are dropped rather than blocking.

        Result/issue/finish events are back-pressured: the UI drains the queue
        on a timer, so a full queue means the consumer is behind, not gone.
        """
        if droppable:
            with suppress(queue.Full):
                self.events.put_nowait(event)
            return
        while True:
            try:
                self.events.put(event, timeout=0.5)
                return
            except queue.Full:
                if self.cancel_event.is_set():
                    with suppress(queue.Full):
                        self.events.put_nowait(event)
                    return

    def _finalize(self) -> None:
        self._temp.cleanup()
        if self.ocr_cache is not None and self.ocr_cache.size_bytes() > self.ocr_cache.max_bytes > 0:
            with self._measure("ocr_cache_maintenance"):
                self.ocr_cache.trim()
        with self._lock:
            self.coverage.cancelled = self.cancel_event.is_set()
            self.coverage.elapsed_seconds = time.time() - (self._session_started or time.time())
            coverage = replace(self.coverage)
            results = list(self._results)
            issues = list(self._issues)
        index_coverage = (0, 0)
        if self.database is not None:
            try:
                index_coverage = (self.database.known_count(), coverage.discovered)
            except Exception:
                index_coverage = (0, 0)
        summary = Summary(
            query=self.config.query,
            mode=self.config.mode,
            started_at=self._session_started,
            finished_at=time.time(),
            coverage=coverage,
            results=results,
            issues=issues,
            total_hits=sum(result.hit_count for result in results),
            truncated=coverage.hits >= self.config.max_results,
            index_used=bool(self.database is not None and coverage.indexed),
            index_coverage=index_coverage,
            timings=dict(self._timings),
            work_counts=dict(self._work_counts),
        )
        self.summary = summary
        self._push(events.CoverageChanged(coverage=coverage, index_coverage=index_coverage))
        self._push(events.Finished(summary=summary))
        self._finished.set()

    def _monitor(self) -> None:
        for thread in self._threads:
            thread.join()
        self._finalize()


class _Sentinel:
    __slots__ = ()


_SENTINEL = _Sentinel()


def sort_results(results: list[FileResult], column: str, descending: bool) -> list[FileResult]:
    """Deterministic sorting for the result list (spec section 54)."""
    keymap = {
        "relevance": lambda r: r.score,
        "filename": lambda r: r.name.casefold(),
        "path": lambda r: r.path.casefold(),
        "type": lambda r: r.file_kind.value,
        "hits": lambda r: r.hit_count,
        "modified": lambda r: r.mtime_ns,
        "size": lambda r: r.size,
        "confirmed": lambda r: r.confirmed,
        "source": lambda r: r.source_type.value,
    }
    key = keymap.get(column, keymap["relevance"])
    return sorted(results, key=key, reverse=descending)

"""Result list: one row per file, virtualised so 100k rows stay responsive.

v4 inserted one row per hit, which made large result sets unusable. V5 keeps a
file-level model and only materialises the rows the user can actually see
(spec sections 39, 64).
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass

from ..core.models import CLOUD_LABELS, SOURCE_LABELS, FileResult
from ..core.paths import normalized_key
from .state import display_kind

COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("confirmed", "済", 30),
    ("name", "ファイル", 180),
    ("displays", "一致条件", 100),
    ("hits", "Hit数", 48),
    ("kind", "種類", 50),
    ("modified", "更新日時", 108),
    ("size", "サイズ", 62),
    ("source", "Source", 70),
    ("ocr", "OCR", 46),
    ("path", "Path", 190),
)

WINDOW_ROWS = 300       # rows kept in the widget at once
OVERSCAN = 60


def visible_window(total: int, requested_start: int, visible_rows: int) -> tuple[int, int]:
    """Return the clamped virtual-list window and its logical end index."""
    total = max(0, total)
    visible_rows = max(1, min(WINDOW_ROWS, visible_rows))
    start = max(0, min(requested_start, max(0, total - visible_rows)))
    materialized = min(WINDOW_ROWS, visible_rows + OVERSCAN)
    return start, min(total, start + materialized)


def scrollbar_fractions(total: int, start: int, visible_rows: int) -> tuple[float, float]:
    """Map the visible viewport (not the cache window) onto the full result set."""
    if total <= 0 or total <= visible_rows:
        return 0.0, 1.0
    start = max(0, min(start, total - max(1, visible_rows)))
    first = start / total
    return first, min(1.0, first + visible_rows / total)


@dataclass
class Row:
    result: FileResult
    confirmed: bool


class ResultModel:
    """Owns the ordered rows and the virtual window shown by the Treeview."""

    def __init__(self) -> None:
        self.all_rows: list[Row] = []
        self._results: dict[str, FileResult] = {}
        self.visible: list[Row] = []
        self.offset = 0
        self.sort_column = "relevance"
        self.sort_descending = True

    # ------------------------------------------------------------- content
    def add(self, result: FileResult, *, confirmed: bool) -> None:
        key = normalized_key(result.path)
        if key in self._results:
            return
        self._results[key] = result
        self.all_rows.append(Row(result=result, confirmed=confirmed))

    def contains_result(self, result: FileResult) -> bool:
        return self._results.get(normalized_key(result.path)) is result

    def update_confirmed(self, path: str, confirmed: bool) -> None:
        for row in self.all_rows:
            if row.result.path == path:
                row.confirmed = confirmed

    def clear(self) -> None:
        self.all_rows.clear()
        self._results.clear()
        self.visible.clear()
        self.offset = 0

    @property
    def count(self) -> int:
        return len(self.visible)

    # ------------------------------------------------------------ ordering
    def resort(self, column: str, descending: bool) -> None:
        self.sort_column = column
        self.sort_descending = descending
        self.apply_view(self.all_rows)

    def apply_view(self, rows: list[Row]) -> None:
        self.visible = sorted(rows, key=self._sort_key, reverse=self.sort_descending)
        self.offset = 0

    def _sort_key(self, row: Row):
        result = row.result
        column = self.sort_column
        if column == "name":
            return result.name.casefold()
        if column == "path":
            return result.path.casefold()
        if column == "hits":
            return result.hit_count
        if column == "kind":
            return display_kind(result)
        if column == "modified":
            return result.mtime_ns
        if column == "size":
            return result.size
        if column == "source":
            return result.source_type.value
        if column == "confirmed":
            return int(row.confirmed)
        return result.score

    # -------------------------------------------------------------- window
    def window(self, first: int, last: int) -> list[tuple[int, Row]]:
        first = max(0, min(first, max(0, len(self.visible) - 1)))
        last = min(len(self.visible), last)
        self.offset = first
        return list(enumerate(self.visible[first:last], start=first))

    def row_at(self, index: int) -> Row | None:
        if 0 <= index < len(self.visible):
            return self.visible[index]
        return None


_THRESHOLD_LABEL = re.compile(r"^一致:(.*) / 未(?:一致|確認):.*（(\d+/\d+(?:以上)?)）$")


def display_match(label: str) -> str:
    parsed = _THRESHOLD_LABEL.fullmatch(label)
    if parsed is None:
        return label
    words, count = parsed.groups()
    return f"{words.replace('、', '・')}（{count}）"


def match_text(result: FileResult) -> str:
    """Show confirmed positive terms, retaining threshold details when present."""
    parsed = [match for label in result.displays if (match := _THRESHOLD_LABEL.fullmatch(label))]
    thresholds = [display_match(match.group(0)) for match in parsed]
    if thresholds:
        threshold_terms = {term for match in parsed for term in match.group(1).split("、")}
        remaining = [term for term in result.matched_terms if term not in threshold_terms]
        return "・".join(remaining + thresholds)
    return "・".join(result.matched_terms) or " / ".join(map(display_match, result.displays))


def display_directory(path: str, roots: tuple[str, ...]) -> str:
    """Show a lexical root-relative directory without touching the filesystem."""
    directory = os.path.dirname(path)
    matches = []
    for index, root in enumerate(roots):
        try:
            if os.path.commonpath((normalized_key(root), normalized_key(directory))) == normalized_key(root):
                matches.append((len(normalized_key(root)), index, root))
        except ValueError:
            continue
    if not matches:
        return directory
    _, index, root = max(matches)
    relative = os.path.relpath(directory, root)
    name = os.path.basename(os.path.normpath(root)) or os.path.normpath(root)
    prefix = f"[{index + 1}] {name}" if len(roots) > 1 else name
    return prefix if relative == "." else os.path.join(prefix, relative)


def values_for(row: Row, ocr_available: bool = True, roots: tuple[str, ...] = ()) -> tuple[str, ...]:
    result = row.result
    source = SOURCE_LABELS.get(result.source_type, "?")
    if result.cloud_state.value in ("online", "pinned"):
        source = f"{source} {CLOUD_LABELS[result.cloud_state]}"
    kind = display_kind(result)
    if result.from_index:
        kind = f"{kind}*"
    ocr = ""
    if result.ocr_pages:
        ocr = f"OCR {result.ocr_pages}"
    elif not ocr_available:
        ocr = "-"
    return (
        "✓" if row.confirmed else "",
        result.name,
        match_text(result),
        hits_text(result),
        kind,
        format_time(result.mtime_ns),
        format_size(result.size),
        source,
        ocr,
        display_directory(result.path, roots) if roots else result.path,
    )


TAGS = {
    "confirmed": {"foreground": "#6b6b6b"},
    "ocr": {"foreground": "#1f5f8b"},
    "odd": {"background": "#f7f7f7"},
    "issue_skip": {"foreground": "#8a6d3b"},
    "issue_warn": {"foreground": "#8a6d3b"},
    "issue_error": {"foreground": "#a94442"},
}


def row_tags(row: Row, index: int) -> tuple[str, ...]:
    tags: list[str] = []
    if row.confirmed:
        tags.append("confirmed")
    if row.result.ocr_pages:
        tags.append("ocr")
    if index % 2:
        tags.append("odd")
    return tuple(tags)


def format_time(mtime_ns: int) -> str:
    if not mtime_ns:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime_ns / 1_000_000_000))
    except (OverflowError, OSError, ValueError):
        return ""


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{size}B"


def copy_text_for(result: FileResult) -> str:
    """Clipboard payload for "Copy Content" (spec section 84)."""
    lines = [f"{result.path}"]
    for evidence in result.evidence:
        location = evidence.location or evidence.kind.value
        lines.append(f"[{location}] {evidence.snippet}")
    return "\n".join(lines)


def folder_of(path: str) -> str:
    return os.path.dirname(path)



def hits_text(result: FileResult) -> str:
    return str(result.hit_count) + ("" if result.hit_count_exact else "+")


def results_tsv(results: list[FileResult]) -> str:
    def cell(value) -> str:
        text = str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")
        # Excel interprets these prefixes as formulas on paste.
        return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text

    rows = ["ファイル名\t一致条件\tHit数\t種類\t保存場所\t更新日時\tサイズ（バイト）"]
    rows.extend("\t".join(map(cell, (
        result.name, match_text(result), hits_text(result), display_kind(result),
        result.directory, format_time(result.mtime_ns), result.size,
    ))) for result in results)
    return "\n".join(rows)

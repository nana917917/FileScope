"""Local, versioned search snapshots. Opening one only reads this database."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from copy import copy
from dataclasses import asdict, dataclass, replace

from .. import paths
from ..config import ResourceLimits
from ..errors import Issue, Severity
from .coordinator import SearchConfig
from .models import ChunkKind, CloudState, Coverage, Evidence, FileKind, FileResult, SourceType, Summary
from .paths import normalized_key

SNAPSHOT_VERSION = 1


@dataclass(frozen=True)
class ResultSet:
    config: SearchConfig
    summary: Summary
    scope: str = "all"
    source_count: int = 0
    source_limited: bool = False
    saved_name: str = ""
    saved_at: float = 0.0
    retried_count: int = 0
    retry_coverage: Coverage | None = None
    retry_settings: str = ""
    retry_omitted: bool = False

    @property
    def incomplete(self) -> bool:
        coverage = self.summary.coverage
        return bool(self.summary.issues or self.summary.truncated or coverage.cancelled or coverage.errors
                    or coverage.warnings or coverage.skipped_size or coverage.skipped_online
                    or coverage.issues_omitted or self.retry_omitted
                    or self.summary.work_counts.get("fast_pdf_direct")
                    or coverage.unsearched > coverage.skipped_type)

    def refinement(self, additional_query: str) -> SearchConfig:
        return replace(self.config, query=f"({self.config.query}) & ({additional_query})")


NON_FILE_ISSUES = frozenset({"scan-dir", "scan-stat", "result-cap"})


def merge_retry(origin: ResultSet, retry: Summary, targets: tuple[str, ...], *, settings: str = "") -> ResultSet:
    """Merge rows and recorded issues. Keep original coverage and retry measurements distinct."""
    if retry.coverage.cancelled or retry.truncated:
        return origin
    keys = {normalized_key(path) for path in targets}
    remaining = [
        issue for issue in origin.summary.issues
        if issue.code in NON_FILE_ISSUES or normalized_key(issue.path) not in keys
    ]
    if retry.coverage.issues_omitted:
        # Some targets' problems may be missing from the retry record.
        remaining = list(origin.summary.issues)
    recorded = list(dict.fromkeys([*remaining, *retry.issues]))
    issues = recorded[:origin.config.max_issues]
    omitted = retry.coverage.issues_omitted or len(recorded) > len(issues)
    results = {normalized_key(item.path): item for item in origin.summary.results
               if normalized_key(item.path) not in keys}
    results.update((normalized_key(item.path), item) for item in retry.results)
    overflow = len(results) > origin.config.max_results
    rows = list(results.values())[:origin.config.max_results]
    return replace(origin,
        retried_count=origin.retried_count + len(keys),
        retry_coverage=retry.coverage, retry_settings=settings,
        retry_omitted=origin.retry_omitted or bool(omitted),
        summary=replace(origin.summary, results=rows, issues=issues,
            truncated=origin.summary.truncated or overflow,
            total_hits=sum(item.hit_count for item in rows)),
    )


class SavedResults:
    def __init__(self, path: str | None = None):
        self.path = path or os.path.join(paths.data_dir(), "saved-results.sqlite3")

    def _connect(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        db = sqlite3.connect(self.path)
        try:
            db.execute("PRAGMA secure_delete=ON")
            db.execute(
                "CREATE TABLE IF NOT EXISTS saved (id INTEGER PRIMARY KEY, name TEXT NOT NULL,"
                " saved_at REAL NOT NULL, searched_at REAL NOT NULL, count INTEGER NOT NULL, data TEXT NOT NULL)"
            )
        except sqlite3.Error:
            db.close()
            raise
        return db

    def size_bytes(self) -> int:
        return os.path.getsize(self.path) if os.path.isfile(self.path) else 0

    def list(self) -> list[tuple[int, str, float, int]]:
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT id, name, searched_at, count FROM saved ORDER BY saved_at DESC, id DESC"
            ).fetchall()

    def save(self, name: str, result_set: ResultSet, *, include_evidence: bool = False) -> int:
        name = name.strip()
        if not name:
            raise ValueError("保存名を入力してください")
        summary = result_set.summary
        stats = asdict(replace(summary, results=[], issues=[]))
        issues_omitted = stats["coverage"].pop("issues_omitted")
        rows = [_serialize_result(row, include_evidence) for row in summary.results]
        stats["total_hits"] = sum(row["hit_count"] for row in rows)
        config = asdict(replace(result_set.config, confirmed=frozenset()))
        del config["confirmed"]
        data = json.dumps({
            "version": SNAPSHOT_VERSION,
            "config": config,
            "summary": stats,
            "results": rows,
            "issues_omitted": issues_omitted,
            "issues": [asdict(replace(issue, detail="")) for issue in summary.issues],
            "scope": result_set.scope,
            "source_count": result_set.source_count,
            "source_limited": result_set.source_limited,
            "retried_count": result_set.retried_count,
            "retry_coverage": asdict(result_set.retry_coverage) if result_set.retry_coverage else None,
            "retry_settings": result_set.retry_settings,
            "retry_omitted": result_set.retry_omitted,
        }, ensure_ascii=False, separators=(",", ":"))
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "INSERT INTO saved (name, saved_at, searched_at, count, data) VALUES (?, ?, ?, ?, ?)",
                (name, time.time(), summary.started_at, len(summary.results), data),
            )
            return int(cursor.lastrowid)

    def load(self, key: int) -> ResultSet:
        with closing(self._connect()) as db:
            row = db.execute("SELECT name, saved_at, data FROM saved WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ValueError("保存済み結果が見つかりません")
        name, saved_at, serialized = row
        data = json.loads(serialized)
        if data["version"] != SNAPSHOT_VERSION:
            raise ValueError("この保存形式には対応していません")
        cfg = data["config"]
        cfg["roots"] = tuple(cfg["roots"])
        cfg["limits"] = ResourceLimits(**cfg["limits"])
        config = SearchConfig(**cfg)
        stats = data["summary"]
        stats["coverage"] = Coverage(**({"issues_omitted": data.get("issues_omitted", 0)} | stats["coverage"]))
        stats["index_coverage"] = tuple(stats["index_coverage"])
        stats["results"] = [_restore_result(item) for item in data["results"]]
        stats["issues"] = [Issue(**(item | {"severity": Severity(item["severity"])})) for item in data["issues"]]
        retry = data.get("retry_coverage")
        return ResultSet(config, Summary(**stats), data["scope"], data["source_count"],
                         data["source_limited"], name, saved_at, data.get("retried_count", 0),
                         Coverage(**retry) if retry else None, data.get("retry_settings", ""), data.get("retry_omitted", False))

    def delete(self, key: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM saved WHERE id=?", (key,))


def _serialize_result(row: FileResult, include_evidence: bool) -> dict:
    row = copy(row)
    if not include_evidence:
        row.evidence = []
    return asdict(row)


def _restore_result(item: dict) -> FileResult:
    return FileResult(**(item | {
        "file_kind": FileKind(item["file_kind"]),
        "source_type": SourceType(item["source_type"]),
        "cloud_state": CloudState(item["cloud_state"]),
        "matched_terms": tuple(item["matched_terms"]),
        "displays": tuple(item["displays"]),
        "evidence": [Evidence(**(hit | {"kind": ChunkKind(hit["kind"])})) for hit in item["evidence"]],
    }))

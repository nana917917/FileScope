from __future__ import annotations

from dataclasses import replace

import pytest
from test_search_integrity import search

from filescope.core.coordinator import SearchConfig, SearchSession
from filescope.core.saved_results import ResultSet, SavedResults, merge_retry


def test_result_refinement_checks_original_query_without_enumerating(tmp_path, monkeypatch):
    doc = tmp_path / "a.txt"
    doc.write_text("ORIGINAL EXTRA", encoding="utf-8")
    changed = tmp_path / "b.txt"
    changed.write_text("ORIGINAL", encoding="utf-8")
    deleted = tmp_path / "c.txt"
    deleted.write_text("ORIGINAL", encoding="utf-8")
    config = SearchConfig(roots=(str(tmp_path),), query="ORIGINAL", search_path_names=False)
    origin = ResultSet(config, search(config))
    changed.write_text("EXTRA", encoding="utf-8")
    deleted.unlink()
    (tmp_path / "new.txt").write_text("ORIGINAL EXTRA", encoding="utf-8")
    refined_config = origin.refinement("EXTRA")
    assert {row.name for row in search(refined_config).results} == {"a.txt", "new.txt"}

    def forbid_scan(*_args, **_kwargs):
        pytest.fail("result refinement must not enumerate the roots")
    monkeypatch.setattr("filescope.core.coordinator.iter_entries", forbid_scan)
    targets = tuple(row.path for row in origin.summary.results)
    session = SearchSession(refined_config, target_paths=(*targets, str(doc)))
    session.start()
    assert session.wait(5)
    assert [row.name for row in session.summary.results] == ["a.txt"]
    assert [issue.code for issue in session.summary.issues] == ["target-unavailable"]
    assert session.summary.coverage.discovered == 3


def test_save_restore_and_delete_keep_excerpts_opt_in(tmp_path, monkeypatch):
    folder = tmp_path / "corpus"
    folder.mkdir()
    doc = folder / "a.txt"
    doc.write_text("MATCH private-excerpt-content", encoding="utf-8")
    config = SearchConfig(roots=(str(folder),), query="MATCH", search_path_names=False,
                          pdf_ocr_mode="all", include_powerpoint=False)
    origin = ResultSet(config, search(config), scope="refine", source_count=12, source_limited=True)
    store = SavedResults(str(tmp_path / "saved.sqlite3"))
    plain_key = store.save("synthetic search", origin)
    rich_key = store.save("with excerpts", origin, include_evidence=True)
    doc.unlink()

    def forbid_stat(*_args):
        pytest.fail("restoring results opened an original")
    monkeypatch.setattr("filescope.core.scanner.refresh_entry", forbid_stat)
    assert len(store.list()) == 2
    restored = store.load(plain_key)
    assert restored.config == config and restored.source_count == 12 and restored.source_limited
    assert restored.saved_name == "synthetic search" and restored.saved_at > 0
    assert not restored.summary.results[0].evidence
    assert restored.summary.results[0].matched_terms == ("MATCH",)
    assert restored.summary.results[0].mtime_ns == origin.summary.results[0].mtime_ns
    assert "private-excerpt-content" in store.load(rich_key).summary.results[0].evidence[0].snippet
    store.delete(rich_key)
    assert len(store.list()) == 1
    with pytest.raises(ValueError, match="保存済み"):
        store.load(rich_key)


def test_retry_replaces_only_target_and_preserves_other_problem(tmp_path):
    files = [tmp_path / name for name in ("good.txt", "old.txt", "retry.txt")]
    for path in files:
        path.write_text("MATCH MATCH", encoding="utf-8")
    config = SearchConfig(roots=(str(tmp_path),), query="MATCH", search_path_names=False)
    config = replace(config, limits=replace(config.limits, text_max_bytes=9))
    files[0].write_text("MATCH", encoding="utf-8")
    origin = ResultSet(config, search(config))
    assert origin.summary.coverage.skipped_size == 2
    files[-1].write_text("MATCH", encoding="utf-8")
    session = SearchSession(config, target_paths=(str(files[-1]),))
    session.start()
    assert session.wait(5)
    merged = merge_retry(origin, session.summary, session.target_paths)
    assert {row.name for row in merged.summary.results} == {"good.txt", "retry.txt"}
    assert [issue.path for issue in merged.summary.issues] == [str(files[1])]
    assert merged.summary.coverage == origin.summary.coverage
    assert merged.retry_coverage.scanned == 1
    assert merged.retry_coverage.skipped_size == 0
    assert merged.incomplete



def test_retry_preserves_folder_issues_and_original_on_cancel_or_cap(tmp_path):
    from filescope.errors import Issue

    file = tmp_path / "match.txt"
    file.write_text("MATCH", encoding="utf-8")
    cfg = SearchConfig(roots=(str(tmp_path),), query="MATCH", max_issues=4)
    summary = search(cfg)
    issues = [Issue(str(file), "ocr-timeout", "timeout"), Issue(str(file), "read", "warning"),
              Issue(str(file), "scan-dir", "folder problem"), Issue(str(tmp_path), "scan-dir", "another folder")]
    original = ResultSet(cfg, replace(summary, issues=issues))
    retry = replace(summary, issues=[Issue(str(file), "target-type", "skipped")], results=[],
                    coverage=replace(summary.coverage, hits=0, scanned=0, skipped_type=1))
    merged = merge_retry(original, retry, (str(file),), settings="test settings")
    assert not merged.summary.results
    assert merged.summary.coverage == original.summary.coverage
    assert merged.retry_coverage.skipped_type == 1 and merged.incomplete
    assert [issue.code for issue in merged.summary.issues] == ["scan-dir", "scan-dir", "target-type"]
    assert merge_retry(original, replace(retry, truncated=True), (str(file),)) is original
    assert merge_retry(original, replace(retry, coverage=replace(retry.coverage, cancelled=True)), (str(file),)) is original
    capped = merge_retry(original, replace(retry, coverage=replace(retry.coverage, issues_omitted=1)), (str(file),))
    assert capped.retry_omitted and capped.incomplete and capped.summary.issues == original.summary.issues
    assert merge_retry(capped, retry, (str(file),)).retry_omitted
    same = merge_retry(original, replace(retry, results=summary.results * 2), (str(file),))
    assert len(same.summary.results) == 1

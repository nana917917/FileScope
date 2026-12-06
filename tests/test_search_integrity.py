from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from filescope.core.coordinator import SearchConfig, SearchSession
from filescope.core.models import Chunk
from filescope.errors import Issue
from filescope.extractors.base import ExtractResult
from filescope.index.database import IndexDatabase
from filescope.index.search import IndexSearcher


def search(config, db=None):
    session = SearchSession(config, database=db)
    session.start()
    assert session.wait(15)
    assert session.summary is not None
    return session.summary


@pytest.mark.parametrize("mode", ["standard", "fast"])
def test_empty_candidates_and_failed_fts_have_distinct_outcomes(tmp_path, monkeypatch, mode):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.txt").write_text("ALPHA", encoding="utf-8")
    config = SearchConfig(roots=(str(folder),), query="ALPHA", search_path_names=False)
    db = IndexDatabase(str(tmp_path / "index.sqlite3"))
    try:
        assert len(search(config, db).results) == 1
        summary = search(replace(config, query="ABSENT", mode=mode), db)
        assert not summary.results and summary.coverage.indexed == 1 and not summary.coverage.read

        def fail(*_args):
            raise sqlite3.OperationalError("one FTS table is unavailable")
        monkeypatch.setattr(IndexSearcher, "_ids_for_term", fail)
        summary = search(replace(config, mode=mode), db)
        assert len(summary.results) == 1 and summary.coverage.indexed == 1 and not summary.coverage.read

        monkeypatch.setattr(IndexSearcher, "evaluate", fail)
        summary = search(replace(config, mode=mode), db)
        assert len(summary.results) == 1 and summary.coverage.read == 1
    finally:
        db.close()


@pytest.mark.parametrize("query", ["ABSENT | !EXCLUDED", "ABSENT | name:ａｂｃ"])
def test_index_cannot_prune_a_non_text_branch(tmp_path, query):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "abc.txt").write_text("ALPHA", encoding="utf-8")
    config = SearchConfig(roots=(str(folder),), query=query, search_path_names=False)
    db = IndexDatabase(str(tmp_path / "index.sqlite3"))
    try:
        search(replace(config, query="ALPHA"), db)
        assert [r.name for r in search(config).results] == ["abc.txt"]
        assert [r.name for r in search(config, db).results] == ["abc.txt"]
    finally:
        db.close()


@pytest.mark.parametrize("changes_again", [False, True])
def test_changed_file_discards_attempt_and_store_uses_verified_metadata(tmp_path, monkeypatch, changes_again):
    folder = tmp_path / "docs"
    folder.mkdir()
    path = folder / "a.txt"
    path.write_text("OLD", encoding="utf-8")
    attempts = []

    def mutate(_self, entry, _options, sink):
        attempts.append(entry.size)
        sink.add(Chunk(path.read_text(encoding="utf-8")))
        if len(attempts) == 1:
            path.write_text("NEW NEW", encoding="utf-8")
        elif changes_again:
            path.write_text("UNSTABLE NOW", encoding="utf-8")
        return ExtractResult(chunks=1)

    monkeypatch.setattr(SearchSession, "_extract", mutate)
    db = IndexDatabase(str(tmp_path / "index.sqlite3"))
    config = SearchConfig(roots=(str(folder),), query="NEW & !OLD", search_path_names=False)
    try:
        summary = search(config, db)
        assert attempts == [3, 7]
        if changes_again:
            assert not summary.results
            assert [issue.code for issue in summary.issues] == ["file-changed"]
            assert db.load_file(str(path)) is None
        else:
            result, = summary.results
            assert result.hit_count == 2
            assert result.size == 7 and result.mtime_ns == path.stat().st_mtime_ns
            assert [chunk.text for chunk in db.load_file(str(path)).chunks][2:] == ["NEW NEW"]
    finally:
        db.close()


def test_negation_cannot_accept_at_filename_or_on_partial_body(tmp_path, monkeypatch):
    path = tmp_path / "a.txt"
    path.write_text("excluded", encoding="utf-8")
    config = SearchConfig(roots=(str(tmp_path),), query="!excluded")
    assert not search(config).results

    def partial(_self, entry, _options, sink):
        sink.add(Chunk("something else"))
        return ExtractResult(chunks=1, warnings=[Issue(entry.path, "read-error", "incomplete")])

    monkeypatch.setattr(SearchSession, "_extract", partial)
    summary = search(config)
    assert not summary.results and summary.coverage.warnings == 1



def test_full_mode_reads_every_chunk_even_without_index(tmp_path):
    (tmp_path / "a.txt").write_text("ALPHA\nALPHA ALPHA\n", encoding="utf-8")
    config = SearchConfig(roots=(str(tmp_path),), query="ALPHA", mode="full", index_enabled=False)
    result, = search(config).results
    assert result.hit_count_exact and result.hit_count == 3

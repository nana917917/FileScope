"""Index-assisted search.

The index is used to *narrow the candidate set*; the verdict always comes from
the same :class:`QueryMatcher` that direct search uses, running over the stored
chunk text. Two consequences that matter:

* direct and indexed searches cannot disagree (spec section 14/81), because the
  matching code and the matched text are identical;
* an index that cannot express a term (Japanese 1-2 character queries, wildcard
  part numbers) never silently drops results -- it falls back to a scan of the
  cached text instead.
"""

from __future__ import annotations

from ..core.matcher import MatchOptions, Outcome, QueryMatcher, RuntimeFlags
from ..core.models import CloudState, FileEntry, SourceType
from ..core.query import And, Near, Node, NOf, Not, Or, Term
from .database import IndexDatabase
from .schema import quote_for_fts

SHORT_TERM_LENGTH = 3  # trigram indexes cannot answer 1-2 char queries


class IndexSearcher:
    def __init__(self, database: IndexDatabase, matcher: QueryMatcher) -> None:
        self.db = database
        self.matcher = matcher
        self.options = matcher.options

    # ------------------------------------------------------- candidate set
    def candidate_files(self, *, limit: int = 0) -> list[FileEntry] | None:
        """Return a proved superset, or None when narrowing is unsafe.

        Database errors propagate so the caller can fall back to cached chunks
        or direct extraction. An empty list is a successful negative result.
        """
        if not _requires_positive_term(self.matcher.root) or not self.options.ignore_width:
            return None
        return self._load_entries(self._candidate_ids(), limit=limit)

    def _candidate_ids(self) -> set[int]:
        ids: set[int] = set()
        for term in _positive_terms(self.matcher.root):
            ids.update(self._ids_for_term(term))
        return ids

    def _ids_for_term(self, term: Term) -> set[int]:
        pattern = self.matcher.pattern(term)
        connection = self.db._connection_or_raise()
        ids: set[int] = set()
        for column, table, needle in (
            ("norm_text", "chunks_fts", pattern.norm),
            ("part_text", "chunks_fts_part", pattern.part),
        ):
            if not needle:
                continue
            needle = needle.casefold()
            if "\0" in needle:
                raise ValueError("NUL in index query")
            if (self.db.candidate_trigram and not term.phrase and pattern.wildcard is None
                    and "\0" not in needle and len(needle) >= SHORT_TERM_LENGTH):
                rows = connection.execute(
                    f"SELECT chunks.file_id FROM {table} JOIN chunks ON chunks.id = {table}.rowid"
                    f" WHERE {table}.{column} MATCH ?",
                    (quote_for_fts(needle),),
                )
            else:
                like = "%" + needle.replace("\\", r"\\").replace("%", r"\%").replace("_", r"\_") + "%"
                if pattern.wildcard is not None and column == "part_text":
                    like = like.replace("*", "%")
                rows = connection.execute(
                    f"SELECT DISTINCT file_id FROM chunks WHERE {column} LIKE ? ESCAPE '\\'", (like,)
                )
            ids.update(int(row[0]) for row in rows)
        return ids

    def _load_entries(self, file_ids: set[int], *, limit: int = 0) -> list[FileEntry]:
        if not file_ids:
            return []
        connection = self.db._connection_or_raise()
        entries: list[FileEntry] = []
        ids = sorted(file_ids)
        chunk = 900  # stay well under SQLite's parameter limit
        for start in range(0, len(ids), chunk):
            batch = ids[start : start + chunk]
            placeholders = ",".join("?" for _ in batch)
            rows = connection.execute(
                "SELECT display_path, size, mtime_ns, extension, source_type, cloud_state"
                f" FROM files WHERE id IN ({placeholders}) AND status NOT IN ('skipped','too_large')",
                batch,
            ).fetchall()
            for path, size, mtime_ns, extension, source_type, cloud_state in rows:
                entries.append(
                    FileEntry(
                        path=str(path),
                        size=int(size),
                        mtime_ns=int(mtime_ns),
                        extension=str(extension),
                        source_type=_source_type(str(source_type)),
                        cloud_state=_cloud_state(str(cloud_state)),
                    )
                )
            if limit and len(entries) >= limit:
                break
        return entries

    # ------------------------------------------------------------ per file
    def evaluate(
        self, path: str, entry: FileEntry, flags: RuntimeFlags | None = None
    ) -> tuple[Outcome, object] | None:
        row = self.db.file_row(path)
        if row is None or row[1] in ("skipped", "too_large", "empty"):
            return None
        file_id = row[0]
        state = self.matcher.make_state(entry, flags=flags, count_all=self.matcher.has_threshold)
        # Stream the stored chunks so an early decision stops the read, exactly
        # like the direct path (JIT phase 1).
        total_chunks = 0
        for chunk in self.db.iter_chunks(file_id):
            total_chunks += 1
            outcome = state.feed(chunk)
            if outcome is Outcome.ACCEPT and not self.matcher.has_threshold:
                state.hit_count_exact = False
                return outcome, state
            if outcome is Outcome.REJECT:
                return outcome, state
        _ = total_chunks
        return state.finish(), state


def _positive_terms(node: Node | None) -> list[Term]:
    if node is None:
        return []
    if isinstance(node, Term):
        return [node]
    if isinstance(node, Not):
        return []
    if isinstance(node, (And, Or, NOf)):
        found: list[Term] = []
        for child in node.children:
            found.extend(_positive_terms(child))
        return found
    if isinstance(node, Near):
        return _positive_terms(node.left) + _positive_terms(node.right)
    return []


def _requires_positive_term(node: Node | None) -> bool:
    """True only if no branch can accept without a positive text term."""
    if isinstance(node, (Term, Near)):
        return True
    if isinstance(node, And):
        return any(_requires_positive_term(child) for child in node.children)
    if isinstance(node, Or):
        return all(_requires_positive_term(child) for child in node.children)
    if isinstance(node, NOf):
        return sum(not _requires_positive_term(child) for child in node.children) < node.count
    return False


def _source_type(value: str) -> SourceType:
    try:
        return SourceType(value)
    except ValueError:
        return SourceType.UNKNOWN


def _cloud_state(value: str) -> CloudState:
    try:
        return CloudState(value)
    except ValueError:
        return CloudState.UNKNOWN


_ = MatchOptions

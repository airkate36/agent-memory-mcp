"""Optional SQLite FTS5 index for impression text, fused with bigram scoring.

SQLite's built-in tokenizers do not segment Chinese, so the indexed "words"
are the bigrams/words produced by :func:`agent_memory_mcp.recall.tokenize`.  The
virtual table ``impressions_fts`` and the ``fts_meta`` bookkeeping table live
in the same database file as the impressions themselves; an in-memory
database gets its own index.

The index is a **derived** structure: if SQLite was compiled without FTS5, as
soon as table creation fails, or on any query error, every public function
degrades gracefully.  ``ensure``/``stale`` report ``False``, ``rebuild``
returns ``0`` and ``scores`` returns ``{}``.  Callers then fall back to pure
bigram scoring, so retrieval correctness never depends on FTS5.

``stale`` compares a fingerprint of ``(id, text)`` rows with the fingerprint
stored in ``fts_meta``; ``maybe_rebuild``/``scores`` rebuild lazily when the
index is out of date.
"""

from __future__ import annotations

import hashlib
import sqlite3

from . import quiet
from . import recall as _recall

TABLE = "impressions_fts"
META = "fts_meta"
FTS_BOOST = 0.35     # normalized FTS score multiplier added to the bigram score
TRUSTED_FTS = 0.35   # documented reference threshold for "strong" FTS signals
META_KEY = "fingerprint"


def _ddl() -> list[str]:
    return [
        f"CREATE VIRTUAL TABLE IF NOT EXISTS {TABLE} USING fts5("
        "row_id UNINDEXED, tokens, tokenize='unicode61')",
        f"CREATE TABLE IF NOT EXISTS {META}(k TEXT PRIMARY KEY, v TEXT)",
    ]


def available(conn: sqlite3.Connection | None = None) -> bool:
    """Whether this Python/SQLite build can create FTS5 virtual tables."""
    try:
        probe = sqlite3.connect(":memory:")
        try:
            probe.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
            return True
        finally:
            probe.close()
    except Exception:  # noqa: BLE001 - any failure means "not available"
        return False


def ensure(conn: sqlite3.Connection) -> bool:
    """Create the index tables idempotently; return whether FTS5 is usable."""
    if not available(conn):
        return False
    try:
        for sql in _ddl():
            conn.execute(sql)
        conn.commit()
        return True
    except Exception as exc:  # noqa: BLE001 - index availability must not block recall
        quiet.note("agent_memory_mcp.fts.ensure", exc)
        return False


def _tokens(text: str) -> str:
    return " ".join(_recall.tokenize(str(text or "")))


def _rows(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    try:
        rows = conn.execute("SELECT id, text FROM impressions ORDER BY id").fetchall()
    except Exception as exc:  # noqa: BLE001 - e.g. table not created yet
        quiet.note("agent_memory_mcp.fts._rows", exc)
        return out
    for row in rows:
        try:
            out.append((int(row[0]), str(row[1] or "")))
        except Exception:  # noqa: BLE001
            continue
    return out


def fingerprint(conn: sqlite3.Connection) -> str:
    """Hash of which rows exist and what their text is (stale-index check)."""
    digest = hashlib.sha256()
    for imp_id, text in _rows(conn):
        digest.update(f"{imp_id}\x1f{text}\x1e".encode("utf-8"))
    return digest.hexdigest()[:16]


def rebuild(conn: sqlite3.Connection) -> int:
    """Rebuild the whole index; returns the number of indexed rows (0 on failure)."""
    if not ensure(conn):
        return 0
    rows = _rows(conn)
    try:
        conn.execute(f"DELETE FROM {TABLE}")
        conn.executemany(
            f"INSERT INTO {TABLE}(row_id, tokens) VALUES (?, ?)",
            [(imp_id, _tokens(text)) for imp_id, text in rows],
        )
        conn.execute(
            f"INSERT INTO {META}(k, v) VALUES (?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (META_KEY, fingerprint(conn)),
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        quiet.note("agent_memory_mcp.fts.rebuild", exc)
        return 0
    return len(rows)


def _stored(conn: sqlite3.Connection) -> str:
    try:
        row = conn.execute(f"SELECT v FROM {META} WHERE k = ?", (META_KEY,)).fetchone()
    except Exception:  # noqa: BLE001
        return ""
    return str(row[0]) if row else ""


def stale(conn: sqlite3.Connection) -> bool:
    """True when the index does not match the current impressions (empty DB: False)."""
    if not ensure(conn):
        return False
    return bool(_rows(conn) and _stored(conn) != fingerprint(conn))


def maybe_rebuild(conn: sqlite3.Connection) -> int:
    """Rebuild only when stale; returns the number of rows re-indexed (0 = no-op)."""
    if not stale(conn):
        return 0
    return rebuild(conn)


def scores(conn: sqlite3.Connection, query: str) -> dict[int, float]:
    """FTS relevance per impression id, normalized to 0..1 (best row = 1.0).

    Empty dict when the query has no tokens, FTS5 is unavailable, the index
    cannot be built/queried, or nothing matches.  The caller then falls back to
    pure bigram scoring.
    """
    words = _tokens(query)
    if not words.strip():
        return {}
    if not ensure(conn):
        return {}
    if stale(conn):
        rebuild(conn)
    # Quote every token so FTS operators (OR/AND/NEAR/...) cannot leak in.
    expr = " OR ".join('"' + w.replace('"', "") + '"' for w in words.split() if w)
    if not expr:
        return {}
    try:
        rows = conn.execute(
            f"SELECT row_id, bm25({TABLE}) AS s FROM {TABLE} "
            f"WHERE {TABLE} MATCH ? ORDER BY s LIMIT 50",
            (expr,),
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 - bad syntax/index -> pure bigram
        quiet.note("agent_memory_mcp.fts.scores", exc)
        return {}
    if not rows:
        return {}
    # bm25 is negative and smaller means better; normalize by the best absolute value.
    raw = [(int(r[0]), -float(r[1])) for r in rows if float(r[1]) < 0]
    if not raw:
        return {}
    top = max(v for _, v in raw) or 1.0
    return {imp_id: round(v / top, 4) for imp_id, v in raw}

"""High-level memory operations shared by the MCP server, the CLI and tests.

Retrieval pipeline
------------------
1. Load visible rows for the agent (``active`` + ``faded``), optionally
   filtered by owner and time window.
2. Optional FTS5 pre-scores (:mod:`agent_memory_mcp.fts`); missing/unavailable FTS5
   just leaves the mapping empty.
3. Optional synonym expansion from a user-supplied ``synonyms.json``
   (:mod:`agent_memory_mcp.synonyms`); the package ships no built-in groups.
4. Bigram TF/IDF scoring (:mod:`agent_memory_mcp.recall`), minimum score 0.5.
5. Hit counters are bumped for the rows that made the cut, so frequently
   recalled memories slowly gain weight (bounded, see ``store.effective_weight``).
"""

from __future__ import annotations

import time

from . import fts as fts_mod
from . import recall as recall_mod
from . import sensitive
from . import store
from . import synonyms as synonyms_mod

#: Defaults for :func:`search_memory`.
DEFAULT_TOP_K = 3
DEFAULT_MIN_SCORE = 0.5
#: Default importance for memories written through :func:`remember`.
DEFAULT_IMPORTANCE = 0.8

#: Absolute limits for ``top_k`` accepted from callers.
MAX_TOP_K = 20


def clamp_top_k(top_k, default: int = DEFAULT_TOP_K) -> int:
    """Clamp ``top_k`` into ``1..MAX_TOP_K`` (bad values fall back to default)."""
    try:
        value = int(top_k)
    except (TypeError, ValueError):
        value = default
    return max(1, min(MAX_TOP_K, value))


def search_memory(
    conn,
    query: str,
    *,
    agent_id: str | None = "default",
    owners: list[str] | tuple[str, ...] | None = None,
    top_k: int = DEFAULT_TOP_K,
    min_score: float = DEFAULT_MIN_SCORE,
    window: tuple[int, int] | None = None,
    use_fts: bool = True,
    use_synonyms: bool = True,
    stats: dict | None = None,
) -> list[tuple[float, dict]]:
    """Recall up to ``top_k`` rows for ``query``; returns ``[(score, row), ...]``.

    ``owners=None`` means no owner restriction; an empty sequence matches
    nothing.  ``window`` is a half-open epoch range on ``created_at``.
    Rows returned carry ``weight`` recomputed as their D value.  Bumps the hit
    counter of every returned row.
    """
    query = str(query or "").strip()
    if not query:
        return []
    rows = store.load_impressions(
        conn, agent_id, owners=owners, statuses=("active",)
    )
    if not rows:
        return []
    fts_scores: dict[int, float] = {}
    if use_fts:
        try:
            fts_scores = fts_mod.scores(conn, query)
        except Exception:  # noqa: BLE001 - FTS5 is optional
            fts_scores = {}
    extra: list[str] = []
    if use_synonyms:
        try:
            extra = synonyms_mod.expand(query)
        except Exception:  # noqa: BLE001
            extra = []
    ranked = recall_mod.recall(
        rows,
        query,
        top_k=clamp_top_k(top_k),
        min_score=float(min_score),
        fts=fts_scores,
        extra=extra,
        window=window,
        stats=stats,
    )
    if ranked:
        store.bump_hits(conn, [int(row["id"]) for _, row in ranked])
    return ranked


def remember(
    conn,
    text: str,
    *,
    agent_id: str = "default",
    owner: str = "operator",
    importance=DEFAULT_IMPORTANCE,
    weight: float = 1.0,
    keywords=None,
    source: str = "manual",
    origin: str = "",
    source_session: str = "",
    said_by: str = "agent",
    revocable: bool = True,
    kind: str = "impression",
    person_id: str = "",
    created_at: int | None = None,
    record_events: bool = True,
    events_path=None,
) -> int:
    """Write a memory (redact / split / dedupe); returns the number of new rows.

    ``importance`` defaults to 0.8 here (so D = 0.8 before decay/hit boost).
    """
    return store.add_impression(
        conn,
        text,
        "default" if agent_id is None else agent_id,
        weight=weight,
        source_session=source_session,
        created_at=created_at,
        source=source,
        origin=origin,
        keywords=keywords,
        said_by=said_by,
        revocable=revocable,
        importance=DEFAULT_IMPORTANCE if importance is None else importance,
        owner=owner,
        kind=kind,
        person_id=person_id,
        record_events=record_events,
        events_path=events_path,
    )


def get_memory(conn, imp_id: int) -> dict | None:
    """Fetch one row by id (any status)."""
    return store.get_impression(conn, imp_id)


def forget(
    conn, imp_id: int, *, reason: str = "", by: str = "agent", events_path=None
) -> bool:
    """Archive a row (never a hard delete); returns False when it does not exist."""
    row = store.get_impression(conn, imp_id)
    if row is None:
        return False
    if row.get("status") == "archived":
        return True
    return store.set_impression_status(
        conn,
        imp_id,
        "archived",
        by=by,
        note=("原因：" + reason) if reason else "",
        events_path=events_path,
    )


def restore(conn, imp_id: int, *, by: str = "agent", events_path=None) -> bool:
    """Re-activate an archived/retired row; clears supersede/merge links."""
    row = store.get_impression(conn, imp_id)
    if row is None:
        return False
    return store.set_impression_status(conn, imp_id, "active", by=by, events_path=events_path)


def set_keywords(conn, imp_id: int, keywords, *, by: str = "agent") -> bool:
    """Replace the tag list of a row (comma separated or list); logs the change."""
    from . import events as events_mod

    row = store.get_impression(conn, imp_id)
    if row is None:
        return False
    new = store.normalize_keywords(keywords)
    old_raw = row.get("keywords") or ""
    old = store.normalize_keywords(old_raw)
    if new == old_raw:
        return True
    conn.execute("UPDATE impressions SET keywords = ? WHERE id = ?", (new, int(imp_id)))
    conn.commit()
    events_mod.log(
        "keywords",
        ids=[int(imp_id)],
        by=by,
        source=row.get("source"),
        detail={"from": old, "to": new},
    )
    return True


def set_owner(conn, imp_id: int, owner: str, *, by: str = "agent") -> bool:
    """Change a row's owner (lower-cased); logs the change."""
    from . import events as events_mod

    row = store.get_impression(conn, imp_id)
    if row is None:
        return False
    new = str(owner or "").strip().lower()
    if not new:
        raise store.StoreError("owner must not be empty")
    old = row.get("owner") or ""
    if new == old:
        return True
    conn.execute("UPDATE impressions SET owner = ? WHERE id = ?", (new, int(imp_id)))
    conn.commit()
    events_mod.log(
        "owner",
        ids=[int(imp_id)],
        by=by,
        source=row.get("source"),
        detail={"from": old, "to": new},
    )
    return True


def format_memory(row: dict) -> str:
    """Readable single-memory card used by the MCP ``memory_read`` tool."""
    status = row.get("status", "active")
    extra = ""
    if row.get("superseded_by"):
        extra += f" · 被 #{row['superseded_by']} 取代"
    if row.get("merged_into"):
        extra += f" · 并入 #{row['merged_into']}"
    redacted = sensitive.preview(str(row.get("text", "")), limit=400)[0]
    keywords = sensitive.redact(str(row.get("keywords") or ""))[0] or "（无）"
    lines = [
        f"#{row['id']}",
        f"正文：{redacted}",
        f"关键词：{keywords}",
        f"归属：{row.get('owner', 'operator')} · 状态：{status}{extra} · 命中：{row.get('hits', 0)}",
    ]
    return "\n".join(lines)


def format_search(hits: list[tuple[float, dict]], *, show_owners: bool = True) -> str:
    """Join recalled rows into the compact list shown to a model."""
    lines: list[str] = []
    for score, row in hits:
        meta = [row.get("status", "active")]
        if show_owners:
            meta.insert(0, str(row.get("owner", "operator")))
        text = sensitive.redact(str(row.get("text", "")))[0]
        keywords = sensitive.redact(str(row.get("keywords") or ""))[0] or "（无）"
        lines.append(
            f"#{row['id']}（相关度 {score:.2f}，{' · '.join(meta)}）"
            f"{text}\n关键词：{keywords}"
        )
    return "\n\n".join(lines)

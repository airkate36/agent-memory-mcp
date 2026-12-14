"""SQLite store for the conversation and impression layers.

Tables:

* ``messages(id, session, role, content, created_at)`` -- the raw dialogue
  layer.  Append-only, stored verbatim, never redacted (it is the truth
  source; impressions distilled from it are what gets redacted/retrieved).
* ``impressions(id, agent_id, text, keywords, owner, status, created_at,
  hits, importance, weight, source, origin, source_session, said_by,
  revocable, kind, fingerprint, superseded_by, merged_into, slot,
  person_id)`` -- the distilled memory layer.  A row's ``status`` is one of
``active``, ``faded``, ``archived``, ``superseded`` (or ``merged`` when it was
merged into another row via ``merged_into``).  Recall only considers
``active`` (and optionally ``faded``) rows.

The third layer, episodes, lives in :mod:`agent_memory_mcp.episodes`.

``weight`` passed to :func:`add_impression` is the *stored* base weight.  The
weight used for ranking is always recomputed by :func:`effective_weight` so it
never goes stale in the database::

    D = clamp(importance, 0.05, 1.0)
        * max(0.8, 0.5 ** (days / 180))          # decay, floor 0.8
        * (1 + min(0.15, 0.3 * log1p(hits)))     # hit boost, cap 0.15

The same rule is used when loading rows for recall.  A row with ``created_at``
of 0/NULL is treated as "now" (no decay).
"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import time

from . import sensitive
from . import config

#: How long a memory takes to decay by half (days).
HALF_LIFE_DAYS = 180
#: Decay never pushes weight below this fraction.
DECAY_FLOOR = 0.8
#: Hit-count boost: coef * log1p(hits), capped.
HIT_BOOST_COEF = 0.3
HIT_BOOST_MAX = 0.15

#: Importance bounds used when computing D.
IMPORTANCE_MIN = 0.05
IMPORTANCE_MAX = 1.0

#: Allowed statuses.  active/faded are recall-visible; the rest are retired.
STATUSES = ("active", "faded", "archived", "superseded", "merged")
VISIBLE_STATUSES = ("active", "faded")

SCHEMA_VERSION = 1

_SCHEMA = [
    """
CREATE TABLE IF NOT EXISTS impressions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agent_id TEXT NOT NULL DEFAULT 'default',
        text TEXT NOT NULL,
        weight REAL NOT NULL DEFAULT 1.0,
        source_session TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL DEFAULT 0,
        source TEXT NOT NULL DEFAULT 'manual',
        origin TEXT NOT NULL DEFAULT '',
        keywords TEXT NOT NULL DEFAULT '',
        said_by TEXT NOT NULL DEFAULT 'agent',
        revocable INTEGER NOT NULL DEFAULT 1,
        importance REAL NOT NULL DEFAULT 0.5,
        owner TEXT NOT NULL DEFAULT 'operator',
        kind TEXT NOT NULL DEFAULT 'impression',
        fingerprint TEXT NOT NULL DEFAULT '',
        person_id TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active',
        superseded_by INTEGER,
        merged_into INTEGER,
        hits INTEGER NOT NULL DEFAULT 0,
        slot TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_impressions_agent_status "
    "ON impressions(agent_id, status)",
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_messages_session "
    "ON messages(session, id)",
]

#: Sentence enders used when splitting a long memory into atomic pieces.
_SENT_END = re.compile(r"(?<=[。！？；!?;])|\n+")
#: Secondary cut points for an over-long sentence.
_SOFT_CUT = re.compile(r"[，,、：:]")
#: Characters removed when computing dedup fingerprints.
_FP_DROP = re.compile(r"[\s\W_]+", re.UNICODE)

MAX_PIECES = 3
PIECE_SOFT_LIMIT = 40
SENTENCE_SOFT_LIMIT = 40


class StoreError(RuntimeError):
    """Raised for invalid store operations (e.g. unknown status)."""


def connect(db_path=None) -> sqlite3.Connection:
    """Open (and initialise) the memory database; default path from config."""
    path = str(db_path) if db_path is not None else str(config.db_path())
    if path != ":memory:":
        import pathlib

        pathlib.Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def init(conn: sqlite3.Connection) -> None:
    """Create tables/indexes if missing (idempotent)."""
    for sql in _SCHEMA:
        conn.execute(sql)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


#: Backwards-friendly alias for :func:`init`.
init_db = init


# ---------------------------------------------------------------------------
# normalisation helpers
# ---------------------------------------------------------------------------


def normalize_text(text) -> str:
    """Collapse all whitespace runs to single spaces and strip."""
    return " ".join(str(text or "").split())


def fingerprint(text: str) -> str:
    """Stable short hash of the text ignoring whitespace/punctuation/case."""
    raw = _FP_DROP.sub("", normalize_text(text)).lower()
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _clamp_importance(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = 0.5
    if math.isnan(v):
        v = 0.5
    return min(IMPORTANCE_MAX, max(IMPORTANCE_MIN, v))


def effective_weight(importance, created_at, hits, now=None) -> float:
    """D value: importance × decay × hit boost (see module docstring)."""
    imp = _clamp_importance(importance)
    try:
        ts = float(created_at or 0)
    except (TypeError, ValueError):
        ts = 0.0
    now_ts = float(now) if now is not None else time.time()
    if ts <= 0:
        decay = 1.0
    else:
        days = max(0.0, (now_ts - ts) / 86400.0)
        decay = max(DECAY_FLOOR, 0.5 ** (days / HALF_LIFE_DAYS))
    try:
        hit_count = max(0.0, float(hits or 0))
    except (TypeError, ValueError):
        hit_count = 0.0
    boost = 1.0 + min(HIT_BOOST_MAX, HIT_BOOST_COEF * math.log1p(hit_count))
    return round(imp * decay * boost, 4)


def split_memory(text: str, limit: int = PIECE_SOFT_LIMIT) -> tuple[list[str], int]:
    """Split one memory into at most ``MAX_PIECES`` atomic pieces <= ``limit``.

    Returns ``(pieces, dropped)``; ``dropped`` counts pieces cut off beyond
    :data:`MAX_PIECES`.  Text of at most ``limit`` (default 40) characters is
    returned as a single piece unchanged; longer text is split by sentence
    ends, then at a comma/、/: inside the first 40 chars (not before char 20),
    else hard-cut at 40.
    """
    text = normalize_text(text)
    if not text:
        return [], 0
    if len(text) <= limit:
        return [text], 0
    pieces: list[str] = []
    for sent in _SENT_END.split(text):
        sent = sent.strip()
        if not sent:
            continue
        while len(sent) > SENTENCE_SOFT_LIMIT:
            head = sent[:SENTENCE_SOFT_LIMIT]
            cut = 0
            for m in _SOFT_CUT.finditer(head):
                if m.start() >= 20:
                    cut = m.start()
            if cut > 0:
                pieces.append(sent[:cut].strip())
                sent = sent[cut + 1 :].strip()
            else:
                pieces.append(head.strip())
                sent = sent[SENTENCE_SOFT_LIMIT:].strip()
        if sent:
            pieces.append(sent)
    # Greedily merge adjacent sentences while they still fit in one piece.
    merged: list[str] = []
    for piece in pieces:
        if merged and len(merged[-1]) + len(piece) <= limit:
            merged[-1] = merged[-1] + " " + piece
        else:
            merged.append(piece)
    if len(merged) > MAX_PIECES:
        dropped = len(merged) - MAX_PIECES
        merged = merged[:MAX_PIECES]
    else:
        dropped = 0
    return [m[:limit] for m in merged if m], dropped


_DERIVE_SPLIT = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")
_DERIVE_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9_+#.-]+")
_DERIVE_CJK = re.compile(r"[\u4e00-\u9fff]+")


def derive_keywords(text: str, count: int = 4) -> list[str]:
    """Heuristic auto-keywords when the caller supplied none: CJK bigrams and
    distinctive Latin words, in order of appearance, up to ``count``."""
    out: list[str] = []
    for token in _DERIVE_SPLIT.split(normalize_text(text).lower()):
        if not token:
            continue
        for word in _DERIVE_LATIN.findall(token):
            if 2 <= len(word) <= 24 and word not in out:
                out.append(word)
        for run in _DERIVE_CJK.findall(token):
            if len(run) < 2:
                continue
            for i in range(min(2, len(run) - 1)):
                bigram = run[i : i + 2]
                if bigram not in out:
                    out.append(bigram)
    if len(out) < 2:
        # Very short text: fall back to single characters so at least two
        # tags are produced when there are at least two characters.
        for run in _DERIVE_CJK.findall(normalize_text(text).lower()):
            for ch in run:
                if ch not in out:
                    out.append(ch)
                if len(out) >= 2:
                    break
            if len(out) >= 2:
                break
    return out[:count]


def normalize_keywords(keywords) -> str:
    """Store human tags comma-separated, trimmed, redacted, de-duplicated, max 8."""
    if keywords is None:
        return ""
    if isinstance(keywords, (list, tuple, set)):
        raw = [str(k) for k in keywords]
    else:
        raw = re.split(r"[,，]", str(keywords))
    out: list[str] = []
    for item in raw:
        token = item.strip()
        if token:
            token = sensitive.redact(token)[0].strip()
        if token and token not in out:
            out.append(token)
    return ", ".join(out[:8])


# ---------------------------------------------------------------------------
# writes
# ---------------------------------------------------------------------------


def _event(kind: str, ids, by: str, source, detail: dict, note: str = "", path=None) -> None:
    try:
        from . import events as _events

        _events.log(kind, ids=ids, by=by, source=source, detail=detail, note=note, path=path)
    except Exception:  # noqa: BLE001 - logging must never break writes
        pass


def _is_duplicate(conn: sqlite3.Connection, agent_id: str, piece: str, fp: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM impressions WHERE agent_id = ? AND status = 'active' "
        "AND (text = ? OR (fingerprint = ? AND fingerprint != '')) LIMIT 1",
        (agent_id, piece, fp),
    ).fetchone()
    return row is not None


def add_impression(
    conn: sqlite3.Connection,
    text: str,
    agent_id: str = "default",
    *,
    weight: float = 1.0,
    source_session: str = "",
    created_at: int | None = None,
    source: str = "manual",
    origin: str = "",
    keywords=None,
    said_by: str = "agent",
    revocable: bool = True,
    importance: float = 0.5,
    owner: str = "operator",
    kind: str = "impression",
    person_id: str = "",
    slot: str = "",
    record_events: bool = True,
    events_path=None,
) -> int:
    """Store a memory.  Returns how many new rows were written (0 = empty or dup).

    * Sensitive substrings are redacted **before** storing.
    * Text longer than 40 chars is split into at most 3 atomic rows.
    * Exact duplicates (same agent, active row with identical text or identical
      punctuation-insensitive fingerprint) are skipped.
    * Empty ``keywords`` are filled by :func:`derive_keywords`.
    """
    clean, hits = sensitive.redact(str(text or ""))
    if hits:
        try:
            import sys

            print(
                f"[agent_memory_mcp] 敏感信息已隐去：{sensitive.summary(hits).removeprefix('已隐去 ')}",
                file=sys.stderr,
            )
        except Exception:  # noqa: BLE001
            pass
    pieces, _dropped = split_memory(clean)
    if not pieces:
        return 0
    agent_id = str(agent_id or "default")
    owner = str(owner or "operator").strip().lower() or "operator"
    said_by = str(said_by or "agent").strip().lower() or "agent"
    kw_text = normalize_keywords(keywords)
    if not kw_text:
        kw_text = ", ".join(derive_keywords(clean))
    ts = int(created_at) if created_at is not None else int(time.time())
    written = 0
    for piece in pieces:
        fp = fingerprint(piece)
        if _is_duplicate(conn, agent_id, piece, fp):
            continue
        cur = conn.execute(
            "INSERT INTO impressions(agent_id, text, weight, source_session, created_at, "
            "source, origin, keywords, said_by, revocable, importance, owner, kind, "
            "fingerprint, person_id, slot, status, hits) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 0)",
            (
                agent_id,
                piece,
                float(weight),
                str(source_session or ""),
                ts,
                str(source or "manual"),
                str(origin or ""),
                kw_text,
                said_by,
                1 if revocable else 0,
                _clamp_importance(importance),
                owner,
                str(kind or "impression"),
                fp,
                str(person_id or ""),
                str(slot or ""),
            ),
        )
        imp_id = int(cur.lastrowid)
        written += 1
        if record_events:
            _event(
                "add",
                [imp_id],
                said_by,
                source,
                {
                    "text": piece[:80],
                    "owner": owner,
                    "source": str(source or ""),
                    "keywords": kw_text,
                },
                path=events_path,
            )
    if written:
        conn.commit()
    return written


def set_impression_status(
    conn: sqlite3.Connection,
    imp_id: int,
    status: str,
    *,
    merged_into: int | None = None,
    by: str = "agent",
    note: str = "",
    record_events: bool = True,
    events_path=None,
) -> bool:
    """Change a row's status; returns False when the row does not exist.

    Raises :class:`StoreError` for an unknown status.  Setting ``active``
    clears ``merged_into``; other statuses clear any stale ``superseded_by``
    ownership only via :mod:`supersede` (not here).
    """
    if status not in STATUSES:
        raise StoreError(f"unknown status: {status!r}")
    row = get_impression(conn, int(imp_id))
    if row is None:
        return False
    old = row["status"]
    if status == "active":
        conn.execute(
            "UPDATE impressions SET status = 'active', merged_into = NULL, superseded_by = NULL WHERE id = ?",
            (int(imp_id),),
        )
    elif status == "merged":
        conn.execute(
            "UPDATE impressions SET status = 'merged', merged_into = ? WHERE id = ?",
            (merged_into, int(imp_id)),
        )
    else:
        conn.execute(
            "UPDATE impressions SET status = ? WHERE id = ?", (status, int(imp_id))
        )
        if status == "faded":
            conn.execute(
                "UPDATE impressions SET merged_into = NULL WHERE id = ?", (int(imp_id),)
            )
    conn.commit()
    if record_events and old != status:
        detail = {"from": old, "to": status}
        if merged_into is not None:
            detail["merged_into"] = int(merged_into)
        _event("status", [int(imp_id)], by, None, detail, note=note, path=events_path)
    return True


def set_superseded(
    conn: sqlite3.Connection,
    old_id: int,
    new_id: int,
    *,
    events_path=None,
) -> bool:
    """Mark ``old_id`` as superseded by ``new_id`` (which stays as it is).

    The old row must be ``active`` or ``faded`` and both rows must belong to
    the same agent; otherwise :class:`StoreError` is raised.  The old row is
    kept (status ``superseded``, ``superseded_by = new_id``) and the change is
    logged as a ``supersede`` event.  Returns True on success.
    """
    try:
        old_id, new_id = int(old_id), int(new_id)
    except (TypeError, ValueError):
        raise StoreError("impression ids must be integers") from None
    if old_id == new_id:
        raise StoreError("一条记忆不能取代自己")
    old = get_impression(conn, old_id)
    new = get_impression(conn, new_id)
    if old is None or new is None:
        raise StoreError("旧条目或新条目不存在")
    if old["agent_id"] != new["agent_id"]:
        raise StoreError("新旧条目属于不同的 agent，不能建立取代链")
    if old.get("status") not in VISIBLE_STATUSES:
        raise StoreError(
            f"#{old_id} 当前状态是 {old.get('status')}，只有 active/faded 的条目能被取代"
        )
    conn.execute(
        "UPDATE impressions SET status = 'superseded', superseded_by = ?, merged_into = NULL "
        "WHERE id = ?",
        (new_id, old_id),
    )
    conn.commit()
    _event(
        "supersede",
        [old_id, new_id],
        by="agent",
        source=old.get("source"),
        detail={
            "from": old.get("status"),
            "to": "superseded",
            "superseded_by": new_id,
            "text": f"#{old_id} → #{new_id}",
        },
        path=events_path,
    )
    return True


def bump_hits(conn: sqlite3.Connection, ids) -> int:
    """Increment hit counters for the given impression ids; returns rows updated."""
    ids = [int(i) for i in (ids or [])]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    cur = conn.execute(
        f"UPDATE impressions SET hits = hits + 1 WHERE id IN ({placeholders})", ids
    )
    conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------------------
# reads
# ---------------------------------------------------------------------------


def _row_dict(row: sqlite3.Row) -> dict:
    return dict(row)


def get_impression(conn: sqlite3.Connection, imp_id: int) -> dict | None:
    try:
        row = conn.execute("SELECT * FROM impressions WHERE id = ?", (int(imp_id),)).fetchone()
    except (sqlite3.Error, TypeError, ValueError):
        return None
    return _row_dict(row) if row is not None else None


def load_impressions(
    conn: sqlite3.Connection,
    agent_id: str | None = "default",
    *,
    owners: list[str] | tuple[str, ...] | None = None,
    statuses: tuple[str, ...] = ("active",),
    window: tuple[int, int] | None = None,
    now: int | None = None,
) -> list[dict]:
    """Load recall-visible rows (default: ``active``) with recomputed ``weight``.

    Rows come back ordered by effective weight, highest first (ties by id);
    each carries its stored fields plus ``weight`` set to
    :func:`effective_weight` at ``now`` (default: time.time()).  ``recall``
    re-scores these rows; the ordering here is for callers that just want the
    strongest memories.
    """
    sql = ["SELECT * FROM impressions WHERE 1=1"]
    args: list = []
    if agent_id is not None:
        sql.append("AND agent_id = ?")
        args.append(str(agent_id))
    if statuses:
        sql.append("AND status IN (%s)" % ",".join("?" for _ in statuses))
        args.extend(statuses)
    if owners is not None:
        owners = [str(o).strip().lower() for o in owners if str(o).strip()]
        if not owners:
            return []
        sql.append("AND owner IN (%s)" % ",".join("?" for _ in owners))
        args.extend(owners)
    if window:
        start, end = int(window[0]), int(window[1])
        sql.append("AND (created_at = 0 OR (created_at >= ? AND created_at < ?))")
        args.extend([start, end])
    sql.append("ORDER BY id ASC")
    rows = conn.execute(" ".join(sql), args).fetchall()
    now_ts = int(now) if now is not None else int(time.time())
    out: list[dict] = []
    for row in rows:
        item = _row_dict(row)
        item["weight"] = effective_weight(
            item.get("importance"), item.get("created_at"), item.get("hits"), now=now_ts
        )
        out.append(item)
    out.sort(key=lambda item: (-float(item.get("weight") or 0.0), int(item.get("id") or 0)))
    return out


def list_all(conn: sqlite3.Connection, *, with_superseded: bool = True) -> list[dict]:
    """Every row (for CLI export/listing); ephemeral, not for recall."""
    rows = conn.execute("SELECT * FROM impressions ORDER BY id ASC").fetchall()
    out = [_row_dict(r) for r in rows]
    if not with_superseded:
        out = [r for r in out if r.get("status") in VISIBLE_STATUSES]
    return out


def count_impressions(conn: sqlite3.Connection, agent_id: str | None = None) -> int:
    """Total rows (all statuses), optionally restricted to one agent."""
    if agent_id is None:
        row = conn.execute("SELECT COUNT(*) FROM impressions").fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) FROM impressions WHERE agent_id = ?", (str(agent_id),)
        ).fetchone()
    return int(row[0]) if row else 0


# ---------------------------------------------------------------------------
# conversation layer (messages)
# ---------------------------------------------------------------------------


def add_message(
    conn: sqlite3.Connection,
    session: str,
    role: str,
    content: str,
    created_at: int | None = None,
) -> int:
    """Append one dialogue turn to ``messages``; returns its id.

    The dialogue layer is the verbatim truth source: content is stored as
    given (no redaction, no splitting).  Empty session/role or content raises
    :class:`ValueError`.
    """
    session = str(session or "").strip()
    role = str(role or "").strip().lower()
    if not session:
        raise ValueError("message session must not be empty")
    if not role:
        raise ValueError("message role must not be empty")
    if content is None or not str(content).strip():
        raise ValueError("message content must not be empty")
    ts = int(created_at) if created_at is not None else int(time.time())
    cur = conn.execute(
        "INSERT INTO messages(session, role, content, created_at) VALUES (?, ?, ?, ?)",
        (session, role, str(content), ts),
    )
    conn.commit()
    return int(cur.lastrowid)


def recent_messages(
    conn: sqlite3.Connection,
    session: str | None = None,
    limit: int = 20,
) -> list[dict]:
    """Most recent messages first (optionally only one session).

    ``limit`` is clamped to ``1..500``.
    """
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = 20
    n = max(1, min(500, n))
    if session is None:
        rows = conn.execute(
            "SELECT id, session, role, content, created_at FROM messages "
            "ORDER BY id DESC LIMIT ?",
            (n,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, session, role, content, created_at FROM messages "
            "WHERE session = ? ORDER BY id DESC LIMIT ?",
            (str(session), n),
        ).fetchall()
    return [_row_dict(r) for r in rows]


def count_messages(conn: sqlite3.Connection, session: str | None = None) -> int:
    """Number of stored messages (all sessions, or one)."""
    if session is None:
        row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session = ?", (str(session),)
        ).fetchone()
    return int(row[0]) if row else 0

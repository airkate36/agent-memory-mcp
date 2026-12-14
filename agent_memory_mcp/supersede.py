"""Supersede chains: an old memory points at the new one that replaced it.

``impressions.status = 'superseded'`` and ``impressions.superseded_by = <new id>``
mark the old row; the new row stays ``active``.  Zero or one successor per row;
each link must stay inside one ``agent_id``.  Functions return ``"ok"`` or a
short Chinese error string (nothing is raised for normal error paths), except
:func:`chain` which simply returns what it can walk.

A superseded row is never deleted: it stays queryable through the chain and
through the audit trail.
"""

from __future__ import annotations

from . import events as _events
from . import store


OK = "ok"

_ERR_OLD = "旧条目不存在"
_ERR_SELF = "不能取代自己"
_ERR_NEW = "新条目不存在"
_ERR_CROSS = "新旧条目属于不同的 agent，不能建立取代链"


def info(conn, imp_id: int) -> dict | None:
    """Compact view of one row, or ``None`` if it does not exist."""
    row = store.get_impression(conn, imp_id)
    if row is None:
        return None
    return {
        "id": row["id"],
        "agent_id": row["agent_id"],
        "text": row["text"],
        "status": row["status"],
        "created_at": row["created_at"],
        "superseded_by": row.get("superseded_by"),
    }


def mark(conn, old_id: int, new_id: int, events_path=None) -> str:
    """Mark ``old_id`` as superseded by ``new_id``; returns ``"ok"`` or an error."""
    try:
        old_id, new_id = int(old_id), int(new_id)
    except (TypeError, ValueError):
        return _ERR_OLD
    old = store.get_impression(conn, old_id)
    if old is None:
        return _ERR_OLD
    if old_id == new_id:
        return _ERR_SELF
    new = store.get_impression(conn, new_id)
    if new is None:
        return _ERR_NEW
    if old["agent_id"] != new["agent_id"]:
        return _ERR_CROSS
    already = old.get("superseded_by")
    if already is not None and old.get("status") == "superseded":
        if int(already) == new_id:
            return OK
        return f"#{old_id} 已经被 #{already} 取代，不能改指向 #{new_id}"
    if old.get("status") not in store.VISIBLE_STATUSES:
        return f"#{old_id} 当前状态是 {old.get('status')}，只有 active/faded 的条目能被取代"
    try:
        store.set_superseded(conn, old_id, new_id, events_path=events_path)
    except store.StoreError as exc:
        return str(exc)
    return OK


def undo(conn, old_id: int, events_path=None) -> str:
    """Re-activate a superseded row (``"ok"`` or an error string)."""
    row = store.get_impression(conn, old_id)
    if row is None:
        return "条目不存在"
    if row.get("status") != "superseded":
        return f"#{old_id} 没有被取代"
    conn.execute(
        "UPDATE impressions SET status = 'active', superseded_by = NULL WHERE id = ?",
        (int(old_id),),
    )
    conn.commit()
    _events.log(
        "restore",
        ids=[int(old_id)],
        by="agent",
        source=row.get("source"),
        detail={"from": "superseded", "to": "active"},
        note="undo supersede",
        path=events_path,
    )
    return OK


def chain(conn, imp_id: int) -> list[dict]:
    """Walk the chain containing ``imp_id`` and return rows oldest → newest.

    Backward: a row whose ``superseded_by`` is the current row (same agent).
    Forward: the current row's ``superseded_by``.  A visited set guards against
    cycles and dangling links simply end the walk.  Returns ``[]`` if unknown.
    """
    start = store.get_impression(conn, imp_id)
    if start is None:
        return []
    # --- walk backward to the oldest ancestor -------------------------------
    seen_back = {int(start["id"])}
    first = start
    while True:
        prev = conn.execute(
            "SELECT * FROM impressions WHERE superseded_by = ? AND agent_id = ? "
            "ORDER BY id ASC LIMIT 1",
            (int(first["id"]), first["agent_id"]),
        ).fetchone()
        if prev is None or int(prev["id"]) in seen_back:
            break
        first = dict(prev)
        seen_back.add(int(first["id"]))
    # --- walk forward to the newest successor -------------------------------
    visited = {int(first["id"])}
    rows = [first]
    cur = first
    while cur.get("superseded_by") is not None:
        try:
            nxt_id = int(cur["superseded_by"])
        except (TypeError, ValueError):
            break
        if nxt_id in visited:
            break
        nxt = store.get_impression(conn, nxt_id)
        if nxt is None or int(nxt["id"]) in visited:
            break
        if nxt["agent_id"] != first["agent_id"]:
            break
        rows.append(nxt)
        visited.add(int(nxt["id"]))
        cur = nxt
    return rows


def render_chain(rows: list[dict]) -> str:
    """Readable multi-line chain: oldest first, ``→`` prefix on later entries."""
    if not rows:
        return "（没有取代链）"
    out: list[str] = []
    for index, row in enumerate(rows):
        prefix = "→ " if index else "  "
        suffix = "（最新）" if index == len(rows) - 1 else ""
        out.append(
            f"{prefix}#{row['id']} [{row.get('status', '')}] "
            f"{row.get('created_at', '')}  {row.get('text', '')}{suffix}"
        )
    return "\n".join(out)

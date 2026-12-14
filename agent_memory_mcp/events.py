"""Append-only JSONL audit trail for memory lifecycle events.

Every event is one JSON object per line in ``$AGENT_MEMORY_HOME/events.jsonl``::

    {"ts": "2026-01-02T03:04:05+08:00", "epoch": 1767...,
     "kind": "add", "ids": [7], "by": "agent", "source": "mcp",
     "detail": {"text": "..."}, "note": ""}

Kinds: add / status / text / keywords / owner / delete / restore / import /
slot / note.  Unknown kinds are tolerated on read (forward compatibility) but
:func:`log` only accepts :data:`KINDS`.

* Writing is best-effort: any filesystem/encoding error is swallowed and
  ``None`` is returned, so audit failures never break a memory write.
* The log rotates to ``events-YYYYMM.jsonl`` once the active file exceeds
  :data:`MAX_BYTES` (4 MB); on a name collision a timestamp suffix is added.
* Reads merge rotated volumes oldest → newest followed by the active file,
  skip malformed lines, and never return more than :data:`READ_CAP` events.
* ``by`` is lower-cased ("agent" / "operator" / "user" / ...), ``source`` is
  lower-cased when present; ``detail`` is a JSON-serialisable dict and
  ``note`` is truncated to 200 chars.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import time
from datetime import datetime, timezone

from . import config
from . import sensitive

KINDS = (
    "add",
    "status",
    "text",
    "keywords",
    "owner",
    "delete",
    "restore",
    "import",
    "supersede",
    "slot",
    "note",
)

#: Rotate the active file once it grows beyond this size (bytes).
MAX_BYTES = 4 * 1024 * 1024
#: Default number of events returned by :func:`read` / :func:`tail`.
DEFAULT_LIMIT = 1000
#: Hard upper bound on events returned by one read.
READ_CAP = 5000
#: Max length of the ``note`` field.
NOTE_MAX = 200

#: Structural episode-id fields in ``detail`` whose generated ids are kept
#: verbatim.  A generated id (``ep-20261215-065032-slug``) looks like a card
#: number to the secret detector because of its timestamp; redacting it would
#: break traceability.  Anything not matching the generated-id grammar still
#: goes through full redaction.
PLAIN_DETAIL_KEYS = frozenset({"episode", "old_id", "new_id"})
_PLAIN_ID_RE = re.compile(r"^ep-\d{8}-\d{6}-[A-Za-z0-9._-]{1,160}$")


def _now_fields() -> tuple[str, int]:
    now = datetime.now(timezone.utc).astimezone()
    return now.isoformat(timespec="seconds"), int(now.timestamp())


def _path(path=None) -> pathlib.Path:
    return pathlib.Path(path) if path is not None else config.events_path()


def _rotate_if_needed(p: pathlib.Path) -> None:
    try:
        if not p.exists() or p.stat().st_size <= MAX_BYTES:
            return
    except OSError:
        return
    month = datetime.now(timezone.utc).astimezone().strftime("%Y%m")
    target = p.with_name(f"{p.stem}-{month}{p.suffix or '.jsonl'}")
    if target.exists():
        stamp = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d-%H%M%S")
        target = p.with_name(f"{p.stem}-{month}-{stamp}{p.suffix or '.jsonl'}")
        n = 2
        while target.exists():
            target = p.with_name(
                f"{p.stem}-{month}-{stamp}-{n}{p.suffix or '.jsonl'}"
            )
            n += 1
    os.replace(p, target)


def _sanitize_value(value):
    """Redact every string inside a JSON-like detail value (recursively)."""
    if isinstance(value, str):
        return sensitive.redact(value)[0]
    if isinstance(value, dict):
        return {str(k): _sanitize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(v) for v in value]
    return value


def log(
    kind: str,
    ids=None,
    by: str = "agent",
    source=None,
    detail: dict | None = None,
    note: str = "",
    path=None,
) -> dict | None:
    """Append one event; returns it, or ``None`` when it could not be written.

    Never raises for filesystem/serialisation problems.  Raises ``ValueError``
    only for a kind outside :data:`KINDS`.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown event kind: {kind!r}")
    ts, epoch = _now_fields()
    if isinstance(ids, (int, str)):
        ids = [ids]
    clean_ids: list[int] = []
    for item in ids or []:
        try:
            clean_ids.append(int(item))
        except (TypeError, ValueError):
            continue
    clean_detail: dict = {}
    if isinstance(detail, dict):
        for key, value in detail.items():
            if (
                key in PLAIN_DETAIL_KEYS
                and isinstance(value, str)
                and _PLAIN_ID_RE.match(value)
            ):
                clean_detail[str(key)] = value
                continue
            value = _sanitize_value(value)
            try:
                json.dumps(value, ensure_ascii=False, default=str)
                clean_detail[str(key)] = value
            except (TypeError, ValueError):
                clean_detail[str(key)] = sensitive.redact(str(value))[0]
    clean_note = sensitive.redact(str(note or ""))[0][:NOTE_MAX]
    event = {
        "ts": ts,
        "epoch": epoch,
        "kind": kind,
        "ids": clean_ids,
        "by": str(by or "agent").strip().lower() or "agent",
        "source": (str(source).strip().lower() or None) if source is not None else None,
        "detail": clean_detail,
        "note": clean_note,
    }
    try:
        p = _path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed(p)
        with p.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        return event
    except Exception:  # noqa: BLE001 - audit trail is best-effort
        return None


def _volumes(path=None) -> list[pathlib.Path]:
    """Rotated volumes oldest → newest, then the active file (if it exists)."""
    p = _path(path)
    parent, stem, suffix = p.parent, p.stem, p.suffix or ".jsonl"
    rotated: list[pathlib.Path] = []
    try:
        for item in parent.glob(f"{stem}-*{suffix}"):
            if item.is_file() and item != p:
                rotated.append(item)
    except OSError:
        rotated = []
    # Within a month the un-suffixed "events-YYYYMM.jsonl" is the oldest
    # rotated volume; later rotations of the same month carry "-YYYYMMDD-HHMMSS"
    # (optionally "-N") suffixes.  A plain name sort would put the hyphenated
    # names before the dotted ".jsonl" one and break chronological reads.
    prefix_len = len(stem) + 1
    rotated.sort(
        key=lambda item: (
            item.name[prefix_len : -len(suffix)].count("-"),
            item.name[prefix_len : -len(suffix)],
        )
    )
    volumes = rotated
    try:
        if p.exists():
            volumes.append(p)
    except OSError:
        pass
    return volumes


def _iter_events(path=None):
    for volume in _volumes(path):
        try:
            with volume.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    if isinstance(event, dict):
                        yield event
        except OSError:
            continue


def read(path=None, limit: int = DEFAULT_LIMIT) -> list[dict]:
    """Return up to ``limit`` events in chronological order (capped at 5000)."""
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = DEFAULT_LIMIT
    if n <= 0:
        return []
    n = min(n, READ_CAP)
    return list(_iter_events(path))[-n:]


def tail(limit: int = 20, imp_id: int | None = None, kind: str | None = None, path=None) -> list[dict]:
    """Most recent events, optionally filtered by impression id / kind."""
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = 20
    if n <= 0:
        n = None  # no limit (history mode), capped by READ_CAP
    out: list[dict] = []
    target = int(imp_id) if imp_id is not None else None
    for event in _iter_events(path):
        if kind is not None and event.get("kind") != kind:
            continue
        if target is not None:
            ids = event.get("ids") or []
            try:
                if target not in [int(i) for i in ids]:
                    continue
            except (TypeError, ValueError):
                continue
        out.append(event)
    if len(out) > READ_CAP:
        out = out[-READ_CAP:]
    if n is not None:
        out = out[-n:]
    return out


def history(imp_id: int, path=None) -> list[dict]:
    """All recorded events touching ``imp_id``, oldest first."""
    return tail(limit=0, imp_id=imp_id, path=path)


def render(rows: list[dict]) -> str:
    """Human-readable one-line-per-event rendering.

    Content-bearing detail fields (``text``, ``title`` and the ``from``/``to``
    status fields) are always replaced by ``（已隐去）`` so the audit trail can
    never be used to read back what the read gate protects.
    """
    masked = ("text", "title", "from", "to")
    lines: list[str] = []
    for event in rows or []:
        if not isinstance(event, dict):
            continue
        ids = event.get("ids") or []
        id_text = ",".join(f"#{i}" for i in ids) if ids else "-"
        parts = [str(event.get("ts", "")), str(event.get("kind", "")), id_text]
        if event.get("by"):
            parts.append(f"by={event['by']}")
        if event.get("source"):
            parts.append(f"source={event['source']}")
        detail = event.get("detail") or {}
        if isinstance(detail, dict):
            for key in sorted(detail):
                value = detail[key]
                if key in masked:
                    parts.append(f"{key}=（已隐去）")
                else:
                    parts.append(f"{key}={value}")
        if event.get("note"):
            parts.append(f"note={event['note']}")
        lines.append(" ".join(parts))
    return "\n".join(lines)

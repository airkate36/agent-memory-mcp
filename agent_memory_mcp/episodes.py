"""Episodes (卷宗): long-form markdown records with simple front matter.

An episode is one curated conclusion written to
``<episodes_dir>/<id>.md``::

    ---
    id: ep-20260102-030405-deploy-rollback
    title: 部署回滚结论
    created_at: 2026-01-02T03:04:05+08:00
    agent_id: default
    owner: operator
    importance: 0.8
    keywords: deploy, rollback, 回滚
    sources: 12, 15
    lesson: 回滚前先确认旧版本产物仍可拉取
    status: active
    superseded_by:
    superseded_at:
    archive_reason:
    ---

    Body markdown ...

Public API: :func:`save`, :func:`read`, :func:`list`, :func:`search`,
:func:`archive`, :func:`mark_superseded`
(aliases: ``create``, ``get``, ``list_episodes``, ``search_episodes``).
``list`` intentionally shadows the builtin inside this module at runtime;
internal code therefore avoids the builtin entirely.

Design choices
--------------
* **Front matter is intentionally minimal**: ``key: value`` lines only (no
  nested YAML, anchors or multi-line scalars) parsed with the standard
  library only.  Missing/malformed headers yield defaults; unreadable files
  are skipped by :func:`list` rather than raising.
* **Filenames are ids**: ``<id>.md`` with ids limited to ASCII
  ``[A-Za-z0-9._-]+``.  Generated ids look like
  ``ep-YYYYMMDD-HHMMSS-<slug>`` (ASCII slug; non-ASCII titles → ``episode``)
  and get a ``-2``/``-3`` suffix on collision.  ``save`` with an existing
  explicit id overwrites that episode (keeping its original ``created_at``
  unless a new one is given).
* **Sensitive content never lands on disk**: title, lesson and body pass
  through :func:`agent_memory_mcp.sensitive.redact` before writing; hits are
  reported back as ``redacted`` in the returned metadata.
* **Episodes are plain files**, nothing here touches SQLite.  ``sources``
  lists impression ids the episode was distilled from (advisory only; the
  impressions are not modified).
* **Search reuses** :func:`agent_memory_mcp.recall.recall` over title + body +
  lesson, weighted by ``importance``; ``owner``/``agent_id`` filters are exact.
* Dates: ``created_at`` is an ISO-8601 string; when omitted the current local
  time with UTC offset is written.
* **Lifecycle**: ``status`` is ``active`` / ``archived`` / ``superseded``.
  Older files without these fields are read as ``active``.  Archived and
  superseded episodes keep their file and body for traceability but are
  excluded from :func:`search` and from the default :func:`list`.
  Overwriting an id with :func:`save` resets it to ``active`` and clears the
  supersede/archive fields.
"""

from __future__ import annotations

import math
import os
import pathlib
import re
from datetime import datetime, timezone

from . import config
from . import quiet
from . import recall
from . import sensitive

_ID_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_ASCII_SLUG = re.compile(r"[^a-z0-9]+")
_FRONT_KEYS = (
    "id",
    "title",
    "created_at",
    "agent_id",
    "owner",
    "importance",
    "keywords",
    "sources",
    "lesson",
    "status",
    "superseded_by",
    "superseded_at",
    "archive_reason",
)
#: Episode lifecycle statuses stored in front matter.
STATUSES = ("active", "archived", "superseded")
#: Status filter values accepted by :func:`list` (``all`` disables filtering).
LIST_STATUSES = STATUSES + ("all",)
_NON_STR_SEQ = (tuple, set, frozenset)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _normalize_status(value) -> str:
    name = str(value or "").strip().lower()
    return name or "active"


def slugify(text: str) -> str:
    """ASCII slug for a title; non-ASCII titles fall back to empty (→ "episode")."""
    slug = _ASCII_SLUG.sub("-", str(text or "").lower()).strip("-")
    return slug[:40].strip("-")


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"[,，]", str(value or "")) if item.strip()]


def _as_sequence(value):
    """Return a tuple of items for any non-string iterable; else (value,)."""
    if isinstance(value, _NON_STR_SEQ) or (
        hasattr(value, "__iter__") and not isinstance(value, (str, bytes, dict))
    ):
        return tuple(value)
    return (value,)


def parse(text: str) -> tuple[dict, str]:
    """Split ``---`` front matter from the body; lenient (never raises)."""
    if not isinstance(text, str):
        return {}, ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    meta: dict = {}
    if lines and lines[0].strip() == "---":
        end = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end = i
                break
        if end is not None:
            for line in lines[1:end]:
                if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
                    continue
                key, _, value = line.partition(":")
                key = key.strip().lower()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                meta[key] = value
            return meta, "\n".join(lines[end + 1 :]).lstrip("\n")
    return meta, text


def _as_int_list(value) -> list[int]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        items = _split_csv(value)
    else:
        items = _as_sequence(value)
    out: list[int] = []
    for item in items:
        try:
            out.append(int(str(item).strip().lstrip("#")))
        except (TypeError, ValueError):
            continue
    return out


def _as_str_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return _split_csv(value)
    if is_sequence(value):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value)]


def is_sequence(value) -> bool:
    """True for non-string iterables (does not use the shadowed builtin)."""
    return isinstance(value, _NON_STR_SEQ) or (
        hasattr(value, "__iter__") and not isinstance(value, (str, bytes, dict))
    )


def _as_float(value, default: float = 0.5) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(v):
        return default
    return min(1.0, max(0.0, v))


def _iso_to_epoch(value: str) -> int:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _clean_keywords(values) -> tuple[list[str], list]:
    """Redact every tag, trim, drop empties/duplicates; also return redaction hits."""
    out: list[str] = []
    hits: list = []
    for item in values:
        token, item_hits = sensitive.redact(str(item))
        token = token.strip()
        hits.extend(item_hits)
        if token and token not in out:
            out.append(token)
    return out, hits


def _meta_from(raw: dict, episode_id: str, path: pathlib.Path | None = None) -> dict:
    keywords, _keyword_hits = _clean_keywords(_as_str_list(raw.get("keywords")))
    return {
        "id": str(raw.get("id") or episode_id),
        "title": sensitive.redact(str(raw.get("title") or ""))[0],
        "created_at": str(raw.get("created_at") or ""),
        "agent_id": str(raw.get("agent_id") or "default"),
        "owner": str(raw.get("owner") or "operator"),
        "importance": _as_float(raw.get("importance"), 0.5),
        "keywords": keywords,
        "sources": _as_int_list(raw.get("sources")),
        "lesson": sensitive.redact(str(raw.get("lesson") or ""))[0],
        "status": _normalize_status(raw.get("status")),
        "superseded_by": str(raw.get("superseded_by") or "").strip(),
        "superseded_at": str(raw.get("superseded_at") or "").strip(),
        "archive_reason": sensitive.redact(str(raw.get("archive_reason") or ""))[0],
        "path": str(path) if path is not None else "",
    }


def _quote(value) -> str:
    text = " ".join(str(value if value is not None else "").replace("\n", " ").split())
    if ": " in text or text[:1] in ("'", '"', "#", "-", "[", "{", "&", "*", "!", "|", ">"):
        text = '"' + text.replace('"', "'") + '"'
    return text


def render(meta: dict, body: str) -> str:
    """Render episode markdown (front matter + blank line + body + newline)."""
    lines = ["---"]
    for key in _FRONT_KEYS:
        value = meta.get(key, "")
        if key == "keywords":
            value = ", ".join(_clean_keywords(_as_str_list(value))[0])
        elif key == "sources":
            value = ", ".join(str(i) for i in _as_int_list(value))
        elif key == "importance":
            value = _as_float(value, 0.5)
        elif key == "status":
            value = _normalize_status(value)
        lines.append(f"{key}: {_quote(value)}")
    lines.append("---")
    lines.append("")
    text = str(body or "").strip()
    return "\n".join(lines) + "\n" + text + "\n"


def _episode_dir(episodes_dir=None) -> pathlib.Path:
    return pathlib.Path(episodes_dir) if episodes_dir is not None else config.episodes_dir()


def _episode_files(episodes_dir=None) -> list[pathlib.Path]:
    directory = _episode_dir(episodes_dir)
    try:
        return sorted(p for p in directory.glob("*.md") if p.is_file())
    except OSError:
        return []


def _load_file(p: pathlib.Path) -> dict | None:
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        quiet.note(f"agent_memory_mcp.episodes._load_file({p.name})", exc)
        return None
    raw, body = parse(text)
    meta = _meta_from(raw, p.stem, p)
    meta["_epoch"] = _iso_to_epoch(meta["created_at"])
    meta["_body"] = body
    return meta


def _public(meta: dict) -> dict:
    out = dict(meta)
    out["body"] = sensitive.redact(str(out.pop("_body", "") or ""))[0]
    out["epoch"] = out.pop("_epoch", 0)
    return out


def _valid_id(eid: str) -> bool:
    if not isinstance(eid, str) or not _ID_SAFE.match(eid) or eid in (".", ".."):
        return False
    # Windows reserves device names regardless of extension, case-insensitively.
    base = eid.split(".", 1)[0].rstrip(" ").upper()
    return base not in _WINDOWS_RESERVED


def _generate_id(directory: pathlib.Path, title: str) -> str:
    now = datetime.now(timezone.utc).astimezone()
    slug = slugify(title) or "episode"
    base = f"ep-{now.strftime('%Y%m%d-%H%M%S')}-{slug}"
    eid = base
    n = 2
    while (directory / f"{eid}.md").exists():
        eid = f"{base}-{n}"
        n += 1
    return eid


def _event_path(episodes_dir=None, events_path=None) -> pathlib.Path:
    if events_path is not None:
        return pathlib.Path(events_path)
    if episodes_dir is None:
        return config.events_path()
    return _episode_dir(episodes_dir).parent / "events.jsonl"


def _log_event(kind: str, detail: dict, *, episodes_dir=None, events_path=None) -> None:
    """Best-effort audit event for episode lifecycle changes."""
    try:
        from . import events as _events

        _events.log(
            kind,
            ids=[],
            by="agent",
            source="episode",
            detail=detail,
            path=_event_path(episodes_dir, events_path),
        )
    except Exception:  # noqa: BLE001 - audit is best-effort
        pass


def _write_file(p: pathlib.Path, meta: dict, body: str) -> None:
    """Write rendered episode atomically (temp file in the same directory)."""
    text = render(meta, body)
    tmp = p.with_name(p.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, p)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _load_for_update(episode_id, episodes_dir=None) -> tuple[pathlib.Path, dict] | None:
    eid = str(episode_id or "").strip()
    if not _valid_id(eid):
        return None
    p = _episode_dir(episodes_dir) / f"{eid}.md"
    if not p.is_file():
        return None
    loaded = _load_file(p)
    if loaded is None:
        return None
    return p, _public(loaded)


def save(
    episode_id: str | None = None,
    title: str = "",
    body: str = "",
    *,
    episodes_dir=None,
    agent_id: str = "default",
    owner: str = "operator",
    importance: float = 0.8,
    keywords=None,
    sources=None,
    lesson: str = "",
    created_at: str | None = None,
    record_event: bool = True,
) -> dict:
    """Write an episode markdown file; returns its metadata (including ``body``).

    * ``episode_id`` omitted/empty → generated ``ep-...`` id.  An explicit id
      that already exists overwrites that episode (its original ``created_at``
      is kept unless ``created_at`` is given).
    * Empty title defaults to the first body line (truncated to 40 chars), or
      ``"episode"``.  Empty body raises :class:`ValueError`.
    * Title, lesson and body are redacted before anything is written.
    """
    if title is None:
        title = ""
    if body is None:
        body = ""
    title = str(title).strip()
    body = str(body)
    if not body.strip():
        raise ValueError("episode body must not be empty")
    if not title:
        first_line = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
        title = first_line[:40] or "episode"
    title_clean, title_hits = sensitive.redact(title)
    body_clean, body_hits = sensitive.redact(body)
    lesson_clean, lesson_hits = sensitive.redact(str(lesson or ""))
    keywords_clean, keyword_hits = _clean_keywords(_as_str_list(keywords))
    hits = tuple(title_hits) + tuple(body_hits) + tuple(lesson_hits) + tuple(keyword_hits)
    title_clean = " ".join(title_clean.split()) or "episode"
    if episode_id:
        candidate = str(episode_id).strip()
        if not _valid_id(candidate):
            raise ValueError(f"invalid episode id: {candidate!r}")
    directory = _episode_dir(episodes_dir)
    directory.mkdir(parents=True, exist_ok=True)
    old_created = ""
    old_meta: dict = {}
    if episode_id:
        eid = str(episode_id).strip()
        existing = directory / f"{eid}.md"
        if existing.is_file():
            prev = _load_file(existing)
            if prev is not None:
                old_created = prev.get("created_at", "")
                old_meta = prev
    else:
        eid = _generate_id(directory, title_clean)
    meta = {
        "id": eid,
        "title": title_clean,
        "created_at": created_at
        or old_created
        or _now_iso(),
        "agent_id": str(agent_id or "default"),
        "owner": str(owner or "operator").strip().lower() or "operator",
        "importance": _as_float(importance, 0.8),
        "keywords": keywords_clean,
        "sources": _as_int_list(sources),
        "lesson": lesson_clean,
    }
    p = directory / f"{eid}.md"
    _write_file(p, meta, body_clean)
    if record_event:
        try:
            from . import events as _events

            event_path = (
                config.events_path()
                if episodes_dir is None
                else directory.parent / "events.jsonl"
            )
            _events.log(
                "slot",
                ids=meta["sources"],
                by="agent",
                source="episode",
                detail={
                    "episode": eid,
                    "title": title_clean[:80],
                    "episode_owner": meta["owner"],
                    "overwrite": bool(old_meta),
                },
                path=event_path,
            )
        except Exception:  # noqa: BLE001 - audit is best-effort
            pass
    loaded = _load_file(p)
    if loaded is None:  # pragma: no cover - file was just written
        loaded = _meta_from(meta, eid, p)
        loaded["_epoch"] = _iso_to_epoch(meta["created_at"])
        loaded["_body"] = body_clean
    result = _public(loaded)
    if hits:
        result["redacted"] = sensitive.summary(hits)
    return result


def read(episode_id: str, episodes_dir=None) -> dict | None:
    """Load one episode by id (path-traversal safe); ``None`` if absent."""
    eid = str(episode_id or "").strip()
    if not _valid_id(eid):
        return None
    p = _episode_dir(episodes_dir) / f"{eid}.md"
    if not p.is_file():
        return None
    meta = _load_file(p)
    return _public(meta) if meta is not None else None


def list(episodes_dir=None, status="active") -> list[dict]:
    """Readable episodes, newest first (invalid/unreadable files skipped).

    ``status`` defaults to ``"active"`` so archived/superseded episodes are
    hidden unless explicitly requested.  Accepts one of ``active`` /
    ``archived`` / ``superseded`` / ``all`` (or a sequence of statuses);
    ``None`` / ``"all"`` disables filtering.
    """
    if status is None:
        wanted = None
    elif isinstance(status, str):
        name = status.strip().lower()
        if name in ("", "all"):
            wanted = None
        else:
            names = [part.strip() for part in name.split(",") if part.strip()]
            invalid = [part for part in names if part not in STATUSES and part != "all"]
            if invalid:
                raise ValueError(
                    f"unknown episode status: {invalid[0]!r} "
                    f"(expected {'/'.join(LIST_STATUSES)})"
                )
            wanted = None if "all" in names else frozenset(names)
    elif is_sequence(status):
        names = [str(part).strip().lower() for part in status if str(part).strip()]
        invalid = [part for part in names if part not in STATUSES and part != "all"]
        if invalid:
            raise ValueError(
                f"unknown episode status: {invalid[0]!r} "
                f"(expected {'/'.join(LIST_STATUSES)})"
            )
        wanted = None if not names or "all" in names else frozenset(names)
    else:
        raise ValueError("status must be a string or a sequence of statuses")
    items: list[dict] = []
    for p in _episode_files(episodes_dir):
        meta = _load_file(p)
        if meta is None:
            continue
        if wanted is not None and _normalize_status(meta.get("status")) not in wanted:
            continue
        items.append(_public(meta))
    items.sort(key=lambda m: (m.get("created_at", ""), m.get("id", "")), reverse=True)
    return items


def archive(
    episode_id: str,
    reason: str = "",
    *,
    episodes_dir=None,
    record_event: bool = True,
    events_path=None,
) -> dict | None:
    """Archive an active episode (soft delete: body and file are kept).

    Returns the updated episode, or ``None`` when the id does not exist.
    Raises :class:`ValueError` when the episode is not ``active``.
    """
    found = _load_for_update(episode_id, episodes_dir)
    if found is None:
        return None
    p, meta = found
    current = _normalize_status(meta.get("status"))
    if current != "active":
        raise ValueError(f"only active episodes can be archived (status={current})")
    reason_clean = sensitive.redact(str(reason or ""))[0].strip()[:200]
    meta.update(
        status="archived",
        archive_reason=reason_clean,
        superseded_by="",
        superseded_at="",
    )
    _write_file(p, meta, str(meta.get("body", "")))
    if record_event:
        _log_event(
            "status",
            {
                "episode": p.stem,
                "status": "archived",
                "reason": reason_clean,
            },
            episodes_dir=episodes_dir,
            events_path=events_path,
        )
    # The write already succeeded atomically; a concurrent edit/delete between
    # write and reload must not make callers roll back as if it had failed.
    return read(p.stem, episodes_dir=episodes_dir) or meta


def mark_superseded(
    episode_id: str,
    new_id: str,
    *,
    at: str | None = None,
    episodes_dir=None,
    record_event: bool = True,
    events_path=None,
) -> dict | None:
    """Mark an active episode as superseded by ``new_id`` (file/body kept).

    Returns the updated episode, or ``None`` when ``episode_id`` does not
    exist.  Raises :class:`ValueError` when the old episode is not ``active``,
    when ``new_id`` is invalid, or when the replacement file does not exist.
    """
    found = _load_for_update(episode_id, episodes_dir)
    if found is None:
        return None
    p, meta = found
    current = _normalize_status(meta.get("status"))
    if current != "active":
        raise ValueError(f"only active episodes can be superseded (status={current})")
    target = str(new_id or "").strip()
    if not _valid_id(target) or target == meta.get("id"):
        raise ValueError(f"invalid replacement episode id: {new_id!r}")
    directory = _episode_dir(episodes_dir)
    if not (directory / f"{target}.md").is_file():
        raise ValueError(f"replacement episode not found: {target}")
    stamp = str(at).strip() if at else _now_iso()
    meta.update(
        status="superseded",
        superseded_by=target,
        superseded_at=stamp,
        archive_reason="",
    )
    _write_file(p, meta, str(meta.get("body", "")))
    if record_event:
        _log_event(
            "supersede",
            {
                "episode": p.stem,
                "old_id": p.stem,
                "new_id": target,
            },
            episodes_dir=episodes_dir,
            events_path=events_path,
        )
    return read(p.stem, episodes_dir=episodes_dir) or meta


def search(
    query: str,
    limit: int = 5,
    *,
    episodes_dir=None,
    owner: str | None = None,
    agent_id: str | None = None,
    min_score: float = 0.3,
) -> list[tuple[float, dict]]:
    """Rank episodes against ``query`` with the shared bigram recall scorer.

    Returns ``[(score, episode), ...]`` best first.  ``owner`` / ``agent_id``
    are exact-match filters applied before scoring.
    """
    episodes = list(episodes_dir, status="active")
    if owner is not None:
        episodes = [e for e in episodes if e.get("owner") == owner]
    if agent_id is not None:
        episodes = [e for e in episodes if e.get("agent_id") == agent_id]
    if not episodes or not str(query or "").strip():
        return []
    rows: list[dict] = []
    by_id: dict[int, dict] = {}
    for idx, ep in enumerate(episodes, 1):
        rows.append(
            {
                "id": idx,
                "text": "\n".join(
                    part
                    for part in (ep.get("title", ""), ep.get("body", ""), ep.get("lesson", ""))
                    if part
                ),
                "weight": max(0.05, float(ep.get("importance") or 0.5)),
                "keywords": ", ".join(ep.get("keywords") or []),
                "created_at": int(ep.get("epoch") or 0),
            }
        )
        by_id[idx] = ep
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = 5
    n = max(1, min(50, n))
    ranked = recall.recall(rows, query, top_k=n, min_score=float(min_score))
    return [(score, by_id[int(row["id"])]) for score, row in ranked]


def render_episode_text(ep: dict) -> str:
    """Markdown-ish full text of one episode (front-matter-free view)."""
    parts = [f"# {ep.get('title', '')}"]
    if ep.get("lesson"):
        parts.append(f"\n**结论：** {ep['lesson']}")
    parts.append("\n" + str(ep.get("body", "")).strip())
    return "\n".join(parts)


#: Compatibility aliases (older names used during development).
create = save
get = read
list_episodes = list
search_episodes = search

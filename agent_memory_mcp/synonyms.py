"""Optional query expansion via a user-supplied ``synonyms.json``.

The package ships with **no** synonym groups; there are no built-in personal,
regional or organisation-specific terms.  A user who wants expansion creates
``synonyms.json`` in the data directory (``$AGENT_MEMORY_HOME/synonyms.json``)::

    {
      "groups": [
        ["deploy", "release", "上线", "发布"],
        ["coffee", "咖啡"]
      ]
    }

A bare JSON list of groups (``[["a", "b"], ["c", "d"]]``) is also accepted.
If the file is missing, unreadable, malformed or empty, expansion simply
returns no extra terms.

``expand(query, groups=None)``: when ``groups`` is ``None`` the file is loaded;
otherwise the supplied groups are used.  For every group containing a term
that occurs in the query (case-insensitive), the *other* terms of that group
are returned as expansion terms (de-duplicated, order preserved).  Match is
substring-based, which is appropriate for Chinese terms; Latin terms of three
or more characters also match as whole words only, to avoid expanding on
accidental fragments.
"""

from __future__ import annotations

import json
import pathlib

from . import config

#: Default groups when no explicit groups and no synonyms file are given.
DEFAULT_GROUPS: list[list[str]] = []


def _normalize_groups(raw) -> list[list[str]]:
    """Accept ``{"groups": [...]}`` or ``[[...], ...]`` and return clean groups."""
    if isinstance(raw, dict):
        raw = raw.get("groups", [])
    if not isinstance(raw, list):
        return []
    groups: list[list[str]] = []
    for group in raw:
        if not isinstance(group, (list, tuple)):
            continue
        terms: list[str] = []
        for item in group:
            if not isinstance(item, str):
                continue
            term = item.strip().lower()
            if term and term not in terms:
                terms.append(term)
        if len(terms) >= 2:
            groups.append(terms)
    return groups


def load(path=None) -> list[list[str]]:
    """Load synonym groups from ``path`` (default: ``$AGENT_MEMORY_HOME/synonyms.json``)."""
    p = pathlib.Path(path) if path is not None else config.synonyms_path()
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        raw = json.loads(text)
    except (ValueError, TypeError):
        return []
    return _normalize_groups(raw)


def _term_in_query(term: str, query: str) -> bool:
    """Substring match for CJK terms; whole-word match for short Latin terms."""
    if any("\u4e00" <= ch <= "\u9fff" for ch in term):
        return term in query
    if len(term) < 3:
        return False
    # Latin/digit term: require it to stand alone in the query.
    padded = " " + "".join(ch if ch.isalnum() else " " for ch in query) + " "
    return (" " + term + " ") in padded


def expand(q: str, groups: list[list[str]] | None = None) -> list[str]:
    """Return extra query terms for ``q`` according to ``groups``."""
    q = str(q or "").strip().lower()
    if not q:
        return []
    if groups is None:
        groups = load()
    out: list[str] = []
    for group in _normalize_groups(groups):
        if not any(_term_in_query(term, q) for term in group):
            continue
        for term in group:
            if term in q:
                continue
            if term not in out:
                out.append(term)
    return out

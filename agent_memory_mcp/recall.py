"""Chinese bigram + term-frequency/IDF recall scoring.

Given candidate rows (each a dict with at least ``id``, ``text`` and
``weight``; optional ``keywords`` and ``created_at``), rank the rows relevant
to a query without any third-party dependency.

Scoring for one row::

    base   = sum(q_tf[t] * mem_tf[t] * idf[t]) * weight * SCALE / sqrt(mem_tokens)
    bonus  = min(KW_WEIGHT * kw_hits, KW_BONUS_MAX)   if kw_hits >= 1
    fts    = FTS_BOOST * fts_score[id]                (0..1, optional)
    score  = base + bonus + fts

* ``idf = log((N + 1) / (df + 1)) + 1`` (smoothed) down-weights bigrams that
  appear everywhere and stays >= 1.0 even in a one-document store.
* ``SCALE = 2.5`` puts a strong two-character keyword hit in a short memory
  comfortably above the default ``min_score`` of 0.5, while dividing by
  ``sqrt(doc_tokens)`` still favours short, precise memories.
* Keyword bonus: each distinct keyword hitting the query adds ``KW_WEIGHT``
  (0.55), capped at ``KW_BONUS_MAX`` (1.1).  A keyword match alone (0.55)
  therefore clears the default threshold even with zero character overlap;
  an unrelated row gains nothing.  Keywords are matched on token boundaries:
  single characters never count, Chinese terms match as substrings, Latin
  terms of 3+ chars match as whole words.
* Rows scoring below ``min_score`` are dropped (return fewer, never pad).
* ``extra`` words (synonym expansion) enter the query term frequencies at
  ``EXTRA_WEIGHT`` 0.5 -- enough to help recall, never stronger than the
  original query term.
* ``window`` is an optional half-open ``(start, end)`` epoch range; rows with
  no/zero ``created_at`` are always kept.
* ``stats`` (a dict) is filled with ``best``, ``scanned``, ``cov``,
  ``best_content`` and ``terms``.
"""

from __future__ import annotations

import math
import re

from . import quiet  # noqa: F401  (imported so callers can patch quiet.XXX if needed)

CJK = re.compile(r"[\u4e00-\u9fff]+")
WORD = re.compile(r"[A-Za-z0-9]+")

#: Weight of synonym-expansion terms; original query terms weigh 1.0.
EXTRA_WEIGHT = 0.5

#: Score scale applied to the TF-IDF core.
SCALE = 2.5

#: Keyword bonus constants.
KW_WEIGHT = 0.55
KW_MIN_HITS = 1
KW_BONUS_MAX = 1.1

#: Bigrams ignored by the content-coverage metric (not by scoring: idf already
#: dampens them there).
STOP = frozenset({
    "什么", "怎么", "多少", "哪个", "哪一", "是不", "不是", "我的", "你的",
    "我们", "你们", "这个", "那个", "可以", "有没", "没有", "记得", "记不",
    "上次", "今天", "昨天", "明天", "现在", "时候", "一下", "一个",
})


def content_terms(query: str) -> list[str]:
    """Distinct content tokens of the query (>=2 chars, not a stop bigram)."""
    return [t for t in set(tokenize(str(query or ""))) if len(t) >= 2 and t not in STOP]


def tokenize(text: str) -> list[str]:
    """Split text into overlapping CJK bigrams plus lower-cased ASCII words."""
    text = text or ""
    tokens: list[str] = []
    for run in CJK.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    tokens.extend(w.lower() for w in WORD.findall(text))
    return tokens


def _tf(tokens: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for tok in tokens:
        out[tok] = out.get(tok, 0) + 1
    return out


def _keywords(row: dict) -> list[str]:
    """Human tags, comma separated (ASCII or full-width comma), at most 4."""
    raw = str(row.get("keywords") or "").strip()
    if not raw:
        return []
    out = [w.strip().lower() for w in re.split(r"[,，]", raw) if w.strip()]
    return out[:4]


_KW_SPLIT = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")


def _kw_terms(raw: str) -> list[str]:
    """Split one keyword into lower-cased terms on punctuation/whitespace."""
    return [t for t in _KW_SPLIT.split(str(raw or "").lower()) if t]


def _kw_hit(term: str, query: str, q_tokens: set[str], q_words: set[str]) -> bool:
    """Whether a keyword term hits the query, on token boundaries."""
    if len(term) < 2:
        return False
    if term in q_tokens:
        return True
    if CJK.search(term):
        return term in query
    return term in q_words


def _keyword_hits(row: dict, query: str, q_tokens: set[str], q_words: set[str]) -> int:
    """Number of distinct keywords of the row that hit the query."""
    hits = 0
    for kw in _keywords(row):
        if any(_kw_hit(term, query, q_tokens, q_words) for term in _kw_terms(kw)):
            hits += 1
    return hits


def _in_window(row: dict, window: tuple[int, int] | None) -> bool:
    """Whether the row falls in ``window``; rows without a timestamp stay."""
    if not window:
        return True
    try:
        ts = int(row.get("created_at") or 0)
    except (TypeError, ValueError):
        return True
    if ts <= 0:
        return True
    start, end = int(window[0]), int(window[1])
    return start <= ts < end


def recall(
    rows: list[dict],
    query: str,
    top_k: int = 3,
    min_score: float = 0.5,
    fts: dict[int, float] | None = None,
    extra: list[str] | None = None,
    window: tuple[int, int] | None = None,
    stats: dict | None = None,
) -> list[tuple[float, dict]]:
    """Score and rank ``rows``; return ``[(score, row), ...]`` (best first).

    Ties are broken by ascending row id.  ``fts`` is the optional mapping
    ``row_id -> 0..1`` produced by :func:`agent_memory_mcp.fts.scores`.
    """
    query = (query or "").strip()
    if stats is not None:
        stats.clear()
        stats.setdefault("best", 0.0)
        stats.setdefault("scanned", 0)
    if not rows or len(query) < 1:
        return []

    # Local import avoids a module-level cycle: fts imports tokenize from here.
    from . import fts as _fts

    if window:
        rows = [row for row in rows if _in_window(row, window)]
        if not rows:
            return []

    docs = [(row, tokenize(str(row.get("text", "")))) for row in rows]
    total = len(docs)
    df: dict[str, int] = {}
    for _, tokens in docs:
        for tok in set(tokens):
            df[tok] = df.get(tok, 0) + 1

    q_tf = _tf(tokenize(query))
    if extra:
        for word in extra:
            for tok in tokenize(str(word)):
                if not tok:
                    continue
                # Original query terms are never weakened; expansion terms only
                # fill tokens not already present with full weight.
                q_tf[tok] = q_tf.get(tok, 0.0) + (
                    0.0 if tok in q_tf and q_tf[tok] >= 1 else EXTRA_WEIGHT
                )
    q_lower = query.lower()
    q_tokens = set(tokenize(query))
    q_words = set(WORD.findall(q_lower))
    terms = content_terms(query)
    n_terms = len(terms)
    scored: list[tuple[float, dict]] = []
    best = 0.0
    best_cov = 0.0
    best_content = 0.0
    if stats is not None:
        stats["scanned"] = total
    for row, tokens in docs:
        try:
            imp_id = int(row.get("id", 0))
        except (TypeError, ValueError):
            imp_id = 0
        boost = float((fts or {}).get(imp_id, 0.0))
        mem_tf = _tf(tokens)
        raw = 0.0
        for tok, qn in q_tf.items():
            mn = mem_tf.get(tok, 0)
            if not mn:
                continue
            idf = math.log((total + 1) / (1 + df.get(tok, 0))) + 1.0
            raw += qn * mn * idf
        kw_hits = _keyword_hits(row, q_lower, q_tokens, q_words)
        bonus = (
            min(KW_WEIGHT * kw_hits, KW_BONUS_MAX) if kw_hits >= KW_MIN_HITS else 0.0
        )
        # FTS never introduces rows the bigram/keyword score does not support;
        # a fuzzy FTS hit can only strengthen an already-overlapping row.
        if raw <= 0 and bonus <= 0:
            continue
        try:
            weight = float(row.get("weight") or 1.0)
        except (TypeError, ValueError):
            weight = 1.0
        score = (
            raw * weight * SCALE / math.sqrt(len(tokens) or 1)
            + bonus
            + _fts.FTS_BOOST * boost
        )
        if score > best:
            best = score
        if n_terms:
            hit_terms = [t for t in terms if mem_tf.get(t)]
            if hit_terms:
                cov = len(hit_terms) / n_terms
                craw = 0.0
                for tok in hit_terms:
                    craw += mem_tf[tok] * (math.log((total + 1) / (1 + df.get(tok, 0))) + 1.0)
                csc = craw * weight * SCALE / math.sqrt(len(tokens) or 1)
                if cov > best_cov:
                    best_cov = cov
                if csc > best_content:
                    best_content = csc
        if score >= min_score:
            scored.append((round(score, 3), row))

    if stats is not None:
        stats["best"] = round(best, 3)
        stats["cov"] = round(best_cov, 3)
        stats["best_content"] = round(best_content, 3)
        stats["terms"] = n_terms
    scored.sort(key=lambda item: (-item[0], int(item[1].get("id", 0))))
    return scored[:top_k]

"""Sensitive-data gate: redact credentials and identifying numbers before storing.

Impressions are kept long-term and are recalled into model prompts.  A
password, API key, bank card number or ID number written by accident must not
be persisted verbatim.  The scanner is deliberately narrow ("better to miss a
rare format than to block ordinary text") and covers:

- ``key``         ``sk-`` prefixed long tokens (OpenAI/DeepSeek style)
- ``aws``         ``AKIA`` + 16 uppercase alphanumerics
- ``jwt``         ``eyJ...`` three dot-separated segments
- ``private_key`` a full ``-----BEGIN ... PRIVATE KEY-----`` block
- ``password``    ``password: value`` / ``密码：value`` style assignments
- ``card``        13-19 digits (spaces/dashes allowed) that pass the Luhn check
- ``idcard``      18-character ID number with a valid check digit
- ``phone``       mainland China mobile number
- ``passphrase``  ``密码/口令/验证码 是/为 value`` (``验证码`` included here)
- ``address``     a house number followed by room/unit/building markers

``redact()`` replaces each hit with ``《已隐去：<name>》`` and returns the clean
text plus the hit list.  ``scan()`` always covers the **whole** input;
``preview()`` redacts first and only then truncates, so a shortened value can
never expose a credential.  Nothing in this module touches the network.
"""

from __future__ import annotations

import re

#: Hit kind -> display name used in the placeholder.
NAMES = {
    "key": "密钥",
    "aws": "云密钥",
    "jwt": "令牌",
    "private_key": "私钥",
    "password": "密码",
    "card": "卡号",
    "idcard": "身份证",
    "phone": "手机号",
    "passphrase": "口令",
    "code": "验证码",
    "address": "地址",
}

# ASCII boundaries: Python's \b is Unicode-aware, so a key glued to Chinese
# text would have no word boundary there.  Explicit ASCII lookarounds fix it.
_L = r"(?<![A-Za-z0-9])"
_R = r"(?![A-Za-z0-9])"

_RE_KEY = re.compile(_L + r"sk-[A-Za-z0-9_\-]{16,}" + _R)
_RE_AWS = re.compile(_L + r"AKIA[0-9A-Z]{16}" + _R)
_RE_JWT = re.compile(
    _L + r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"
)
# PEM block: from BEGIN to END, tolerating header lines and blank lines.  A
# truncated key without END swallows the following base64 lines (search window
# capped at 8 KiB) so the key body does not remain in the stored text.
_PK_HEAD = r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
_PK_TAIL = r"-----END [A-Z0-9 ]*PRIVATE KEY-----"
_PK_BODY_LINE = r"(?:[A-Za-z0-9+/=]{4,}|[A-Za-z][A-Za-z0-9-]*:[^\r\n]*)"
_PK_LINE = r"[ \t]*(?:\r\n|\n|\r)[ \t]*" + _PK_BODY_LINE + r"?"
_RE_PK = re.compile(
    _PK_HEAD
    + r"(?:[\s\S]{0,8192}?"
    + _PK_TAIL
    + r"|(?:"
    + _PK_LINE
    + r")*(?:[ \t]*[A-Za-z0-9+/=]{4,}[ \t]*)?)"
)
_RE_PW = re.compile(
    r"(?:密码|口令|password|passwd|pwd)\s*[:：=]\s*\S+", re.IGNORECASE
)
_RE_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_RE_PASSPHRASE = re.compile(r"(?:密码|口令|验证码)\s*(?:是|为)\s*[^\s]{4,20}")
# Verification codes without "是/为": "验证码：123456", "验证码 123456".
_RE_CODE = re.compile(r"(?:验证码|校验码|动态码)\s*(?:是|为|[:：]|\s)\s*\d{4,8}(?!\d)")
_RE_ADDR = re.compile(r"\d+\s*号[^\n。！？!?]{0,10}?(?:室|栋|幢|单元|楼)")
#: Card candidates: 13–19 digits with spaces/dashes.  The candidate must not be
#: glued to letters on either side, otherwise the trailing digits of an API key
#: (e.g. ``sk-...123456``) would be swallowed together with a following card.
_RE_DIGITS = re.compile(r"(?<![0-9A-Za-z])\d[\d \-]{11,23}\d(?![0-9A-Za-z])")
_RE_ID = re.compile(_L + r"\d{17}[\dXx]" + _R)

#: Default preview length.  Only affects ``preview()``, never ``scan()``.
_MAX = 200


def luhn_ok(digits: str) -> bool:
    """Luhn check for bank card numbers (rejects order numbers and the like)."""
    nums = [int(c) for c in digits if c.isdigit()]
    if not 13 <= len(nums) <= 19:
        return False
    total = 0
    for i, n in enumerate(reversed(nums)):
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def idcard_ok(s: str) -> bool:
    """Check digit for an 18-character ID number (weighted sum mod 11)."""
    if len(s) != 18 or not s[:17].isdigit():
        return False
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    check = "10X98765432"
    total = sum(int(c) * w for c, w in zip(s[:17], weights))
    return check[total % 11] == s[17].upper()


def scan(text: str) -> list[dict]:
    """Find suspected credentials/IDs in the whole text.

    Returns ``[{kind, start, end, sample}]`` sorted by position with overlaps
    removed (the earlier, then longer match wins).
    """
    text = str(text or "")
    found: list[dict] = []

    def add(kind: str, m: re.Match) -> None:
        found.append(
            {"kind": kind, "start": m.start(), "end": m.end(), "sample": m.group(0)}
        )

    for kind, rx in (
        ("key", _RE_KEY),
        ("aws", _RE_AWS),
        ("jwt", _RE_JWT),
        ("private_key", _RE_PK),
        ("password", _RE_PW),
        ("phone", _RE_PHONE),
        ("passphrase", _RE_PASSPHRASE),
        ("code", _RE_CODE),
        ("address", _RE_ADDR),
    ):
        for m in rx.finditer(text):
            add(kind, m)

    for m in _RE_DIGITS.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if not luhn_ok(digits):
            # A card number may be glued to trailing digits; retry with prefixes.
            for size in (16, 17, 18, 19):
                if len(digits) > size and luhn_ok(digits[:size]):
                    digits = digits[:size]
                    break
            else:
                continue
        # Redact the whole match including spaces/dashes.
        add("card", m)

    for m in _RE_ID.finditer(text):
        if idcard_ok(m.group(0)):
            add("idcard", m)

    found.sort(key=lambda x: (x["start"], -(x["end"] - x["start"])))
    keep: list[dict] = []
    last_end = -1
    for item in found:
        if item["start"] >= last_end:
            keep.append(item)
            last_end = item["end"]
    return keep


def is_sensitive(text: str) -> bool:
    return bool(scan(text))


def redact(text: str) -> tuple[str, list[dict]]:
    """Replace hits with ``《已隐去：<name>》``; return ``(clean_text, hits)``."""
    text = str(text or "")
    hits = scan(text)
    if not hits:
        return text, []
    out: list[str] = []
    cursor = 0
    for h in hits:
        out.append(text[cursor:h["start"]])
        out.append(f"《已隐去：{NAMES.get(h['kind'], h['kind'])}》")
        cursor = h["end"]
    out.append(text[cursor:])
    return "".join(out), hits


def preview(text: str, limit: int = _MAX) -> tuple[str, list[dict]]:
    """Short, safe version for receipts: redact the full text, then truncate.

    If the cut point lands inside a ``《已隐去：…》`` placeholder, the whole
    placeholder is kept.
    """
    clean, hits = redact(text)
    if limit <= 0 or len(clean) <= limit:
        return clean, hits
    cut = limit
    start = clean.rfind("《", 0, cut)
    if start != -1:
        close = clean.find("》", start)
        if close != -1 and close + 1 > cut:
            cut = close + 1
    return clean[:cut], hits


def summary(hits: list[dict]) -> str:
    """One-line receipt: which kinds were hidden and how many of each."""
    if not hits:
        return ""
    counts: dict[str, int] = {}
    for h in hits:
        counts[h["kind"]] = counts.get(h["kind"], 0) + 1
    parts = [f"{NAMES.get(k, k)}×{n}" for k, n in counts.items()]
    return "已隐去 " + "、".join(parts)

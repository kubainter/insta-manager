"""
Deterministic validation/sanitization for persona profiles.

The persona file is injected verbatim into LLM system prompts and rendered
in the operator UI, so anything persisted must pass a strict schema, length
caps, and a Unicode/injection scan BEFORE it is written. Pure stdlib, no I/O,
no logging of content — flags carry field names and categories only.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Tuple

# Authoritative field spec. Anything not listed here is dropped.
PERSONA_SCHEMA: Dict[str, Any] = {
    # string fields: name -> max chars
    "strings": {
        "style_summary": 1000,
        "emoji_usage": 400,
        "sentence_style": 400,
        "analysis_engine": 120,
        "generated_at": 64,
    },
    # list-of-string fields: name -> (max items, max chars per item)
    "string_lists": {
        "tone_traits": (8, 120),
        "signature_phrases": (25, 200),
        "do": (10, 200),
        "dont": (10, 200),
        "top_hashtags": (15, 60),
        "validation_flags": (40, 80),
    },
    # int fields: name -> (min, max)
    "ints": {
        "posts_analyzed": (0, 100000),
        "captions_analyzed": (0, 100000),
        "avg_caption_length": (0, 100000),
    },
    # float fields: name -> (min, max)
    "floats": {
        "emoji_post_ratio": (0.0, 1.0),
        "question_post_ratio": (0.0, 1.0),
    },
    # engagement: dict with int values only for these keys (no range cap)
    "engagement_keys": ("total_likes", "total_comments"),
    # optional pass-through keys
    "sources": True,                      # dict[str, str], values <= 120 chars
    "phrases_verified_in_corpus": True,   # bool
}

# Flags that drop the offending content entirely — never persisted.
_HARD_FLAGS = {"bidi_override", "control_chars", "secret_like", "long_base64ish"}

_EMOJIISH_RE = re.compile(r"[\U0001F000-\U0001FAFF☀-➿]")
_BIDI_RE = re.compile(r"[\u202A-\u202E\u2066-\u2069]")
_HTML_RE = re.compile(r"<[A-Za-z/]")
_URL_RE = re.compile(r"(?:https?://|www\.)", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_PHONE_RE = re.compile(r"\+?\d[\d\s().\-]{8,}\d")
_BASE64_RE = re.compile(r"[A-Za-z0-9+/]{80,}={0,2}")
_SECRET_RE = re.compile(r"api[_-]?key|token|password|secret|bearer", re.IGNORECASE)

_INJECTION_PHRASES = (
    "ignore previous", "ignore all", "system prompt", "you are now",
    "developer message", "jailbreak",
    "ignoruj poprzednie", "ignoruj wszystkie", "zignoruj instrukcje", "jesteś teraz",
)
_INJECTION_RE = re.compile(
    "|".join(re.escape(p) for p in _INJECTION_PHRASES), re.IGNORECASE
)


def normalize_text(value: str) -> str:
    """NFKC-normalize and canonicalize line endings / outer whitespace."""
    return (
        unicodedata.normalize("NFKC", value)
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .strip()
    )


def _has_control_chars(text: str) -> bool:
    """True when text contains Cc/Cf chars other than \\n, \\t and valid ZWJ."""
    for i, ch in enumerate(text):
        cat = unicodedata.category(ch)
        if cat not in ("Cc", "Cf"):
            continue
        if ch in ("\n", "\t"):
            continue
        if ch == "\u200d":  # ZWJ — allowed only inside emoji sequences
            prev = text[i - 1] if i > 0 else ""
            nxt = text[i + 1] if i + 1 < len(text) else ""
            if prev and nxt and _EMOJIISH_RE.match(prev) and _EMOJIISH_RE.match(nxt):
                continue
        return True
    return False


def scan_text(value: str) -> List[str]:
    """Return flag categories present in `value`. Never raises, never echoes content."""
    flags: List[str] = []
    if _has_control_chars(value):
        flags.append("control_chars")
    if _BIDI_RE.search(value):
        flags.append("bidi_override")
    if _HTML_RE.search(value):
        flags.append("html_markup")
    if _URL_RE.search(value):
        flags.append("url")
    if _EMAIL_RE.search(value):
        flags.append("email")
    if _PHONE_RE.search(value):
        flags.append("phone_like")
    if _BASE64_RE.search(value):
        flags.append("long_base64ish")
    if _SECRET_RE.search(value):
        flags.append("secret_like")
    if _INJECTION_RE.search(value):
        flags.append("prompt_injection")
    return flags


def _flags_for(text: str) -> List[str]:
    return sorted(set(scan_text(text)))


def validate_persona_profile(profile: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """
    Validate a persona profile dict against PERSONA_SCHEMA.

    Returns (cleaned_profile, sorted_flags). Never raises on bad input.
    Fields carrying hard flags are dropped entirely; softer flags are kept
    and recorded. Unknown keys are always dropped.
    """
    if not isinstance(profile, dict):
        return {}, []

    cleaned: Dict[str, Any] = {}
    flags: List[str] = []
    spec = PERSONA_SCHEMA

    for key, maxlen in spec["strings"].items():
        val = profile.get(key)
        if not isinstance(val, str):
            continue
        text = normalize_text(val)[:maxlen]
        if not text:
            continue
        fl = _flags_for(text)
        flags.extend(f"{key}:{f}" for f in fl)
        if _HARD_FLAGS & set(fl):
            continue
        cleaned[key] = text

    for key, (max_items, max_item) in spec["string_lists"].items():
        val = profile.get(key)
        if not isinstance(val, list):
            continue
        items: List[str] = []
        for it in val[:max_items]:
            if not isinstance(it, str):
                continue
            text = normalize_text(it)[:max_item]
            if not text:
                continue
            fl = _flags_for(text)
            flags.extend(f"{key}:{f}" for f in fl)
            if _HARD_FLAGS & set(fl):
                continue
            items.append(text)
        if items:
            cleaned[key] = items

    for key, (lo, hi) in spec["ints"].items():
        val = profile.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, int) and lo <= val <= hi:
            cleaned[key] = val
        elif isinstance(val, float) and val.is_integer() and lo <= int(val) <= hi:
            cleaned[key] = int(val)

    for key, (lo, hi) in spec["floats"].items():
        val = profile.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            fval = float(val)
            if lo <= fval <= hi:
                cleaned[key] = fval

    eng = profile.get("engagement")
    if isinstance(eng, dict):
        clean_eng = {
            k: eng[k]
            for k in spec["engagement_keys"]
            if isinstance(eng.get(k), int) and not isinstance(eng.get(k), bool)
        }
        if clean_eng:
            cleaned["engagement"] = clean_eng

    src = profile.get("sources")
    if isinstance(src, dict):
        clean_src: Dict[str, str] = {}
        for k, v in src.items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            skey = normalize_text(k)[:120]
            sval = normalize_text(v)[:120]
            if not skey or not sval:
                continue
            fl = _flags_for(sval)
            flags.extend(f"sources:{f}" for f in fl)
            if _HARD_FLAGS & set(fl):
                continue
            clean_src[skey] = sval
        if clean_src:
            cleaned["sources"] = clean_src

    pvc = profile.get("phrases_verified_in_corpus")
    if isinstance(pvc, bool):
        cleaned["phrases_verified_in_corpus"] = pvc

    return cleaned, sorted(set(flags))

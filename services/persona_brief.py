"""
Plan 030 — deterministic projection of a persona profile into the minimized,
operator-approved brief exposed to the external editor agent.

Hard rules:
- NEVER copies signature_phrases, sources, analysis_engine, engagement,
  generated_at, phrases_verified_in_corpus, validation_flags or raw stats.
- avg_caption_length is exposed only as a short/medium/long bucket.
- Every output string passes through the plan-028 scan; flagged fields are
  dropped wholesale and recorded (flag names only) in _projection_warnings.
- Total serialized size is capped at 4 KB.

The static editorial strings below are NOT confidential — they are operator-
iterable guidance constants, not data mined from the persona.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from services.persona_schema import scan_text

BRIEF_SIZE_CAP_BYTES = 4096

# Editorial guidance constants (operator-iterable, not confidential).
POST_STRUCTURE_GUIDANCE: List[str] = [
    "Otwarcie: mocny hook w pierwszym zdaniu — konkretna sytuacja albo pytanie.",
    "Środek: osobiste doświadczenie, konkretna obserwacja z rozgrywki.",
    "Zakończenie: pytanie do czytelników albo krótka refleksja.",
]

SLOP_DEVIATIONS: List[str] = [
    "napompowane superlatywy (najlepsza, niesamowita, wybitna bez konkretu)",
    "dramatyczne myślniki i teatralne pauzy w środku zdania",
    "marketingowe wezwania do działania (koniecznie sprawdź, nie przegap)",
    "korporacyjny, bezosobowy ton",
    "ściany hashtagów zamiast kilku trafnych",
    "generyczny entuzjazm bez osobistego doświadczenia",
]

_FORBIDDEN_KEYS = (
    "signature_phrases",
    "sources",
    "analysis_engine",
    "engagement",
    "generated_at",
    "phrases_verified_in_corpus",
    "validation_flags",
)

# Stats that must never leak as raw numbers.
_RAW_STAT_KEYS = (
    "posts_analyzed",
    "captions_analyzed",
    "avg_caption_length",
    "emoji_post_ratio",
    "question_post_ratio",
    "top_hashtags",
)

# Keys owned by the agent-brief response envelope — operator edits must not
# collide with them (they would corrupt exists/stale/version signaling).
_RESERVED_ENVELOPE_KEYS = ("exists", "brief_version", "persona_version_no", "stale")


def _length_bucket(avg_caption_length: Any) -> str | None:
    if isinstance(avg_caption_length, bool):
        return None
    if not isinstance(avg_caption_length, (int, float)):
        return None
    if avg_caption_length < 400:
        return "short"
    if avg_caption_length <= 900:
        return "medium"
    return "long"


def _scan_strings(strings: List[str]) -> List[str]:
    """Union of scan flags over a list of strings; never echoes content."""
    flags: set[str] = set()
    for s in strings:
        flags.update(scan_text(s))
    return sorted(flags)


def build_brief_projection(profile: Dict[str, Any]) -> Dict[str, Any]:
    """
    Pure, deterministic persona-version -> brief projection. Never raises on
    bad input; missing fields are simply absent from the projection.
    """
    if not isinstance(profile, dict):
        return {"_projection_warnings": ["invalid_profile"]}

    warnings: List[str] = []
    out: Dict[str, Any] = {}

    def record_flags(field: str, flags: List[str]) -> None:
        for f in flags:
            warnings.append(f"{field}:{f}")

    # Exact signature phrases must never leak through allowed verbatim fields.
    # Any item/field overlapping a phrase is dropped wholesale; the warning
    # records only the non-content flag `field:signature_overlap`.
    raw_phrases = profile.get("signature_phrases")
    phrases = (
        [p for p in raw_phrases if isinstance(p, str) and p.strip()]
        if isinstance(raw_phrases, list)
        else []
    )

    def overlaps_phrase(text: str) -> bool:
        return any(p in text for p in phrases)

    def filter_list_field(field: str, items: List[str]) -> List[str]:
        kept = [s for s in items if not overlaps_phrase(s)]
        if len(kept) != len(items):
            warnings.append(f"{field}:signature_overlap")
        return kept

    # tone_traits — verbatim, max 6 items
    traits = profile.get("tone_traits")
    if isinstance(traits, list):
        items = [t for t in traits if isinstance(t, str) and t.strip()][:6]
        items = filter_list_field("tone_traits", items)
        if items:
            flags = _scan_strings(items)
            if flags:
                record_flags("tone_traits", flags)
            else:
                out["tone_traits"] = items

    # sentence_style — verbatim
    sentence_style = profile.get("sentence_style")
    if isinstance(sentence_style, str) and sentence_style.strip():
        if overlaps_phrase(sentence_style):
            warnings.append("sentence_style:signature_overlap")
        else:
            flags = _scan_strings([sentence_style])
            if flags:
                record_flags("sentence_style", flags)
            else:
                out["sentence_style"] = sentence_style

    # emoji_policy — verbatim emoji_usage
    emoji_usage = profile.get("emoji_usage")
    if isinstance(emoji_usage, str) and emoji_usage.strip():
        if overlaps_phrase(emoji_usage):
            warnings.append("emoji_policy:signature_overlap")
        else:
            flags = _scan_strings([emoji_usage])
            if flags:
                record_flags("emoji_policy", flags)
            else:
                out["emoji_policy"] = emoji_usage

    # hashtag_policy — derived count-range guidance; tag strings never copied
    hashtags = profile.get("top_hashtags")
    tag_count = len(hashtags) if isinstance(hashtags, list) else 0
    if tag_count > 0:
        out["hashtag_policy"] = (
            f"Zwykle od 1 do {min(tag_count, 15)} hashtagów na post — oszczędnie, "
            "tylko trafne, bez ściany tagów."
        )
    else:
        out["hashtag_policy"] = (
            "Brak stałego zestawu hashtagów — używaj bardzo oszczędnie albo wcale."
        )

    # post_structure — static guidance + bucketed length (never the raw number)
    structure = list(POST_STRUCTURE_GUIDANCE)
    bucket = _length_bucket(profile.get("avg_caption_length"))
    if bucket:
        structure.append(f"Typowa długość podpisu: {bucket}.")
    out["post_structure"] = structure

    # must / must_not — do/dont verbatim, max 8
    do_list = profile.get("do")
    if isinstance(do_list, list):
        items = [d for d in do_list if isinstance(d, str) and d.strip()][:8]
        items = filter_list_field("must", items)
        if items:
            flags = _scan_strings(items)
            if flags:
                record_flags("must", flags)
            else:
                out["must"] = items

    dont_list = profile.get("dont")
    if isinstance(dont_list, list):
        items = [d for d in dont_list if isinstance(d, str) and d.strip()][:8]
        items = filter_list_field("must_not", items)
        if items:
            flags = _scan_strings(items)
            if flags:
                record_flags("must_not", flags)
            else:
                out["must_not"] = items

    # slop_deviations — static editorial content
    out["slop_deviations"] = list(SLOP_DEVIATIONS)

    # Warnings attach BEFORE the cap so enforcement accounts for their bytes.
    if warnings:
        out["_projection_warnings"] = sorted(set(warnings))
    return _enforce_size_cap(out)


def _serialized_size(brief: Dict[str, Any]) -> int:
    return len(json.dumps(brief, ensure_ascii=False).encode("utf-8"))


def _truncate_word_boundary(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    last_space = cut.rfind(" ")
    if last_space > 0:
        cut = cut[:last_space]
    return cut.rstrip(" ,.;:")


def _enforce_size_cap(brief: Dict[str, Any], strict: bool = False) -> Dict[str, Any]:
    """
    Shrinks the brief under the byte cap. Order: list items from the end
    (longest lists first), then long strings at word boundaries, then — for
    non-strict callers — whole keys largest-first. Internal `_`-prefixed keys
    are never shrunk or dropped (they are tiny metadata). In strict mode the
    key-drop stage is refused: raises ValueError instead of silently
    destroying operator-authored content. The cap is guaranteed in both
    modes or the function raises.
    """
    if _serialized_size(brief) <= BRIEF_SIZE_CAP_BYTES:
        return brief
    out = dict(brief)

    def content_keys() -> List[str]:
        return [k for k in out if not k.startswith("_")]

    # 1. Drop list items from the end, longest lists first.
    while _serialized_size(out) > BRIEF_SIZE_CAP_BYTES:
        candidates = [
            k for k in content_keys()
            if isinstance(out.get(k), list) and len(out[k]) > 1
        ]
        if not candidates:
            break
        longest = max(candidates, key=lambda k: len(out[k]))
        out[longest] = out[longest][:-1]

    # 2. Shrink long strings at word boundaries (down towards 120 chars).
    while _serialized_size(out) > BRIEF_SIZE_CAP_BYTES:
        str_keys = [
            k for k in content_keys()
            if isinstance(out.get(k), str) and len(out[k]) > 120
        ]
        if not str_keys:
            break
        longest = max(str_keys, key=lambda k: len(out[k]))
        out[longest] = _truncate_word_boundary(out[longest], max(120, len(out[longest]) // 2))

    if _serialized_size(out) <= BRIEF_SIZE_CAP_BYTES:
        return out

    # 3. Only whole-key removal can reclaim the remaining bytes (many small
    #    values, fixed key overhead). Operator edits must not be silently
    #    gutted — strict callers get a ValueError they can surface as a 422.
    if strict:
        raise ValueError(
            "brief exceeds the 4KB size cap even after list/string shrinking; "
            "shorten it manually"
        )
    while _serialized_size(out) > BRIEF_SIZE_CAP_BYTES and content_keys():
        victim = max(
            content_keys(),
            key=lambda k: len(json.dumps({k: out[k]}, ensure_ascii=False)),
        )
        del out[victim]
    # Pathological fallback: even internal warning metadata must not break the
    # cap — trim it from the end rather than persist an oversized brief.
    while _serialized_size(out) > BRIEF_SIZE_CAP_BYTES:
        warn = out.get("_projection_warnings")
        if isinstance(warn, list) and warn:
            out["_projection_warnings"] = warn[:-1]
        else:
            out.pop("_projection_warnings", None)
            break
    return out


def validate_brief(brief: Dict[str, Any]) -> Dict[str, Any]:
    """
    Validates an operator-edited brief through the same scan + cap rules.
    Raises ValueError on hard rejections (non-dict payload, disallowed content
    in keys that mirror forbidden persona fields); flagged fields are dropped
    and recorded in _projection_warnings, same as the projection.
    """
    if not isinstance(brief, dict):
        raise ValueError("brief must be a JSON object")
    for key in brief:
        if key in _FORBIDDEN_KEYS or key in _RAW_STAT_KEYS:
            raise ValueError(f"brief must not contain persona-internal key: {key}")
        if key in _RESERVED_ENVELOPE_KEYS:
            raise ValueError(f"brief must not contain reserved response key: {key}")

    warnings: List[str] = []
    out: Dict[str, Any] = {}
    for key, value in brief.items():
        if key.startswith("_"):
            continue
        if isinstance(value, str):
            flags = _scan_strings([value])
            if flags:
                warnings.extend(f"{key}:{f}" for f in flags)
                continue
            out[key] = value
        elif isinstance(value, list):
            items = [v for v in value if isinstance(v, str) and v.strip()]
            flags = _scan_strings(items)
            if flags:
                warnings.extend(f"{key}:{f}" for f in flags)
                continue
            out[key] = items
        else:
            raise ValueError(f"brief values must be strings or string lists: {key}")

    # Warnings attach BEFORE the cap so enforcement accounts for their bytes;
    # strict mode raises instead of silently gutting operator-authored keys.
    if warnings:
        out["_projection_warnings"] = sorted(set(warnings))
    return _enforce_size_cap(out, strict=True)

"""
Plan 031 — deterministic validation and application of structured persona
suggestions submitted by the untrusted editor agent.

This module deliberately performs no network or external-model work. Validation is a
security boundary built only from strict structure, schema caps, canonical
normalization and the plan-028 deterministic text scanner.
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator

from services.persona_schema import PERSONA_SCHEMA, normalize_text, scan_text


MAX_PATCH_BYTES = 8 * 1024
ALLOWED_FIELDS = {
    "tone_traits",
    "emoji_usage",
    "sentence_style",
    "do",
    "dont",
    "style_summary",
}
LIST_FIELDS = {"tone_traits", "do", "dont"}
STRING_FIELDS = {"emoji_usage", "sentence_style", "style_summary"}
HARD_SCAN_FLAGS = {
    "bidi_override",
    "control_chars",
    "secret_like",
    "long_base64ish",
    "html_markup",
}
SOFT_SCAN_FLAGS = {"url", "email", "phone_like", "prompt_injection"}


class SuggestionOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["append_item", "remove_item", "replace_field"]
    field: str
    value: Any
    item_index: Optional[int] = Field(default=None, ge=0)

    @field_validator("value")
    @classmethod
    def _normalize_string_value(cls, value: Any) -> Any:
        return normalize_text(value) if isinstance(value, str) else value


class PersonaSuggestionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_version: int = Field(gt=0)
    operations: List[SuggestionOperation] = Field(min_length=1, max_length=8)
    rationale: str = Field(min_length=10, max_length=1000)
    evidence: List[Dict[str, Any]] = Field(default_factory=list, max_length=5)

    @field_validator("rationale")
    @classmethod
    def _normalize_rationale(cls, value: str) -> str:
        return normalize_text(value)

    @field_validator("evidence")
    @classmethod
    def _normalize_evidence(cls, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        normalized: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                normalized.append(item)
                continue
            normalized.append({
                key: normalize_text(value) if isinstance(value, str) else value
                for key, value in item.items()
            })
        return normalized


def _operations_for_patch(payload: PersonaSuggestionPayload) -> List[Dict[str, Any]]:
    return [
        op.model_dump(mode="json", exclude_none=True)
        for op in payload.operations
    ]


def operations_patch(payload: PersonaSuggestionPayload) -> Dict[str, Any]:
    """Canonical validated-operations payload persisted on the suggestion row."""
    return {"operations": _operations_for_patch(payload)}


def compute_payload_hash(payload: PersonaSuggestionPayload) -> str:
    """sha256 over canonical operations+rationale; evidence is deliberately excluded."""
    canonical = {
        "operations": _operations_for_patch(payload),
        "rationale": payload.rationale,
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _value_cap(field: str) -> int:
    if field in STRING_FIELDS:
        return int(PERSONA_SCHEMA["strings"][field])
    return int(PERSONA_SCHEMA["string_lists"][field][1])


def _scan_strings(strings: List[str]) -> Tuple[List[str], List[str]]:
    hard: set[str] = set()
    soft: set[str] = set()
    for text in strings:
        flags = set(scan_text(text))
        hard.update(flags & HARD_SCAN_FLAGS)
        soft.update(flags & SOFT_SCAN_FLAGS)
    return sorted(hard), sorted(soft)


def validate_suggestion(payload: PersonaSuggestionPayload) -> Tuple[List[str], List[str]]:
    """
    Returns (hard_errors, soft_flags). Error strings are stable machine-safe
    categories/field names only — never fragments of attacker-controlled text.
    """
    errors: List[str] = []
    strings_to_scan: List[str] = [payload.rationale]
    seen_operations: set[tuple[str, str, str]] = set()

    if not 10 <= len(payload.rationale) <= 1000:
        errors.append("invalid_rationale_length")

    for index, op in enumerate(payload.operations):
        strings_to_scan.extend([op.op, op.field])
        if op.field not in ALLOWED_FIELDS:
            errors.append(f"forbidden_field:{op.field}")
            continue

        if not isinstance(op.value, str) or not op.value:
            errors.append(f"invalid_value_type:{op.field}")
        else:
            strings_to_scan.append(op.value)
            if len(op.value) > _value_cap(op.field):
                errors.append(f"value_too_large:{op.field}")

        if op.field in LIST_FIELDS:
            if op.op == "replace_field" and op.item_index is None:
                errors.append(f"missing_item_index:{op.field}")
            if op.op == "append_item" and op.item_index is not None:
                errors.append(f"unexpected_item_index:{op.field}")
        elif op.field in STRING_FIELDS:
            if op.op != "replace_field":
                errors.append(f"invalid_operation_for_field:{op.field}")
            if op.item_index is not None:
                errors.append(f"unexpected_item_index:{op.field}")

        if isinstance(op.value, str):
            dedupe_key = (op.op, op.field, op.value)
            if dedupe_key in seen_operations:
                errors.append(f"duplicate_operation:{index}")
            seen_operations.add(dedupe_key)

    for index, item in enumerate(payload.evidence):
        valid_shape = (
            isinstance(item, dict)
            and len(item) == 1
            and next(iter(item), None) in {"post_id", "note"}
        )
        if not valid_shape:
            errors.append(f"invalid_evidence:{index}")
            continue
        key, value = next(iter(item.items()))
        if not isinstance(value, str) or not value:
            errors.append(f"invalid_evidence:{index}")
        else:
            strings_to_scan.append(value)

    patch_raw = json.dumps(operations_patch(payload), ensure_ascii=False, sort_keys=True)
    if len(patch_raw.encode("utf-8")) > MAX_PATCH_BYTES:
        errors.append("patch_too_large")

    hard_flags, soft_flags = _scan_strings(strings_to_scan)
    errors.extend(f"hard_flag:{flag}" for flag in hard_flags)
    return sorted(set(errors)), soft_flags


def apply_operations(
    base_profile: Dict[str, Any],
    operations: List[SuggestionOperation],
) -> Dict[str, Any]:
    """
    Purely applies validated operations to a deep copy of `base_profile`.
    List removals/replacements are exact and bounds-checked; ambiguity or a
    stale target raises ValueError instead of silently producing a wrong patch.
    """
    patched = copy.deepcopy(base_profile)

    for op in operations:
        if op.field not in ALLOWED_FIELDS:
            raise ValueError("unsupported persona field")
        if not isinstance(op.value, str):
            raise ValueError("operation value must be text")

        if op.field in STRING_FIELDS:
            if op.op != "replace_field" or op.item_index is not None:
                raise ValueError("invalid scalar persona operation")
            patched[op.field] = op.value
            continue

        current = patched.get(op.field, [])
        if not isinstance(current, list):
            raise ValueError("target persona field is not a list")
        items = list(current)

        if op.op == "append_item":
            if op.item_index is not None:
                raise ValueError("append_item does not accept item_index")
            items.append(op.value)
        elif op.op == "remove_item":
            if op.item_index is not None:
                if op.item_index >= len(items) or items[op.item_index] != op.value:
                    raise ValueError("remove target does not match the active persona")
                del items[op.item_index]
            else:
                try:
                    items.remove(op.value)
                except ValueError as exc:
                    raise ValueError("remove target does not exist in the active persona") from exc
        elif op.op == "replace_field":
            if op.item_index is None or op.item_index >= len(items):
                raise ValueError("replace target does not exist in the active persona")
            items[op.item_index] = op.value
        else:
            raise ValueError("unsupported persona operation")
        patched[op.field] = items

    return patched

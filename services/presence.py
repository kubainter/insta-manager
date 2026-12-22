"""Tiny in-memory collaborator-presence registry.

Presence is an advisory live-session hint only: no persistence, no locks, no
audit trail, and no security semantics. Entries expire quickly and are scoped
by authenticated role plus a client-generated ephemeral session id.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Optional

PRESENCE_TTL_S = 45.0
PRESENCE_MAX_SESSIONS = 256

_PRESENCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_VALID_ROLES = {"admin", "agent"}

_STORE: dict[str, dict[str, object]] = {}
_LOCK = threading.Lock()


def _now(now: Optional[float]) -> float:
    return time.monotonic() if now is None else float(now)


def _valid_identity(role: object, presence_id: object) -> bool:
    return (
        isinstance(role, str)
        and role in _VALID_ROLES
        and isinstance(presence_id, str)
        and _PRESENCE_ID_RE.fullmatch(presence_id) is not None
    )


def _valid_card_id(card_id: object) -> bool:
    return card_id is None or (isinstance(card_id, str) and len(card_id) <= 64)


def _prune_locked(now: float) -> None:
    expired = [key for key, entry in _STORE.items() if float(entry["expires_at"]) <= now]
    for key in expired:
        _STORE.pop(key, None)


def heartbeat(
    role: str,
    presence_id: str,
    card_id: Optional[str] = None,
    now: Optional[float] = None,
) -> dict[str, list[dict[str, str]]]:
    """Upsert one live session and return other sessions grouped by card."""
    if not _valid_identity(role, presence_id) or not _valid_card_id(card_id):
        return {}
    current = _now(now)
    key = f"{role}:{presence_id}"
    with _LOCK:
        _prune_locked(current)
        if key not in _STORE and len(_STORE) >= PRESENCE_MAX_SESSIONS:
            oldest_key = min(_STORE, key=lambda item: float(_STORE[item]["expires_at"]))
            _STORE.pop(oldest_key, None)
        _STORE[key] = {
            "role": role,
            "card_id": card_id,
            "expires_at": current + PRESENCE_TTL_S,
        }
    return snapshot(exclude_role=role, exclude_presence_id=presence_id, now=current)


def snapshot(
    exclude_role: Optional[str] = None,
    exclude_presence_id: Optional[str] = None,
    now: Optional[float] = None,
) -> dict[str, list[dict[str, str]]]:
    """Return a deterministic, privacy-minimized presence snapshot."""
    current = _now(now)
    grouped: dict[str, list[dict[str, str]]] = {}
    with _LOCK:
        _prune_locked(current)
        for key, entry in _STORE.items():
            role, presence_id = key.split(":", 1)
            if role == exclude_role and presence_id == exclude_presence_id:
                continue
            card_id = entry.get("card_id")
            if not isinstance(card_id, str):
                continue
            grouped.setdefault(card_id, []).append({"role": str(entry["role"])})

    return {
        card_id: sorted(entries, key=lambda item: item["role"])
        for card_id, entries in sorted(grouped.items())
    }


def clear(role: str, presence_id: str) -> None:
    """Remove one session if present; malformed input is ignored."""
    if not _valid_identity(role, presence_id):
        return
    with _LOCK:
        _STORE.pop(f"{role}:{presence_id}", None)


def _reset_for_tests() -> None:
    with _LOCK:
        _STORE.clear()

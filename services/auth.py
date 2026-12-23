"""
Hardened two-role authentication, signed HttpOnly session cookies,
sliding-window IP brute-force protection, and operator kill-switch for `agent`.

Plan 010 Phase B — shared with Plan 021 (ActorContext).
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Literal, Optional

from fastapi import HTTPException, Request

from core.db import get_app_setting, set_app_setting
from services.alerter import send_alert

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "insta_session"
SESSION_VERSION = "v1"
MIN_OPERATOR_TOKEN_LEN = 12
MIN_TOKEN_LEN = 32

_AGENT_SETTING_KEY = "agent_access_enabled"
_AGENT_EPOCH_KEY = "agent_session_epoch"

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

# Routes that role="agent" is strictly forbidden from calling (403).
_AGENT_FORBIDDEN_PATTERNS: tuple[tuple[Optional[str], re.Pattern[str]], ...] = (
    ("POST", re.compile(r"^/api/posts/[^/]+/approve$")),
    ("POST", re.compile(r"^/api/posts/[^/]+/publish$")),
    ("POST", re.compile(r"^/api/posts/[^/]+/schedule$")),
    ("DELETE", re.compile(r"^/api/posts/[^/]+/schedule$")),
    (None, re.compile(r"^/api/meta(/|$)")),
    (None, re.compile(r"^/api/health(/|$)")),
    ("DELETE", re.compile(r"^/api/kanban/[^/]+$")),
    ("POST", re.compile(r"^/api/kanban/[^/]+/(restore|purge)$")),
    ("POST", re.compile(r"^/api/auth/agent-access$")),
    (None, re.compile(r"^/api/admin(/|$)")),
)


@dataclass(frozen=True)
class ActorContext:
    role: Literal["admin", "agent"]
    auth_method: Literal["cookie", "bearer", "local_loopback"]
    expires_at: Optional[int] = None


def is_public_mode() -> bool:
    return os.getenv("DEPLOYMENT_MODE", "local").strip().lower() == "public"


def is_auth_required() -> bool:
    if is_public_mode():
        return True
    return os.getenv("REQUIRE_AUTH_LOCAL", "").strip().lower() in {"1", "true", "yes", "on"}


def get_operator_token() -> str:
    return os.getenv("OPERATOR_API_TOKEN", "").strip()


def get_agent_token() -> str:
    return os.getenv("AGENT_API_TOKEN", "").strip()


def get_operator_session_ttl_s() -> int:
    try:
        hours = int(os.getenv("OPERATOR_SESSION_TTL_H", "168"))
    except ValueError:
        hours = 168
    return max(300, hours * 3600)


def get_agent_session_ttl_s() -> int:
    try:
        hours = int(os.getenv("AGENT_SESSION_TTL_H", "8"))
    except ValueError:
        hours = 8
    return max(300, hours * 3600)


def get_admin_session_epoch() -> str:
    return os.getenv("SESSION_EPOCH", "1").strip() or "1"


def get_agent_session_epoch() -> str:
    try:
        val = get_app_setting(_AGENT_EPOCH_KEY, "1")
        return val or "1"
    except Exception:
        return "1"


def is_agent_access_enabled() -> bool:
    """Returns True if AGENT_API_TOKEN is configured and not killed by admin."""
    if not get_agent_token():
        return False
    try:
        val = get_app_setting(_AGENT_SETTING_KEY, "1")
        return (val or "1").strip().lower() not in {"0", "false", "no", "off"}
    except Exception:
        return True


def set_agent_access_enabled(enabled: bool) -> dict:
    """Persists agent_access_enabled and bumps agent_session_epoch on disable."""
    set_app_setting(_AGENT_SETTING_KEY, "1" if enabled else "0")
    epoch_str = get_agent_session_epoch()
    if not enabled:
        try:
            next_epoch = str(int(epoch_str) + 1)
        except ValueError:
            next_epoch = str(int(time.time()))
        set_app_setting(_AGENT_EPOCH_KEY, next_epoch)
        epoch_str = next_epoch
    return {
        "agent_access_enabled": enabled and bool(get_agent_token()),
        "agent_session_epoch": epoch_str,
    }


def validate_auth_startup_config() -> None:
    """
    Fail-fast startup validation:
    - In public mode (or REQUIRE_AUTH_LOCAL=1), OPERATOR_API_TOKEN is mandatory and >= 12 chars
      so the human operator can use a strong passphrase/password with special characters.
    - If AGENT_API_TOKEN is configured, it must be >= 32 chars and distinct from OPERATOR_API_TOKEN.
    """
    op_tok = get_operator_token()
    ag_tok = get_agent_token()

    if is_public_mode():
        if not op_tok or len(op_tok) < MIN_OPERATOR_TOKEN_LEN:
            raise RuntimeError(
                f"DEPLOYMENT_MODE=public requires OPERATOR_API_TOKEN with at least {MIN_OPERATOR_TOKEN_LEN} characters."
            )
    elif is_auth_required():
        if not op_tok or len(op_tok) < MIN_OPERATOR_TOKEN_LEN:
            raise RuntimeError(
                f"REQUIRE_AUTH_LOCAL=1 requires OPERATOR_API_TOKEN with at least {MIN_OPERATOR_TOKEN_LEN} characters."
            )

    if ag_tok:
        if len(ag_tok) < MIN_TOKEN_LEN:
            raise RuntimeError(
                f"AGENT_API_TOKEN must be at least {MIN_TOKEN_LEN} characters when configured."
            )
        if op_tok and hmac.compare_digest(ag_tok, op_tok):
            raise RuntimeError("AGENT_API_TOKEN must not equal OPERATOR_API_TOKEN.")


def _get_signing_key() -> bytes:
    """Derives a 32-byte HMAC signing key from OPERATOR_API_TOKEN (or SESSION_SECRET)."""
    secret = os.getenv("SESSION_SECRET", "").strip() or get_operator_token() or "local-dev-ephemeral-signing-key"
    return hashlib.sha256(f"insta-manager-session-key:{secret}".encode("utf-8")).digest()


def mint_session_cookie(role: Literal["admin", "agent"], now: Optional[int] = None) -> tuple[str, int, int]:
    """
    Returns (cookie_value, expires_at_unix, max_age_s).
    Format: v1.<role>.<issued_at>.<expires_at>.<epoch>.<sig>
    """
    issued_at = int(time.time()) if now is None else int(now)
    ttl_s = get_operator_session_ttl_s() if role == "admin" else get_agent_session_ttl_s()
    expires_at = issued_at + ttl_s
    epoch = get_admin_session_epoch() if role == "admin" else get_agent_session_epoch()
    payload = f"{SESSION_VERSION}.{role}.{issued_at}.{expires_at}.{epoch}"
    sig = hmac.new(_get_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}", expires_at, ttl_s


def verify_session_cookie(cookie_value: Optional[str], now: Optional[int] = None) -> Optional[ActorContext]:
    """Verifies HMAC signature, expiry, and epoch in constant time."""
    if not cookie_value or not isinstance(cookie_value, str):
        return None
    parts = cookie_value.split(".")
    if len(parts) != 6:
        return None
    version, role, issued_s, expires_s, epoch, provided_sig = parts
    if version != SESSION_VERSION or role not in ("admin", "agent"):
        return None
    try:
        int(issued_s)
        expires_at = int(expires_s)
    except ValueError:
        return None

    payload = f"{version}.{role}.{issued_s}.{expires_s}.{epoch}"
    expected_sig = hmac.new(_get_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        return None

    current_time = int(time.time()) if now is None else int(now)
    if current_time >= expires_at:
        return None

    if role == "admin":
        if not hmac.compare_digest(epoch, get_admin_session_epoch()):
            return None
        return ActorContext(role="admin", auth_method="cookie", expires_at=expires_at)

    # role == "agent"
    if not is_agent_access_enabled():
        return None
    if not hmac.compare_digest(epoch, get_agent_session_epoch()):
        return None
    return ActorContext(role="agent", auth_method="cookie", expires_at=expires_at)


def verify_credentials(password: str, username: Optional[str] = None) -> Optional[Literal["admin", "agent"]]:
    """
    Constant-time credential check.
    - username in (None, "") -> matches either OPERATOR_API_TOKEN or AGENT_API_TOKEN.
    - username in ("operator", "admin") -> matches OPERATOR_API_TOKEN only.
    - username in ("agent", "assistant") -> matches AGENT_API_TOKEN only (if enabled).
    """
    if not password or not isinstance(password, str):
        return None

    op_tok = get_operator_token()
    ag_tok = get_agent_token()
    uname = (username or "").strip().lower()

    op_match = bool(op_tok) and hmac.compare_digest(password, op_tok)
    ag_match = bool(ag_tok) and hmac.compare_digest(password, ag_tok)

    if uname in ("", "operator", "admin") and op_match:
        return "admin"
    if uname in ("", "agent", "assistant") and ag_match:
        if is_agent_access_enabled():
            return "agent"
        return None
    return None


def verify_bearer_token(auth_header: Optional[str]) -> Optional[ActorContext]:
    """Parses `Authorization: Bearer <token>` and returns ActorContext if valid."""
    if not auth_header or not isinstance(auth_header, str):
        return None
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    role = verify_credentials(token, username=None)
    if role is None:
        return None
    return ActorContext(role=role, auth_method="bearer", expires_at=None)


def is_agent_forbidden_path(method: str, path: str) -> bool:
    """Returns True if `role == 'agent'` is forbidden from accessing (method, path)."""
    m = method.upper()
    for restricted_method, pattern in _AGENT_FORBIDDEN_PATTERNS:
        if restricted_method is not None and restricted_method != m:
            continue
        if pattern.match(path):
            return True
    return False


def get_client_ip(request: Request) -> str:
    """
    Extracts client IP. Trusts X-Forwarded-For ONLY when the direct peer
    is loopback (127.0.0.1 / ::1, e.g. Caddy reverse proxy).
    """
    peer = request.client.host if request.client else "unknown"
    if peer in _LOOPBACK_HOSTS:
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            hops = [h.strip() for h in xff.split(",") if h.strip()]
            if hops:
                return hops[0]
    return peer


class LoginRateLimiter:
    """Bounded in-memory sliding-window IP brute-force limiter."""

    def __init__(self, max_attempts: int = 5, window_s: int = 900, max_ips: int = 4096):
        self.max_attempts = max_attempts
        self.window_s = window_s
        self.max_ips = max_ips
        self._attempts: OrderedDict[str, deque[float]] = OrderedDict()

    def _effective_max(self) -> int:
        try:
            return max(1, int(os.getenv("AUTH_LOGIN_MAX_ATTEMPTS", str(self.max_attempts))))
        except ValueError:
            return self.max_attempts

    def _prune(self, ip: str, now: float) -> deque[float]:
        q = self._attempts.get(ip)
        if q is None:
            return deque()
        cutoff = now - self.window_s
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            self._attempts.pop(ip, None)
        return q

    def is_limited(self, ip: str, now: Optional[float] = None) -> bool:
        t = time.monotonic() if now is None else now
        q = self._prune(ip, t)
        return len(q) >= self._effective_max()

    def record_failure(self, ip: str, now: Optional[float] = None) -> int:
        t = time.monotonic() if now is None else now
        q = self._prune(ip, t)
        q.append(t)
        self._attempts[ip] = q
        self._attempts.move_to_end(ip)
        while len(self._attempts) > self.max_ips:
            self._attempts.popitem(last=False)
        return len(q)

    def record_success(self, ip: str) -> None:
        self._attempts.pop(ip, None)

    def reset(self) -> None:
        self._attempts.clear()


login_rate_limiter = LoginRateLimiter()

_last_agent_login_alert_at: float = 0.0
_AGENT_ALERT_COOLDOWN_S: float = 3600.0


def maybe_alert_agent_login(ip: str) -> None:
    """Emits a non-blocking webhook alert on agent login (throttled to 1/hour)."""
    global _last_agent_login_alert_at
    now = time.monotonic()
    if now - _last_agent_login_alert_at < _AGENT_ALERT_COOLDOWN_S:
        return
    _last_agent_login_alert_at = now
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(
            send_alert(
                "Zalogowano asystenta (role=agent)",
                f"Nowa sesja asystenta z IP: {ip}",
                level="info",
            )
        )
    except RuntimeError:
        pass


# TestClient does not use a real network peer. Treat only that explicit test
# peer as local; real non-loopback clients still need credentials.
_LOCAL_TEST_PEERS = {"", "testclient", "testserver", "unknown"}


def _is_local_implicit_peer(request: Request) -> bool:
    peer = request.client.host if request.client else ""
    return peer in _LOOPBACK_HOSTS or peer in _LOCAL_TEST_PEERS


def resolve_actor(request: Request) -> ActorContext:
    """
    Resolves the caller into the shared two-role actor model.

    In relaxed local mode an unauthenticated loopback caller is the operator,
    but presenting any credential disables that implicit trust. This is what
    makes local agent testing safe: a bad token is always a 401, and the agent
    token always lands in role="agent" instead of being upgraded to admin.
    """
    auth_header = request.headers.get("authorization")
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
    raw_cookie_header = request.headers.get("cookie", "")
    cookie_name_re = rf"(?:^|;\s*){re.escape(SESSION_COOKIE_NAME)}(?:=|;|$)"
    cookie_present = cookie_val is not None or re.search(cookie_name_re, raw_cookie_header) is not None

    if auth_header is not None:
        actor = verify_bearer_token(auth_header)
        if actor is None:
            raise HTTPException(status_code=401, detail="Invalid bearer token")
        return actor

    if cookie_present:
        actor = verify_session_cookie(cookie_val)
        if actor is None:
            raise HTTPException(status_code=401, detail="Invalid session cookie")
        return actor

    if is_auth_required() or not _is_local_implicit_peer(request):
        raise HTTPException(status_code=401, detail="Authentication required")

    return ActorContext(role="admin", auth_method="local_loopback", expires_at=None)


# Compatibility aliases for integration code that names the resolver a little
# differently. They all share the same security rules above.
resolve_actor_context = resolve_actor
resolve_request_actor = resolve_actor


def require_admin(request: Request) -> ActorContext:
    """FastAPI dependency that lets only the operator through."""
    actor = resolve_actor(request)
    if actor.role != "admin":
        raise HTTPException(status_code=403, detail="Uprawnienia wyłącznie dla operatora (admin).")
    return actor


class SlidingQuotaLimiter:
    """Bounded in-memory sliding-window quota counter."""

    def __init__(
        self,
        default_limit: int,
        window_s: int,
        env_key: str,
        exceeded_detail: str,
        max_keys: int = 1024,
    ):
        self.default_limit = default_limit
        self.window_s = window_s
        self.env_key = env_key
        self.exceeded_detail = exceeded_detail
        self.max_keys = max_keys
        self._events: OrderedDict[str, deque[tuple[float, str]]] = OrderedDict()
        self._lock = threading.Lock()

    def _effective_limit(self) -> int:
        try:
            return max(0, int(os.getenv(self.env_key, str(self.default_limit))))
        except (TypeError, ValueError):
            return self.default_limit

    def _prune(self, key: str, now: float) -> deque[tuple[float, str]]:
        q = self._events.get(key)
        if q is None:
            return deque()
        cutoff = now - self.window_s
        while q and q[0][0] <= cutoff:
            q.popleft()
        if not q:
            self._events.pop(key, None)
        return q

    def check(self, key: str, now: Optional[float] = None) -> dict:
        """Consumes one quota slot or raises HTTP 429 when the window is full."""
        t = time.monotonic() if now is None else now
        with self._lock:
            q = self._prune(key, t)
            limit = self._effective_limit()
            if len(q) >= limit:
                oldest = q[0][0] if q else t
                retry_after = max(1, int(self.window_s - (t - oldest)))
                raise HTTPException(
                    status_code=429,
                    detail=self.exceeded_detail,
                    headers={"Retry-After": str(retry_after)},
                )

            token = uuid.uuid4().hex
            q.append((t, token))
            self._events[key] = q
            self._events.move_to_end(key)
            while len(self._events) > self.max_keys:
                self._events.popitem(last=False)

            return {
                "allowed": True,
                "limit": limit,
                "remaining": max(0, limit - len(q)),
                "window_s": self.window_s,
                "reservation": token,
            }

    def release(self, key: str, reservation: str) -> bool:
        """Returns one previously consumed slot identified by its reservation token."""
        if not reservation:
            return False
        with self._lock:
            q = self._events.get(key)
            if not q:
                return False
            for idx, (_ts, tok) in enumerate(q):
                if tok == reservation:
                    del q[idx]
                    if not q:
                        self._events.pop(key, None)
                    return True
            return False

    def peek(self, key: str, now: Optional[float] = None) -> dict:
        """Reads quota state without consuming a slot."""
        t = time.monotonic() if now is None else now
        with self._lock:
            q = self._prune(key, t)
            limit = self._effective_limit()
            return {
                "limit": limit,
                "used": len(q),
                "remaining": max(0, limit - len(q)),
                "window_s": self.window_s,
            }

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


agent_llm_quota_limiter = SlidingQuotaLimiter(
    default_limit=30,
    window_s=3600,
    env_key="AGENT_LLM_HOURLY_LIMIT",
    exceeded_detail="Przekroczono godzinny limit wywołań LLM dla roli agent.",
)
agent_upload_quota_limiter = SlidingQuotaLimiter(
    default_limit=40,
    window_s=3600,
    env_key="AGENT_UPLOAD_HOURLY_LIMIT",
    exceeded_detail="Przekroczono godzinny limit uploadów dla roli agent.",
)
agent_persona_read_quota_limiter = SlidingQuotaLimiter(
    default_limit=12,
    window_s=3600,
    env_key="AGENT_PERSONA_READ_HOURLY_LIMIT",
    exceeded_detail="Przekroczono godzinny limit odczytów briefu persony dla roli agent.",
)
agent_suggestion_quota_limiter = SlidingQuotaLimiter(
    default_limit=3,
    window_s=3600,
    env_key="AGENT_SUGGESTION_HOURLY_LIMIT",
    exceeded_detail="Przekroczono godzinny limit propozycji persony dla roli agent.",
)


def _check_agent_quota(actor: ActorContext, limiter: SlidingQuotaLimiter) -> dict:
    if actor.role != "agent":
        return {"allowed": True, "unlimited": True}
    return limiter.check("agent")


def check_agent_llm_quota(actor: ActorContext) -> dict:
    """Consumes one LLM quota slot for the untrusted agent role."""
    return _check_agent_quota(actor, agent_llm_quota_limiter)


def release_agent_llm_quota(actor: ActorContext, reservation: Optional[str]) -> bool:
    """Refunds a consumed LLM slot when no provider actually answered."""
    if actor.role != "agent" or not reservation:
        return False
    return agent_llm_quota_limiter.release("agent", reservation)


def check_agent_upload_quota(actor: ActorContext) -> dict:
    """Consumes one upload quota slot for the untrusted agent role."""
    return _check_agent_quota(actor, agent_upload_quota_limiter)


def check_agent_persona_read_quota(actor: ActorContext) -> dict:
    """Consumes one persona-brief read quota slot for the untrusted agent role."""
    return _check_agent_quota(actor, agent_persona_read_quota_limiter)


def check_agent_suggestion_quota(actor: ActorContext) -> dict:
    """Consumes one persona-suggestion write quota slot for the untrusted agent role."""
    return _check_agent_quota(actor, agent_suggestion_quota_limiter)


def get_agent_quota_status(actor: ActorContext) -> Optional[dict]:
    """Returns non-consuming hourly quota telemetry for the agent role."""
    if actor.role != "agent":
        return None
    return {
        "llm": agent_llm_quota_limiter.peek("agent"),
        "upload": agent_upload_quota_limiter.peek("agent"),
    }


class IdempotencyStore:
    """Bounded, thread-safe in-memory idempotency cache for mutating agent REST calls.

    Keyed by (actor_role, method_and_path, idempotency_key) storing
    (payload_sha256, response_body, created_at). Entries expire after `ttl_s`
    seconds and the oldest are evicted beyond `max_entries`.
    """

    def __init__(self, ttl_s: int = 900, max_entries: int = 512) -> None:
        self._ttl_s = ttl_s
        self._max_entries = max_entries
        self._entries: OrderedDict[tuple[str, str, str], tuple[str, dict, float]] = OrderedDict()
        self._lock = threading.Lock()

    def _prune_locked(self, now: float) -> None:
        expired = [
            key for key, (_h, _b, created_at) in self._entries.items()
            if now - created_at >= self._ttl_s
        ]
        for key in expired:
            del self._entries[key]

    def lookup(self, scope_key: tuple[str, str, str], payload_hash: str) -> Optional[dict]:
        """Returns a deep copy of the cached response body for a replayed request.

        Raises HTTP 409 when the same key was already used with a different payload.
        """
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            entry = self._entries.get(scope_key)
            if entry is None:
                return None
            stored_hash, response_body, _created_at = entry
            if stored_hash != payload_hash:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency-Key został już użyty z innym payloadem.",
                )
            self._entries.move_to_end(scope_key)
            return copy.deepcopy(response_body)

    def store(self, scope_key: tuple[str, str, str], payload_hash: str, response_body: dict) -> None:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self._entries[scope_key] = (payload_hash, copy.deepcopy(response_body), now)
            self._entries.move_to_end(scope_key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()


idempotency_store = IdempotencyStore()


def reset_agent_quotas() -> None:
    """Clears both agent quota windows and the idempotency cache. Intended for tests."""
    agent_llm_quota_limiter.reset()
    agent_upload_quota_limiter.reset()
    agent_persona_read_quota_limiter.reset()
    agent_suggestion_quota_limiter.reset()
    idempotency_store.reset()

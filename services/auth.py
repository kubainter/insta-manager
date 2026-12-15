"""
Hardened two-role authentication, signed HttpOnly session cookies,
sliding-window IP brute-force protection, and operator kill-switch for `agent`.

Plan 010 Phase B — shared with Plan 021 (ActorContext).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Literal, Optional

from fastapi import Request

from core.db import get_app_setting, set_app_setting
from services.alerter import send_alert

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "insta_session"
SESSION_VERSION = "v1"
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
    - In public mode, OPERATOR_API_TOKEN is mandatory and >= 32 chars.
    - If AGENT_API_TOKEN is configured, it must be >= 32 chars and distinct from OPERATOR_API_TOKEN.
    """
    op_tok = get_operator_token()
    ag_tok = get_agent_token()

    if is_public_mode():
        if not op_tok or len(op_tok) < MIN_TOKEN_LEN:
            raise RuntimeError(
                f"DEPLOYMENT_MODE=public requires OPERATOR_API_TOKEN with at least {MIN_TOKEN_LEN} characters."
            )
    elif is_auth_required():
        if not op_tok or len(op_tok) < MIN_TOKEN_LEN:
            raise RuntimeError(
                f"REQUIRE_AUTH_LOCAL=1 requires OPERATOR_API_TOKEN with at least {MIN_TOKEN_LEN} characters."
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

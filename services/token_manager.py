"""Credential lifecycle owner for Instagram, Facebook Page and Threads.

TokenManager is the only runtime reader of social OAuth tokens. Environment
variables are a one-time bootstrap import into the encrypted social_accounts
vault; rotation and status updates persist back to publisher.db, never .env.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from core.db import (
    DEFAULT_DB_PATH,
    compare_and_swap_social_token,
    get_social_account,
    list_social_accounts,
    update_social_account,
    upsert_social_account,
)
from services.vault import decrypt_token, encrypt_token

logger = logging.getLogger(__name__)

PROVIDERS = ("instagram", "facebook_page", "threads")
ROTATING_PROVIDERS = {"threads"}
TROUBLE_STATUSES = {"refresh_needed", "revoked", "expired"}
_PROVIDER_LOCKS: Dict[str, asyncio.Lock] = {}

_PROVIDER_ENV = {
    "instagram": ("META_UNIFIED_ACCESS_TOKEN", "INSTAGRAM_BUSINESS_ACCOUNT_ID", "unified"),
    "facebook_page": ("FB_PAGE_ACCESS_TOKEN", "FB_PAGE_ID", "facebook_page"),
    "threads": ("THREADS_ACCESS_TOKEN", "THREADS_USER_ID", "threads"),
}

GRAPH_VERSION_DEFAULT = "v24.0"
THREADS_BASE = "https://graph.threads.net/v1.0"
THREADS_REFRESH_URL = "https://graph.threads.net/refresh_access_token"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _epoch_iso(value: Any) -> Optional[str]:
    try:
        ts = int(value or 0)
    except (TypeError, ValueError):
        return None
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


class TokenManagerError(RuntimeError):
    pass


class TokenManager:
    """Owns vault import, token resolution, verification and rotation."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB_PATH,
        refresh_lead_days: int = 14,
    ) -> None:
        self.db_path = db_path
        self.refresh_lead = timedelta(days=refresh_lead_days)
        self._locks: Dict[str, asyncio.Lock] = {}
        self._refresh_failures: Dict[str, int] = {}
        self._refresh_backoff_until: Dict[str, float] = {}

    @staticmethod
    def _check_provider(provider: str) -> str:
        if provider not in _PROVIDER_ENV:
            raise ValueError(f"Unsupported social provider: {provider}")
        return provider

    def _lock_for(self, provider: str) -> asyncio.Lock:
        # Process-wide: publishers/scheduler often construct separate TokenManager
        # instances, so instance-local locks would not serialize rotation.
        if provider not in _PROVIDER_LOCKS:
            _PROVIDER_LOCKS[provider] = asyncio.Lock()
        return _PROVIDER_LOCKS[provider]

    @staticmethod
    def _safe_error(error: Any, token: str = "") -> str:
        text = str(error)
        if token:
            text = text.replace(token, "***")
        return text[:500]

    @staticmethod
    def _transient_api_failure(status_code: int) -> bool:
        return status_code in {408, 409, 425, 429} or status_code >= 500

    def _ensure_row(self, provider: str) -> Dict[str, Any]:
        """Creates/imports a provider row without ever logging secret material."""
        provider = self._check_provider(provider)
        token_env, account_env, credential_kind = _PROVIDER_ENV[provider]
        env_token = os.getenv(token_env, "").strip()
        env_account = os.getenv(account_env, "").strip()
        row = get_social_account(provider, db_path=self.db_path)

        if row is None:
            fields: Dict[str, Any] = {
                "external_account_id": env_account or None,
                "token_type": credential_kind,
                "status": "active" if env_token else "unconfigured",
            }
            if env_token:
                fields["access_token_enc"] = encrypt_token(env_token)
            row = upsert_social_account(provider, fields, db_path=self.db_path)
            if env_token:
                logger.info(
                    "Imported %s credential from environment bootstrap into encrypted social vault "
                    "(token value not logged).",
                    provider,
                )
            return row

        # An unconfigured placeholder must not block the one-time bootstrap when
        # the operator later supplies env values. Existing configured vault rows
        # are authoritative and are never overwritten by env.
        if not row.get("access_token_enc") and env_token:
            row = update_social_account(
                provider,
                {
                    "access_token_enc": encrypt_token(env_token),
                    "external_account_id": env_account or row.get("external_account_id"),
                    "token_type": row.get("token_type") or credential_kind,
                    "status": "active",
                    "last_error": None,
                },
                db_path=self.db_path,
            ) or row
            logger.info(
                "Imported %s credential from environment bootstrap into encrypted social vault "
                "(token value not logged).",
                provider,
            )

        # Account id is non-secret routing metadata. If an early bootstrap
        # imported a token before the operator supplied the id, a later env
        # value may fill that gap — without ever overwriting an existing id
        # or replacing the authoritative token ciphertext.
        if row.get("access_token_enc") and not (row.get("external_account_id") or "").strip() and env_account:
            row = update_social_account(
                provider,
                {"external_account_id": env_account},
                db_path=self.db_path,
            ) or row
            logger.info("Backfilled missing %s external account id from environment config.", provider)
        return row

    def _decrypt_row_token(self, row: Dict[str, Any]) -> Optional[str]:
        enc = row.get("access_token_enc")
        if not enc:
            return None
        return decrypt_token(enc)

    def peek_token(self, provider: str) -> Optional[str]:
        """Synchronous current-token read used to initialize publishers."""
        row = self._ensure_row(provider)
        return self._decrypt_row_token(row)

    def get_account_id(self, provider: str) -> str:
        row = self._ensure_row(provider)
        return (row.get("external_account_id") or "").strip()

    def get_credential_source(self, provider: str) -> str:
        provider = self._check_provider(provider)
        return _PROVIDER_ENV[provider][2]

    async def get_token(self, provider: str) -> Optional[str]:
        """
        Async resolution for publishers. Rotating providers are refreshed when
        their persisted refresh_after/unknown-expiry lifecycle says it is due.
        """
        provider = self._check_provider(provider)
        row = self._ensure_row(provider)
        if provider in ROTATING_PROVIDERS and self._refresh_due(row):
            await self.refresh_provider(provider)
            row = get_social_account(provider, db_path=self.db_path) or row
        return self._decrypt_row_token(row)

    def _refresh_after_for(self, expires_at: Optional[str]) -> Optional[str]:
        expiry = _parse_iso(expires_at)
        if not expiry:
            return None
        return _iso(expiry - self.refresh_lead)

    def _refresh_due(self, row: Dict[str, Any]) -> bool:
        if not row.get("access_token_enc"):
            return False
        now = _utcnow()
        status = row.get("status")
        if status in TROUBLE_STATUSES:
            return True
        refresh_after = _parse_iso(row.get("refresh_after"))
        if refresh_after and now >= refresh_after:
            return True
        expires_at = _parse_iso(row.get("expires_at"))
        if expires_at and now >= expires_at:
            return True
        # Threads is rotating; without real expiry metadata we cannot know
        # whether it is inside the refresh window, so establish metadata once.
        return expires_at is None

    def get_account_status(self, provider: str) -> Dict[str, Any]:
        """Sanitized operator-facing row state — ciphertext never leaves this boundary."""
        row = self._ensure_row(provider)
        scopes_raw = row.get("scopes_json")
        try:
            scopes = json.loads(scopes_raw) if scopes_raw else None
        except Exception:
            scopes = None
        configured = bool(row.get("access_token_enc"))
        return {
            "provider": provider,
            "configured": configured,
            "external_account_id": row.get("external_account_id"),
            "username": row.get("username"),
            "token_type": row.get("token_type"),
            "scopes": scopes,
            "expires_at": row.get("expires_at"),
            "refresh_after": row.get("refresh_after"),
            "last_refresh_at": row.get("last_refresh_at"),
            "status": row.get("status") or ("active" if configured else "unconfigured"),
            "last_error": row.get("last_error"),
            "credential_source": self.get_credential_source(provider),
        }

    def list_account_statuses(self) -> Dict[str, Dict[str, Any]]:
        return {provider: self.get_account_status(provider) for provider in PROVIDERS}

    def record_verification(
        self,
        provider: str,
        ok: bool,
        debug: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        provider = self._check_provider(provider)
        row = self._ensure_row(provider)
        if not row.get("access_token_enc"):
            update_social_account(
                provider, {"status": "unconfigured", "last_error": error}, db_path=self.db_path
            )
            return

        debug = debug or {}
        expiry_candidates = [
            value for value in (
                _parse_iso(debug.get("expires_at")),
                _parse_iso(debug.get("data_access_expires_at")),
            ) if value is not None
        ]
        expiry = min(expiry_candidates) if expiry_candidates else None
        expires_at = _iso(expiry) if expiry else None
        fields: Dict[str, Any] = {
            "last_error": None if ok else (error or "token verification failed"),
        }
        # Only introspection payloads may overwrite lifecycle timestamps. A
        # plain verify (especially Threads /me) carries no expiry data and must
        # not erase the refresh_after learned during rotation.
        if "expires_at" in debug or "data_access_expires_at" in debug:
            fields["expires_at"] = expires_at
            fields["refresh_after"] = (
                self._refresh_after_for(expires_at) if provider in ROTATING_PROVIDERS else None
            )
        scopes = debug.get("scopes")
        if scopes is not None:
            fields["scopes_json"] = json.dumps(sorted(scopes), ensure_ascii=False)
        if debug.get("token_type") or debug.get("type"):
            fields["token_type"] = debug.get("token_type") or debug.get("type")
        if ok:
            fields["status"] = "active"
        else:
            existing_expiry = _parse_iso(expires_at or row.get("expires_at"))
            fields["status"] = (
                "expired" if existing_expiry and existing_expiry <= _utcnow() else "revoked"
            )
        update_social_account(provider, fields, db_path=self.db_path)

    async def verify_provider(self, provider: str) -> Dict[str, Any]:
        """Live provider verification; network errors do not masquerade as revocation."""
        provider = self._check_provider(provider)
        row = self._ensure_row(provider)
        token = self._decrypt_row_token(row)
        account_id = (row.get("external_account_id") or "").strip()
        if not token:
            return {
                "configured": False,
                "ok": False,
                "detail": f"brak credential vault dla {provider}",
                "status": "unconfigured",
            }

        try:
            async with httpx.AsyncClient(timeout=15) as cl:
                if provider == "instagram":
                    version = os.getenv("META_API_VERSION", GRAPH_VERSION_DEFAULT).strip() or GRAPH_VERSION_DEFAULT
                    base = f"https://graph.facebook.com/{version}"
                    if not account_id:
                        return {"configured": False, "ok": False, "detail": "brak INSTAGRAM_BUSINESS_ACCOUNT_ID", "status": "unconfigured"}
                    r = await cl.get(
                        f"{base}/{account_id}",
                        params={"fields": "id,username"},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    data = r.json()
                    if r.status_code >= 400 or "error" in data:
                        detail = self._safe_error((data.get("error") or {}).get("message", "błąd API"), token)
                        if self._transient_api_failure(r.status_code):
                            update_social_account(provider, {"last_error": detail}, db_path=self.db_path)
                            return {"configured": True, "ok": False, "detail": detail, "network_error": True, "status": row.get("status") or "active"}
                        self.record_verification(provider, False, error=detail)
                        return {"configured": True, "ok": False, "detail": detail, "status": "revoked"}
                    debug: Dict[str, Any] = {}
                    try:
                        d = await cl.get(
                            f"{base}/debug_token",
                            params={"input_token": token},
                            headers={"Authorization": f"Bearer {token}"},
                        )
                        info = (d.json() or {}).get("data") or {}
                        granular = info.get("granular_scopes") or []
                        scopes = sorted(
                            {str(s).strip() for s in (info.get("scopes") or []) if str(s).strip()}
                            | {
                                part.strip()
                                for g in granular
                                if isinstance(g, dict)
                                for part in str(g.get("scope") or "").split(",")
                                if part.strip()
                            }
                        )
                        debug = {
                            "is_valid": info.get("is_valid"),
                            "token_type": info.get("type"),
                            "expires_at": _epoch_iso(info.get("expires_at")),
                            "data_access_expires_at": _epoch_iso(info.get("data_access_expires_at")),
                        }
                        if "scopes" in info or "granular_scopes" in info:
                            debug["scopes"] = scopes
                    except Exception:
                        debug = {}
                    username = data.get("username")
                    update_social_account(
                        provider,
                        {"username": username or row.get("username")},
                        db_path=self.db_path,
                    )
                    self.record_verification(provider, True, debug=debug)
                    return {
                        "configured": True,
                        "ok": True,
                        "detail": f"unified token OK · @{username}" if username else "unified token OK",
                        "debug": debug,
                        "status": "active",
                    }

                if provider == "facebook_page":
                    version = os.getenv("META_API_VERSION", GRAPH_VERSION_DEFAULT).strip() or GRAPH_VERSION_DEFAULT
                    r = await cl.get(
                        f"https://graph.facebook.com/{version}/{account_id}",
                        params={"fields": "id,name"},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    data = r.json()
                    if r.status_code >= 400 or "error" in data:
                        detail = self._safe_error((data.get("error") or {}).get("message", "błąd API"), token)
                        if self._transient_api_failure(r.status_code):
                            update_social_account(provider, {"last_error": detail}, db_path=self.db_path)
                            return {"configured": True, "ok": False, "detail": detail, "network_error": True, "status": row.get("status") or "active"}
                        self.record_verification(provider, False, error=detail)
                        return {"configured": True, "ok": False, "detail": detail, "status": "revoked"}
                    update_social_account(
                        provider,
                        {"username": data.get("name") or row.get("username")},
                        db_path=self.db_path,
                    )
                    self.record_verification(provider, True)
                    return {"configured": True, "ok": True, "detail": f"strona: {data.get('name', account_id)}", "status": "active"}

                r = await cl.get(
                    f"{THREADS_BASE}/me",
                    params={"fields": "id,username"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                data = r.json()
                if r.status_code >= 400 or "error" in data:
                    detail = self._safe_error((data.get("error") or {}).get("message", "błąd API"), token)
                    if self._transient_api_failure(r.status_code):
                        update_social_account(provider, {"last_error": detail}, db_path=self.db_path)
                        return {"configured": True, "ok": False, "detail": detail, "network_error": True, "status": row.get("status") or "active"}
                    self.record_verification(provider, False, error=detail)
                    return {"configured": True, "ok": False, "detail": detail, "status": "revoked"}
                update_social_account(
                    provider,
                    {
                        "username": data.get("username") or row.get("username"),
                        "external_account_id": str(data.get("id") or account_id or "") or None,
                    },
                    db_path=self.db_path,
                )
                self.record_verification(provider, True)
                return {"configured": True, "ok": True, "detail": f"@{data.get('username', '?')}", "status": "active"}
        except Exception as e:
            detail = self._safe_error(e, token)
            # Network/transient failures are visible but do not revoke a possibly
            # healthy credential. Refresh state machines decide retries separately.
            update_social_account(provider, {"last_error": detail}, db_path=self.db_path)
            return {
                "configured": True,
                "ok": False,
                "detail": f"network: {detail}",
                "network_error": True,
                "status": row.get("status") or "active",
            }

        raise TokenManagerError(f"Unsupported provider path: {provider}")

    async def refresh_provider(self, provider: str, force: bool = False) -> bool:
        """Refreshes rotating providers. Currently only Threads supports rotation."""
        provider = self._check_provider(provider)
        if provider not in ROTATING_PROVIDERS:
            return False
        row = self._ensure_row(provider)
        old_enc = row.get("access_token_enc")
        if not old_enc:
            return False
        if not force and not self._refresh_due(row):
            return False

        backoff_until = self._refresh_backoff_until.get(provider, 0.0)
        if time.time() < backoff_until and not force:
            return False

        async with self._lock_for(provider):
            row = get_social_account(provider, db_path=self.db_path) or row
            old_enc = row.get("access_token_enc")
            if not old_enc:
                return False
            token = self._decrypt_row_token(row) or ""
            try:
                async with httpx.AsyncClient(timeout=15) as cl:
                    r = await cl.get(
                        THREADS_REFRESH_URL,
                        params={"grant_type": "th_refresh_token", "access_token": token},
                    )
                data = r.json()
                new_token = data.get("access_token")
                if r.status_code >= 400 or not new_token:
                    raise TokenManagerError((data.get("error") or {}).get("message") or "refresh rejected")
            except Exception as e:
                count = self._refresh_failures.get(provider, 0) + 1
                self._refresh_failures[provider] = count
                backoff_s = min(6 * 3600, 300 * (2 ** max(0, count - 1)))
                self._refresh_backoff_until[provider] = time.time() + backoff_s
                detail = self._safe_error(e, token)
                fields: Dict[str, Any] = {"last_error": detail}
                if count >= 2:
                    fields["status"] = "refresh_needed"
                update_social_account(provider, fields, db_path=self.db_path)
                logger.warning("%s token refresh failed (attempt %s): %s", provider, count, detail)
                return False

            now = _utcnow()
            expires_at = None
            refresh_after = None
            try:
                expires_in = int(data.get("expires_in") or 0)
            except (TypeError, ValueError):
                expires_in = 0
            if expires_in > 0:
                expiry = now + timedelta(seconds=expires_in)
                expires_at = _iso(expiry)
                refresh_after = _iso(expiry - self.refresh_lead)

            fields = {
                "access_token_enc": encrypt_token(new_token),
                "expires_at": expires_at,
                "refresh_after": refresh_after,
                "last_refresh_at": _iso(now),
                "status": "active",
                "last_error": None,
            }
            swapped = compare_and_swap_social_token(
                provider, old_enc, fields, db_path=self.db_path
            )
            if not swapped:
                # Another writer won the rotation race; the row now holds the
                # winning ciphertext, which is the desired single-writer outcome.
                logger.info("%s token rotation race lost; using freshly rotated vault row", provider)
            self._refresh_failures[provider] = 0
            self._refresh_backoff_until.pop(provider, None)
            logger.info(
                "%s token refreshed in encrypted vault (expires_in=%s).",
                provider,
                data.get("expires_in"),
            )
            return True

    async def maintain_provider(self, provider: str) -> Dict[str, Any]:
        """One lifecycle pass: refresh when due, then verify and persist status."""
        provider = self._check_provider(provider)
        row = self._ensure_row(provider)
        if not row.get("access_token_enc"):
            status = self.get_account_status(provider)
            return {"configured": False, "ok": False, "refreshed": False, **status}

        refreshed = False
        if provider in ROTATING_PROVIDERS and self._refresh_due(row):
            refreshed = await self.refresh_provider(provider)
        verification = await self.verify_provider(provider)
        status = self.get_account_status(provider)
        return {**status, **verification, "refreshed": refreshed}

    async def maintenance(self) -> Dict[str, Dict[str, Any]]:
        results = await asyncio.gather(
            *(self.maintain_provider(provider) for provider in PROVIDERS),
            return_exceptions=True,
        )
        out: Dict[str, Dict[str, Any]] = {}
        for provider, result in zip(PROVIDERS, results):
            if isinstance(result, Exception):
                out[provider] = {
                    "provider": provider,
                    "configured": bool(self.get_account_id(provider)),
                    "ok": False,
                    "refreshed": False,
                    "status": "active",
                    "detail": self._safe_error(result),
                }
            else:
                out[provider] = result
        return out

    async def startup_catchup(self) -> Dict[str, Dict[str, Any]]:
        """
        Startup lifecycle catch-up: rotating providers behind refresh_after or
        in trouble are refreshed immediately; every configured provider is then
        verified so downtime does not hide revocation.
        """
        jobs = []
        for provider in PROVIDERS:
            row = self._ensure_row(provider)
            if row.get("access_token_enc"):
                jobs.append((provider, row))

        async def one(provider: str, row: Dict[str, Any]) -> Dict[str, Any]:
            refreshed = False
            if provider in ROTATING_PROVIDERS and (
                self._refresh_due(row) or row.get("status") in TROUBLE_STATUSES
            ):
                refreshed = await self.refresh_provider(provider)
            verification = await self.verify_provider(provider)
            status = self.get_account_status(provider)
            return {**status, **verification, "refreshed": refreshed}

        if not jobs:
            return {}
        results = await asyncio.gather(
            *(one(provider, row) for provider, row in jobs), return_exceptions=True
        )
        return {
            provider: result if not isinstance(result, Exception) else {
                "provider": provider,
                "ok": False,
                "refreshed": False,
                "detail": self._safe_error(result),
                "status": "refresh_needed",
            }
            for (provider, _), result in zip(jobs, results)
        }

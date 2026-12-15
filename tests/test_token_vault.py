import os
from datetime import datetime, timedelta, timezone

import pytest

from core.db import get_social_account, init_db, update_social_account
from services.token_manager import TokenManager
from services.vault import VaultError, decrypt_token, encrypt_token, generate_key


def _assert_secret_equal(actual, expected):
    if actual != expected:
        raise AssertionError("credential mismatch (values redacted)")


def test_vault_encrypt_decrypt_roundtrip_and_ciphertext_hides_plaintext():
    key = generate_key()
    ciphertext = encrypt_token("vault-test-token", key=key)
    assert ciphertext != "vault-test-token"
    assert "vault-test-token" not in ciphertext
    _assert_secret_equal(decrypt_token(ciphertext, key=key), "vault-test-token")


def test_vault_wrong_key_fails_closed():
    ciphertext = encrypt_token("vault-test-token", key=generate_key())
    with pytest.raises(VaultError):
        decrypt_token(ciphertext, key=generate_key())


def test_token_manager_imports_env_once_and_vault_stays_authoritative(tmp_path, monkeypatch):
    db_path = tmp_path / "publisher.db"
    init_db(db_path)
    monkeypatch.setenv("META_UNIFIED_ACCESS_TOKEN", "bootstrap-token")
    monkeypatch.setenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "ig-1")

    manager = TokenManager(db_path=db_path)
    _assert_secret_equal(manager.peek_token("instagram"), "bootstrap-token")
    assert manager.get_account_id("instagram") == "ig-1"

    monkeypatch.setenv("META_UNIFIED_ACCESS_TOKEN", "replacement-token")
    _assert_secret_equal(manager.peek_token("instagram"), "bootstrap-token")
    row = get_social_account("instagram", db_path=db_path)
    assert row is not None
    assert "bootstrap-token" not in row["access_token_enc"]
    _assert_secret_equal(decrypt_token(row["access_token_enc"]), "bootstrap-token")


def test_token_manager_backfills_missing_account_id_from_env_without_touching_token(tmp_path, monkeypatch):
    db_path = tmp_path / "publisher.db"
    init_db(db_path)
    monkeypatch.setenv("META_UNIFIED_ACCESS_TOKEN", "bootstrap-token")
    monkeypatch.delenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", raising=False)

    manager = TokenManager(db_path=db_path)
    _assert_secret_equal(manager.peek_token("instagram"), "bootstrap-token")
    assert manager.get_account_id("instagram") == ""

    monkeypatch.setenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "ig-late")
    assert manager.get_account_id("instagram") == "ig-late"
    row = get_social_account("instagram", db_path=db_path)
    _assert_secret_equal(decrypt_token(row["access_token_enc"]), "bootstrap-token")


def test_token_manager_status_is_sanitized_and_lifecycle_fields_roundtrip(tmp_path, monkeypatch):
    db_path = tmp_path / "publisher.db"
    init_db(db_path)
    monkeypatch.setenv("THREADS_ACCESS_TOKEN", "threads-bootstrap")
    manager = TokenManager(db_path=db_path)
    assert manager.peek_token("threads") is not None

    expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    refresh_after = (datetime.now(timezone.utc) + timedelta(days=16)).isoformat()
    update_social_account(
        "threads",
        {"expires_at": expires, "refresh_after": refresh_after, "last_error": "operator-visible"},
        db_path=db_path,
    )
    status = manager.get_account_status("threads")
    assert status["configured"] is True
    assert status["status"] == "active"
    assert status["expires_at"] == expires
    assert status["refresh_after"] == refresh_after
    assert status["last_error"] == "operator-visible"
    assert "access_token_enc" not in status
    serialized = str(status)
    assert "threads-bootstrap" not in serialized


def test_token_manager_failed_refresh_marks_refresh_needed_without_secret_leak(tmp_path, monkeypatch):
    db_path = tmp_path / "publisher.db"
    init_db(db_path)
    monkeypatch.setenv("THREADS_ACCESS_TOKEN", "threads-old")
    manager = TokenManager(db_path=db_path)
    assert manager.peek_token("threads") is not None

    class Resp:
        status_code = 400

        def json(self):
            return {"error": {"message": "bad token threads-old"}}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *args, **kwargs):
            return Resp()

    monkeypatch.setattr("services.token_manager.httpx.AsyncClient", lambda *a, **kw: Client())

    async def run():
        assert await manager.refresh_provider("threads", force=True) is False
        assert await manager.refresh_provider("threads", force=True) is False

    import asyncio
    asyncio.run(run())

    row = get_social_account("threads", db_path=db_path)
    assert row["status"] == "refresh_needed"
    assert "threads-old" not in (row["last_error"] or "")
    _assert_secret_equal(decrypt_token(row["access_token_enc"]), "threads-old")


def test_legacy_meta_access_token_is_not_imported(tmp_path, monkeypatch):
    db_path = tmp_path / "publisher.db"
    init_db(db_path)
    monkeypatch.setenv("META_" + "ACCESS_TOKEN", "legacy-token")
    monkeypatch.setenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "ig-1")
    manager = TokenManager(db_path=db_path)
    assert manager.peek_token("instagram") is None
    assert manager.get_account_status("instagram")["status"] == "unconfigured"


def test_instagram_invalid_is_verify_only_and_marks_revoked(tmp_path, monkeypatch):
    db_path = tmp_path / "publisher.db"
    init_db(db_path)
    monkeypatch.setenv("META_UNIFIED_ACCESS_TOKEN", "ig-invalid")
    monkeypatch.setenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "ig-1")
    manager = TokenManager(db_path=db_path)
    assert manager.peek_token("instagram") is not None

    class Resp:
        status_code = 401

        def json(self):
            return {"error": {"message": "invalid credential"}}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *args, **kwargs):
            return Resp()

    monkeypatch.setattr("services.token_manager.httpx.AsyncClient", lambda *a, **kw: Client())

    import asyncio
    async def run():
        assert await manager.refresh_provider("instagram", force=True) is False
        result = await manager.verify_provider("instagram")
        assert result["ok"] is False
        assert result["status"] == "revoked"

    asyncio.run(run())
    row = get_social_account("instagram", db_path=db_path)
    assert row["status"] == "revoked"
    _assert_secret_equal(decrypt_token(row["access_token_enc"]), "ig-invalid")


def test_startup_catchup_refreshes_due_threads_token(tmp_path, monkeypatch):
    db_path = tmp_path / "publisher.db"
    init_db(db_path)
    monkeypatch.setenv("THREADS_ACCESS_TOKEN", "threads-old")
    manager = TokenManager(db_path=db_path)
    assert manager.peek_token("threads") is not None
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    update_social_account("threads", {"refresh_after": past}, db_path=db_path)

    class Resp:
        def __init__(self, payload, status_code=200):
            self.payload = payload
            self.status_code = status_code

        def json(self):
            return self.payload

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            if "refresh_access_token" in url:
                return Resp({"access_token": "threads-new", "expires_in": 5184000})
            return Resp({"id": "th-1", "username": "operator"})

    monkeypatch.setattr("services.token_manager.httpx.AsyncClient", lambda *a, **kw: Client())

    import asyncio
    result = asyncio.run(manager.startup_catchup())
    assert result["threads"]["refreshed"] is True
    row = get_social_account("threads", db_path=db_path)
    assert row["status"] == "active"
    assert row["last_refresh_at"] is not None
    _assert_secret_equal(decrypt_token(row["access_token_enc"]), "threads-new")

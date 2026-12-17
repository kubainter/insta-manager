"""
Plan 010 Phase B — Internet-facing auth boundary, two-role sessions,
full-surface lockdown, rate limiting, and media security headers.
"""
from __future__ import annotations

from pathlib import Path
import time

import pytest
from fastapi.testclient import TestClient

from main import app
from services.auth import (
    SESSION_COOKIE_NAME,
    login_rate_limiter,
    mint_session_cookie,
    set_agent_access_enabled,
    validate_auth_startup_config,
    verify_session_cookie,
)
from services.media_links import MediaLinkRegistry, media_links

OP_TOKEN = "op_" + "a" * 36
AG_TOKEN = "ag_" + "b" * 36


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    login_rate_limiter.reset()
    yield
    login_rate_limiter.reset()


def test_public_mode_refuses_startup_without_valid_operator_token(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.delenv("OPERATOR_API_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_API_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="OPERATOR_API_TOKEN"):
        validate_auth_startup_config()

    monkeypatch.setenv("OPERATOR_API_TOKEN", "too-short")
    with pytest.raises(RuntimeError, match="OPERATOR_API_TOKEN"):
        validate_auth_startup_config()

    # Human operator passwords with >= 12 chars and special characters are accepted
    monkeypatch.setenv("OPERATOR_API_TOKEN", "Str0ng!Pass#9")
    validate_auth_startup_config()

    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", OP_TOKEN)
    with pytest.raises(RuntimeError, match="must not equal"):
        validate_auth_startup_config()

    monkeypatch.setenv("AGENT_API_TOKEN", "short")
    with pytest.raises(RuntimeError, match="AGENT_API_TOKEN"):
        validate_auth_startup_config()

    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)
    validate_auth_startup_config()  # passes cleanly


def test_public_mode_blocks_unauthenticated_api_assets_exports_and_docs(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)

    c = TestClient(app)
    assert c.get("/api/kanban").status_code == 401
    assert c.get("/api/health/services").status_code == 401
    assert c.get("/api/meta/status").status_code == 401
    assert c.get("/assets/uploads/nonexistent.jpg").status_code == 401
    assert c.get("/exports/nonexistent.png").status_code == 401
    assert c.get("/docs").status_code == 404
    assert c.get("/redoc").status_code == 404
    assert c.get("/openapi.json").status_code == 404
    # Frontend shell remains reachable so the login form can render
    assert c.get("/").status_code == 200


def test_head_root_matches_get_and_carries_app_security_headers(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)

    c = TestClient(app, base_url="https://testserver")
    r_get = c.get("/")
    r_head = c.head("/")
    assert r_get.status_code == 200
    assert r_head.status_code == 200
    assert r_head.content == b""

    for res in (r_get, r_head):
        assert res.headers.get("x-content-type-options") == "nosniff"
        assert res.headers.get("x-frame-options") == "DENY"
        assert res.headers.get("referrer-policy") == "no-referrer"
        assert res.headers.get("permissions-policy") == "geolocation=(), microphone=(), camera=()"
        assert res.headers.get("strict-transport-security") == "max-age=15552000"


def test_security_headers_on_auth_denial_and_local_mode_omits_hsts(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)

    c = TestClient(app)
    denied = c.head("/api/kanban")
    assert denied.status_code == 401
    assert denied.headers.get("x-content-type-options") == "nosniff"
    assert denied.headers.get("x-frame-options") == "DENY"
    assert denied.headers.get("strict-transport-security") == "max-age=15552000"

    monkeypatch.setenv("DEPLOYMENT_MODE", "local")
    local_res = TestClient(app).get("/")
    assert local_res.status_code == 200
    assert local_res.headers.get("x-frame-options") == "DENY"
    assert "strict-transport-security" not in local_res.headers


def test_login_sets_httponly_cookie_and_unlocks_api_and_assets(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)

    sample = Path("assets/uploads/_test_auth_sample.txt")
    sample.write_bytes(b"hello-media")
    try:
        c = TestClient(app, base_url="https://testserver")
        res = c.post(
            "/api/auth/login",
            json={"username": "operator", "password": OP_TOKEN},
            headers={"X-Insta-Manager-Client": "local-ui"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["authenticated"] is True
        assert body["role"] == "admin"

        set_cookie = res.headers.get("set-cookie", "").lower()
        assert SESSION_COOKIE_NAME in set_cookie
        assert "httponly" in set_cookie
        assert "samesite=lax" in set_cookie
        assert "secure" in set_cookie

        assert c.get("/api/kanban").status_code == 200
        asset_res = c.get("/assets/uploads/_test_auth_sample.txt")
        assert asset_res.status_code == 200
        assert asset_res.headers.get("x-content-type-options") == "nosniff"
        assert "sandbox" in asset_res.headers.get("content-security-policy", "")

        # Logout clears session
        out = c.post("/api/auth/logout", headers={"X-Insta-Manager-Client": "local-ui"})
        assert out.status_code == 200
        assert c.get("/api/kanban").status_code == 401
    finally:
        sample.unlink(missing_ok=True)


def test_tampered_and_expired_cookies_rejected(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)

    cookie_val, _, _ = mint_session_cookie("admin", now=1_000_000)
    assert verify_session_cookie(cookie_val, now=1_000_010) is not None
    # Expired
    assert verify_session_cookie(cookie_val, now=1_000_000 + 200 * 3600) is None
    # Tampered signature
    tampered = cookie_val[:-4] + "0000"
    assert verify_session_cookie(tampered, now=1_000_010) is None

    c = TestClient(app)
    c.cookies.set(SESSION_COOKIE_NAME, tampered)
    assert c.get("/api/kanban").status_code == 401


def test_agent_role_permissions_bearer_hybrid_and_kill_switch(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)
    set_agent_access_enabled(True)

    # 1. Cookie login as agent
    c_agent = TestClient(app, base_url="https://testserver")
    res = c_agent.post("/api/auth/login", json={"username": "agent", "password": AG_TOKEN})
    assert res.status_code == 200
    assert res.json()["role"] == "agent"

    # Allowed read
    assert c_agent.get("/api/kanban").status_code == 200
    # Forbidden privileged routes -> 403
    hdrs = {"X-Insta-Manager-Client": "local-ui"}
    assert c_agent.post("/api/posts/p1/approve", json={"is_approved": True}, headers=hdrs).status_code == 403
    assert c_agent.post("/api/posts/p1/publish", headers=hdrs).status_code == 403
    assert c_agent.post("/api/posts/p1/schedule", json={"scheduled_for": "2026-12-31T10:00:00Z"}, headers=hdrs).status_code == 403
    assert c_agent.get("/api/meta/status").status_code == 403
    assert c_agent.get("/api/health/services").status_code == 403
    assert c_agent.delete("/api/kanban/card1", headers=hdrs).status_code == 403

    # 2. Hybrid Authorization: Bearer works without X-Insta-Manager-Client
    c_bearer = TestClient(app)
    bearer_hdr = {"Authorization": f"Bearer {AG_TOKEN}"}
    assert c_bearer.get("/api/kanban", headers=bearer_hdr).status_code == 200
    assert c_bearer.get("/api/meta/status", headers=bearer_hdr).status_code == 403

    # 3. Admin toggles kill-switch off -> existing agent cookie & bearer immediately locked out
    c_admin = TestClient(app, base_url="https://testserver")
    assert c_admin.post("/api/auth/login", json={"username": "operator", "password": OP_TOKEN}).status_code == 200
    kill_res = c_admin.post("/api/auth/agent-access", json={"enabled": False}, headers=hdrs)
    assert kill_res.status_code == 200
    assert kill_res.json()["agent_access_enabled"] is False

    assert c_agent.get("/api/kanban").status_code == 401
    assert c_bearer.get("/api/kanban", headers=bearer_hdr).status_code == 401
    # Re-enable for cleanliness
    set_agent_access_enabled(True)


def test_persona_and_game_memory_are_admin_only(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)
    set_agent_access_enabled(True)

    anon = TestClient(app)
    assert anon.get("/api/persona").status_code == 401
    assert anon.get("/api/games/x/memory").status_code == 401

    c_bearer = TestClient(app)
    bearer_hdr = {"Authorization": f"Bearer {AG_TOKEN}"}
    assert c_bearer.get("/api/persona", headers=bearer_hdr).status_code == 403
    assert c_bearer.get("/api/games/x/memory", headers=bearer_hdr).status_code == 403

    c_admin = TestClient(app, base_url="https://testserver")
    login = c_admin.post("/api/auth/login", json={"username": "operator", "password": OP_TOKEN})
    assert login.status_code == 200
    persona_res = c_admin.get("/api/persona")
    assert persona_res.status_code == 200
    assert "exists" in persona_res.json()
    assert c_admin.get("/api/games/nonexistent/memory").status_code == 404

    try:
        set_agent_access_enabled(False)
        assert c_bearer.get("/api/persona", headers=bearer_hdr).status_code == 401
        assert c_bearer.get("/api/games/x/memory", headers=bearer_hdr).status_code == 401
    finally:
        set_agent_access_enabled(True)

    assert c_bearer.get("/api/persona", headers=bearer_hdr).status_code == 403
    assert c_bearer.get("/api/games/x/memory", headers=bearer_hdr).status_code == 403


def test_login_rate_limiter_returns_429_on_6th_attempt(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)

    c = TestClient(app)
    for i in range(5):
        r = c.post("/api/auth/login", json={"username": "operator", "password": f"wrong-{i}"})
        assert r.status_code == 401

    r6 = c.post("/api/auth/login", json={"username": "operator", "password": "wrong-5"})
    assert r6.status_code == 429
    assert r6.headers.get("retry-after") == "900"


def test_public_media_once_headers_head_and_path_containment(monkeypatch, tmp_path):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)

    allowed_file = Path("assets/uploads/_test_once_public.png")
    allowed_file.write_bytes(b"pngbytes")
    outside_file = tmp_path / "secret_outside.txt"
    outside_file.write_bytes(b"secret")

    try:
        tok_ok = media_links.mint(allowed_file)
        assert len(tok_ok) >= 43  # 32 bytes base64url = 43 chars (256 bits)

        c = TestClient(app, base_url="https://testserver")
        r_head = c.head(f"/media/once/{tok_ok}")
        assert r_head.status_code == 200
        assert r_head.headers.get("x-content-type-options") == "nosniff"
        assert r_head.headers.get("cache-control") == "no-store"
        assert r_head.headers.get("content-security-policy") == "default-src 'none'; img-src 'self'; media-src 'self'; sandbox"

        r_get = c.get(f"/media/once/{tok_ok}")
        assert r_get.status_code == 200
        assert r_get.content == b"pngbytes"
        assert r_get.headers.get("content-security-policy") == "default-src 'none'; img-src 'self'; media-src 'self'; sandbox"
        media_links.revoke(tok_ok)

        # Invalid token returns 404 in public mode (does not leak auth state)
        assert c.get("/media/once/does-not-exist").status_code == 404

        # Path outside allowed roots is rejected in public mode
        tok_bad = media_links.mint(outside_file)
        assert c.get(f"/media/once/{tok_bad}").status_code == 404
    finally:
        allowed_file.unlink(missing_ok=True)

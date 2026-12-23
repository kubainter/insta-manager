"""Plan 066: copy endpoints refund the agent LLM quota slot when no provider
answered, and record/clear the last generation error on the post.

`SlidingQuotaLimiter.check()` now returns a `reservation` token; `release()`
frees exactly that slot. Endpoints refund the slot on a degraded result
(`degraded=True`, deterministic template fallback) or an exception, but still
consume exactly one slot on a healthy LLM response (including mocks that omit
the `degraded` field entirely — the default is False).
"""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import main
from contracts.llm_copywriter import HookGenerationResult, RefinedCaptionResult
from main import app
from services.auth import (
    SlidingQuotaLimiter,
    release_agent_llm_quota,
    reset_agent_quotas,
    set_agent_access_enabled,
)

AGENT_TOKEN = "ag_test_" + "d" * 40
LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}

VALID_NOTES = (
    "W piątej rundzie brakło mi jednego tytanu na ocean, a potwór wszedł w korytarz."
)
HOOK_TEXT = "Piąta runda, jeden tytan za mało."


@pytest.fixture
def agent_client(monkeypatch):
    monkeypatch.setenv("AGENT_API_TOKEN", AGENT_TOKEN)
    set_agent_access_enabled(True)
    reset_agent_quotas()
    client = TestClient(app, headers={"Authorization": f"Bearer {AGENT_TOKEN}"})
    try:
        yield client
    finally:
        client.close()
        reset_agent_quotas()


@pytest.fixture
def admin_client():
    client = TestClient(app, headers=LOCAL_CLIENT_HEADERS)
    try:
        yield client
    finally:
        client.close()


def _llm_used(client) -> int:
    res = client.get("/api/auth/me")
    assert res.status_code == 200
    quotas = res.json()["quotas"]
    assert quotas is not None, "agent /api/auth/me must expose quotas"
    return quotas["llm"]["used"]


def _degraded_hooks_result() -> HookGenerationResult:
    return HookGenerationResult(hooks={"situational": HOOK_TEXT}, degraded=True)


def _healthy_hooks_result() -> HookGenerationResult:
    # No degraded flag on purpose: the contract default must stay non-degraded.
    return HookGenerationResult(hooks={"situational": HOOK_TEXT})


def _caption_result(*, degraded: bool) -> RefinedCaptionResult:
    body = f"{HOOK_TEXT}\n\n{VALID_NOTES}"
    full_caption = f"{body}\n\n#soloboardgaming #boardgame #planszowki"
    return RefinedCaptionResult(
        full_caption=full_caption,
        hook=HOOK_TEXT,
        body=body,
        publisher_tag=None,
        hashtags=["#soloboardgaming", "#boardgame", "#planszowki"],
        threads_text=HOOK_TEXT,
        word_count=len(full_caption.split()),
        char_count=len(full_caption),
        degraded=degraded,
    )


def _create_agent_card(agent_client, title: str):
    res = agent_client.post(
        "/api/kanban",
        json={
            "title": title,
            "status": "ideas",
            "draft_notes": "Wstępne notatki do karty testowej.",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    return body["id"], body["post"]["id"]


# ------------------------------------------------------------------
# Limiter unit tests
# ------------------------------------------------------------------


def test_sliding_quota_limiter_release_returns_the_slot(monkeypatch):
    monkeypatch.setenv("TEST_COPY_REFUND_QUOTA_LIMIT", "2")
    limiter = SlidingQuotaLimiter(
        default_limit=2,
        window_s=3600,
        env_key="TEST_COPY_REFUND_QUOTA_LIMIT",
        exceeded_detail="Limit wyczerpany.",
    )

    first = limiter.check("agent")
    second = limiter.check("agent")
    assert first["reservation"] != second["reservation"]
    assert limiter.peek("agent")["used"] == 2

    assert limiter.release("agent", first["reservation"]) is True
    assert limiter.peek("agent")["used"] == 1

    # Releasing the same token twice or an unknown/empty token is a no-op.
    assert limiter.release("agent", first["reservation"]) is False
    assert limiter.release("agent", "nieznany-token") is False
    assert limiter.release("agent", "") is False
    assert limiter.peek("agent")["used"] == 1

    # The freed slot is usable again, and the window stays capped at the limit.
    limiter.check("agent")
    with pytest.raises(HTTPException) as exc:
        limiter.check("agent")
    assert exc.value.status_code == 429


def test_release_agent_llm_quota_is_noop_for_admin_and_missing_token():
    assert release_agent_llm_quota(SimpleNamespace(role="admin"), "token") is False
    assert release_agent_llm_quota(SimpleNamespace(role="agent"), None) is False
    assert release_agent_llm_quota(SimpleNamespace(role="agent"), "") is False


# ------------------------------------------------------------------
# /api/copy/hooks
# ------------------------------------------------------------------


def test_hooks_degraded_result_refunds_quota(agent_client, monkeypatch):
    async def fake_generate_hooks(request):
        return _degraded_hooks_result()

    monkeypatch.setattr(main.llm_copywriter, "generate_hooks", fake_generate_hooks)
    before = _llm_used(agent_client)

    res = agent_client.post("/api/copy/hooks", json={"notes": VALID_NOTES})

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["hooks"]["situational"] == HOOK_TEXT
    assert body["degraded"] is True
    assert "quota zwrócona" in body["generation_error"]
    assert _llm_used(agent_client) == before


def test_hooks_success_consumes_exactly_one_slot(agent_client, monkeypatch):
    async def fake_generate_hooks(request):
        return _healthy_hooks_result()

    monkeypatch.setattr(main.llm_copywriter, "generate_hooks", fake_generate_hooks)
    before = _llm_used(agent_client)

    res = agent_client.post("/api/copy/hooks", json={"notes": VALID_NOTES})

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["degraded"] is False
    assert body["generation_error"] is None
    assert _llm_used(agent_client) == before + 1


def test_hooks_provider_exception_refunds_quota(agent_client, monkeypatch):
    async def boom(request):
        raise RuntimeError("provider offline")

    monkeypatch.setattr(main.llm_copywriter, "generate_hooks", boom)
    before = _llm_used(agent_client)

    res = agent_client.post("/api/copy/hooks", json={"notes": VALID_NOTES})

    assert res.status_code == 502
    assert "chwilowo niedostępne" in res.json()["detail"]
    assert _llm_used(agent_client) == before


# ------------------------------------------------------------------
# /api/copy/compose
# ------------------------------------------------------------------


def test_compose_degraded_result_refunds_quota(agent_client, monkeypatch):
    async def fake_compose_caption(*args, **kwargs):
        return _caption_result(degraded=True)

    monkeypatch.setattr(main.llm_copywriter, "compose_caption", fake_compose_caption)
    before = _llm_used(agent_client)

    res = agent_client.post(
        "/api/copy/compose",
        json={
            "notes": VALID_NOTES,
            "hook_variant": "situational",
            "hook_text": HOOK_TEXT,
        },
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["degraded"] is True
    assert "quota zwrócona" in body["generation_error"]
    assert body["caption"].startswith(HOOK_TEXT)
    assert _llm_used(agent_client) == before


def test_compose_success_consumes_exactly_one_slot(agent_client, monkeypatch):
    async def fake_compose_caption(*args, **kwargs):
        return _caption_result(degraded=False)

    monkeypatch.setattr(main.llm_copywriter, "compose_caption", fake_compose_caption)
    before = _llm_used(agent_client)

    res = agent_client.post(
        "/api/copy/compose",
        json={
            "notes": VALID_NOTES,
            "hook_variant": "situational",
            "hook_text": HOOK_TEXT,
        },
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["degraded"] is False
    assert body["generation_error"] is None
    assert _llm_used(agent_client) == before + 1


# ------------------------------------------------------------------
# post.insights.last_generation_error persistence
# ------------------------------------------------------------------


def test_hooks_records_and_clears_generation_error_on_post(
    agent_client, admin_client, monkeypatch
):
    card_id, post_id = _create_agent_card(
        agent_client, "Plan 066 error persistence"
    )
    try:
        async def degraded_hooks(request):
            return _degraded_hooks_result()

        monkeypatch.setattr(main.llm_copywriter, "generate_hooks", degraded_hooks)
        res = agent_client.post(
            "/api/copy/hooks", json={"notes": VALID_NOTES, "post_id": post_id}
        )
        assert res.status_code == 200, res.text
        assert res.json()["degraded"] is True

        post_res = agent_client.get(f"/api/posts/{post_id}")
        assert post_res.status_code == 200
        insights = post_res.json()["insights"] or {}
        assert "LLM niedostępny" in insights["last_generation_error"]
        assert insights["last_generation_error_at"]

        async def healthy_hooks(request):
            return _healthy_hooks_result()

        monkeypatch.setattr(main.llm_copywriter, "generate_hooks", healthy_hooks)
        res_ok = agent_client.post(
            "/api/copy/hooks", json={"notes": VALID_NOTES, "post_id": post_id}
        )
        assert res_ok.status_code == 200, res_ok.text
        assert res_ok.json()["degraded"] is False

        cleared = (agent_client.get(f"/api/posts/{post_id}").json()["insights"]) or {}
        assert "last_generation_error" not in cleared
        assert "last_generation_error_at" not in cleared
    finally:
        admin_client.delete(f"/api/kanban/{card_id}")


def test_agent_cannot_record_generation_error_on_approved_card(
    agent_client, admin_client, monkeypatch
):
    card_id, post_id = _create_agent_card(
        agent_client, "Plan 066 approved card guard"
    )
    try:
        moved = admin_client.put(f"/api/kanban/{card_id}", json={"status": "approved"})
        assert moved.status_code == 200, moved.text
        before_insights = (
            admin_client.get(f"/api/posts/{post_id}").json()["insights"]
        ) or {}

        async def degraded_hooks(request):
            return _degraded_hooks_result()

        monkeypatch.setattr(main.llm_copywriter, "generate_hooks", degraded_hooks)
        res = agent_client.post(
            "/api/copy/hooks", json={"notes": VALID_NOTES, "post_id": post_id}
        )

        assert res.status_code == 200, res.text
        assert res.json()["degraded"] is True
        after_insights = (
            admin_client.get(f"/api/posts/{post_id}").json()["insights"]
        ) or {}
        assert "last_generation_error" not in after_insights
        assert after_insights == before_insights
    finally:
        admin_client.delete(f"/api/kanban/{card_id}")


def test_hooks_refunds_quota_on_cancelled_error(agent_client, monkeypatch):
    import asyncio

    async def cancelled_hooks(request):
        raise asyncio.CancelledError()

    monkeypatch.setattr(main.llm_copywriter, "generate_hooks", cancelled_hooks)
    before = _llm_used(agent_client)

    with pytest.raises((asyncio.CancelledError, RuntimeError)):
        agent_client.post("/api/copy/hooks", json={"notes": VALID_NOTES})

    assert _llm_used(agent_client) == before


def test_compose_refunds_quota_on_cancelled_error(agent_client, monkeypatch):
    import asyncio

    async def cancelled_compose(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(main.llm_copywriter, "compose_caption", cancelled_compose)
    before = _llm_used(agent_client)

    with pytest.raises((asyncio.CancelledError, RuntimeError)):
        agent_client.post(
            "/api/copy/compose",
            json={
                "notes": VALID_NOTES,
                "hook_variant": "situational",
                "hook_text": HOOK_TEXT,
            },
        )

    assert _llm_used(agent_client) == before

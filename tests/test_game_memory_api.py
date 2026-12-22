import time

from fastapi.testclient import TestClient

import main
from contracts.llm_copywriter import HookGenerationResult, RefinedCaptionResult
from core.db import upsert_game_memory


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


def _memory_record(game_id="ref:test game", title="Test Game"):
    return upsert_game_memory(
        game_id,
        title,
        [
            {
                "media_id": "m1",
                "timestamp": "2024-01-15T10:00:00Z",
                "permalink": "https://instagram.com/p/test",
                "caption": "Test Game ma świetne tempo, ale losowość kart potrafi boleć.",
                "match_type": "full_title",
                "confidence": "high",
            }
        ],
        card="Cenię tempo i napięcie. Podgryzam losowość kart.",
        last_media_timestamp="2024-01-15T10:00:00Z",
    )


def test_memory_lookup_falls_back_to_ref_id():
    _memory_record()
    payload = main._memory_for_game(main.BoardGameContext(id="123", name="Test Game"))

    assert payload is not None
    assert payload["game_title"] == "Test Game"
    assert payload["card"].startswith("Cenię tempo")
    assert payload["excerpts"]


def test_hooks_endpoint_injects_game_memory(monkeypatch):
    _memory_record()
    captured = {}

    async def fake_enrich(game, bgg_client=None):
        return game

    async def fake_generate_hooks(request):
        captured["request"] = request
        return HookGenerationResult(hooks={"situational": "Test hook"})

    monkeypatch.setattr(main, "enrich_game_facts", fake_enrich)
    monkeypatch.setattr(main.llm_copywriter, "generate_hooks", fake_generate_hooks)

    client = TestClient(main.app, headers=LOCAL_CLIENT_HEADERS)
    res = client.post("/api/copy/hooks", json={
        "notes": "W ostatniej turze zabrakło mi jednego zasobu.",
        "game_ref": {"id": "123", "name": "Test Game"},
    })

    assert res.status_code == 200
    memory = captured["request"].game_memory
    assert memory is not None
    assert memory["card"].startswith("Cenię tempo")


def test_compose_endpoint_injects_game_memory(monkeypatch):
    _memory_record()
    captured = {}

    async def fake_enrich(game, bgg_client=None):
        return game

    async def fake_compose(**kwargs):
        captured.update(kwargs)
        return RefinedCaptionResult(
            full_caption="Hook\n\nTreść posta",
            hook="Hook",
            body="Treść posta",
            hashtags=["#botangrasam", "#gryplanszowe", "#testgame"],
            word_count=4,
            char_count=len("Hook\n\nTreść posta"),
        )

    monkeypatch.setattr(main, "enrich_game_facts", fake_enrich)
    monkeypatch.setattr(main.llm_copywriter, "compose_caption", fake_compose)

    client = TestClient(main.app, headers=LOCAL_CLIENT_HEADERS)
    res = client.post("/api/copy/compose", json={
        "notes": "W ostatniej turze zabrakło mi jednego zasobu.",
        "hook_variant": "situational",
        "hook_text": "Hook",
        "game_ref": {"id": "123", "name": "Test Game"},
    })

    assert res.status_code == 200
    memory = captured["game_memory"]
    assert memory is not None
    assert memory["excerpts"]


def test_game_memory_endpoint_returns_record():
    record = _memory_record(game_id="167791", title="Terraformacja Marsa")
    client = TestClient(main.app, headers=LOCAL_CLIENT_HEADERS)

    res = client.get("/api/games/167791/memory")

    assert res.status_code == 200
    body = res.json()
    assert body["game_id"] == record["game_id"]
    assert body["match_count"] == 1


def _reset_persona_refresh_state():
    main._PERSONA_REFRESH_STATE.update(
        status="idle", started_at=None, finished_at=None,
        error=None, result=None,
    )
    main._PERSONA_REFRESH_TASK = None


def _wait_persona_refresh(client, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        res = client.get("/api/persona/refresh-status")
        assert res.status_code == 200
        data = res.json()
        if data["status"] != "running":
            return data
        time.sleep(0.05)
    raise AssertionError("persona refresh did not finish in time")


def test_persona_refresh_shares_one_media_fetch(monkeypatch):
    _reset_persona_refresh_state()
    media = [{"id": "m1", "caption": "Test Game caption", "timestamp": "2024-01-15T10:00:00Z"}]
    calls = {"fetch": 0, "persona_media": None, "memory_media": None}

    async def fake_fetch(limit=25):
        calls["fetch"] += 1
        return media

    async def fake_persona_refresh(publisher, limit=25, media=None, exclude_media_ids=None):
        calls["persona_media"] = media
        return {"style_summary": "test"}

    async def fake_memory_refresh(publisher, llm, limit=100, media=None, db_path=None):
        calls["memory_media"] = media
        return {"media_scanned": len(media or []), "games_matched": 0}

    monkeypatch.setattr(main.meta_publisher, "fetch_recent_media", fake_fetch)
    monkeypatch.setattr(main.persona_service, "refresh", fake_persona_refresh)
    monkeypatch.setattr(main, "refresh_game_memory", fake_memory_refresh)

    client = TestClient(main.app, headers=LOCAL_CLIENT_HEADERS)
    res = client.post("/api/persona/refresh")

    assert res.status_code == 202
    assert res.json()["status"] == "running"

    final = _wait_persona_refresh(client)

    assert final["status"] == "done"
    assert calls["fetch"] == 1
    assert calls["persona_media"] == media
    assert calls["memory_media"] == media
    assert final["result"]["game_memory"]["media_scanned"] == 1
    _reset_persona_refresh_state()

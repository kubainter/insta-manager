from fastapi.testclient import TestClient

import main
from contracts.llm_copywriter import HookGenerationResult


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


def test_ref_to_context_maps_geekdo_fact_fields():
    ctx = main._ref_to_context({
        "id": "123",
        "name": "Test Game",
        "year_published": 2020,
        "publishers": ["Publisher"],
        "mechanics": ["Deck Building"],
        "designers": ["Designer"],
        "min_players": 1,
        "max_players": 4,
        "min_playtime": 45,
        "max_playtime": 90,
    })

    assert ctx is not None
    assert ctx.designers == ["Designer"]
    assert ctx.min_players == 1
    assert ctx.max_players == 4
    assert ctx.min_playtime == 45
    assert ctx.max_playtime == 90


def test_hooks_endpoint_maps_then_enriches_game_ref(monkeypatch):
    captured = {}

    async def fake_enrich(game, bgg_client=None):
        captured["before_enrich"] = game
        return game.model_copy(update={"designers": ["Enriched Designer"]})

    async def fake_generate_hooks(request):
        captured["request"] = request
        return HookGenerationResult(hooks={"situational": "Test hook"})

    monkeypatch.setattr(main, "enrich_game_facts", fake_enrich)
    monkeypatch.setattr(main.llm_copywriter, "generate_hooks", fake_generate_hooks)

    client = TestClient(main.app, headers=LOCAL_CLIENT_HEADERS)
    res = client.post("/api/copy/hooks", json={
        "notes": "W ostatniej turze zabrakło mi jednego zasobu.",
        "game_ref": {
            "id": "123",
            "name": "Test Game",
            "publishers": ["Publisher"],
            "mechanics": ["Deck Building"],
            "min_players": 1,
            "max_players": 4,
            "min_playtime": 45,
            "max_playtime": 90,
        },
    })

    assert res.status_code == 200
    before = captured["before_enrich"]
    assert before.min_players == 1
    assert before.max_players == 4
    assert before.min_playtime == 45
    assert before.max_playtime == 90
    assert before.designers == []

    request_game = captured["request"].game
    assert request_game.designers == ["Enriched Designer"]
    assert request_game.min_players == 1

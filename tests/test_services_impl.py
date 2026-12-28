import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main
from main import app
from core.db import (
    create_card,
    create_post,
    db_session,
    get_candidate,
    get_card,
    get_post,
    init_db,
    update_post_insights,
    update_post_publish_result,
)
from core.models import KanbanCardCreate, PostCreate
from contracts.llm_copywriter import BoardGameContext, HookGenerationRequest, HookGenerationResult
from contracts.meta_publisher import PostNotApprovedError
from contracts.proactive_radar import HotnessGame, ShelfGameSummary
from services.llm_copywriter_impl import LLMCopywriter, LLMUnavailableError
from services.meta_publisher_impl import MetaPublisher, MetaPublisherError, REQUIRED_UNIFIED_SCOPES
from services.proactive_radar_impl import ProactiveRadar


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


@pytest.fixture
def temp_db(tmp_path):
    db_file = tmp_path / "test_publisher.db"
    init_db(db_file)
    return db_file


async def _no_provider(self):
    return None


def _assert_secret_equal(actual, expected):
    if actual != expected:
        raise AssertionError("credential mismatch (values redacted)")


# ============================================================
# PR-1: LLM Copywriter
# ============================================================

@pytest.mark.asyncio
async def test_llm_copywriter_offline_fallback_hooks(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    writer = LLMCopywriter()
    monkeypatch.setattr(LLMCopywriter, "_resolve_provider", _no_provider)

    res = await writer.generate_hooks(
        HookGenerationRequest(
            raw_notes="W piątej rundzie zabrakło mi tytanu na ocean i automa weszła w korytarz.",
            game=BoardGameContext(id="167791", name="Terraformacja Marsa"),
        )
    )
    assert set(res.hooks.keys()) == {"situational", "dilemma", "mechanic", "community"}
    assert all(len(h) > 10 for h in res.hooks.values())
    assert res.slop_score == 0.0
    assert writer.provider_name == "template-fallback"


@pytest.mark.asyncio
async def test_llm_copywriter_compose_caption_offline(monkeypatch):
    writer = LLMCopywriter()
    monkeypatch.setattr(LLMCopywriter, "_resolve_provider", _no_provider)

    res = await writer.compose_caption(
        notes="Ciężka partia solo, automa wygrała różnicą dwóch punktów w ostatniej turze.",
        chosen_hook="Automa wygrywa różnicą dwóch punktów w ostatniej turze.",
        game=BoardGameContext(id="167791", name="Terraformacja Marsa"),
    )
    assert 3 <= len(res.hashtags) <= 5
    assert "#botangrasam" in res.hashtags
    assert res.word_count > 5
    assert res.char_count == len(res.full_caption)
    assert res.hook in res.full_caption


def test_llm_copywriter_audit_anti_slop():
    writer = LLMCopywriter()
    is_clean, violations = writer.audit_anti_slop(
        "Ta gra to prawdziwa perełka i totalny game-changer każdej kolekcji."
    )
    assert is_clean is False
    assert "prawdziwa perełka" in violations
    assert "game-changer" in violations

    is_clean2, violations2 = writer.audit_anti_slop(
        "W trzeciej rundzie automa zabrała mi ostatnią kartę kombo."
    )
    assert is_clean2 is True
    assert violations2 == []


# --- Provider chain resolution ---

async def _no_ollama(self):
    return False


def _clear_llm_env(monkeypatch):
    for var in ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "BOTEX_CLOUD_URL", "BOTEX_CLOUD_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(LLMCopywriter, "_ollama_available", _no_ollama)


@pytest.mark.asyncio
async def test_provider_chain_default_order(monkeypatch):
    """Default chain: botex_cloud first (when configured), then keyed cloud providers, ollama last; no keys -> None."""
    _clear_llm_env(monkeypatch)
    monkeypatch.delenv("LLM_PROVIDER_CHAIN", raising=False)
    writer = LLMCopywriter()
    assert writer._provider_chain() == ["botex_cloud", "openrouter", "openai", "anthropic", "ollama"]
    assert await writer._resolve_provider() is None


@pytest.mark.asyncio
async def test_provider_chain_env_override_reorders(monkeypatch):
    """LLM_PROVIDER_CHAIN reorders resolution — first configured key wins."""
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("LLM_PROVIDER_CHAIN", "anthropic,openai")
    writer = LLMCopywriter()
    assert await writer._resolve_provider() == "anthropic"


@pytest.mark.asyncio
async def test_provider_chain_ignores_unknown_and_removed_agents(monkeypatch):
    """Unknown entries AND removed local-agent keys are filtered out."""
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER_CHAIN", "bogus,openai,openai,,OPENAI,devin,agy,botex,custom_mcp")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
    writer = LLMCopywriter()
    assert writer._provider_chain() == ["openai"]
    assert await writer._resolve_provider() == "openai"


@pytest.mark.asyncio
async def test_provider_chain_empty_falls_back_to_default(monkeypatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER_CHAIN", "bogus,,,")
    writer = LLMCopywriter()
    assert writer._provider_chain()[0] == "botex_cloud"


def test_provider_chain_has_no_agent_keys():
    """Regression (plan 034): local MCP agent providers stay removed."""
    chain = LLMCopywriter._provider_chain()
    assert not {"devin", "agy", "botex", "custom_mcp"} & set(chain)


# --- BoteX Cloud provider (SSE chat, free models) ---


async def _aiter_lines(lines):
    for line in lines:
        yield line if isinstance(line, bytes) else line.encode()


async def _botex_health_ok(self):
    return True, "OK"


async def _botex_health_fail(self):
    return False, "niedostępny"


@pytest.mark.asyncio
async def test_botex_cloud_sse_done_returns_content():
    writer = LLMCopywriter()
    lines = [
        b": keepalive\n",
        b'event: turn_start\n',
        b'data: {"type":"turn_start","session_id":"insta_x"}\n',
        b"\n",
        b'data: {"type":"reasoning_chunk","delta":"thinking"}\n',
        b"\n",
        b'data: {"type":"content_chunk","delta":"{\\"a\\":","accumulated":"{\\"a\\":"}\n',
        b"\n",
        b'data: {"type":"content_chunk","delta":"1}","accumulated":"{\\"a\\":1}"}\n',
        b"\n",
        b'data: {"type":"tool_call","name":"ignored"}\n',
        b"\n",
        b'data: {"type":"done","content":"{\\"a\\":1}","model":"free-m","provider":"openrouter-free"}\n',
        b"\n",
    ]
    assert await writer._consume_botex_sse(_aiter_lines(lines)) == '{"a":1}'


@pytest.mark.asyncio
async def test_botex_cloud_sse_error_raises_with_code():
    writer = LLMCopywriter()
    lines = [
        b'data: {"type":"error","error":"rate limited","error_class":"rate_limit","code":"429"}\n',
        b"\n",
    ]
    with pytest.raises(LLMUnavailableError, match="rate limited"):
        await writer._consume_botex_sse(_aiter_lines(lines))


@pytest.mark.asyncio
async def test_botex_cloud_sse_leak_detected_raises():
    writer = LLMCopywriter()
    lines = [
        b'data: {"type":"leak_detected","session_id":"s","content":"refusal"}\n',
        b"\n",
    ]
    with pytest.raises(LLMUnavailableError, match="leak"):
        await writer._consume_botex_sse(_aiter_lines(lines))


@pytest.mark.asyncio
async def test_botex_cloud_sse_no_done_raises():
    writer = LLMCopywriter()
    lines = [
        b'data: {"type":"content_chunk","delta":"x","accumulated":"x"}\n',
        b"\n",
    ]
    with pytest.raises(LLMUnavailableError, match="without done"):
        await writer._consume_botex_sse(_aiter_lines(lines))


@pytest.mark.asyncio
async def test_botex_cloud_sse_done_empty_falls_back_to_accumulated():
    writer = LLMCopywriter()
    lines = [
        b'data: {"type":"content_chunk","delta":"tail","accumulated":"full text"}\n',
        b"\n",
        b'data: {"type":"done","content":"","model":"m"}\n',
        b"\n",
    ]
    assert await writer._consume_botex_sse(_aiter_lines(lines)) == "full text"


@pytest.mark.asyncio
async def test_botex_cloud_provider_wins_default_chain(monkeypatch):
    """botex_cloud is first in the default chain — beats keyed cloud providers."""
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("BOTEX_CLOUD_URL", "https://botex.example.com")
    monkeypatch.setenv("BOTEX_CLOUD_TOKEN", "tok")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setattr(LLMCopywriter, "_botex_cloud_health_ok", _botex_health_ok)
    writer = LLMCopywriter()
    assert writer._provider_chain()[0] == "botex_cloud"
    assert await writer._resolve_provider() == "botex_cloud"


@pytest.mark.asyncio
async def test_botex_cloud_unhealthy_falls_through_chain(monkeypatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("BOTEX_CLOUD_URL", "https://botex.example.com")
    monkeypatch.setenv("BOTEX_CLOUD_TOKEN", "tok")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setattr(LLMCopywriter, "_botex_cloud_health_ok", _botex_health_fail)
    writer = LLMCopywriter()
    assert await writer._resolve_provider() == "openrouter"


@pytest.mark.asyncio
async def test_botex_cloud_missing_env_is_skipped(monkeypatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
    writer = LLMCopywriter()
    assert await writer._resolve_provider() == "openai"


@pytest.mark.asyncio
async def test_botex_cloud_forced_provider_respected(monkeypatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("BOTEX_CLOUD_URL", "https://botex.example.com")
    monkeypatch.setenv("BOTEX_CLOUD_TOKEN", "tok")
    monkeypatch.setattr(LLMCopywriter, "_botex_cloud_health_ok", _botex_health_ok)
    writer = LLMCopywriter()
    writer._forced_provider = "botex_cloud"
    assert await writer._resolve_provider() == "botex_cloud"


@pytest.mark.asyncio
async def test_llm_call_dispatches_botex_cloud(monkeypatch):
    writer = LLMCopywriter()
    captured = {}

    async def fake_resolve(self):
        return "botex_cloud"

    async def fake_botex(self, system_prompt, user_prompt):
        captured["user"] = user_prompt
        return '{"caption": "test"}'

    monkeypatch.setattr(LLMCopywriter, "_resolve_provider", fake_resolve)
    monkeypatch.setattr(LLMCopywriter, "_botex_cloud_call", fake_botex)
    text = await writer._llm_call("sys", "user-prompt")
    assert text == '{"caption": "test"}'
    assert captured["user"] == "user-prompt"
    assert writer.provider_name == "botex_cloud"


def test_api_copy_provider_accepts_botex_cloud(client):
    res = client.put("/api/copy/provider", json={"provider": "botex_cloud"})
    assert res.status_code == 200
    assert res.json()["forced_provider"] == "botex_cloud"
    client.put("/api/copy/provider", json={"provider": None})


def test_api_copy_provider_rejects_removed_agents(client):
    for gone in ("devin", "agy", "botex", "custom_mcp"):
        res = client.put("/api/copy/provider", json={"provider": gone})
        assert res.status_code == 422
    res = client.put("/api/copy/provider", json={"provider": "bogus"})
    assert res.status_code == 422


def test_botex_cloud_targets_default_chain_and_guardrail(monkeypatch):
    monkeypatch.delenv("BOTEX_CLOUD_TARGETS", raising=False)
    monkeypatch.delenv("BOTEX_CLOUD_PROVIDER", raising=False)
    monkeypatch.delenv("BOTEX_CLOUD_MODEL", raising=False)
    targets = LLMCopywriter._botex_cloud_targets()
    assert [p for p, _ in targets] == ["openrouter-free", "groq", "cloudflare"]
    assert targets[2][1] == "@cf/meta/llama-3.3-70b-instruct-fp8-fast"

    # Paid `openrouter` and non-:free slugs under `openrouter-free` must be rejected.
    monkeypatch.setenv(
        "BOTEX_CLOUD_TARGETS",
        "openrouter,openrouter-free:nvidia/nemotron-3.5-lightning,openrouter-free:openrouter/free,groq,cloudflare:@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    )
    filtered = LLMCopywriter._botex_cloud_targets()
    assert filtered == [
        ("openrouter-free", "openrouter/free"),
        ("groq", ""),
        ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
    ]


@pytest.mark.asyncio
async def test_botex_cloud_rotates_on_error_and_respects_cooldown(monkeypatch):
    writer = LLMCopywriter()
    monkeypatch.setenv("BOTEX_CLOUD_URL", "https://botex.example.com")
    monkeypatch.setenv("BOTEX_CLOUD_TOKEN", "tok")
    monkeypatch.delenv("BOTEX_CLOUD_TARGETS", raising=False)
    monkeypatch.delenv("BOTEX_CLOUD_PROVIDER", raising=False)
    monkeypatch.delenv("BOTEX_CLOUD_MODEL", raising=False)

    calls = []

    async def fake_single(self, url, token, workspace, provider, model, sys_p, usr_p):
        calls.append(provider)
        if provider == "openrouter-free":
            raise TimeoutError()
        if provider == "groq":
            return "ok-from-groq"
        return "ok-from-cf"

    monkeypatch.setattr(LLMCopywriter, "_botex_cloud_single_call", fake_single)

    # First call: openrouter-free times out -> rotates to groq and succeeds.
    res1 = await writer._botex_cloud_call("sys", "usr")
    assert res1 == "ok-from-groq"
    assert calls == ["openrouter-free", "groq"]

    # Second call: openrouter-free is in cooldown -> skipped, goes straight to groq.
    calls.clear()
    res2 = await writer._botex_cloud_call("sys", "usr")
    assert res2 == "ok-from-groq"
    assert calls == ["groq"]


@pytest.mark.asyncio
async def test_botex_cloud_all_targets_fail_then_cooldown_fast_fail(monkeypatch):
    writer = LLMCopywriter()
    monkeypatch.setenv("BOTEX_CLOUD_URL", "https://botex.example.com")
    monkeypatch.setenv("BOTEX_CLOUD_TOKEN", "tok")
    monkeypatch.setenv("BOTEX_CLOUD_TARGETS", "openrouter-free,groq")

    calls = []

    async def fake_single(self, url, token, workspace, provider, model, sys_p, usr_p):
        calls.append(provider)
        raise LLMUnavailableError(f"BoteX Cloud HTTP 503: overloaded ({provider})")

    monkeypatch.setattr(LLMCopywriter, "_botex_cloud_single_call", fake_single)

    with pytest.raises(LLMUnavailableError, match="all targets failed"):
        await writer._botex_cloud_call("sys", "usr")
    assert calls == ["openrouter-free", "groq"]

    # Immediately afterwards: both targets are in cooldown -> zero network calls.
    calls.clear()
    with pytest.raises(LLMUnavailableError, match="all targets in cooldown"):
        await writer._botex_cloud_call("sys", "usr")
    assert calls == []


@pytest.mark.asyncio
async def test_botex_cloud_respects_total_timeout_budget(monkeypatch):
    import asyncio

    writer = LLMCopywriter()
    monkeypatch.setenv("BOTEX_CLOUD_URL", "https://botex.example.com")
    monkeypatch.setenv("BOTEX_CLOUD_TOKEN", "tok")
    monkeypatch.setenv("BOTEX_CLOUD_TARGETS", "openrouter-free,groq,cloudflare")
    monkeypatch.setenv("BOTEX_CLOUD_TIMEOUT", "0.2")
    monkeypatch.setenv("BOTEX_CLOUD_TOTAL_TIMEOUT", "0.35")

    calls = []

    async def slow_single(self, url, token, workspace, provider, model, sys_p, usr_p):
        calls.append(provider)
        await asyncio.sleep(1.0)
        return "too-late"

    monkeypatch.setattr(LLMCopywriter, "_botex_cloud_single_call", slow_single)

    with pytest.raises(LLMUnavailableError, match="all targets failed"):
        await writer._botex_cloud_call("sys", "usr")

    assert calls == ["openrouter-free"]


@pytest.mark.asyncio
async def test_persona_analyze_corpus_aborts_after_three_consecutive_failures():
    from services.persona import PersonaService

    calls = 0

    class FailingLLM:
        async def _llm_call(self, sys_p, usr_p):
            nonlocal calls
            calls += 1
            raise TimeoutError()

    analyzer = PersonaService(llm=FailingLLM())
    # Enough text to produce >3 chunks (~12k chars each).
    captions = ["a" * 4000 for _ in range(18)]
    result = await analyzer._analyze_corpus(captions)
    assert result == {}
    assert calls == 3


@pytest.mark.asyncio
async def test_llm_copywriter_json_repair_retry(monkeypatch):
    """Unparseable first response -> one repair retry returns valid JSON."""
    writer = LLMCopywriter()
    calls = []

    async def fake_llm(self, system_prompt, user_prompt):
        calls.append(user_prompt)
        if len(calls) == 1:
            return "przepraszam, nie potrafię wygenerować JSON-a ```"
        return '{"situational": "Noc przy stole.", "dilemma": "Jeden ruch.", "mechanic": "Kombo kart.", "community": "A u was?"}'

    monkeypatch.setattr(LLMCopywriter, "_llm_call", fake_llm)
    res = await writer.generate_hooks(
        HookGenerationRequest(raw_notes="Automa weszła w korytarz w piątej rundzie.")
    )
    assert len(calls) == 2
    assert "JSON" in calls[1]  # required by response_format=json_object
    assert res.hooks["situational"] == "Noc przy stole."
    assert res.hooks["community"] == "A u was?"


@pytest.mark.asyncio
async def test_llm_copywriter_json_repair_gives_up(monkeypatch):
    """Two unparseable responses -> deterministic fallback, exactly 2 calls."""
    writer = LLMCopywriter()
    calls = []

    async def fake_llm(self, system_prompt, user_prompt):
        calls.append(user_prompt)
        return "wciąż śmieć, zero JSON"

    monkeypatch.setattr(LLMCopywriter, "_llm_call", fake_llm)
    res = await writer.generate_hooks(
        HookGenerationRequest(raw_notes="Automa weszła w korytarz w piątej rundzie.")
    )
    assert len(calls) == 2
    assert writer.provider_name == "template-fallback"
    assert len(res.hooks) == 4


@pytest.mark.asyncio
async def test_llm_json_mode_flag_for_openai(monkeypatch):
    """response_format=json_object is set for OpenAI, gated by model on OpenRouter."""
    monkeypatch.setattr(LLMCopywriter, "_ollama_available", _no_ollama)
    writer = LLMCopywriter()
    captured = {}

    async def fake_call(self, url, api_key, model, system_prompt, user_prompt, extra_headers=None, json_mode=False):
        captured["json_mode"] = json_mode
        return '{"caption": "x"}'

    monkeypatch.setattr(LLMCopywriter, "_openai_compatible_call", fake_call)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    await writer._llm_call("sys", "user")
    assert captured["json_mode"] is True

    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("OPENROUTER_MODEL", "anthropic/claude-3.5-sonnet")
    await writer._llm_call("sys", "user")
    assert captured["json_mode"] is False

    monkeypatch.setenv("OPENROUTER_MODEL", "openai/gpt-4o-mini")
    await writer._llm_call("sys", "user")
    assert captured["json_mode"] is True


# ============================================================
# PR-11: content_angle + VERSUS second game
# ============================================================

def test_card_content_angle_persists(temp_db):
    from core.db import update_card
    from core.models import KanbanCardUpdate

    card = create_card(
        KanbanCardCreate(title="Versus test", content_angle="VERSUS", angle_ref="bgg:167791"),
        db_path=temp_db,
    )
    assert card.content_angle == "VERSUS"
    assert card.angle_ref == "bgg:167791"

    updated = update_card(
        card.id,
        KanbanCardUpdate(content_angle="NEWS_REACTION", angle_ref=None),
        db_path=temp_db,
    )
    assert updated.content_angle == "NEWS_REACTION"
    assert updated.angle_ref is None


def test_angle_ref_format_validation():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        KanbanCardCreate(title="x", angle_ref="rss:some-guid")
    ok = KanbanCardCreate(title="x", content_angle="CROWDFUNDING_PICK", angle_ref="gf:nemesis-retaliation")
    assert ok.angle_ref == "gf:nemesis-retaliation"


@pytest.mark.asyncio
async def test_compose_caption_versus_prompt_has_both_games(monkeypatch):
    writer = LLMCopywriter()
    captured = {}

    async def fake_json(self, system_prompt, user_prompt):
        captured["user"] = user_prompt
        return {
            "caption": "Brass bije Marsa o głowę w trybie solo.",
            "hashtags": ["#botangrasam", "#gryplanszowe"],
            "threads_text": "Brass wygrywa.",
        }

    monkeypatch.setattr(LLMCopywriter, "_llm_json_call", fake_json)
    res = await writer.compose_caption(
        notes="Porównuję dwa ciężkie euro w wariancie solo.",
        chosen_hook="Brass czy Mars?",
        game=BoardGameContext(id="224517", name="Brass: Birmingham"),
        content_angle="VERSUS",
        versus_game=BoardGameContext(id="167791", name="Terraformacja Marsa"),
    )
    assert "Brass: Birmingham" in captured["user"]
    assert "Terraformacja Marsa" in captured["user"]
    assert "POJEDYNKU" in captured["user"]
    assert res.body == "Brass bije Marsa o głowę w trybie solo."


@pytest.mark.asyncio
async def test_hooks_prompt_carries_angle_hint(monkeypatch):
    writer = LLMCopywriter()
    captured = {}

    async def fake_json(self, system_prompt, user_prompt):
        captured["user"] = user_prompt
        return {
            "situational": "Krytycznie o wadach.",
            "dilemma": "Zgrzyt czy ficzer?",
            "mechanic": "Instrukcja leży.",
            "community": "A wam działa?",
        }

    monkeypatch.setattr(LLMCopywriter, "_llm_json_call", fake_json)
    await writer.generate_hooks(
        HookGenerationRequest(
            raw_notes="Insert nie mieści koszulek, instrukcja gubi zasady.",
            content_angle="CRITICAL_PERSPECTIVE",
        )
    )
    assert "krytyczna perspektywa" in captured["user"].lower()
    assert "ZAKAZ PARAFRAZOWANIA" in captured["user"]


@pytest.mark.asyncio
async def test_hook_diversity_warns_on_paraphrased_variants(monkeypatch):
    writer = LLMCopywriter()
    calls = []

    async def fake_json(self, system_prompt, user_prompt):
        calls.append(user_prompt)
        return {
            "situational": "W piątej rundzie automa weszła korytarzem i zabrała ostatni tlen.",
            "dilemma": "W piątej rundzie automa weszła korytarzem, zabierając ostatni tlen.",
            "mechanic": "Automa w piątej rundzie weszła korytarzem po ostatni tlen.",
            "community": "Czy w piątej rundzie automa też wchodzi wam korytarzem po tlen?",
        }

    monkeypatch.setattr(LLMCopywriter, "_llm_json_call", fake_json)
    res = await writer.generate_hooks(
        HookGenerationRequest(raw_notes="Automa weszła w korytarz w piątej rundzie.")
    )

    assert len(calls) == 1
    assert res.max_hook_similarity >= 0.65
    assert res.diversity_warnings
    assert any("situational" in warning and "dilemma" in warning for warning in res.diversity_warnings)


@pytest.mark.asyncio
async def test_hook_diversity_distinct_angles_pass(monkeypatch):
    writer = LLMCopywriter()

    async def fake_json(self, system_prompt, user_prompt):
        return {
            "situational": "Karton pachniał farbą, a insert wysypał żetony na stół.",
            "dilemma": "Zostawić cienką instrukcję czy dokupić laminowaną kartę pomocy?",
            "mechanic": "Draft kością akcji rozstrzyga kolejność budowy wież.",
            "community": "Jakie strategie stosujecie przeciwko samotnemu władcy?",
        }

    monkeypatch.setattr(LLMCopywriter, "_llm_json_call", fake_json)
    res = await writer.generate_hooks(
        HookGenerationRequest(raw_notes="Unboxing i pierwsze wrażenia z partii na stole.")
    )

    assert res.diversity_warnings == []
    assert res.max_hook_similarity < 0.65


@pytest.mark.asyncio
async def test_hook_diversity_detects_exact_duplicates_with_stopword_only_tokens(monkeypatch):
    writer = LLMCopywriter()

    async def fake_json(self, system_prompt, user_prompt):
        return {
            "situational": "to i w",
            "dilemma": "to i w",
            "mechanic": "to i w",
            "community": "to i w",
        }

    monkeypatch.setattr(LLMCopywriter, "_llm_json_call", fake_json)
    res = await writer.generate_hooks(
        HookGenerationRequest(raw_notes="Krótka notatka z partii na stole.")
    )

    assert res.max_hook_similarity == 1.0
    assert res.diversity_warnings


def test_api_copy_hooks_passes_diversity_metadata(client, monkeypatch):
    async def fake_generate_hooks(request):
        return HookGenerationResult(
            hooks={
                "situational": "Noc przy stole.",
                "dilemma": "Jeden ruch.",
                "mechanic": "Kombo kart.",
                "community": "A u was?",
            },
            diversity_warnings=["Hooki „situational” i „dilemma” są zbyt podobne."],
            max_hook_similarity=0.91,
        )

    monkeypatch.setattr(main.llm_copywriter, "generate_hooks", fake_generate_hooks)
    res = client.post(
        "/api/copy/hooks",
        json={"notes": "W piątej rundzie zabrakło mi 1 tytanu na ocean."},
    )

    assert res.status_code == 200
    data = res.json()
    assert data["diversity_warnings"] == ["Hooki „situational” i „dilemma” są zbyt podobne."]
    assert data["max_hook_similarity"] == 0.91


def test_populate_ideas_sets_crowdfunding_angle(monkeypatch, client):
    from contracts.proactive_radar import IdeaSuggestion, ProactiveRadarReport

    idea = IdeaSuggestion(
        id="idea_gf_nem",
        game_id="",
        game_name="Awaken Realms",
        suggested_title="Hot na Gamefound: Nemesis Retaliation",
        starter_notes="Kampania Nemesis Retaliation — 800% goala.",
        trigger_type="crowdfunding_alert",
        reasoning="Mocny hype.",
        source_ref="gf:nemesis-retaliation",
    )
    report = ProactiveRadarReport(
        generated_at="2026-09-23T00:00:00+00:00",
        total_shelf_games=0,
        hotness_matches_count=0,
        suggested_ideas=[idea],
    )

    async def fake_gather(count):
        return report

    monkeypatch.setattr(main, "_gather_radar_ideas", fake_gather)
    res = client.post("/api/radar/populate-ideas", json={"count": 5})
    assert res.status_code == 200
    created = res.json()["created"]
    assert len(created) == 1
    candidate = get_candidate(created[0]["candidate_id"])
    assert candidate is not None
    assert candidate.suggested_angle == "CROWDFUNDING_PICK"
    assert candidate.source_ref == "gf:nemesis-retaliation"
    assert candidate.status == "new"
    assert candidate.media_availability == "cover_only"
    with db_session() as conn:
        conn.execute("DELETE FROM content_candidates WHERE id = ?", (candidate.id,))


# ============================================================
# PR-2: Proactive Radar
# ============================================================

@pytest.mark.asyncio
async def test_radar_hotness_cross_reference():
    radar = ProactiveRadar()
    shelf = [
        ShelfGameSummary(id="167791", name="Terraformacja Marsa", rating_avg=8.4),
        ShelfGameSummary(id="2453", name="Blokus", rating_avg=7.2),
    ]
    hotness = [
        HotnessGame(id="167791", rank=3, name="Terraforming Mars"),
        HotnessGame(id="9999", rank=1, name="Inna Gra"),
    ]
    suggestions = await radar.scan_hotness_cross_reference(shelf, hotness)
    assert len(suggestions) == 1
    s = suggestions[0]
    assert s.game_id == "167791"
    assert s.trigger_type == "bgg_hotness_surge"
    assert s.urgency == "high"
    assert s.bgg_hotness_rank == 3


@pytest.mark.asyncio
async def test_radar_neglected_gems(monkeypatch):
    import services.proactive_radar_impl as radar_impl

    real_dt = datetime

    class FrozenDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(radar_impl, "datetime", FrozenDT)
    radar = ProactiveRadar()
    fresh_post = real_dt(2026, 11, 20, 12, 0, tzinfo=timezone.utc).isoformat()
    stale_post = real_dt(2026, 8, 20, 12, 0, tzinfo=timezone.utc).isoformat()
    shelf = [
        ShelfGameSummary(id="1", name="Wysoko oceniana, nigdy post", rating_avg=8.2, last_posted_at=None),
        ShelfGameSummary(id="2", name="Za niska ocena", rating_avg=6.9, last_posted_at=None),
        ShelfGameSummary(id="3", name="Świeży post", rating_avg=8.5, last_posted_at=fresh_post),
        ShelfGameSummary(id="4", name="Stary post", rating_avg=8.0, last_posted_at=stale_post),
    ]
    suggestions = await radar.scan_neglected_shelf_gems(shelf, min_rating=7.5, days_since_last_post=60)
    ids = {s.game_id for s in suggestions}
    assert ids == {"1", "4"}
    by_id = {s.game_id: s for s in suggestions}
    assert by_id["1"].trigger_type == "shelf_neglected_gem"
    assert by_id["1"].urgency == "medium"
    assert by_id["4"].urgency == "low"


@pytest.mark.asyncio
async def test_radar_weekly_proposals_dedup_and_report():
    radar = ProactiveRadar()
    shelf = [
        ShelfGameSummary(id="167791", name="Terraformacja Marsa", rating_avg=8.4, last_posted_at=None),
        ShelfGameSummary(id="224517", name="Brass: Birmingham", rating_avg=8.6, last_posted_at=None),
    ]
    hotness = [HotnessGame(id="167791", rank=2, name="Terraforming Mars")]
    report = await radar.generate_weekly_pipeline_proposals(shelf, hotness, proposals_count=3)
    assert report.total_shelf_games == 2
    assert report.hotness_matches_count == 1
    game_ids = [i.game_id for i in report.suggested_ideas]
    # game 167791 appears once (hotness wins over neglected dedupe)
    assert game_ids.count("167791") == 1
    assert report.suggested_ideas[0].trigger_type == "bgg_hotness_surge"
    # Two upcoming slots with HH:00 times, day-independent
    assert report.recommended_post_day
    assert len(re.findall(r"\d{2}:00", report.recommended_post_day)) == 2


def test_radar_slot_rolls_forward_after_thursday_evening(monkeypatch):
    """Thursday 20:30 — today's 19:00 slot is gone; nearest two are next week."""
    from datetime import datetime as real_dt
    import services.proactive_radar_impl as radar_impl

    class FakeDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 9, 24, 20, 30)  # Thursday 20:30

    monkeypatch.setattr(radar_impl, "datetime", FakeDT)
    slot = ProactiveRadar._recommended_slot()
    assert "Wtorek 29.09, 20:00" in slot
    assert "Środa 30.09, 12:00" in slot
    assert "Czwartek" not in slot  # today's slot already passed


def test_radar_slot_same_day_before_thursday_evening(monkeypatch):
    """Thursday morning — today's 19:00 slot is still the nearest one."""
    from datetime import datetime as real_dt
    import services.proactive_radar_impl as radar_impl

    class FakeDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 9, 24, 10, 0)  # Thursday 10:00

    monkeypatch.setattr(radar_impl, "datetime", FakeDT)
    slot = ProactiveRadar._recommended_slot()
    assert "Czwartek 24.09, 19:00" in slot
    assert "Wtorek 29.09, 20:00" in slot


# ============================================================
# PR-3: Meta Publisher
# ============================================================

@pytest.mark.asyncio
async def test_meta_publisher_guardrail_before_network():
    pub = MetaPublisher(access_token="", ig_user_id="")
    with pytest.raises(PostNotApprovedError, match="Human approval required"):
        await pub.publish_post("cnt_1", is_approved=False)


@pytest.mark.asyncio
async def test_meta_publisher_unconfigured_fails_gracefully(monkeypatch):
    # .env may carry real credentials (load_dotenv in main) — force-clean env
    monkeypatch.delenv("META_UNIFIED_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", raising=False)
    pub = MetaPublisher(access_token="", ig_user_id="")
    assert pub.is_configured is False
    assert await pub.verify_token() is False
    with pytest.raises(MetaPublisherError, match="nie jest skonfigurowane"):
        await pub.upload_media_container("https://example.com/x.jpg", "caption")
    with pytest.raises(MetaPublisherError):
        await pub.get_metrics()


def test_meta_publisher_uses_unified_env_token(monkeypatch):
    monkeypatch.setenv("META_UNIFIED_ACCESS_TOKEN", "unified-test-token")
    pub = MetaPublisher()
    _assert_secret_equal(pub.access_token, "unified-test-token")
    assert pub.credential_source == "unified"


def test_meta_publisher_explicit_token_is_explicit_source(monkeypatch):
    monkeypatch.setenv("META_UNIFIED_ACCESS_TOKEN", "unified-test-token")
    pub = MetaPublisher(access_token="explicit-test-token", ig_user_id="1")
    _assert_secret_equal(pub.access_token, "explicit-test-token")
    assert pub.credential_source == "explicit"


def test_meta_publisher_ignores_legacy_meta_access_token(monkeypatch):
    monkeypatch.delenv("META_UNIFIED_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("META_" + "ACCESS_TOKEN", "legacy-test-token")
    monkeypatch.setenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "1")
    pub = MetaPublisher()
    _assert_secret_equal(pub.access_token, "")
    assert pub.is_configured is False


def test_meta_publisher_base_url_unified_graph(monkeypatch):
    monkeypatch.delenv("META_API_VERSION", raising=False)
    pub = MetaPublisher(access_token="t", ig_user_id="1")
    assert pub.base_url == "https://graph.facebook.com/v24.0"


def test_meta_publisher_has_no_refresh_token():
    assert not hasattr(MetaPublisher(access_token="t", ig_user_id="1"), "refresh_token")


def test_meta_publisher_media_url_resolution(tmp_path):
    from services.media_links import media_links

    pub = MetaPublisher(access_token="t", ig_user_id="ig", public_base_url="https://abc.ngrok.io")
    # Remote URL passes through untouched
    assert pub._resolve_media_url("https://cdn.example.com/x.jpg") == "https://cdn.example.com/x.jpg"

    # Local path -> one-shot token URL under the public base (social-mcp pattern)
    media = tmp_path / "spot.png"
    media.write_bytes(b"png")
    url = pub._resolve_media_url(str(media))
    assert url.startswith("https://abc.ngrok.io/media/once/")
    token = url.rsplit("/", 1)[1]
    assert media_links.resolve(token) == media

    # Relative path under cwd works too
    rel = Path("assets/uploads")
    rel.mkdir(parents=True, exist_ok=True)
    rel_file = rel / "test_one_shot.png"
    rel_file.write_bytes(b"png")
    try:
        url2 = pub._resolve_media_url("assets/uploads/test_one_shot.png")
        assert "/media/once/" in url2
    finally:
        rel_file.unlink()

    # Missing public base URL -> clear error for local files
    pub2 = MetaPublisher(access_token="t", ig_user_id="ig", public_base_url="")
    with pytest.raises(MetaPublisherError, match="MEDIA_PUBLIC_BASE_URL"):
        pub2._resolve_media_url(str(media))

    # Nonexistent file -> error
    pub3 = MetaPublisher(access_token="t", ig_user_id="ig", public_base_url="https://abc.ngrok.io")
    with pytest.raises(MetaPublisherError, match="nie istnieje"):
        pub3._resolve_media_url(str(tmp_path / "ghost.png"))


def test_media_links_registry(tmp_path):
    from services.media_links import MediaLinkRegistry

    f = tmp_path / "m.png"
    f.write_bytes(b"img")
    reg = MediaLinkRegistry(ttl_s=60, max_uses=2)
    token = reg.mint(f)
    assert reg.resolve(token) == f
    assert reg.resolve(token) == f
    assert reg.resolve(token) is None  # exhausted
    token2 = reg.mint(f)
    reg.revoke(token2)
    assert reg.resolve(token2) is None
    assert reg.resolve("unknown") is None


def test_api_one_shot_media_endpoint(client, tmp_path):
    from services.media_links import media_links

    f = tmp_path / "once.png"
    f.write_bytes(b"fakepng")
    token = media_links.mint(f)
    res = client.get(f"/media/once/{token}")
    assert res.status_code == 200
    assert res.content == b"fakepng"
    media_links.revoke(token)
    res2 = client.get(f"/media/once/{token}")
    assert res2.status_code == 410
    res3 = client.get("/media/once/nope")
    assert res3.status_code == 410


def test_meta_publisher_video_detection_and_reels(tmp_path):
    assert MetaPublisher.media_kind("clip.mp4") == "video"
    assert MetaPublisher.media_kind("https://cdn.example.com/v.mov") == "video"
    assert MetaPublisher.media_kind("photo.png") == "image"

    pub = MetaPublisher(access_token="tok", ig_user_id="ig1", public_base_url="https://abc.ngrok.io")
    # Real tiny mp4 — the cv2 preflight rejects fake bytes
    import cv2
    import numpy as np
    video = tmp_path / "reel.mp4"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 64))
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    for _ in range(10):
        writer.write(frame)
    writer.release()
    sent = {}

    async def fake_request(method, path, params=None, data=None):
        sent.update(data or {})
        return {"id": "cnt_v1"}

    pub._graph_request = fake_request  # type: ignore

    import asyncio
    res = asyncio.run(pub.upload_media_container(str(video), "Reel caption"))
    assert res.container_id == "cnt_v1"
    assert sent["media_type"] == "REELS"
    assert sent["video_url"].startswith("https://abc.ngrok.io/media/once/")
    assert sent["caption"] == "Reel caption"


@pytest.mark.asyncio
async def test_meta_publisher_publish_flow_mocked():
    pub = MetaPublisher(access_token="tok", ig_user_id="ig1", session=None)
    pub.poll_interval = 0
    calls = []

    async def fake_request(method, path, params=None, data=None):
        calls.append((method, path))
        if method == "GET" and path == "cnt_1":
            return {"status_code": "FINISHED"}
        if method == "POST" and path == "ig1/media_publish":
            return {"id": "media_777"}
        if method == "GET" and path == "media_777":
            return {"permalink": "https://instagram.com/p/abc", "timestamp": "2026-09-20T10:00:00Z"}
        return {}

    pub._graph_request = fake_request  # type: ignore
    res = await pub.publish_post("cnt_1", is_approved=True)
    assert res.external_id == "media_777"
    assert res.permalink == "https://instagram.com/p/abc"
    assert res.published_at == "2026-09-20T10:00:00Z"
    assert ("POST", "ig1/media_publish") in calls


@pytest.mark.asyncio
async def test_meta_publisher_upload_container_mocked(tmp_path):
    pub = MetaPublisher(access_token="tok", ig_user_id="ig1", public_base_url="https://abc.ngrok.io")
    img = tmp_path / "x.png"
    img.write_bytes(b"png")
    sent = {}

    async def fake_request(method, path, params=None, data=None):
        sent.update(data or {})
        return {"id": "cnt_42"}

    pub._graph_request = fake_request  # type: ignore
    res = await pub.upload_media_container(str(img), "Test caption")
    assert res.container_id == "cnt_42"
    assert sent["image_url"].startswith("https://abc.ngrok.io/media/once/")
    assert sent["caption"] == "Test caption"


# ============================================================
# Publish scheduler (#5)
# ============================================================

def test_build_publish_media_resolution(temp_db):
    from services.scheduler import build_publish_media

    card = create_card(KanbanCardCreate(title="Media test"), db_path=temp_db)

    post_img = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png"]), db_path=temp_db)
    assert build_publish_media(post_img) == ("a.png", False, False)

    post_car = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png", "b.png", "c.png"]), db_path=temp_db)
    assert build_publish_media(post_car) == ("a.png,b.png,c.png", True, False)

    # Mixed video+image carousels publish as CAROUSEL — order preserved,
    # video children are handled by upload_media_container (plan 077).
    post_mixed = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png", "clip.mp4"]), db_path=temp_db)
    assert build_publish_media(post_mixed) == ("a.png,clip.mp4", True, False)

    post_mixed_rev = create_post(PostCreate(kanban_card_id=card.id, media_paths=["clip.mp4", "a.png"]), db_path=temp_db)
    assert build_publish_media(post_mixed_rev) == ("clip.mp4,a.png", True, False)

    # Exact-duplicate paths collapse before the carousel decision.
    post_dup = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png", "a.png", "b.png"]), db_path=temp_db)
    assert build_publish_media(post_dup) == ("a.png,b.png", True, False)

    post_dup1 = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png", "a.png"]), db_path=temp_db)
    assert build_publish_media(post_dup1) == ("a.png", False, False)

    # A single video still publishes as a Reel (unchanged).
    post_vid = create_post(PostCreate(kanban_card_id=card.id, media_paths=["clip.mp4"]), db_path=temp_db)
    assert build_publish_media(post_vid) == ("clip.mp4", False, True)

    # Carousel cap: 11 slides -> first 10 joined. Built via model_copy so the
    # test exercises build_publish_media's own cap and survives the
    # max_length=10 that plan 080 adds to PostCreate/PostUpdate.
    post_many = post_img.model_copy(update={"media_paths": [f"s{i}.png" for i in range(11)]})
    media, is_carousel, is_video = build_publish_media(post_many)
    assert is_carousel is True and is_video is False
    assert media == ",".join(f"s{i}.png" for i in range(10))

    # Empty media_paths falls back to thumbnail_url (unchanged behavior).
    post_thumb = create_post(PostCreate(kanban_card_id=card.id, media_paths=[], thumbnail_url="thumb.png"), db_path=temp_db)
    assert build_publish_media(post_thumb) == ("thumb.png", False, False)


def _one_hour_ago() -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()


def _stub_scheduler_sidefx(monkeypatch):
    """Keeps tick() hermetic: no token-check HTTP, no webhook posts."""
    async def _noop(*a, **k):
        return None
    monkeypatch.setattr("services.scheduler.PublishScheduler._daily_token_check", _noop)
    monkeypatch.setattr("services.scheduler.send_alert", _noop)


@pytest.mark.asyncio
async def test_scheduler_publishes_due_approved_post(temp_db, monkeypatch):
    from services.scheduler import PublishScheduler
    from core.db import set_post_schedule

    _stub_scheduler_sidefx(monkeypatch)

    class FakePublisher(MetaPublisher):
        def __init__(self):
            super().__init__(access_token="t", ig_user_id="ig")
        async def upload_media_container(self, media, caption, is_carousel=False, media_type=None):
            from contracts.meta_publisher import MediaUploadResult
            return MediaUploadResult(media_id="cnt_1", container_id="cnt_1")
        async def publish_post(self, container_id, is_approved, scheduled_publish_time=None, is_video=False):
            from contracts.meta_publisher import PublishResult
            return PublishResult(
                external_id="media_9",
                permalink="https://instagram.com/p/zzz",
                published_at="2026-09-20T12:00:00+00:00",
            )

    card = create_card(KanbanCardCreate(title="Sched test"), db_path=temp_db)
    post = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png"], is_approved=True), db_path=temp_db)
    set_post_schedule(post.id, _one_hour_ago(), db_path=temp_db)

    sched = PublishScheduler(FakePublisher(), db_path=temp_db, interval_s=999)
    published = await sched.tick()
    assert published == [post.id]

    refreshed = get_post(post.id, db_path=temp_db)
    assert refreshed.external_id == "media_9"
    assert refreshed.scheduled_for is None
    assert refreshed.publish_error is None
    assert get_card(card.id, db_path=temp_db).status == "published"


@pytest.mark.asyncio
async def test_scheduler_autopopulates_ideas_via_provider(temp_db, monkeypatch):
    """idea_provider fires only after the first-run delay elapsed."""
    from services.scheduler import PublishScheduler

    _stub_scheduler_sidefx(monkeypatch)
    calls = []

    async def provider():
        calls.append(1)

    sched = PublishScheduler(MetaPublisher(), db_path=temp_db, interval_s=999)
    sched.idea_provider = provider
    sched.idea_enabled = True
    sched.idea_first_delay_s = 60

    await sched.tick()  # first tick only arms the timer
    assert calls == []

    sched._idea_next_run = 0  # simulate elapsed delay
    await sched.tick()
    assert calls == [1]


@pytest.mark.asyncio
async def test_scheduler_idea_provider_failure_is_nonfatal(temp_db, monkeypatch):
    """A crashing provider must not break the publish tick."""
    from services.scheduler import PublishScheduler

    _stub_scheduler_sidefx(monkeypatch)

    async def boom():
        raise RuntimeError("radar exploded")

    sched = PublishScheduler(MetaPublisher(), db_path=temp_db, interval_s=999)
    sched.idea_provider = boom
    sched.idea_enabled = True
    sched._idea_next_run = 0

    published = await sched.tick()  # must not raise
    assert published == []


@pytest.mark.asyncio
async def test_scheduler_skips_unapproved_and_records_errors(temp_db, monkeypatch):
    from services.scheduler import PublishScheduler
    from core.db import set_post_schedule

    _stub_scheduler_sidefx(monkeypatch)

    class FailPublisher(MetaPublisher):
        def __init__(self):
            super().__init__(access_token="t", ig_user_id="ig")
        async def upload_media_container(self, media, caption, is_carousel=False, media_type=None):
            raise MetaPublisherError("brak tokenu")

    # Unapproved due post -> skipped, stays armed
    card = create_card(KanbanCardCreate(title="Not approved"), db_path=temp_db)
    post_na = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png"], is_approved=False), db_path=temp_db)
    set_post_schedule(post_na.id, _one_hour_ago(), db_path=temp_db)

    # Approved due post that fails -> publish_error recorded, disarmed
    card2 = create_card(KanbanCardCreate(title="Will fail"), db_path=temp_db)
    post_fail = create_post(PostCreate(kanban_card_id=card2.id, media_paths=["a.png"], is_approved=True), db_path=temp_db)
    set_post_schedule(post_fail.id, _one_hour_ago(), db_path=temp_db)

    sched = PublishScheduler(FailPublisher(), db_path=temp_db, interval_s=999)
    published = await sched.tick()
    assert published == []

    na = get_post(post_na.id, db_path=temp_db)
    assert na.external_id is None and na.publish_error is None
    fail = get_post(post_fail.id, db_path=temp_db)
    assert "brak tokenu" in fail.publish_error
    assert fail.scheduled_for is None
    assert fail.publish_status == "failed"


def test_validate_publishable_checklist(temp_db):
    from core.models import validate_publishable

    card = create_card(KanbanCardCreate(title="Val"), db_path=temp_db)
    post = create_post(PostCreate(kanban_card_id=card.id), db_path=temp_db)
    issues = validate_publishable(post)
    assert any("zatwierdzony" in i for i in issues)
    assert any("podpisu" in i for i in issues)
    assert any("mediów" in i for i in issues)

    ok = create_post(PostCreate(
        kanban_card_id=card.id,
        caption="Dobra partia! #a #b",
        media_paths=["a.png"],
        is_approved=True,
    ), db_path=temp_db)
    assert validate_publishable(ok) == []

    too_many_tags = create_post(PostCreate(
        kanban_card_id=card.id,
        caption="#a #b #c #d #e #f",
        media_paths=["a.png"],
        is_approved=True,
    ), db_path=temp_db)
    assert any("hashtag" in i.lower() for i in validate_publishable(too_many_tags))


def test_claim_post_for_publish_is_atomic(temp_db):
    from core.db import claim_post_for_publish, release_publish_claim

    card = create_card(KanbanCardCreate(title="Claim"), db_path=temp_db)
    post = create_post(PostCreate(kanban_card_id=card.id, is_approved=True), db_path=temp_db)

    assert claim_post_for_publish(post.id, db_path=temp_db) is True
    # Second claim while processing -> denied (double-publish guard)
    assert claim_post_for_publish(post.id, db_path=temp_db) is False
    # Release re-arms
    release_publish_claim(post.id, db_path=temp_db)
    assert get_post(post.id, db_path=temp_db).publish_status is None
    assert claim_post_for_publish(post.id, db_path=temp_db) is True
    # Already published -> permanently denied
    update_post_publish_result(post.id, "m1", "https://instagram.com/p/1", db_path=temp_db)
    assert claim_post_for_publish(post.id, db_path=temp_db) is False
    assert get_post(post.id, db_path=temp_db).publish_status == "published"


def test_claim_due_scheduled_posts_filters_and_claims_once(temp_db):
    from core.db import claim_due_scheduled_posts, set_post_schedule

    card = create_card(KanbanCardCreate(title="Due"), db_path=temp_db)
    due = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png"], is_approved=True), db_path=temp_db)
    set_post_schedule(due.id, "2020-01-01T00:00:00+00:00", db_path=temp_db)

    unapproved = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png"], is_approved=False), db_path=temp_db)
    set_post_schedule(unapproved.id, "2020-01-01T00:00:00+00:00", db_path=temp_db)

    future = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png"], is_approved=True), db_path=temp_db)
    set_post_schedule(future.id, "2999-01-01T00:00:00+00:00", db_path=temp_db)

    claimed = claim_due_scheduled_posts(db_path=temp_db)
    assert [p.id for p in claimed] == [due.id]
    assert claimed[0].publish_status == "processing"
    # Already claimed -> nothing left
    assert claim_due_scheduled_posts(db_path=temp_db) == []
    # Unapproved post was never claimed — stays armed for later approval
    assert get_post(unapproved.id, db_path=temp_db).scheduled_for is not None


@pytest.mark.asyncio
async def test_scheduler_publishes_due_posts_concurrently(temp_db, monkeypatch):
    """Two due posts must interleave — a slow publish can't block the queue."""
    import asyncio as _aio
    from services.scheduler import PublishScheduler
    from core.db import set_post_schedule

    _stub_scheduler_sidefx(monkeypatch)
    events = []

    class SlowPublisher(MetaPublisher):
        def __init__(self):
            super().__init__(access_token="t", ig_user_id="ig")
        async def upload_media_container(self, media, caption, is_carousel=False, media_type=None):
            events.append(("start", media))
            await _aio.sleep(0.05)
            events.append(("end", media))
            from contracts.meta_publisher import MediaUploadResult
            return MediaUploadResult(media_id="c", container_id="c_" + media)
        async def publish_post(self, container_id, is_approved, scheduled_publish_time=None, is_video=False):
            from contracts.meta_publisher import PublishResult
            return PublishResult(external_id="m_" + container_id, permalink="", published_at="2026-09-21T00:00:00Z")

    card = create_card(KanbanCardCreate(title="Concurrent"), db_path=temp_db)
    p1 = create_post(PostCreate(kanban_card_id=card.id, media_paths=["a.png"], is_approved=True), db_path=temp_db)
    p2 = create_post(PostCreate(kanban_card_id=card.id, media_paths=["b.png"], is_approved=True), db_path=temp_db)
    for p in (p1, p2):
        set_post_schedule(p.id, _one_hour_ago(), db_path=temp_db)

    sched = PublishScheduler(SlowPublisher(), db_path=temp_db, interval_s=999)
    published = await sched.tick()
    assert set(published) == {p1.id, p2.id}
    # Both containers started before the first one finished -> real concurrency
    assert events[0][0] == "start" and events[1][0] == "start"


def test_reset_stale_processing_rearms(temp_db):
    from core.db import claim_post_for_publish, reset_stale_processing_posts

    card = create_card(KanbanCardCreate(title="Crash"), db_path=temp_db)
    post = create_post(PostCreate(kanban_card_id=card.id, is_approved=True), db_path=temp_db)
    claim_post_for_publish(post.id, db_path=temp_db)
    assert get_post(post.id, db_path=temp_db).publish_status == "processing"

    assert reset_stale_processing_posts(db_path=temp_db) == 1
    assert get_post(post.id, db_path=temp_db).publish_status is None


# ============================================================
# Public media-only guard (tunnel exposure hardening)
# ============================================================

def test_public_media_only_guard(client, tmp_path):
    from services.media_links import media_links

    tunneled = {"host": "abc123.ngrok.io"}

    # Admin/API surfaces answer 404 for non-local hosts
    res = client.get("/api/kanban", headers=tunneled)
    assert res.status_code == 404
    res2 = client.post("/api/copy/hooks", json={"notes": "x"}, headers=tunneled)
    assert res2.status_code == 404

    # But one-shot media still serves through the tunnel
    f = tmp_path / "m.png"
    f.write_bytes(b"img")
    token = media_links.mint(f)
    res3 = client.get(f"/media/once/{token}", headers=tunneled)
    assert res3.status_code == 200
    media_links.revoke(token)

    # Same requests work fine on localhost (default TestClient host)
    assert client.get("/api/kanban").status_code == 200


# ============================================================
# Creator persona (IG caption mining)
# ============================================================

@pytest.mark.asyncio
async def test_fetch_recent_media_mocked():
    pub = MetaPublisher(access_token="tok", ig_user_id="ig1")

    async def fake_request(method, path, params=None, data=None):
        assert path == "ig1/media"
        assert "caption" in params["fields"]
        return {"data": [{"id": "m1", "caption": "Super partia!"}, {"id": "m2"}]}

    pub._graph_request = fake_request  # type: ignore
    media = await pub.fetch_recent_media(limit=10)
    assert len(media) == 2


@pytest.mark.asyncio
async def test_persona_refresh_llm_and_stats(tmp_path, monkeypatch):
    from services.persona import PersonaService, load_persona

    class FakePublisher:
        async def fetch_recent_media(self, limit=25):
            return [
                {"id": "m1", "caption": "Automa znów wygrała! #gryplanszowe #solo"},
                {"id": "m2", "caption": "Ciekawe combo wyszło? #botangrasam"},
            ]

    writer = LLMCopywriter()

    async def fake_llm(system, user):
        return '{"style_summary": "Krótkie konkretne relacje z emocjami.", "tone_traits": ["zwięzły"], "emoji_usage": "rzadko"}'

    monkeypatch.setattr(writer, "_llm_call", fake_llm)
    writer._last_provider = "ollama"

    svc = PersonaService(writer, path=tmp_path / "persona.json")
    profile = await svc.refresh(FakePublisher(), limit=5)
    assert profile["style_summary"].startswith("Krótkie")
    assert profile["analysis_engine"] == "ollama"
    assert profile["posts_analyzed"] == 2
    assert profile["captions_analyzed"] == 2
    assert set(profile["top_hashtags"]) & {"gryplanszowe", "solo", "botangrasam"}

    from core.db import activate_persona_version

    activate_persona_version(profile["candidate_version"])
    loaded = load_persona(tmp_path / "persona.json")
    assert loaded["style_summary"] == profile["style_summary"]


@pytest.mark.asyncio
async def test_persona_stats_fallback(tmp_path, monkeypatch):
    from services.persona import PersonaService

    class FakePublisher:
        async def fetch_recent_media(self, limit=25):
            return [{"id": "m1", "caption": "Krótka relacja. #x"}]

    writer = LLMCopywriter()

    async def boom(system, user):
        raise RuntimeError("no llm")

    monkeypatch.setattr(writer, "_llm_call", boom)
    svc = PersonaService(writer, path=tmp_path / "p.json")
    profile = await svc.refresh(FakePublisher())
    assert profile["analysis_engine"] == "stats-only"
    assert profile["captions_analyzed"] == 1


@pytest.mark.asyncio
async def test_persona_chunked_synthesis(tmp_path, monkeypatch):
    """Corpus > chunk size → per-chunk partials merged by a synthesis call."""
    from services.persona import PersonaService, _chunk_captions

    caps = [f"Post {i}: " + "x" * 4000 for i in range(8)]  # ~32k chars → 3 chunks
    chunks = _chunk_captions(caps)
    assert len(chunks) >= 2

    calls = []
    writer = LLMCopywriter()

    async def fake_llm(system, user):
        calls.append(user)
        if "ANALIZY CZĄSTKOWE" in user:
            return '{"style_summary": "Zsyntetyzowany styl."}'
        return '{"style_summary": "Czastkowa %d.", "tone_traits": ["t"]}' % len(calls)

    monkeypatch.setattr(writer, "_llm_call", fake_llm)
    writer._last_provider = "ollama"

    svc = PersonaService(writer, path=tmp_path / "p.json")
    profile = await svc._analyze_corpus(caps)
    assert profile["style_summary"] == "Zsyntetyzowany styl."
    assert len(calls) == len(chunks) + 1  # N partials + 1 synthesis


def test_api_persona_endpoint(client):
    res = client.get("/api/persona")
    assert res.status_code == 200
    assert "exists" in res.json()


# ============================================================
# Cross-post (FB Page / Threads) + health check
# ============================================================

class _FakeResp:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeHttpxClient:
    """httpx.AsyncClient stub returning canned JSON for post/get."""

    def __init__(self, post_payload=None, get_payload=None):
        self._post = post_payload or {"id": "ext_1"}
        self._get = get_payload or {"id": "p1", "name": "Test Page"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, data=None, params=None, headers=None):
        return _FakeResp(self._post)

    async def get(self, url, params=None, headers=None):
        return _FakeResp(self._get)


@pytest.mark.asyncio
async def test_crosspost_reports_unconfigured(monkeypatch):
    from services.crosspost import CrosspostService

    monkeypatch.delenv("FB_PAGE_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("FB_PAGE_ID", raising=False)
    monkeypatch.delenv("THREADS_ACCESS_TOKEN", raising=False)
    svc = CrosspostService()
    assert not svc.facebook.is_configured
    assert not svc.threads.is_configured
    assert await svc.publish_all(["x.png"], "cap") == [
        {"service": "facebook", "ok": False, "error": "not configured"},
        {"service": "threads", "ok": False, "error": "not configured"},
    ]


@pytest.mark.asyncio
async def test_facebook_publish_single_image(monkeypatch):
    import services.crosspost as xp

    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN", "t")
    monkeypatch.setenv("FB_PAGE_ID", "p1")
    monkeypatch.setattr(xp.httpx, "AsyncClient", lambda *a, **kw: _FakeHttpxClient())
    res = await xp.FacebookPagePublisher().publish(["https://cdn.example.com/x.jpg"], "cap")
    assert res == {"service": "facebook", "ok": True, "external_id": "ext_1"}


@pytest.mark.asyncio
async def test_threads_publish_truncates_caption(monkeypatch):
    import services.crosspost as xp

    monkeypatch.setenv("THREADS_ACCESS_TOKEN", "t")
    monkeypatch.delenv("THREADS_USER_ID", raising=False)
    monkeypatch.setattr(xp.httpx, "AsyncClient", lambda *a, **kw: _FakeHttpxClient())
    res = await xp.ThreadsPublisher().publish(["https://cdn.example.com/x.jpg"], "x" * 900)
    assert res["ok"] is True
    assert res["service"] == "threads"


@pytest.mark.asyncio
async def test_threads_refresh_token_persists_vault_only(monkeypatch, tmp_path):
    import services.crosspost as xp
    from core.db import get_social_account
    from services.vault import decrypt_token

    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("THREADS_ACCESS_TOKEN=old\n")
    monkeypatch.setenv("THREADS_ACCESS_TOKEN", "old")
    monkeypatch.setattr(
        xp.httpx, "AsyncClient",
        lambda *a, **kw: _FakeHttpxClient(
            get_payload={"access_token": "new_tok", "expires_in": 5183999}
        ),
    )
    pub = xp.ThreadsPublisher()
    assert await pub.refresh_token() is True
    _assert_secret_equal(pub.token, "new_tok")
    row = get_social_account("threads")
    assert row is not None
    _assert_secret_equal(decrypt_token(row["access_token_enc"]), "new_tok")
    assert row["status"] == "active"
    assert row["expires_at"] is not None
    assert row["refresh_after"] is not None
    _assert_secret_equal(os.environ["THREADS_ACCESS_TOKEN"], "old")
    assert env_file.read_text() == "THREADS_ACCESS_TOKEN=old\n"


@pytest.mark.asyncio
async def test_threads_refresh_token_rejected(monkeypatch, tmp_path):
    import services.crosspost as xp
    from core.db import get_social_account
    from services.vault import decrypt_token

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("THREADS_ACCESS_TOKEN=old\n")
    monkeypatch.setenv("THREADS_ACCESS_TOKEN", "old")
    monkeypatch.setattr(
        xp.httpx, "AsyncClient",
        lambda *a, **kw: _FakeHttpxClient(
            get_payload={"error": {"message": "expired"}}
        ),
    )
    pub = xp.ThreadsPublisher()
    assert await pub.refresh_token() is False
    _assert_secret_equal(pub.token, "old")
    row = get_social_account("threads")
    assert row is not None
    _assert_secret_equal(decrypt_token(row["access_token_enc"]), "old")


def test_health_endpoint_shape(client, monkeypatch):
    monkeypatch.setattr(main.meta_publisher, "access_token", "")
    monkeypatch.setattr(main.meta_publisher, "ig_user_id", "")
    res = client.get("/api/health/services")
    assert res.status_code == 200
    body = res.json()
    assert set(body) == {"instagram", "facebook", "threads"}
    ig = body["instagram"]
    assert ig["configured"] is False
    assert ig["ok"] is False
    assert ig["detail"] == "brak unified credential w vault (bootstrap: META_UNIFIED_ACCESS_TOKEN / INSTAGRAM_BUSINESS_ACCOUNT_ID)"
    assert ig["status"] == "unconfigured"
    assert ig["credential_source"] == "unified"
    for provider in body.values():
        for key in ("status", "expires_at", "refresh_after", "last_refresh_at", "credential_source"):
            assert key in provider


# ============================================================
# DB helpers for publish loop
# ============================================================

def test_post_publish_result_and_insights_helpers(temp_db):
    card = create_card(KanbanCardCreate(title="Publish test"), db_path=temp_db)
    post = create_post(PostCreate(kanban_card_id=card.id), db_path=temp_db)

    updated = update_post_publish_result(
        post.id, external_id="media_1", permalink="https://instagram.com/p/x",
        published_at="2026-09-20T10:00:00Z", db_path=temp_db,
    )
    assert updated.external_id == "media_1"
    assert updated.permalink == "https://instagram.com/p/x"
    assert updated.published_at == "2026-09-20T10:00:00Z"

    updated2 = update_post_insights(post.id, {"like_count": 42, "reach": 900}, db_path=temp_db)
    assert updated2.insights["like_count"] == 42
    assert updated2.insights["reach"] == 900
    assert "fetched_at" in updated2.insights

    refetched = get_post(post.id, db_path=temp_db)
    assert refetched.insights["like_count"] == 42


def test_list_shelf_summaries_counts(temp_db):
    from core.db import list_shelf_summaries, upsert_board_game
    from core.models import BoardGame

    upsert_board_game(BoardGame(id="g1", name="Gra A", rating_avg=8.0), db_path=temp_db)
    upsert_board_game(BoardGame(id="g2", name="Gra B", rating_avg=7.9), db_path=temp_db)
    card = create_card(KanbanCardCreate(title="Karta gry A", board_game_id="g1"), db_path=temp_db)
    post = create_post(PostCreate(kanban_card_id=card.id), db_path=temp_db)
    update_post_publish_result(post.id, "m1", "https://instagram.com/p/1", db_path=temp_db)

    rows = {r["id"]: r for r in list_shelf_summaries(temp_db)}
    assert rows["g1"]["post_count"] == 1
    assert rows["g2"]["post_count"] == 0
    assert rows["g1"]["rating_avg"] == 8.0


# ============================================================
# API integration for new endpoints
# ============================================================

def test_api_radar_proposals_and_populate(client, monkeypatch):
    async def fake_hotness(*args, **kwargs):
        return [{"rank": 1, "id": "167791", "name": "Terraformacja Marsa", "year_published": 2016, "thumbnail_url": None}]

    async def _no_external(*args, **kwargs):
        return []

    monkeypatch.setattr(main.bgg_client, "get_hotness", fake_hotness)
    # Keep the test hermetic — external trend sources stay stubbed off
    monkeypatch.setattr(main.rss_radar, "fetch_news", _no_external)
    monkeypatch.setattr(main.gamefound_radar, "suggest_ideas", _no_external)

    res = client.get("/api/radar/proposals")
    assert res.status_code == 200
    report = res.json()
    assert "suggested_ideas" in report
    assert report["total_shelf_games"] >= 0

    res2 = client.post("/api/radar/populate-ideas", json={"count": 5})
    assert res2.status_code == 200
    payload = res2.json()
    assert "created" in payload and "skipped" in payload

    # Second run refreshes the same candidates instead of creating duplicates.
    first_refs = {c["source_ref"] for c in payload["created"]}
    res3 = client.post("/api/radar/populate-ideas", json={"count": 5})
    assert res3.status_code == 200
    payload3 = res3.json()
    assert payload3["created"] == []
    updated_refs = {c["source_ref"] for c in payload3["updated"]}
    assert first_refs <= updated_refs

    # Cleanup candidates created by this integration path.
    ids = [c["candidate_id"] for c in payload["created"] + payload3["created"] + payload3["updated"]]
    with db_session() as conn:
        for candidate_id in ids:
            conn.execute("DELETE FROM content_candidates WHERE id = ?", (candidate_id,))


def _stub_meta_status(monkeypatch, debug, valid=True):
    monkeypatch.setattr(main.meta_publisher, "access_token", "tok")
    monkeypatch.setattr(main.meta_publisher, "ig_user_id", "123")
    monkeypatch.setattr(main.meta_publisher, "credential_source", "unified")

    async def fake_verify():
        return valid

    async def fake_debug():
        return debug

    monkeypatch.setattr(main.meta_publisher, "verify_token", fake_verify)
    monkeypatch.setattr(main.meta_publisher, "get_token_debug", fake_debug)


def test_api_meta_status_offline(client, monkeypatch):
    monkeypatch.setattr(main.meta_publisher, "access_token", "")
    monkeypatch.setattr(main.meta_publisher, "ig_user_id", "")
    res = client.get("/api/meta/status")
    assert res.status_code == 200
    data = res.json()
    assert data["configured"] is False
    assert data["token_valid"] is False
    assert data["scope_status"] == "unknown"
    assert data["token_scopes"] is None
    assert data["missing_scopes"] is None
    assert data["token_expiry_semantics"] == "unconfigured"


def test_api_meta_status_scope_complete_non_expiring(client, monkeypatch):
    _stub_meta_status(monkeypatch, {
        "is_valid": True,
        "token_type": "USER",
        "app_id": "12345",
        "expires_at": None,
        "data_access_expires_at": None,
        "scopes": sorted(REQUIRED_UNIFIED_SCOPES),
    })
    res = client.get("/api/meta/status")
    assert res.status_code == 200
    data = res.json()
    for key in (
        "token_scopes", "missing_scopes", "scope_status", "token_type",
        "data_access_expires_at", "token_expiry_semantics",
    ):
        assert key in data
    assert data["token_valid"] is True
    assert data["token_type"] == "USER"
    assert data["token_scopes"] == sorted(REQUIRED_UNIFIED_SCOPES)
    assert data["scope_status"] == "complete"
    assert data["missing_scopes"] == []
    assert data["token_expiry_semantics"] == "non_expiring"
    assert data["token_expires_at"] is None
    assert data["token_expires_in_days"] is None


def test_api_meta_status_scope_missing_comments(client, monkeypatch):
    scopes = sorted(REQUIRED_UNIFIED_SCOPES - {"instagram_manage_comments"})
    _stub_meta_status(monkeypatch, {
        "is_valid": True,
        "token_type": "USER",
        "app_id": "12345",
        "expires_at": None,
        "data_access_expires_at": None,
        "scopes": scopes,
    })
    res = client.get("/api/meta/status")
    assert res.status_code == 200
    data = res.json()
    assert data["token_valid"] is True
    assert data["scope_status"] == "missing"
    assert data["missing_scopes"] == ["instagram_manage_comments"]


def test_api_meta_status_introspection_unavailable_is_unknown(client, monkeypatch):
    _stub_meta_status(monkeypatch, {})
    res = client.get("/api/meta/status")
    assert res.status_code == 200
    data = res.json()
    assert data["token_valid"] is True
    assert data["token_scopes"] is None
    assert data["missing_scopes"] is None
    assert data["scope_status"] == "unknown"
    assert data["token_expiry_semantics"] == "unknown"


def test_api_meta_status_concrete_expiry_and_data_access(client, monkeypatch):
    token_exp = (datetime.now(timezone.utc) + timedelta(days=9)).isoformat()
    data_exp = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    _stub_meta_status(monkeypatch, {
        "is_valid": True,
        "token_type": "USER",
        "app_id": "12345",
        "expires_at": token_exp,
        "data_access_expires_at": data_exp,
        "scopes": sorted(REQUIRED_UNIFIED_SCOPES),
    })
    res = client.get("/api/meta/status")
    assert res.status_code == 200
    data = res.json()
    assert data["token_expiry_semantics"] == "expires"
    assert data["token_expires_at"] == token_exp
    assert data["token_expires_in_days"] is not None
    assert data["data_access_expires_at"] == data_exp
    assert data["data_access_expires_in_days"] is not None


def test_api_publish_requires_approval(client):
    create_res = client.post("/api/kanban", json={"title": "Publish guardrail test"})
    card_id = create_res.json()["id"]
    post_id = create_res.json()["post"]["id"]
    res = client.post(f"/api/posts/{post_id}/publish", json={})
    assert res.status_code == 403
    client.delete(f"/api/kanban/{card_id}")


def test_api_publish_not_configured(client, monkeypatch):
    monkeypatch.setattr(main.meta_publisher, "access_token", "")
    monkeypatch.setattr(main.meta_publisher, "ig_user_id", "")
    create_res = client.post("/api/kanban", json={"title": "Publish offline test"})
    card_id = create_res.json()["id"]
    post_id = create_res.json()["post"]["id"]
    client.put(f"/api/posts/{post_id}", json={
        "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "caption": "Test caption",
        "media_paths": ["assets/uploads/x.png"],
        "is_approved": True,
    })
    res = client.post(f"/api/posts/{post_id}/publish", json={})
    assert res.status_code == 502
    assert "skonfigurowane" in res.json()["detail"]
    client.delete(f"/api/kanban/{card_id}")


def test_api_copy_endpoints_still_work_with_fallback(client):
    valid_notes = "W piątej rundzie brakło mi 1 tytanu na ocean, a potwór wszedł w korytarz."
    hooks_res = client.post("/api/copy/hooks", json={"notes": valid_notes})
    assert hooks_res.status_code == 200
    data = hooks_res.json()
    assert "situational" in data["hooks"]
    assert data["engine"] in ("template-fallback", "botex_cloud", "openrouter", "openai", "anthropic", "ollama")

    compose_res = client.post("/api/copy/compose", json={
        "notes": valid_notes,
        "hook_variant": "situational",
    })
    assert compose_res.status_code == 200
    comp = compose_res.json()
    assert 3 <= int(comp["hashtag_count"]) <= 5
    assert "#botangrasam" in comp["hashtags"]
    # Threads variant: present, within the 500-char platform limit
    assert comp["threads_caption"] is not None
    assert len(comp["threads_caption"]) <= 500


def test_api_copy_engine_status(client):
    res = client.get("/api/copy/engine-status")
    assert res.status_code == 200
    assert "engine" in res.json()

# ============================================================
# PR-4: external trend sources (RSS + Gamefound) + idea persistence
# ============================================================

_SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>Portal Games Blog</title>
<item>
  <title>Terraformacja Marsa: zapowiedziano nowy dodatek</title>
  <link>https://blog.example/tm-addon</link>
  <guid>https://blog.example/?p=1</guid>
</item>
<item>
  <title>Podsumowanie roku w wydawnictwie</title>
  <link>https://blog.example/year</link>
  <guid>https://blog.example/?p=2</guid>
</item>
</channel></rss>"""


@pytest.mark.asyncio
async def test_rss_radar_maps_entries_and_matches_shelf():
    from services.rss_radar import PublisherNewsRadar

    radar = PublisherNewsRadar(feeds=["https://example.com/feed"])

    async def fake_fetch(session, url):
        return _SAMPLE_RSS

    radar._fetch_feed = fake_fetch
    ideas = await radar.fetch_news(known_games=[("167791", "Terraformacja Marsa")])
    assert len(ideas) == 2
    assert all(i.trigger_type == "publisher_news" for i in ideas)
    assert all(i.source_ref.startswith("rss:") for i in ideas)
    matched = [i for i in ideas if i.game_id == "167791"]
    assert len(matched) == 1
    assert matched[0].urgency == "medium"
    assert matched[0].confidence_score > [i for i in ideas if not i.game_id][0].confidence_score


@pytest.mark.asyncio
async def test_rss_radar_graceful_on_broken_feed_and_no_feeds():
    from services.rss_radar import PublisherNewsRadar

    radar = PublisherNewsRadar(feeds=["https://down.example/feed"])

    async def boom(session, url):
        raise RuntimeError("connection refused")

    radar._fetch_feed = boom
    assert await radar.fetch_news() == []
    assert await PublisherNewsRadar(feeds=[]).fetch_news() == []


def _gf_campaign(url_name, name, backers, end_in_days, desc=""):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    return {
        "projectName": name,
        "projectUrlName": url_name,
        "creatorName": "Mindclash Games",
        "campaignGoal": 100000,
        "fundsGathered": 250000,
        "backerCount": backers,
        "currencyShortName": "EUR",
        "campaignStartDate": (now - timedelta(days=10)).isoformat(),
        "campaignEndDate": (now + timedelta(days=end_in_days)).isoformat(),
        "shortDescription": desc,
        "projectHomeUrl": f"https://gamefound.com/en/projects/{url_name}",
        "projectImageUrl": "https://img.example/banner.png",
    }


@pytest.mark.asyncio
async def test_gamefound_trending_maps_campaigns(monkeypatch):
    from services.gamefound_impl import GamefoundRadar

    gf = GamefoundRadar()
    payload = [
        _gf_campaign("voidfall", "Voidfall", 9000, 20, "Epic 4x space opera with solo mode"),
        _gf_campaign("small", "Tiny Game", 10, 30),
    ]

    async def fake_get(path, params=None):
        return payload

    monkeypatch.setattr(gf, "_get_json", fake_get)
    campaigns = await gf.fetch_trending_campaigns()
    assert len(campaigns) == 2
    top = campaigns[0]
    assert top.campaign_id == "voidfall"
    assert top.platform == "gamefound"
    assert top.title == "Voidfall"
    assert top.funding_percent == 250.0
    assert top.has_solo_mode is True
    assert top.status == "active"
    assert top.backers_count == 9000
    assert campaigns[0].backers_count >= campaigns[1].backers_count


@pytest.mark.asyncio
async def test_gamefound_ending_soon_filters(monkeypatch):
    from services.gamefound_impl import GamefoundRadar

    gf = GamefoundRadar()
    payload = [
        _gf_campaign("closing", "Closing Soon", 500, 2),
        _gf_campaign("fresh", "Fresh Start", 8000, 40),
    ]

    async def fake_get(path, params=None):
        return payload

    monkeypatch.setattr(gf, "_get_json", fake_get)
    ending = await gf.fetch_ending_soon(hours_left=48)
    assert [c.campaign_id for c in ending] == ["closing"]


@pytest.mark.asyncio
async def test_gamefound_search_campaign_fuzzy(monkeypatch):
    from services.gamefound_impl import GamefoundRadar

    gf = GamefoundRadar()

    async def fake_get(path, params=None):
        if "getCrowdfundingProject" in path:
            raise RuntimeError("404")
        return [_gf_campaign("voidfall", "Voidfall: Deluxe Edition", 9000, 20)]

    monkeypatch.setattr(gf, "_get_json", fake_get)
    found = await gf.search_campaign("Voidfall")
    assert found is not None
    assert found.campaign_id == "voidfall"
    assert await gf.search_campaign("Nonexistent XYZZY") is None


@pytest.mark.asyncio
async def test_gamefound_graceful_on_network_error(monkeypatch):
    from services.gamefound_impl import GamefoundRadar

    gf = GamefoundRadar()

    async def boom(path, params=None):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(gf, "_get_json", boom)
    assert await gf.fetch_trending_campaigns() == []
    assert await gf.fetch_ending_soon() == []
    assert await gf.search_campaign("anything") is None
    assert await gf.suggest_ideas() == []


@pytest.mark.asyncio
async def test_gamefound_suggest_ideas_trigger_and_urgency(monkeypatch):
    from services.gamefound_impl import GamefoundRadar

    gf = GamefoundRadar()

    async def fake_get(path, params=None):
        return [_gf_campaign("voidfall", "Voidfall", 9000, 2, "solo campaign")]

    monkeypatch.setattr(gf, "_get_json", fake_get)
    ideas = await gf.suggest_ideas(known_games=[("167791", "Terraformacja Marsa")])
    assert len(ideas) == 1
    idea = ideas[0]
    assert idea.trigger_type == "crowdfunding_alert"
    assert idea.source_ref == "gf:voidfall"
    assert idea.urgency == "high"  # ends in ~1 day


@pytest.mark.asyncio
async def test_kickstarter_ending_ideas_include_deadline_and_link(monkeypatch):
    from contracts.gamefound_scraper import CrowdfundingCampaign
    from services.kickstarter_impl import KickstarterRadar

    radar = KickstarterRadar()
    campaign = CrowdfundingCampaign(
        campaign_id="test-solo-campaign",
        platform="kickstarter",
        title="Test Solo Campaign",
        publisher_name="Test Publisher",
        funding_percent=240.0,
        amount_raised=12000.0,
        backers_count=300,
        days_left=20,
        url="https://www.kickstarter.com/projects/test/test-solo-campaign",
    )
    monkeypatch.setattr(radar, "_fetch_and_parse", lambda url: [campaign])

    ideas = await radar.suggest_ideas(known_games=[])
    ending = next(idea for idea in ideas if idea.suggested_title.startswith("Ostatnie godziny"))

    assert "Zostały 2 dni" in ending.starter_notes
    assert f"Link: {campaign.url}" in ending.starter_notes
    assert ending.source_ref == "ks:test-solo-campaign"


def test_idea_suggestion_persistence_and_dedup(temp_db):
    from core.db import (
        delete_card,
        list_populated_idea_refs,
        record_idea_suggestion,
    )

    card = create_card(KanbanCardCreate(title="Test idea card"), db_path=temp_db)

    # Seen but not populated -> does not dedup yet
    record_idea_suggestion(
        "gf:voidx", None, "Void", "Hot GF: Void", "crowdfunding_alert",
        db_path=temp_db,
    )
    assert "gf:voidx" not in list_populated_idea_refs(temp_db)

    # Materialized into a card -> dedups
    record_idea_suggestion(
        "gf:voidx", None, "Void", "Hot GF: Void", "crowdfunding_alert",
        kanban_card_id=card.id, db_path=temp_db,
    )
    assert "gf:voidx" in list_populated_idea_refs(temp_db)

    # Re-recording without card keeps the link (no regression)
    record_idea_suggestion(
        "gf:voidx", None, "Void", "Hot GF: Void", "crowdfunding_alert",
        db_path=temp_db,
    )
    assert "gf:voidx" in list_populated_idea_refs(temp_db)

    # Card deleted -> idea may resurface
    delete_card(card.id, db_path=temp_db)
    assert "gf:voidx" not in list_populated_idea_refs(temp_db)

# ============================================================
# PR-5: BGG curl_cffi fallback + Meta rolling publish cap
# ============================================================

class _FakeAiohttpResp:
    def __init__(self, status=403):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        import aiohttp
        raise aiohttp.ClientError(f"HTTP {self.status}")


class _FakeAiohttpSession:
    headers = {}
    closed = False

    def __init__(self, status=403):
        self._status = status

    def get(self, url, **kw):
        return _FakeAiohttpResp(self._status)


@pytest.mark.asyncio
async def test_bgg_403_falls_back_to_curl_cffi(monkeypatch):
    from services.bgg import BGGClient

    client = BGGClient()
    client._session = _FakeAiohttpSession(status=403)

    calls = []

    async def fake_cffi(url):
        calls.append(url)
        return "<items><item objectid='1'/></items>"

    monkeypatch.setattr(client, "_fetch_via_cffi", fake_cffi)
    out = await client._fetch_with_retry("https://boardgamegeek.com/xmlapi2/hot", max_wait=5)
    assert out.startswith("<items>")
    assert calls == ["https://boardgamegeek.com/xmlapi2/hot"]


@pytest.mark.asyncio
async def test_bgg_403_without_cffi_times_out(monkeypatch):
    from services.bgg import BGGClient, BGGTimeoutError

    client = BGGClient()
    client._session = _FakeAiohttpSession(status=403)

    async def no_cffi(url):
        return None

    monkeypatch.setattr(client, "_fetch_via_cffi", no_cffi)
    with pytest.raises(BGGTimeoutError):
        await client._fetch_with_retry("https://boardgamegeek.com/xmlapi2/hot", max_wait=0.5)


@pytest.mark.asyncio
async def test_bgg_hotness_reports_live_then_cache_metadata(monkeypatch):
    from services.bgg import BGGClient

    client = BGGClient()

    async def fake_fetch(url, max_wait=6.0):
        return """<items>
          <item rank=\"1\" id=\"123\">
            <name value=\"Testowa Gra\" />
            <yearpublished value=\"2024\" />
          </item>
        </items>"""

    monkeypatch.setattr(client, "_fetch_with_retry", fake_fetch)
    first = await client.get_hotness(force_refresh=True)
    assert first[0]["name"] == "Testowa Gra"
    meta = client.get_hotness_metadata()
    assert meta["source"] == "live"
    assert meta["original_source"] == "live"
    assert meta["fetched_at"]
    assert meta["cache_age_seconds"] == 0

    cached = await client.get_hotness()
    assert cached == first
    meta = client.get_hotness_metadata()
    assert meta["source"] == "cache"
    assert meta["original_source"] == "live"
    assert meta["cache_age_seconds"] >= 0


@pytest.mark.asyncio
async def test_bgg_hotness_reports_fallback_and_cached_fallback_metadata(monkeypatch, tmp_path):
    from services.bgg import BGGClient, BGGError

    sample_path = tmp_path / "sample_collection.json"
    sample_path.write_text('[{"id": "1", "name": "Awaryjna Gra"}]', encoding="utf-8")
    client = BGGClient(sample_path=sample_path)

    async def failing_fetch(url, max_wait=6.0):
        raise BGGError("offline")

    monkeypatch.setattr(client, "_fetch_with_retry", failing_fetch)
    fallback = await client.get_hotness(force_refresh=True)
    assert fallback[0]["name"] == "Awaryjna Gra"
    meta = client.get_hotness_metadata()
    assert meta["source"] == "fallback"
    assert meta["original_source"] == "fallback"
    assert meta["fetched_at"]

    await client.get_hotness()
    meta = client.get_hotness_metadata()
    assert meta["source"] == "cache"
    assert meta["original_source"] == "fallback"


def test_count_recent_publishes_window(temp_db):
    from datetime import datetime, timedelta, timezone
    from core.db import count_recent_publishes, update_post
    from core.models import PostUpdate

    card = create_card(KanbanCardCreate(title="c"), db_path=temp_db)
    post = create_post(PostCreate(kanban_card_id=card.id), db_path=temp_db)
    assert count_recent_publishes(db_path=temp_db) == 0

    update_post_publish_result(post.id, "m1", "https://ig/p/1", db_path=temp_db)
    assert count_recent_publishes(db_path=temp_db) == 1

    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    update_post(post.id, PostUpdate(published_at=old), db_path=temp_db)
    assert count_recent_publishes(db_path=temp_db) == 0


@pytest.mark.asyncio
async def test_pipeline_rate_limit_blocks_before_meta_call(temp_db, monkeypatch):
    from services.scheduler import MetaPublishRateLimitError, execute_publish_pipeline

    monkeypatch.setenv("META_PUBLISH_DAILY_LIMIT", "1")
    card = create_card(KanbanCardCreate(title="c"), db_path=temp_db)
    done = create_post(PostCreate(kanban_card_id=card.id), db_path=temp_db)
    update_post_publish_result(done.id, "m1", "u", db_path=temp_db)

    post = create_post(PostCreate(kanban_card_id=card.id, caption="x"), db_path=temp_db)
    pub = MetaPublisher()
    called = []

    async def boom(*a, **k):
        called.append(1)
        raise RuntimeError("should never reach Meta")

    monkeypatch.setattr(pub, "upload_media_container", boom)
    with pytest.raises(MetaPublishRateLimitError):
        await execute_publish_pipeline(
            post, pub, "cap", "m.jpg", False, False, db_path=temp_db
        )
    assert called == []


@pytest.mark.asyncio
async def test_pipeline_ig_survives_crosspost_failure(temp_db, monkeypatch):
    """Regression: failed FB/Threads fan-out must not undo a successful IG publish."""
    import services.crosspost as crosspost_mod
    from contracts.meta_publisher import MediaUploadResult, PublishResult
    from services.scheduler import execute_publish_pipeline

    _stub_scheduler_sidefx(monkeypatch)
    pub = MetaPublisher()

    async def fake_upload(media, caption, is_carousel=False, media_type=None):
        return MediaUploadResult(media_id="cnt_1", container_id="cnt_1")

    async def fake_publish(container_id, is_approved, scheduled_publish_time=None, is_video=False):
        return PublishResult(
            external_id="media_9",
            permalink="https://instagram.com/p/zzz",
            published_at="2026-09-20T12:00:00+00:00",
        )

    async def fail_cross(*a, **k):
        return [{"service": "facebook", "ok": False, "error": "token expired"}]

    monkeypatch.setattr(pub, "upload_media_container", fake_upload)
    monkeypatch.setattr(pub, "publish_post", fake_publish)
    monkeypatch.setattr(crosspost_mod.CrosspostService, "publish_all", fail_cross)

    card = create_card(KanbanCardCreate(title="c"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id, caption="x", media_paths=["m.jpg"],
        publish_targets=["instagram", "facebook"],
    ), db_path=temp_db)

    await execute_publish_pipeline(post, pub, "cap", "m.jpg", False, False, db_path=temp_db)

    refreshed = get_post(post.id, db_path=temp_db)
    assert refreshed.external_id == "media_9"
    assert refreshed.permalink == "https://instagram.com/p/zzz"
    assert refreshed.publish_status == "published"
    assert refreshed.insights["crosspost"] == [
        {"service": "facebook", "ok": False, "error": "token expired"}
    ]
    assert refreshed.insights["published_platforms"] == ["instagram"]
    assert get_card(card.id, db_path=temp_db).status == "published"


@pytest.mark.asyncio
async def test_pipeline_facebook_only_success_persists_result(temp_db, monkeypatch):
    import services.crosspost as crosspost_mod
    from services.scheduler import execute_publish_pipeline

    _stub_scheduler_sidefx(monkeypatch)
    pub = MetaPublisher()
    ig_called = []

    async def record_ig(*a, **k):
        ig_called.append(1)
        raise AssertionError("IG must not be called for facebook-only targets")

    monkeypatch.setattr(pub, "upload_media_container", record_ig)

    async def ok_cross(*a, **k):
        return [{
            "service": "facebook", "ok": True,
            "external_id": "fb_post_1", "permalink": "https://facebook.com/1",
        }]

    monkeypatch.setattr(crosspost_mod.CrosspostService, "publish_all", ok_cross)

    card = create_card(KanbanCardCreate(title="c"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id, caption="x", media_paths=["m.jpg"],
        publish_targets=["facebook"],
    ), db_path=temp_db)

    await execute_publish_pipeline(post, pub, "cap", "m.jpg", False, False, db_path=temp_db)

    refreshed = get_post(post.id, db_path=temp_db)
    assert ig_called == []
    assert refreshed.external_id == "fb_post_1"
    assert refreshed.publish_status == "published"
    assert refreshed.insights["published_platforms"] == ["facebook"]
    assert get_card(card.id, db_path=temp_db).status == "published"


@pytest.mark.asyncio
async def test_pipeline_threads_only_success_without_media(temp_db, monkeypatch):
    import services.crosspost as crosspost_mod
    from services.scheduler import execute_publish_pipeline
    from core.db import update_post
    from core.models import PostUpdate

    _stub_scheduler_sidefx(monkeypatch)
    pub = MetaPublisher()
    ig_called = []
    captured = {}

    async def record_ig(*a, **k):
        ig_called.append(1)
        raise AssertionError("IG must not be called for threads-only targets")

    async def ok_cross(*args, **kwargs):
        captured["media"] = args[1] if len(args) > 1 else None
        captured["threads_text"] = kwargs.get("threads_text")
        captured["targets"] = kwargs.get("targets")
        return [{
            "service": "threads", "ok": True,
            "external_id": "threads_post_1", "permalink": "https://threads.net/t/1",
        }]

    monkeypatch.setattr(pub, "upload_media_container", record_ig)
    monkeypatch.setattr(crosspost_mod.CrosspostService, "publish_all", ok_cross)

    card = create_card(KanbanCardCreate(title="threads-only"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id,
        publish_targets=["threads"],
        media_paths=[],
    ), db_path=temp_db)
    post = update_post(post.id, PostUpdate(threads_caption="Tekst tylko na Threads"), db_path=temp_db) or post

    await execute_publish_pipeline(post, pub, "Fallback IG caption", "", False, False, db_path=temp_db)

    refreshed = get_post(post.id, db_path=temp_db)
    assert ig_called == []
    assert captured["media"] == []
    assert captured["threads_text"] == "Tekst tylko na Threads"
    assert captured["targets"] == ["threads"]
    assert refreshed.external_id == "threads_post_1"
    assert refreshed.publish_status == "published"
    assert refreshed.insights["published_platforms"] == ["threads"]
    assert get_card(card.id, db_path=temp_db).status == "published"


@pytest.mark.asyncio
async def test_pipeline_raises_when_everything_fails(temp_db, monkeypatch):
    import services.crosspost as crosspost_mod
    from services.scheduler import execute_publish_pipeline

    _stub_scheduler_sidefx(monkeypatch)
    pub = MetaPublisher()

    async def fail_cross(*a, **k):
        return [{"service": "facebook", "ok": False, "error": "not configured"}]

    monkeypatch.setattr(crosspost_mod.CrosspostService, "publish_all", fail_cross)

    card = create_card(KanbanCardCreate(title="c"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id, caption="x", media_paths=["m.jpg"],
        publish_targets=["facebook"],
    ), db_path=temp_db)

    with pytest.raises(RuntimeError, match="nie przyjęła publikacji"):
        await execute_publish_pipeline(post, pub, "cap", "m.jpg", False, False, db_path=temp_db)

    refreshed = get_post(post.id, db_path=temp_db)
    assert refreshed.external_id is None
    assert get_card(card.id, db_path=temp_db).status != "published"


@pytest.mark.asyncio
async def test_scheduler_defers_and_keeps_armed_on_rate_limit(temp_db, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from core.db import update_post
    from core.models import PostUpdate
    from services.scheduler import PublishScheduler

    _stub_scheduler_sidefx(monkeypatch)
    monkeypatch.setenv("META_PUBLISH_DAILY_LIMIT", "1")
    card = create_card(KanbanCardCreate(title="c"), db_path=temp_db)
    done = create_post(PostCreate(kanban_card_id=card.id), db_path=temp_db)
    update_post_publish_result(done.id, "m1", "u", db_path=temp_db)

    post = create_post(
        PostCreate(kanban_card_id=card.id, caption="x", media_paths=["m.jpg"]),
        db_path=temp_db,
    )
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    update_post(
        post.id,
        PostUpdate(is_approved=True, scheduled_for=past),
        db_path=temp_db,
    )

    sched = PublishScheduler(MetaPublisher(), db_path=temp_db)
    await sched.tick()

    refreshed = get_post(post.id, db_path=temp_db)
    assert refreshed.external_id is None
    assert refreshed.scheduled_for is not None  # still armed for next window
    assert "limit" in (refreshed.publish_error or "").lower()
    assert refreshed.publish_status in (None, "failed")

# ============================================================
# PR-6: token debug, aspect 1:1
# ============================================================

@pytest.mark.asyncio
async def test_meta_token_debug_parses_expiry(monkeypatch):
    pub = MetaPublisher()
    monkeypatch.setattr(pub, "access_token", "tok")
    monkeypatch.setattr(pub, "ig_user_id", "123")

    async def fake_graph(method, path, params=None, data=None):
        assert path == "debug_token"
        return {"data": {"is_valid": True, "expires_at": 1893456000}}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    dbg = await pub.get_token_debug()
    assert dbg["is_valid"] is True
    assert dbg["expires_at"].startswith("2030")


@pytest.mark.asyncio
async def test_meta_token_debug_merges_scopes_and_granular(monkeypatch):
    pub = MetaPublisher()
    monkeypatch.setattr(pub, "access_token", "tok")
    monkeypatch.setattr(pub, "ig_user_id", "123")

    async def fake_graph(method, path, params=None, data=None):
        return {"data": {
            "is_valid": True,
            "type": "USER",
            "app_id": 12345,
            "expires_at": 0,
            "data_access_expires_at": 0,
            "scopes": ["instagram_basic", "instagram_content_publish"],
            "granular_scopes": [
                {"scope": "instagram_manage_comments, instagram_manage_insights"},
                {"scope": "instagram_basic"},
                "not-a-dict",
            ],
        }}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    dbg = await pub.get_token_debug()
    assert dbg["token_type"] == "USER"
    assert dbg["app_id"] == "12345"
    assert dbg["scopes"] == sorted(REQUIRED_UNIFIED_SCOPES)
    assert dbg["expires_at"] is None
    assert dbg["data_access_expires_at"] is None


@pytest.mark.asyncio
async def test_meta_token_debug_missing_expiry_fields_are_none(monkeypatch):
    pub = MetaPublisher()
    monkeypatch.setattr(pub, "access_token", "tok")
    monkeypatch.setattr(pub, "ig_user_id", "123")

    async def fake_graph(method, path, params=None, data=None):
        return {"data": {"is_valid": True, "scopes": []}}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    dbg = await pub.get_token_debug()
    assert dbg["expires_at"] is None
    assert dbg["data_access_expires_at"] is None


@pytest.mark.asyncio
async def test_meta_token_debug_graceful_when_unsupported(monkeypatch):
    pub = MetaPublisher()
    monkeypatch.setattr(pub, "access_token", "tok")
    monkeypatch.setattr(pub, "ig_user_id", "123")

    async def boom(method, path, params=None, data=None):
        raise MetaPublisherError("unsupported")

    monkeypatch.setattr(pub, "_graph_request", boom)
    assert await pub.get_token_debug() == {}


def test_parse_aspect_1_1_and_fallback():
    assert main._parse_aspect("1:1") == (1, 1)
    assert main._parse_aspect("4:5") == (4, 5)
    assert main._parse_aspect("9:16") == (9, 16)
    assert main._parse_aspect("bogus") == (4, 5)


def test_renderer_1_1_square(tmp_path):
    from core.renderer import Composer4K
    from core.models import BoardGame

    game = BoardGame(id="1", name="Test Game", rating_avg=8.2, weight=2.1)
    img = Composer4K().render_spotlight(game=game, aspect_ratio=(1, 1))
    assert img.size == (1080, 1080)
    img_hr = Composer4K().render_spotlight(game=game, aspect_ratio=(1, 1), high_res=True)
    assert img_hr.size == (2160, 2160)

# ============================================================
# PR-7: self-hosted resilience (alerter, carousel polling, MISSED
# grace, ingest downscale, BGG thing feeds, token refresh)
# ============================================================

def test_alerter_payload_routing():
    from services.alerter import _payload_for

    assert _payload_for("https://discord.com/api/webhooks/1/x", "hi") == {"content": "hi"}
    tg = _payload_for("https://api.telegram.org/bot123/sendMessage", "hi")
    assert tg["text"] == "hi" and "chat_id" in tg
    assert _payload_for("https://hooks.slack.com/x", "hi") == {"text": "hi"}


@pytest.mark.asyncio
async def test_alerter_send_alert_no_url_and_post(monkeypatch):
    import services.alerter as alerter

    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
    assert await alerter.send_alert("x") is False

    posts = []

    class _Resp:
        status = 204
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class _Sess:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def post(self, url, json=None):
            posts.append((url, json))
            return _Resp()

    monkeypatch.setattr(alerter.aiohttp, "ClientSession", _Sess)
    ok = await alerter.send_alert("boom", webhook_url="https://discord.com/api/webhooks/1/x")
    assert ok is True
    assert posts == [("https://discord.com/api/webhooks/1/x", {"content": "boom"})]


@pytest.mark.asyncio
async def test_carousel_waits_for_children_before_parent(monkeypatch):
    pub = MetaPublisher()
    monkeypatch.setattr(pub, "access_token", "t")
    monkeypatch.setattr(pub, "ig_user_id", "ig")
    calls = []
    child_n = [0]

    async def fake_graph(method, path, params=None, data=None):
        calls.append((method, str(path), dict(data or {})))
        if method == "POST":
            child_n[0] += 1
            return {"id": f"c{child_n[0]}"}
        return {"status_code": "FINISHED"}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    res = await pub.upload_media_container(
        "https://x/a.jpg,https://x/b.jpg", "cap", is_carousel=True
    )
    assert res.container_id == "c3"

    parent_idx = next(
        i for i, c in enumerate(calls)
        if c[0] == "POST" and c[2].get("media_type") == "CAROUSEL"
    )
    gets = [i for i, c in enumerate(calls) if c[0] == "GET" and c[1] in ("c1", "c2")]
    assert len(gets) == 2
    assert all(i < parent_idx for i in gets)


@pytest.mark.asyncio
async def test_scheduler_missed_grace_disarms_and_alerts(temp_db, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from core.db import update_post
    from core.models import PostUpdate
    from services.scheduler import PublishScheduler
    import services.scheduler as sched_mod

    monkeypatch.setenv("MISSED_GRACE_H", "6")
    alerts = []

    async def fake_alert(text):
        alerts.append(text)

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(sched_mod, "send_alert", fake_alert)
    monkeypatch.setattr(PublishScheduler, "_daily_token_check", _noop)

    card = create_card(KanbanCardCreate(title="missed"), db_path=temp_db)
    post = create_post(
        PostCreate(kanban_card_id=card.id, caption="x", media_paths=["m.jpg"]),
        db_path=temp_db,
    )
    old = (datetime.now(timezone.utc) - timedelta(hours=10)).isoformat()
    update_post(post.id, PostUpdate(is_approved=True, scheduled_for=old), db_path=temp_db)

    sched = PublishScheduler(MetaPublisher(), db_path=temp_db)
    published = await sched.tick()
    assert published == []

    refreshed = get_post(post.id, db_path=temp_db)
    assert refreshed.external_id is None
    assert refreshed.scheduled_for is None  # disarmed — human decides
    assert "pominięty" in (refreshed.publish_error or "").lower()
    assert any("pominięty" in a.lower() for a in alerts)


@pytest.mark.asyncio
async def test_scheduler_publishes_within_grace(temp_db, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from core.db import update_post
    from core.models import PostUpdate
    from services.scheduler import PublishScheduler

    _stub_scheduler_sidefx(monkeypatch)
    monkeypatch.setenv("MISSED_GRACE_H", "6")

    card = create_card(KanbanCardCreate(title="within grace"), db_path=temp_db)
    post = create_post(
        PostCreate(kanban_card_id=card.id, caption="x", media_paths=["m.jpg"]),
        db_path=temp_db,
    )
    past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    update_post(post.id, PostUpdate(is_approved=True, scheduled_for=past), db_path=temp_db)

    sched = PublishScheduler(MetaPublisher(), db_path=temp_db)

    async def fake_publish(p):
        update_post_publish_result(p.id, "m9", "u", db_path=temp_db)

    monkeypatch.setattr(sched, "_publish_one", fake_publish)
    published = await sched.tick()
    assert published == [post.id]


def test_downscale_on_ingest_bounds_pixels(tmp_path):
    from PIL import Image
    import main as m

    big = tmp_path / "big.jpg"
    Image.new("RGB", (4000, 3000), (120, 80, 40)).save(big, format="JPEG")
    m._downscale_on_ingest(big, max_dim=3000)
    with Image.open(big) as img:
        assert max(img.size) <= 3000

    small = tmp_path / "small.jpg"
    Image.new("RGB", (800, 600), (1, 2, 3)).save(small, format="JPEG")
    before = small.read_bytes()
    m._downscale_on_ingest(small, max_dim=3000)
    assert small.read_bytes() == before  # untouched


@pytest.mark.asyncio
async def test_bgg_thing_feed_direct_attribution():
    """BGG /rss/thing/<id> entries get the game via feed_games, not title match."""
    from services.rss_radar import PublisherNewsRadar

    xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Nemesis | BoardGameGeek</title>
    <item><title>New session report posted</title>
    <link>https://boardgamegeek.com/thread/999</link><guid>t999</guid></item>
    </channel></rss>"""

    radar = PublisherNewsRadar(trigger_type="community_activity")
    feed = "https://boardgamegeek.com/rss/thing/167791"

    async def fake_fetch(session, url):
        return xml

    radar._fetch_feed = fake_fetch
    ideas = await radar.fetch_news(
        feeds=[feed], feed_games={feed: ("167791", "Nemesis")}
    )
    assert len(ideas) == 1
    assert ideas[0].trigger_type == "community_activity"
    assert ideas[0].game_id == "167791"


# ============================================================
# Expansion flagging (subtype + heuristic) & radar filtering
# ============================================================

def test_bgg_collection_xml_flags_expansion():
    from services.bgg import BGGClient

    xml = """<?xml version="1.0"?>
    <items totalitems="2">
      <item objecttype="thing" objectid="381248" subtype="boardgame">
        <name>Nemesis: Retaliation</name><yearpublished>2024</yearpublished>
      </item>
      <item objecttype="thing" objectid="411053" subtype="boardgameexpansion">
        <name>Nemesis: Retaliation – Stretch Goals</name><yearpublished>2024</yearpublished>
      </item>
    </items>"""
    client = BGGClient(username="x")
    games = {g.id: g for g in client._parse_collection_xml(xml)}
    assert games["381248"].is_expansion is False
    assert games["411053"].is_expansion is True


def test_csv_parser_flags_expansions_by_family():
    from core.bgg_csv_parser import parse_bgg_csv

    csv_text = (
        "objectid,objectname,rating\n"
        "1,Destinies,8\n"
        "2,Destinies: Cechy postaci,7\n"
        "3,Nemesis: Retaliation,8\n"  # standalone — no shorter 'Nemesis' on shelf
        "4,Sniper Elite: Gra Planszowa,7\n"
        "5,Sniper Elite: Orle Gniazdo,7\n"
    )
    games = {g.id: g for g in parse_bgg_csv(csv_text)}
    assert games["1"].is_expansion is False
    assert games["2"].is_expansion is True
    assert games["3"].is_expansion is False
    assert games["4"].is_expansion is False  # 'Gra Planszowa' suffix = base game
    assert games["5"].is_expansion is True   # shorter family member exists


def test_board_game_is_expansion_persists(temp_db):
    from core.db import get_board_game, upsert_board_game
    from core.models import BoardGame

    upsert_board_game(BoardGame(id="e1", name="Dodatek", is_expansion=True), db_path=temp_db)
    upsert_board_game(BoardGame(id="b1", name="Baza"), db_path=temp_db)
    assert get_board_game("e1", db_path=temp_db).is_expansion is True
    assert get_board_game("b1", db_path=temp_db).is_expansion is False


@pytest.mark.asyncio
async def test_radar_skips_expansions():
    radar = ProactiveRadar()
    shelf = [
        ShelfGameSummary(id="1", name="Destinies", rating_avg=8.2, last_posted_at=None),
        ShelfGameSummary(id="2", name="Destinies: Cechy postaci", rating_avg=8.2,
                         last_posted_at=None, is_expansion=True),
    ]
    suggestions = await radar.scan_neglected_shelf_gems(shelf, min_rating=7.5)
    assert {s.game_id for s in suggestions} == {"1"}

    report = await radar.generate_weekly_pipeline_proposals(shelf, [], proposals_count=5)
    assert "2" not in {i.game_id for i in report.suggested_ideas}


@pytest.mark.asyncio
async def test_rss_skips_reply_and_re_titles_on_bgg_feeds():
    """Reply:/Re: filtering applies to BGG thing feeds (feed_games) only."""
    from services.rss_radar import PublisherNewsRadar

    xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Feed</title>
    <item><title>Reply: Nemesis:: General:: Re: Storage</title>
    <link>l1</link><guid>g1</guid></item>
    <item><title>Re: Component quality question</title>
    <link>l2</link><guid>g2</guid></item>
    <item><title>New solo variant announced</title>
    <link>l3</link><guid>g3</guid></item>
    <item><title>More: expansions ranked</title>
    <link>l4</link><guid>g4</guid></item>
    </channel></rss>"""

    feed = "https://boardgamegeek.com/rss/thing/167791"
    radar = PublisherNewsRadar(feeds=[feed], trigger_type="community_activity")

    async def fake_fetch(session, url):
        return xml

    radar._fetch_feed = fake_fetch
    ideas = await radar.fetch_news(
        feeds=[feed], feed_games={feed: ("167791", "Nemesis")}
    )
    titles = [i.suggested_title for i in ideas]
    assert len(ideas) == 2
    assert not any("Reply:" in t or ":: Re:" in t for t in titles)
    assert any("More: expansions ranked" in t for t in titles)  # 're:' inside text survives


@pytest.mark.asyncio
async def test_rss_publisher_feed_keeps_re_titles():
    """A publisher blog post legitimately titled 'Re: ...' must NOT be filtered."""
    from services.rss_radar import PublisherNewsRadar

    xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Blog</title>
    <item><title>Re:Zero — nowa gra karciana zapowiedziana</title>
    <link>l1</link><guid>g1</guid></item>
    </channel></rss>"""

    radar = PublisherNewsRadar(feeds=["https://blog.example/feed"])

    async def fake_fetch(session, url):
        return xml

    radar._fetch_feed = fake_fetch
    ideas = await radar.fetch_news()
    assert len(ideas) == 1
    assert "Re:Zero" in ideas[0].suggested_title


@pytest.mark.asyncio
async def test_rss_longest_name_first_matching():
    from services.rss_radar import PublisherNewsRadar

    xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Feed</title>
    <item><title>Nemesis: Retaliation campaign recap</title>
    <link>l1</link><guid>g1</guid></item>
    </channel></rss>"""

    radar = PublisherNewsRadar(feeds=["https://example.com/f"])

    async def fake_fetch(session, url):
        return xml

    radar._fetch_feed = fake_fetch
    # Shelf order puts the SHORT name first — the bug this fixes.
    ideas = await radar.fetch_news(known_games=[
        ("100", "Nemesis"),
        ("381248", "Nemesis: Retaliation"),
    ])
    assert len(ideas) == 1
    assert ideas[0].game_id == "381248"


def test_shelf_csv_watcher_resyncs_on_change(temp_db, tmp_path):
    from services.shelf_sync import ShelfCsvWatcher, sync_collection_csv
    from core.db import get_board_game

    csv_path = tmp_path / "collection.csv"
    csv_path.write_text("objectid,objectname\n1,Destinies\n", encoding="utf-8")
    assert sync_collection_csv(csv_path, temp_db) == 1
    assert get_board_game("1", db_path=temp_db).name == "Destinies"

    watcher = ShelfCsvWatcher(csv_path=csv_path, db_path=temp_db)
    assert watcher.check() == 1          # first check: file exists -> sync
    assert watcher.check() == 0          # unchanged -> no-op
    csv_path.write_text(
        "objectid,objectname\n1,Destinies\n2,Destinies: Morze Piasku\n",
        encoding="utf-8",
    )
    import os as _os
    _os.utime(csv_path, (0, 2**31 - 1))  # force a different mtime
    assert watcher.check() == 2
    assert get_board_game("2", db_path=temp_db).is_expansion is True

    assert sync_collection_csv(tmp_path / "missing.csv", temp_db) == 0


# ============================================================
# LLM artifact sanitizer / publisher editing / published-card lock
# ============================================================

def test_sanitize_llm_artifacts_dashes_quotes_markdown():
    from core.copy_engine import sanitize_llm_artifacts

    src = 'Partia — dramat **do końca**! "Genialne" -- i ‘ostre’\n\n\n\n## Koniec  '
    out, applied = sanitize_llm_artifacts(src)
    assert "—" not in out and "--" not in out and "–" not in out
    assert "**" not in out and "##" not in out
    assert "“" not in out and "”" not in out and "‘" not in out
    assert " - " in out and '"' in out and "'" in out
    assert "\n\n\n" not in out
    assert set(applied) == {"markdown", "dashes", "quotes", "whitespace"}


def test_sanitize_llm_artifacts_clean_text_unchanged():
    from core.copy_engine import sanitize_llm_artifacts

    src = "Królowa pokonana w ostatniej turze - granat zdecydował."
    out, applied = sanitize_llm_artifacts(src)
    assert out == src
    assert applied == []


def test_update_publisher_edits_handle_and_verified(temp_db):
    from core.db import list_publishers, update_publisher, upsert_publisher_map
    from core.models import PublisherMapCreate, PublisherMapUpdate

    pub = upsert_publisher_map(
        PublisherMapCreate(bgg_publisher_name="Chip Theory Games",
                           ig_handle="@wrong", is_verified=False),
        db_path=temp_db,
    )
    fixed = update_publisher(
        pub.id,
        PublisherMapUpdate(ig_handle="@chiptheorygames", is_verified=True),
        db_path=temp_db,
    )
    assert fixed.ig_handle == "@chiptheorygames"
    assert fixed.is_verified is True
    assert fixed.bgg_publisher_name == "Chip Theory Games"

    renamed = update_publisher(
        pub.id, PublisherMapUpdate(bgg_publisher_name="CTG"), db_path=temp_db
    )
    assert renamed.bgg_publisher_name == "CTG"
    assert len([p for p in list_publishers(db_path=temp_db) if p.id == pub.id]) == 1


@pytest.mark.asyncio
async def test_move_gate_blocks_published_card(temp_db):
    from main import _move_gate_issues
    from core.db import move_card as db_move_card

    card = create_card(KanbanCardCreate(title="pub"), db_path=temp_db)
    db_move_card(card.id, "published", 0, db_path=temp_db)
    card = get_card(card.id, db_path=temp_db)
    post = create_post(
        PostCreate(kanban_card_id=card.id, is_approved=True), db_path=temp_db
    )

    assert _move_gate_issues(card, post, "ideas")
    assert _move_gate_issues(card, post, "studio")
    assert _move_gate_issues(card, post, "published") == []  # reorder within column OK


# ============================================================
# Plan 009: first comment after publish
# ============================================================

class _CommentPublisher(MetaPublisher):
    def __init__(self, comment_error=None):
        super().__init__(access_token="t", ig_user_id="ig")
        self.comment_error = comment_error
        self.comments = []

    async def upload_media_container(self, media, caption, is_carousel=False, media_type=None):
        from contracts.meta_publisher import MediaUploadResult
        return MediaUploadResult(media_id="cnt_1", container_id="cnt_1")

    async def publish_post(self, container_id, is_approved, scheduled_publish_time=None, is_video=False):
        from contracts.meta_publisher import PublishResult
        return PublishResult(
            external_id="media_9",
            permalink="https://instagram.com/p/zzz",
            published_at="2026-09-20T12:00:00+00:00",
        )

    async def add_comment(self, media_id, message):
        if self.comment_error:
            raise self.comment_error
        self.comments.append((media_id, message))
        return "cid_1"


@pytest.mark.asyncio
async def test_add_comment_payload():
    pub = MetaPublisher(access_token="tok", ig_user_id="ig1", session=None)
    calls = []

    async def fake_request(method, path, params=None, data=None):
        calls.append((method, path, data))
        return {"id": "c1"}

    pub._graph_request = fake_request  # type: ignore
    cid = await pub.add_comment("media_9", "Hello comment")
    assert cid == "c1"
    assert calls == [("POST", "media_9/comments", {"message": "Hello comment"})]


@pytest.mark.asyncio
async def test_add_comment_error():
    pub = MetaPublisher(access_token="tok", ig_user_id="ig1", session=None)

    async def boom(method, path, params=None, data=None):
        raise MetaPublisherError("missing scope")

    pub._graph_request = boom  # type: ignore
    with pytest.raises(MetaPublisherError):
        await pub.add_comment("media_9", "hi")


@pytest.mark.asyncio
async def test_pipeline_posts_first_comment(temp_db):
    from services.scheduler import execute_publish_pipeline
    from core.db import update_post
    from core.models import PostUpdate

    card = create_card(KanbanCardCreate(title="FC ok"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id, caption="Cap", media_paths=["a.png"], is_approved=True,
    ), db_path=temp_db)
    post = update_post(post.id, PostUpdate(first_comment="Link in comment!"), db_path=temp_db)

    pub = _CommentPublisher()
    await execute_publish_pipeline(post, pub, "Cap", "a.png", False, False, db_path=temp_db)

    assert pub.comments == [("media_9", "Link in comment!")]
    refreshed = get_post(post.id, db_path=temp_db)
    assert refreshed.insights["first_comment"] == {"status": "posted", "comment_id": "cid_1"}
    assert "instagram" in refreshed.insights["published_platforms"]
    assert refreshed.publish_status == "published"


@pytest.mark.asyncio
async def test_pipeline_comment_failure_nonfatal(temp_db):
    from services.scheduler import execute_publish_pipeline
    from core.db import update_post
    from core.models import PostUpdate

    card = create_card(KanbanCardCreate(title="FC fail"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id, caption="Cap", media_paths=["a.png"], is_approved=True,
    ), db_path=temp_db)
    post = update_post(post.id, PostUpdate(first_comment="Link in comment!"), db_path=temp_db)

    pub = _CommentPublisher(comment_error=MetaPublisherError("missing scope"))
    await execute_publish_pipeline(post, pub, "Cap", "a.png", False, False, db_path=temp_db)

    refreshed = get_post(post.id, db_path=temp_db)
    assert refreshed.publish_status == "published"
    assert refreshed.external_id == "media_9"
    assert refreshed.insights["first_comment"]["status"] == "unsupported_scope"
    assert refreshed.insights["first_comment"]["disabled"] is True
    assert "missing scope" in refreshed.insights["first_comment"]["detail"]
    assert "instagram" in refreshed.insights["published_platforms"]


@pytest.mark.asyncio
async def test_pipeline_no_first_comment(temp_db):
    from services.scheduler import execute_publish_pipeline

    card = create_card(KanbanCardCreate(title="FC none"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id, caption="Cap", media_paths=["a.png"], is_approved=True,
    ), db_path=temp_db)

    pub = _CommentPublisher()
    await execute_publish_pipeline(post, pub, "Cap", "a.png", False, False, db_path=temp_db)

    assert pub.comments == []
    refreshed = get_post(post.id, db_path=temp_db)
    assert "first_comment" not in refreshed.insights
    assert refreshed.publish_status == "published"


# ============================================================
# Plan 016: First-comment error taxonomy + unconfirmed read-back
# ============================================================

def test_classify_comment_error():
    from services.scheduler import _classify_comment_error

    assert _classify_comment_error(MetaPublisherError("rate limit", code=613)) == "rate_limited"
    assert _classify_comment_error(MetaPublisherError("missing permissions", code=10)) == "unsupported_scope"
    assert _classify_comment_error(MetaPublisherError("missing scope")) == "unsupported_scope"
    assert _classify_comment_error(TimeoutError("timed out")) == "unconfirmed"
    assert _classify_comment_error(MetaPublisherError("net err", is_network=True)) == "unconfirmed"
    assert _classify_comment_error(MetaPublisherError("Meta Graph API 400: bad body")) == "rejected"


@pytest.mark.asyncio
async def test_pipeline_unconfirmed_resolves_via_readback(temp_db):
    from services.scheduler import execute_publish_pipeline
    from core.db import update_post
    from core.models import PostUpdate

    card = create_card(KanbanCardCreate(title="FC readback ok"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id, caption="Cap", media_paths=["a.png"], is_approved=True,
    ), db_path=temp_db)
    post = update_post(post.id, PostUpdate(first_comment="Dodatkowy komentarz!"), db_path=temp_db)

    class _ReadbackPub(_CommentPublisher):
        async def get_comments(self, media_id: str, limit: int = 50):
            return [{"id": "cid_recovered", "text": "Dodatkowy komentarz!"}]

    pub = _ReadbackPub(comment_error=TimeoutError("read timed out"))
    await execute_publish_pipeline(post, pub, "Cap", "a.png", False, False, db_path=temp_db)

    refreshed = get_post(post.id, db_path=temp_db)
    assert refreshed.insights["first_comment"]["status"] == "posted"
    assert refreshed.insights["first_comment"]["comment_id"] == "cid_recovered"
    assert refreshed.insights["first_comment"]["checked_back"] is True


@pytest.mark.asyncio
async def test_pipeline_unconfirmed_stays(temp_db):
    from services.scheduler import execute_publish_pipeline
    from core.db import update_post
    from core.models import PostUpdate

    card = create_card(KanbanCardCreate(title="FC unconfirmed"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id, caption="Cap", media_paths=["a.png"], is_approved=True,
    ), db_path=temp_db)
    post = update_post(post.id, PostUpdate(first_comment="Mój komentarz"), db_path=temp_db)

    class _OtherCommentsPub(_CommentPublisher):
        async def get_comments(self, media_id: str, limit: int = 50):
            return [{"id": "cid_other", "text": "Inny komentarz"}]

    pub = _OtherCommentsPub(comment_error=TimeoutError("read timed out"))
    await execute_publish_pipeline(post, pub, "Cap", "a.png", False, False, db_path=temp_db)

    refreshed = get_post(post.id, db_path=temp_db)
    assert refreshed.insights["first_comment"]["status"] == "unconfirmed"


@pytest.mark.asyncio
async def test_pipeline_scope_error_disables(temp_db):
    from services.scheduler import execute_publish_pipeline
    from core.db import update_post
    from core.models import PostUpdate

    c1 = create_card(KanbanCardCreate(title="FC scope 1"), db_path=temp_db)
    p1 = create_post(PostCreate(
        kanban_card_id=c1.id, caption="Cap1", media_paths=["a.png"], is_approved=True,
    ), db_path=temp_db)
    p1 = update_post(p1.id, PostUpdate(first_comment="Komentarz 1"), db_path=temp_db)

    pub1 = _CommentPublisher(comment_error=MetaPublisherError("permissions error", code=10))
    await execute_publish_pipeline(p1, pub1, "Cap1", "a.png", False, False, db_path=temp_db)
    r1 = get_post(p1.id, db_path=temp_db)
    assert r1.insights["first_comment"]["status"] == "unsupported_scope"
    assert r1.insights["first_comment"]["disabled"] is True

    # Second post must short-circuit to disabled without calling add_comment
    c2 = create_card(KanbanCardCreate(title="FC scope 2"), db_path=temp_db)
    p2 = create_post(PostCreate(
        kanban_card_id=c2.id, caption="Cap2", media_paths=["a.png"], is_approved=True,
    ), db_path=temp_db)
    p2 = update_post(p2.id, PostUpdate(first_comment="Komentarz 2"), db_path=temp_db)

    pub2 = _CommentPublisher()
    await execute_publish_pipeline(p2, pub2, "Cap2", "a.png", False, False, db_path=temp_db)
    assert pub2.comments == []
    r2 = get_post(p2.id, db_path=temp_db)
    assert r2.insights["first_comment"] == {"status": "disabled"}


@pytest.mark.asyncio
async def test_pipeline_rate_limited(temp_db):
    from services.scheduler import execute_publish_pipeline
    from core.db import update_post
    from core.models import PostUpdate

    card = create_card(KanbanCardCreate(title="FC rate"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id, caption="Cap", media_paths=["a.png"], is_approved=True,
    ), db_path=temp_db)
    post = update_post(post.id, PostUpdate(first_comment="Komentarz"), db_path=temp_db)

    pub = _CommentPublisher(comment_error=MetaPublisherError("rate limit hit", code=613))
    await execute_publish_pipeline(post, pub, "Cap", "a.png", False, False, db_path=temp_db)

    refreshed = get_post(post.id, db_path=temp_db)
    assert refreshed.insights["first_comment"]["status"] == "rate_limited"


@pytest.mark.asyncio
async def test_rejected_alerts(temp_db, monkeypatch):
    from services.scheduler import execute_publish_pipeline
    from core.db import update_post
    from core.models import PostUpdate

    alerts = []

    async def fake_alert(msg: str):
        alerts.append(msg)

    monkeypatch.setattr("services.scheduler.send_alert", fake_alert)

    c1 = create_card(KanbanCardCreate(title="FC rejected"), db_path=temp_db)
    p1 = create_post(PostCreate(
        kanban_card_id=c1.id, caption="Cap", media_paths=["a.png"], is_approved=True,
    ), db_path=temp_db)
    p1 = update_post(p1.id, PostUpdate(first_comment="Zły tekst"), db_path=temp_db)
    pub1 = _CommentPublisher(comment_error=MetaPublisherError("Meta Graph API 400: bad body"))
    await execute_publish_pipeline(p1, pub1, "Cap", "a.png", False, False, db_path=temp_db)
    assert len(alerts) == 1

    c2 = create_card(KanbanCardCreate(title="FC unconfirmed no alert"), db_path=temp_db)
    p2 = create_post(PostCreate(
        kanban_card_id=c2.id, caption="Cap", media_paths=["a.png"], is_approved=True,
    ), db_path=temp_db)
    p2 = update_post(p2.id, PostUpdate(first_comment="Timeout tekst"), db_path=temp_db)

    class _EmptyReadback(_CommentPublisher):
        async def get_comments(self, media_id: str, limit: int = 50):
            return []

    pub2 = _EmptyReadback(comment_error=TimeoutError("timed out"))
    await execute_publish_pipeline(p2, pub2, "Cap", "a.png", False, False, db_path=temp_db)
    assert len(alerts) == 1


# ============================================================
# Plan 040: hashtag-free Threads contract (server-side)
# ============================================================

def _threads_compose_kwargs():
    return dict(
        notes="Porownuje dwa ciezkie euro w wariancie solo.",
        chosen_hook="Brass czy Mars?",
        game=BoardGameContext(id="224517", name="Brass: Birmingham"),
    )


@pytest.mark.asyncio
async def test_threads_trailing_hashtags_stripped(monkeypatch):
    writer = LLMCopywriter()
    calls = {"n": 0}

    async def fake_json(self, system_prompt, user_prompt):
        calls["n"] += 1
        return {
            "caption": "Brass bije Marsa w trybie solo.",
            "hashtags": ["#botangrasam"],
            "threads_text": "Krotka partia wieczorem. #botangrasam #gryplanszowe",
        }

    monkeypatch.setattr(LLMCopywriter, "_llm_json_call", fake_json)
    res = await writer.compose_caption(**_threads_compose_kwargs())
    assert "#" not in res.threads_text
    assert res.threads_text.strip()
    assert len(res.threads_text) <= 500
    assert calls["n"] == 1  # no hidden second LLM call for validation


@pytest.mark.asyncio
async def test_threads_inline_hashtag_stripped(monkeypatch):
    writer = LLMCopywriter()

    async def fake_json(self, system_prompt, user_prompt):
        return {
            "caption": "Brass bije Marsa w trybie solo.",
            "hashtags": ["#botangrasam"],
            "threads_text": "Partia #nemesis byla napieta",
        }

    monkeypatch.setattr(LLMCopywriter, "_llm_json_call", fake_json)
    res = await writer.compose_caption(**_threads_compose_kwargs())
    assert "#" not in res.threads_text
    assert "  " not in res.threads_text
    assert "Partia" in res.threads_text


@pytest.mark.asyncio
async def test_threads_all_hashtag_candidate_falls_back(monkeypatch):
    writer = LLMCopywriter()

    async def fake_json(self, system_prompt, user_prompt):
        return {
            "caption": "Brass bije Marsa w trybie solo.",
            "hashtags": ["#botangrasam"],
            "threads_text": "#solo #planszowki #botangrasam",
        }

    monkeypatch.setattr(LLMCopywriter, "_llm_json_call", fake_json)
    res = await writer.compose_caption(**_threads_compose_kwargs())
    assert res.threads_text.strip()
    assert "#" not in res.threads_text


@pytest.mark.asyncio
async def test_threads_fallback_path_defensive_strip(monkeypatch):
    writer = LLMCopywriter()

    async def fake_json(self, system_prompt, user_prompt):
        raise RuntimeError("LLM down")

    monkeypatch.setattr(LLMCopywriter, "_llm_json_call", fake_json)
    monkeypatch.setattr(
        LLMCopywriter,
        "_threads_fallback",
        classmethod(lambda cls, caption: "Tekst z #tokenem w srodku"),
    )
    res = await writer.compose_caption(**_threads_compose_kwargs())
    assert "#" not in res.threads_text
    assert res.threads_text.strip()

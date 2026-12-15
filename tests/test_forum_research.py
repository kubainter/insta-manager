import asyncio
import json
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from fastapi.testclient import TestClient

from contracts.bgg_forum_scraper import ForumThread
from services.bgg_forum_impl import (
    BGGForumScraper,
    is_noise_thread,
    classify_thread,
)
from services.forum_researcher import ForumResearcher, BotexResearcher
from services.llm_copywriter_impl import LLMCopywriter
from contracts.llm_copywriter import BoardGameContext
import main


def test_is_noise_thread():
    # Microbadges
    assert is_noise_thread("Nemesis Microbadge request") is True
    assert is_noise_thread("New avatar and geekbadge released") is True

    # Marketplace / trade
    assert is_noise_thread("WTS: Brass Birmingham English 1st Edition") is True
    assert is_noise_thread("WTB: Dune Imperium Deluxe upgrade pack") is True
    assert is_noise_thread("Spring Geekmarket Math Trade open now") is True
    assert is_noise_thread("Auction: Scythe Collector's Edition") is True

    # Bug reports
    assert is_noise_thread("Bug report: Mobile layout broken on Android") is True
    assert is_noise_thread("Site issue: Cannot upload images to gallery") is True
    assert is_noise_thread("BGG bug: Collections not updating") is True

    # Play-by-forum
    assert is_noise_thread("[PBF] Spirit Island - Turn 42") is True
    assert is_noise_thread("Play by forum: Gloomhaven Campaign #3") is True
    assert is_noise_thread("PBM Ark Nova casual match") is True

    # Genuine discussion threads — MUST NOT be flagged as noise
    assert is_noise_thread("Spirit Island solo strategy guide") is False
    assert is_noise_thread("Terraforming Mars vs Ark Nova: Which is deeper?") is False
    assert is_noise_thread("Publisher lawsuit controversy over stolen artwork") is False
    assert is_noise_thread("Is The White Castle unbalanced?") is False


def test_classify_thread():
    assert classify_thread("Publisher scam and stolen artwork controversy") == "DRAMA"
    assert classify_thread("Lawsuit filed against KS creator who vanished") == "DRAMA"
    assert classify_thread("Solo strategy for Spirit Island 6/6 adversaries") == "SOLO"
    assert classify_thread("Best 1-player experience in 2026", forum_name="1 Player Guild") == "SOLO"
    assert classify_thread("Terraforming Mars vs Ark Nova comparison") == "DEBATA"
    assert classify_thread("Thoughts on the new expansion balance") == "DEBATA"


@pytest.mark.asyncio
async def test_curate_threads_filtering_and_caching(monkeypatch):
    scraper = BGGForumScraper()

    # Mock raw threads from sources
    raw_hot = [
        ForumThread(
            thread_id="101",
            title="[PBF] Game 1",
            forum_name="General",
            author="UserA",
            reply_count=10,
            last_post_at="2026-09-20",
            url="https://bgg.com/thread/101",
        ),
        ForumThread(
            thread_id="102",
            title="Plagiarism scandal in popular campaign",
            forum_name="Crowdfunding",
            author="UserB",
            reply_count=45,
            last_post_at="2026-09-21",
            url="https://bgg.com/thread/102",
        ),
        ForumThread(
            thread_id="103",
            title="WTS: Ark Nova cheap",
            forum_name="Market",
            author="UserC",
            reply_count=2,
            last_post_at="2026-09-22",
            url="https://bgg.com/thread/103",
        ),
        ForumThread(
            thread_id="104",
            title="Ark Nova vs Terraforming Mars deep dive",
            forum_name="General",
            author="UserD",
            reply_count=20,
            last_post_at="2026-09-22",
            url="https://bgg.com/thread/104",
        ),
        ForumThread(
            thread_id="106",
            title="Rules question about Ark Nova setup",
            forum_name="General",
            author="UserF",
            reply_count=3,
            last_post_at="2026-09-22",
            url="https://bgg.com/thread/106",
        ),
        ForumThread(
            thread_id="107",
            title="Gloomhaven campaign impressions after 20 plays",
            forum_name="Gloomhaven (General)",
            author="UserG",
            reply_count=12,
            last_post_at="2026-09-23",
            url="https://bgg.com/thread/107",
        ),
        ForumThread(
            thread_id="108",
            title="How do I store all the tokens?",
            forum_name="General",
            author="UserH",
            reply_count=2,
            last_post_at="2026-09-23",
            url="https://bgg.com/thread/108",
        ),
    ]
    raw_solo = [
        ForumThread(
            thread_id="105",
            title="Nemesis solo mode win rate",
            forum_name="1 Player Guild",
            author="UserE",
            reply_count=15,
            last_post_at="2026-09-23",
            url="https://bgg.com/thread/105",
        ),
    ]

    async def mock_hot(limit=20):
        return raw_hot

    async def mock_solo(limit=15):
        return raw_solo

    monkeypatch.setattr(scraper, "fetch_hot_threads", mock_hot)
    monkeypatch.setattr(scraper, "fetch_solo_gaming_discussions", mock_solo)

    curated = await scraper.curate_threads(force_refresh=True)

    # Noise threads (101 - PBF, 103 - WTS, 106 - rules Q, 108 - how-do-I) are out
    thread_ids = [t.thread_id for t in curated]
    assert "101" not in thread_ids
    assert "103" not in thread_ids
    assert "106" not in thread_ids
    assert "108" not in thread_ids
    assert "102" in thread_ids
    assert "104" in thread_ids
    assert "105" in thread_ids
    assert "107" in thread_ids

    # Check categories
    by_id = {t.thread_id: t for t in curated}
    assert by_id["102"].category == "DRAMA"
    assert by_id["102"].is_drama is True
    assert by_id["104"].category == "DEBATA"
    assert by_id["105"].category == "SOLO"

    # Shelf matching: conftest seeds 'Gloomhaven' — thread 107 must be tagged
    assert by_id["107"].game_names_mentioned == ["Gloomhaven"]

    # Sorting: DRAMA first
    assert curated[0].thread_id == "102"

    # Second call should hit cache
    cached = await scraper.curate_threads(force_refresh=False)
    assert cached == curated


@pytest.mark.asyncio
async def test_forum_researcher_openrouter_direct(monkeypatch):
    monkeypatch.setenv("OPENROUTER_RESEARCH_API_KEY", "sk-or-v1-mock-key")
    monkeypatch.setenv("OPENROUTER_RESEARCH_MODEL", "google/gemini-2.0-flash-lite-preview-02-05:free")

    researcher = ForumResearcher()

    mock_resp_json = {
        "choices": [
            {
                "message": {
                    "content": '{\n  "starter_notes": "1. Gracze narzekają na balans frakcji.\\n2. Wydawca obiecuje erratę.",\n  "content_angle": "CRITICAL_PERSPECTIVE"\n}'
                }
            }
        ]
    }

    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.json = AsyncMock(return_value=mock_resp_json)

    session_mock = MagicMock()
    session_mock.post.return_value.__aenter__ = AsyncMock(return_value=mock_resp)
    session_mock.post.return_value.__aexit__ = AsyncMock()
    session_mock.closed = False

    monkeypatch.setattr(researcher, "_get_session", AsyncMock(return_value=session_mock))

    notes, angle = await researcher.synthesize_thread(
        title="Spory wokół balansu nowej frakcji",
        snippet="Gracze twierdzą, że frakcja czerwona wygrywa 90% gier.",
    )

    assert "Gracze narzekają na balans" in notes
    assert angle == "CRITICAL_PERSPECTIVE"

    # Verify alias works
    assert BotexResearcher is ForumResearcher


@pytest.mark.asyncio
async def test_forum_researcher_offline_fallback(monkeypatch):
    monkeypatch.delenv("OPENROUTER_RESEARCH_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("CUSTOM_MCP_ENABLED", raising=False)
    monkeypatch.delenv("BOTEX_ENABLED", raising=False)

    researcher = ForumResearcher()
    notes, angle = await researcher.synthesize_thread(
        title="Ark Nova vs Terraforming Mars",
        snippet="Which game offers more replayability?",
    )

    assert "Ark Nova vs Terraforming Mars" in notes
    assert angle == "VERSUS"


@pytest.mark.asyncio
async def test_llm_copywriter_custom_mcp_provider_mocked(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("AGY_ENABLED", raising=False)
    monkeypatch.setenv("CUSTOM_MCP_ENABLED", "1")
    monkeypatch.setenv("CUSTOM_MCP_SCRIPT", __file__)
    monkeypatch.setenv("CUSTOM_MCP_OUT_DIR", str(tmp_path))

    async def no_ollama(self):
        return False

    monkeypatch.setattr(LLMCopywriter, "_ollama_available", no_ollama)

    import re
    from pathlib import Path

    async def fake_mcp(command, args, tool_name, arguments, timeout_s, env=None):
        if tool_name == "check_health":
            return "[SUCCESS] Custom agent engine is fully ready"
        assert tool_name == "run_subagent"
        m = re.search(r'DOKŁADNIE do pliku "([^"]+)"', arguments["task"])
        Path(m.group(1)).write_text(
            '{"caption": "Wpis wygenerowany przez zewnętrzny harness MCP.", "hashtags": ["#planszowki", "#gry", "#boardgames"]}',
            encoding="utf-8",
        )
        return "[SUCCESS] Custom agent finished task"

    monkeypatch.setattr("services.llm_copywriter_impl.mcp_call_tool", fake_mcp)
    writer = LLMCopywriter()
    res = await writer.compose_caption(
        notes="Ciężka partia solo, automa wygrała dwoma punktami w ostatniej turze.",
        chosen_hook="Czy Nemesis to najlepszy survival?",
        game=BoardGameContext(id="244114", name="Nemesis"),
    )
    assert res.body == "Wpis wygenerowany przez zewnętrzny harness MCP."
    assert 3 <= len(res.hashtags) <= 5


def test_api_forum_endpoints_with_curation(monkeypatch):
    client = TestClient(main.app, headers={"X-Insta-Manager-Client": "local-ui"})

    # Seed mock curated cache
    sample_threads = [
        ForumThread(
            thread_id="201",
            title="DRAMA: Kickstarted game accused of AI art without disclosure",
            forum_name="Crowdfunding",
            author="DramaWatcher",
            reply_count=80,
            last_post_at="2026-09-22",
            url="https://bgg.com/thread/201",
            is_drama=True,
            category="DRAMA",
        ),
        ForumThread(
            thread_id="202",
            title="Spirit Island pure solo experience",
            forum_name="1 Player Guild",
            author="SoloFan",
            reply_count=25,
            last_post_at="2026-09-22",
            url="https://bgg.com/thread/202",
            is_drama=False,
            category="SOLO",
        ),
        ForumThread(
            thread_id="203",
            title="Dune Imperium vs Dune Uprising",
            forum_name="General Gaming",
            author="Strategist",
            reply_count=35,
            last_post_at="2026-09-22",
            url="https://bgg.com/thread/203",
            is_drama=False,
            category="DEBATA",
        ),
    ]

    async def mock_curate(force_refresh=False, limit_per_source=15):
        return sample_threads

    monkeypatch.setattr(main.bgg_forum_scraper, "curate_threads", mock_curate)

    # 1. Fetch all
    r = client.get("/api/forum/threads")
    assert r.status_code == 200
    data = r.json()
    assert len(data) == 3

    # 2. Filter by category=DRAMA
    r_drama = client.get("/api/forum/threads?category=DRAMA")
    assert r_drama.status_code == 200
    data_drama = r_drama.json()
    assert len(data_drama) == 1
    assert data_drama[0]["thread_id"] == "201"

    # 3. Filter by solo=1
    r_solo = client.get("/api/forum/threads?solo=1")
    assert r_solo.status_code == 200
    data_solo = r_solo.json()
    assert len(data_solo) == 1
    assert data_solo[0]["thread_id"] == "202"

    # 4. Synthesize thread endpoint
    async def mock_synthesize(title, snippet, timeout=30.0):
        return "1. Punkt syntezy AI\n2. Kolejny punkt", "CRITICAL_PERSPECTIVE"

    monkeypatch.setattr(main.forum_researcher, "synthesize_thread", mock_synthesize)
    r_syn = client.post(
        "/api/forum/synthesize-thread",
        json={
            "thread_id": "201",
            "title": "DRAMA: Kickstarted game accused of AI art",
            "snippet": "Backers are demanding refunds.",
        },
    )
    assert r_syn.status_code == 200
    syn_data = r_syn.json()
    assert "Punkt syntezy AI" in syn_data["starter_notes"]
    assert syn_data["content_angle"] == "CRITICAL_PERSPECTIVE"


@pytest.mark.asyncio
async def test_forum_researcher_none_and_empty_inputs():
    researcher = ForumResearcher()
    # None inputs must not crash with AttributeError
    notes, angle = await researcher.synthesize_thread(None, None)
    assert isinstance(notes, str)
    assert len(notes) > 0
    assert angle in ForumResearcher.VALID_ANGLES

    fallback_notes, fallback_angle = researcher._fallback_synthesis(None, None)
    assert isinstance(fallback_notes, str)
    assert fallback_angle in ForumResearcher.VALID_ANGLES


def test_forum_researcher_json_parsing_resilience():
    researcher = ForumResearcher()

    # 1. List starter_notes is converted to joined string
    raw_list = '{"starter_notes": ["Point 1", "Point 2"], "content_angle": "critical"}'
    notes, angle = researcher._parse_json_result(raw_list, "Default")
    assert notes == "Point 1\nPoint 2"
    assert angle == "CRITICAL_PERSPECTIVE"

    # 2. Angle normalization
    raw_drama = '{"starter_notes": "Drama summary", "content_angle": "drama"}'
    _, angle_drama = researcher._parse_json_result(raw_drama, "Default")
    assert angle_drama == "CRITICAL_PERSPECTIVE"

    raw_vs = '{"starter_notes": "Compare A and B", "content_angle": "vs"}'
    _, angle_vs = researcher._parse_json_result(raw_vs, "Default")
    assert angle_vs == "VERSUS"

    # 3. Missing braces returns None
    assert researcher._parse_json_result("No json here at all", "Default") is None

    # 4. Fallback regex extraction for slightly broken JSON
    broken_json = '{"starter_notes": "Broken syntax note", "content_angle": "VERSUS", invalid}'
    parsed = researcher._parse_json_result(broken_json, "Default")
    assert parsed is not None
    assert parsed[0] == "Broken syntax note"
    assert parsed[1] == "VERSUS"


@pytest.mark.asyncio
async def test_forum_researcher_zdr_403_warning_and_fallback(monkeypatch):
    monkeypatch.setenv("OPENROUTER_RESEARCH_API_KEY", "sk-or-v1-zdr-key")
    monkeypatch.setenv("OPENROUTER_RESEARCH_MODEL", "google/gemini-2.0-flash-lite-preview-02-05:free")
    monkeypatch.delenv("BOTEX_ENABLED", raising=False)
    monkeypatch.delenv("AGY_ENABLED", raising=False)
    monkeypatch.delenv("CUSTOM_MCP_ENABLED", raising=False)

    researcher = ForumResearcher()

    mock_resp = AsyncMock()
    mock_resp.status = 403
    mock_resp.text = AsyncMock(return_value='{"error": {"message": "Zero Data Retention is not supported for free models"}}')

    session_mock = MagicMock()
    session_mock.post.return_value.__aenter__ = AsyncMock(return_value=mock_resp)
    session_mock.post.return_value.__aexit__ = AsyncMock()
    session_mock.closed = False

    monkeypatch.setattr(researcher, "_get_session", AsyncMock(return_value=session_mock))

    # Should fall back cleanly to offline synthesis without raising an exception
    notes, angle = await researcher.synthesize_thread(
        title="Controversial rule change debate",
        snippet="Many players feel this breaks tournament play.",
    )
    assert "Controversial rule change debate" in notes
    assert angle in ForumResearcher.VALID_ANGLES


def _fake_resp(status, payload=None, text=""):
    r = AsyncMock()
    r.status = status
    r.json = AsyncMock(return_value=payload or {})
    r.text = AsyncMock(return_value=text)
    return r


class _RespCtx:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *args):
        return False


def _mock_openrouter_session(monkeypatch, researcher, handler):
    """handler(model) -> (status, payload, text); returns the call log."""
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        model = json["model"]
        calls.append(model)
        status, payload, text = handler(model)
        return _RespCtx(_fake_resp(status, payload, text))

    session_mock = MagicMock()
    session_mock.post = MagicMock(side_effect=fake_post)
    session_mock.closed = False
    monkeypatch.setattr(researcher, "_get_session", AsyncMock(return_value=session_mock))
    return calls


_OK_PAYLOAD = {
    "choices": [
        {"message": {"content": '{"starter_notes": "1. ok", "content_angle": "VERSUS"}'}}
    ]
}


@pytest.mark.asyncio
async def test_forum_researcher_retries_transient_then_next_model(monkeypatch):
    """Transient 5xx retries the same model, then falls through the chain."""
    monkeypatch.setenv("OPENROUTER_RESEARCH_API_KEY", "sk-or-v1-mock-key")
    monkeypatch.setenv("OPENROUTER_RESEARCH_MODEL", "model-a")
    monkeypatch.setenv("OPENROUTER_RESEARCH_FALLBACK_MODELS", "model-b")
    monkeypatch.setenv("OPENROUTER_RESEARCH_RETRIES", "2")
    monkeypatch.delenv("CUSTOM_MCP_ENABLED", raising=False)
    monkeypatch.delenv("BOTEX_ENABLED", raising=False)

    researcher = ForumResearcher()

    def handler(model):
        if model == "model-a":
            return 500, None, "server error"
        return 200, _OK_PAYLOAD, ""

    calls = _mock_openrouter_session(monkeypatch, researcher, handler)
    notes, angle = await researcher.synthesize_thread("Tytuł", "Snippet")

    assert notes == "1. ok"
    assert angle == "VERSUS"
    # model-a retried twice on transient errors, then model-b answered
    assert calls == ["model-a", "model-a", "model-b"]


@pytest.mark.asyncio
async def test_forum_researcher_hard_4xx_skips_to_next_model(monkeypatch):
    """Permanent 4xx rejections must not waste retries on the same model."""
    monkeypatch.setenv("OPENROUTER_RESEARCH_API_KEY", "sk-or-v1-mock-key")
    monkeypatch.setenv("OPENROUTER_RESEARCH_MODEL", "model-a")
    monkeypatch.setenv("OPENROUTER_RESEARCH_FALLBACK_MODELS", "model-b")
    monkeypatch.setenv("OPENROUTER_RESEARCH_RETRIES", "3")
    monkeypatch.delenv("CUSTOM_MCP_ENABLED", raising=False)
    monkeypatch.delenv("BOTEX_ENABLED", raising=False)

    researcher = ForumResearcher()

    def handler(model):
        if model == "model-a":
            return 404, None, "model not found"
        return 200, _OK_PAYLOAD, ""

    calls = _mock_openrouter_session(monkeypatch, researcher, handler)
    notes, angle = await researcher.synthesize_thread("Tytuł", "Snippet")

    assert notes == "1. ok"
    assert calls == ["model-a", "model-b"]


def test_api_health_llm_reports_both_openrouter_tiers(monkeypatch):
    client = TestClient(main.app, headers={"X-Insta-Manager-Client": "local-ui"})
    monkeypatch.setenv("OPENROUTER_RESEARCH_API_KEY", "sk-or-research")
    monkeypatch.setenv("OPENROUTER_RESEARCH_MODEL", "google/gemini-2.0-flash-exp:free")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-copy")

    r = client.get("/api/health/llm")
    assert r.status_code == 200
    data = r.json()

    assert "openrouter_research" in data
    assert data["openrouter_research"]["configured"] is True
    assert "google/gemini-2.0-flash-exp:free" in data["openrouter_research"]["detail"]

    assert "openrouter" in data
    assert data["openrouter"]["configured"] is True

    assert "devin" in data
    assert data["devin"]["configured"] is False  # tests force DEVIN_LOCAL_ENABLED=0 in conftest
    assert "custom_mcp" in data
    assert "botex" in data


def test_kanban_card_creation_with_synthesized_data(monkeypatch):
    client = TestClient(main.app, headers={"X-Insta-Manager-Client": "local-ui"})

    # Test the payload shape sent from the frontend synthesizeThread
    payload = {
        "title": "BGG Thread: Best Solo Games 2026",
        "status": "ideas",
        "draft_notes": "1. Wątek o grach solo\n2. Polecane tytuły",
        "content_angle": "CRITICAL_PERSPECTIVE",
    }
    r = client.post("/api/kanban", json=payload)
    assert r.status_code == 200
    card = r.json()
    assert card["title"] == payload["title"]
    assert card["status"] == "ideas"
    assert card["post"]["draft_notes"] == payload["draft_notes"]


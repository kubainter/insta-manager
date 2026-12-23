"""Plan 075: isolate internal card metadata from generated copy and template hooks."""

from __future__ import annotations

import asyncio

import main
from contracts.llm_copywriter import BoardGameContext, HookGenerationRequest
from core.copy_engine import CopyEngine, strip_metadata_clauses
from core.models import BoardGame
from services.llm_copywriter_impl import LLMCopywriter


PERELKA_HANDOFF_NOTES = (
    "Ocena BGG 10.0/10, nigdy nie była publikowana. "
    "W tej partii bronię lochu i liczę każdy punkt ruchu."
)


def _sample_game(**overrides) -> BoardGame:
    data = {
        "id": "12345",
        "name": "Gloomhaven: Jaws of the Lion",
        "year_published": 2020,
        "weight": 3.6,
        "rating_avg": 8.4,
        "user_rating": 10.0,
        "last_posted_at": None,
        "playing_time": 90,
        "min_players": 1,
        "max_players": 4,
        "mechanics": ["Hand Management"],
        "publishers": ["Cephalofair Games"],
    }
    data.update(overrides)
    return BoardGame(**data)


def _sample_context(**overrides) -> BoardGameContext:
    data = {
        "id": "12345",
        "name": "Gloomhaven: Jaws of the Lion",
        "year_published": 2020,
        "weight": 3.6,
        "rating_avg": 8.4,
        "user_rating": 10.0,
        "last_posted_at": None,
        "mechanics": ["Hand Management"],
        "publishers": ["Cephalofair Games"],
    }
    data.update(overrides)
    return BoardGameContext(**data)


# 1. strip_metadata_clauses on exact Perełka handoff string
def test_strip_metadata_clauses_perelka_handoff():
    cleaned = strip_metadata_clauses(PERELKA_HANDOFF_NOTES)
    assert "10.0/10" not in cleaned
    assert "nigdy" not in cleaned.lower()
    assert "ocena bgg" not in cleaned.lower()
    assert "bronię lochu" in cleaned


# 2. strip_metadata_clauses removes brak publikacji od 90 dni and status karty: ideas
def test_strip_metadata_clauses_removes_recency_and_status():
    raw = (
        "Brak publikacji od 90 dni, status karty: ideas. "
        "Ostatnio publikowana: nigdy. "
        "W 3 rundzie straciłem ostatnią kartę ruchu."
    )
    cleaned = strip_metadata_clauses(raw)
    assert "brak publikacji" not in cleaned.lower()
    assert "status karty" not in cleaned.lower()
    assert "ideas" not in cleaned.lower()
    assert "ostatnio publikowana" not in cleaned.lower()
    assert "nigdy" not in cleaned.lower()
    assert "W 3 rundzie straciłem ostatnią kartę ruchu." in cleaned


# 3. strip_metadata_clauses preserves normal prose with numbers
def test_strip_metadata_clauses_preserves_normal_prose():
    prose = "W 4 rundzie zabrakło mi 1 tlenu, a do końca zostały 2 karty."
    assert strip_metadata_clauses(prose) == prose


def test_strip_metadata_clauses_handles_inflected_radar_and_parenthetical():
    raw = (
        "Nemesis z oceną BGG 8.4/10 (ocena BGG: 10/10), brak publikacji od 90 dni. "
        "Ocena operatora: 9/10. W 2 rundzie zginąłem przez hałas."
    )
    cleaned = strip_metadata_clauses(raw)
    assert "8.4/10" not in cleaned
    assert "10/10" not in cleaned
    assert "9/10" not in cleaned
    assert "brak publikacji" not in cleaned.lower()
    assert "Nemesis" in cleaned
    assert "W 2 rundzie zginąłem przez hałas." in cleaned


def test_strip_metadata_clauses_preserves_gameplay_status_and_bullets():
    raw = "- W 3 rundzie wszedł status: zatrucie i straciłem punkt.. nadal walczę"
    assert strip_metadata_clauses(raw) == raw


def test_strip_metadata_clauses_stops_at_comma_after_last_published():
    raw = "Ostatnio publikowana: nigdy, w 2 rundzie zginąłem."
    cleaned = strip_metadata_clauses(raw)
    assert "ostatnio publikowana" not in cleaned.lower()
    assert "nigdy" not in cleaned.lower()
    assert "w 2 rundzie zginąłem." in cleaned.lower()


def test_copy_engine_rejects_metadata_only_notes():
    import pytest

    engine = CopyEngine()
    meta_only = "Ocena BGG 10.0/10, ostatnio publikowana: nigdy, status karty: ideas."
    with pytest.raises(ValueError, match="metadane"):
        engine.generate_hooks(meta_only, game=_sample_game())


def test_llm_output_metadata_leak_is_scrubbed(monkeypatch):
    writer = LLMCopywriter()

    async def leaky_json_call(sys_prompt, user_prompt):
        if "DOKŁADNIE 4" in user_prompt:
            return {
                "situational": "Bronię lochu. Ocena BGG 10.0/10, ostatnio publikowana: nigdy.",
                "dilemma": "Który bohater wejdzie pierwszy? Status karty: ideas.",
                "mechanic": "Blokowanie korytarzy działa świetnie.",
                "community": "Kto bronił lochu solo?",
            }
        return {
            "caption": "Bronię lochu w 4 rundzie. Ocena BGG 10.0/10, nigdy nie była publikowana.",
            "hashtags": ["#botangrasam", "#gryplanszowe", "#keep"],
            "threads_text": "Solo loch daje radę. Ostatnio publikowana: nigdy.",
        }

    monkeypatch.setattr(writer, "_llm_json_call", leaky_json_call)

    hooks_res = asyncio.run(
        writer.generate_hooks(
            HookGenerationRequest(
                raw_notes="Solo bronię lochu przed bohaterami i liczę punkty ruchu.",
                game=_sample_context(),
                card_status="ideas",
            )
        )
    )
    for text in hooks_res.hooks.values():
        assert "10.0/10" not in text
        assert "ostatnio publikowana" not in text.lower()
        assert "status karty" not in text.lower()

    cap_res = asyncio.run(
        writer.compose_caption(
            notes="Solo bronię lochu przed bohaterami i liczę punkty ruchu.",
            chosen_hook="Bronię lochu.",
            game=_sample_context(),
            card_status="ideas",
        )
    )
    assert "10.0/10" not in cap_res.full_caption
    assert "nigdy nie była publikowana" not in cap_res.full_caption.lower()
    assert "ostatnio publikowana" not in (cap_res.threads_text or "").lower()


def test_scrubber_catches_exact_internal_context_block_labels():
    from core.copy_engine import contains_metadata_leak

    samples = [
        "Ocena operatora (własna): 10/10",
        "Status karty w pipeline: ideas",
        "Nemesis (z oceną BGG 8.4/10) w partii.",
        "Oni nigdy nie byli publikowani w żadnym kanale.",
    ]
    for s in samples:
        assert contains_metadata_leak(s), f"Missed leak: {s}"
    assert strip_metadata_clauses("Nemesis (z oceną BGG 8.4/10) w partii.") == "Nemesis w partii."
    assert strip_metadata_clauses("Oni nigdy nie byli publikowani w żadnym kanale.") == "Oni."


def test_llm_rejects_metadata_only_notes_before_calling_provider(monkeypatch):
    import pytest

    writer = LLMCopywriter()
    called = False

    async def should_not_be_called(sys_prompt, user_prompt):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(writer, "_llm_json_call", should_not_be_called)
    meta_only = "Ocena BGG 10.0/10, ostatnio publikowana: nigdy, status karty: ideas."

    with pytest.raises(ValueError, match="metadane"):
        asyncio.run(writer.generate_hooks(HookGenerationRequest(raw_notes=meta_only)))
    with pytest.raises(ValueError, match="metadane"):
        asyncio.run(writer.compose_caption(notes=meta_only, chosen_hook="Hook testowy."))
    assert called is False


# 4. CopyEngine.generate_hooks does not leak metadata in any variant
def test_copy_engine_generate_hooks_no_metadata_leak():
    engine = CopyEngine()
    notes = (
        "Ocena BGG 10.0/10, ostatnio publikowana: nigdy. "
        "W tej partii bronię lochu i nie mam już żetonów."
    )
    hooks = engine.generate_hooks(notes, game=_sample_game())
    assert set(hooks.keys()) == {"situational", "dilemma", "mechanic", "community"}
    for variant, text in hooks.items():
        low = text.lower()
        assert "ostatnio publikowana" not in low, variant
        assert "nigdy" not in low, variant
        assert "10.0/10" not in text, variant
        assert "bronię lochu" in low, variant


# 5. CopyEngine.compose_full_post does not leak ★ Ocena BGG: or metadata clauses
def test_copy_engine_compose_full_post_no_bgg_rating_or_metadata():
    engine = CopyEngine()
    notes = (
        "Ocena BGG 10.0/10, nigdy nie była publikowana. "
        "Bronię lochu i w każdej turze brakuje jednego ruchu."
    )
    result = engine.compose_full_post(
        notes=notes,
        hook_variant="situational",
        game=_sample_game(),
        publisher_handle="@cephalofair",
    )
    caption = result["caption"]
    assert "★ Ocena BGG:" not in caption
    assert "10.0/10" not in caption
    assert "nigdy" not in caption.lower()
    assert "ostatnio publikowana" not in caption.lower()
    assert "bronię lochu" in caption.lower()


# 6. LLMCopywriter._internal_context_block formatting and empty case
def test_internal_context_block_includes_tone_signals_and_guardrail():
    assert LLMCopywriter._internal_context_block(None, None) == ""

    block = LLMCopywriter._internal_context_block(
        _sample_context(user_rating=10.0, last_posted_at=None),
        card_status="ideas",
    )
    assert "KONTEKST WEWNĘTRZNY" in block
    assert "NIE CYTOWAĆ DOSŁOWNIE" in block
    assert "10.0" in block
    assert "nigdy" in block
    assert "ideas" in block

    block_with_date = LLMCopywriter._internal_context_block(
        _sample_context(user_rating=8.0, last_posted_at="2026-11-01T12:00:00Z"),
        card_status=None,
    )
    assert "2026-11-01T12:00:00Z" in block_with_date
    assert "Status karty" not in block_with_date


# 7. generate_hooks / compose_caption inject internal block & fallback strips metadata
def test_llm_copywriter_injects_internal_block_and_fallback_strips_metadata(monkeypatch):
    writer = LLMCopywriter()
    captured_prompts: list[str] = []

    async def fake_llm_json_call(system_prompt: str, user_prompt: str):
        captured_prompts.append(user_prompt)
        if "DOKŁADNIE 4 różne warianty" in user_prompt:
            return {
                "situational": "Bronię lochu i brakuje mi ruchu.",
                "dilemma": "Którą kartę odrzucić w czwartej turze?",
                "mechanic": "Dwie karty na ręku i zero marginesu błędu.",
                "community": "Jak ratujecie sytuację bez żetonów ruchu?",
            }
        return {
            "caption": "Bronię lochu i każda decyzja waży więcej niż poprzednia.",
            "hashtags": ["#botangrasam", "#gryplanszowe", "#gloomhaven"],
            "threads_text": "Bronię lochu i każda karta robi różnicę.",
        }

    monkeypatch.setattr(writer, "_llm_json_call", fake_llm_json_call)
    ctx = _sample_context(user_rating=10.0, last_posted_at=None)

    asyncio.run(
        writer.generate_hooks(
            HookGenerationRequest(
                raw_notes=PERELKA_HANDOFF_NOTES,
                game=ctx,
                card_status="ideas",
            )
        )
    )
    asyncio.run(
        writer.compose_caption(
            notes=PERELKA_HANDOFF_NOTES,
            chosen_hook="Bronię lochu i brakuje mi ruchu.",
            game=ctx,
            card_status="ideas",
        )
    )

    assert len(captured_prompts) == 2
    for prompt in captured_prompts:
        assert "KONTEKST WEWNĘTRZNY" in prompt
        assert "NIE CYTOWAĆ DOSŁOWNIE" in prompt
        assert "10.0" in prompt
        assert "nigdy" in prompt
        assert "ideas" in prompt
        assert "Ocena społeczności (BGG): 8.4/10" in prompt

    # Now force deterministic fallback on compose_caption
    async def boom(system_prompt: str, user_prompt: str):
        raise RuntimeError("provider offline")

    monkeypatch.setattr(writer, "_llm_json_call", boom)
    fallback_res = asyncio.run(
        writer.compose_caption(
            notes=PERELKA_HANDOFF_NOTES,
            chosen_hook="Otwarcie o defensywie w lochu.",
            game=ctx,
            card_status="ideas",
        )
    )
    assert fallback_res.degraded is True
    assert "10.0/10" not in fallback_res.full_caption
    assert "nigdy" not in fallback_res.full_caption.lower()
    assert "bronię lochu" in fallback_res.full_caption.lower()


# 8. _game_to_context preserves user_rating and last_posted_at
def test_game_to_context_preserves_internal_fields():
    game = _sample_game(user_rating=9.5, last_posted_at="2026-12-01T10:00:00Z")
    ctx = main._game_to_context(game)
    assert ctx is not None
    assert ctx.user_rating == 9.5
    assert ctx.last_posted_at == "2026-12-01T10:00:00Z"

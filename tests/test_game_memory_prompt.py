import pytest

from contracts.llm_copywriter import BoardGameContext, HookGenerationRequest
from services.llm_copywriter_impl import LLMCopywriter


NOTES = "Automa zabrała mi kluczowy korytarz w piątej rundzie i całe kombo się posypało."
GAME = BoardGameContext(id="167791", name="Terraformacja Marsa")
MEMORY = {
    "game_title": "Terraformacja Marsa",
    "card": "Lubię presję tempa i cenie, że solo nie jest miękkie. Mankament: automa potrafi zdominować tempo bez prawdziwego konfliktu.",
    "excerpts": [
        "Pierwszy raz automa złapała mnie na tempie. To było brutalne, ale uczciwe.",
        "Drugie spotkanie było lepsze, choć kartowa losowość nadal potrafi irytować.",
    ],
}


@pytest.mark.asyncio
async def test_generate_hooks_prompt_contains_game_memory(monkeypatch):
    writer = LLMCopywriter()
    captured = {}

    async def fake_json(system_prompt, user_prompt):
        captured["user_prompt"] = user_prompt
        return {
            "situational": "Automa odbiera korytarz w piątej rundzie.",
            "dilemma": "Jeden ruch dzieli kombo i obronę.",
            "mechanic": "Tempo automy znów wygrywa z planem.",
            "community": "Jak ratujecie partię po stracie korytarza?",
        }

    monkeypatch.setattr(writer, "_llm_json_call", fake_json)
    result = await writer.generate_hooks(
        HookGenerationRequest(raw_notes=NOTES, game=GAME, game_memory=MEMORY)
    )

    prompt = captured["user_prompt"]
    assert "TWOJE HISTORYCZNE OPINIE O TEJ GRZE" in prompt
    assert "KARTA SYNTEZY" in prompt
    assert "Pierwszy raz automa" in prompt
    assert result.hooks["situational"]


@pytest.mark.asyncio
async def test_compose_prompt_contains_game_memory(monkeypatch):
    writer = LLMCopywriter()
    captured = {}

    async def fake_json(system_prompt, user_prompt):
        captured["user_prompt"] = user_prompt
        return {
            "caption": "Automa wygrywa różnicą dwóch punktów w ostatniej turze. Strata korytarza w piątej rundzie rozwaliła całe przygotowane kombo.",
            "hashtags": ["#botangrasam", "#gryplanszowe", "#terraformacjamarsa"],
            "threads_text": "Automa znów wygrała w ostatniej turze.",
        }

    monkeypatch.setattr(writer, "_llm_json_call", fake_json)
    result = await writer.compose_caption(
        notes=NOTES,
        chosen_hook="Automa wygrywa w ostatniej turze.",
        game=GAME,
        game_memory=MEMORY,
    )

    prompt = captured["user_prompt"]
    assert "TWOJE HISTORYCZNE OPINIE O TEJ GRZE" in prompt
    assert "Lubię presję tempa" in prompt
    assert result.full_caption


@pytest.mark.asyncio
async def test_prompts_omit_memory_block_without_memory(monkeypatch):
    writer = LLMCopywriter()
    captured = {}

    async def fake_json(system_prompt, user_prompt):
        captured["user_prompt"] = user_prompt
        return {
            "situational": "Automa odbiera korytarz w piątej rundzie.",
            "dilemma": "Jeden ruch dzieli kombo i obronę.",
            "mechanic": "Tempo automy znów wygrywa z planem.",
            "community": "Jak ratujecie partię po stracie korytarza?",
        }

    monkeypatch.setattr(writer, "_llm_json_call", fake_json)
    await writer.generate_hooks(HookGenerationRequest(raw_notes=NOTES, game=GAME))

    assert "TWOJE HISTORYCZNE OPINIE O TEJ GRZE" not in captured["user_prompt"]


def test_memory_block_trims_excerpts_and_limits_count():
    long_excerpt = " ".join(["bardzo długi fragment relacji"] * 30)
    memory = {
        "card": "Krótka karta.",
        "excerpts": [long_excerpt, "drugi fragment", "trzeci fragment nie może wejść"],
    }

    block = LLMCopywriter._memory_block(memory)

    assert "TWOJE HISTORYCZNE OPINIE O TEJ GRZE" in block
    assert "1. " in block
    assert "2. drugi fragment" in block
    assert "trzeci fragment" not in block
    first_line = next(line for line in block.splitlines() if line.startswith("1. "))
    assert len(first_line) <= 244

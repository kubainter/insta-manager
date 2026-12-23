import pytest
from typing import Optional
from contracts.llm_copywriter import BoardGameContext
from services.llm_copywriter_impl import ANTI_SLOP_SYSTEM_PROMPT, LLMCopywriter

def test_describe_game_with_all_fields():
    game = BoardGameContext(
        id="123",
        name="Gloomhaven",
        year_published=2017,
        designers=["Isaac Childres"],
        publishers=["Cephalofair Games"],
        mechanics=["Campaign", "Hand Management"],
        min_players=1,
        max_players=4,
        min_playtime=60,
        max_playtime=120,
        weight=4.9,
        rating_avg=8.7
    )
    
    # Accessing private static method for testing
    result = LLMCopywriter._describe_game(game)
    
    assert "FAKTY O GRZE (BGG):" in result
    assert "Nazwa: Gloomhaven" in result
    assert "Rok wydania: 2017" in result
    assert "Projektanci: Isaac Childres" in result
    assert "Wydawcy: Cephalofair Games" in result
    assert "Mechaniki: Campaign, Hand Management" in result
    assert "Liczba graczy: 1-4" in result
    assert "Czas gry: 60-120 min" in result
    assert "Ciężar (BGG): 4.9/5" in result
    assert "Ocena społeczności (BGG): 8.7/10" in result
    assert "ZASADA: Fakty niewymienione" in result

def test_describe_game_minimal_fields():
    game = BoardGameContext(
        id="456",
        name="Simple Game"
    )
    
    result = LLMCopywriter._describe_game(game)
    
    assert "FAKTY O GRZE (BGG):" in result
    assert "Nazwa: Simple Game" in result
    # Absent fields should not be in the block
    assert "Rok wydania:" not in result
    assert "Projektanci:" not in result
    assert "Liczba graczy:" not in result
    assert "Czas gry:" not in result

def test_describe_game_none():
    result = LLMCopywriter._describe_game(None)
    assert "gra nieokreślona" in result
    assert "FAKTY O GRZE (BGG):" not in result

def test_describe_game_with_label():
    game = BoardGameContext(id="789", name="Versus Game")
    result = LLMCopywriter._describe_game(game, label="OPPONENT")
    assert "OPPONENT:" in result
    assert "FAKTY O GRZE (BGG):" in result


def test_system_prompt_contains_editorial_direction():
    assert "ZAKAZ ENCYCLOPEDYCZNEGO OTWARCIA" in ANTI_SLOP_SYSTEM_PROMPT
    assert "bełkot opisowy" in ANTI_SLOP_SYSTEM_PROMPT
    assert "doświadczenia, napięcia, opinii" in ANTI_SLOP_SYSTEM_PROMPT
    assert "podgryzanie mankamentów" in ANTI_SLOP_SYSTEM_PROMPT

"""Tests for game_memory matching functions."""

import pytest
from services.game_memory import (
    normalize_title,
    significant_fragments,
    build_fragment_index,
    match_caption_to_games,
)


class TestNormalizeTitle:
    def test_lowercase(self):
        assert normalize_title("BRASS: BIRMINGHAM") == "brass birmingham"

    def test_strip_polish_diacritics(self):
        assert normalize_title("Łąki") == "laki"
        assert normalize_title("Święta") == "swieta"
        assert normalize_title("ĄĆĘŁŃÓŚŹŻ") == "acelnoszz"

    def test_replace_punctuation_colons_brackets(self):
        assert normalize_title("Brass: Birmingham") == "brass birmingham"
        assert normalize_title("Game (Edition)") == "game edition"
        assert normalize_title("Game [Deluxe]") == "game deluxe"
        assert normalize_title("Game - Subtitle") == "game subtitle"
        assert normalize_title("Game—Subtitle") == "game subtitle"
        assert normalize_title("Game–Subtitle") == "game subtitle"

    def test_collapse_whitespace(self):
        assert normalize_title("  Game   Title  ") == "game title"
        assert normalize_title("Game\t\nTitle") == "game title"

    def test_empty_string(self):
        assert normalize_title("") == ""
        assert normalize_title(None) == ""

    def test_complex_example(self):
        assert normalize_title("Terraformacja Marsa: Rozszerzenie") == "terraformacja marsa rozszerzenie"


class TestSignificantFragments:
    def test_full_title_included(self):
        fragments = significant_fragments("Brass: Birmingham")
        assert "brass birmingham" in fragments

    def test_colon_fragment(self):
        fragments = significant_fragments("Brass: Birmingham")
        assert "birmingham" in fragments

    def test_dash_fragment(self):
        fragments = significant_fragments("Terraformacja Marsa - Rozszerzenie")
        assert "rozszerzenie" in fragments

    def test_parenthesis_fragment(self):
        fragments = significant_fragments("Game (Deluxe Edition)")
        assert "deluxe edition" in fragments

    def test_bracket_fragment(self):
        fragments = significant_fragments("Game [Kickstarter Edition]")
        assert "kickstarter edition" in fragments

    def test_short_fragment_excluded(self):
        fragments = significant_fragments("A: BC")
        # "bc" is only 2 chars, should be excluded
        assert "bc" not in fragments

    def test_fragment_min_5_chars(self):
        fragments = significant_fragments("Game: Abcd")
        # "abcd" is 4 chars, excluded
        assert "abcd" not in fragments
        fragments = significant_fragments("Game: Abcde")
        # "abcde" is 5 chars, included
        assert "abcde" in fragments

    def test_deduplication(self):
        fragments = significant_fragments("Brass: Birmingham: Brass")
        # Should not have duplicates
        assert len(fragments) == len(set(fragments))
        assert fragments.count("brass") == 1

    def test_polish_diacritics_in_fragments(self):
        fragments = significant_fragments("Łąki: Kwiatowe")
        assert "laki kwiatowe" in fragments
        assert "kwiatowe" in fragments


class TestBuildFragmentIndex:
    def test_basic_index(self):
        games = [
            {"id": 1, "title": "Brass: Birmingham"},
            {"id": 2, "title": "Brass: Lancashire"},
        ]
        index = build_fragment_index(games)
        assert "brass birmingham" in index["fragments"]
        assert "brass lancashire" in index["fragments"]
        assert "birmingham" in index["fragments"]
        assert "lancashire" in index["fragments"]

    def test_ambiguous_fragment_detection(self):
        games = [
            {"id": 1, "title": "Brass: Birmingham"},
            {"id": 2, "title": "Brass: Lancashire"},
        ]
        index = build_fragment_index(games)
        # "brass" appears in both games
        assert "brass" in index["ambiguous"]

    def test_unique_fragment_not_ambiguous(self):
        games = [
            {"id": 1, "title": "Brass: Birmingham"},
            {"id": 2, "title": "Terraformacja Marsa"},
        ]
        index = build_fragment_index(games)
        assert "birmingham" not in index["ambiguous"]
        assert "terraformacja marsa" not in index["ambiguous"]

    def test_tuple_input(self):
        games = [
            (1, "Brass: Birmingham"),
            (2, "Terraformacja Marsa"),
        ]
        index = build_fragment_index(games)
        assert index["fragments"]["brass birmingham"] == [1]
        assert index["fragments"]["terraformacja marsa"] == [2]


class TestMatchCaptionToGames:
    def test_exact_title_match_high_confidence(self):
        games = [{"id": 1, "title": "Brass: Birmingham"}]
        results = match_caption_to_games("Playing Brass: Birmingham tonight!", games)
        assert len(results) == 1
        assert results[0]["game_id"] == 1
        assert results[0]["match_type"] == "full_title"
        assert results[0]["confidence"] == "high"

    def test_subtitle_fragment_match_medium_confidence(self):
        games = [{"id": 1, "title": "Brass: Birmingham"}]
        results = match_caption_to_games("Birmingham is my favorite", games)
        assert len(results) == 1
        assert results[0]["game_id"] == 1
        assert results[0]["match_type"] == "fragment"
        assert results[0]["confidence"] == "medium"
        assert results[0]["matched_text"] == "birmingham"

    def test_polish_diacritics_match(self):
        games = [{"id": 1, "title": "Łąki Kwiatowe"}]
        results = match_caption_to_games("Laki kwiatowe to super gra", games)
        assert len(results) == 1
        assert results[0]["confidence"] == "high"

    def test_short_fragment_rejected(self):
        games = [{"id": 1, "title": "Game: AB"}]
        results = match_caption_to_games("AB is short", games)
        # "ab" is only 2 chars, should not match as fragment
        assert len(results) == 0

    def test_ambiguous_fragment_rejected(self):
        games = [
            {"id": 1, "title": "Brass: Birmingham"},
            {"id": 2, "title": "Brass: Lancashire"},
        ]
        results = match_caption_to_games("Just Brass", games)
        # "brass" is ambiguous, should not match by itself
        assert len(results) == 0

    def test_no_false_match_inside_another_word(self):
        games = [{"id": 1, "title": "Terra"}]
        results = match_caption_to_games("Terraformacja is different", games)
        # "terra" should not match inside "terraformacja"
        assert len(results) == 0

    def test_full_title_precedence_over_fragment(self):
        games = [{"id": 1, "title": "Brass: Birmingham"}]
        results = match_caption_to_games("Brass: Birmingham and Birmingham", games)
        # Should match full title, not fragment
        assert len(results) == 1
        assert results[0]["match_type"] == "full_title"

    def test_multiple_games_matched(self):
        games = [
            {"id": 1, "title": "Brass: Birmingham"},
            {"id": 2, "title": "Terraformacja Marsa"},
        ]
        results = match_caption_to_games("Brass: Birmingham vs Terraformacja Marsa", games)
        assert len(results) == 2
        game_ids = {r["game_id"] for r in results}
        assert game_ids == {1, 2}

    def test_no_match_returns_empty(self):
        games = [{"id": 1, "title": "Brass: Birmingham"}]
        results = match_caption_to_games("Completely different game", games)
        assert len(results) == 0

    def test_word_boundary_matching(self):
        games = [{"id": 1, "title": "Cat an"}]
        results = match_caption_to_games("Cat an dog", games)
        assert len(results) == 1

        results = match_caption_to_games("Catan is different", games)
        # "cat an" should not match inside "catan"
        assert len(results) == 0

    def test_dash_and_parenthesis_fragments(self):
        games = [{"id": 1, "title": "Game - Subtitle (Edition)"}]
        results = match_caption_to_games("Subtitle is great", games)
        assert len(results) == 1
        assert results[0]["matched_text"] == "subtitle"

        results = match_caption_to_games("Edition looks nice", games)
        assert len(results) == 1
        assert results[0]["matched_text"] == "edition"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
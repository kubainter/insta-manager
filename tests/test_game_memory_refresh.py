"""Tests for game_memory refresh/synthesis service."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime, timezone

from services.game_memory import (
    match_caption_to_games,
    memory_prompt_payload,
    refresh_game_memory,
)


class TestMemoryPromptPayload:
    def test_with_card_and_excerpts(self):
        record = {
            "game_title": "Brass: Birmingham",
            "card": "Existing card content",
            "matches": [
                {"caption": "First caption about Brass: Birmingham", "media_id": "1"},
                {"caption": "Second caption about Brass: Birmingham", "media_id": "2"},
                {"caption": "Third caption about Brass: Birmingham", "media_id": "3"},
            ],
        }
        result = memory_prompt_payload(record)
        assert result is not None
        assert result["game_title"] == "Brass: Birmingham"
        assert result["card"] == "Existing card content"
        assert len(result["excerpts"]) == 2
        assert result["excerpts"][0] == "First caption about Brass: Birmingham"
        assert result["excerpts"][1] == "Second caption about Brass: Birmingham"

    def test_without_card_only_excerpts(self):
        record = {
            "game_title": "Terraformacja Marsa",
            "card": None,
            "matches": [
                {"caption": "First caption", "media_id": "1"},
                {"caption": "Second caption", "media_id": "2"},
            ],
        }
        result = memory_prompt_payload(record)
        assert result is not None
        assert result["game_title"] == "Terraformacja Marsa"
        assert result["card"] is None
        assert len(result["excerpts"]) == 2

    def test_excerpt_cap_at_2(self):
        record = {
            "game_title": "Gloomhaven",
            "card": None,
            "matches": [
                {"caption": "Caption 1", "media_id": "1"},
                {"caption": "Caption 2", "media_id": "2"},
                {"caption": "Caption 3", "media_id": "3"},
                {"caption": "Caption 4", "media_id": "4"},
            ],
        }
        result = memory_prompt_payload(record)
        assert result is not None
        assert len(result["excerpts"]) == 2

    def test_whitespace_collapsed_in_excerpts(self):
        record = {
            "game_title": "Test Game",
            "card": None,
            "matches": [
                {"caption": "  Caption   with   extra   whitespace  ", "media_id": "1"},
            ],
        }
        result = memory_prompt_payload(record)
        assert result is not None
        assert result["excerpts"][0] == "Caption with extra whitespace"

    def test_max_240_chars_per_excerpt(self):
        long_caption = "A" * 300
        record = {
            "game_title": "Test Game",
            "card": None,
            "matches": [
                {"caption": long_caption, "media_id": "1"},
            ],
        }
        result = memory_prompt_payload(record)
        assert result is not None
        assert len(result["excerpts"][0]) <= 240

    def test_none_when_no_card_and_no_excerpts(self):
        record = {
            "game_title": "Empty Game",
            "card": None,
            "matches": [],
        }
        result = memory_prompt_payload(record)
        assert result is None

    def test_none_when_only_empty_captions(self):
        record = {
            "game_title": "Empty Game",
            "card": None,
            "matches": [
                {"caption": "", "media_id": "1"},
                {"caption": "   ", "media_id": "2"},
            ],
        }
        result = memory_prompt_payload(record)
        assert result is None


class TestRefreshGameMemory:
    @pytest.fixture
    def mock_publisher(self):
        publisher = MagicMock()
        publisher.fetch_recent_media = AsyncMock(return_value=[
            {
                "id": "media1",
                "timestamp": "2024-01-15T10:00:00Z",
                "permalink": "https://instagram.com/p/abc123",
                "caption": "Playing Brass: Birmingham tonight!",
            },
            {
                "id": "media2",
                "timestamp": "2024-01-16T10:00:00Z",
                "permalink": "https://instagram.com/p/def456",
                "caption": "Terraformacja Marsa is amazing",
            },
            {
                "id": "media3",
                "timestamp": "2024-01-17T10:00:00Z",
                "permalink": "https://instagram.com/p/ghi789",
                "caption": "Just a random post without game",
            },
        ])
        return publisher

    @pytest.fixture
    def mock_llm(self):
        llm = MagicMock()
        llm._llm_call = AsyncMock(return_value="Karta gry: Brass: Birmingham - świetna gra ekonomiczna...")
        return llm

    @pytest.fixture
    def mock_db_helpers(self):
        with patch("services.game_memory.list_shelf_summaries") as mock_shelf, \
             patch("services.game_memory.list_cards") as mock_cards, \
             patch("services.game_memory.upsert_game_memory") as mock_upsert, \
             patch("services.game_memory.get_game_memory") as mock_get, \
             patch("services.game_memory.list_game_memories") as mock_list:

            mock_shelf.return_value = [
                {"id": "167791", "title": "Terraformacja Marsa"},
                {"id": "174430", "title": "Gloomhaven"},
            ]
            mock_cards.return_value = [
                {"game_ref": '{"title": "Brass: Birmingham"}'},
                {"game_ref": '{"title": "Wingspan"}'},
            ]
            mock_get.return_value = None  # No existing memory
            mock_upsert.return_value = None
            mock_list.return_value = []

            yield {
                "shelf": mock_shelf,
                "cards": mock_cards,
                "upsert": mock_upsert,
                "get": mock_get,
                "list": mock_list,
            }

    @pytest.mark.asyncio
    async def test_refresh_matches_shelf_and_game_ref(self, mock_publisher, mock_llm, mock_db_helpers):
        """Test matching works across both shelf summaries and game_ref titles."""
        result = await refresh_game_memory(mock_publisher, mock_llm, limit=10, db_path="test.db")

        assert result["media_scanned"] == 3
        assert result["games_matched"] == 2  # Brass: Birmingham and Terraformacja Marsa
        assert result["cards_generated"] == 2
        assert result["cards_reused"] == 0
        assert result["errors"] == 0

        # Verify LLM was called for both matched games
        assert mock_llm._llm_call.call_count == 2

    @pytest.mark.asyncio
    async def test_refresh_uses_supplied_media(self, mock_publisher, mock_llm, mock_db_helpers):
        """Test that supplied media list is used instead of fetching."""
        supplied_media = [
            {
                "id": "media1",
                "timestamp": "2024-01-15T10:00:00Z",
                "permalink": "https://instagram.com/p/abc123",
                "caption": "Brass: Birmingham is great",
            },
        ]
        result = await refresh_game_memory(mock_publisher, mock_llm, media=supplied_media, db_path="test.db")

        # Publisher should not have been called
        mock_publisher.fetch_recent_media.assert_not_called()
        assert result["media_scanned"] == 1
        assert result["games_matched"] == 1

    @pytest.mark.asyncio
    async def test_refresh_no_llm_call_when_no_newer_media(self, mock_publisher, mock_llm, mock_db_helpers):
        """Test LLM is not called when existing card has newer/equal timestamp."""
        # Existing memory with newer timestamp
        mock_db_helpers["get"].return_value = {
            "game_id": "ref:brass birmingham",
            "game_title": "Brass: Birmingham",
            "card": "Existing card",
            "last_media_timestamp": "2024-01-20T10:00:00Z",  # Newer than media
            "matches": [],
        }

        result = await refresh_game_memory(mock_publisher, mock_llm, limit=10, db_path="test.db")

        # LLM should not be called for Brass: Birmingham since no newer media
        # But should be called for Terraformacja Marsa (no existing memory)
        assert mock_llm._llm_call.call_count == 1
        assert result["cards_reused"] == 1
        assert result["cards_generated"] == 1

    @pytest.mark.asyncio
    async def test_refresh_llm_failure_preserves_raw_matches(self, mock_publisher, mock_llm, mock_db_helpers):
        """Test LLM failure doesn't raise and preserves raw matches."""
        mock_llm._llm_call.side_effect = Exception("LLM API error")

        result = await refresh_game_memory(mock_publisher, mock_llm, limit=10, db_path="test.db")

        # Should not raise, should complete with errors counted
        assert result["errors"] >= 1
        # upsert should still be called with raw matches (no card)
        assert mock_db_helpers["upsert"].call_count >= 1

    @pytest.mark.asyncio
    async def test_refresh_llm_none_preserves_raw_matches(self, mock_publisher, mock_db_helpers):
        """Test when llm is None, raw matches are preserved without LLM call."""
        result = await refresh_game_memory(mock_publisher, None, limit=10, db_path="test.db")

        assert result["media_scanned"] == 3
        assert result["games_matched"] == 2
        assert result["cards_generated"] == 0  # No LLM, no cards generated
        assert result["cards_reused"] == 0
        assert result["errors"] == 0

    @pytest.mark.asyncio
    async def test_refresh_game_ref_json_parsing(self, mock_publisher, mock_llm, mock_db_helpers):
        """Test game_ref JSON parsing for Kanban cards."""
        # The mock_cards already returns game_ref as JSON strings
        result = await refresh_game_memory(mock_publisher, mock_llm, limit=10, db_path="test.db")

        # Brass: Birmingham and Wingspan should be in the corpus from game_ref
        # Brass matches media1, Terraformacja matches media2
        assert result["games_matched"] >= 2

    @pytest.mark.asyncio
    async def test_refresh_stable_ids_for_game_ref(self, mock_publisher, mock_llm, mock_db_helpers):
        """Test that game_ref titles get stable ref: ids."""
        # Capture the games passed to match_caption_to_games
        with patch("services.game_memory.match_caption_to_games") as mock_match:
            mock_match.return_value = []
            await refresh_game_memory(mock_publisher, mock_llm, limit=10, db_path="test.db")

            # Check the games corpus passed to matcher
            call_args = mock_match.call_args_list[0]
            games_corpus = call_args[0][1]  # Second arg is games

            # Find game_ref games
            ref_games = [g for g in games_corpus if g["id"].startswith("ref:")]
            assert len(ref_games) == 2  # Brass: Birmingham and Wingspan
            assert any(g["id"] == "ref:brass birmingham" for g in ref_games)
            assert any(g["id"] == "ref:wingspan" for g in ref_games)

    @pytest.mark.asyncio
    async def test_refresh_empty_media(self, mock_publisher, mock_llm, mock_db_helpers):
        """Test handling of empty media list."""
        mock_publisher.fetch_recent_media.return_value = []

        result = await refresh_game_memory(mock_publisher, mock_llm, limit=10, db_path="test.db")

        assert result["media_scanned"] == 0
        assert result["games_matched"] == 0
        assert result["cards_generated"] == 0
        assert result["cards_reused"] == 0
        assert result["errors"] == 0

    @pytest.mark.asyncio
    async def test_refresh_media_without_caption(self, mock_publisher, mock_llm, mock_db_helpers):
        """Test media items without captions are skipped."""
        mock_publisher.fetch_recent_media.return_value = [
            {"id": "media1", "timestamp": "2024-01-15T10:00:00Z", "permalink": "url1", "caption": None},
            {"id": "media2", "timestamp": "2024-01-16T10:00:00Z", "permalink": "url2", "caption": ""},
            {"id": "media3", "timestamp": "2024-01-17T10:00:00Z", "permalink": "url3", "caption": "Brass: Birmingham"},
        ]

        result = await refresh_game_memory(mock_publisher, mock_llm, limit=10, db_path="test.db")

        assert result["media_scanned"] == 3
        assert result["games_matched"] == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
"""Tests for game_facts enrichment service."""
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from contracts.llm_copywriter import BoardGameContext
from services.game_facts import (
    _cache_facts,
    _get_cached_facts,
    _get_ttl_hours,
    _is_cache_valid,
    _is_missing_or_empty,
    _load_cache,
    _merge_facts,
    _save_cache,
    enrich_game_facts,
)
from services.bgg import BGGClient


class TestHelpers:
    """Test helper functions."""

    def test_is_missing_or_empty_none(self):
        assert _is_missing_or_empty(None) is True

    def test_is_missing_or_empty_empty_list(self):
        assert _is_missing_or_empty([]) is True

    def test_is_missing_or_empty_empty_string(self):
        assert _is_missing_or_empty("") is True

    def test_is_missing_or_empty_non_empty_list(self):
        assert _is_missing_or_empty(["a", "b"]) is False

    def test_is_missing_or_empty_non_empty_string(self):
        assert _is_missing_or_empty("value") is False

    def test_is_missing_or_empty_zero(self):
        assert _is_missing_or_empty(0) is False

    def test_get_ttl_hours_default(self):
        with patch.dict("os.environ", {}, clear=True):
            assert _get_ttl_hours() == 24

    def test_get_ttl_hours_from_env(self):
        with patch.dict("os.environ", {"GAME_FACTS_CACHE_TTL_H": "48"}):
            assert _get_ttl_hours() == 48

    def test_get_ttl_hours_invalid_env(self):
        with patch.dict("os.environ", {"GAME_FACTS_CACHE_TTL_H": "invalid"}):
            assert _get_ttl_hours() == 24

    def test_is_cache_valid_fresh(self):
        entry = {"timestamp": time.time()}
        assert _is_cache_valid(entry, 24) is True

    def test_is_cache_valid_expired(self):
        entry = {"timestamp": time.time() - 3600 * 25}  # 25 hours ago
        assert _is_cache_valid(entry, 24) is False

    def test_is_cache_valid_no_timestamp(self):
        entry = {}
        assert _is_cache_valid(entry, 24) is False

    def test_is_cache_valid_invalid_timestamp(self):
        entry = {"timestamp": "not_a_number"}
        assert _is_cache_valid(entry, 24) is False


class TestCacheOperations:
    """Test cache load/save operations."""

    def test_load_cache_missing_file(self, tmp_path):
        cache_file = tmp_path / "nonexistent.json"
        result = _load_cache(cache_file)
        assert result == {}

    def test_load_cache_corrupted_json(self, tmp_path):
        cache_file = tmp_path / "corrupt.json"
        cache_file.write_text("not valid json")
        result = _load_cache(cache_file)
        assert result == {}

    def test_load_cache_valid(self, tmp_path):
        cache_file = tmp_path / "valid.json"
        data = {"game1": {"timestamp": time.time(), "facts": {"name": "Test"}}}
        cache_file.write_text(json.dumps(data))
        result = _load_cache(cache_file)
        assert result == data

    def test_save_cache_creates_dir(self, tmp_path):
        cache_file = tmp_path / "subdir" / "cache.json"
        _save_cache({"test": "data"}, cache_file)
        assert cache_file.exists()
        loaded = json.loads(cache_file.read_text())
        assert loaded == {"test": "data"}

    def test_get_cached_facts_hit(self, tmp_path):
        cache_file = tmp_path / "cache.json"
        facts = {"year_published": 2020, "mechanics": ["deck-building"]}
        _cache_facts("123", facts, cache_file)
        result = _get_cached_facts("123", cache_file)
        assert result == facts

    def test_get_cached_facts_miss(self, tmp_path):
        cache_file = tmp_path / "cache.json"
        result = _get_cached_facts("999", cache_file)
        assert result is None

    def test_get_cached_facts_expired(self, tmp_path):
        cache_file = tmp_path / "cache.json"
        facts = {"year_published": 2020}
        # Manually create expired entry
        cache = {"123": {"timestamp": time.time() - 3600 * 25, "facts": facts}}
        _save_cache(cache, cache_file)
        result = _get_cached_facts("123", cache_file)
        assert result is None


class TestMergeFacts:
    """Test merge logic - no overwrite of existing data."""

    def test_merge_fills_missing_fields(self):
        game = BoardGameContext(
            id="123",
            name="Test Game",
            year_published=None,
            mechanics=[],
            designers=[],
            publishers=[],
            min_players=None,
            max_players=None,
            min_playtime=None,
            max_playtime=None,
        )
        facts = {
            "year_published": 2020,
            "mechanics": ["deck-building", "hand-management"],
            "designers": ["Designer One"],
            "publishers": ["Publisher A"],
            "min_players": 1,
            "max_players": 4,
            "min_playtime": 30,
            "max_playtime": 60,
        }
        result = _merge_facts(game, facts)
        assert result.year_published == 2020
        assert result.mechanics == ["deck-building", "hand-management"]
        assert result.designers == ["Designer One"]
        assert result.publishers == ["Publisher A"]
        assert result.min_players == 1
        assert result.max_players == 4
        assert result.min_playtime == 30
        assert result.max_playtime == 60

    def test_merge_does_not_overwrite_existing(self):
        game = BoardGameContext(
            id="123",
            name="Test Game",
            year_published=2019,  # Already set
            mechanics=["worker-placement"],  # Already set
            designers=["Existing Designer"],
            publishers=["Existing Publisher"],
            min_players=2,
            max_players=5,
            min_playtime=45,
            max_playtime=90,
        )
        facts = {
            "year_published": 2020,
            "mechanics": ["deck-building"],
            "designers": ["New Designer"],
            "publishers": ["New Publisher"],
            "min_players": 1,
            "max_players": 4,
            "min_playtime": 30,
            "max_playtime": 60,
        }
        result = _merge_facts(game, facts)
        # Original values preserved
        assert result.year_published == 2019
        assert result.mechanics == ["worker-placement"]
        assert result.designers == ["Existing Designer"]
        assert result.publishers == ["Existing Publisher"]
        assert result.min_players == 2
        assert result.max_players == 5
        assert result.min_playtime == 45
        assert result.max_playtime == 90

    def test_merge_partial_existing(self):
        game = BoardGameContext(
            id="123",
            name="Test Game",
            year_published=2019,
            mechanics=[],  # Empty - should be filled
            designers=["Existing Designer"],
            publishers=[],  # Empty - should be filled
            min_players=None,
            max_players=None,
            min_playtime=None,
            max_playtime=None,
        )
        facts = {
            "year_published": 2020,
            "mechanics": ["deck-building"],
            "designers": ["New Designer"],
            "publishers": ["New Publisher"],
            "min_players": 1,
            "max_players": 4,
            "min_playtime": 30,
            "max_playtime": 60,
        }
        result = _merge_facts(game, facts)
        # year_published preserved, mechanics filled, designers preserved, publishers filled
        assert result.year_published == 2019
        assert result.mechanics == ["deck-building"]
        assert result.designers == ["Existing Designer"]
        assert result.publishers == ["New Publisher"]
        assert result.min_players == 1
        assert result.max_players == 4
        assert result.min_playtime == 30
        assert result.max_playtime == 60

    def test_merge_original_unchanged(self):
        game = BoardGameContext(
            id="123",
            name="Test Game",
            year_published=None,
            mechanics=[],
        )
        facts = {"year_published": 2020, "mechanics": ["deck-building"]}
        original_year = game.year_published
        original_mechanics = game.mechanics
        _merge_facts(game, facts)
        # Original game should be unchanged (model_copy)
        assert game.year_published == original_year
        assert game.mechanics == original_mechanics


class TestEnrichGameFacts:
    """Test the main enrich_game_facts function."""

    @pytest.mark.asyncio
    async def test_enrich_no_id_returns_unchanged(self):
        game = BoardGameContext(id="", name="Test Game")  # falsy id
        result = await enrich_game_facts(game)
        assert result is game  # Same object returned

    @pytest.mark.asyncio
    async def test_enrich_cache_hit(self, tmp_path):
        game = BoardGameContext(
            id="123",
            name="Test Game",
            year_published=None,
            mechanics=[],
        )
        facts = {"year_published": 2020, "mechanics": ["deck-building"]}
        cache_file = tmp_path / "cache.json"
        _cache_facts("123", facts, cache_file)

        result = await enrich_game_facts(game, cache_path=cache_file)
        assert result.year_published == 2020
        assert result.mechanics == ["deck-building"]

    @pytest.mark.asyncio
    async def test_enrich_bgg_success(self, tmp_path):
        game = BoardGameContext(
            id="167791",
            name="Terraforming Mars",
            year_published=None,
            mechanics=[],
            designers=[],
            publishers=[],
            min_players=None,
            max_players=None,
            min_playtime=None,
            max_playtime=None,
        )

        # Mock BGGClient
        mock_client = AsyncMock(spec=BGGClient)
        mock_client.resolve_game_geekdo = AsyncMock(
            return_value={
                "id": "167791",
                "name": "Terraforming Mars",
                "year_published": 2016,
                "publishers": ["FryxGames"],
                "mechanics": ["Tile Placement", "Hand Management"],
                "designers": ["Jacob Fryxelius"],
                "min_players": 1,
                "max_players": 5,
                "min_playtime": 90,
                "max_playtime": 120,
            }
        )

        cache_file = tmp_path / "cache.json"
        result = await enrich_game_facts(game, bgg_client=mock_client, cache_path=cache_file)

        assert result.year_published == 2016
        assert result.publishers == ["FryxGames"]
        assert result.mechanics == ["Tile Placement", "Hand Management"]
        assert result.designers == ["Jacob Fryxelius"]
        assert result.min_players == 1
        assert result.max_players == 5
        assert result.min_playtime == 90
        assert result.max_playtime == 120

        # Verify cache was written
        mock_client.resolve_game_geekdo.assert_called_once_with("167791")
        cached = _get_cached_facts("167791", cache_file)
        assert cached is not None
        assert cached["year_published"] == 2016

    @pytest.mark.asyncio
    async def test_enrich_bgg_returns_none(self, tmp_path):
        game = BoardGameContext(
            id="999999",
            name="Unknown Game",
            year_published=None,
            mechanics=[],
        )

        mock_client = AsyncMock(spec=BGGClient)
        mock_client.resolve_game_geekdo = AsyncMock(return_value=None)

        cache_file = tmp_path / "cache.json"
        result = await enrich_game_facts(game, bgg_client=mock_client, cache_path=cache_file)

        # Should return unchanged
        assert result.year_published is None
        assert result.mechanics == []

    @pytest.mark.asyncio
    async def test_enrich_bgg_exception_returns_unchanged(self, tmp_path):
        game = BoardGameContext(
            id="123",
            name="Test Game",
            year_published=None,
            mechanics=[],
        )

        mock_client = AsyncMock(spec=BGGClient)
        mock_client.resolve_game_geekdo = AsyncMock(side_effect=Exception("Network error"))

        cache_file = tmp_path / "cache.json"
        result = await enrich_game_facts(game, bgg_client=mock_client, cache_path=cache_file)

        # Should return unchanged on exception
        assert result.year_published is None
        assert result.mechanics == []

    @pytest.mark.asyncio
    async def test_enrich_bgg_client_created_and_closed(self, tmp_path):
        game = BoardGameContext(
            id="123",
            name="Test Game",
            year_published=None,
            mechanics=[],
        )

        with patch("services.game_facts.BGGClient") as mock_client_class:
            mock_client = AsyncMock()
            mock_client.resolve_game_geekdo = AsyncMock(return_value=None)
            mock_client.close = AsyncMock()
            mock_client_class.return_value = mock_client

            cache_file = tmp_path / "cache.json"
            result = await enrich_game_facts(game, cache_path=cache_file)

            mock_client_class.assert_called_once()
            mock_client.close.assert_called_once()
            assert result is game  # Unchanged since resolve returned None

    @pytest.mark.asyncio
    async def test_enrich_no_overwrite_existing_data(self, tmp_path):
        game = BoardGameContext(
            id="167791",
            name="Terraforming Mars",
            year_published=2016,  # Already set
            mechanics=["Tile Placement"],  # Already set
            designers=["Jacob Fryxelius"],  # Already set
            publishers=["FryxGames"],  # Already set
            min_players=1,
            max_players=5,
            min_playtime=90,
            max_playtime=120,
        )

        mock_client = AsyncMock(spec=BGGClient)
        mock_client.resolve_game_geekdo = AsyncMock(
            return_value={
                "id": "167791",
                "name": "Terraforming Mars",
                "year_published": 2020,  # Different!
                "publishers": ["Different Publisher"],
                "mechanics": ["Different Mechanic"],
                "designers": ["Different Designer"],
                "min_players": 2,
                "max_players": 4,
                "min_playtime": 60,
                "max_playtime": 90,
            }
        )

        cache_file = tmp_path / "cache.json"
        result = await enrich_game_facts(game, bgg_client=mock_client, cache_path=cache_file)

        # Original values preserved
        assert result.year_published == 2016
        assert result.mechanics == ["Tile Placement"]
        assert result.designers == ["Jacob Fryxelius"]
        assert result.publishers == ["FryxGames"]
        assert result.min_players == 1
        assert result.max_players == 5
        assert result.min_playtime == 90
        assert result.max_playtime == 120

    @pytest.mark.asyncio
    async def test_enrich_corrupt_cache_file(self, tmp_path):
        """Corrupt cache file should not crash, should fetch from BGG."""
        game = BoardGameContext(
            id="123",
            name="Test Game",
            year_published=None,
            mechanics=[],
        )

        # Create corrupt cache file
        cache_file = tmp_path / "cache.json"
        cache_file.write_text("not valid json")

        mock_client = AsyncMock(spec=BGGClient)
        mock_client.resolve_game_geekdo = AsyncMock(
            return_value={
                "id": "123",
                "name": "Test Game",
                "year_published": 2020,
                "mechanics": ["deck-building"],
            }
        )

        result = await enrich_game_facts(game, bgg_client=mock_client, cache_path=cache_file)

        # Should still work and fetch from BGG
        assert result.year_published == 2020
        assert result.mechanics == ["deck-building"]
        mock_client.resolve_game_geekdo.assert_called_once()
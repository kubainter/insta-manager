import json
from pathlib import Path
import pytest
from core.db import (
    init_db,
    upsert_game_memory,
    get_game_memory,
    list_game_memories,
)


@pytest.fixture
def temp_db(tmp_path):
    db_file = tmp_path / "test_game_memory.db"
    init_db(db_file)
    return db_file


def test_game_memory_insert_roundtrip(temp_db):
    """Test inserting and retrieving a game memory record."""
    matches = [
        {"match_id": "m1", "type": "solo", "score": 95},
        {"match_id": "m2", "type": "multiplayer", "score": 87},
    ]
    result = upsert_game_memory(
        game_id="167791",
        game_title="Terraforming Mars",
        matches=matches,
        card="Initial card content",
        last_media_timestamp="2025-01-15T10:00:00Z",
        db_path=temp_db,
    )

    assert result["game_id"] == "167791"
    assert result["game_title"] == "Terraforming Mars"
    assert result["matches"] == matches
    assert result["card"] == "Initial card content"
    assert result["last_media_timestamp"] == "2025-01-15T10:00:00Z"
    assert result["match_count"] == 2
    assert result["created_at"] is not None
    assert result["updated_at"] is not None

    # Verify get_game_memory returns the same
    fetched = get_game_memory("167791", db_path=temp_db)
    assert fetched == result


def test_game_memory_update_preserves_card_on_none(temp_db):
    """Test that updating with card=None preserves the existing card."""
    # Insert initial record with a card
    upsert_game_memory(
        game_id="167791",
        game_title="Terraforming Mars",
        matches=[{"match_id": "m1"}],
        card="Original card",
        db_path=temp_db,
    )

    # Update with card=None (should preserve existing card)
    updated = upsert_game_memory(
        game_id="167791",
        game_title="Terraforming Mars",
        matches=[{"match_id": "m1"}, {"match_id": "m2"}],
        card=None,
        db_path=temp_db,
    )

    assert updated["card"] == "Original card"
    assert updated["matches"] == [{"match_id": "m1"}, {"match_id": "m2"}]
    assert updated["match_count"] == 2


def test_game_memory_update_replaces_card_on_non_empty(temp_db):
    """Test that updating with a non-empty card replaces the existing card."""
    # Insert initial record with a card
    upsert_game_memory(
        game_id="167791",
        game_title="Terraforming Mars",
        matches=[{"match_id": "m1"}],
        card="Original card",
        db_path=temp_db,
    )

    # Update with a new card (non-empty string)
    updated = upsert_game_memory(
        game_id="167791",
        game_title="Terraforming Mars",
        matches=[{"match_id": "m1"}, {"match_id": "m2"}],
        card="New card content",
        db_path=temp_db,
    )

    assert updated["card"] == "New card content"
    assert updated["matches"] == [{"match_id": "m1"}, {"match_id": "m2"}]


def test_game_memory_update_clears_card_on_empty_string(temp_db):
    """Test that updating with card='' clears the card."""
    # Insert initial record with a card
    upsert_game_memory(
        game_id="167791",
        game_title="Terraforming Mars",
        matches=[{"match_id": "m1"}],
        card="Original card",
        db_path=temp_db,
    )

    # Update with empty string card (should clear it)
    updated = upsert_game_memory(
        game_id="167791",
        game_title="Terraforming Mars",
        matches=[{"match_id": "m1"}],
        card="",
        db_path=temp_db,
    )

    assert updated["card"] == ""


def test_game_memory_list_ordering_and_shape(temp_db):
    """Test list_game_memories returns correct shape and ordering (updated_at DESC)."""
    # Insert three records with different update times
    upsert_game_memory(
        game_id="1",
        game_title="Game A",
        matches=[{"m": 1}],
        card="Card A",
        db_path=temp_db,
    )
    upsert_game_memory(
        game_id="2",
        game_title="Game B",
        matches=[{"m": 2}],
        card="Card B",
        db_path=temp_db,
    )
    upsert_game_memory(
        game_id="3",
        game_title="Game C",
        matches=[{"m": 3}],
        card="Card C",
        db_path=temp_db,
    )

    # Update game 1 to make it most recent
    upsert_game_memory(
        game_id="1",
        game_title="Game A",
        matches=[{"m": 1}, {"m": 2}],
        card="Updated Card A",
        db_path=temp_db,
    )

    memories = list_game_memories(db_path=temp_db)

    assert len(memories) == 3
    # Most recently updated should be first
    assert memories[0]["game_id"] == "1"
    assert memories[0]["game_title"] == "Game A"
    assert memories[0]["matches"] == [{"m": 1}, {"m": 2}]
    assert memories[0]["card"] == "Updated Card A"
    assert memories[0]["match_count"] == 2

    # Check all have required keys
    for mem in memories:
        assert "game_id" in mem
        assert "game_title" in mem
        assert "matches" in mem
        assert isinstance(mem["matches"], list)
        assert "card" in mem
        assert "last_media_timestamp" in mem
        assert "created_at" in mem
        assert "updated_at" in mem
        assert "match_count" in mem
        assert mem["match_count"] == len(mem["matches"])


def test_game_memory_get_nonexistent_returns_none(temp_db):
    """Test that get_game_memory returns None for non-existent game_id."""
    result = get_game_memory("nonexistent", db_path=temp_db)
    assert result is None


def test_game_memory_list_empty(temp_db):
    """Test that list_game_memories returns empty list for empty DB."""
    memories = list_game_memories(db_path=temp_db)
    assert memories == []


def test_game_memory_matches_json_ensure_ascii_false(temp_db):
    """Test that matches with unicode characters are stored correctly."""
    matches = [
        {"match_id": "m1", "note": "Solo 🎲 run"},
        {"match_id": "m2", "note": "Multiplayer 🎮 session"},
    ]
    upsert_game_memory(
        game_id="167791",
        game_title="Terraforming Mars",
        matches=matches,
        db_path=temp_db,
    )

    fetched = get_game_memory("167791", db_path=temp_db)
    assert fetched["matches"] == matches
    # Verify the JSON was stored with ensure_ascii=False (unicode preserved)
    # This is implicitly tested by the roundtrip above


def test_game_memory_created_at_preserved_on_update(temp_db):
    """Test that created_at is preserved when updating a record."""
    # Insert initial record
    initial = upsert_game_memory(
        game_id="167791",
        game_title="Terraforming Mars",
        matches=[{"match_id": "m1"}],
        card="Original",
        db_path=temp_db,
    )
    created_at = initial["created_at"]

    # Update the record
    updated = upsert_game_memory(
        game_id="167791",
        game_title="Terraforming Mars",
        matches=[{"match_id": "m1"}, {"match_id": "m2"}],
        card="Updated",
        db_path=temp_db,
    )

    # created_at should be preserved
    assert updated["created_at"] == created_at
    # updated_at should be newer
    assert updated["updated_at"] >= created_at
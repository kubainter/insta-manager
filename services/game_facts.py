"""Game facts enrichment service using BGG geekdo API with caching."""
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from contracts.llm_copywriter import BoardGameContext
from services.bgg import BGGClient


CACHE_DIR = Path("data")
CACHE_FILE = CACHE_DIR / "game_facts_cache.json"
DEFAULT_TTL_HOURS = 24


def _get_ttl_hours() -> int:
    """Get cache TTL from environment variable, default 24 hours."""
    try:
        return int(os.environ.get("GAME_FACTS_CACHE_TTL_H", DEFAULT_TTL_HOURS))
    except ValueError:
        return DEFAULT_TTL_HOURS


def _load_cache(cache_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load cache from JSON file, return empty dict on any error."""
    path = cache_path or CACHE_FILE
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except (json.JSONDecodeError, OSError, TypeError):
        pass
    return {}


def _save_cache(cache: Dict[str, Any], cache_path: Optional[Path] = None) -> None:
    """Save cache to JSON file, silently ignore errors."""
    path = cache_path or CACHE_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _is_cache_valid(entry: Dict[str, Any], ttl_hours: int) -> bool:
    """Check if cache entry is still valid based on TTL."""
    try:
        timestamp = entry.get("timestamp", 0)
        if not isinstance(timestamp, (int, float)):
            return False
        age_hours = (time.time() - timestamp) / 3600
        return age_hours < ttl_hours
    except (TypeError, ValueError):
        return False


def _get_cached_facts(game_id: str, cache_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Get cached facts for a game ID if valid."""
    cache = _load_cache(cache_path)
    ttl_hours = _get_ttl_hours()
    entry = cache.get(game_id)
    if entry and _is_cache_valid(entry, ttl_hours):
        return entry.get("facts")
    return None


def _cache_facts(game_id: str, facts: Dict[str, Any], cache_path: Optional[Path] = None) -> None:
    """Cache facts for a game ID with current timestamp."""
    cache = _load_cache(cache_path)
    cache[game_id] = {
        "timestamp": time.time(),
        "facts": facts,
    }
    _save_cache(cache, cache_path)


def _is_missing_or_empty(value: Any) -> bool:
    """Check if a value is missing (None) or empty (empty list/string)."""
    if value is None:
        return True
    if isinstance(value, (list, str)) and len(value) == 0:
        return True
    return False


def _merge_facts(game: BoardGameContext, facts: Dict[str, Any]) -> BoardGameContext:
    """Merge facts into game, only filling missing/empty fields."""
    # Create a copy to avoid mutating the original
    updated = game.model_copy(deep=True)

    # Fields that can be populated from geekdo response
    field_mapping = {
        "year_published": "year_published",
        "publishers": "publishers",
        "mechanics": "mechanics",
        "designers": "designers",
        "min_players": "min_players",
        "max_players": "max_players",
        "min_playtime": "min_playtime",
        "max_playtime": "max_playtime",
    }

    for game_field, fact_field in field_mapping.items():
        current_value = getattr(updated, game_field)
        if _is_missing_or_empty(current_value):
            fact_value = facts.get(fact_field)
            if not _is_missing_or_empty(fact_value):
                setattr(updated, game_field, fact_value)

    return updated


async def enrich_game_facts(
    game: BoardGameContext,
    bgg_client: Optional[BGGClient] = None,
    cache_path: Optional[Path] = None,
) -> BoardGameContext:
    """
    Enrich a BoardGameContext with missing facts from BGG geekdo API.

    Only fills fields that are missing or empty (None, empty list, empty string).
    Never overwrites existing shelf data.
    Uses cache with TTL from GAME_FACTS_CACHE_TTL_H env (default 24h).
    Returns input unchanged on any error (cache corruption, network, client errors).
    """
    # If no ID, nothing to enrich
    if not game.id:
        return game

    # Check cache first
    cached_facts = _get_cached_facts(game.id, cache_path)
    if cached_facts:
        return _merge_facts(game, cached_facts)

    # Need to fetch from BGG
    client = bgg_client
    should_close = False
    try:
        if client is None:
            client = BGGClient()
            should_close = True

        facts = await client.resolve_game_geekdo(game.id)
        if facts:
            # Cache successful result
            _cache_facts(game.id, facts, cache_path)
            return _merge_facts(game, facts)

    except Exception:
        # Any error (network, client, etc.) - return input unchanged
        pass
    finally:
        if should_close and client:
            try:
                await client.close()
            except Exception:
                pass

    return game
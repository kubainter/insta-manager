from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.db import (
    DEFAULT_DB_PATH,
    get_publisher_by_name,
    upsert_publisher_map,
)
from core.models import PublisherMap, PublisherMapCreate

KNOWN_PUBLISHERS: Dict[str, Tuple[str, bool]] = {
    # BGG publisher name -> (Instagram handle, is_verified)
    "Awaken Realms": ("@awakenrealms", True),
    "Awaken Realms Lite": ("@awakenrealms", True),
    "Portal Games": ("@portalgamespl", True),
    "Rebel": ("@wydawnictworebel", True),
    "Rebel Studio": ("@wydawnictworebel", True),
    "Galakta": ("@galaktagames", True),
    "Lucky Duck Games": ("@luckyduckgames_pl", True),
    "Czacha Games": ("@czachagames", True),
    "PHALANX": ("@phalanx.games", True),
    "Phalanx Games": ("@phalanx.games", True),
    "Stonemaier Games": ("@stonemaiergames", True),
    "Roxley": ("@roxleygames", True),
    "Greater Than Games": ("@greaterthangames", True),
    "Dire Wolf": ("@direwolfdigital", True),
    "Dire Wolf Digital": ("@direwolfdigital", True),
    "FryxGames": ("@fryxgames", True),
    "Feuerland Spiele": ("@feuerlandspiele", True),
    "Capstone Games": ("@capstone_games", True),
    "Days of Wonder": ("@daysofwonder_official", True),
    "Lacerta": ("@lacertapl", True),
    "Pegasus Spiele": ("@pegasusspiele", True),
    "Ravensburger": ("@ravensburgerglobal", True),
    "Asmodee": ("@asmodee", True),
    "Horrible Guild": ("@horribleguild", True),
    "CMON": ("@cmonboardgames", True),
    "Lookout Games": ("@lookoutgames", True),
}


def guess_instagram_handle(bgg_name: str) -> str:
    """Generates an intelligent heuristic guess for an Instagram handle."""
    clean = bgg_name.strip()
    # Remove corporate suffixes
    clean = re.sub(r"\b(Inc|LLC|Ltd|Sp\. z o\.o\.|GmbH|Games|Wydawnictwo|Spiele)\b", "", clean, flags=re.IGNORECASE)
    # Remove non-alphanumerics
    clean = re.sub(r"[^\w]", "", clean).lower()
    if not clean:
        clean = "boardgame"
    return f"@{clean}"


def seed_default_publishers(db_path: Path | str = DEFAULT_DB_PATH) -> int:
    """Seeds default known publishers into the database."""
    count = 0
    for name, (handle, verified) in KNOWN_PUBLISHERS.items():
        existing = get_publisher_by_name(name, db_path=db_path)
        if not existing:
            upsert_publisher_map(
                PublisherMapCreate(
                    bgg_publisher_name=name,
                    ig_handle=handle,
                    is_verified=verified,
                    notes="Preloaded default publisher",
                ),
                db_path=db_path,
            )
            count += 1
    return count


def resolve_publisher_tag(bgg_name: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[str]:
    """
    Returns verified Instagram handle for the publisher, or None if unverified.
    If the publisher is new, registers an unverified suggested handle for human review.
    """
    clean_name = bgg_name.strip()
    if not clean_name:
        return None

    entry = get_publisher_by_name(clean_name, db_path=db_path)
    if entry:
        return entry.ig_handle if entry.is_verified else None

    # New publisher: guess handle and store as unverified
    guessed_handle = guess_instagram_handle(clean_name)
    upsert_publisher_map(
        PublisherMapCreate(
            bgg_publisher_name=clean_name,
            ig_handle=guessed_handle,
            is_verified=False,
            notes="Auto-discovered. Pending human verification.",
        ),
        db_path=db_path,
    )
    return None


def sync_publishers_from_games(games: List[BoardGame], db_path: Path | str = DEFAULT_DB_PATH) -> int:
    """Discovers all publishers in a list of games and ensures entries exist in publishers_map."""
    seed_default_publishers(db_path)
    discovered = 0
    for game in games:
        for pub in game.publishers:
            if not pub.strip():
                continue
            existing = get_publisher_by_name(pub.strip(), db_path=db_path)
            if not existing:
                guess = guess_instagram_handle(pub.strip())
                upsert_publisher_map(
                    PublisherMapCreate(
                        bgg_publisher_name=pub.strip(),
                        ig_handle=guess,
                        is_verified=False,
                        notes=f"Discovered from game: {game.name}",
                    ),
                    db_path=db_path,
                )
                discovered += 1
    return discovered

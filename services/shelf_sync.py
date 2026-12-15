"""
Shelf sync — the BGG collection CSV is the source of truth for board_games.

The file lives at SHELF_CSV_PATH (default data/bgg_collection.csv). Two ways
in: drop/overwrite the file directly (the scheduler watches mtime and re-syncs
on change), or upload via POST /api/collection/upload-csv (which also writes
the file to that path). Both funnel into sync_collection_csv, so the shelf
re-parses idempotently — expansion flags refresh whenever the heuristic or
the file changes, with no API dependency.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from core.bgg_csv_parser import parse_bgg_csv
from core.db import (
    DEFAULT_DB_PATH,
    list_games_missing_subtype,
    set_game_subtype,
    upsert_board_game,
)
from core.publishers import sync_publishers_from_games

logger = logging.getLogger(__name__)

SHELF_CSV_PATH = Path(os.getenv("SHELF_CSV_PATH", "data/bgg_collection.csv"))


def sync_collection_csv(
    csv_path: Path | str = SHELF_CSV_PATH,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    """
    Parses the collection CSV and upserts every row into board_games.
    Returns the number of imported games; 0 when the file is missing/empty
    or unparsable (a bad drop must never wipe the shelf).
    """
    path = Path(csv_path)
    if not path.exists():
        return 0
    games = parse_bgg_csv(path)
    if not games:
        logger.warning(f"Shelf CSV {path} parsed to 0 games — skipping sync.")
        return 0
    for g in games:
        upsert_board_game(g, db_path=db_path)
    sync_publishers_from_games(games, db_path=db_path)
    logger.info(f"Shelf synced from {path}: {len(games)} games.")
    return len(games)


async def verify_shelf_subtypes(bgg_client, db_path: Path | str = DEFAULT_DB_PATH) -> int:
    """
    Backfills the authoritative bgg_subtype via the geekdo JSON API (no BGG
    application token needed) for every shelf game that lacks one. The CSV
    heuristic is only a guess — once a subtype is stored, upsert_board_game
    preserves the authoritative is_expansion flag on later re-syncs.
    """
    missing = list_games_missing_subtype(db_path)
    updated = 0
    for gid in missing:
        subtype = await bgg_client.get_subtype_geekdo(gid)
        if subtype:
            set_game_subtype(gid, subtype, db_path=db_path)
            updated += 1
    if updated:
        logger.info(f"Verified BGG subtype for {updated}/{len(missing)} shelf games.")
    return updated


class ShelfCsvWatcher:
    """
    mtime-based watcher polled from the scheduler tick — a new CSV file (or
    an overwrite) triggers a re-sync; absence is ignored silently.
    """

    def __init__(
        self,
        csv_path: Path | str = SHELF_CSV_PATH,
        db_path: Path | str = DEFAULT_DB_PATH,
    ):
        self.csv_path = Path(csv_path)
        self.db_path = db_path
        self._last_mtime: Optional[float] = None
        self._failed_mtime: Optional[float] = None

    def mark_seen(self) -> None:
        """Records current mtime so the next check() won't re-sync (used by the
        upload endpoint, which already synced the file it just wrote)."""
        try:
            self._last_mtime = self.csv_path.stat().st_mtime
            self._failed_mtime = None
        except OSError:
            pass

    def check(self) -> int:
        """Re-syncs when the file changed since last check. Returns game count or 0."""
        try:
            mtime = self.csv_path.stat().st_mtime
        except OSError:
            self._last_mtime = None
            return 0
        if self._last_mtime == mtime:
            return 0
        # A file that fails once is skipped until it changes again — but a
        # mid-write partial file gets ONE retry on the next tick in case the
        # writer already finished without bumping mtime (same-second write).
        if self._failed_mtime == mtime:
            self._last_mtime = mtime
            return 0
        synced = sync_collection_csv(self.csv_path, self.db_path)
        if synced:
            self._last_mtime = mtime
            self._failed_mtime = None
        else:
            self._failed_mtime = mtime
        return synced

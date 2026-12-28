from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from uuid import uuid4

from core.models import (
    BoardGame,
    ContentCandidate,
    KanbanCard,
    KanbanCardCreate,
    KanbanCardUpdate,
    KanbanStatus,
    PersonaBrief,
    PersonaSuggestion,
    PersonaVersion,
    Post,
    PostAuditEvent,
    PostCreate,
    PostUpdate,
    PublisherMap,
    PublisherMapCreate,
    PublisherMapUpdate,
    SecurityAuditEvent,
    Signature,
    SignatureCreate,
    SignatureUpdate,
    utc_now_iso,
)

# PUBLISHER_DB overrides the database location — tests and E2E set it to a
# throwaway file so they never touch the production publisher.db.
DEFAULT_DB_PATH = Path(os.getenv("PUBLISHER_DB", "publisher.db"))


def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def db_session(db_path: Path | str = DEFAULT_DB_PATH) -> Generator[sqlite3.Connection, None, None]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    with db_session(db_path) as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS board_games (
            id              TEXT PRIMARY KEY,
            name            TEXT NOT NULL,
            year_published  INTEGER,
            image_url       TEXT,
            image_local_path TEXT,
            thumbnail_url   TEXT,
            min_players     INTEGER,
            max_players     INTEGER,
            playing_time    INTEGER,
            rating_avg      REAL,
            user_rating     REAL,
            rating_std      REAL,
            weight          REAL,
            users_rated     INTEGER,
            categories      TEXT,
            mechanics       TEXT,
            publishers      TEXT,
            description     TEXT,
            is_expansion    INTEGER NOT NULL DEFAULT 0,
            bgg_subtype     TEXT,
            last_posted_at  TEXT,
            cached_at       TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS kanban_cards (
            id              TEXT PRIMARY KEY,
            title           TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'ideas' 
                            CHECK (status IN ('ideas','preparing','studio','approved','scheduled','published','archived')),
            column_order    INTEGER NOT NULL DEFAULT 0,
            board_game_id   TEXT REFERENCES board_games(id) ON DELETE SET NULL,
            game_ref        TEXT,
            content_angle   TEXT,
            angle_ref       TEXT,
            media_format    TEXT,
            recommended_format TEXT,
            graphic_hook    TEXT,
            scheduled_for   TEXT,
            postpone_count  INTEGER NOT NULL DEFAULT 0,
            created_at      TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS posts (
            id                TEXT PRIMARY KEY,
            kanban_card_id    TEXT NOT NULL REFERENCES kanban_cards(id) ON DELETE CASCADE,
            platform          TEXT NOT NULL DEFAULT 'instagram' CHECK (platform IN ('instagram','tiktok','both')),
            publish_targets   TEXT NOT NULL DEFAULT '["instagram"]',
            caption           TEXT,
            draft_notes       TEXT,
            generated_caption TEXT,
            generated_caption_snapshot TEXT,
            hook_type         TEXT,
            persona_version   INTEGER,
            copy_engine       TEXT,
            media_paths       TEXT,
            thumbnail_url     TEXT,
            is_approved       INTEGER NOT NULL DEFAULT 0,
            published_at      TEXT,
            bgg_hotness_rank  INTEGER,
            created_at        TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS publishers_map (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            bgg_publisher_name TEXT NOT NULL UNIQUE,
            ig_handle          TEXT NOT NULL,
            is_verified        INTEGER NOT NULL DEFAULT 0,
            notes              TEXT,
            created_at         TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at         TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS signatures (
            id          TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            content     TEXT NOT NULL,
            kind        TEXT NOT NULL DEFAULT 'caption',
            is_default  INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS idea_suggestions (
            id              TEXT PRIMARY KEY,   -- source_ref: 'hot:<bggid>' | 'gem:<bggid>' | 'rss:<guid>' | 'gf:<urlName>'
            game_id         TEXT,
            game_name       TEXT,
            title           TEXT,
            trigger_type    TEXT,
            kanban_card_id  TEXT,               -- NULL until populate-ideas materializes a card
            created_at      TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS content_candidates (
            id                        TEXT PRIMARY KEY,
            source_type               TEXT NOT NULL,
            source_ref                TEXT NOT NULL,
            source_url                TEXT,
            title                     TEXT NOT NULL,
            evidence_json             TEXT NOT NULL DEFAULT '[]',
            game_id                   TEXT,
            game_name                 TEXT,
            relation_to_shelf         TEXT NOT NULL DEFAULT 'external',
            suggested_angle           TEXT,
            urgency                   TEXT NOT NULL DEFAULT 'medium',
            confidence_score          REAL NOT NULL DEFAULT 0.5,
            novelty                   REAL NOT NULL DEFAULT 0.5,
            editorial_priority        INTEGER NOT NULL DEFAULT 0,
            time_sensitivity          TEXT NOT NULL DEFAULT 'timely_7d',
            media_availability        TEXT,
            media_format              TEXT,
            source_format_hint        TEXT,
            shelf_context_json        TEXT NOT NULL DEFAULT '{}',
            dedupe_key                TEXT NOT NULL UNIQUE,
            cluster_id                TEXT,
            status                    TEXT NOT NULL DEFAULT 'new',
            source_published_at       TEXT,
            last_verified_at          TEXT,
            expires_at                TEXT,
            defer_until               TEXT,
            evidence_request          TEXT,
            evidence_owner            TEXT,
            evidence_due_at           TEXT,
            rejection_reason          TEXT,
            decision_note             TEXT,
            decided_by                TEXT,
            decided_at                TEXT,
            promoted_card_id          TEXT,
            merged_into_candidate_id  TEXT,
            created_at                TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at                TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS social_accounts (
            id                   TEXT PRIMARY KEY,
            provider             TEXT NOT NULL UNIQUE
                                 CHECK (provider IN ('instagram','facebook_page','threads')),
            external_account_id  TEXT,
            username             TEXT,
            access_token_enc     TEXT,
            refresh_token_enc    TEXT,
            token_type           TEXT,
            scopes_json          TEXT,
            expires_at           TEXT,
            refresh_after        TEXT,
            last_refresh_at      TEXT,
            status               TEXT NOT NULL DEFAULT 'unconfigured'
                                 CHECK (status IN ('active','refresh_needed','revoked','expired','unconfigured')),
            last_error           TEXT,
            created_at           TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at           TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS game_memory (
            game_id              TEXT PRIMARY KEY,
            game_title           TEXT NOT NULL,
            matches_json         TEXT NOT NULL DEFAULT '[]',
            card                 TEXT,
            last_media_timestamp TEXT,
            created_at           TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at           TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE INDEX IF NOT EXISTS idx_kanban_status ON kanban_cards(status);
        CREATE INDEX IF NOT EXISTS idx_kanban_scheduled ON kanban_cards(scheduled_for);
        CREATE TABLE IF NOT EXISTS post_comments (
            id TEXT PRIMARY KEY,
            post_id TEXT NOT NULL,
            media_id TEXT NOT NULL,
            comment_id TEXT NOT NULL UNIQUE,
            username TEXT,
            text TEXT,
            timestamp TEXT,
            is_read INTEGER DEFAULT 0,
            replied INTEGER DEFAULT 0,
            reply_comment_id TEXT,
            created_at TEXT
        );

        CREATE TABLE IF NOT EXISTS post_metrics_snapshots (
            id TEXT PRIMARY KEY,
            post_id TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            like_count INTEGER DEFAULT 0,
            comments_count INTEGER DEFAULT 0,
            saved_count INTEGER,
            shares_count INTEGER,
            reach INTEGER,
            impressions INTEGER
        );

        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_posts_kanban ON posts(kanban_card_id);
        CREATE INDEX IF NOT EXISTS idx_post_comments_post ON post_comments(post_id, is_read);
        CREATE INDEX IF NOT EXISTS idx_metrics_post ON post_metrics_snapshots(post_id, captured_at);
        CREATE INDEX IF NOT EXISTS idx_board_games_name ON board_games(name);
        CREATE INDEX IF NOT EXISTS idx_publishers_bgg ON publishers_map(bgg_publisher_name);
        CREATE INDEX IF NOT EXISTS idx_signatures_kind ON signatures(kind);
        CREATE INDEX IF NOT EXISTS idx_candidates_status_created ON content_candidates(status, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_candidates_relation ON content_candidates(relation_to_shelf);
        CREATE INDEX IF NOT EXISTS idx_candidates_source ON content_candidates(source_type);
        CREATE INDEX IF NOT EXISTS idx_candidates_defer ON content_candidates(defer_until);
        CREATE INDEX IF NOT EXISTS idx_candidates_promoted_card ON content_candidates(promoted_card_id);
        """)

        # Lightweight migrations for existing databases
        post_cols = {r["name"] for r in conn.execute("PRAGMA table_info(posts)").fetchall()}
        if "publish_targets" not in post_cols:
            conn.execute("ALTER TABLE posts ADD COLUMN publish_targets TEXT NOT NULL DEFAULT '[\"instagram\"]'")
        for col in ("external_id", "permalink", "insights_json", "scheduled_for", "publish_error", "threads_caption", "publish_status", "first_comment", "last_container_id"):
            if col not in post_cols:
                conn.execute(f"ALTER TABLE posts ADD COLUMN {col} TEXT")
        if "publish_attempts" not in post_cols:
            conn.execute("ALTER TABLE posts ADD COLUMN publish_attempts INTEGER NOT NULL DEFAULT 0")

        game_cols = {r["name"] for r in conn.execute("PRAGMA table_info(board_games)").fetchall()}
        if "is_expansion" not in game_cols:
            conn.execute("ALTER TABLE board_games ADD COLUMN is_expansion INTEGER NOT NULL DEFAULT 0")
        if "bgg_subtype" not in game_cols:
            conn.execute("ALTER TABLE board_games ADD COLUMN bgg_subtype TEXT")
        if "user_rating" not in game_cols:
            conn.execute("ALTER TABLE board_games ADD COLUMN user_rating REAL")

        publisher_cols = {r["name"] for r in conn.execute("PRAGMA table_info(publishers_map)").fetchall()}
        if "threads_handle" not in publisher_cols:
            conn.execute("ALTER TABLE publishers_map ADD COLUMN threads_handle TEXT")

        card_cols = {r["name"] for r in conn.execute("PRAGMA table_info(kanban_cards)").fetchall()}
        if "game_ref" not in card_cols:
            conn.execute("ALTER TABLE kanban_cards ADD COLUMN game_ref TEXT")
        for col in ("content_angle", "angle_ref", "media_format", "recommended_format", "graphic_hook"):
            if col not in card_cols:
                conn.execute(f"ALTER TABLE kanban_cards ADD COLUMN {col} TEXT")
        for col in ("rejection_reason", "rejection_note", "rejected_at", "rejected_by"):
            if col not in card_cols:
                conn.execute(f"ALTER TABLE kanban_cards ADD COLUMN {col} TEXT")

        post_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(posts)").fetchall()
        }
        for col, ddl in (
            ("is_test", "INTEGER DEFAULT 0"),
            ("handoff_state", "TEXT"),
            ("operator_note", "TEXT"),
            ("operator_note_author", "TEXT"),
            ("operator_note_at", "TEXT"),
            ("persona_version", "INTEGER"),
            ("copy_engine", "TEXT"),
            ("generated_caption_snapshot", "TEXT"),
            ("caption_version", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in post_cols:
                conn.execute(f"ALTER TABLE posts ADD COLUMN {col} {ddl}")

        conn.execute("""
        CREATE TABLE IF NOT EXISTS post_audit_log (
            id TEXT PRIMARY KEY,
            post_id TEXT NOT NULL,
            card_id TEXT,
            actor_role TEXT NOT NULL,
            action TEXT NOT NULL,
            changed_fields_json TEXT NOT NULL DEFAULT '[]',
            before_json TEXT NOT NULL DEFAULT '{}',
            after_json TEXT NOT NULL DEFAULT '{}',
            client_ip TEXT,
            created_at TEXT NOT NULL
        );
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_post_created "
            "ON post_audit_log(post_id, created_at DESC);"
        )

        conn.execute("""
        CREATE TABLE IF NOT EXISTS persona_versions (
            id TEXT PRIMARY KEY,
            version_no INTEGER NOT NULL UNIQUE,
            status TEXT NOT NULL CHECK (status IN ('candidate','active','superseded','rejected')),
            profile_json TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            parent_version_no INTEGER,
            source_type TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT 'system',
            note TEXT,
            created_at TEXT NOT NULL,
            activated_at TEXT
        );
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_persona_versions_status "
            "ON persona_versions(status);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_persona_versions_version_no "
            "ON persona_versions(version_no);"
        )

        conn.execute("""
        CREATE TABLE IF NOT EXISTS persona_briefs (
            id TEXT PRIMARY KEY,
            persona_version_no INTEGER NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('draft','approved','superseded')),
            brief_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            approved_at TEXT
        );
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_persona_briefs_version_status "
            "ON persona_briefs(persona_version_no, status);"
        )

        conn.execute("""
        CREATE TABLE IF NOT EXISTS persona_suggestions (
            id TEXT PRIMARY KEY,
            base_version_no INTEGER NOT NULL,
            patch_json TEXT NOT NULL DEFAULT '{}',
            rationale TEXT NOT NULL DEFAULT '',
            evidence_json TEXT NOT NULL DEFAULT '[]',
            flags_json TEXT NOT NULL DEFAULT '[]',
            payload_hash TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending','accepted','rejected','conflicted')),
            created_by TEXT NOT NULL CHECK (created_by IN ('agent','admin')),
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            review_note TEXT,
            resolution_version_no INTEGER
        );
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_persona_suggestions_status_created "
            "ON persona_suggestions(status, created_at);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_persona_suggestions_payload_hash "
            "ON persona_suggestions(payload_hash);"
        )

        conn.execute("""
        CREATE TABLE IF NOT EXISTS security_audit_log (
            id TEXT PRIMARY KEY,
            actor_role TEXT NOT NULL,
            auth_method TEXT,
            action TEXT NOT NULL,
            object_type TEXT,
            object_ref TEXT,
            client_ip TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_security_audit_action_created "
            "ON security_audit_log(action, created_at);"
        )


# ==========================================
# Board Games CRUD
# ==========================================

def upsert_board_game(game: BoardGame, db_path: Path | str = DEFAULT_DB_PATH) -> BoardGame:
    with db_session(db_path) as conn:
        conn.execute("""
        INSERT INTO board_games (
            id, name, year_published, image_url, image_local_path, thumbnail_url,
            min_players, max_players, playing_time, rating_avg, user_rating, rating_std, weight,
            users_rated, categories, mechanics, publishers, description, is_expansion, bgg_subtype, last_posted_at, cached_at
        ) VALUES (
            :id, :name, :year_published, :image_url, :image_local_path, :thumbnail_url,
            :min_players, :max_players, :playing_time, :rating_avg, :user_rating, :rating_std, :weight,
            :users_rated, :categories, :mechanics, :publishers, :description, :is_expansion, :bgg_subtype, :last_posted_at, :cached_at
        ) ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            year_published = coalesce(excluded.year_published, board_games.year_published),
            image_url = coalesce(excluded.image_url, board_games.image_url),
            image_local_path = coalesce(excluded.image_local_path, board_games.image_local_path),
            thumbnail_url = coalesce(excluded.thumbnail_url, board_games.thumbnail_url),
            min_players = coalesce(excluded.min_players, board_games.min_players),
            max_players = coalesce(excluded.max_players, board_games.max_players),
            playing_time = coalesce(excluded.playing_time, board_games.playing_time),
            rating_avg = coalesce(excluded.rating_avg, board_games.rating_avg),
            user_rating = coalesce(excluded.user_rating, board_games.user_rating),
            rating_std = coalesce(excluded.rating_std, board_games.rating_std),
            weight = coalesce(excluded.weight, board_games.weight),
            users_rated = coalesce(excluded.users_rated, board_games.users_rated),
            categories = excluded.categories,
            mechanics = excluded.mechanics,
            publishers = excluded.publishers,
            description = coalesce(excluded.description, board_games.description),
            -- A verified bgg_subtype wins over the CSV name heuristic; once
            -- known, re-syncs keep the authoritative flag.
            is_expansion = CASE
                WHEN excluded.bgg_subtype IS NOT NULL
                    THEN CASE WHEN excluded.bgg_subtype = 'boardgameexpansion' THEN 1 ELSE 0 END
                WHEN board_games.bgg_subtype IS NOT NULL
                    THEN board_games.is_expansion
                ELSE excluded.is_expansion
            END,
            bgg_subtype = coalesce(excluded.bgg_subtype, board_games.bgg_subtype),
            last_posted_at = coalesce(excluded.last_posted_at, board_games.last_posted_at),
            cached_at = excluded.cached_at
        """, {
            "id": game.id,
            "name": game.name,
            "year_published": game.year_published,
            "image_url": game.image_url,
            "image_local_path": game.image_local_path,
            "thumbnail_url": game.thumbnail_url,
            "min_players": game.min_players,
            "max_players": game.max_players,
            "playing_time": game.playing_time,
            "rating_avg": game.rating_avg,
            "user_rating": game.user_rating,
            "rating_std": game.rating_std,
            "weight": game.weight,
            "users_rated": game.users_rated,
            "categories": json.dumps(game.categories, ensure_ascii=False),
            "mechanics": json.dumps(game.mechanics, ensure_ascii=False),
            "publishers": json.dumps(game.publishers, ensure_ascii=False),
            "description": game.description,
            "is_expansion": 1 if game.is_expansion else 0,
            "bgg_subtype": game.bgg_subtype,
            "last_posted_at": game.last_posted_at,
            "cached_at": game.cached_at,
        })
    return game


def list_games_missing_subtype(db_path: Path | str = DEFAULT_DB_PATH) -> List[str]:
    """Board-game ids that never got an authoritative BGG subtype."""
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT id FROM board_games WHERE bgg_subtype IS NULL"
        ).fetchall()
        return [r["id"] for r in rows]


def set_game_subtype(
    game_id: str,
    subtype: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Stores the authoritative BGG subtype and derives is_expansion from it."""
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE board_games SET bgg_subtype = ?, is_expansion = ? WHERE id = ?",
            (subtype, 1 if subtype == "boardgameexpansion" else 0, game_id),
        )


def get_board_game(game_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[BoardGame]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM board_games WHERE id = ?", (game_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        return BoardGame(**d)


def list_board_games(limit: int = 200, db_path: Path | str = DEFAULT_DB_PATH) -> List[BoardGame]:
    with db_session(db_path) as conn:
        rows = conn.execute("SELECT * FROM board_games ORDER BY name ASC LIMIT ?", (limit,)).fetchall()
        return [BoardGame(**dict(r)) for r in rows]


def search_board_games(query: str, db_path: Path | str = DEFAULT_DB_PATH) -> List[BoardGame]:
    like_query = f"%{query}%"
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM board_games WHERE name LIKE ? OR description LIKE ? ORDER BY name ASC LIMIT 50",
            (like_query, like_query),
        ).fetchall()
        return [BoardGame(**dict(r)) for r in rows]


def update_game_last_posted(game_id: str, timestamp: Optional[str] = None, db_path: Path | str = DEFAULT_DB_PATH) -> None:
    ts = timestamp or datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute("UPDATE board_games SET last_posted_at = ? WHERE id = ?", (ts, game_id))


# ==========================================
# Kanban Cards CRUD
# ==========================================

def create_card(card_in: KanbanCardCreate, db_path: Path | str = DEFAULT_DB_PATH) -> KanbanCard:
    now = utc_now_iso()
    card_id = uuid4().hex
    with db_session(db_path) as conn:
        # Determine next column_order
        row = conn.execute(
            "SELECT coalesce(MAX(column_order), -1) + 1 AS next_order FROM kanban_cards WHERE status = ?",
            (card_in.status,)
        ).fetchone()
        next_order = row["next_order"] if row else 0

        conn.execute("""
        INSERT INTO kanban_cards (id, title, status, column_order, board_game_id, content_angle, angle_ref, media_format, recommended_format, graphic_hook, scheduled_for, postpone_count, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
        """, (card_id, card_in.title, card_in.status, next_order, card_in.board_game_id, card_in.content_angle, card_in.angle_ref, card_in.media_format, card_in.recommended_format, card_in.graphic_hook, card_in.scheduled_for, now, now))

    return get_card(card_id, db_path=db_path)  # type: ignore


def get_card(card_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[KanbanCard]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM kanban_cards WHERE id = ?", (card_id,)).fetchone()
        if not row:
            return None
        return KanbanCard(**dict(row))


def list_cards(status: Optional[KanbanStatus] = None, db_path: Path | str = DEFAULT_DB_PATH) -> List[KanbanCard]:
    with db_session(db_path) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM kanban_cards WHERE status = ? ORDER BY column_order ASC, created_at DESC",
                (status,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM kanban_cards ORDER BY column_order ASC, created_at DESC"
            ).fetchall()
        return [KanbanCard(**dict(r)) for r in rows]


def update_card(card_id: str, card_update: KanbanCardUpdate, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[KanbanCard]:
    existing = get_card(card_id, db_path)
    if not existing:
        return None

    update_dict = card_update.model_dump(exclude_unset=True)
    update_dict.pop("draft_notes", None)
    if not update_dict:
        return existing

    update_dict["updated_at"] = utc_now_iso()
    clauses = [f"{k} = :{k}" for k in update_dict.keys()]
    params = dict(update_dict)
    params["id"] = card_id

    with db_session(db_path) as conn:
        conn.execute(f"UPDATE kanban_cards SET {', '.join(clauses)} WHERE id = :id", params)

    return get_card(card_id, db_path)


def delete_card(card_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> bool:
    with db_session(db_path) as conn:
        cur = conn.execute("DELETE FROM kanban_cards WHERE id = ?", (card_id,))
        return cur.rowcount > 0


def reject_card(
    card_id: str,
    reason: str,
    note: Optional[str],
    actor_role: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[KanbanCard]:
    """Plan 070: moves a card into the rejected lane (stored as 'archived')."""
    now = utc_now_iso()
    with db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE kanban_cards SET status = 'archived', rejection_reason = ?, "
            "rejection_note = ?, rejected_at = ?, rejected_by = ?, updated_at = ? "
            "WHERE id = ? AND status != 'published'",
            (reason, note, now, actor_role, now, card_id),
        )
        if cur.rowcount == 0:
            return None
    return get_card(card_id, db_path)


def restore_rejected_card(card_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[KanbanCard]:
    """Plan 070: returns a rejected card to 'ideas' and clears rejection metadata."""
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT coalesce(MAX(column_order), -1) + 1 AS next_order "
            "FROM kanban_cards WHERE status = 'ideas'"
        ).fetchone()
        next_order = int(row["next_order"]) if row else 0
        cur = conn.execute(
            "UPDATE kanban_cards SET status = 'ideas', column_order = ?, "
            "rejection_reason = NULL, rejection_note = NULL, rejected_at = NULL, "
            "rejected_by = NULL, updated_at = ? WHERE id = ? AND status = 'archived'",
            (next_order, utc_now_iso(), card_id),
        )
        if cur.rowcount == 0:
            return None
    return get_card(card_id, db_path)


def move_card(card_id: str, new_status: KanbanStatus, new_order: int, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[KanbanCard]:
    now = utc_now_iso()
    with db_session(db_path) as conn:
        conn.execute("""
        UPDATE kanban_cards
        SET status = ?, column_order = ?, updated_at = ?
        WHERE id = ?
        """, (new_status, new_order, now, card_id))
    return get_card(card_id, db_path)


def postpone_card(card_id: str, hours: int = 24, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[KanbanCard]:
    card = get_card(card_id, db_path)
    if not card:
        return None

    base_time = None
    if card.scheduled_for:
        try:
            base_time = datetime.fromisoformat(card.scheduled_for)
        except Exception:
            base_time = None
    if base_time is None:
        base_time = datetime.now(timezone.utc)

    new_scheduled = (base_time + timedelta(hours=hours)).isoformat()
    new_count = card.postpone_count + 1

    return update_card(card_id, KanbanCardUpdate(
        scheduled_for=new_scheduled,
        postpone_count=new_count
    ), db_path=db_path)


# ==========================================
# Posts CRUD
# ==========================================

def create_post(post_in: PostCreate, db_path: Path | str = DEFAULT_DB_PATH) -> Post:
    now = utc_now_iso()
    post_id = uuid4().hex
    with db_session(db_path) as conn:
        conn.execute("""
        INSERT INTO posts (
            id, kanban_card_id, platform, publish_targets, caption, draft_notes, generated_caption,
            hook_type, media_paths, thumbnail_url, is_approved, published_at,
            bgg_hotness_rank, is_test, created_at, updated_at
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?
        )
        """, (
            post_id,
            post_in.kanban_card_id,
            post_in.platform,
            json.dumps(post_in.publish_targets, ensure_ascii=False),
            post_in.caption,
            post_in.draft_notes,
            post_in.generated_caption,
            post_in.hook_type,
            json.dumps(post_in.media_paths, ensure_ascii=False),
            post_in.thumbnail_url,
            1 if post_in.is_approved else 0,
            post_in.bgg_hotness_rank,
            1 if post_in.is_test else 0,
            now,
            now,
        ))
    return get_post(post_id, db_path)  # type: ignore


CAPTION_TEXT_FIELDS = {"caption", "generated_caption", "threads_caption", "first_comment"}


class PostVersionConflictError(Exception):
    def __init__(self, current_post: Post):
        super().__init__("post caption version conflict")
        self.current_post = current_post


def _row_to_post(row: sqlite3.Row) -> Post:
    d = dict(row)
    d["is_approved"] = bool(d["is_approved"])
    d["is_test"] = bool(d.get("is_test") or 0)
    d["publish_attempts"] = int(d.get("publish_attempts") or 0)
    d["caption_version"] = int(d.get("caption_version") or 0)
    insights_raw = d.pop("insights_json", None)
    if insights_raw and not d.get("insights"):
        try:
            d["insights"] = json.loads(insights_raw)
        except Exception:
            d["insights"] = {}
    return Post(**d)


def get_post(post_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[Post]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not row:
            return None
        return _row_to_post(row)


def get_post_by_card_id(card_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[Post]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM posts WHERE kanban_card_id = ?", (card_id,)).fetchone()
        if not row:
            return None
        return _row_to_post(row)


def update_post(
    post_id: str,
    post_update: PostUpdate,
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    expected_caption_version: Optional[int] = None,
) -> Optional[Post]:
    existing = get_post(post_id, db_path)
    if not existing:
        return None

    update_dict = post_update.model_dump(exclude_unset=True)
    update_dict.pop("base_caption_version", None)
    update_dict.pop("base_media_paths", None)
    # The version is server-computed optimistic-concurrency state, never a
    # client-writable column.
    update_dict.pop("caption_version", None)
    if not update_dict:
        return existing

    caption_text_changed = any(
        field in update_dict and getattr(existing, field, None) != update_dict[field]
        for field in CAPTION_TEXT_FIELDS
    )
    if caption_text_changed:
        update_dict["caption_version"] = int(existing.caption_version or 0) + 1

    if "is_approved" in update_dict and update_dict["is_approved"] is not None:
        update_dict["is_approved"] = 1 if update_dict["is_approved"] else 0
    if "is_test" in update_dict and update_dict["is_test"] is not None:
        update_dict["is_test"] = 1 if update_dict["is_test"] else 0
    if "publish_targets" in update_dict and update_dict["publish_targets"] is not None:
        update_dict["publish_targets"] = json.dumps(update_dict["publish_targets"], ensure_ascii=False)
    if "media_paths" in update_dict and update_dict["media_paths"] is not None:
        update_dict["media_paths"] = json.dumps(update_dict["media_paths"], ensure_ascii=False)
    if "insights" in update_dict and update_dict["insights"] is not None:
        update_dict["insights_json"] = json.dumps(update_dict.pop("insights"), ensure_ascii=False)

    update_dict["updated_at"] = utc_now_iso()
    clauses = [f"{k} = :{k}" for k in update_dict.keys()]
    params = dict(update_dict)
    params["id"] = post_id
    where_clause = "WHERE id = :id"
    if expected_caption_version is not None:
        where_clause += " AND caption_version = :expected_caption_version"
        params["expected_caption_version"] = expected_caption_version

    with db_session(db_path) as conn:
        cursor = conn.execute(f"UPDATE posts SET {', '.join(clauses)} {where_clause}", params)
        rowcount = cursor.rowcount

    if rowcount == 0:
        current = get_post(post_id, db_path)
        if current:
            raise PostVersionConflictError(current)
        return None

    return get_post(post_id, db_path)


def update_post_publish_result(
    post_id: str,
    external_id: str,
    permalink: str,
    published_at: Optional[str] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[Post]:
    """Stores Meta Graph API publish outcome (media id + permalink) on the post."""
    return update_post(
        post_id,
        PostUpdate(
            external_id=external_id,
            permalink=permalink,
            published_at=published_at or utc_now_iso(),
            scheduled_for=None,
            publish_error=None,
            publish_status="published",
            publish_attempts=0,
            last_container_id=None,
        ),
        db_path=db_path,
    )


def count_recent_publishes(
    hours: int = 24,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    """API-published posts in the rolling window (Meta cap ~25 per 24 h)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM posts "
            "WHERE external_id IS NOT NULL AND published_at IS NOT NULL "
            "AND published_at >= ?",
            (cutoff,),
        ).fetchone()
        return row["n"] if row else 0


def count_posts_with_disabled_first_comment(db_path: Path | str = DEFAULT_DB_PATH) -> int:
    """Count posts where first-comment scope was previously marked permanently disabled."""
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE insights_json LIKE '%\"disabled\": true%'"
        ).fetchone()
        return row["n"] if row else 0


# ============================================================
# Inbound Instagram comments (Plan 017)
# ============================================================

def _row_to_post_comment(row: sqlite3.Row) -> Any:
    from core.models import PostComment
    d = dict(row)
    d["is_read"] = bool(d.get("is_read"))
    d["replied"] = bool(d.get("replied"))
    return PostComment(**d)


def upsert_post_comment(comment: Any, db_path: Path | str = DEFAULT_DB_PATH) -> bool:
    """INSERT OR IGNORE by unique comment_id. Returns True if newly inserted."""
    with db_session(db_path) as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO post_comments "
            "(id, post_id, media_id, comment_id, username, text, timestamp, is_read, replied, reply_comment_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                comment.id,
                comment.post_id,
                comment.media_id,
                comment.comment_id,
                comment.username,
                comment.text,
                comment.timestamp,
                1 if comment.is_read else 0,
                1 if comment.replied else 0,
                comment.reply_comment_id,
                comment.created_at,
            ),
        )
        return cur.rowcount > 0


def list_post_comments(post_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> List[Any]:
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM post_comments WHERE post_id = ? "
            "ORDER BY COALESCE(timestamp, created_at) DESC",
            (post_id,),
        ).fetchall()
    return [_row_to_post_comment(r) for r in rows]


def count_unread_comments(post_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> int:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM post_comments WHERE post_id = ? AND is_read = 0",
            (post_id,),
        ).fetchone()
        return row["n"] if row else 0


def count_unread_comments_by_post(db_path: Path | str = DEFAULT_DB_PATH) -> Dict[str, int]:
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT post_id, COUNT(*) AS n FROM post_comments WHERE is_read = 0 GROUP BY post_id"
        ).fetchall()
    return {r["post_id"]: int(r["n"]) for r in rows if int(r["n"]) > 0}


def mark_post_comments_read(post_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> int:
    with db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE post_comments SET is_read = 1 WHERE post_id = ? AND is_read = 0",
            (post_id,),
        )
        return cur.rowcount


def mark_comment_replied(
    comment_id: str,
    reply_comment_id: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    with db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE post_comments SET replied = 1, is_read = 1, reply_comment_id = ? "
            "WHERE comment_id = ?",
            (reply_comment_id, comment_id),
        )
        return cur.rowcount


def get_recent_published_ig_posts(
    days: int = 14,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[Post]:
    """Published IG posts within rolling window with a real external_id."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM posts WHERE publish_status = 'published' "
            "AND external_id IS NOT NULL AND external_id != '' AND external_id != 'crosspost' "
            "AND published_at IS NOT NULL AND published_at >= ? "
            "ORDER BY published_at DESC",
            (cutoff,),
        ).fetchall()
    return [_row_to_post(r) for r in rows]


# ============================================================
# Post metrics snapshots (Plan 018)
# ============================================================

def _row_to_metrics_snapshot(row: sqlite3.Row) -> Any:
    from core.models import PostMetricsSnapshot
    return PostMetricsSnapshot(**dict(row))


def insert_metrics_snapshot(snapshot: Any, db_path: Path | str = DEFAULT_DB_PATH) -> Any:
    with db_session(db_path) as conn:
        conn.execute(
            "INSERT INTO post_metrics_snapshots "
            "(id, post_id, captured_at, like_count, comments_count, saved_count, shares_count, reach, impressions) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                snapshot.id,
                snapshot.post_id,
                snapshot.captured_at,
                int(snapshot.like_count or 0),
                int(snapshot.comments_count or 0),
                snapshot.saved_count,
                snapshot.shares_count,
                snapshot.reach,
                snapshot.impressions,
            ),
        )
    return snapshot


def list_metrics_snapshots(
    post_id: str,
    limit: int = 90,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[Any]:
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM post_metrics_snapshots WHERE post_id = ? "
            "ORDER BY captured_at DESC LIMIT ?",
            (post_id, int(limit)),
        ).fetchall()
    return [_row_to_metrics_snapshot(r) for r in rows]


def get_snapshot_capture_candidates(
    days: int = 30,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[Post]:
    return get_recent_published_ig_posts(days=days, db_path=db_path)


def get_posts_missing_links(db_path: Path | str = DEFAULT_DB_PATH) -> List[Post]:
    """
    Published posts lacking a usable IG permalink/external_id.
    Filtered in Python because insights is a JSON blob:
    - skip posts whose insights.published_platforms exists and does NOT contain 'instagram'
      (they were never on IG — e.g. FB/Threads-only);
    - skip posts with insights.reconcile_checked_at set (exhausted/permanent skip);
    - skip posts whose bounded miss counter reached >= 10 attempts.
    """
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM posts WHERE publish_status = 'published' "
            "AND (permalink IS NULL OR permalink = '' "
            "OR external_id IS NULL OR external_id = '' OR external_id = 'crosspost') "
            "ORDER BY published_at DESC"
        ).fetchall()

    candidates: List[Post] = []
    for r in rows:
        post = _row_to_post(r)
        ins = post.insights or {}
        platforms = ins.get("published_platforms")
        if platforms is not None and "instagram" not in platforms:
            continue
        if ins.get("reconcile_checked_at"):
            continue
        rec = ins.get("reconcile")
        if isinstance(rec, dict) and int(rec.get("attempts") or 0) >= 10:
            continue
        candidates.append(post)
    return candidates


def set_post_schedule(
    post_id: str,
    scheduled_for: Optional[str],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[Post]:
    """Arms (or clears, when None) a post's auto-publish timestamp."""
    return update_post(
        post_id,
        PostUpdate(scheduled_for=scheduled_for, publish_error=None, publish_status=None),
        db_path=db_path,
    )


def set_post_publish_error(
    post_id: str,
    error: str,
    db_path: Path | str = DEFAULT_DB_PATH,
    disarm: bool = True,
) -> Optional[Post]:
    """
    Records a failed publish attempt. With disarm=True (default) also clears
    the schedule (human re-arms); disarm=False keeps the post armed for a
    later retry — used for transient deferrals like the Meta rate limit.
    """
    if disarm:
        upd = PostUpdate(publish_error=error, scheduled_for=None, publish_status="failed")
    else:
        upd = PostUpdate(publish_error=error)
    return update_post(post_id, upd, db_path=db_path)


def claim_post_for_publish(
    post_id: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> bool:
    """
    Atomically marks a post as 'processing'. Returns False when the post is
    already being published or was already published — guards against double
    publish from concurrent schedulers/workers.
    """
    with db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE posts SET publish_status = 'processing', updated_at = ? "
            "WHERE id = ? AND external_id IS NULL "
            "AND (publish_status IS NULL OR publish_status != 'processing')",
            (utc_now_iso(), post_id),
        )
        return cur.rowcount > 0


def release_publish_claim(
    post_id: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Releases a 'processing' claim without publishing (post stays armed)."""
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE posts SET publish_status = NULL, updated_at = ? "
            "WHERE id = ? AND publish_status = 'processing' AND external_id IS NULL",
            (utc_now_iso(), post_id),
        )


def reset_stale_processing_posts(db_path: Path | str = DEFAULT_DB_PATH) -> int:
    """
    Crash recovery: posts left in 'processing' without a container breadcrumb
    are safely re-armed (publish_status=NULL). Posts that ALREADY obtained a
    last_container_id are moved to 'reconcile_pending' so startup reconcile
    checks IG before any retry (preventing duplicate publishes).
    """
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE posts SET publish_status = 'reconcile_pending', updated_at = ? "
            "WHERE publish_status = 'processing' AND external_id IS NULL "
            "AND last_container_id IS NOT NULL AND last_container_id != ''",
            (utc_now_iso(),),
        )
        cur = conn.execute(
            "UPDATE posts SET publish_status = NULL "
            "WHERE publish_status = 'processing' AND external_id IS NULL "
            "AND (last_container_id IS NULL OR last_container_id = '')"
        )
        return cur.rowcount


def mark_stale_processing_for_reconcile(db_path: Path | str = DEFAULT_DB_PATH) -> tuple[int, int]:
    """
    Splits crash-orphaned 'processing' posts into:
      - pending_reconcile (had last_container_id -> must check IG first)
      - rearmed (no container yet -> safe to reset to NULL)
    Returns (pending_reconcile_count, rearmed_count).
    """
    with db_session(db_path) as conn:
        cur_pending = conn.execute(
            "UPDATE posts SET publish_status = 'reconcile_pending', updated_at = ? "
            "WHERE publish_status = 'processing' AND external_id IS NULL "
            "AND last_container_id IS NOT NULL AND last_container_id != ''",
            (utc_now_iso(),),
        )
        cur_rearm = conn.execute(
            "UPDATE posts SET publish_status = NULL, updated_at = ? "
            "WHERE publish_status = 'processing' AND external_id IS NULL "
            "AND (last_container_id IS NULL OR last_container_id = '')",
            (utc_now_iso(),),
        )
        return cur_pending.rowcount, cur_rearm.rowcount


def get_reconcile_pending_posts(db_path: Path | str = DEFAULT_DB_PATH) -> List[Post]:
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM posts WHERE publish_status = 'reconcile_pending' "
            "AND external_id IS NULL ORDER BY updated_at ASC"
        ).fetchall()
    return [_row_to_post(r) for r in rows]


# ============================================================
# Post metrics snapshots (Plan 018)
# ============================================================

def _row_to_metrics_snapshot(row: sqlite3.Row) -> Any:
    from core.models import PostMetricsSnapshot
    return PostMetricsSnapshot(**dict(row))


def insert_metrics_snapshot(snapshot: Any, db_path: Path | str = DEFAULT_DB_PATH) -> Any:
    with db_session(db_path) as conn:
        conn.execute(
            "INSERT INTO post_metrics_snapshots "
            "(id, post_id, captured_at, like_count, comments_count, saved_count, shares_count, reach, impressions) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                snapshot.id,
                snapshot.post_id,
                snapshot.captured_at,
                int(snapshot.like_count or 0),
                int(snapshot.comments_count or 0),
                snapshot.saved_count,
                snapshot.shares_count,
                snapshot.reach,
                snapshot.impressions,
            ),
        )
    return snapshot


def list_metrics_snapshots(
    post_id: str,
    limit: int = 90,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[Any]:
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM post_metrics_snapshots WHERE post_id = ? "
            "ORDER BY captured_at DESC LIMIT ?",
            (post_id, int(limit)),
        ).fetchall()
    return [_row_to_metrics_snapshot(r) for r in rows]


def get_snapshot_capture_candidates(
    days: int = 30,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[Post]:
    return get_recent_published_ig_posts(days=days, db_path=db_path)


def set_post_last_container_id(
    post_id: str,
    container_id: Optional[str],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE posts SET last_container_id = ?, updated_at = ? WHERE id = ?",
            (container_id, utc_now_iso(), post_id),
        )


def schedule_transient_retry(
    post_id: str,
    next_scheduled_for: str,
    attempts: int,
    error_msg: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Reschedules a post after a transient Meta error without disarming it."""
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE posts SET scheduled_for = ?, publish_attempts = ?, "
            "publish_error = ?, publish_status = NULL, updated_at = ? WHERE id = ?",
            (next_scheduled_for, attempts, error_msg[:500], utc_now_iso(), post_id),
        )


def claim_due_scheduled_posts(
    now_iso: Optional[str] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[Post]:
    """
    Returns due + approved posts and marks them 'processing' in the same
    transaction — the claim prevents a second process from picking them up.
    """
    due = now_iso or utc_now_iso()
    claimed: List[Post] = []
    with db_session(db_path) as conn:
        ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM posts WHERE scheduled_for IS NOT NULL "
                "AND scheduled_for <= ? AND external_id IS NULL AND is_approved = 1 "
                "AND COALESCE(is_test, 0) = 0 "
                "AND (publish_status IS NULL OR publish_status NOT IN ('processing', 'reconcile_pending')) "
                "ORDER BY scheduled_for",
                (due,),
            ).fetchall()
        ]
        for pid in ids:
            cur = conn.execute(
                "UPDATE posts SET publish_status = 'processing' WHERE id = ? "
                "AND (publish_status IS NULL OR publish_status NOT IN ('processing', 'reconcile_pending'))",
                (pid,),
            )
            if cur.rowcount:
                row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
                if row:
                    claimed.append(_row_to_post(row))
    return claimed


def update_post_insights(
    post_id: str,
    insights: Dict[str, Any],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[Post]:
    """Stores engagement metrics snapshot (Meta Graph API insights) on the post."""
    payload = dict(insights)
    payload["fetched_at"] = utc_now_iso()
    return update_post(post_id, PostUpdate(insights=payload), db_path=db_path)


# ==========================================
# Signatures CRUD
# ==========================================

def _row_to_signature(row: sqlite3.Row) -> Signature:
    data = dict(row)
    data["is_default"] = bool(data.get("is_default"))
    return Signature(**data)


def create_signature(sig_in: SignatureCreate, db_path: Path | str = DEFAULT_DB_PATH) -> Signature:
    sig = Signature(**sig_in.model_dump())
    with db_session(db_path) as conn:
        conn.execute("""
        INSERT INTO signatures (id, name, content, kind, is_default, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (sig.id, sig.name, sig.content, sig.kind, int(sig.is_default), sig.created_at, sig.updated_at))
    if sig.is_default:
        set_signature_default(sig.id, db_path=db_path)
    return get_signature(sig.id, db_path=db_path)


def get_signature(sig_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[Signature]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM signatures WHERE id = ?", (sig_id,)).fetchone()
    return _row_to_signature(row) if row else None


def list_signatures(kind: Optional[str] = None, db_path: Path | str = DEFAULT_DB_PATH) -> List[Signature]:
    query = "SELECT * FROM signatures"
    params = []
    if kind:
        query += " WHERE kind = ?"
        params.append(kind)
    query += " ORDER BY is_default DESC, name ASC"
    with db_session(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
    return [_row_to_signature(r) for r in rows]


def update_signature(sig_id: str, sig_update: SignatureUpdate, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[Signature]:
    data = sig_update.model_dump(exclude_unset=True)
    if not data:
        return get_signature(sig_id, db_path=db_path)
    clauses = []
    params = []
    for key, value in data.items():
        if key == "is_default":
            value = int(value)
        clauses.append(f"{key} = ?")
        params.append(value)
    clauses.append("updated_at = ?")
    params.extend([utc_now_iso(), sig_id])
    with db_session(db_path) as conn:
        cur = conn.execute(f"UPDATE signatures SET {', '.join(clauses)} WHERE id = ?", params)
        if cur.rowcount == 0:
            return None
    return get_signature(sig_id, db_path=db_path)


def set_signature_default(sig_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[Signature]:
    now = utc_now_iso()
    with db_session(db_path) as conn:
        row = conn.execute("SELECT kind FROM signatures WHERE id = ?", (sig_id,)).fetchone()
        if not row:
            return None
        kind = row["kind"]
        conn.execute("UPDATE signatures SET is_default = 0, updated_at = ? WHERE kind = ? AND is_default = 1", (now, kind))
        conn.execute("UPDATE signatures SET is_default = 1, updated_at = ? WHERE id = ?", (now, sig_id))
    return get_signature(sig_id, db_path=db_path)


def delete_signature(sig_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> bool:
    with db_session(db_path) as conn:
        cur = conn.execute("DELETE FROM signatures WHERE id = ?", (sig_id,))
        return cur.rowcount > 0


# ==========================================
# Idea suggestions (radar persistence)
# ==========================================

def record_idea_suggestion(
    source_ref: str,
    game_id: Optional[str],
    game_name: Optional[str],
    title: str,
    trigger_type: str,
    kanban_card_id: Optional[str] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """
    Remembers a radar suggestion. Once a suggestion produced a Kanban card
    (kanban_card_id set), it never resurfaces as a fresh proposal.
    """
    with db_session(db_path) as conn:
        conn.execute("""
        INSERT INTO idea_suggestions (id, game_id, game_name, title, trigger_type, kanban_card_id)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            kanban_card_id = coalesce(excluded.kanban_card_id, idea_suggestions.kanban_card_id)
        """, (source_ref, game_id, game_name, title, trigger_type, kanban_card_id))


def list_populated_idea_refs(db_path: Path | str = DEFAULT_DB_PATH) -> set:
    """
    source_refs that already produced a Kanban card — dedup for proposals.
    Refs whose card was deleted resurface (join keeps only live cards).
    """
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT s.id FROM idea_suggestions s "
            "JOIN kanban_cards k ON s.kanban_card_id = k.id"
        ).fetchall()
        return {r["id"] for r in rows}


# ==========================================
# Content candidates (editorial inbox)
# ==========================================

_CANDIDATE_TERMINAL_STATUSES = {"promoted", "rejected", "expired"}


def _serialize_evidence(items: List[Any]) -> str:
    serialized = []
    for item in items or []:
        if hasattr(item, "model_dump"):
            serialized.append(item.model_dump())
        elif isinstance(item, dict):
            serialized.append(item)
        elif isinstance(item, str) and item.strip():
            serialized.append({"text": item.strip(), "url": None, "source_label": None})
    return json.dumps(serialized, ensure_ascii=False)


def _row_to_candidate(row: sqlite3.Row) -> ContentCandidate:
    data = dict(row)
    data["evidence_items"] = data.pop("evidence_json", "[]")
    data["shelf_context"] = data.pop("shelf_context_json", "{}")
    return ContentCandidate(**data)


def _candidate_insert_values(candidate: ContentCandidate) -> Dict[str, Any]:
    data = candidate.model_dump()
    data["evidence_json"] = _serialize_evidence(candidate.evidence_items)
    data["shelf_context_json"] = json.dumps(candidate.shelf_context or {}, ensure_ascii=False)
    data.pop("evidence_items", None)
    data.pop("shelf_context", None)
    return data


def get_candidate(candidate_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[ContentCandidate]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM content_candidates WHERE id = ?", (candidate_id,)).fetchone()
        return _row_to_candidate(row) if row else None


def get_candidate_by_dedupe_key(dedupe_key: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[ContentCandidate]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM content_candidates WHERE dedupe_key = ?", (dedupe_key,)).fetchone()
        return _row_to_candidate(row) if row else None


def get_candidate_by_promoted_card_id(card_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[ContentCandidate]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM content_candidates WHERE promoted_card_id = ? ORDER BY updated_at DESC LIMIT 1",
            (card_id,),
        ).fetchone()
        return _row_to_candidate(row) if row else None


def canonicalize_source_url(url: Optional[str]) -> Optional[str]:
    """Canonical URL identity for deterministic candidate dedupe."""
    if not url:
        return None
    try:
        parsed = urlparse(url.strip())
        if not parsed.netloc:
            return url.strip()[:1000]
        scheme = (parsed.scheme or "https").lower()
        host = parsed.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        if (scheme == "https" and host.endswith(":443")) or (scheme == "http" and host.endswith(":80")):
            host = host.rsplit(":", 1)[0]
        path = re.sub(r"/{2,}", "/", parsed.path or "/")
        if path != "/":
            path = path.rstrip("/") or "/"
        ignored = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid"}
        query_items = sorted(
            (key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if key.lower() not in ignored
        )
        query = urlencode(query_items, doseq=True)
        return urlunparse((scheme, host, path, "", query, ""))[:1000]
    except Exception:
        logger.warning("URL canonicalization failed; keeping raw source_url", exc_info=True)
        return url.strip()[:1000]


def upsert_candidate(
    candidate: ContentCandidate,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> tuple[ContentCandidate, bool]:
    """
    Inserts a candidate or refreshes ingestion-owned fields on an existing one.
    Editorial decision fields, status, media_format and identity are never
    overwritten by a later ingestion run.
    """
    now = utc_now_iso()
    candidate = candidate.model_copy(update={"source_url": canonicalize_source_url(candidate.source_url)})
    values = _candidate_insert_values(candidate)
    with db_session(db_path) as conn:
        identity_clauses = ["dedupe_key = ?", "(source_type = ? AND source_ref = ?)"]
        identity_params: List[Any] = [candidate.dedupe_key, candidate.source_type, candidate.source_ref]
        if candidate.source_url:
            identity_clauses.append("(source_url IS NOT NULL AND source_url != '' AND source_url = ?)")
            identity_params.append(candidate.source_url)
        existing = conn.execute(
            f"SELECT id FROM content_candidates WHERE {' OR '.join(identity_clauses)} ORDER BY created_at ASC LIMIT 1",
            identity_params,
        ).fetchone()
        if not existing:
            values["created_at"] = candidate.created_at or now
            values["updated_at"] = now
            columns = list(values.keys())
            conn.execute(
                f"INSERT INTO content_candidates ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                [values[col] for col in columns],
            )
            candidate_id = candidate.id
            created = True
        else:
            candidate_id = existing["id"]
            ingestion_fields = (
                "source_type", "source_ref", "source_url", "title", "evidence_json",
                "game_id", "game_name", "relation_to_shelf", "suggested_angle",
                "urgency", "confidence_score", "novelty", "editorial_priority",
                "time_sensitivity", "media_availability", "source_format_hint",
                "shelf_context_json", "cluster_id", "source_published_at",
                "last_verified_at", "expires_at",
            )
            assignments = ", ".join(f"{field} = ?" for field in ingestion_fields)
            conn.execute(
                f"UPDATE content_candidates SET {assignments}, updated_at = ? WHERE id = ?",
                [values[field] for field in ingestion_fields] + [now, candidate_id],
            )
            created = False
    refreshed = get_candidate(candidate_id, db_path=db_path)
    if refreshed is None:
        raise RuntimeError("Candidate upsert failed to persist")
    return refreshed, created


_CANDIDATE_UPDATABLE_COLUMNS = frozenset({
    "source_type", "source_ref", "source_url", "title", "evidence_json",
    "game_id", "game_name", "relation_to_shelf", "suggested_angle", "urgency",
    "confidence_score", "novelty", "editorial_priority", "time_sensitivity",
    "media_availability", "media_format", "source_format_hint", "shelf_context_json",
    "dedupe_key", "cluster_id", "status", "source_published_at", "last_verified_at",
    "expires_at", "defer_until", "evidence_request", "evidence_owner", "evidence_due_at",
    "rejection_reason", "decision_note", "decided_by", "decided_at",
    "promoted_card_id", "merged_into_candidate_id", "updated_at",
})


def update_candidate_fields(
    candidate_id: str,
    updates: Dict[str, Any],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[ContentCandidate]:
    if not updates:
        return get_candidate(candidate_id, db_path=db_path)
    mapped = dict(updates)
    if "evidence_items" in mapped:
        mapped["evidence_json"] = _serialize_evidence(mapped.pop("evidence_items"))
    if "shelf_context" in mapped:
        mapped["shelf_context_json"] = json.dumps(mapped.pop("shelf_context") or {}, ensure_ascii=False)
    mapped["updated_at"] = utc_now_iso()
    unknown = set(mapped) - _CANDIDATE_UPDATABLE_COLUMNS
    if unknown:
        raise ValueError(f"update_candidate_fields: unsupported column(s): {', '.join(sorted(unknown))}")
    clauses = [f"{key} = :{key}" for key in mapped]
    params = dict(mapped)
    params["id"] = candidate_id
    with db_session(db_path) as conn:
        conn.execute(
            f"UPDATE content_candidates SET {', '.join(clauses)} WHERE id = :id",
            params,
        )
    return get_candidate(candidate_id, db_path=db_path)


def refresh_candidate_states(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Returns due deferred candidates to the inbox and expires stale fresh signals."""
    now = utc_now_iso()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE content_candidates
            SET status = 'new', defer_until = NULL, updated_at = ?
            WHERE status = 'deferred' AND defer_until IS NOT NULL AND defer_until <= ?
            """,
            (now, now),
        )
        conn.execute(
            """
            UPDATE content_candidates
            SET status = 'new', evidence_owner = NULL, evidence_due_at = NULL, updated_at = ?
            WHERE status = 'needs_evidence' AND evidence_due_at IS NOT NULL AND evidence_due_at <= ?
            """,
            (now, now),
        )
        conn.execute(
            """
            UPDATE content_candidates
            SET status = 'expired', updated_at = ?
            WHERE status IN ('new', 'triaged', 'needs_evidence')
              AND expires_at IS NOT NULL AND expires_at <= ?
            """,
            (now, now),
        )


def list_candidates(
    status: Optional[str] = None,
    relation_to_shelf: Optional[str] = None,
    source_type: Optional[str] = None,
    time_sensitivity: Optional[str] = None,
    cluster_id: Optional[str] = None,
    due_only: bool = False,
    limit: int = 100,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[ContentCandidate]:
    refresh_candidate_states(db_path=db_path)
    clauses: List[str] = []
    params: List[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if relation_to_shelf:
        clauses.append("relation_to_shelf = ?")
        params.append(relation_to_shelf)
    if source_type:
        clauses.append("source_type = ?")
        params.append(source_type)
    if time_sensitivity:
        clauses.append("time_sensitivity = ?")
        params.append(time_sensitivity)
    if cluster_id:
        clauses.append("cluster_id = ?")
        params.append(cluster_id)
    if due_only:
        now = utc_now_iso()
        clauses.append(
            "(status IN ('new', 'triaged') "
            "OR (status = 'deferred' AND (defer_until IS NULL OR defer_until <= ?)) "
            "OR (status = 'needs_evidence' AND evidence_due_at IS NOT NULL AND evidence_due_at <= ?))"
        )
        params.extend([now, now])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit or 100), 500)))
    with db_session(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM content_candidates {where} ORDER BY datetime(created_at) ASC, created_at ASC LIMIT ?",
            params,
        ).fetchall()
        return [_row_to_candidate(row) for row in rows]


def list_candidate_refs_by_statuses(statuses: set[str], db_path: Path | str = DEFAULT_DB_PATH) -> set[str]:
    if not statuses:
        return set()
    placeholders = ",".join("?" for _ in statuses)
    with db_session(db_path) as conn:
        rows = conn.execute(
            f"SELECT DISTINCT source_ref FROM content_candidates WHERE status IN ({placeholders})",
            list(statuses),
        ).fetchall()
        return {row["source_ref"] for row in rows if row["source_ref"]}


def count_candidates_by_statuses(
    statuses: set[str],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    if not statuses:
        return 0
    placeholders = ",".join("?" for _ in statuses)
    with db_session(db_path) as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM content_candidates WHERE status IN ({placeholders})",
            list(statuses),
        ).fetchone()
        return int(row["n"] if row else 0)


def count_new_candidates_older_than(hours: int = 48, db_path: Path | str = DEFAULT_DB_PATH) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM content_candidates WHERE status = 'new' AND created_at <= ?",
            (cutoff,),
        ).fetchone()
        return int(row["n"] if row else 0)


def list_campaign_candidates_due_within(days: int = 7, db_path: Path | str = DEFAULT_DB_PATH) -> List[ContentCandidate]:
    now = datetime.now(timezone.utc)
    horizon = (now + timedelta(days=days)).isoformat()
    now_iso = now.isoformat()
    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM content_candidates
            WHERE source_type = 'crowdfunding'
              AND status IN ('new', 'triaged', 'deferred', 'needs_evidence')
              AND expires_at IS NOT NULL
              AND expires_at >= ? AND expires_at <= ?
            ORDER BY expires_at ASC
            """,
            (now_iso, horizon),
        ).fetchall()
        return [_row_to_candidate(row) for row in rows]


def list_recent_published_posts(limit: int = 14, db_path: Path | str = DEFAULT_DB_PATH) -> List[Post]:
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM posts WHERE published_at IS NOT NULL ORDER BY datetime(published_at) DESC LIMIT ?",
            (max(1, min(int(limit or 14), 100)),),
        ).fetchall()
        return [_row_to_post(row) for row in rows]


def list_posts_with_provenance(db_path: Path | str = DEFAULT_DB_PATH) -> List[Dict[str, Any]]:
    """Returns published-post provenance rows keyed by IG media id for corpus hygiene."""
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT external_id, caption, generated_caption_snapshot FROM posts "
            "WHERE external_id IS NOT NULL AND external_id != ''"
        ).fetchall()
        return [dict(row) for row in rows]


def promote_candidate_to_card(
    candidate_id: str,
    *,
    title: str,
    board_game_id: Optional[str],
    content_angle: Optional[str],
    angle_ref: Optional[str],
    media_format: str,
    recommended_format: Optional[str],
    graphic_hook: Optional[str],
    draft_notes: Optional[str],
    publish_targets: List[str],
    decided_by: str,
    decision_note: Optional[str] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> tuple[KanbanCard, Post, ContentCandidate]:
    """Atomically materializes a candidate as card+post and marks it promoted."""
    now = utc_now_iso()
    card_id = uuid4().hex
    post_id = uuid4().hex
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM content_candidates WHERE id = ?", (candidate_id,)).fetchone()
        if not row:
            raise ValueError("candidate_not_found")
        existing = _row_to_candidate(row)
        if existing.status == "promoted" or existing.promoted_card_id:
            raise ValueError("candidate_already_promoted")
        if existing.status in {"rejected", "expired"}:
            raise ValueError("candidate_terminal")

        order_row = conn.execute(
            "SELECT coalesce(MAX(column_order), -1) + 1 AS next_order FROM kanban_cards WHERE status = 'ideas'"
        ).fetchone()
        next_order = order_row["next_order"] if order_row else 0
        conn.execute(
            """
            INSERT INTO kanban_cards (
                id, title, status, column_order, board_game_id, content_angle, angle_ref,
                media_format, recommended_format, graphic_hook, scheduled_for, postpone_count, created_at, updated_at
            ) VALUES (?, ?, 'ideas', ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?)
            """,
            (
                card_id, title, next_order, board_game_id, content_angle, angle_ref,
                media_format, recommended_format, graphic_hook, now, now,
            ),
        )
        conn.execute(
            """
            INSERT INTO posts (
                id, kanban_card_id, platform, publish_targets, caption, draft_notes, generated_caption,
                hook_type, media_paths, thumbnail_url, is_approved, published_at,
                bgg_hotness_rank, is_test, created_at, updated_at
            ) VALUES (?, ?, 'instagram', ?, NULL, ?, NULL, NULL, '[]', NULL, 0, NULL, NULL, 0, ?, ?)
            """,
            (post_id, card_id, json.dumps(publish_targets, ensure_ascii=False), draft_notes, now, now),
        )
        cursor = conn.execute(
            """
            UPDATE content_candidates
            SET status = 'promoted', promoted_card_id = ?, decided_by = ?, decided_at = ?,
                decision_note = ?, media_format = ?, defer_until = NULL,
                evidence_request = NULL, evidence_owner = NULL, evidence_due_at = NULL,
                rejection_reason = NULL, updated_at = ?
            WHERE id = ?
              AND promoted_card_id IS NULL
              AND status NOT IN ('promoted', 'rejected', 'expired')
            """,
            (card_id, decided_by, now, decision_note, media_format, now, candidate_id),
        )
        if cursor.rowcount != 1:
            raise ValueError("candidate_already_promoted")

    card = get_card(card_id, db_path=db_path)
    post = get_post(post_id, db_path=db_path)
    candidate = get_candidate(candidate_id, db_path=db_path)
    if not card or not post or not candidate:
        raise RuntimeError("Candidate promotion failed to persist")
    return card, post, candidate


def list_shelf_summaries(db_path: Path | str = DEFAULT_DB_PATH) -> List[Dict[str, Any]]:
    """
    Returns collection rows shaped like ShelfGameSummary (contracts/proactive_radar):
    id, name, year_published, weight, rating_avg, last_posted_at, post_count.
    post_count counts posts linked to the game whose card reached 'published'.
    Includes is_expansion — the radar drops expansions from its own proposals
    (an expansion box alone is not a standalone post subject), but they stay
    available for RSS/community attribution of news that names them directly.
    """
    with db_session(db_path) as conn:
        rows = conn.execute("""
            SELECT
                g.id,
                g.name,
                g.year_published,
                g.weight,
                g.rating_avg,
                g.is_expansion,
                g.last_posted_at,
                (
                    SELECT COUNT(*)
                    FROM posts p
                    JOIN kanban_cards k ON p.kanban_card_id = k.id
                    WHERE k.board_game_id = g.id AND p.published_at IS NOT NULL
                ) AS post_count
            FROM board_games g
            ORDER BY g.name ASC
        """).fetchall()
        return [dict(r) for r in rows]


# ==========================================
# Publishers Map CRUD
# ==========================================

def upsert_publisher_map(pub: PublisherMapCreate, db_path: Path | str = DEFAULT_DB_PATH) -> PublisherMap:
    now = utc_now_iso()
    threads_handle = (pub.threads_handle or "").strip() or None
    with db_session(db_path) as conn:
        conn.execute("""
        INSERT INTO publishers_map (bgg_publisher_name, ig_handle, is_verified, notes, threads_handle, created_at, updated_at)
        VALUES (:name, :handle, :verified, :notes, :threads_handle, :now, :now)
        ON CONFLICT(bgg_publisher_name) DO UPDATE SET
            ig_handle = excluded.ig_handle,
            is_verified = excluded.is_verified,
            notes = coalesce(excluded.notes, publishers_map.notes),
            threads_handle = coalesce(excluded.threads_handle, publishers_map.threads_handle),
            updated_at = excluded.updated_at
        """, {
            "name": pub.bgg_publisher_name.strip(),
            "handle": pub.ig_handle.strip(),
            "verified": 1 if pub.is_verified else 0,
            "notes": pub.notes,
            "threads_handle": threads_handle,
            "now": now,
        })
    row = get_publisher_by_name(pub.bgg_publisher_name.strip(), db_path)
    return row  # type: ignore


def get_publisher_by_name(bgg_name: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[PublisherMap]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM publishers_map WHERE lower(bgg_publisher_name) = lower(?)",
            (bgg_name.strip(),)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["is_verified"] = bool(d["is_verified"])
        return PublisherMap(**d)


def get_publisher_by_id(pub_id: int, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[PublisherMap]:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM publishers_map WHERE id = ?", (pub_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["is_verified"] = bool(d["is_verified"])
        return PublisherMap(**d)


def list_publishers(verified_only: bool = False, db_path: Path | str = DEFAULT_DB_PATH) -> List[PublisherMap]:
    with db_session(db_path) as conn:
        if verified_only:
            rows = conn.execute("SELECT * FROM publishers_map WHERE is_verified = 1 ORDER BY bgg_publisher_name ASC").fetchall()
        else:
            rows = conn.execute("SELECT * FROM publishers_map ORDER BY bgg_publisher_name ASC").fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["is_verified"] = bool(d["is_verified"])
            result.append(PublisherMap(**d))
        return result


def verify_publisher(pub_id: int, is_verified: bool = True, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[PublisherMap]:
    now = utc_now_iso()
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE publishers_map SET is_verified = ?, updated_at = ? WHERE id = ?",
            (1 if is_verified else 0, now, pub_id)
        )
    return get_publisher_by_id(pub_id, db_path)


def update_publisher(pub_id: int, pub_update: PublisherMapUpdate, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[PublisherMap]:
    """Edits an existing publisher mapping by id (fix wrong guessed handles, etc.)."""
    update_dict = pub_update.model_dump(exclude_unset=True)
    if not update_dict:
        return get_publisher_by_id(pub_id, db_path)
    if "bgg_publisher_name" in update_dict and update_dict["bgg_publisher_name"] is not None:
        update_dict["bgg_publisher_name"] = update_dict["bgg_publisher_name"].strip()
    if "ig_handle" in update_dict and update_dict["ig_handle"] is not None:
        update_dict["ig_handle"] = update_dict["ig_handle"].strip()
    if "threads_handle" in update_dict and isinstance(update_dict["threads_handle"], str):
        update_dict["threads_handle"] = update_dict["threads_handle"].strip() or None
    if "is_verified" in update_dict and update_dict["is_verified"] is not None:
        update_dict["is_verified"] = 1 if update_dict["is_verified"] else 0
    update_dict["updated_at"] = utc_now_iso()
    clauses = [f"{k} = :{k}" for k in update_dict.keys()]
    params = dict(update_dict)
    params["id"] = pub_id
    with db_session(db_path) as conn:
        conn.execute(f"UPDATE publishers_map SET {', '.join(clauses)} WHERE id = :id", params)
    return get_publisher_by_id(pub_id, db_path)


def delete_publisher(pub_id: int, db_path: Path | str = DEFAULT_DB_PATH) -> bool:
    with db_session(db_path) as conn:
        cur = conn.execute("DELETE FROM publishers_map WHERE id = ?", (pub_id,))
        return cur.rowcount > 0


# ==========================================
# Social credential vault rows
# ==========================================

SOCIAL_ACCOUNT_FIELDS = {
    "external_account_id",
    "username",
    "access_token_enc",
    "refresh_token_enc",
    "token_type",
    "scopes_json",
    "expires_at",
    "refresh_after",
    "last_refresh_at",
    "status",
    "last_error",
}


def get_social_account(provider: str, db_path: Path | str = DEFAULT_DB_PATH) -> Optional[Dict[str, Any]]:
    """Returns the raw vault row for a provider. access_token_enc stays ciphertext."""
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM social_accounts WHERE provider = ?", (provider,)
        ).fetchone()
        return dict(row) if row else None


def list_social_accounts(db_path: Path | str = DEFAULT_DB_PATH) -> List[Dict[str, Any]]:
    with db_session(db_path) as conn:
        rows = conn.execute("SELECT * FROM social_accounts ORDER BY provider ASC").fetchall()
        return [dict(r) for r in rows]


def upsert_social_account(
    provider: str,
    fields: Optional[Dict[str, Any]] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Creates or updates one provider row; only whitelisted schema fields are accepted."""
    data = dict(fields or {})
    data.update(kwargs)
    unknown = set(data) - SOCIAL_ACCOUNT_FIELDS
    if unknown:
        raise ValueError(f"Unknown social_accounts fields: {sorted(unknown)}")

    now = utc_now_iso()
    existing = get_social_account(provider, db_path=db_path)
    with db_session(db_path) as conn:
        if existing:
            if data:
                data["updated_at"] = now
                clauses = [f"{k} = :{k}" for k in data]
                params = dict(data)
                params["provider"] = provider
                conn.execute(
                    f"UPDATE social_accounts SET {', '.join(clauses)} WHERE provider = :provider",
                    params,
                )
        else:
            row = {
                "id": uuid4().hex,
                "provider": provider,
                "external_account_id": None,
                "username": None,
                "access_token_enc": None,
                "refresh_token_enc": None,
                "token_type": None,
                "scopes_json": None,
                "expires_at": None,
                "refresh_after": None,
                "last_refresh_at": None,
                "status": "unconfigured",
                "last_error": None,
                "created_at": now,
                "updated_at": now,
            }
            row.update(data)
            cols = list(row)
            conn.execute(
                f"INSERT INTO social_accounts ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})",
                row,
            )
    return get_social_account(provider, db_path=db_path)  # type: ignore


def update_social_account(
    provider: str,
    fields: Dict[str, Any],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[Dict[str, Any]]:
    """Updates mutable vault metadata; never decrypts or returns plaintext."""
    if not fields:
        return get_social_account(provider, db_path=db_path)
    unknown = set(fields) - SOCIAL_ACCOUNT_FIELDS
    if unknown:
        raise ValueError(f"Unknown social_accounts fields: {sorted(unknown)}")
    data = dict(fields)
    data["updated_at"] = utc_now_iso()
    clauses = [f"{k} = :{k}" for k in data]
    params = dict(data)
    params["provider"] = provider
    with db_session(db_path) as conn:
        conn.execute(
            f"UPDATE social_accounts SET {', '.join(clauses)} WHERE provider = :provider",
            params,
        )
    return get_social_account(provider, db_path=db_path)


def compare_and_swap_social_token(
    provider: str,
    expected_access_token_enc: Optional[str],
    fields: Dict[str, Any],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> bool:
    """
    Compare-and-swap token rotation update. Returns False when another writer
    rotated the row first; caller should re-read the winner's ciphertext.
    """
    unknown = set(fields) - SOCIAL_ACCOUNT_FIELDS
    if unknown:
        raise ValueError(f"Unknown social_accounts fields: {sorted(unknown)}")
    data = dict(fields)
    data["updated_at"] = utc_now_iso()
    clauses = [f"{k} = :{k}" for k in data]
    params = dict(data)
    params["provider"] = provider
    params["expected"] = expected_access_token_enc
    with db_session(db_path) as conn:
        cur = conn.execute(
            f"UPDATE social_accounts SET {', '.join(clauses)} "
            "WHERE provider = :provider AND access_token_enc IS :expected",
            params,
        )
        return cur.rowcount == 1


def upsert_game_memory(
    game_id: str,
    game_title: str,
    matches: list,
    card: Optional[str] = None,
    last_media_timestamp: Optional[str] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict:
    """
    Insert or update a game memory record.

    Args:
        game_id: Unique identifier for the game (e.g., BGG ID).
        game_title: Human-readable title of the game.
        matches: List of match objects to store as JSON (ensure_ascii=False).
        card: Optional card text. If None, preserves existing card unless
              explicitly provided as non-empty string. Empty string "" clears the card.
        last_media_timestamp: Optional ISO timestamp of the last media post.
        db_path: Path to the SQLite database.

    Returns:
        Dict with keys: game_id, game_title, matches (list), card,
        last_media_timestamp, created_at, updated_at, match_count.
    """
    import json

    matches_json = json.dumps(matches, ensure_ascii=False)
    now = utc_now_iso()

    with db_session(db_path) as conn:
        # Check if record exists
        existing = conn.execute(
            "SELECT card, created_at FROM game_memory WHERE game_id = ?", (game_id,)
        ).fetchone()

        if existing:
            # Update: preserve created_at, update matches, card (if provided), last_media_timestamp
            existing_card, created_at = existing
            # Only update card if explicitly provided (not None)
            # If card is None, keep existing_card; if card is "", clear it
            card_to_store = existing_card if card is None else card
            conn.execute(
                """
                UPDATE game_memory
                SET game_title = ?, matches_json = ?, card = ?, last_media_timestamp = ?, updated_at = ?
                WHERE game_id = ?
                """,
                (game_title, matches_json, card_to_store, last_media_timestamp, now, game_id),
            )
        else:
            # Insert new record
            conn.execute(
                """
                INSERT INTO game_memory (game_id, game_title, matches_json, card, last_media_timestamp, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (game_id, game_title, matches_json, card, last_media_timestamp, now, now),
            )

    return get_game_memory(game_id, db_path=db_path)


def get_game_memory(
    game_id: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[dict]:
    """
    Retrieve a game memory record by game_id.

    Args:
        game_id: Unique identifier for the game.
        db_path: Path to the SQLite database.

    Returns:
        Dict with keys: game_id, game_title, matches (list), card,
        last_media_timestamp, created_at, updated_at, match_count.
        Returns None if not found.
    """
    import json

    with db_session(db_path) as conn:
        row = conn.execute(
            """
            SELECT game_id, game_title, matches_json, card, last_media_timestamp, created_at, updated_at
            FROM game_memory WHERE game_id = ?
            """,
            (game_id,),
        ).fetchone()

    if not row:
        return None

    game_id, game_title, matches_json, card, last_media_timestamp, created_at, updated_at = row
    try:
        matches = json.loads(matches_json) if matches_json else []
    except Exception:
        matches = []

    return {
        "game_id": game_id,
        "game_title": game_title,
        "matches": matches,
        "card": card,
        "last_media_timestamp": last_media_timestamp,
        "created_at": created_at,
        "updated_at": updated_at,
        "match_count": len(matches),
    }


def list_game_memories(
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[dict]:
    """
    List all game memory records, ordered by updated_at descending.

    Args:
        db_path: Path to the SQLite database.

    Returns:
        List of dicts with keys: game_id, game_title, matches (list), card,
        last_media_timestamp, created_at, updated_at, match_count.
    """
    import json

    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT game_id, game_title, matches_json, card, last_media_timestamp, created_at, updated_at
            FROM game_memory ORDER BY updated_at DESC
            """
        ).fetchall()

    result = []
    for row in rows:
        game_id, game_title, matches_json, card, last_media_timestamp, created_at, updated_at = row
        try:
            matches = json.loads(matches_json) if matches_json else []
        except Exception:
            matches = []

        result.append({
            "game_id": game_id,
            "game_title": game_title,
            "matches": matches,
            "card": card,
            "last_media_timestamp": last_media_timestamp,
            "created_at": created_at,
            "updated_at": updated_at,
            "match_count": len(matches),
        })

    return result


# ==========================================
# App Settings (Key-Value Store)
# ==========================================

def get_app_setting(
    key: str,
    default: Optional[str] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[str]:
    """Reads a persisted runtime setting from app_settings."""
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return default
        return str(row["value"])


def set_app_setting(
    key: str,
    value: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Upserts a persisted runtime setting into app_settings."""
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, str(value), utc_now_iso()),
        )


# ==========================================
# Post Audit Log CRUD
# ==========================================

def _row_to_post_audit_event(row: sqlite3.Row) -> PostAuditEvent:
    d = dict(row)
    try:
        changed_fields = json.loads(d.get("changed_fields_json") or "[]")
    except Exception:
        changed_fields = []
    try:
        before_state = json.loads(d.get("before_json") or "{}")
    except Exception:
        before_state = {}
    try:
        after_state = json.loads(d.get("after_json") or "{}")
    except Exception:
        after_state = {}
    return PostAuditEvent(
        id=d["id"],
        post_id=d["post_id"],
        card_id=d.get("card_id"),
        actor_role=d["actor_role"],
        action=d["action"],
        changed_fields=changed_fields if isinstance(changed_fields, list) else [],
        before_state=before_state if isinstance(before_state, dict) else {},
        after_state=after_state if isinstance(after_state, dict) else {},
        client_ip=d.get("client_ip"),
        created_at=d["created_at"],
    )


def append_post_audit_event(
    post_id: str,
    actor_role: str,
    action: str,
    card_id: Optional[str] = None,
    changed_fields: Optional[List[str]] = None,
    before_state: Optional[Dict[str, Any]] = None,
    after_state: Optional[Dict[str, Any]] = None,
    client_ip: Optional[str] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> PostAuditEvent:
    """Appends an immutable audit entry for a post/card mutation."""
    event = PostAuditEvent(
        id=uuid4().hex,
        post_id=post_id,
        card_id=card_id,
        actor_role=actor_role,  # type: ignore[arg-type]
        action=action,
        changed_fields=list(changed_fields or []),
        before_state=dict(before_state or {}),
        after_state=dict(after_state or {}),
        client_ip=client_ip,
        created_at=utc_now_iso(),
    )
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO post_audit_log (
                id, post_id, card_id, actor_role, action,
                changed_fields_json, before_json, after_json, client_ip, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.id,
                event.post_id,
                event.card_id,
                event.actor_role,
                event.action,
                json.dumps(event.changed_fields, ensure_ascii=False),
                json.dumps(event.before_state, ensure_ascii=False),
                json.dumps(event.after_state, ensure_ascii=False),
                event.client_ip,
                event.created_at,
            ),
        )
    return event


def list_post_audit_events(
    post_id: str,
    limit: int = 50,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[PostAuditEvent]:
    """Returns audit events for a post, newest first."""
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM post_audit_log WHERE post_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (post_id, max(1, int(limit))),
        ).fetchall()
    return [_row_to_post_audit_event(r) for r in rows]


def get_post_audit_event(
    event_id: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PostAuditEvent]:
    """Fetches a single audit event by id."""
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM post_audit_log WHERE id = ?",
            (event_id,),
        ).fetchone()
    if not row:
        return None
    return _row_to_post_audit_event(row)


# ==========================================
# Persona Versions (immutable history)
# ==========================================

def _canonical_profile_json(profile: Dict[str, Any]) -> str:
    """Canonical JSON used for storage and the version sha256."""
    return json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _persona_version_from_row(row: sqlite3.Row) -> PersonaVersion:
    return PersonaVersion(
        id=row["id"],
        version_no=row["version_no"],
        status=row["status"],
        profile=json.loads(row["profile_json"]),
        sha256=row["sha256"],
        parent_version_no=row["parent_version_no"],
        source_type=row["source_type"],
        created_by=row["created_by"],
        note=row["note"],
        created_at=row["created_at"],
        activated_at=row["activated_at"],
    )


def create_persona_version(
    profile: Dict[str, Any],
    source_type: str,
    created_by: str = "system",
    status: str = "candidate",
    parent_version_no: Optional[int] = None,
    note: Optional[str] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> PersonaVersion:
    """
    Append a new immutable persona version. version_no is allocated inside the
    same transaction as the insert (single-worker WAL deployment invariant).
    profile_json is never UPDATEd afterwards — only status/activated_at mutate.
    """
    profile_json = _canonical_profile_json(profile)
    sha = hashlib.sha256(profile_json.encode("utf-8")).hexdigest()
    now = utc_now_iso()
    activated_at = now if status == "active" else None

    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(version_no), 0) + 1 AS next_no FROM persona_versions"
        ).fetchone()
        version_no = int(row["next_no"])
        version_id = uuid4().hex
        conn.execute(
            """
            INSERT INTO persona_versions (
                id, version_no, status, profile_json, sha256, parent_version_no,
                source_type, created_by, note, created_at, activated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version_id, version_no, status, profile_json, sha,
                parent_version_no, source_type, created_by, note, now, activated_at,
            ),
        )

    return PersonaVersion(
        id=version_id,
        version_no=version_no,
        status=status,  # type: ignore[arg-type]
        profile=profile,
        sha256=sha,
        parent_version_no=parent_version_no,
        source_type=source_type,  # type: ignore[arg-type]
        created_by=created_by,  # type: ignore[arg-type]
        note=note,
        created_at=now,
        activated_at=activated_at,
    )


def get_persona_version(
    version_no: int,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaVersion]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM persona_versions WHERE version_no = ?", (version_no,)
        ).fetchone()
    return _persona_version_from_row(row) if row else None


def get_active_persona_version(
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaVersion]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM persona_versions WHERE status = 'active' "
            "ORDER BY version_no DESC LIMIT 1"
        ).fetchone()
    return _persona_version_from_row(row) if row else None


def list_persona_versions(
    limit: int = 50,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[PersonaVersion]:
    """Newest first."""
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM persona_versions ORDER BY version_no DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [_persona_version_from_row(r) for r in rows]


def persona_version_count(db_path: Path | str = DEFAULT_DB_PATH) -> int:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM persona_versions").fetchone()
    return int(row["c"]) if row else 0


def activate_persona_version(
    version_no: int,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaVersion]:
    """
    Atomically supersede the current active row(s) and activate the target.
    Returns the activated version, None when missing, raises ValueError on
    a rejected target.
    """
    now = utc_now_iso()
    with db_session(db_path) as conn:
        target = conn.execute(
            "SELECT status FROM persona_versions WHERE version_no = ?", (version_no,)
        ).fetchone()
        if not target:
            return None
        if target["status"] == "rejected":
            raise ValueError("cannot activate a rejected persona version")
        conn.execute(
            "UPDATE persona_versions SET status = 'superseded' WHERE status = 'active'"
        )
        conn.execute(
            "UPDATE persona_versions SET status = 'active', activated_at = ? "
            "WHERE version_no = ?",
            (now, version_no),
        )
    return get_persona_version(version_no, db_path=db_path)


def reject_persona_version(
    version_no: int,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaVersion]:
    """
    Mark a non-active persona version as rejected. Returns None when missing;
    raises ValueError for the active version or an already rejected row.
    """
    with db_session(db_path) as conn:
        target = conn.execute(
            "SELECT status FROM persona_versions WHERE version_no = ?", (version_no,)
        ).fetchone()
        if not target:
            return None
        if target["status"] == "active":
            raise ValueError("cannot reject the active persona version")
        if target["status"] == "rejected":
            raise ValueError("persona version already rejected")
        conn.execute(
            "UPDATE persona_versions SET status = 'rejected' WHERE version_no = ?",
            (version_no,),
        )
    return get_persona_version(version_no, db_path=db_path)


def rollback_persona_to(
    version_no: int,
    created_by: str = "admin",
    note: Optional[str] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaVersion]:
    """
    Create a NEW version copying the target's profile (source_type='rollback',
    parent_version_no=target) and activate it. The target row is never mutated.
    """
    target = get_persona_version(version_no, db_path=db_path)
    if not target:
        return None
    if target.status == "rejected":
        raise ValueError("cannot rollback to a rejected persona version")
    new_version = create_persona_version(
        profile=target.profile,
        source_type="rollback",
        created_by=created_by,
        status="candidate",
        parent_version_no=target.version_no,
        note=note,
        db_path=db_path,
    )
    return activate_persona_version(new_version.version_no, db_path=db_path)


logger = logging.getLogger(__name__)


# ==========================================
# Persona Briefs (operator-approved agent projection)
# ==========================================

def _persona_brief_from_row(row: sqlite3.Row) -> PersonaBrief:
    try:
        brief = json.loads(row["brief_json"] or "{}")
    except Exception:
        brief = {}
    return PersonaBrief(
        id=row["id"],
        persona_version_no=row["persona_version_no"],
        status=row["status"],
        brief=brief if isinstance(brief, dict) else {},
        created_at=row["created_at"],
        approved_at=row["approved_at"],
    )


def create_persona_brief(
    persona_version_no: int,
    brief: Dict[str, Any],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> PersonaBrief:
    """Stores a new draft brief; existing drafts for the same version are superseded."""
    now = utc_now_iso()
    brief_id = uuid4().hex
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE persona_briefs SET status = 'superseded' "
            "WHERE persona_version_no = ? AND status = 'draft'",
            (persona_version_no,),
        )
        conn.execute(
            """
            INSERT INTO persona_briefs (
                id, persona_version_no, status, brief_json, created_at, approved_at
            ) VALUES (?, ?, 'draft', ?, ?, NULL)
            """,
            (
                brief_id,
                persona_version_no,
                json.dumps(brief, ensure_ascii=False),
                now,
            ),
        )
    return PersonaBrief(
        id=brief_id,
        persona_version_no=persona_version_no,
        status="draft",
        brief=dict(brief),
        created_at=now,
        approved_at=None,
    )


def get_persona_brief(
    brief_id: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaBrief]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM persona_briefs WHERE id = ?", (brief_id,)
        ).fetchone()
    return _persona_brief_from_row(row) if row else None


def get_approved_brief_for_version(
    version_no: int,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaBrief]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM persona_briefs WHERE persona_version_no = ? AND status = 'approved' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (version_no,),
        ).fetchone()
    return _persona_brief_from_row(row) if row else None


def get_latest_approved_brief(
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaBrief]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM persona_briefs WHERE status = 'approved' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    return _persona_brief_from_row(row) if row else None


def approve_persona_brief(
    brief_id: str,
    edited_brief: Optional[Dict[str, Any]] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaBrief]:
    """
    Marks the brief approved and atomically supersedes other approved rows
    for the same persona version in one transaction. When `edited_brief` is
    given it replaces the stored content in the same step (validation is the
    caller's responsibility — see services/persona_brief.validate_brief).
    """
    now = utc_now_iso()
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT persona_version_no, status FROM persona_briefs WHERE id = ?",
            (brief_id,),
        ).fetchone()
        if not row:
            return None
        version_no = int(row["persona_version_no"])
        conn.execute(
            "UPDATE persona_briefs SET status = 'superseded' "
            "WHERE persona_version_no = ? AND status = 'approved' AND id != ?",
            (version_no, brief_id),
        )
        if edited_brief is not None:
            conn.execute(
                "UPDATE persona_briefs SET status = 'approved', approved_at = ?, brief_json = ? "
                "WHERE id = ?",
                (now, json.dumps(edited_brief, ensure_ascii=False), brief_id),
            )
        else:
            conn.execute(
                "UPDATE persona_briefs SET status = 'approved', approved_at = ? WHERE id = ?",
                (now, brief_id),
            )
    return get_persona_brief(brief_id, db_path=db_path)


def list_persona_briefs(
    version_no: Optional[int] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[PersonaBrief]:
    """Newest first; optionally filtered by persona version."""
    with db_session(db_path) as conn:
        if version_no is None:
            rows = conn.execute(
                "SELECT * FROM persona_briefs ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM persona_briefs WHERE persona_version_no = ? "
                "ORDER BY created_at DESC, rowid DESC",
                (version_no,),
            ).fetchall()
    return [_persona_brief_from_row(r) for r in rows]


# ==========================================
# Persona Suggestions (write-only structured agent queue)
# ==========================================

def _json_list(value: Optional[str]) -> List[Any]:
    try:
        parsed = json.loads(value or "[]")
    except Exception:
        return []
    return parsed if isinstance(parsed, list) else []


def _persona_suggestion_from_row(row: sqlite3.Row) -> PersonaSuggestion:
    try:
        patch = json.loads(row["patch_json"] or "{}")
    except Exception:
        patch = {}
    return PersonaSuggestion(
        id=row["id"],
        base_version_no=int(row["base_version_no"]),
        patch=patch if isinstance(patch, dict) else {},
        rationale=row["rationale"] or "",
        evidence=_json_list(row["evidence_json"]),
        flags=[str(f) for f in _json_list(row["flags_json"])],
        payload_hash=row["payload_hash"] or "",
        status=row["status"],
        created_by=row["created_by"],
        created_at=row["created_at"],
        reviewed_at=row["reviewed_at"],
        review_note=row["review_note"],
        resolution_version_no=row["resolution_version_no"],
    )


def create_persona_suggestion(
    suggestion: PersonaSuggestion,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> PersonaSuggestion:
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO persona_suggestions (
                id, base_version_no, patch_json, rationale, evidence_json,
                flags_json, payload_hash, status, created_by, created_at,
                reviewed_at, review_note, resolution_version_no
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                suggestion.id,
                suggestion.base_version_no,
                json.dumps(suggestion.patch, ensure_ascii=False),
                suggestion.rationale,
                json.dumps(suggestion.evidence, ensure_ascii=False),
                json.dumps(suggestion.flags, ensure_ascii=False),
                suggestion.payload_hash,
                suggestion.status,
                suggestion.created_by,
                suggestion.created_at,
                suggestion.reviewed_at,
                suggestion.review_note,
                suggestion.resolution_version_no,
            ),
        )
    stored = get_persona_suggestion(suggestion.id, db_path=db_path)
    return stored or suggestion


def get_persona_suggestion(
    suggestion_id: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaSuggestion]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM persona_suggestions WHERE id = ?",
            (suggestion_id,),
        ).fetchone()
    return _persona_suggestion_from_row(row) if row else None


def list_persona_suggestions(
    status: Optional[str] = None,
    limit: int = 100,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[PersonaSuggestion]:
    """Newest first; optionally filtered by exact status."""
    with db_session(db_path) as conn:
        if status is None:
            rows = conn.execute(
                "SELECT * FROM persona_suggestions ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM persona_suggestions WHERE status = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (status, max(1, int(limit))),
            ).fetchall()
    return [_persona_suggestion_from_row(r) for r in rows]


def count_pending_suggestions(db_path: Path | str = DEFAULT_DB_PATH) -> int:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM persona_suggestions WHERE status = 'pending'"
        ).fetchone()
    return int(row["c"]) if row else 0


def find_suggestion_by_hash(
    payload_hash: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaSuggestion]:
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM persona_suggestions WHERE payload_hash = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (payload_hash,),
        ).fetchone()
    return _persona_suggestion_from_row(row) if row else None


def update_suggestion_status(
    suggestion_id: str,
    status: str,
    review_note: Optional[str] = None,
    resolution_version_no: Optional[int] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[PersonaSuggestion]:
    """The only mutation permitted on an immutable suggestion row."""
    now = utc_now_iso()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE persona_suggestions
            SET status = ?, reviewed_at = ?, review_note = ?, resolution_version_no = ?
            WHERE id = ?
            """,
            (status, now, review_note, resolution_version_no, suggestion_id),
        )
    return get_persona_suggestion(suggestion_id, db_path=db_path)


# ==========================================
# Security audit log (shared sink — content is never logged, only metadata)
# ==========================================

def _security_audit_event_from_row(row: sqlite3.Row) -> SecurityAuditEvent:
    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except Exception:
        metadata = {}
    return SecurityAuditEvent(
        id=row["id"],
        actor_role=row["actor_role"],
        auth_method=row["auth_method"],
        action=row["action"],
        object_type=row["object_type"],
        object_ref=row["object_ref"],
        client_ip=row["client_ip"],
        metadata=metadata if isinstance(metadata, dict) else {},
        created_at=row["created_at"],
    )


def append_security_audit_event(
    actor_role: str,
    action: str,
    auth_method: Optional[str] = None,
    object_type: Optional[str] = None,
    object_ref: Optional[str] = None,
    client_ip: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Optional[SecurityAuditEvent]:
    """
    Appends a security audit entry. NEVER raises — audit must not break the
    request path; failures degrade to a logged warning.
    """
    event = SecurityAuditEvent(
        id=uuid4().hex,
        actor_role=actor_role,  # type: ignore[arg-type]
        auth_method=auth_method,
        action=action,
        object_type=object_type,
        object_ref=object_ref,
        client_ip=client_ip,
        metadata=dict(metadata or {}),
        created_at=utc_now_iso(),
    )
    try:
        with db_session(db_path) as conn:
            conn.execute(
                """
                INSERT INTO security_audit_log (
                    id, actor_role, auth_method, action, object_type,
                    object_ref, client_ip, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.actor_role,
                    event.auth_method,
                    event.action,
                    event.object_type,
                    event.object_ref,
                    event.client_ip,
                    json.dumps(event.metadata, ensure_ascii=False),
                    event.created_at,
                ),
            )
    except Exception:
        logger.warning(
            "security audit write failed for action=%s role=%s",
            action, actor_role, exc_info=True,
        )
        return None
    return event


def list_security_audit_events(
    action: Optional[str] = None,
    limit: int = 100,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> List[SecurityAuditEvent]:
    """Newest first; optionally filtered by action."""
    with db_session(db_path) as conn:
        if action:
            rows = conn.execute(
                "SELECT * FROM security_audit_log WHERE action = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (action, max(1, int(limit))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM security_audit_log "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
    return [_security_audit_event_from_row(r) for r in rows]

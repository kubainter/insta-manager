from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from uuid import uuid4
import sys

# On Windows, force ProactorEventLoop so that subprocess_exec works in MCP stdio.
# Uvicorn workers spawned by reload=True bypass run.py and import this file directly,
# so the policy must be set here to affect the actual worker event loop.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import cv2
from PIL import Image
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from dotenv import load_dotenv

# Tests and hardened workers can opt out of implicit .env loading. Production
# behavior is unchanged: local runtime still loads .env by default.
if os.getenv("PUBLISHER_DISABLE_DOTENV", "").strip().lower() not in {"1", "true", "yes", "on"}:
    load_dotenv()

from contracts.llm_copywriter import BoardGameContext, HookGenerationRequest, ToneStyle
from contracts.proactive_radar import HotnessGame, ShelfGameSummary, IdeaSuggestion
from core.bgg_csv_parser import parse_bgg_csv
from core.copy_engine import CopyEngine, sanitize_llm_artifacts
from core.db import (
    CAPTION_TEXT_FIELDS,
    DEFAULT_DB_PATH,
    PostVersionConflictError,
    activate_persona_version,
    append_post_audit_event,
    append_security_audit_event,
    approve_persona_brief,
    canonicalize_source_url,
    claim_post_for_publish,
    count_candidates_by_statuses,
    count_new_candidates_older_than,
    count_pending_suggestions,
    count_recent_publishes,
    create_card,
    create_persona_brief,
    create_persona_suggestion,
    create_persona_version,
    create_post,
    create_signature,
    delete_card,
    delete_publisher,
    delete_signature,
    find_suggestion_by_hash,
    get_active_persona_version,
    get_approved_brief_for_version,
    get_board_game,
    get_candidate,
    get_candidate_by_promoted_card_id,
    get_card,
    get_game_memory,
    get_latest_approved_brief,
    get_persona_brief,
    get_persona_suggestion,
    get_persona_version,
    get_post,
    get_post_audit_event,
    get_post_by_card_id,
    get_publisher_by_name,
    get_signature,
    init_db,
    list_board_games,
    list_campaign_candidates_due_within,
    list_candidate_refs_by_statuses,
    list_candidates,
    list_cards,
    list_persona_briefs,
    list_persona_suggestions,
    list_persona_versions,
    list_post_audit_events,
    list_posts_with_provenance,
    list_publishers,
    list_recent_published_posts,
    list_security_audit_events,
    list_shelf_summaries,
    list_signatures,
    move_card,
    persona_version_count,
    postpone_card,
    promote_candidate_to_card,
    reject_card,
    reject_persona_version,
    restore_rejected_card,
    rollback_persona_to,
    search_board_games,
    set_post_publish_error,
    set_post_schedule,
    set_signature_default,
    update_candidate_fields,
    update_card,
    update_game_last_posted,
    update_post,
    update_post_insights,
    update_publisher,
    update_signature,
    update_suggestion_status,
    upsert_board_game,
    upsert_candidate,
    upsert_publisher_map,
    verify_publisher,
)
from core.export import ExportPipeline
from core.models import (
    IG_CAPTION_MAX_CHARS,
    IG_HASHTAG_MAX,
    BoardGame,
    BatchCandidateDecision,
    CandidateDecision,
    ContentAngle,
    ContentCandidate,
    DuplicateCardPayload,
    EvidenceItem,
    HookVariant,
    KanbanCard,
    KanbanCardCreate,
    KanbanCardUpdate,
    KanbanStatus,
    PersonaSuggestion,
    Post,
    PostCreate,
    PostUpdate,
    PublishTarget,
    PublisherMapCreate,
    PublisherMapUpdate,
    RejectCardPayload,
    SignatureCreate,
    SignatureUpdate,
    utc_now_iso,
    validate_publishable,
)
from core.media_metadata import strip_image_metadata
from core.photo_engine import (
    PhotoConfig,
    PhotoEngine,
    load_pil_rgb_bounded,
    safe_cv2_read_bounded,
    safe_cv2_write,
    save_image_srgb,
)
from core.publishers import resolve_publisher_tag, seed_default_publishers, sync_publishers_from_games
from core.renderer import Composer4K
from services.alerter import send_alert
from services.auth import (
    ActorContext,
    SESSION_COOKIE_NAME,
    check_agent_llm_quota,
    check_agent_persona_read_quota,
    check_agent_suggestion_quota,
    check_agent_upload_quota,
    get_agent_quota_status,
    get_agent_token,
    get_client_ip,
    idempotency_store,
    is_agent_access_enabled,
    is_agent_forbidden_path,
    is_auth_required,
    is_public_mode,
    login_rate_limiter,
    maybe_alert_agent_login,
    mint_session_cookie,
    release_agent_llm_quota,
    require_admin,
    resolve_request_actor,
    set_agent_access_enabled,
    validate_auth_startup_config,
    verify_bearer_token,
    verify_credentials,
    verify_session_cookie,
)
from services import photo_ops
from services import presence as presence_service
from core.media_validator import (
    VIDEO_EXTENSIONS,
    resolve_safe_media_path,
    validate_media_for_instagram,
    validate_uploaded_bytes,
)
from services.bgg import BGGClient
from services.crosspost import CrosspostService
from services.game_facts import enrich_game_facts
from services.game_memory import memory_prompt_payload, normalize_title, refresh_game_memory
from services.gamefound_impl import GamefoundRadar
from services.kickstarter_impl import KickstarterRadar
from services.llm_copywriter_impl import LLMCopywriter
from services.media_links import media_links
from services.meta_publisher_impl import MetaPublisher, MetaPublisherError, REQUIRED_UNIFIED_SCOPES
from services.persona import (
    PersonaService,
    load_legacy_persona_file,
    load_persona,
    normalize_caption_for_compare,
    sync_legacy_persona_file,
)
from services.persona_brief import build_brief_projection, validate_brief
from services.persona_schema import validate_persona_profile
from services.persona_suggestions import (
    PersonaSuggestionPayload,
    SuggestionOperation,
    apply_operations,
    compute_payload_hash,
    operations_patch,
    validate_suggestion,
)
from services.proactive_radar_impl import URGENCY_ORDER, ProactiveRadar, _normalize_name
from services.rss_radar import PublisherNewsRadar
from services.scheduler import PublishScheduler, build_publish_media, execute_publish_pipeline
from services.shelf_sync import SHELF_CSV_PATH, sync_collection_csv
from services.token_manager import TokenManager

# Initialize logging
logging.basicConfig(level=logging.INFO)
# httpx/httpcore log every request URL at INFO — tokens travel in query
# params (refresh endpoints), so silence them to keep secrets out of console.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("insta_manager")

# Export packages dir — tests/E2E override via PUBLISHER_EXPORT_DIR so they
# never litter the real ./exports with throwaway post_* folders.
EXPORTS_DIR = os.getenv("PUBLISHER_EXPORT_DIR", "exports")

# Ensure base directories exist
for p in ["assets/covers", "assets/fonts", "assets/templates", "assets/uploads", EXPORTS_DIR, "frontend"]:
    Path(p).mkdir(parents=True, exist_ok=True)

# Initialize database
init_db(DEFAULT_DB_PATH)
seed_default_publishers(DEFAULT_DB_PATH)

async def _startup_forum_curation():
    try:
        logger.info("Starting background BGG forum batch curation...")
        curated = await bgg_forum_scraper.curate_threads(force_refresh=True)
        logger.info(f"BGG forum batch curation completed: {len(curated)} threads cached.")
    except Exception as e:
        logger.warning(f"Startup forum curation encountered an issue (non-fatal): {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_auth_startup_config()
    try:
        await token_manager.startup_catchup()
    except Exception as e:
        logger.warning(f"Social credential startup catch-up failed (non-fatal): {e}")
    await publish_scheduler.start()
    asyncio.create_task(_startup_forum_curation())
    yield
    await publish_scheduler.stop()


_PUBLIC_AT_IMPORT = is_public_mode()
app = FastAPI(
    title="Insta Manager API (@botan_gra_sam)",
    version="1.0.0",
    description="Social media publisher and management engine for tabletop creators",
    lifespan=lifespan,
    docs_url=None if _PUBLIC_AT_IMPORT else "/docs",
    redoc_url=None if _PUBLIC_AT_IMPORT else "/redoc",
    openapi_url=None if _PUBLIC_AT_IMPORT else "/openapi.json",
)

APP_PORT = int(os.getenv("APP_PORT", "8000"))
LOCAL_CORS_ORIGINS = [
    f"http://localhost:{APP_PORT}",
    f"http://127.0.0.1:{APP_PORT}",
    f"http://[::1]:{APP_PORT}",
]
_PUBLIC_APP_ORIGIN = os.getenv("PUBLIC_APP_ORIGIN", "").strip().rstrip("/")
_CORS_ORIGINS = ([_PUBLIC_APP_ORIGIN] if _PUBLIC_APP_ORIGIN else []) if _PUBLIC_AT_IMPORT else LOCAL_CORS_ORIGINS

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=_PUBLIC_AT_IMPORT,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1024)

# When the app sits behind a tunnel (ngrok), only the one-shot media endpoint
# may be public — admin UI and mutating endpoints stay localhost-only.
# Tunneled requests arrive with a non-local Host header (e.g. abc.ngrok.io).
# In DEPLOYMENT_MODE=public (VPS behind Caddy), the full auth middleware owns
# access control instead of the localhost Host-header guard.
PUBLIC_MEDIA_ONLY = os.getenv("PUBLIC_MEDIA_ONLY", "1").strip().lower() not in (
    "0", "false", "no", "off",
)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "testserver"}


@app.middleware("http")
async def public_media_only_guard(request: Request, call_next):
    if PUBLIC_MEDIA_ONLY and not is_public_mode():
        host = (request.headers.get("host") or "").split(":")[0].lower()
        if host not in _LOCAL_HOSTS and not request.url.path.startswith("/media/"):
            return JSONResponse({"detail": "Not found"}, status_code=404)
    return await call_next(request)


LOCAL_CLIENT_HEADER = "X-Insta-Manager-Client"
LOCAL_CLIENT_VALUE = "local-ui"
_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_DOCS_PATHS = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
_MEDIA_SANDBOX_CSP = "default-src 'none'; img-src 'self'; media-src 'self'; sandbox"


def _is_public_unauth_path(method: str, path: str) -> bool:
    if method in ("GET", "HEAD") and path == "/":
        return True
    if path.startswith("/static/"):
        return True
    if method == "POST" and path == "/api/auth/login":
        return True
    if method in ("GET", "HEAD") and path.startswith("/media/once/"):
        return True
    return False


def _attach_media_security_headers(path: str, response) -> None:
    if path.startswith("/media/once/") or path.startswith("/assets/") or path.startswith("/exports/"):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = _MEDIA_SANDBOX_CSP
        if path.startswith("/media/once/"):
            response.headers["Cache-Control"] = "no-store"


_APP_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
}


def _attach_app_security_headers(response) -> None:
    for key, value in _APP_SECURITY_HEADERS.items():
        if key not in response.headers:
            response.headers[key] = value
    if is_public_mode() and "Strict-Transport-Security" not in response.headers:
        response.headers["Strict-Transport-Security"] = "max-age=15552000"


def _attach_static_cache_headers(path: str, response) -> None:
    if not path.startswith("/static/") or "Cache-Control" in response.headers:
        return
    if path.startswith("/static/dist/") or path.startswith("/static/vendor/"):
        response.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    else:
        response.headers["Cache-Control"] = "no-cache"


def _deny(status_code: int, detail: str, headers: Optional[Dict[str, str]] = None) -> JSONResponse:
    response = JSONResponse({"detail": detail}, status_code=status_code, headers=headers)
    _attach_app_security_headers(response)
    return response


@app.middleware("http")
async def local_client_boundary_guard(request: Request, call_next):
    path = request.url.path
    method = request.method.upper()

    # 1. Disable OpenAPI/Swagger in public mode (covers dynamic env changes in tests too)
    if is_public_mode() and path in _DOCS_PATHS:
        return _deny(404, "Not found")

    # 2. Resolve ActorContext (Bearer or Cookie)
    auth_header = request.headers.get("authorization")
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
    actor: Optional[ActorContext] = None

    if auth_header:
        ip = get_client_ip(request)
        if login_rate_limiter.is_limited(ip):
            return _deny(429, "Too many failed authentication attempts", headers={"Retry-After": "900"})
        actor = verify_bearer_token(auth_header)
        if actor is None:
            login_rate_limiter.record_failure(ip)
            return _deny(401, "Invalid bearer token")
    else:
        raw_cookie_header = request.headers.get("cookie", "")
        cookie_name_re = rf"(?:^|;\s*){re.escape(SESSION_COOKIE_NAME)}(?:=|;|$)"
        cookie_present = cookie_val is not None or re.search(cookie_name_re, raw_cookie_header) is not None
        if cookie_present:
            actor = verify_session_cookie(cookie_val)
            if actor is None:
                return _deny(401, "Invalid session cookie")

    # 3. Enforce authentication when DEPLOYMENT_MODE=public or REQUIRE_AUTH_LOCAL=1
    if is_auth_required():
        if not _is_public_unauth_path(method, path):
            if actor is None:
                return _deny(401, "Authentication required")
            request.state.actor = actor
            if actor.role == "agent" and is_agent_forbidden_path(method, path):
                return _deny(403, "Forbidden for agent role")
    else:
        if actor is None:
            actor = ActorContext(role="admin", auth_method="local_loopback", expires_at=None)
        request.state.actor = actor
        if actor.role == "agent" and is_agent_forbidden_path(method, path):
            return _deny(403, "Forbidden for agent role")

    # 4. CSRF / local-client boundary for mutating /api/* calls
    #    Bearer-authenticated REST API clients satisfy CSRF without X-Insta-Manager-Client.
    #    POST /api/auth/login is allowed from browser forms/tests without prior session.
    if path.startswith("/api/") and method in _MUTATING_METHODS:
        is_bearer = actor is not None and actor.auth_method == "bearer"
        is_login = path == "/api/auth/login"
        if not is_bearer and not is_login and request.headers.get(LOCAL_CLIENT_HEADER) != LOCAL_CLIENT_VALUE:
            return _deny(403, "Forbidden")

    response = await call_next(request)
    _attach_media_security_headers(path, response)
    _attach_static_cache_headers(path, response)
    _attach_app_security_headers(response)
    return response


# Single-render semaphore to protect low-RAM VPS (e.g. GCP e2-micro 1 GB RAM)
_RENDER_SEMAPHORE = asyncio.Semaphore(1)


# Services
bgg_client = BGGClient()
from services.bgg_forum_impl import BGGForumScraper
from services.forum_researcher import ForumResearcher, BotexResearcher
bgg_forum_scraper = BGGForumScraper(bgg_client)
forum_researcher = ForumResearcher()
botex_researcher = forum_researcher
photo_engine = PhotoEngine()
composer = Composer4K()
copy_engine = CopyEngine()
export_pipeline = ExportPipeline(EXPORTS_DIR)
llm_copywriter = LLMCopywriter()
radar_engine = ProactiveRadar()
token_manager = TokenManager()
meta_publisher = MetaPublisher(token_manager=token_manager)
publish_scheduler = PublishScheduler(meta_publisher, token_manager=token_manager)
persona_service = PersonaService(llm_copywriter)
crosspost = CrosspostService(token_manager=token_manager)
rss_radar = PublisherNewsRadar()
# BGG per-thing RSS feeds (boardgamegeek.com/rss/thing/<id>) — forum threads,
# session reports and image uploads around each shelf game.
community_radar = PublisherNewsRadar(feeds=[], trigger_type="community_activity")
gamefound_radar = GamefoundRadar()
kickstarter_radar = KickstarterRadar()


def _game_to_context(game: Optional[BoardGame]) -> Optional[BoardGameContext]:
    if game is None:
        return None
    return BoardGameContext(
        id=game.id,
        name=game.name,
        year_published=game.year_published,
        weight=game.weight,
        rating_avg=game.rating_avg,
        user_rating=game.user_rating,
        last_posted_at=game.last_posted_at,
        publishers=game.publishers,
        mechanics=game.mechanics,
    )


def _ref_to_context(game_ref: Optional[Dict[str, Any]]) -> Optional[BoardGameContext]:
    """BoardGameContext from a game_ref snapshot (BGG game outside the shelf)."""
    if not game_ref or not game_ref.get("name"):
        return None
    return BoardGameContext(
        id=str(game_ref.get("id") or game_ref.get("bgg_id") or ""),
        name=game_ref["name"],
        year_published=game_ref.get("year_published"),
        publishers=game_ref.get("publishers") or [],
        mechanics=game_ref.get("mechanics") or [],
        designers=game_ref.get("designers") or [],
        min_players=game_ref.get("min_players"),
        max_players=game_ref.get("max_players"),
        min_playtime=game_ref.get("min_playtime"),
        max_playtime=game_ref.get("max_playtime"),
    )


async def _enrich_copy_context(game_ctx: Optional[BoardGameContext]) -> Optional[BoardGameContext]:
    """Best-effort BGG enrichment for copy prompts; never blocks copy generation."""
    if game_ctx is None:
        return None
    return await enrich_game_facts(game_ctx, bgg_client=bgg_client)


def _memory_for_game(game_ctx: Optional[BoardGameContext]) -> Optional[Dict[str, Any]]:
    """Best-effort lookup of the creator's historical memory for a game."""
    if game_ctx is None:
        return None
    candidates = [str(game_ctx.id or "")]
    normalized = normalize_title(game_ctx.name or "")
    if normalized:
        candidates.append(f"ref:{normalized}")
    for candidate in dict.fromkeys(c for c in candidates if c):
        record = get_game_memory(candidate)
        payload = memory_prompt_payload(record)
        if payload:
            return payload
    return None


AGENT_ALLOWED_STAGES = {"ideas", "preparing", "studio"}
AGENT_PRIVILEGED_POST_FIELDS = {
    "is_approved",
    "scheduled_for",
    "external_id",
    "permalink",
    "published_at",
    "publish_status",
    "publish_error",
    "insights",
}
CONTENT_MUTATION_FIELDS = {
    "caption",
    "generated_caption",
    "threads_caption",
    "first_comment",
    "media_paths",
    "thumbnail_url",
}
AUDIT_TRACKED_FIELDS = (
    "caption",
    "generated_caption",
    "threads_caption",
    "first_comment",
    "persona_version",
    "copy_engine",
    "caption_version",
    "draft_notes",
    "handoff_state",
    "operator_note",
    "operator_note_author",
    "media_paths",
    "thumbnail_url",
    "publish_targets",
    "is_test",
    "is_approved",
    "scheduled_for",
    "card_status",
)
THREADS_MAX_CHARS = 500
_HASHTAG_COUNT_RE = re.compile(r"(?<!\w)#\w+")


def _json_safe(value: Any) -> Any:
    """Returns a JSON-shaped copy so audit snapshots never fail serialization."""
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _audit_snapshot(post: Post, card: Optional[KanbanCard] = None) -> Dict[str, Any]:
    if card is None:
        card = get_card(post.kanban_card_id)
    snapshot: Dict[str, Any] = {}
    for field in AUDIT_TRACKED_FIELDS:
        if field == "card_status":
            snapshot[field] = card.status if card else None
        else:
            snapshot[field] = getattr(post, field, None)
    return _json_safe(snapshot)


def _append_audit(
    post: Post,
    actor_role: str,
    action: str,
    *,
    card: Optional[KanbanCard] = None,
    changed_fields: Optional[List[str]] = None,
    before_state: Optional[Dict[str, Any]] = None,
    after_state: Optional[Dict[str, Any]] = None,
    request: Optional[Request] = None,
):
    client_ip = get_client_ip(request) if request is not None else None
    return append_post_audit_event(
        post.id,
        actor_role,
        action,
        card_id=(card.id if card else post.kanban_card_id),
        changed_fields=changed_fields or [],
        before_state=before_state or {},
        after_state=after_state or {},
        client_ip=client_ip,
    )


def _caption_version_conflict_detail(post: Post, code: str) -> Dict[str, Any]:
    return {
        "code": code,
        "message": "Treść posta zmieniła się w innej sesji. Zapis został wstrzymany; odśwież i rozwiąż konflikt.",
        "current_caption_version": post.caption_version,
        "current_updated_at": post.updated_at,
        "current_caption": post.caption,
        "current_generated_caption": post.generated_caption,
        "current_threads_caption": post.threads_caption,
        "current_first_comment": post.first_comment,
    }


def _safe_media_path_or_400(raw_path: str) -> Path:
    try:
        return resolve_safe_media_path(raw_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _validate_post_media_payload(update_data: Dict[str, Any]) -> None:
    if "media_paths" in update_data:
        for raw in update_data.get("media_paths") or []:
            if raw and str(raw).strip():
                _safe_media_path_or_400(str(raw))
    if "thumbnail_url" in update_data:
        thumb = update_data.get("thumbnail_url")
        if thumb and str(thumb).strip():
            _safe_media_path_or_400(str(thumb))


def _post_media_inputs(post: Post) -> List[str]:
    media = [str(p).strip() for p in (post.media_paths or []) if p and str(p).strip()]
    if not media and post.thumbnail_url and post.thumbnail_url.strip():
        media = [post.thumbnail_url.strip()]
    return media


def _publisher_names_for_post(post: Post) -> List[str]:
    card = get_card(post.kanban_card_id)
    if not card:
        return []
    if card.board_game_id:
        game = get_board_game(card.board_game_id)
        return list(game.publishers or []) if game else []
    if card.game_ref:
        try:
            ref = json.loads(card.game_ref)
        except Exception:
            ref = {}
        if isinstance(ref, dict):
            publishers = ref.get("publishers") or []
            return [str(p) for p in publishers if p]
    return []


def _publisher_preflight_info(post: Post, caption: str) -> Dict[str, Any]:
    for publisher_name in _publisher_names_for_post(post):
        entry = get_publisher_by_name(publisher_name)
        if not entry or not entry.ig_handle or not entry.is_verified:
            continue
        handle = entry.ig_handle if entry.ig_handle.startswith("@") else f"@{entry.ig_handle}"
        mentioned = handle.lower() in caption.lower()
        warning = None
        if not mentioned:
            warning = f"Wydawca {publisher_name} ma zweryfikowany handle {handle}, ale nie występuje w podpisie."
        return {
            "checked": True,
            "publisher_name": publisher_name,
            "ig_handle": handle,
            "mentioned": mentioned,
            "missing": not mentioned,
            "warning": warning,
        }
    return {
        "checked": False,
        "publisher_name": None,
        "ig_handle": None,
        "mentioned": False,
        "missing": False,
        "warning": None,
    }


def _dedupe_messages(messages: List[str]) -> List[str]:
    seen = set()
    result = []
    for message in messages:
        if message not in seen:
            seen.add(message)
            result.append(message)
    return result


def _build_post_preflight(post: Post) -> Dict[str, Any]:
    caption = (post.caption or post.generated_caption or "").strip()
    threads_caption = (post.threads_caption or "").strip()
    preview_post = post.model_copy(update={"is_approved": True})
    text_issues = validate_publishable(preview_post)

    media_inputs = _post_media_inputs(post)
    media_report = validate_media_for_instagram(media_inputs, post.publish_targets)
    blocking_issues = _dedupe_messages(text_issues + list(media_report.get("blocking_issues") or []))
    warnings = _dedupe_messages(list(media_report.get("warnings") or []))

    hashtag_count = len(_HASHTAG_COUNT_RE.findall(caption))
    threads_hashtag_count = len(_HASHTAG_COUNT_RE.findall(threads_caption))
    publisher_info = _publisher_preflight_info(post, caption)
    if publisher_info.get("warning"):
        warnings.append(publisher_info["warning"])
    if threads_caption and len(threads_caption) > THREADS_MAX_CHARS:
        warnings.append(f"Wariant Threads przekracza {THREADS_MAX_CHARS} znaków (ma {len(threads_caption)}).")
    if threads_hashtag_count:
        warnings.append(f"Wariant Threads zawiera hashtagi ({threads_hashtag_count}) — profil używa ich tylko na IG.")

    warnings = _dedupe_messages(warnings)

    targets = set(post.publish_targets or ["instagram"])
    threads_only = targets == {"threads"}
    effective_caption = (threads_caption or caption).strip() if threads_only else caption
    caption_hashtag_count = threads_hashtag_count if threads_only else hashtag_count
    checks: List[Dict[str, str]] = []

    # media
    media_items = media_report.get("items") or []
    media_blocking = list(media_report.get("blocking_issues") or [])
    if media_blocking or any(not item.get("ok") for item in media_items):
        media_status = "error"
        media_detail = "; ".join(media_blocking) or f"{sum(1 for i in media_items if not i.get('ok'))} plik(ów) z błędem"
    elif media_report.get("warnings"):
        media_status = "warn"
        media_detail = "; ".join(media_report["warnings"])
    elif not media_inputs and threads_only:
        media_status = "ok"
        media_detail = "Threads-only — media nie są wymagane"
    elif not media_inputs:
        media_status = "error"
        media_detail = "Brak mediów"
    else:
        media_status = "ok"
        media_detail = f"{len(media_items)} plik(ów) OK"
    checks.append({"id": "media", "label": "Media", "status": media_status, "detail": media_detail})

    # caption (IG text; for threads-only validate_publishable uses threads_caption)
    caption_issues: List[str] = []
    if not effective_caption:
        caption_issues.append("Brak treści podpisu")
    if len(effective_caption) > IG_CAPTION_MAX_CHARS:
        caption_issues.append(f"Przekracza {IG_CAPTION_MAX_CHARS} znaków")
    if not threads_only and hashtag_count > IG_HASHTAG_MAX:
        caption_issues.append(f"Za dużo hashtagów ({hashtag_count}/{IG_HASHTAG_MAX})")
    checks.append({
        "id": "caption",
        "label": "Opis IG",
        "status": "error" if caption_issues else "ok",
        "detail": "; ".join(caption_issues) if caption_issues else f"{len(effective_caption)}/{IG_CAPTION_MAX_CHARS} zn. · {caption_hashtag_count}/{IG_HASHTAG_MAX} hashtagów",
    })

    # threads
    if "threads" not in targets and not threads_only:
        threads_check = {"id": "threads", "label": "Wariant Threads", "status": "skip", "detail": "Threads nie jest celem publikacji"}
    else:
        threads_issues = []
        if not threads_caption:
            threads_issues.append("Brak wariantu Threads")
        if threads_caption and len(threads_caption) > THREADS_MAX_CHARS:
            threads_issues.append(f"Przekracza {THREADS_MAX_CHARS} znaków")
        if threads_hashtag_count:
            threads_issues.append(f"Zawiera hashtagi ({threads_hashtag_count})")
        if not threads_issues:
            threads_status = "ok"
            threads_detail = f"{len(threads_caption)}/{THREADS_MAX_CHARS} zn. · bez hashtagów"
        elif threads_caption and len(threads_caption) > THREADS_MAX_CHARS:
            threads_status = "error"
            threads_detail = "; ".join(threads_issues)
        else:
            threads_status = "warn"
            threads_detail = "; ".join(threads_issues)
        threads_check = {"id": "threads", "label": "Wariant Threads", "status": threads_status, "detail": threads_detail}
    checks.append(threads_check)

    # publisher
    if not publisher_info.get("checked"):
        publisher_check = {"id": "publisher", "label": "Handle wydawcy", "status": "skip", "detail": "Brak wydawcy z listy / brak zweryfikowanego handle"}
    elif publisher_info.get("mentioned"):
        publisher_check = {"id": "publisher", "label": "Handle wydawcy", "status": "ok", "detail": f"{publisher_info['ig_handle']} w opisie"}
    else:
        publisher_check = {"id": "publisher", "label": "Handle wydawcy", "status": "warn", "detail": f"{publisher_info['ig_handle']} nie występuje w opisie"}
    checks.append(publisher_check)

    return {
        "post_id": post.id,
        "ok": not blocking_issues,
        "blocking_issues": blocking_issues,
        "warnings": warnings,
        "text_checks": {
            "blocking_issues": text_issues,
            "validate_publishable_ignoring_approval": text_issues,
        },
        "media": media_report,
        "media_checks": media_report,
        "media_inputs": media_inputs,
        "hashtag_count": hashtag_count,
        "threads_hashtag_count": threads_hashtag_count,
        "ig_char_count": len(caption),
        "threads_char_count": len(threads_caption),
        "character_counts": {
            "instagram": len(caption),
            "threads": len(threads_caption),
        },
        "limits": {
            "instagram_caption_max": IG_CAPTION_MAX_CHARS,
            "threads_caption_max": THREADS_MAX_CHARS,
            "hashtag_max": IG_HASHTAG_MAX,
        },
        "publisher": publisher_info,
        "publisher_handle_missing": bool(publisher_info.get("missing")),
        "checks": checks,
        "threads": {
            "in_targets": "threads" in targets,
            "threads_only": threads_only,
            "has_caption": bool(threads_caption),
            "char_count": len(threads_caption),
            "hashtag_count": threads_hashtag_count,
        },
        "is_approved": post.is_approved,
        "is_test": post.is_test,
        "checked_at": utc_now_iso(),
    }


def _local_media_token_check(media_inputs: List[str]) -> Dict[str, Any]:
    """Exercises mint/resolve/revoke locally; no external network calls happen here."""
    items: List[Dict[str, Any]] = []
    seen = set()
    for raw_path in media_inputs:
        if raw_path in seen:
            continue
        seen.add(raw_path)
        item: Dict[str, Any] = {"path": raw_path, "ok": False, "skipped": True}
        items.append(item)
        try:
            resolved = resolve_safe_media_path(raw_path)
        except ValueError as exc:
            item["error"] = "one-shot media token check failed"
            continue
        if not resolved.exists() or not resolved.is_file():
            item["error"] = "media file does not exist"
            continue
        token = media_links.mint(resolved)
        try:
            roundtrip = media_links.resolve(token, enforce_roots=True)
            media_links.revoke(token)
            revoked_ok = media_links.resolve(token, enforce_roots=True) is None
            item["skipped"] = False
            item["ok"] = bool(
                roundtrip is not None
                and os.path.normcase(str(roundtrip)) == os.path.normcase(str(resolved))
                and revoked_ok
            )
            if roundtrip is None:
                item["error"] = "minted token did not resolve"
            elif not revoked_ok:
                item["error"] = "revoked token still resolves"
        finally:
            media_links.revoke(token)
    return {
        "ok": bool(items) and all(bool(item.get("ok")) for item in items),
        "items": items,
    }


# ============================================================
# Kanban & Posts Endpoints
# ============================================================

def card_to_full_dict(card: KanbanCard) -> Dict[str, Any]:
    c_dict = card.model_dump()
    if card.board_game_id:
        game = get_board_game(card.board_game_id)
        if game:
            c_dict["board_game"] = game.model_dump()
    post = get_post_by_card_id(card.id)
    if not post:
        post = create_post(PostCreate(kanban_card_id=card.id, platform="instagram"))
    post_dict = post.model_dump()
    post_dict["publish_issues"] = validate_publishable(post)
    c_dict["post"] = post_dict
    source_candidate = get_candidate_by_promoted_card_id(card.id)
    if source_candidate:
        c_dict["source_candidate"] = source_candidate.model_dump()
    return c_dict


@app.get("/api/kanban")
def get_kanban_board():
    """Returns cards grouped by status column."""
    all_cards = list_cards()
    columns: Dict[str, List[Dict[str, Any]]] = {
        "ideas": [],
        "preparing": [],
        "studio": [],
        "approved": [],
        "scheduled": [],
        "published": [],
        "archived": [],
    }
    for card in all_cards:
        c_dict = card_to_full_dict(card)
        col = card.status if card.status in columns else "ideas"
        columns[col].append(c_dict)

    return {"columns": columns}


def _extract_idempotency_key(request: Request) -> Optional[str]:
    """Validates the optional Idempotency-Key header (max 128 chars)."""
    key = request.headers.get("idempotency-key")
    if key is None:
        return None
    key = key.strip()
    if not key:
        return None
    if len(key) > 128:
        raise HTTPException(status_code=400, detail="Idempotency-Key przekracza 128 znaków.")
    return key


@app.post("/api/kanban")
def api_create_card(
    card_in: KanbanCardCreate,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    if actor.role == "agent" and (
        card_in.status not in AGENT_ALLOWED_STAGES or card_in.scheduled_for is not None
    ):
        raise HTTPException(status_code=403, detail="Agent może tworzyć wyłącznie robocze karty w ideas/preparing/studio.")
    idem_key = _extract_idempotency_key(request)
    scope_key = None
    payload_hash = ""
    if idem_key:
        payload_hash = hashlib.sha256(
            json.dumps(card_in.model_dump(), sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        scope_key = (actor.role, "POST:/api/kanban", idem_key)
        cached = idempotency_store.lookup(scope_key, payload_hash)
        if cached is not None:
            return JSONResponse(cached, headers={"X-Idempotent-Replay": "true"})
    card = create_card(card_in)
    # Auto-create linked post record with draft notes if provided
    post = create_post(PostCreate(
        kanban_card_id=card.id,
        platform="instagram",
        draft_notes=card_in.draft_notes,
        is_test=card_in.is_test,
    ))
    _append_audit(
        post,
        actor.role,
        "card_created",
        card=card,
        changed_fields=list(AUDIT_TRACKED_FIELDS),
        before_state={},
        after_state=_audit_snapshot(post, card),
        request=request,
    )
    result = card_to_full_dict(card)
    if scope_key is not None:
        idempotency_store.store(scope_key, payload_hash, result)
    return result


@app.put("/api/kanban/{card_id}")
def api_update_card(
    card_id: str,
    card_update: KanbanCardUpdate,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    existing = get_card(card_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Card not found")
    post = get_post_by_card_id(card_id)
    if not post:
        post = create_post(PostCreate(kanban_card_id=card_id, platform="instagram"))

    update_data = card_update.model_dump(exclude_unset=True)
    target_status = card_update.status or existing.status
    if actor.role == "agent" and (
        existing.status not in AGENT_ALLOWED_STAGES
        or target_status not in AGENT_ALLOWED_STAGES
        or post.is_approved
        or post.scheduled_for is not None
        or existing.scheduled_for is not None
        or card_update.scheduled_for is not None
    ):
        raise HTTPException(status_code=403, detail="Agent może edytować wyłącznie niezatwierdzone robocze karty w ideas/preparing/studio.")
    if existing.status == "published" or post.publish_status == "published":
        raise HTTPException(status_code=409, detail="Opublikowana karta jest tylko do odczytu.")
    if existing.status == "archived" or target_status == "archived":
        raise HTTPException(status_code=409, detail="Użyj akcji Odrzuć / Przywróć, aby zmienić etap tej karty.")

    before = _audit_snapshot(post, existing)
    card = update_card(card_id, card_update)
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")
    if "draft_notes" in update_data:
        post = update_post(post.id, PostUpdate(draft_notes=card_update.draft_notes)) or post
    else:
        post = get_post_by_card_id(card_id) or post

    # Plan 072: publish targets follow the card's media_format — preflight and
    # publishing read post.publish_targets, not card.media_format. Only sync
    # when media_format is explicitly part of the update payload.
    publish_targets_synced = False
    if "media_format" in update_data and card and post:
        targets = list(post.publish_targets or ["instagram"])
        if card.media_format == "threads_only":
            if targets != ["threads"]:
                post = update_post(post.id, PostUpdate(publish_targets=["threads"])) or post
                publish_targets_synced = True
        elif set(targets) == {"threads"}:
            # Explicit multi-target selections are left untouched.
            post = update_post(post.id, PostUpdate(publish_targets=["instagram"])) or post
            publish_targets_synced = True

    changed_fields = ["card_status" if key == "status" else key for key in update_data.keys()]
    if publish_targets_synced and "publish_targets" not in changed_fields:
        changed_fields.append("publish_targets")
    if card.status != existing.status and "card_status" not in changed_fields:
        changed_fields.append("card_status")
    action = "stage_moved" if "card_status" in changed_fields else "card_updated"
    _append_audit(
        post,
        actor.role,
        action,
        card=card,
        changed_fields=changed_fields,
        before_state=before,
        after_state=_audit_snapshot(post, card),
        request=request,
    )
    return card_to_full_dict(card)


@app.post("/api/kanban/{card_id}/duplicate")
def api_duplicate_card(
    card_id: str,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
    payload: Optional[DuplicateCardPayload] = None,
):
    """Clones a card's working draft into a fresh IDEA card (no media,
    no approval, no schedule, no publish state). Optional body
    {"mode": "draft" | "radar"} — "radar" clones as a template_radar photo
    draft (Plan 072)."""
    source = get_card(card_id)
    if not source:
        raise HTTPException(status_code=404, detail="Card not found")

    mode = payload.mode if payload else "draft"
    # The draft mode keeps the legacy empty hash; radar gets its own hash so
    # an Idempotency-Key used for a draft cannot silently replay a radar copy.
    payload_hash = "" if mode == "draft" else "radar"

    idem_key = _extract_idempotency_key(request)
    scope_key = None
    if idem_key:
        scope_key = (actor.role, f"POST:/api/kanban/{card_id}/duplicate", idem_key)
        cached = idempotency_store.lookup(scope_key, payload_hash)
        if cached is not None:
            return JSONResponse(cached, headers={"X-Idempotent-Replay": "true"})

    if mode == "radar":
        new_card = create_card(
            KanbanCardCreate(
                title=f"{source.title} (Radar)",
                status="ideas",
                board_game_id=source.board_game_id,
                content_angle=source.content_angle,
                angle_ref=source.angle_ref,
                media_format="template_radar",
                recommended_format="photo",
                graphic_hook=source.graphic_hook,
            )
        )
    else:
        new_card = create_card(
            KanbanCardCreate(
                title=f"{source.title} (kopia)",
                status="ideas",
                board_game_id=source.board_game_id,
                content_angle=source.content_angle,
                angle_ref=source.angle_ref,
            )
        )

    source_post = get_post_by_card_id(card_id)
    new_post = create_post(PostCreate(kanban_card_id=new_card.id, platform="instagram"))
    if source_post:
        new_post = update_post(
            new_post.id,
            PostUpdate(
                draft_notes=source_post.draft_notes,
                caption=source_post.caption,
                generated_caption=source_post.generated_caption,
                threads_caption=source_post.threads_caption,
                first_comment=source_post.first_comment,
                hook_type=source_post.hook_type,
                publish_targets=source_post.publish_targets,
            ),
        ) or new_post
    _append_audit(
        new_post,
        actor.role,
        "card_created",
        card=new_card,
        changed_fields=list(AUDIT_TRACKED_FIELDS),
        before_state={},
        after_state=_audit_snapshot(new_post, new_card),
        request=request,
    )
    result = card_to_full_dict(new_card)
    if scope_key is not None:
        idempotency_store.store(scope_key, payload_hash, result)
    return result


class PresenceHeartbeatPayload(BaseModel):
    presence_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    card_id: Optional[str] = Field(default=None, max_length=64)


class MoveCardPayload(BaseModel):
    status: KanbanStatus
    column_order: int


def _move_gate_issues(card: KanbanCard, post: Optional[Post], target: KanbanStatus) -> List[str]:
    """
    State-machine gates for manual Kanban transitions. Internal moves
    (approve/schedule/export endpoints, scheduler) call move_card() directly
    and bypass this — the gate guards the drag&drop API only.
    """
    if card.status == "archived" and target != "archived":
        return ["Kartę z Odrzuconych przywróć akcją Przywróć."]
    if target == "archived":
        return ["Aby odrzucić kartę, użyj akcji Odrzuć z powodem."]
    if card.status == "published" and target != "published":
        return ["Post jest już opublikowany — cofanie etapu zafałszuje pipeline. Dodatkową publikację planuj jako nowy cel, nie przez przesuwanie karty."]
    if target == "approved":
        if not post or not post.is_approved:
            return ["Przejście do 'Zatwierdzone' wymaga kliknięcia 'Zatwierdź post' przez operatora."]
        return []
    if target == "scheduled":
        issues = validate_publishable(post)
        if not (post and post.scheduled_for) and not card.scheduled_for:
            issues.append("Brak daty publikacji — ustaw ją polem planowania na karcie.")
        return issues
    if target == "published":
        if not post or not post.is_approved:
            return ["Przejście do 'Opublikowane' wymaga zatwierdzonego posta."]
        return []
    return []


@app.post("/api/kanban/{card_id}/move")
def api_move_card(
    card_id: str,
    payload: MoveCardPayload,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    existing = get_card(card_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Card not found")
    post = get_post_by_card_id(card_id)
    if not post:
        post = create_post(PostCreate(kanban_card_id=card_id, platform="instagram"))

    if actor.role == "agent" and (
        existing.status not in AGENT_ALLOWED_STAGES
        or payload.status not in AGENT_ALLOWED_STAGES
        or post.is_approved
        or post.scheduled_for is not None
        or existing.scheduled_for is not None
    ):
        raise HTTPException(status_code=403, detail="Agent może przesuwać wyłącznie niezatwierdzone robocze karty w ideas/preparing/studio.")

    before = _audit_snapshot(post, existing)
    issues = _move_gate_issues(existing, post, payload.status)
    if issues:
        raise HTTPException(status_code=422, detail=issues)
    card = move_card(card_id, payload.status, payload.column_order)
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")
    changed_fields = ["card_status"]
    # If moved to published, update published_at on post
    if payload.status == "published":
        post = update_post(post.id, PostUpdate(published_at=datetime.now(timezone.utc).isoformat())) or post
        changed_fields.append("published_at")
        if card.board_game_id:
            update_game_last_posted(card.board_game_id)
    else:
        post = get_post_by_card_id(card_id) or post
    _append_audit(
        post,
        actor.role,
        "stage_moved",
        card=card,
        changed_fields=changed_fields,
        before_state=before,
        after_state=_audit_snapshot(post, card),
        request=request,
    )
    return card_to_full_dict(card)


@app.post("/api/presence/heartbeat")
def api_presence_heartbeat(
    payload: PresenceHeartbeatPayload,
    actor: ActorContext = Depends(resolve_request_actor),
):
    if payload.card_id is not None and not get_card(payload.card_id):
        raise HTTPException(status_code=404, detail="Card not found")
    return {"presence": presence_service.heartbeat(actor.role, payload.presence_id, payload.card_id)}


class PostponePayload(BaseModel):
    hours: int = 24


@app.post("/api/kanban/{card_id}/postpone")
def api_postpone_card(
    card_id: str,
    payload: PostponePayload,
    _admin_actor: ActorContext = Depends(require_admin),
):
    card = postpone_card(card_id, hours=payload.hours)
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")
    return card_to_full_dict(card)


@app.delete("/api/kanban/{card_id}")
def api_delete_card(
    card_id: str,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Legacy hard delete (admin-only, any status) kept for maintenance/tests.
    The UI purges rejected cards via POST /api/kanban/{card_id}/purge."""
    success = delete_card(card_id)
    if not success:
        raise HTTPException(status_code=404, detail="Card not found")
    return {"deleted": True}


def _rejection_snapshot_fields(card: KanbanCard) -> Dict[str, Any]:
    """Plan 070: rejection metadata is merged into audit snapshots manually so
    it never reaches AUDIT_TRACKED_FIELDS / revert's PostUpdate(**update_data)."""
    return {
        "rejection_reason": card.rejection_reason,
        "rejection_note": card.rejection_note,
        "rejected_at": card.rejected_at,
        "rejected_by": card.rejected_by,
    }


@app.post("/api/kanban/{card_id}/reject")
def api_reject_card(
    card_id: str,
    payload: RejectCardPayload,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    """Moves a card into the rejected lane (stored as 'archived') with a reason.
    Rejecting an approved/scheduled card disarms approval + schedule so the
    scheduler cannot publish it."""
    card = get_card(card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")
    if card.status == "published":
        raise HTTPException(status_code=409, detail="Opublikowanej karty nie można odrzucić.")
    if card.status == "archived":
        raise HTTPException(status_code=409, detail="Karta jest już odrzucona.")
    post = get_post_by_card_id(card_id)
    if post and post.publish_status in ("published", "processing"):
        raise HTTPException(status_code=409, detail="Post jest w trakcie publikacji lub już opublikowany — nie można odrzucić.")
    if actor.role == "agent" and (
        card.status not in AGENT_ALLOWED_STAGES
        or card.scheduled_for is not None
        or (post and (post.is_approved or post.scheduled_for is not None))
    ):
        raise HTTPException(status_code=403, detail="Agent może odrzucać wyłącznie niezatwierdzone szkice w ideas/preparing/studio.")

    before: Dict[str, Any] = {}
    if post:
        before = _audit_snapshot(post, card)
        before.update(_rejection_snapshot_fields(card))

    if post and actor.role == "admin" and (
        post.is_approved or post.scheduled_for is not None or card.scheduled_for is not None
    ):
        # A rejected card must never be publishable: disarm approval + schedule.
        post = update_post(post.id, PostUpdate(is_approved=False, scheduled_for=None)) or post
        if card.scheduled_for is not None:
            card = update_card(card_id, KanbanCardUpdate(scheduled_for=None)) or card

    clean_note, _ = sanitize_llm_artifacts(payload.note or "")
    updated = reject_card(card_id, payload.reason, clean_note.strip() or None, actor.role)
    if not updated:
        raise HTTPException(status_code=409, detail="Nie udało się odrzucić karty.")
    if post:
        after = _audit_snapshot(post, updated)
        after.update(_rejection_snapshot_fields(updated))
        _append_audit(
            post,
            actor.role,
            "card_rejected",
            card=updated,
            changed_fields=["card_status", "rejection_reason", "rejection_note", "rejected_at", "rejected_by"],
            before_state=before,
            after_state=after,
            request=request,
        )
    return card_to_full_dict(updated)


@app.post("/api/kanban/{card_id}/restore")
def api_restore_rejected_card(
    card_id: str,
    request: Request,
    actor: ActorContext = Depends(require_admin),
):
    """Returns a rejected card to 'ideas' and clears its rejection metadata."""
    card = get_card(card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")
    if card.status != "archived":
        raise HTTPException(status_code=409, detail="Przywrócić można tylko kartę z Odrzuconych.")
    post = get_post_by_card_id(card_id)
    before: Dict[str, Any] = {}
    if post:
        before = _audit_snapshot(post, card)
        before.update(_rejection_snapshot_fields(card))
    restored = restore_rejected_card(card_id)
    if not restored:
        raise HTTPException(status_code=409, detail="Nie udało się przywrócić karty.")
    if post:
        after = _audit_snapshot(post, restored)
        after.update(_rejection_snapshot_fields(restored))
        _append_audit(
            post,
            actor.role,
            "card_restored",
            card=restored,
            changed_fields=["card_status", "rejection_reason", "rejection_note", "rejected_at", "rejected_by"],
            before_state=before,
            after_state=after,
            request=request,
        )
    return card_to_full_dict(restored)


@app.post("/api/kanban/{card_id}/purge")
def api_purge_rejected_card(
    card_id: str,
    request: Request,
    actor: ActorContext = Depends(require_admin),
):
    """Hard-deletes a card only from the rejected lane (admin-only)."""
    card = get_card(card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")
    if card.status != "archived":
        raise HTTPException(status_code=409, detail="Trwale usunąć można tylko kartę z Odrzuconych.")
    post = get_post_by_card_id(card_id)
    if post:
        before = _audit_snapshot(post, card)
        before.update(_rejection_snapshot_fields(card))
        _append_audit(
            post,
            actor.role,
            "card_purged",
            card=card,
            changed_fields=["card_status", "rejection_reason", "rejection_note", "rejected_at", "rejected_by"],
            before_state=before,
            after_state={},
            request=request,
        )
    if not delete_card(card_id):
        raise HTTPException(status_code=404, detail="Card not found")
    return {"deleted": True, "card_id": card_id}


# ============================================================
# Post CRUD
# ============================================================

@app.get("/api/posts/by-card/{card_id}")
def api_get_post_by_card(card_id: str):
    post = get_post_by_card_id(card_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found for card")
    return post


@app.put("/api/posts/{post_id}")
def api_update_post(
    post_id: str,
    update_in: PostUpdate,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    return _update_post_core(post_id, update_in, request, actor)


def _update_post_core(
    post_id: str,
    update_in: PostUpdate,
    request: Optional[Request],
    actor: ActorContext,
) -> Post:
    existing = get_post(post_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Post not found")
    card = get_card(existing.kanban_card_id)
    update_data = update_in.model_dump(exclude_unset=True)
    base_caption_version = update_data.pop("base_caption_version", None)
    base_media_paths = update_data.pop("base_media_paths", None)

    # The generated-caption snapshot is write-once provenance (first AI output
    # wins); later re-composes/edits update generated_caption but never this.
    if existing.generated_caption_snapshot:
        update_data.pop("generated_caption_snapshot", None)

    if actor.role == "agent":
        privileged = sorted(set(update_data) & AGENT_PRIVILEGED_POST_FIELDS)
        if (
            existing.is_approved
            or existing.scheduled_for is not None
            or not card
            or card.status not in AGENT_ALLOWED_STAGES
            or privileged
        ):
            detail = "Agent może edytować wyłącznie niezatwierdzone szkice w ideas/preparing/studio."
            if privileged:
                detail = f"Pola zastrzeżone dla operatora: {', '.join(privileged)}."
            raise HTTPException(status_code=403, detail=detail)

    if existing.publish_status == "published" or (card and card.status == "published"):
        raise HTTPException(status_code=409, detail="Opublikowany post jest tylko do odczytu.")

    if set(update_data) & CAPTION_TEXT_FIELDS and base_caption_version is None:
        raise HTTPException(
            status_code=409,
            detail=_caption_version_conflict_detail(existing, "caption_base_version_required"),
        )

    _validate_post_media_payload(update_data)

    if (
        "media_paths" in update_data
        and base_media_paths is not None
        and list(base_media_paths) != list(existing.media_paths or [])
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "media_paths_conflict",
                "message": "Multimedia posta zmieniły się w innej sesji. Zapis multimediów został wstrzymany; odśwież dane i spróbuj ponownie.",
                "current_media_paths": list(existing.media_paths or []),
            },
        )

    # Handoff provenance is server-stamped; client-supplied author/time is never trusted.
    update_data.pop("operator_note_author", None)
    update_data.pop("operator_note_at", None)
    if "operator_note" in update_data or "handoff_state" in update_data:
        update_data["operator_note_author"] = actor.role
        update_data["operator_note_at"] = utc_now_iso()

    content_changed = any(
        field in update_data and getattr(existing, field) != update_data[field]
        for field in CONTENT_MUTATION_FIELDS
    )
    explicit_reapproval = update_data.get("is_approved") is True
    auto_unapprove = bool(
        actor.role == "admin"
        and existing.is_approved
        and existing.publish_status != "published"
        and content_changed
        and not explicit_reapproval
    )
    if auto_unapprove:
        update_data["is_approved"] = False
        update_data["scheduled_for"] = None

    before = _audit_snapshot(existing, card)
    try:
        post = update_post(
            post_id,
            PostUpdate(**update_data),
            expected_caption_version=base_caption_version,
        )
    except PostVersionConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=_caption_version_conflict_detail(exc.current_post, "caption_version_conflict"),
        ) from exc
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")

    card_after = get_card(post.kanban_card_id)
    if auto_unapprove and card_after and card_after.status in ("approved", "scheduled"):
        card_after = move_card(card_after.id, "studio", 0) or card_after
        post = get_post(post_id) or post

    changed_fields = list(update_data.keys())
    if auto_unapprove and "card_status" not in changed_fields:
        changed_fields.append("card_status")
    after = _audit_snapshot(post, card_after)
    _append_audit(
        post,
        actor.role,
        "post_updated",
        card=card_after,
        changed_fields=changed_fields,
        before_state=before,
        after_state=after,
        request=request,
    )
    if auto_unapprove:
        _append_audit(
            post,
            actor.role,
            "auto_unapproved_on_edit",
            card=card_after,
            changed_fields=["is_approved", "scheduled_for", "card_status"],
            before_state=before,
            after_state=after,
            request=request,
        )
    return post


class SlideUpdatePayload(BaseModel):
    slides: List[str] = Field(..., max_length=10)
    base_slides: Optional[List[str]] = None


@app.put("/api/posts/{post_id}/slides")
def api_update_post_slides(
    post_id: str,
    payload: SlideUpdatePayload,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    """Replaces the ordered slide list (media_paths) atomically.

    Dedicated slide-mutation channel: reorder, delete, set-first and clear
    are all expressed as a full-list write, but always validated server-side
    and audited as a post_updated event. `base_slides`, when provided, must
    equal the current media_paths or the request fails 409 — this is the
    optimistic-concurrency guard that whole-object PUTs cannot offer.
    """
    return _update_post_core(
        post_id,
        PostUpdate(media_paths=payload.slides, base_media_paths=payload.base_slides),
        request,
        actor,
    )


@app.get("/api/posts/{post_id}")
def api_get_post(post_id: str):
    """Single post state — the UI polls this while a background publish runs."""
    post = get_post(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    post_dict = post.model_dump()
    post_dict["publish_issues"] = validate_publishable(post)
    return post_dict


class ApprovePayload(BaseModel):
    is_approved: bool = True


@app.get("/api/posts/{post_id}/preflight")
def api_post_preflight(
    post_id: str,
    actor: ActorContext = Depends(resolve_request_actor),
):
    """Local publish readiness preview for both the operator and the draft agent."""
    del actor  # read-only endpoint; resolution still enforces authentication/role parsing
    post = get_post(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    return _build_post_preflight(post)


@app.post("/api/posts/{post_id}/approve")
@app.put("/api/posts/{post_id}/approve")
def api_approve_post(
    post_id: str,
    payload: ApprovePayload,
    request: Request,
    admin_actor: ActorContext = Depends(require_admin),
):
    existing = get_post(post_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Post not found")
    card = get_card(existing.kanban_card_id)
    before = _audit_snapshot(existing, card)

    if payload.is_approved:
        preflight = _build_post_preflight(existing)
        if preflight["blocking_issues"]:
            raise HTTPException(status_code=422, detail=preflight["blocking_issues"])

    post = update_post(post_id, PostUpdate(is_approved=payload.is_approved))
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    # If approved, move card to 'approved' if it was in ideas, preparing, or studio
    card = get_card(post.kanban_card_id)
    changed_fields = ["is_approved"]
    if card and payload.is_approved and card.status in ("ideas", "preparing", "studio"):
        card = move_card(card.id, "approved", 0) or card
        changed_fields.append("card_status")
    elif card and not payload.is_approved and card.status == "approved":
        card = move_card(card.id, "studio", 0) or card
        changed_fields.append("card_status")
    _append_audit(
        post,
        admin_actor.role,
        "approved" if payload.is_approved else "unapproved",
        card=card,
        changed_fields=changed_fields,
        before_state=before,
        after_state=_audit_snapshot(post, card),
        request=request,
    )
    return post


@app.post("/api/posts/{post_id}/dry-run")
def api_post_dry_run(
    post_id: str,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    """Runs the complete local publish simulation without calling Meta/FB/Threads."""
    post = get_post(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    card = get_card(post.kanban_card_id)
    if actor.role == "agent" and (
        post.is_approved
        or post.scheduled_for is not None
        or not card
        or card.scheduled_for is not None
        or card.status not in AGENT_ALLOWED_STAGES
    ):
        raise HTTPException(
            status_code=403,
            detail="Agent może uruchamiać dry-run wyłącznie na niezatwierdzonych szkicach w ideas/preparing/studio.",
        )
    if post.publish_status == "published" or (card and card.status == "published"):
        raise HTTPException(status_code=409, detail="Post jest już opublikowany — symulacja dry-run jest zablokowana.")

    before = _audit_snapshot(post)
    preflight = _build_post_preflight(post)
    token_check = _local_media_token_check(list(preflight.get("media_inputs") or []))
    blocking_issues = list(preflight["blocking_issues"])
    for item in token_check["items"]:
        if not item.get("ok"):
            reason = item.get("error") or "one-shot media token check failed"
            blocking_issues.append(f"{item['path']}: {reason}")
    blocking_issues = _dedupe_messages(blocking_issues)
    ok = not blocking_issues

    record = {
        "ran_at": utc_now_iso(),
        "actor": actor.role,
        "ok": ok,
        "blocking_issues": blocking_issues,
        "warnings": list(preflight["warnings"]),
    }
    merged_insights = dict(post.insights or {})
    merged_insights["last_dry_run"] = record
    updated = update_post(post_id, PostUpdate(insights=merged_insights)) or post

    card = get_card(post.kanban_card_id)
    after = _audit_snapshot(updated, card)
    after["last_dry_run"] = _json_safe(record)
    _append_audit(
        updated,
        actor.role,
        "dry_run",
        card=card,
        changed_fields=["insights"],
        before_state=before,
        after_state=after,
        request=request,
    )
    return {
        **record,
        "preflight": preflight,
        "token_check": token_check,
        "post_id": post_id,
    }


@app.get("/api/posts/{post_id}/audit-log")
def api_post_audit_log(
    post_id: str,
    limit: int = 50,
    actor: ActorContext = Depends(resolve_request_actor),
):
    del actor  # read-only for both roles; authentication/role resolution still applies
    post = get_post(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    events = list_post_audit_events(post_id, limit=limit)
    return {"events": [event.model_dump() for event in events], "count": len(events)}


@app.post("/api/posts/{post_id}/revert/{event_id}")
def api_revert_post_event(
    post_id: str,
    event_id: str,
    request: Request,
    admin_actor: ActorContext = Depends(require_admin),
):
    post = get_post(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    event = get_post_audit_event(event_id)
    if not event or event.post_id != post_id:
        raise HTTPException(status_code=404, detail="Audit event not found for this post")
    if not isinstance(event.before_state, dict) or not event.before_state:
        raise HTTPException(status_code=400, detail="Audit event has no restorable before_state")

    card = get_card(post.kanban_card_id)
    current_snapshot = _audit_snapshot(post, card)
    restore_fields = [field for field in AUDIT_TRACKED_FIELDS if field != "card_status"]
    update_data = {
        field: event.before_state[field]
        for field in restore_fields
        if field in event.before_state
    }
    update_data["is_approved"] = False
    handoff_touched = any(
        field in update_data and getattr(post, field) != update_data[field]
        for field in ("operator_note", "handoff_state")
    )
    if handoff_touched:
        update_data["operator_note_author"] = admin_actor.role
        update_data["operator_note_at"] = utc_now_iso()

    updated = update_post(post_id, PostUpdate(**update_data))
    if not updated:
        raise HTTPException(status_code=404, detail="Post not found")

    target_status = event.before_state.get("card_status")
    valid_statuses = {"ideas", "preparing", "studio", "approved", "scheduled", "published", "archived"}
    card_after = get_card(post.kanban_card_id)
    if (
        card_after
        and card_after.status != "published"
        and target_status in valid_statuses
        and card_after.status != target_status
    ):
        card_after = move_card(card_after.id, target_status, card_after.column_order) or card_after

    updated = get_post(post_id) or updated
    after = _audit_snapshot(updated, card_after)
    changed_fields = [
        field
        for field in restore_fields
        if field in update_data and current_snapshot.get(field) != after.get(field)
    ]
    if current_snapshot.get("card_status") != after.get("card_status"):
        changed_fields.append("card_status")
    _append_audit(
        updated,
        admin_actor.role,
        "reverted",
        card=card_after,
        changed_fields=changed_fields,
        before_state=current_snapshot,
        after_state=after,
        request=request,
    )
    body = updated.model_dump()
    body["card_status"] = card_after.status if card_after else None
    body["reverted_event_id"] = event_id
    return body


# ============================================================
# Collection & BGG Endpoints
# ============================================================

@app.get("/api/collection")
def api_list_games(query: Optional[str] = None, limit: int = 200):
    if query and query.strip():
        games = search_board_games(query.strip())
    else:
        games = list_board_games(limit=limit)

    # If database is completely empty on fresh install, auto-seed with sample collection!
    if not games and not query:
        sample_games = bgg_client.load_offline_sample()
        for g in sample_games:
            upsert_board_game(g)
        sync_publishers_from_games(sample_games)
        games = list_board_games(limit=limit)

    return {"games": [g.model_dump() for g in games], "count": len(games)}


@app.get("/api/collection/{game_id}")
def api_get_game(game_id: str):
    game = get_board_game(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    return game


@app.get("/api/games/{game_id}/memory")
def api_get_game_memory(game_id: str, _admin_actor: ActorContext = Depends(require_admin)):
    record = get_game_memory(game_id)
    if not record:
        raise HTTPException(status_code=404, detail="Game memory not found")
    return record


@app.get("/api/bgg/search")
async def api_bgg_search(q: str = ""):
    """
    BGG name search for games OUTSIDE the shelf (geeksearch.php, no token
    needed — Cloudflare bypass via curl_cffi). Results are candidates for the
    card's game_ref, never upserted into board_games.
    """
    results = await bgg_client.search_games(q)
    return {"results": results}


@app.get("/api/bgg/resolve")
async def api_bgg_resolve(bgg_id: str, _actor: ActorContext = Depends(resolve_request_actor)):
    """Resolves a BGG thing id to a game context snapshot (geekdo JSON API)."""
    data = await bgg_client.resolve_game_geekdo(bgg_id)
    if not data:
        raise HTTPException(status_code=404, detail="Nie znaleziono gry na BGG")
    return data


class BggSyncPayload(BaseModel):
    username: Optional[str] = None


@app.post("/api/collection/sync")
async def api_sync_bgg(
    payload: BggSyncPayload,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Syncs BGG collection for username, or falls back to offline sample collection."""
    if not payload.username or not payload.username.strip():
        games = bgg_client.load_offline_sample()
        for g in games:
            upsert_board_game(g)
        sync_publishers_from_games(games)
        return {"synced_count": len(games), "source": "offline_sample"}

    try:
        games = await bgg_client.get_collection(username=payload.username.strip(), fallback_to_sample=False)
        if not games:
            return {
                "synced_count": 0,
                "source": "bgg_api",
                "error": "BGG nie zwróciło żadnych posiadanych gier dla tego loginu. Skorzystaj z bezpośredniego importu pliku CSV!"
            }
        for g in games:
            upsert_board_game(g)
        sync_publishers_from_games(games)
        return {"synced_count": len(games), "source": "bgg_api"}
    except Exception as e:
        logger.warning(f"BGG sync failed for {payload.username}: {e}")
        return {
            "synced_count": 0,
            "source": "error",
            "error": str(e)
        }


@app.post("/api/collection/upload-csv")
async def api_upload_csv(
    file: UploadFile = File(...),
    _admin_actor: ActorContext = Depends(require_admin),
):
    content = await file.read()
    if not parse_bgg_csv(content):
        raise HTTPException(status_code=400, detail="Could not parse any board games from CSV")
    # Persist the upload as the canonical shelf file — the CSV is the source
    # of truth, the scheduler's watcher re-syncs the DB whenever it changes.
    SHELF_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    SHELF_CSV_PATH.write_bytes(content)
    imported = sync_collection_csv(SHELF_CSV_PATH)
    publish_scheduler._shelf_watcher.mark_seen()  # already synced — skip re-sync
    # Verify expansion flags against the authoritative geekdo subtype — the
    # watcher path won't fire (mark_seen), so trigger it directly.
    asyncio.create_task(publish_scheduler._verify_subtypes())
    return {"imported_count": imported}


# ============================================================
# Forum Endpoints
# ============================================================

@app.get("/api/forum/threads")
async def api_get_forum_threads(
    solo: Optional[int] = 0,
    game: Optional[str] = None,
    category: Optional[str] = None,
    refresh: Optional[int] = 0,
):
    """Fetches BGG threads (from batch-curation cache or live RSS), filters noise, and tags them as DRAMA, SOLO, or DEBATA."""
    if game:
        threads = await bgg_forum_scraper.search_threads_for_game(game, limit=15)
    elif refresh:
        threads = await bgg_forum_scraper.curate_threads(force_refresh=True)
    else:
        threads = await bgg_forum_scraper.curate_threads(force_refresh=False)

    cat_filter = category.upper() if category and category.upper() in ("DRAMA", "SOLO", "DEBATA") else None
    if solo:
        cat_filter = "SOLO"

    if cat_filter:
        threads = [t for t in threads if t.category == cat_filter]

    return [t.model_dump() for t in threads]

class SynthesizeThreadPayload(BaseModel):
    thread_id: str
    title: str
    snippet: str

@app.post("/api/forum/synthesize-thread")
async def api_synthesize_thread(
    payload: SynthesizeThreadPayload,
    actor: ActorContext = Depends(resolve_request_actor),
):
    """Runs full thread synthesis via ForumResearcher (OpenRouter Tier 1, non-ZDR) on demand and returns starter_notes + content_angle."""
    check_agent_llm_quota(actor)
    notes, angle = await forum_researcher.synthesize_thread(payload.title, payload.snippet, timeout=30.0)
    return {"starter_notes": notes, "content_angle": angle}

# Intelligence & Radar Endpoints
# ============================================================

@app.get("/api/radar/hotness")
async def api_get_hotness_radar():
    """Fetches BGG The Hotness and correlates with games owned in collection."""
    hot_items = await bgg_client.get_hotness()
    owned_games = {g.id: g for g in list_board_games(limit=1000)}

    correlated = []
    for item in hot_items:
        is_owned = item["id"] in owned_games
        owned_details = owned_games.get(item["id"])
        correlated.append({
            **item,
            "is_owned": is_owned,
            "owned_data": owned_details.model_dump() if owned_details else None,
        })
    return {"hotness": correlated, "meta": bgg_client.get_hotness_metadata()}


def _shelf_to_summaries() -> List[ShelfGameSummary]:
    return [ShelfGameSummary(**row) for row in list_shelf_summaries(DEFAULT_DB_PATH)]


def _hotness_to_games(items: List[Dict[str, Any]]) -> List[HotnessGame]:
    return [
        HotnessGame(
            id=str(i["id"]),
            rank=int(i.get("rank", 0)),
            name=i.get("name", "Unknown"),
            year_published=i.get("year_published"),
            thumbnail_url=i.get("thumbnail_url"),
        )
        for i in items
    ]


# Radar trigger -> suggested content angle on the materialized card.
# Hotness surges and neglected gems carry no suggestion — the user picks.
TRIGGER_TO_ANGLE: Dict[str, str] = {
    "publisher_news": "NEWS_REACTION",
    "community_activity": "NEWS_REACTION",
    "crowdfunding_alert": "CROWDFUNDING_PICK",
    "forum_hot": "CRITICAL_PERSPECTIVE",
    "solo_community_trend": "CRITICAL_PERSPECTIVE",
}

TRIGGER_TO_SOURCE_TYPE: Dict[str, str] = {
    "bgg_hotness_surge": "bgg_hotness",
    "shelf_neglected_gem": "shelf_activity",
    "anniversary_or_expansion": "shelf_activity",
    "solo_community_trend": "solo_community",
    "publisher_news": "publisher_news",
    "crowdfunding_alert": "crowdfunding",
    "community_activity": "community_activity",
    "forum_hot": "forum_discussion",
}

CANDIDATE_PRIORITY_BY_URGENCY = {"high": 80, "medium": 50, "low": 20}
CANDIDATE_EXPIRY_BY_SENSITIVITY = {"urgent_48h": 2, "timely_7d": 7, "evergreen": 30}
_URL_RE = re.compile(r"https?://[^\s)\]>\"']+")


def _parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _iso_or_400(value: str, field_name: str) -> str:
    parsed = _parse_iso_datetime(value)
    if parsed is None:
        raise HTTPException(status_code=400, detail=f"{field_name} musi być datą ISO 8601.")
    return parsed.isoformat()


def _extract_urls(text: str) -> List[str]:
    return [match.group(0).rstrip(".,;") for match in _URL_RE.finditer(text or "")]


def _evidence_items_from_idea(idea: IdeaSuggestion) -> tuple[List[EvidenceItem], Optional[str]]:
    items: List[EvidenceItem] = []
    seen = set()
    first_url: Optional[str] = None
    for label, text in (("reasoning", idea.reasoning), ("brief", idea.starter_notes)):
        for raw_line in (text or "").splitlines():
            line = raw_line.strip(" -\t")
            if not line:
                continue
            urls = _extract_urls(line)
            if urls and first_url is None:
                first_url = urls[0]
            key = (line[:240], urls[0] if urls else None)
            if key in seen:
                continue
            seen.add(key)
            items.append(EvidenceItem(text=line[:1000], url=urls[0] if urls else None, source_label=label))
            if len(items) >= 6:
                return items, first_url
    return items, first_url


def _shelf_context_for_game(game_id: Optional[str]) -> Dict[str, Any]:
    if not game_id:
        return {}
    game = get_board_game(game_id)
    if not game:
        return {}
    cooldown_until = None
    last_posted = _parse_iso_datetime(game.last_posted_at)
    if last_posted:
        cooldown_until = (last_posted + timedelta(days=21)).isoformat()
    return {
        "user_rating": game.user_rating,
        "plays_count": None,
        "last_posted_at": game.last_posted_at,
        "cooldown_until": cooldown_until,
        "memory_available": bool(get_game_memory(game.id)),
    }


def _time_sensitivity_for_urgency(urgency: str) -> str:
    if urgency == "high":
        return "urgent_48h"
    if urgency == "medium":
        return "timely_7d"
    return "evergreen"


def _idea_to_candidate(idea: IdeaSuggestion) -> ContentCandidate:
    now = datetime.now(timezone.utc)
    trigger = idea.trigger_type
    source_type = TRIGGER_TO_SOURCE_TYPE.get(trigger, "community_activity")
    if trigger == "forum_hot" and idea.urgency == "high":
        source_type = "forum_drama"
    evidence_items, source_url = _evidence_items_from_idea(idea)
    sensitivity = _time_sensitivity_for_urgency(idea.urgency)
    expiry_days = CANDIDATE_EXPIRY_BY_SENSITIVITY[sensitivity]
    days_match = re.search(r"zosta\w*\s+(\d+)\s+(?:dni|dzień)", idea.starter_notes or "", flags=re.IGNORECASE)
    if source_type == "crowdfunding" and days_match:
        expiry_days = max(1, min(int(days_match.group(1)), 30))
    expires_at = (now + timedelta(days=expiry_days)).isoformat()
    relation = "owned" if idea.game_id else "external"
    if source_type == "fan_scenario" and relation == "external":
        relation = "adjacent"
    source_ref = (idea.source_ref or idea.id or idea.suggested_title).strip()
    canonical_url = canonicalize_source_url(source_url)
    normalized_ref = re.sub(r"\s+", " ", source_ref.lower()).strip()
    dedupe_identity = canonical_url or normalized_ref
    dedupe_seed = f"{source_type}|{dedupe_identity}"
    dedupe_key = hashlib.sha256(dedupe_seed.encode("utf-8")).hexdigest()
    media_availability = "needs_capture" if relation == "owned" else "external_only"
    if source_type == "crowdfunding":
        media_availability = "cover_only"
    return ContentCandidate(
        source_type=source_type,  # type: ignore[arg-type]
        source_ref=source_ref[:1000],
        source_url=canonical_url,
        title=idea.suggested_title[:300],
        evidence_items=evidence_items,
        game_id=idea.game_id or None,
        game_name=idea.game_name or None,
        relation_to_shelf=relation,  # type: ignore[arg-type]
        suggested_angle=TRIGGER_TO_ANGLE.get(trigger),  # type: ignore[arg-type]
        urgency=idea.urgency,
        confidence_score=idea.confidence_score,
        novelty=0.75 if relation == "external" else 0.45,
        editorial_priority=CANDIDATE_PRIORITY_BY_URGENCY.get(idea.urgency, 50),
        time_sensitivity=sensitivity,  # type: ignore[arg-type]
        media_availability=media_availability,  # type: ignore[arg-type]
        shelf_context=_shelf_context_for_game(idea.game_id or None),
        dedupe_key=dedupe_key,
        source_published_at=None,
        last_verified_at=now.isoformat(),
        expires_at=expires_at,
    )


async def _gather_radar_ideas(count: int):
    """
    Builds the radar report and merges in external sources (publisher RSS,
    Gamefound). Each source fails independently. Ideas that already produced
    a Kanban card (source_ref in idea_suggestions) are filtered out, and shown
    ideas are remembered so the same campaign isn't suggested twice.
    """
    shelf = _shelf_to_summaries()
    hot_items = await bgg_client.get_hotness()
    report = await radar_engine.generate_weekly_pipeline_proposals(
        shelf, _hotness_to_games(hot_items), proposals_count=count
    )

    known_games = [(g.id, g.name) for g in shelf]
    try:
        rss_ideas = await rss_radar.fetch_news(known_games=known_games)
    except Exception as e:
        logger.warning(f"RSS radar failed (non-fatal): {e}")
        rss_ideas = []
    try:
        gf_ideas = await gamefound_radar.suggest_ideas(known_games=known_games)
    except Exception as e:
        logger.warning(f"Gamefound radar failed (non-fatal): {e}")
        gf_ideas = []
    try:
        ks_ideas = await kickstarter_radar.suggest_ideas(known_games=known_games)
    except Exception as e:
        logger.warning(f"Kickstarter radar failed (non-fatal): {e}")
        ks_ideas = []
    try:
        # BGG thing feeds for the top-rated shelf games — each feed is already
        # game-scoped, so feed_games gives direct attribution. Expansions are
        # skipped: their forum traffic rarely justifies a standalone post.
        top_shelf = sorted(
            (g for g in shelf if not g.is_expansion), key=lambda g: -(g.rating_avg or 0)
        )[: int(os.getenv("BGG_RSS_SHELF_TOP", "5"))]
        feed_games = {
            f"https://boardgamegeek.com/rss/thing/{g.id}": (g.id, g.name)
            for g in top_shelf
        }
        community_ideas = await community_radar.fetch_news(
            known_games=known_games,
            feeds=list(feed_games),
            feed_games=feed_games,
            limit=5,
        )
    except Exception as e:
        logger.warning(f"BGG RSS radar failed (non-fatal): {e}")
        community_ideas = []

    try:
        hot_threads = await bgg_forum_scraper.curate_threads(force_refresh=False)
        shelf_by_norm = {_normalize_name(g.name): g for g in shelf}
        forum_ideas = []
        for t in hot_threads[:2]:
            notes, angle = await forum_researcher.synthesize_thread(t.title, t.summary_snippet or "", timeout=20.0)
            game_id, game_name = "", (t.game_names_mentioned[0] if t.game_names_mentioned else t.forum_name)
            if t.game_names_mentioned:
                hit = shelf_by_norm.get(_normalize_name(t.game_names_mentioned[0]))
                if hit:
                    game_id, game_name = hit.id, hit.name
            forum_ideas.append(
                IdeaSuggestion(
                    id=f"forum_{t.thread_id}",
                    game_id=game_id,
                    game_name=game_name,
                    suggested_title=t.title,
                    starter_notes=notes,
                    trigger_type="solo_community_trend" if t.category == "SOLO" else "forum_hot",
                    reasoning=(
                        f"Wątek {t.category} na forum ({t.forum_name})"
                        + (f" — dotyczy gry z półki: {game_name}." if game_id else ".")
                        + (f"\nFragment: {t.summary_snippet[:500]}" if getattr(t, "summary_snippet", None) else "")
                        + (f"\nLink: {t.url}" if getattr(t, "url", None) else "")
                    ),
                    urgency="high" if t.category == "DRAMA" or t.is_drama else ("medium" if game_id else "low"),
                    confidence_score=0.9 if game_id else 0.7,
                    source_ref=f"thread:{t.thread_id}",
                )
            )
    except Exception as e:
        logger.warning(f"BGG Forum scraper failed (non-fatal): {e}")
        forum_ideas = []

    merged = list(report.suggested_ideas) + rss_ideas + gf_ideas + ks_ideas + community_ideas + forum_ideas
    blocked_candidate_refs = list_candidate_refs_by_statuses({"promoted", "rejected", "expired"})
    merged = [
        i for i in merged
        if (i.source_ref or i.id) not in blocked_candidate_refs
    ]
    merged.sort(key=lambda i: (URGENCY_ORDER.get(i.urgency, 3), -(i.confidence_score or 0)))

    # Source diversity: no single trigger may occupy more than half the slots,
    # otherwise neglected-gem spam drowns out RSS/Gamefound signals entirely.
    cap = max(2, -(-count // 2))
    per_trigger: dict = {}
    top: list = []
    for i in merged:
        n = per_trigger.get(i.trigger_type, 0)
        if n >= cap:
            continue
        per_trigger[i.trigger_type] = n + 1
        top.append(i)
        if len(top) >= max(count, 1):
            break

    for i in top:
        i.suggested_title, _ = sanitize_llm_artifacts(i.suggested_title)
        i.starter_notes, _ = sanitize_llm_artifacts(i.starter_notes)

    report.suggested_ideas = top
    return report


@app.get("/api/radar/proposals")
async def api_radar_proposals(count: int = 3):
    """Weekly proactive radar report: BGG hotness + neglected gems + RSS + Gamefound."""
    return await _gather_radar_ideas(count)


class PopulateIdeasPayload(BaseModel):
    idea_ids: Optional[List[str]] = None
    count: int = 10


async def _populate_ideas_core(
    count: int,
    idea_ids: Optional[List[str]] = None,
    actor_role: str = "system",
    client_ip: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Backward-compatible manual radar trigger. Despite the historical endpoint
    name, radar signals no longer materialize Kanban cards directly: they are
    normalized into the editorial candidate inbox and only an explicit
    candidate decision can promote one to a card.
    """
    del actor_role, client_ip
    result = await _ingest_candidates_core(count, idea_ids)
    result["skipped"] = []
    return result

@app.post("/api/radar/populate-ideas")
async def api_radar_populate_ideas(
    payload: PopulateIdeasPayload,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    """
    Manual compatibility trigger for radar discovery. Proposals are ingested
    into content_candidates; they do not become Kanban cards until an explicit
    editorial decision promotes them.
    """
    check_agent_llm_quota(actor)
    return await _populate_ideas_core(
        payload.count,
        payload.idea_ids,
        actor_role=actor.role,
        client_ip=get_client_ip(request),
    )


# ============================================================
# Editorial candidate inbox
# ============================================================

class IngestCandidatesPayload(BaseModel):
    idea_ids: Optional[List[str]] = None
    count: int = 10


async def _ingest_candidates_core(
    count: int,
    idea_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    report = await _gather_radar_ideas(max(count, len(idea_ids or []), 1))
    ideas = report.suggested_ideas
    if idea_ids:
        wanted = set(idea_ids)
        ideas = [idea for idea in ideas if idea.id in wanted]

    by_dedupe: Dict[str, tuple[ContentCandidate, str]] = {}
    for idea in ideas:
        candidate = _idea_to_candidate(idea)
        existing = by_dedupe.get(candidate.dedupe_key)
        if existing is None or (candidate.editorial_priority, candidate.confidence_score) > (existing[0].editorial_priority, existing[0].confidence_score):
            by_dedupe[candidate.dedupe_key] = (candidate, idea.id)

    created: List[Dict[str, Any]] = []
    updated: List[Dict[str, Any]] = []
    for candidate, idea_id in by_dedupe.values():
        stored, was_created = upsert_candidate(candidate)
        item = {"candidate_id": stored.id, "idea_id": idea_id, "title": stored.title, "source_ref": stored.source_ref}
        if was_created:
            created.append(item)
        else:
            updated.append(item)

    return {
        "created": created,
        "updated": updated,
        "created_count": len(created),
        "updated_count": len(updated),
        "proposals_total": len(report.suggested_ideas),
    }


@app.post("/api/candidates/ingest")
async def api_ingest_candidates(
    payload: IngestCandidatesPayload,
    actor: ActorContext = Depends(resolve_request_actor),
):
    check_agent_llm_quota(actor)
    return await _ingest_candidates_core(payload.count, payload.idea_ids)


@app.get("/api/candidates")
def api_list_candidates(
    status: Optional[str] = None,
    relation_to_shelf: Optional[str] = None,
    source_type: Optional[str] = None,
    time_sensitivity: Optional[str] = None,
    due_only: bool = False,
    limit: int = 100,
    actor: ActorContext = Depends(resolve_request_actor),
):
    del actor
    candidates = list_candidates(
        status=status,
        relation_to_shelf=relation_to_shelf,
        source_type=source_type,
        time_sensitivity=time_sensitivity,
        due_only=due_only,
        limit=limit,
    )
    return {
        "candidates": [candidate.model_dump() for candidate in candidates],
        "count": len(candidates),
    }


@app.get("/api/candidates/{candidate_id}")
def api_get_candidate(
    candidate_id: str,
    actor: ActorContext = Depends(resolve_request_actor),
):
    del actor
    candidate = get_candidate(candidate_id)
    if not candidate:
        raise HTTPException(status_code=404, detail="Candidate not found")
    cluster = []
    if candidate.cluster_id:
        cluster = [
            item.model_dump() for item in list_candidates(cluster_id=candidate.cluster_id, limit=100)
            if item.id != candidate.id
        ]
    memory = None
    if candidate.game_id:
        memory = memory_prompt_payload(get_game_memory(candidate.game_id))
    return {
        **candidate.model_dump(),
        "cluster_candidates": cluster,
        "game_memory": memory,
    }


def _decision_common_fields(actor_role: str, note: Optional[str]) -> Dict[str, Any]:
    clean_note, _ = sanitize_llm_artifacts(note or "")
    return {
        "decision_note": clean_note or None,
        "decided_by": actor_role,
        "decided_at": utc_now_iso(),
    }


def _merge_candidate_into(source: ContentCandidate, target: ContentCandidate, actor_role: str, note: Optional[str]) -> ContentCandidate:
    existing_keys = {(item.text, item.url) for item in target.evidence_items}
    merged_evidence = list(target.evidence_items)
    for item in source.evidence_items:
        key = (item.text, item.url)
        if key not in existing_keys:
            merged_evidence.append(item)
            existing_keys.add(key)
    merged_evidence.append(EvidenceItem(
        text=f"Scalono dodatkowy sygnał: {source.title}",
        url=source.source_url,
        source_label=source.source_type,
    ))
    target_updated = update_candidate_fields(target.id, {
        "evidence_items": merged_evidence[:10],
        "confidence_score": max(target.confidence_score, source.confidence_score),
        "editorial_priority": max(target.editorial_priority, source.editorial_priority),
        "last_verified_at": utc_now_iso(),
    })
    if target_updated is None:
        raise HTTPException(status_code=500, detail="Nie udało się zapisać docelowego kandydata.")
    source_updated = update_candidate_fields(source.id, {
        "status": "rejected",
        "rejection_reason": "duplicate",
        "merged_into_candidate_id": target.id,
        **_decision_common_fields(actor_role, note),
    })
    if source_updated is None:
        raise HTTPException(status_code=500, detail="Nie udało się zapisać scalonego kandydata.")
    return source_updated


def _relation_for_post(post: Post) -> str:
    card = get_card(post.kanban_card_id)
    candidate = get_candidate_by_promoted_card_id(card.id) if card else None
    if candidate:
        return candidate.relation_to_shelf
    return "owned" if card and card.board_game_id else "external"


def _latest_published_relation() -> Optional[str]:
    recent = list_recent_published_posts(limit=1)
    if not recent:
        return None
    return _relation_for_post(recent[0])


def _apply_candidate_decision(
    candidate: ContentCandidate,
    payload: CandidateDecision,
    actor_role: str,
    client_ip: Optional[str] = None,
) -> Dict[str, Any]:
    action = payload.action
    now_iso = utc_now_iso()

    if candidate.status == "promoted" or candidate.promoted_card_id:
        raise HTTPException(status_code=409, detail="Kandydat został już promowany do karty.")
    if candidate.status in {"rejected", "expired"} and action != "merge":
        raise HTTPException(status_code=409, detail="Kandydat jest w stanie końcowym.")

    if action in {"promote", "promote_as_threads_only"}:
        if candidate.relation_to_shelf == "external" and _latest_published_relation() == "external":
            raise HTTPException(
                status_code=409,
                detail="Twarda reguła mixu: nie wolno wybrać dwóch tematów external pod rząd. Najpierw wybierz temat owned/adjacent albo odłóż kandydata.",
            )
        media_format = payload.media_format
        if action == "promote_as_threads_only":
            media_format = "threads_only"
        if not media_format:
            raise HTTPException(status_code=422, detail="Przy promote wymagane jest media_format: own_photo/template_radar/threads_only.")
        recommended_format = payload.recommended_format or ("threads" if media_format == "threads_only" else "photo")
        content_angle = payload.content_angle or candidate.suggested_angle
        angle_ref = (
            candidate.source_ref
            if content_angle == "CROWDFUNDING_PICK" and candidate.source_ref.split(":", 1)[0] in ("gf", "ks")
            else None
        )
        clean_hook, _ = sanitize_llm_artifacts(payload.graphic_hook or candidate.title)
        clean_decision_note, _ = sanitize_llm_artifacts(payload.decision_note or "")
        evidence_notes = "\n".join(item.text for item in candidate.evidence_items[:5] if item.text).strip()
        if clean_decision_note:
            evidence_notes = (evidence_notes + "\n\nDecyzja redakcyjna: " + clean_decision_note).strip()
        publish_targets = ["threads"] if media_format == "threads_only" else ["instagram"]
        clean_title, _ = sanitize_llm_artifacts(candidate.title)
        try:
            card, post, updated_candidate = promote_candidate_to_card(
                candidate.id,
                title=clean_title or candidate.title,
                board_game_id=candidate.game_id,
                content_angle=content_angle,
                angle_ref=angle_ref,
                media_format=media_format,
                recommended_format=recommended_format,
                graphic_hook=clean_hook or None,
                draft_notes=evidence_notes or None,
                publish_targets=publish_targets,
                decided_by=actor_role,
                decision_note=clean_decision_note or None,
            )
        except ValueError as exc:
            detail = {
                "candidate_not_found": "Candidate not found",
                "candidate_already_promoted": "Kandydat został już promowany do karty.",
                "candidate_terminal": "Kandydat jest w stanie końcowym.",
            }.get(str(exc), str(exc))
            raise HTTPException(status_code=409, detail=detail)
        append_post_audit_event(
            post.id,
            actor_role,
            "candidate_promoted",
            card_id=card.id,
            changed_fields=["card_status", "publish_targets", "draft_notes"],
            before_state={},
            after_state=_audit_snapshot(post, card),
            client_ip=client_ip,
        )
        return {
            "candidate": updated_candidate.model_dump(),
            "card_id": card.id,
            "post_id": post.id,
            "action": action,
        }

    if action == "reject":
        if not payload.rejection_reason:
            raise HTTPException(status_code=422, detail="reject wymaga strukturalnego rejection_reason.")
        updated = update_candidate_fields(candidate.id, {
            "status": "rejected",
            "rejection_reason": payload.rejection_reason,
            "defer_until": None,
            "evidence_request": None,
            "evidence_owner": None,
            "evidence_due_at": None,
            **_decision_common_fields(actor_role, payload.decision_note),
        })
    elif action == "defer":
        if not payload.defer_until:
            raise HTTPException(status_code=422, detail="defer wymaga defer_until.")
        defer_until = _iso_or_400(payload.defer_until, "defer_until")
        if (_parse_iso_datetime(defer_until) or datetime.now(timezone.utc)) <= datetime.now(timezone.utc):
            raise HTTPException(status_code=422, detail="defer_until musi wskazywać przyszłość.")
        updated = update_candidate_fields(candidate.id, {
            "status": "deferred",
            "defer_until": defer_until,
            "evidence_request": None,
            "evidence_owner": None,
            "evidence_due_at": None,
            "rejection_reason": None,
            **_decision_common_fields(actor_role, payload.decision_note),
        })
    elif action == "needs_evidence":
        if not (payload.evidence_request or "").strip():
            raise HTTPException(status_code=422, detail="needs_evidence wymaga evidence_request.")
        due_at = _iso_or_400(payload.evidence_due_at, "evidence_due_at") if payload.evidence_due_at else (
            datetime.now(timezone.utc) + timedelta(hours=48)
        ).isoformat()
        updated = update_candidate_fields(candidate.id, {
            "status": "needs_evidence",
            "evidence_request": payload.evidence_request.strip(),
            "evidence_owner": payload.evidence_owner or "system",
            "evidence_due_at": due_at,
            "defer_until": None,
            "rejection_reason": None,
            **_decision_common_fields(actor_role, payload.decision_note),
        })
    elif action == "merge":
        if not payload.target_candidate_id:
            raise HTTPException(status_code=422, detail="merge wymaga target_candidate_id.")
        if payload.target_candidate_id == candidate.id:
            raise HTTPException(status_code=422, detail="Nie można scalić kandydata samego ze sobą.")
        target = get_candidate(payload.target_candidate_id)
        if not target:
            raise HTTPException(status_code=404, detail="Target candidate not found")
        if target.status in {"rejected", "expired", "promoted"}:
            raise HTTPException(status_code=409, detail="Docelowy kandydat jest w stanie końcowym.")
        updated = _merge_candidate_into(candidate, target, actor_role, payload.decision_note)
    else:
        raise HTTPException(status_code=422, detail="Nieznana akcja decyzji redakcyjnej.")

    return {
        "candidate": (updated.model_dump() if updated else candidate.model_dump()),
        "action": action,
        "decided_at": now_iso,
    }


def _audit_candidate_decision(
    actor: ActorContext,
    candidate_id: str,
    payload: CandidateDecision,
    result: Dict[str, Any],
    client_ip: Optional[str],
) -> None:
    """Persist decision metadata without copying editorial prose into the security log."""
    metadata: Dict[str, Any] = {"decision_action": payload.action}
    for key in ("media_format", "recommended_format", "rejection_reason", "target_candidate_id"):
        value = getattr(payload, key, None)
        if value:
            metadata[key] = value
    for key in ("card_id", "post_id"):
        if result.get(key):
            metadata[key] = result[key]
    append_security_audit_event(
        actor.role,
        "candidate_decision",
        auth_method=actor.auth_method,
        object_type="content_candidate",
        object_ref=candidate_id,
        client_ip=client_ip,
        metadata=metadata,
    )


@app.post("/api/candidates/{candidate_id}/decide")
def api_decide_candidate(
    candidate_id: str,
    payload: CandidateDecision,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    candidate = get_candidate(candidate_id)
    if not candidate:
        raise HTTPException(status_code=404, detail="Candidate not found")

    idem_key = _extract_idempotency_key(request)
    scope_key = None
    payload_hash = ""
    if idem_key:
        payload_hash = hashlib.sha256(
            json.dumps(payload.model_dump(), sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        scope_key = (actor.role, f"POST:/api/candidates/{candidate_id}/decide", idem_key)
        cached = idempotency_store.lookup(scope_key, payload_hash)
        if cached is not None:
            return JSONResponse(cached, headers={"X-Idempotent-Replay": "true"})

    client_ip = get_client_ip(request)
    result = _apply_candidate_decision(candidate, payload, actor.role, client_ip=client_ip)
    _audit_candidate_decision(actor, candidate_id, payload, result, client_ip)
    if scope_key is not None:
        idempotency_store.store(scope_key, payload_hash, result)
    return result


class BatchCandidateDecisionPayload(BaseModel):
    candidate_ids: List[str] = Field(min_length=1, max_length=100)
    decision: BatchCandidateDecision


@app.post("/api/candidates/batch-decide")
def api_batch_decide_candidates(
    payload: BatchCandidateDecisionPayload,
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    idem_key = _extract_idempotency_key(request)
    scope_key = None
    payload_hash = ""
    if idem_key:
        payload_hash = hashlib.sha256(
            json.dumps(payload.model_dump(), sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        scope_key = (actor.role, "POST:/api/candidates/batch-decide", idem_key)
        cached = idempotency_store.lookup(scope_key, payload_hash)
        if cached is not None:
            return JSONResponse(cached, headers={"X-Idempotent-Replay": "true"})

    results = []
    client_ip = get_client_ip(request)
    for candidate_id in payload.candidate_ids:
        candidate = get_candidate(candidate_id)
        if not candidate:
            results.append({"candidate_id": candidate_id, "ok": False, "error": "not_found"})
            continue
        try:
            result = _apply_candidate_decision(candidate, payload.decision, actor.role, client_ip=client_ip)
            _audit_candidate_decision(actor, candidate_id, payload.decision, result, client_ip)
            results.append({"candidate_id": candidate_id, "ok": True, "action": result["action"]})
        except HTTPException as exc:
            results.append({"candidate_id": candidate_id, "ok": False, "error": exc.detail})
    response = {"results": results, "count": len(results)}
    if scope_key is not None:
        idempotency_store.store(scope_key, payload_hash, response)
    return response


@app.get("/api/editorial/context")
def api_editorial_context(actor: ActorContext = Depends(resolve_request_actor)):
    del actor
    recent_posts = list_recent_published_posts(limit=14)
    recent_items = []
    for post in recent_posts:
        card = get_card(post.kanban_card_id)
        relation = _relation_for_post(post)
        recommended = card.recommended_format if card else None
        recent_items.append({
            "post_id": post.id,
            "card_id": post.kanban_card_id,
            "title": card.title if card else None,
            "relation_to_shelf": relation,
            "recommended_format": recommended or ("threads" if set(post.publish_targets or []) == {"threads"} else "photo"),
            "published_at": post.published_at,
        })

    mix_counts = {"owned": 0, "adjacent": 0, "external": 0}
    for item in recent_items:
        mix_counts[item["relation_to_shelf"]] = mix_counts.get(item["relation_to_shelf"], 0) + 1
    external_streak = 0
    for item in recent_items:
        if item["relation_to_shelf"] == "external":
            external_streak += 1
        else:
            break

    caption_briefs = []
    for post in recent_posts[:5]:
        text = (post.caption or post.generated_caption or post.threads_caption or "").strip()
        caption_briefs.append({
            "post_id": post.id,
            "published_at": post.published_at,
            "opening": text[:220],
        })

    now = datetime.now(timezone.utc)
    cooldowns = []
    for game in list_board_games(limit=1000):
        last_posted = _parse_iso_datetime(game.last_posted_at)
        if not last_posted:
            continue
        cooldown_until = (last_posted + timedelta(days=21)).isoformat()
        if (_parse_iso_datetime(cooldown_until) or now) > now:
            cooldowns.append({
                "game_id": game.id,
                "game_name": game.name,
                "last_posted_at": game.last_posted_at,
                "cooldown_until": cooldown_until,
            })

    open_cards = {"ideas": 0, "preparing": 0, "studio": 0}
    for card in list_cards():
        if card.status in open_cards:
            open_cards[card.status] += 1

    campaigns = [
        {
            "candidate_id": candidate.id,
            "title": candidate.title,
            "source_url": candidate.source_url,
            "deadline": candidate.expires_at,
            "status": candidate.status,
        }
        for candidate in list_campaign_candidates_due_within(days=7)
    ]

    return {
        "window_size": 14,
        "mix_counts": mix_counts,
        "mix_target": {"owned": [0.5, 0.6], "adjacent": [0.2, 0.3], "external": [0.15, 0.25]},
        "hard_rules": {"never_two_external_in_a_row": True},
        "external_streak": external_streak,
        "recent_posts": recent_items,
        "recent_caption_briefs": caption_briefs,
        "active_campaigns_due_7d": campaigns,
        "new_candidates_older_than_48h": count_new_candidates_older_than(hours=48),
        "cooldowns": cooldowns,
        "open_cards": open_cards,
    }


# ============================================================
# Pipeline attention summary (Plan 071) — read-only projection
# ============================================================

ATTENTION_CANDIDATE_PRIORITY_THRESHOLD = 50
ATTENTION_CANDIDATE_LIMIT = 10
ATTENTION_ITEMS_LIMIT = 5

_ATTENTION_TERMINAL_CANDIDATE_STATUSES = frozenset({"promoted", "rejected", "expired"})
_ATTENTION_BLOCKED_HANDOFF_STATES = ("blocked_needs_decision", "needs_decision")


@app.get("/api/pipeline/attention")
def api_pipeline_attention(actor: ActorContext = Depends(resolve_request_actor)):
    """Aggregate of items needing operator attention; never mutates state."""
    del actor  # read-only projection: admin and agent see the same fields
    ready_for_review: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    generation_errors: List[Dict[str, Any]] = []
    for card in list_cards():
        if card.status in ("published", "archived"):
            continue
        post = get_post_by_card_id(card.id)
        if not post:
            continue
        item = {
            "card_id": card.id,
            "post_id": post.id,
            "title": card.title,
            "handoff_state": post.handoff_state,
            "operator_note": post.operator_note,
        }
        if post.handoff_state == "ready_for_review":
            ready_for_review.append(dict(item))
        elif post.handoff_state in _ATTENTION_BLOCKED_HANDOFF_STATES:
            blocked.append(dict(item))
        insights = post.insights or {}
        raw_error = insights.get("last_generation_error")
        error_text = raw_error.strip() if isinstance(raw_error, str) else ""
        if error_text:
            generation_errors.append({
                **item,
                "error": error_text,
                "at": insights.get("last_generation_error_at"),
            })

    # Projection sorted by priority/confidence; the inbox itself stays chronological.
    qualifying = [
        candidate
        for candidate in list_candidates(limit=100)
        if candidate.status not in _ATTENTION_TERMINAL_CANDIDATE_STATUSES
        and candidate.editorial_priority >= ATTENTION_CANDIDATE_PRIORITY_THRESHOLD
    ]
    qualifying.sort(
        key=lambda c: (-c.editorial_priority, -c.confidence_score, c.created_at)
    )
    candidate_items = [
        {
            "candidate_id": candidate.id,
            "title": candidate.title,
            "editorial_priority": candidate.editorial_priority,
            "confidence_score": candidate.confidence_score,
            "urgency": candidate.urgency,
            "time_sensitivity": candidate.time_sensitivity,
            "status": candidate.status,
        }
        for candidate in qualifying[:ATTENTION_CANDIDATE_LIMIT]
    ]

    counts = {
        "ready_for_review": len(ready_for_review),
        "blocked": len(blocked),
        "candidates_above_threshold": len(qualifying),
        "generation_errors": len(generation_errors),
    }
    counts["total"] = sum(counts.values())

    return {
        "ready_for_review": ready_for_review[:ATTENTION_ITEMS_LIMIT],
        "blocked": blocked[:ATTENTION_ITEMS_LIMIT],
        "candidates_above_threshold": candidate_items,
        "generation_errors": generation_errors[:ATTENTION_ITEMS_LIMIT],
        "counts": counts,
        "threshold": ATTENTION_CANDIDATE_PRIORITY_THRESHOLD,
    }


# ============================================================
# Autonomous idea radar — scheduler-driven candidate ingestion (background)
# ============================================================

RADAR_AUTOPOPULATE_COUNT = int(os.getenv("RADAR_AUTOPOPULATE_COUNT", "4"))
RADAR_AUTOPOPULATE_MAX_PENDING = int(os.getenv("RADAR_AUTOPOPULATE_MAX_PENDING", "15"))


async def _autopopulate_radar_ideas():
    """
    Scheduler callback: periodically feeds the editorial candidate inbox.
    Radar signals no longer materialize Kanban cards directly — promotion is
    an explicit agent-editor decision through /api/candidates/{id}/decide.
    """
    pending = count_candidates_by_statuses({"new", "triaged", "needs_evidence", "deferred"})
    if pending >= RADAR_AUTOPOPULATE_MAX_PENDING:
        logger.info(
            f"Radar candidate ingestion skipped: {pending} pending candidates "
            f">= {RADAR_AUTOPOPULATE_MAX_PENDING}."
        )
        return None
    res = await _ingest_candidates_core(RADAR_AUTOPOPULATE_COUNT)
    created = res.get("created") or []
    if created:
        titles = "; ".join(c["title"] for c in created[:3])
        logger.info(f"Radar candidate ingestion added {len(created)} candidate(s).")
        await send_alert(
            f"📡 Insta Manager: radar dodał {len(created)} kandydat(ów) "
            f"do inboxa redakcyjnego: {titles}"
        )
    return res


publish_scheduler.idea_provider = _autopopulate_radar_ideas


# ============================================================
# Meta Graph API Publishing & Insights
# ============================================================

@app.get("/api/meta/status")
async def api_meta_status(_admin_actor: ActorContext = Depends(require_admin)):
    """Meta Graph API configuration/token status (for the UI badge)."""
    configured = meta_publisher.is_configured
    valid = await meta_publisher.verify_token() if configured else False
    debug = await meta_publisher.get_token_debug() if configured else {}
    if configured and debug:
        token_manager.record_verification("instagram", valid, debug=debug)
    vault_status = token_manager.get_account_status("instagram")

    def days_until(iso_value):
        if not iso_value:
            return None
        try:
            exp_dt = datetime.fromisoformat(iso_value)
            return max(0, (exp_dt - datetime.now(timezone.utc)).days)
        except Exception:
            return None

    expires_at = debug.get("expires_at")
    expires_in_days = days_until(expires_at)
    data_access_expires_at = debug.get("data_access_expires_at")
    data_access_expires_in_days = days_until(data_access_expires_at)

    token_scopes = debug.get("scopes") if debug else None
    if token_scopes is None:
        scope_status = "unknown"
        missing_scopes = None
    else:
        missing_scopes = sorted(REQUIRED_UNIFIED_SCOPES - set(token_scopes))
        scope_status = "missing" if missing_scopes else "complete"

    if not configured:
        expiry_semantics = "unconfigured"
    elif expires_at:
        expiry_semantics = "expires"
    elif debug and valid and getattr(meta_publisher, "credential_source", "unified") == "unified":
        expiry_semantics = "non_expiring"
    else:
        expiry_semantics = "unknown"

    return {
        "configured": configured,
        "token_valid": valid,
        "credential_source": getattr(meta_publisher, "credential_source", "unified"),
        "public_base_url_set": bool(meta_publisher.public_base_url),
        "public_base_url": meta_publisher.public_base_url or None,
        "api_version": meta_publisher.api_version,
        "recent_publishes_24h": count_recent_publishes(),
        "token_expires_at": expires_at,
        "token_expires_in_days": expires_in_days,
        "token_type": debug.get("type") or debug.get("token_type"),
        "token_scopes": token_scopes,
        "missing_scopes": missing_scopes,
        "scope_status": scope_status,
        "data_access_expires_at": data_access_expires_at,
        "data_access_expires_in_days": data_access_expires_in_days,
        "token_expiry_semantics": expiry_semantics,
        "provider_status": vault_status.get("status"),
        "expires_at": vault_status.get("expires_at"),
        "refresh_after": vault_status.get("refresh_after"),
        "last_refresh_at": vault_status.get("last_refresh_at"),
        "vault_configured": vault_status.get("configured"),
    }


@app.get("/api/health/services")
async def api_health_services(_admin_actor: ActorContext = Depends(require_admin)):
    """GREEN/RED health probe for the three publish platforms (IG / FB / Threads)."""
    ig_ok = await meta_publisher.verify_token() if meta_publisher.is_configured else False
    if ig_ok:
        ig_detail = f"unified token OK · {meta_publisher.base_url.split('//')[1]}"
    elif meta_publisher.is_configured:
        ig_detail = "unified token nieprawidłowy lub unieważniony"
    else:
        ig_detail = "brak unified credential w vault (bootstrap: META_UNIFIED_ACCESS_TOKEN / INSTAGRAM_BUSINESS_ACCOUNT_ID)"
    cross = await crosspost.health()
    vault_provider = {"facebook": "facebook_page", "threads": "threads"}
    for key, result in cross.items():
        if result.get("configured") and result.get("ok"):
            token_manager.record_verification(vault_provider.get(key, key), True)

    vaults = token_manager.list_account_statuses()

    def with_vault(provider: str, result: Dict[str, Any]) -> Dict[str, Any]:
        vault = vaults.get(provider) or {}
        return {
            **result,
            "status": vault.get("status"),
            "expires_at": vault.get("expires_at"),
            "refresh_after": vault.get("refresh_after"),
            "last_refresh_at": vault.get("last_refresh_at"),
            "credential_source": vault.get("credential_source"),
        }

    return {
        "instagram": with_vault(
            "instagram",
            {"configured": meta_publisher.is_configured, "ok": ig_ok, "detail": ig_detail},
        ),
        "facebook": with_vault("facebook_page", cross.get("facebook_page") or cross.get("facebook") or {}),
        "threads": with_vault("threads", cross.get("threads") or {}),
    }


@app.get("/api/health/llm")
async def api_health_llm(_admin_actor: ActorContext = Depends(require_admin)):
    """GREEN/RED/OFF health probe for every LLM provider in the copywriter chain."""
    import aiohttp as _aio

    results: dict = {}

    # --- Cloud providers (key presence only — no network call to keep it fast) ---
    for key, label, model_env, model_default in [
        ("OPENROUTER_RESEARCH_API_KEY", "openrouter_research", "OPENROUTER_RESEARCH_MODEL", "google/gemini-2.0-flash-exp:free"),
        ("OPENROUTER_API_KEY",          "openrouter",          "OPENROUTER_MODEL",          "openai/gpt-4o-mini"),
        ("OPENAI_API_KEY",              "openai",              "OPENAI_MODEL",              "gpt-4o-mini"),
        ("ANTHROPIC_API_KEY",           "anthropic",           "ANTHROPIC_MODEL",           "claude-3-5-haiku-20241022"),
    ]:
        configured = bool(os.getenv(key, "").strip())
        model = os.getenv(model_env, model_default)
        results[label] = {
            "configured": configured,
            "ok": configured,
            "detail": f"model: {model}" if configured else f"brak {key}",
        }

    # --- Ollama (live TCP probe) ---
    ollama_base = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    ollama_model = os.getenv("OLLAMA_MODEL", "llama3.2")
    ollama_ok = False
    ollama_detail = "niedostępny"
    try:
        timeout = _aio.ClientTimeout(total=1.5)
        async with _aio.ClientSession(timeout=timeout) as probe:
            async with probe.get(f"{ollama_base}/api/tags") as resp:
                if resp.status == 200:
                    ollama_ok = True
                    ollama_detail = f"OK · model: {ollama_model}"
                else:
                    ollama_detail = f"HTTP {resp.status}"
    except Exception as e:
        ollama_detail = str(e)[:80]
    results["ollama"] = {"configured": True, "ok": ollama_ok, "detail": ollama_detail}

    # --- BoteX Cloud (own gateway; live probe via /api/chat/sessions, cached 60s ok / 15s fail) ---
    botex_ok, botex_detail = await llm_copywriter._botex_cloud_health_ok()
    results["botex_cloud"] = {
        "configured": llm_copywriter._botex_cloud_configured(),
        "ok": botex_ok,
        "detail": botex_detail,
    }

    return results


@app.get("/api/meta/metrics")
async def api_meta_metrics(_admin_actor: ActorContext = Depends(require_admin)):
    """Account-level metrics from Meta Graph API."""
    try:
        return await meta_publisher.get_metrics()
    except MetaPublisherError as e:
        raise HTTPException(status_code=503, detail=str(e))


class PublishPostPayload(BaseModel):
    caption: Optional[str] = None
    image_url: Optional[str] = None
    scheduled_publish_time: Optional[str] = None
    publish_targets: Optional[List[PublishTarget]] = None
    first_comment: Optional[str] = None


async def _run_publish_background(
    post_id: str,
    caption: str,
    media: str,
    is_carousel: bool,
    is_video: bool,
    actor_role: str = "system",
    client_ip: Optional[str] = None,
    before_state: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Background publish task: container -> poll -> media_publish can take
    minutes for Reels, so the endpoint returns 202 and the UI polls
    GET /api/posts/{id} for publish_status -> 'published' | 'failed'.
    """
    post = get_post(post_id)
    if not post:
        return
    try:
        await execute_publish_pipeline(
            post, meta_publisher, caption, media, is_carousel, is_video
        )
        final_post = get_post(post_id)
        if final_post:
            append_post_audit_event(
                post_id,
                actor_role,
                "publish",
                card_id=final_post.kanban_card_id,
                changed_fields=["external_id", "permalink", "published_at", "publish_status", "card_status"],
                before_state=before_state or {},
                after_state=_audit_snapshot(final_post),
                client_ip=client_ip,
            )
    except Exception as e:
        logger.warning(f"Background publish of {post_id} failed: {e}")
        set_post_publish_error(post_id, str(e))
        failed_post = get_post(post_id)
        if failed_post:
            append_post_audit_event(
                post_id,
                actor_role,
                "publish_failed",
                card_id=failed_post.kanban_card_id,
                changed_fields=["publish_status", "publish_error"],
                before_state=before_state or {},
                after_state=_audit_snapshot(failed_post),
                client_ip=client_ip,
            )
        await send_alert(f"❌ Insta Manager: publikacja {post_id} nie powiodła — {e}")


@app.post("/api/posts/{post_id}/publish", status_code=202)
async def api_publish_post(
    post_id: str,
    request: Request,
    payload: Optional[PublishPostPayload] = None,
    admin_actor: ActorContext = Depends(require_admin),
):
    """
    Starts publishing an approved post to Instagram via Meta Graph API.
    Returns 202 immediately — media processing (container polling, up to a few
    minutes for Reels) runs in a background task; poll GET /api/posts/{id}.
    Human-in-the-loop gate: rejects unapproved posts (403) before any API call.
    """
    post = get_post(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    publish_before = _audit_snapshot(post)
    if not post.is_approved:
        raise HTTPException(
            status_code=403,
            detail="CRITICAL: Human approval required before publishing.",
        )

    if payload and payload.publish_targets is not None:
        if not payload.publish_targets:
            raise HTTPException(status_code=422, detail="Wybierz co najmniej jedną platformę publikacji.")
        post = update_post(post_id, PostUpdate(publish_targets=payload.publish_targets)) or post

    if payload and payload.first_comment is not None:
        text = payload.first_comment.strip()
        if len(text) > 2200:
            raise HTTPException(status_code=422, detail="Pierwszy komentarz jest za długi (max 2200 znaków).")
        post = update_post(post_id, PostUpdate(first_comment=text or None)) or post

    caption = (payload.caption if payload and payload.caption else None) \
        or post.caption or post.generated_caption or ""
    if payload and payload.image_url:
        media = payload.image_url
        is_carousel = False
        is_video = MetaPublisher.media_kind(media) == "video"
    else:
        media, is_carousel, is_video = build_publish_media(post)

    # Validate the effective publish state — payload overrides count.
    check_post = post.model_copy(update={
        "caption": caption,
        "media_paths": [media] if media else [],
    })
    issues = validate_publishable(check_post)
    if issues:
        raise HTTPException(status_code=422, detail=issues)

    targets = set(post.publish_targets or ["instagram"])
    if not targets:
        raise HTTPException(status_code=422, detail="Wybierz co najmniej jedną platformę publikacji.")

    # Fail fast on missing provider configuration instead of surfacing it via polling.
    if "instagram" in targets:
        try:
            meta_publisher._require_config()
        except MetaPublisherError as e:
            raise HTTPException(status_code=502, detail=str(e))
    missing_targets = []
    if "facebook" in targets and not crosspost.facebook.is_configured:
        missing_targets.append("Facebook")
    if "threads" in targets and not crosspost.threads.is_configured:
        missing_targets.append("Threads")
    if missing_targets:
        raise HTTPException(
            status_code=502,
            detail=f"Wybrane platformy nie są skonfigurowane: {', '.join(missing_targets)}.",
        )

    if not claim_post_for_publish(post.id):
        raise HTTPException(
            status_code=409,
            detail="Publikacja tego posta już trwa albo post jest już opublikowany.",
        )

    processing_post = get_post(post.id) or post
    _append_audit(
        processing_post,
        admin_actor.role,
        "publish_started",
        changed_fields=["publish_status"],
        before_state=publish_before,
        after_state=_audit_snapshot(processing_post),
        request=request,
    )
    asyncio.create_task(
        _run_publish_background(
            post.id,
            caption,
            media,
            is_carousel,
            is_video,
            actor_role=admin_actor.role,
            client_ip=get_client_ip(request),
            before_state=publish_before,
        )
    )
    return {"post_id": post.id, "publish_status": "processing"}


@app.get("/api/persona")
def api_persona(_admin_actor: ActorContext = Depends(require_admin)):
    """Returns the mined creator persona (writing-style profile), if generated."""
    profile = load_persona()
    if not profile:
        return {"exists": False}
    return {"exists": True, **profile}


def _persona_version_meta(version) -> dict:
    return {
        "version_no": version.version_no,
        "status": version.status,
        "sha256": version.sha256[:12],
        "source_type": version.source_type,
        "created_by": version.created_by,
        "note": version.note,
        "created_at": version.created_at,
        "activated_at": version.activated_at,
        "parent_version_no": version.parent_version_no,
    }


def _sync_active_persona_mirror(profile: Dict[str, Any]) -> None:
    """Best-effort legacy projection; DB stays authoritative if the write fails."""
    try:
        sync_legacy_persona_file(profile)
    except Exception:
        logger.warning("Legacy persona mirror sync failed", exc_info=True)


@app.get("/api/persona/versions")
def api_persona_versions(
    limit: int = 50,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Lists persona versions, newest first (metadata only, no profiles)."""
    return {"versions": [_persona_version_meta(v) for v in list_persona_versions(limit=limit)]}


@app.get("/api/persona/versions/{version_no}")
def api_persona_version(version_no: int, _admin_actor: ActorContext = Depends(require_admin)):
    """Returns the full stored profile of one persona version."""
    version = get_persona_version(version_no)
    if not version:
        raise HTTPException(status_code=404, detail="Persona version not found")
    return version.model_dump()


@app.post("/api/persona/versions/{version_no}/activate")
def api_persona_version_activate(
    version_no: int,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Activates a candidate/superseded version; the previous active becomes superseded."""
    existing = get_persona_version(version_no)
    if not existing:
        raise HTTPException(status_code=404, detail="Persona version not found")
    if existing.status == "rejected":
        raise HTTPException(status_code=409, detail="Cannot activate a rejected persona version")
    activated = activate_persona_version(version_no)
    if activated is None:
        raise HTTPException(status_code=404, detail="Persona version not found")
    _sync_active_persona_mirror(activated.profile)
    return {"version_no": activated.version_no, "status": activated.status}


@app.post("/api/persona/versions/{version_no}/reject")
def api_persona_version_reject(
    version_no: int,
    request: Request,
    admin_actor: ActorContext = Depends(require_admin),
):
    """Rejects a non-active persona version after operator review."""
    existing = get_persona_version(version_no)
    if not existing:
        raise HTTPException(status_code=404, detail="Persona version not found")
    try:
        rejected = reject_persona_version(version_no)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    if rejected is None:
        raise HTTPException(status_code=404, detail="Persona version not found")
    append_security_audit_event(
        actor_role=admin_actor.role,
        auth_method=admin_actor.auth_method,
        action="persona_version_reject",
        object_type="persona_version",
        object_ref=str(version_no),
        client_ip=get_client_ip(request),
        metadata={"version_no": version_no, "source_type": existing.source_type},
    )
    return {"version_no": rejected.version_no, "status": rejected.status}


@app.post("/api/persona/versions/{version_no}/rollback")
def api_persona_version_rollback(
    version_no: int,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Creates and activates a NEW version copying the target's profile."""
    existing = get_persona_version(version_no)
    if not existing:
        raise HTTPException(status_code=404, detail="Persona version not found")
    if existing.status == "rejected":
        raise HTTPException(status_code=409, detail="Cannot rollback to a rejected persona version")
    try:
        rolled = rollback_persona_to(version_no, created_by="admin")
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    if not rolled:
        raise HTTPException(status_code=404, detail="Persona version not found")
    _sync_active_persona_mirror(rolled.profile)
    return {
        "version_no": rolled.version_no,
        "status": rolled.status,
        "rolled_back_from": version_no,
    }


@app.post("/api/persona/import-legacy")
def api_persona_import_legacy(_admin_actor: ActorContext = Depends(require_admin)):
    """
    One-time migration: imports data/persona.json verbatim as version 1
    (source_type='import', status='active'). 409 once any version exists.
    """
    if persona_version_count() > 0:
        raise HTTPException(status_code=409, detail="Persona versions already exist")
    profile = load_legacy_persona_file()
    if not profile:
        raise HTTPException(status_code=404, detail="No legacy persona file to import")
    version = create_persona_version(
        profile,
        source_type="import",
        created_by="admin",
        status="active",
    )
    return {"version_no": version.version_no, "status": version.status}


# ---------- Plan 030: minimized operator-approved agent persona brief ----------

# Plan 062: additive discoverability hint returned with `{"exists": false}` so
# an agent reading the endpoint knows WHY it is empty and who owns the fix.
AGENT_BRIEF_MISSING_HINT = (
    "Brak zatwierdzonego briefu persony — operator musi go wygenerować "
    "i zatwierdzić w konsoli Persony."
)


def _brief_response_payload(brief_row, stale: bool) -> dict:
    """Agent-facing payload: brief content minus internal `_`-prefixed keys.
    Reserved envelope keys are defensively stripped so stored content can
    never corrupt exists/stale/version signaling."""
    _reserved = {"exists", "brief_version", "persona_version_no", "stale"}
    content = {
        k: v
        for k, v in brief_row.brief.items()
        if not k.startswith("_") and k not in _reserved
    }
    return {
        "exists": True,
        "brief_version": brief_row.id[:12],
        "persona_version_no": brief_row.persona_version_no,
        "stale": stale,
        **content,
    }


@app.get("/api/persona/agent-brief")
def api_persona_agent_brief(
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    """
    Agent-facing minimized persona brief. Always the operator-approved
    projection — never the full profile. Every successful read is audited
    (metadata only, never content). Quota applies to role=agent only.
    """
    check_agent_persona_read_quota(actor)

    stale = False
    brief_row = None
    active = get_active_persona_version()
    if active is not None:
        brief_row = get_approved_brief_for_version(active.version_no)
    if brief_row is None:
        brief_row = get_latest_approved_brief()
        if brief_row is not None:
            stale = True

    if brief_row is None:
        append_security_audit_event(
            actor_role=actor.role,
            auth_method=actor.auth_method,
            action="persona_brief_read",
            object_type="persona_brief",
            object_ref=None,
            client_ip=get_client_ip(request),
            metadata={"persona_version_no": None, "stale": False, "result": "not_found"},
        )
        return {"exists": False, "hint": AGENT_BRIEF_MISSING_HINT}

    append_security_audit_event(
        actor_role=actor.role,
        auth_method=actor.auth_method,
        action="persona_brief_read",
        object_type="persona_brief",
        object_ref=str(brief_row.id),
        client_ip=get_client_ip(request),
        metadata={"persona_version_no": brief_row.persona_version_no, "stale": stale},
    )
    return _brief_response_payload(brief_row, stale)


@app.post("/api/persona/briefs/generate")
def api_persona_brief_generate(_admin_actor: ActorContext = Depends(require_admin)):
    """
    Builds the deterministic projection from the ACTIVE persona version and
    stores it as a draft (superseding any existing draft for that version).
    """
    active = get_active_persona_version()
    if active is None:
        raise HTTPException(status_code=409, detail="No active persona version")
    projection = build_brief_projection(active.profile)
    draft = create_persona_brief(active.version_no, projection)
    return draft.model_dump()


@app.get("/api/persona/briefs")
def api_persona_briefs_list(
    version_no: Optional[int] = None,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Lists persona briefs (with content), newest first."""
    return {"briefs": [b.model_dump() for b in list_persona_briefs(version_no=version_no)]}


class ApproveBriefPayload(BaseModel):
    brief: Optional[Dict[str, Any]] = None


@app.post("/api/persona/briefs/{brief_id}/approve")
def api_persona_brief_approve(
    brief_id: str,
    request: Request,
    payload: Optional[ApproveBriefPayload] = None,
    admin_actor: ActorContext = Depends(require_admin),
):
    """
    Approves a draft brief, optionally with operator edits — validated through
    the same scan+cap rules as the projection. Approval + supersede is atomic.
    """
    existing = get_persona_brief(brief_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Persona brief not found")

    edited = None
    if payload is not None and payload.brief is not None:
        try:
            edited = validate_brief(payload.brief)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

    approved = approve_persona_brief(brief_id, edited_brief=edited)
    if approved is None:
        raise HTTPException(status_code=404, detail="Persona brief not found")

    append_security_audit_event(
        actor_role=admin_actor.role,
        auth_method=admin_actor.auth_method,
        action="persona_brief_approve",
        object_type="persona_brief",
        object_ref=str(approved.id),
        client_ip=get_client_ip(request),
        metadata={
            "persona_version_no": approved.persona_version_no,
            "edited": edited is not None,
        },
    )
    return approved.model_dump()


# ---------- Plan 031: write-only structured persona suggestions ----------

PERSONA_SUGGESTION_BODY_CAP_BYTES = 16 * 1024
PERSONA_SUGGESTION_QUEUE_CAP = 10
_PERSONA_SUGGESTION_STATUSES = {"pending", "accepted", "rejected", "conflicted"}


@app.post("/api/persona/suggestions", status_code=201)
async def api_persona_suggestion_create(
    request: Request,
    actor: ActorContext = Depends(resolve_request_actor),
):
    """
    Agent-writeable but agent-unreadable structured suggestion intake.
    Validation is deterministic; no LLM is invoked and submitted content is
    never echoed back in either responses or validation errors.
    """
    check_agent_suggestion_quota(actor)

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > PERSONA_SUGGESTION_BODY_CAP_BYTES:
                raise HTTPException(status_code=413, detail="suggestion_payload_too_large")
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid_content_length")

    raw_body = await request.body()
    if len(raw_body) > PERSONA_SUGGESTION_BODY_CAP_BYTES:
        raise HTTPException(status_code=413, detail="suggestion_payload_too_large")
    try:
        raw_payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=422, detail="invalid_suggestion_payload")
    try:
        payload = PersonaSuggestionPayload.model_validate(raw_payload)
    except ValidationError:
        raise HTTPException(status_code=422, detail="invalid_suggestion_payload")

    hard_errors, flags = validate_suggestion(payload)
    if hard_errors:
        raise HTTPException(status_code=422, detail="invalid_suggestion")

    if count_pending_suggestions() >= PERSONA_SUGGESTION_QUEUE_CAP:
        raise HTTPException(status_code=429, detail="queue_full")

    payload_hash = compute_payload_hash(payload)
    duplicate = find_suggestion_by_hash(payload_hash)
    if duplicate is not None and duplicate.status == "pending":
        raise HTTPException(status_code=409, detail="duplicate")

    active = get_active_persona_version()
    conflicted = active is None or active.version_no != payload.base_version
    suggestion = PersonaSuggestion(
        base_version_no=payload.base_version,
        patch=operations_patch(payload),
        rationale=payload.rationale,
        evidence=payload.evidence,
        flags=flags,
        payload_hash=payload_hash,
        status="conflicted" if conflicted else "pending",
        created_by=actor.role,
    )
    stored = create_persona_suggestion(suggestion)
    append_security_audit_event(
        actor_role=actor.role,
        auth_method=actor.auth_method,
        action="persona_suggestion_create",
        object_type="persona_suggestion",
        object_ref=str(stored.id),
        client_ip=get_client_ip(request),
        metadata={
            "flags": list(flags),
            "base_version": payload.base_version,
            "conflicted": conflicted,
        },
    )
    return {"id": stored.id, "status": stored.status, "flags": stored.flags}


@app.get("/api/persona/suggestions")
def api_persona_suggestions_list(
    status: Optional[str] = None,
    limit: int = 100,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Admin-only review queue. Agents intentionally have no read endpoint."""
    if status is not None and status not in _PERSONA_SUGGESTION_STATUSES:
        raise HTTPException(status_code=422, detail="invalid_suggestion_status")
    rows = list_persona_suggestions(status=status, limit=limit)
    return {"suggestions": [row.model_dump() for row in rows], "count": len(rows)}


@app.post("/api/persona/suggestions/{suggestion_id}/accept")
def api_persona_suggestion_accept(
    suggestion_id: str,
    request: Request,
    admin_actor: ActorContext = Depends(require_admin),
):
    suggestion = get_persona_suggestion(suggestion_id)
    if suggestion is None:
        raise HTTPException(status_code=404, detail="Persona suggestion not found")
    if suggestion.status not in {"pending", "conflicted"}:
        raise HTTPException(status_code=409, detail="suggestion_already_reviewed")

    active = get_active_persona_version()
    if active is None:
        raise HTTPException(status_code=409, detail="No active persona version")
    if active.version_no != suggestion.base_version_no:
        if suggestion.status == "pending":
            update_suggestion_status(suggestion.id, "conflicted")
        raise HTTPException(status_code=409, detail="base_version_conflict")

    try:
        operations = [
            SuggestionOperation.model_validate(op)
            for op in (suggestion.patch or {}).get("operations", [])
        ]
        if not operations:
            raise ValueError("empty suggestion patch")
        patched_profile = apply_operations(active.profile, operations)
    except (ValidationError, ValueError):
        raise HTTPException(status_code=409, detail="suggestion_operations_conflict")

    cleaned_profile, validation_flags = validate_persona_profile(patched_profile)
    cleaned_profile["validation_flags"] = validation_flags
    new_version = create_persona_version(
        cleaned_profile,
        source_type="suggestion",
        created_by="admin",
        status="candidate",
        parent_version_no=active.version_no,
        note=f"suggestion {suggestion.id}",
    )
    activated = activate_persona_version(new_version.version_no)
    if activated is None:
        raise HTTPException(status_code=500, detail="persona_version_activation_failed")
    _sync_active_persona_mirror(activated.profile)
    reviewed = update_suggestion_status(
        suggestion.id,
        "accepted",
        resolution_version_no=activated.version_no,
    )
    append_security_audit_event(
        actor_role=admin_actor.role,
        auth_method=admin_actor.auth_method,
        action="persona_suggestion_accept",
        object_type="persona_suggestion",
        object_ref=str(suggestion.id),
        client_ip=get_client_ip(request),
        metadata={
            "base_version": suggestion.base_version_no,
            "resolution_version_no": activated.version_no,
            "flags": list(suggestion.flags),
        },
    )
    return (reviewed or suggestion).model_dump()


class RejectPersonaSuggestionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(max_length=500)


@app.post("/api/persona/suggestions/{suggestion_id}/reject")
def api_persona_suggestion_reject(
    suggestion_id: str,
    request: Request,
    payload: RejectPersonaSuggestionPayload,
    admin_actor: ActorContext = Depends(require_admin),
):
    suggestion = get_persona_suggestion(suggestion_id)
    if suggestion is None:
        raise HTTPException(status_code=404, detail="Persona suggestion not found")
    if suggestion.status not in {"pending", "conflicted"}:
        raise HTTPException(status_code=409, detail="suggestion_already_reviewed")

    note = payload.note
    reviewed = update_suggestion_status(suggestion.id, "rejected", review_note=note)
    append_security_audit_event(
        actor_role=admin_actor.role,
        auth_method=admin_actor.auth_method,
        action="persona_suggestion_reject",
        object_type="persona_suggestion",
        object_ref=str(suggestion.id),
        client_ip=get_client_ip(request),
        metadata={
            "base_version": suggestion.base_version_no,
            "note_present": bool(note),
            "flags": list(suggestion.flags),
        },
    )
    return (reviewed or suggestion).model_dump()


@app.get("/api/security/audit-log")
def api_security_audit_log(
    action: Optional[str] = None,
    limit: int = 100,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Read-only inspection of the shared security audit sink."""
    events = list_security_audit_events(action=action, limit=limit)
    return {"events": [e.model_dump() for e in events]}


_PERSONA_REFRESH_STATE: Dict[str, Any] = {
    "status": "idle",  # idle | running | done | failed
    "started_at": None,
    "finished_at": None,
    "error": None,
    "result": None,
}
_PERSONA_REFRESH_TASK: Optional[asyncio.Task] = None


def _excluded_unedited_ai_media_ids() -> set:
    """
    Media ids whose published caption is verbatim (normalized) AI output.
    Unedited model text must never feed back into the persona corpus; posts
    without a snapshot (pre-provenance era) stay in as operator-written.
    """
    excluded: set = set()
    try:
        rows = list_posts_with_provenance()
    except Exception:
        logger.warning("Persona corpus hygiene lookup failed; keeping full corpus", exc_info=True)
        return excluded
    for row in rows:
        media_id = str(row.get("external_id") or "").strip()
        snapshot = row.get("generated_caption_snapshot") or ""
        if not media_id or not snapshot.strip():
            continue
        if normalize_caption_for_compare(row.get("caption")) == normalize_caption_for_compare(snapshot):
            excluded.add(media_id)
    return excluded


async def _run_persona_refresh_background(limit: int) -> None:
    """
    Background persona refresh: shared IG media fetch -> style mining ->
    per-game memory can take minutes (50+ LLM calls), so the endpoint
    returns 202 and the UI polls GET /api/persona/refresh-status.
    """
    try:
        try:
            memory_limit = int(os.getenv("GAME_MEMORY_MAX_POSTS", "100"))
        except ValueError:
            memory_limit = 100
        fetch_limit = max(limit, memory_limit)
        media = await meta_publisher.fetch_recent_media(limit=fetch_limit)
        excluded_ids = _excluded_unedited_ai_media_ids()
        profile = await persona_service.refresh(
            meta_publisher, limit=limit, media=media, exclude_media_ids=excluded_ids
        )

        if os.getenv("GAME_MEMORY_ENABLED", "1") != "0":
            try:
                profile["game_memory"] = await refresh_game_memory(
                    meta_publisher,
                    llm_copywriter,
                    limit=memory_limit,
                    media=media[:memory_limit],
                )
            except Exception as e:
                logger.warning("Game memory refresh failed during persona refresh: %s", e)
                profile["game_memory"] = {"enabled": True, "errors": 1}
        _PERSONA_REFRESH_STATE.update(
            status="done", finished_at=utc_now_iso(), result=profile
        )
    except asyncio.CancelledError:
        _PERSONA_REFRESH_STATE.update(
            status="idle", finished_at=utc_now_iso(), error="interrupted"
        )
        raise
    except Exception as e:
        logger.warning("Persona refresh failed: %s", e)
        _PERSONA_REFRESH_STATE.update(
            status="failed", finished_at=utc_now_iso(), error=str(e)
        )


@app.post("/api/persona/refresh", status_code=202)
async def api_persona_refresh(
    limit: int = 25,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """
    Kick off a background persona refresh (style mining + game memory).
    Returns 202 immediately — poll GET /api/persona/refresh-status.
    Single-flight: a second call while one is running gets 409.
    """
    global _PERSONA_REFRESH_TASK
    task = _PERSONA_REFRESH_TASK
    if (
        _PERSONA_REFRESH_STATE["status"] == "running"
        and task is not None
        and not task.done()
    ):
        raise HTTPException(status_code=409, detail="Persona refresh already running")
    started = utc_now_iso()
    _PERSONA_REFRESH_STATE.update(
        status="running",
        started_at=started,
        finished_at=None,
        error=None,
        result=None,
    )
    _PERSONA_REFRESH_TASK = asyncio.create_task(
        _run_persona_refresh_background(limit)
    )
    return {"status": "running", "started_at": started}


@app.get("/api/persona/refresh-status")
def api_persona_refresh_status(_admin_actor: ActorContext = Depends(require_admin)):
    """
    Poll target for the async persona refresh. `result` carries the profile
    payload (same shape the old synchronous endpoint returned) only when done.
    """
    state = dict(_PERSONA_REFRESH_STATE)
    task = _PERSONA_REFRESH_TASK
    if state["status"] == "running" and task is not None and task.done():
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            exc = None
        state.update(
            status="failed",
            finished_at=utc_now_iso(),
            error=str(exc) if exc else "interrupted",
        )
    out = {
        "status": state["status"],
        "started_at": state["started_at"],
        "finished_at": state["finished_at"],
        "error": state["error"],
    }
    if state["status"] == "done":
        out["result"] = state["result"]
    return out


class SchedulePostPayload(BaseModel):
    scheduled_for: str  # ISO datetime; naive values are read as server-local time


@app.post("/api/posts/{post_id}/schedule")
def api_schedule_post(
    post_id: str,
    payload: SchedulePostPayload,
    request: Request,
    admin_actor: ActorContext = Depends(require_admin),
):
    """
    Arms a post for auto-publishing at `scheduled_for` (local scheduler —
    Graph API has no native scheduling). Pre-flight gate: the post must be
    publishable (approved, caption <= 2200 chars, <=5 hashtags, media present).
    """
    post = get_post(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    before = _audit_snapshot(post)
    try:
        dt = datetime.fromisoformat(payload.scheduled_for.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="Nieprawidłowy format daty (wymagane ISO 8601).")

    issues = validate_publishable(post)
    if issues:
        raise HTTPException(status_code=422, detail=issues)
    if dt.tzinfo is None:
        dt = dt.astimezone()  # naive -> server-local -> aware
    scheduled_utc = dt.astimezone(timezone.utc).isoformat()

    updated = set_post_schedule(post_id, scheduled_utc)
    if not updated:
        raise HTTPException(status_code=404, detail="Post not found")
    card = get_card(post.kanban_card_id)
    changed_fields = ["scheduled_for"]
    if card and card.status not in ("scheduled", "published"):
        card = move_card(card.id, "scheduled", 0) or card
        changed_fields.append("card_status")
    _append_audit(
        updated,
        admin_actor.role,
        "scheduled",
        card=card,
        changed_fields=changed_fields,
        before_state=before,
        after_state=_audit_snapshot(updated, card),
        request=request,
    )
    return {"post": updated.model_dump(), "scheduled_for": scheduled_utc}


@app.delete("/api/posts/{post_id}/schedule")
def api_unschedule_post(
    post_id: str,
    request: Request,
    admin_actor: ActorContext = Depends(require_admin),
):
    """Disarms a post's auto-publish schedule."""
    post = get_post(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    before = _audit_snapshot(post)
    updated = set_post_schedule(post_id, None)
    if not updated:
        raise HTTPException(status_code=404, detail="Post not found")
    card = get_card(post.kanban_card_id)
    changed_fields = ["scheduled_for"]
    if card and card.status == "scheduled":
        card = move_card(card.id, "approved", 0) or card
        changed_fields.append("card_status")
    _append_audit(
        updated,
        admin_actor.role,
        "unscheduled",
        card=card,
        changed_fields=changed_fields,
        before_state=before,
        after_state=_audit_snapshot(updated, card),
        request=request,
    )
    return {"post": updated.model_dump()}


@app.get("/api/posts/{post_id}/insights")
async def api_post_insights(post_id: str):
    """Fetches Meta Graph API engagement metrics for a published post and stores them."""
    post = get_post(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    if not post.external_id:
        raise HTTPException(
            status_code=400,
            detail="Post nie ma external_id — nie został jeszcze opublikowany przez Meta Graph API.",
        )
    try:
        insights = await meta_publisher.get_post_insights(post.external_id)
    except MetaPublisherError as e:
        raise HTTPException(status_code=502, detail=str(e))

    update_post_insights(post.id, insights.model_dump())
    return insights


@app.post("/api/admin/reconcile-links")
async def api_reconcile_links(_admin_actor: ActorContext = Depends(require_admin)):
    """Runs the published-post link reconcile sweep on demand (debug/ops)."""
    from services.reconcile import reconcile_published_links
    return await reconcile_published_links(meta_publisher)


@app.get("/api/posts/{post_id}/comments")
async def api_list_post_comments(post_id: str):
    """Lists synced inbound Instagram comments and unread count for a post."""
    from core.db import count_unread_comments, list_post_comments
    comments = list_post_comments(post_id)
    return {
        "comments": [c.model_dump() for c in comments],
        "unread": count_unread_comments(post_id),
    }


@app.get("/api/comments/unread")
async def api_unread_comments():
    """Returns {post_id: unread_count} map for Kanban unread chips."""
    from core.db import count_unread_comments_by_post
    return count_unread_comments_by_post()


@app.post("/api/posts/{post_id}/comments/mark-read")
async def api_mark_post_comments_read(
    post_id: str,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Marks all synced comments on a post as read."""
    from core.db import mark_post_comments_read
    updated = mark_post_comments_read(post_id)
    return {"marked_read": updated}


@app.post("/api/comments/{comment_id}/reply")
async def api_reply_to_comment(
    comment_id: str,
    payload: Dict[str, Any],
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Sends a public reply to an Instagram comment via Meta Graph API."""
    from core.db import mark_comment_replied
    message = str(payload.get("message") or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="Treść odpowiedzi nie może być pusta.")
    if len(message) > 2200:
        raise HTTPException(status_code=400, detail="Odpowiedź przekracza limit 2200 znaków.")
    try:
        reply_id = await meta_publisher.reply_to_comment(comment_id, message)
    except MetaPublisherError as e:
        raise HTTPException(status_code=502, detail=str(e))
    mark_comment_replied(comment_id, reply_id)
    return {"reply_id": reply_id}


@app.post("/api/admin/sync-comments")
async def api_admin_sync_comments(_admin_actor: ActorContext = Depends(require_admin)):
    """Runs inbound Instagram comments sync on demand."""
    from services.comments_sync import sync_recent_comments
    return await sync_recent_comments(meta_publisher)


@app.get("/api/posts/{post_id}/metrics-history")
def api_metrics_history(post_id: str, limit: int = 90):
    """Snapshot history (newest first) for +1h / 24h / 7d / 30d pickups."""
    from core.db import list_metrics_snapshots
    rows = list_metrics_snapshots(post_id, limit=limit)
    return {
        "snapshots": [r.model_dump() for r in rows],
        "latest": rows[0].model_dump() if rows else None,
        "count": len(rows),
    }


# ============================================================
# One-shot media hosting (social-mcp pattern)
# ============================================================

# ============================================================
# Auth & Session Endpoints (Plan 010 Phase B)
# ============================================================

class LoginPayload(BaseModel):
    username: Optional[str] = None
    password: Optional[str] = None
    token: Optional[str] = None


class AgentAccessPayload(BaseModel):
    enabled: bool


@app.post("/api/auth/login")
def api_auth_login(payload: LoginPayload, request: Request):
    ip = get_client_ip(request)
    if login_rate_limiter.is_limited(ip):
        return JSONResponse(
            {"detail": "Zbyt wiele nieudanych prób logowania. Spróbuj ponownie później."},
            status_code=429,
            headers={"Retry-After": "900"},
        )

    secret = (payload.password if payload.password is not None else payload.token) or ""
    role = verify_credentials(secret, username=payload.username)
    if role is None:
        login_rate_limiter.record_failure(ip)
        return JSONResponse(
            {"detail": "Nieprawidłowy klucz dostępu lub konto jest zablokowane."},
            status_code=401,
        )

    login_rate_limiter.record_success(ip)
    cookie_val, expires_at, ttl_s = mint_session_cookie(role)
    if role == "agent":
        maybe_alert_agent_login(ip)

    resp = JSONResponse(
        {
            "authenticated": True,
            "role": role,
            "expires_at": expires_at,
            "agent_access_enabled": is_agent_access_enabled(),
            "agent_configured": bool(get_agent_token()),
            "quotas": get_agent_quota_status(ActorContext(role=role, auth_method="cookie")),
        }
    )
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=cookie_val,
        max_age=ttl_s,
        httponly=True,
        secure=is_public_mode(),
        samesite="lax",
        path="/",
    )
    return resp


@app.post("/api/auth/logout")
def api_auth_logout():
    resp = JSONResponse({"authenticated": False})
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return resp


@app.get("/api/auth/me")
def api_auth_me(request: Request):
    actor: Optional[ActorContext] = getattr(request.state, "actor", None)
    if actor is None:
        return JSONResponse({"authenticated": False, "role": None}, status_code=401)
    return {
        "authenticated": True,
        "role": actor.role,
        "auth_method": actor.auth_method,
        "expires_at": actor.expires_at,
        "auth_required": is_auth_required(),
        "agent_access_enabled": is_agent_access_enabled(),
        "agent_configured": bool(get_agent_token()),
        "quotas": get_agent_quota_status(actor),
    }


@app.post("/api/auth/agent-access")
def api_auth_agent_access(payload: AgentAccessPayload, request: Request):
    actor: Optional[ActorContext] = getattr(request.state, "actor", None)
    if actor is None or actor.role != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")
    return set_agent_access_enabled(payload.enabled)


@app.api_route("/media/once/{token}", methods=["GET", "HEAD"])
def serve_one_shot_media(token: str):
    """
    Serves a local media file behind a random one-shot token URL.
    Tokens are minted by MetaPublisher for each publish, are TTL- and
    use-count-bound, and are revoked after a successful publish.
    """
    path = media_links.resolve(token)
    if path is None or not path.exists():
        status = 404 if is_public_mode() else 410
        raise HTTPException(status_code=status, detail="Media link expired, used up, or revoked.")
    return FileResponse(path)


# ============================================================
# Publishers Map Endpoints
# ============================================================

@app.get("/api/publishers")
def api_list_publishers(
    verified_only: bool = False,
    _actor: ActorContext = Depends(resolve_request_actor),
):
    pubs = list_publishers(verified_only=verified_only)
    return {"publishers": [p.model_dump() for p in pubs]}


@app.post("/api/publishers")
def api_create_publisher(
    pub_in: PublisherMapCreate,
    _admin_actor: ActorContext = Depends(require_admin),
):
    pub = upsert_publisher_map(pub_in)
    return pub


class VerifyPublisherPayload(BaseModel):
    is_verified: bool = True


@app.put("/api/publishers/{pub_id}/verify")
def api_verify_publisher(
    pub_id: int,
    payload: VerifyPublisherPayload,
    _admin_actor: ActorContext = Depends(require_admin),
):
    pub = verify_publisher(pub_id, is_verified=payload.is_verified)
    if not pub:
        raise HTTPException(status_code=404, detail="Publisher not found")
    return pub


@app.put("/api/publishers/{pub_id}")
def api_update_publisher(
    pub_id: int,
    payload: PublisherMapUpdate,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Edits name/handle/notes/verification of an existing publisher mapping."""
    pub = update_publisher(pub_id, payload)
    if not pub:
        raise HTTPException(status_code=404, detail="Publisher not found")
    return pub


@app.delete("/api/publishers/{pub_id}")
def api_delete_publisher(
    pub_id: int,
    _admin_actor: ActorContext = Depends(require_admin),
):
    success = delete_publisher(pub_id)
    if not success:
        raise HTTPException(status_code=404, detail="Publisher not found")
    return {"deleted": True}


@app.get("/api/signatures")
def api_list_signatures(kind: Optional[str] = None):
    return {"signatures": [s.model_dump() for s in list_signatures(kind=kind)]}


@app.post("/api/signatures")
def api_create_signature(
    sig_in: SignatureCreate,
    _admin_actor: ActorContext = Depends(require_admin),
):
    return create_signature(sig_in)


@app.put("/api/signatures/{sig_id}")
def api_update_signature(
    sig_id: str,
    payload: SignatureUpdate,
    _admin_actor: ActorContext = Depends(require_admin),
):
    sig = update_signature(sig_id, payload)
    if not sig:
        raise HTTPException(status_code=404, detail="Signature not found")
    if payload.is_default is True:
        sig = set_signature_default(sig_id)
    return sig


@app.delete("/api/signatures/{sig_id}")
def api_delete_signature(
    sig_id: str,
    _admin_actor: ActorContext = Depends(require_admin),
):
    if not delete_signature(sig_id):
        raise HTTPException(status_code=404, detail="Signature not found")
    return {"deleted": True}


def validate_safe_path(target: Union[str, Path]) -> Path:
    """Ensures target path resides strictly within the workspace directory."""
    resolved = Path(target).resolve()
    workspace = Path.cwd().resolve()
    try:
        resolved.relative_to(workspace)
    except ValueError:
        raise HTTPException(status_code=403, detail="Access denied: path outside workspace")
    return resolved


def validate_upload_path(target: Union[str, Path]) -> Path:
    """Stricter check for photo/Vision endpoints: media root AND inside assets/uploads."""
    resolved = _safe_media_path_or_400(str(target))
    uploads_root = (Path.cwd() / "assets/uploads").resolve()
    try:
        resolved.relative_to(uploads_root)
    except ValueError:
        raise HTTPException(status_code=400, detail="image_path must point inside assets/uploads")
    return resolved


def _relative_media_path(path: Path) -> str:
    """Workspace-relative POSIX path when possible (matches upload file_path).

    Pure string arithmetic — deliberately no resolve() so this helper never
    touches the filesystem.
    """
    try:
        norm = os.path.normpath(str(path))
        if not os.path.isabs(norm):
            norm = os.path.normpath(os.path.join(str(Path.cwd()), norm))
        cwd = os.path.normpath(str(Path.cwd()))
        if norm.startswith(cwd + os.sep):
            return Path(norm).relative_to(cwd).as_posix()
        return Path(norm).as_posix()
    except (ValueError, OSError):
        return path.as_posix()


# ============================================================
# Photo Engine Endpoints
# ============================================================

def _downscale_on_ingest(path: Path, max_dim: int = 3000) -> None:
    """
    Bounds stored uploads so later cv2/PIL decodes can't OOM a small host.
    PIL's draft() asks the JPEG decoder to reduce during decode — the full-res
    bitmap is never materialized. No-op for small images and non-decodables.

    Legacy helper kept for callers that need it: the upload endpoint no
    longer calls it because the master must stay byte-lossless (plan 074) —
    bounded decode-time reads replaced in-place re-encoding.
    """
    try:
        with Image.open(path) as img:
            fmt = (img.format or "").upper()
            w, h = img.size  # header-only read
            if max(w, h) <= max_dim:
                return
            img.draft("RGB", (max_dim, max_dim))
            img.thumbnail((max_dim, max_dim), Image.LANCZOS)
            if fmt == "PNG":
                img.save(path, format="PNG", optimize=True)
            elif fmt == "WEBP":
                img.save(path, format="WEBP", quality=90)
            else:
                img.convert("RGB").save(path, format="JPEG", quality=90)
            logger.info(f"Ingest downscale: {path.name} {w}x{h} -> {img.size[0]}x{img.size[1]}")
    except Exception as e:
        logger.warning(f"Ingest downscale skipped for {path}: {e}")


@app.post("/api/photo/upload")
async def api_photo_upload(
    file: UploadFile = File(...),
    actor: ActorContext = Depends(resolve_request_actor),
):
    check_agent_upload_quota(actor)
    uploads_dir = Path("assets/uploads")
    uploads_dir.mkdir(parents=True, exist_ok=True)

    # Sanitize filename (prevent directory traversal)
    clean_name = Path(file.filename or "photo.jpg").name
    clean_name = re.sub(r"[^\w.\-_]", "_", clean_name)
    if not clean_name:
        clean_name = "photo.jpg"

    is_video = Path(clean_name).suffix.lower() in MetaPublisher.VIDEO_EXTS

    content = await file.read()
    if not content or len(content) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty (0 bytes)")
    try:
        upload_meta = validate_uploaded_bytes(clean_name, content)
    except ValueError as exc:
        detail = str(exc)
        if "invalid or unsupported image data" in detail.lower():
            detail = "Invalid image format. Supported formats: JPEG, PNG, WebP"
        raise HTTPException(status_code=400, detail=detail)
    limit = 250 * 1024 * 1024 if is_video else 50 * 1024 * 1024
    if len(content) > limit:
        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file exceeds {'250' if is_video else '50'}MB limit",
        )

    filename = f"{'reel' if is_video else 'photo'}_{int(datetime.now(timezone.utc).timestamp())}_{clean_name}"
    target_path = uploads_dir / filename
    target_path.write_bytes(content)

    if is_video:
        # Validate readable video via cv2 (container/codec sanity before Meta sees it)
        cap = cv2.VideoCapture(str(target_path))
        try:
            if not cap.isOpened():
                target_path.unlink(missing_ok=True)
                raise HTTPException(status_code=400, detail="Invalid video format. Supported: MP4, MOV (H.264/AAC)")
            fps = cap.get(cv2.CAP_PROP_FPS) or 0
            frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
            duration_s = frames / fps if fps > 0 else 0
        finally:
            cap.release()
        return {
            "file_path": str(target_path).replace("\\", "/"),
            "filename": filename,
            "media_kind": "video",
            "duration_s": round(duration_s, 1),
        }

    # Metadata (EXIF/GPS/XMP/IPTC) must never survive on disk under a
    # predictable URL; strip losslessly, keeping only Orientation + ICC.
    try:
        if strip_image_metadata(target_path):
            logger.info(f"Stripped image metadata: {filename}")
    except Exception as e:
        logger.warning(f"Metadata strip skipped for {target_path}: {e}")

    # Master invariant: the stored upload is the metadata-stripped ORIGINAL
    # bytes — never re-encoded or downscaled in place. Lossy compression is
    # applied exactly once, at publish/export time by process-final. Reads
    # are bounded at decode time instead (JPEG draft + thumbnail), which is
    # what _downscale_on_ingest was protecting.
    try:
        probe = safe_cv2_read_bounded(target_path, max_dim=1024)
    except Exception:
        probe = None
    if probe is None:
        target_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Invalid image format. Supported formats: JPEG, PNG, WebP")

    return {
        "file_path": str(target_path).replace("\\", "/"),
        "filename": filename,
        "media_kind": "image",
        "width": int(upload_meta["width"]),
        "height": int(upload_meta["height"]),
    }


# Feed-legal aspect ratios: 4:5 (portrait) and 1:1 (square) publish cleanly
# to the IG feed; 9:16 is for Stories/Reels only (invalid for feed images).
_ASPECT_RATIOS = {"4:5": (4, 5), "1:1": (1, 1), "9:16": (9, 16)}


def _parse_aspect(value: str) -> tuple:
    return _ASPECT_RATIOS.get(value, (4, 5))


def _parse_crop_aspect(value: Optional[str]) -> Optional[tuple]:
    """Parses 'w:h' crop-aspect strings incl. fractional hero-box ratios like '1.292:1'."""
    if not value:
        return None
    try:
        w, h = value.split(":")
        return (float(w), float(h))
    except (ValueError, AttributeError):
        return None


class PhotoOpInput(BaseModel):
    """One step in the ordered photo-op stack: registry id + params."""
    op: str
    enabled: bool = True
    params: Dict[str, Any] = {}


class PhotoProcessPayload(BaseModel):
    image_path: str
    clahe_clip: float = Field(1.5, ge=1.0, le=3.0)
    apply_clahe: bool = True
    sharpen_amount: float = Field(0.6, ge=0.0, le=2.5)
    denoise_strength: int = Field(0, ge=0, le=10)  # 0 = off; 1-10 -> fastNlMeans h
    wb_shift: int = Field(0, ge=-30, le=30)  # Lab a/b shift (negative = cooler)
    aspect_ratio: str = "4:5"  # "4:5" | "1:1" | "9:16" — canvas size for spotlight
    # Actual aspect the cropper frames at (feed ratio in feed mode, hero-box
    # ratio in spotlight mode). Falls back to aspect_ratio when absent.
    crop_aspect: Optional[str] = None
    # Manual crop (sent once the user drags/zooms the cropper); None = smart-crop
    crop_zoom: Optional[float] = None
    crop_cx: Optional[float] = None
    crop_cy: Optional[float] = None
    # Ordered op stack (plan 050). Non-empty => authoritative: the flat
    # enhancement fields above are ignored; framing fields still apply.
    ops: Optional[List[PhotoOpInput]] = None


def _resolve_photo_ops(payload: PhotoProcessPayload) -> List[dict]:
    """ops[] when present (authoritative), else legacy derivation from flat fields."""
    if payload.ops:
        return [o.model_dump() for o in payload.ops]
    return photo_ops.legacy_ops(
        denoise_strength=payload.denoise_strength,
        wb_shift=payload.wb_shift,
        clahe_clip=payload.clahe_clip,
        apply_clahe=payload.apply_clahe,
        sharpen_amount=payload.sharpen_amount,
    )


def _run_photo_ops(img: np.ndarray, payload: PhotoProcessPayload, ratio: tuple,
                   stages: tuple = ("geometry", "enhancement")) -> np.ndarray:
    """Executor wrapper: op-stack validation errors surface as 422."""
    try:
        return photo_ops.run_photo_ops(
            img,
            _resolve_photo_ops(payload),
            ratio=ratio,
            crop_zoom=payload.crop_zoom,
            crop_cx=payload.crop_cx,
            crop_cy=payload.crop_cy,
            stages=stages,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


def _apply_photo_pipeline(
    img: np.ndarray, payload: PhotoProcessPayload, ratio: tuple
) -> np.ndarray:
    """
    Shared pipeline for preview and final: geometry ops -> framing crop ->
    enhancement ops (plan 050). Denoise runs on whatever resolution the
    caller passes in — the preview feeds a proxy, the final the cropped
    full-res.
    """
    return _run_photo_ops(img, payload, ratio)


def _feed_target_dims(ratio: tuple) -> tuple:
    """IG feed width is 1080 px; height follows the crop aspect."""
    return (1080, int(round(1080 * ratio[1] / ratio[0])))


@app.get("/api/photo/ops")
def api_photo_ops_catalog():
    """Op registry catalog — the discovery surface for agents composing ops[] stacks."""
    return {"ops": photo_ops.catalog()}


@app.get("/api/photo/master")
def api_photo_master(image_path: str):
    """Resolves the lossless master for a (possibly processed) upload path.

    process-final writes processed_<ts>.json with the master it read; this
    endpoint returns the master when the sidecar exists and points at a file
    that still exists, otherwise the queried path itself.
    """
    img_path = validate_upload_path(image_path)
    # Containment re-proven inline so the file accesses below sit in the
    # dominating prefix guard, not behind a helper boundary.
    uploads_root = os.path.normpath(str(Path.cwd() / "assets/uploads"))
    norm = os.path.normpath(str(img_path))
    if not norm.startswith(uploads_root + os.sep):
        raise HTTPException(status_code=400, detail="image_path must stay inside assets/uploads")
    if not os.path.isfile(norm):
        raise HTTPException(status_code=404, detail="Input image not found")
    is_processed = os.path.basename(norm).startswith("processed_")
    master_path = _relative_media_path(Path(norm))
    if is_processed:
        sidecar = os.path.splitext(norm)[0] + ".json"
        if os.path.isfile(sidecar):
            try:
                with open(sidecar, encoding="utf-8") as fh:
                    data = json.load(fh)
                candidate = data.get("master_path")
                if candidate:
                    resolved = validate_upload_path(candidate)
                    rnorm = os.path.normpath(str(resolved))
                    if rnorm.startswith(uploads_root + os.sep) and os.path.isfile(rnorm):
                        master_path = _relative_media_path(Path(rnorm))
            except (ValueError, OSError, json.JSONDecodeError):
                pass
    return {
        "image_path": _relative_media_path(Path(norm)),
        "master_path": master_path,
        "is_processed": is_processed,
    }


def _read_studio_photo_or_400(img_path: Path):
    if img_path.suffix.lower() in VIDEO_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="Pliki wideo nie wymagają obróbki zdjęciowej — dołącz klip bezpośrednio do mediów posta.",
        )
    try:
        return safe_cv2_read_bounded(img_path)
    except Exception as e:
        logger.warning(f"Failed to read studio image {img_path.name}: {e}")
        raise HTTPException(
            status_code=400,
            detail="Nie udało się odczytać pliku obrazu (nieobsługiwany lub uszkodzony format).",
        )


@app.post("/api/photo/process-preview")
def api_photo_process_preview(payload: PhotoProcessPayload):
    """Fast preview processing (<40ms) with proxy generation and safe path checking."""
    img_path = validate_upload_path(payload.image_path)
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="Input image not found")

    raw_img = _read_studio_photo_or_400(img_path)

    # Generate proxy — denoise on the proxy approximates the final look and
    # stays interactive; the real fastNlMeans runs in process-final.
    proxy = photo_engine.generate_proxy(raw_img, max_dim=800)
    ratio = _parse_crop_aspect(payload.crop_aspect) or _parse_aspect(payload.aspect_ratio)
    sharpened = _apply_photo_pipeline(proxy, payload, ratio)

    preview_name = f"preview_{int(datetime.now(timezone.utc).timestamp())}.jpg"
    preview_path = Path("assets/uploads") / preview_name
    safe_cv2_write(preview_path, sharpened, quality=90)

    return {
        "preview_url": f"/assets/uploads/{preview_name}",
        "preview_path": str(preview_path).replace("\\", "/"),
    }


def _run_photo_process_final(payload: PhotoProcessPayload) -> Dict[str, Any]:
    img_path = validate_upload_path(payload.image_path)
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="Input image not found")

    raw_img = _read_studio_photo_or_400(img_path)

    ratio = _parse_crop_aspect(payload.crop_aspect) or _parse_aspect(payload.aspect_ratio)
    sharpened = _apply_photo_pipeline(raw_img, payload, ratio)

    target_w, target_h = _feed_target_dims(ratio)
    if sharpened.shape[1] > target_w:
        sharpened = cv2.resize(sharpened, (target_w, target_h), interpolation=cv2.INTER_AREA)

    out_name = f"processed_{int(datetime.now(timezone.utc).timestamp())}.jpg"
    out_path = Path("assets/uploads") / out_name
    # The single lossy compression step of the whole pipeline, written as
    # tagged sRGB. Every edit re-reads the lossless master instead.
    save_image_srgb(out_path, sharpened, quality=95)

    # Sidecar links the derived output back to its lossless master so a
    # later edit session can resume from the original, never this JPEG.
    master_rel = _relative_media_path(img_path)
    try:
        out_path.with_suffix(".json").write_text(
            json.dumps({"master_path": master_rel, "saved_at": utc_now_iso()}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as e:
        logger.warning(f"Could not write master sidecar for {out_path.name}: {e}")

    return {
        "file_path": str(out_path).replace("\\", "/"),
        "file_url": f"/assets/uploads/{out_name}",
        "master_path": master_rel,
        "width": int(sharpened.shape[1]),
        "height": int(sharpened.shape[0]),
    }


@app.post("/api/photo/process-final")
async def api_photo_process_final(payload: PhotoProcessPayload):
    """
    Full-resolution processed photo (crop -> denoise -> WB+CLAHE -> sharpen)
    written to assets/uploads — this is what 'use photo directly as post
    media' publishes, unlike process-preview which only renders a small
    proxy. Output is downscaled to the 1080px feed width (never upscaled).
    """
    async with _RENDER_SEMAPHORE:
        return await asyncio.to_thread(_run_photo_process_final, payload)


class DetailPreviewPayload(PhotoProcessPayload):
    detail_cx: float = Field(0.5, ge=0.0, le=1.0)   # normalized center on the FINAL framing
    detail_cy: float = Field(0.5, ge=0.0, le=1.0)
    detail_size: int = Field(480, ge=128, le=1024)  # px square edge in output pixels


def _run_photo_detail_preview(payload: DetailPreviewPayload) -> Dict[str, Any]:
    """Renders a same-pixel before/after crop from the publishable full-res output."""
    img_path = validate_upload_path(payload.image_path)
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="Input image not found")

    raw_img = _read_studio_photo_or_400(img_path)

    ratio = _parse_crop_aspect(payload.crop_aspect) or _parse_aspect(payload.aspect_ratio)
    after = _apply_photo_pipeline(raw_img, payload, ratio)

    target_w, target_h = _feed_target_dims(ratio)
    if after.shape[1] > target_w:
        after = cv2.resize(after, (target_w, target_h), interpolation=cv2.INTER_AREA)

    # Unenhanced reference: geometry ops + framing only (stage filter inside
    # the shared executor), then the same publish-time downscale. The
    # enhancement chain itself must stay shared and untouched.
    before = _run_photo_ops(raw_img, payload, ratio, stages=("geometry",))
    if before.shape[1] > target_w:
        before = cv2.resize(before, (target_w, target_h), interpolation=cv2.INTER_AREA)

    if before.shape[:2] != after.shape[:2]:
        raise HTTPException(status_code=500, detail="Detail preview before/after dimensions diverged")

    h, w = before.shape[:2]
    edge = min(payload.detail_size, w, h)
    cx = int(round(payload.detail_cx * w))
    cy = int(round(payload.detail_cy * h))
    half = edge // 2
    # Keep a square window inside the frame. When the frame itself is smaller
    # than detail_size, edge above shrinks the crop — never upscale or pad.
    x1 = max(0, min(w - edge, cx - half))
    y1 = max(0, min(h - edge, cy - half))
    x2 = x1 + edge
    y2 = y1 + edge
    before_crop = before[y1:y2, x1:x2]
    after_crop = after[y1:y2, x1:x2]

    stamp = int(datetime.now(timezone.utc).timestamp() * 1000)
    suffix = uuid4().hex[:8]
    before_name = f"detail_before_{stamp}_{suffix}.png"
    after_name = f"detail_after_{stamp}_{suffix}.png"
    out_dir = Path("assets/uploads")
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_cv2_write(out_dir / before_name, before_crop)
    safe_cv2_write(out_dir / after_name, after_crop)

    return {
        "before_url": f"/assets/uploads/{before_name}",
        "after_url": f"/assets/uploads/{after_name}",
        "size": int(edge),
    }


@app.post("/api/photo/detail-preview")
async def api_photo_detail_preview(payload: DetailPreviewPayload):
    """Full-resolution 100% before/after region; expensive denoise stays off the event loop."""
    async with _RENDER_SEMAPHORE:
        return await asyncio.to_thread(_run_photo_detail_preview, payload)


class AutoPlanPayload(BaseModel):
    image_path: str
    aspect_ratio: str = "4:5"
    crop_aspect: Optional[str] = None


@app.post("/api/photo/auto-plan")
def api_photo_auto_plan(payload: AutoPlanPayload):
    """
    Deterministic enhancement plan for an uploaded image (noise, WB, CLAHE,
    sharpen, smart-crop box) — the Vision Director's offline baseline.

    Writes a sidecar '<name>.plan.json' next to the upload so the plan
    survives leaving the form; attaching the photo to a post snapshots it
    into posts.insights.photo_plan.
    """
    img_path = validate_upload_path(payload.image_path)
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="Input image not found")

    img = _read_studio_photo_or_400(img_path)

    ratio = _parse_crop_aspect(payload.crop_aspect) or _parse_aspect(payload.aspect_ratio)
    plan = photo_engine.auto_plan(img, ratio)
    plan["source"] = "auto"
    # Ops-stack equivalent of the flat plan fields — agents can POST this
    # array back as payload.ops directly (plan 050 contract).
    plan["suggested_ops"] = photo_ops.legacy_ops(
        denoise_strength=plan["denoise_strength"],
        wb_shift=plan["color_temperature_shift"],
        clahe_clip=plan["clahe_clip_limit"],
        apply_clahe=plan["apply_clahe"],
        sharpen_amount=plan["unsharp_strength"],
    )
    try:
        sidecar = img_path.parent / f"{img_path.stem}.plan.json"
        sidecar.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning(f"Could not write photo plan sidecar for {img_path.name}: {e}")

    return {"plan": plan}


# ============================================================
# 4K Rendering Endpoints
# ============================================================

class RenderSpotlightPayload(BaseModel):
    game_id: Optional[str] = None
    custom_title: Optional[str] = None  # free-text title for games not on the shelf
    hero_image_path: Optional[str] = None
    aspect_ratio: str = "4:5"
    high_res: bool = False
    hook_text: Optional[str] = None
    # Manual hero framing from the cropper (None = center-crop)
    crop_zoom: Optional[float] = None
    crop_cx: Optional[float] = None
    crop_cy: Optional[float] = None


def _run_render_spotlight(payload: RenderSpotlightPayload) -> Dict[str, Any]:
    if payload.aspect_ratio not in _ASPECT_RATIOS:
        raise HTTPException(
            status_code=422,
            detail=f"Nieobsługiwany format kompozycji spotlight: {payload.aspect_ratio}. Dostępne: 4:5, 1:1, 9:16",
        )
    game = get_board_game(payload.game_id) if payload.game_id else None
    if not game:
        # Games still in transit / outside the collection render with a
        # free-text title and no BGG badge.
        custom = (payload.custom_title or "").strip()
        if not custom:
            raise HTTPException(status_code=400, detail="Podaj game_id albo custom_title.")
        game = BoardGame(id="custom", name=custom)

    hero_path = None
    if payload.hero_image_path:
        hero_path = str(_safe_media_path_or_400(payload.hero_image_path))

    ratio = _parse_aspect(payload.aspect_ratio)
    rendered_pil = composer.render_spotlight(
        game=game,
        hero_image_path=hero_path,
        aspect_ratio=ratio,
        high_res=payload.high_res,
        hook_text=payload.hook_text,
        crop_zoom=payload.crop_zoom,
        crop_cx=payload.crop_cx,
        crop_cy=payload.crop_cy,
    )

    out_name = f"spotlight_{game.id}_{int(datetime.now(timezone.utc).timestamp())}.png"
    out_path = Path("assets/uploads") / out_name
    rendered_pil.save(out_path, format="PNG")

    return {
        "render_url": f"/assets/uploads/{out_name}",
        "render_path": str(out_path).replace("\\", "/"),
    }


@app.post("/api/render/spotlight")
async def api_render_spotlight(payload: RenderSpotlightPayload):
    async with _RENDER_SEMAPHORE:
        return await asyncio.to_thread(_run_render_spotlight, payload)


class RenderRadarPayload(BaseModel):
    card_id: Optional[str] = None
    game_id: Optional[str] = None
    custom_title: Optional[str] = None
    graphic_hook: Optional[str] = None
    category: Optional[str] = None
    high_res: bool = False
    theme_id: Optional[str] = None
    layout: Optional[str] = None
    cover_image_path: Optional[str] = None
    publisher_name: Optional[str] = None


RADAR_CATEGORY_LABELS = {
    "crowdfunding": "KAMPANIA",
    "forum_drama": "DRAMA",
    "forum_discussion": "DYSKUSJA",
    "solo_community": "SOLO",
    "fan_scenario": "SCENARIUSZ",
    "publisher_news": "NEWS",
    "bgg_hotness": "HOTNESS",
    "shelf_activity": "PÓŁKA",
    "community_activity": "SPOŁECZNOŚĆ",
}


@app.get("/api/render/radar/themes")
def api_list_radar_themes():
    """Returns all registered hexagonal background themes from assets/backgrounds/manifest.json."""
    from core.radar_themes import load_radar_themes

    themes = load_radar_themes()
    return {
        "default_theme_id": themes[0].id if themes else "amber_navy",
        "themes": [t.to_public_dict() for t in themes],
    }


def _resolve_radar_cover_path(raw_path: Optional[str]) -> Optional[Path]:
    """Resolves a caller-supplied cover path strictly inside assets/uploads."""
    if not raw_path:
        return None
    cleaned = raw_path.split("?", 1)[0].strip().lstrip("/")
    if not cleaned:
        return None
    p = Path(cleaned)
    try:
        resolved = p.resolve()
        uploads_root = Path("assets/uploads").resolve()
        resolved.relative_to(uploads_root)
        if resolved.exists() and resolved.is_file():
            return resolved
    except Exception:
        return None
    return None


def _run_render_radar(payload: RenderRadarPayload) -> Dict[str, Any]:
    from core.radar_themes import get_radar_theme, pick_theme_for_image
    from core.photo_engine import load_pil_rgb_bounded

    card = get_card(payload.card_id) if payload.card_id else None
    candidate = get_candidate_by_promoted_card_id(card.id) if card else None
    game_id = payload.game_id or (card.board_game_id if card else None) or (candidate.game_id if candidate else None)
    game = get_board_game(game_id) if game_id else None
    title = (
        (payload.custom_title or "").strip()
        or (candidate.game_name if candidate and candidate.game_name else "")
        or (card.title if card else "")
    )
    if not game and not title:
        raise HTTPException(status_code=400, detail="Podaj game_id, card_id albo custom_title.")
    hook = (payload.graphic_hook or "").strip() or (card.graphic_hook if card and card.graphic_hook else "") or title
    if not hook:
        raise HTTPException(status_code=400, detail="Brak graphic_hook do renderu Radar.")
    category_key = (payload.category or "").strip() or (candidate.source_type if candidate else "") or "community_activity"
    category = RADAR_CATEGORY_LABELS.get(category_key, category_key.upper())

    cover_path = _resolve_radar_cover_path(payload.cover_image_path)
    cover_preview_img = None
    for cp in ([cover_path] if cover_path else []) + ([Path(game.image_local_path)] if (game and game.image_local_path) else []):
        if cp and cp.exists():
            try:
                cover_preview_img = load_pil_rgb_bounded(str(cp))
                break
            except Exception:
                cover_preview_img = None

    requested_theme = (payload.theme_id or "").strip()
    if requested_theme and requested_theme.lower() != "auto":
        resolved_theme = get_radar_theme(requested_theme)
    else:
        resolved_theme = pick_theme_for_image(cover_preview_img)

    resolved_layout = (payload.layout or "").strip().lower() or resolved_theme.default_layout
    if resolved_layout not in ("radar_v3", "centered"):
        resolved_layout = "radar_v3"

    rendered_pil = composer.render_radar(
        hook_text=hook,
        category_label=category,
        game=game,
        game_title=title,
        high_res=payload.high_res,
        theme_id=resolved_theme.id,
        layout=resolved_layout,
        cover_image_path=cover_path,
        cover_image=cover_preview_img,
        publisher_name=payload.publisher_name,
    )
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "-", (card.id if card else game.id if game else "custom"))[:40].strip("-") or "custom"
    out_name = f"radar_{safe_id}_{int(datetime.now(timezone.utc).timestamp())}.png"
    out_path = Path("assets/uploads") / out_name
    rendered_pil.save(out_path, format="PNG")
    return {
        "render_url": f"/assets/uploads/{out_name}",
        "render_path": str(out_path).replace("\\", "/"),
        "category": category,
        "graphic_hook": hook,
        "theme_id": resolved_theme.id,
        "theme_label": resolved_theme.label,
        "layout": resolved_layout,
    }


@app.post("/api/render/radar")
async def api_render_radar(payload: RenderRadarPayload):
    async with _RENDER_SEMAPHORE:
        return await asyncio.to_thread(_run_render_radar, payload)


# ============================================================
# Anti-Slop Copywriting Endpoints
# ============================================================

class ValidateNotesPayload(BaseModel):
    notes: str


@app.post("/api/copy/validate")
def api_copy_validate(payload: ValidateNotesPayload):
    valid, message = copy_engine.validate_notes(payload.notes)
    return {"is_valid": valid, "message": message}


class GenerateHooksPayload(BaseModel):
    notes: str
    game_id: Optional[str] = None
    game_ref: Optional[Dict[str, Any]] = None
    content_angle: Optional[ContentAngle] = None
    versus_game_ref: Optional[Dict[str, Any]] = None
    post_id: Optional[str] = None


def _record_generation_status(
    post_id: Optional[str],
    actor: ActorContext,
    *,
    error: Optional[str],
) -> None:
    """Stores the last copy-generation error on the post (plan 071 attention bar)."""
    if not post_id:
        return
    post = get_post(post_id)
    if not post:
        return
    if actor.role == "agent":
        card = get_card(post.kanban_card_id)
        if (
            not card
            or card.status not in AGENT_ALLOWED_STAGES
            or post.is_approved
            or post.scheduled_for is not None
        ):
            return
    insights = dict(post.insights or {})
    if error:
        insights["last_generation_error"] = str(error)[:300]
        insights["last_generation_error_at"] = utc_now_iso()
    else:
        insights.pop("last_generation_error", None)
        insights.pop("last_generation_error_at", None)
    update_post(post_id, PostUpdate(insights=insights))


def _card_status_for_post(post_id: Optional[str]) -> Optional[str]:
    """Returns the kanban card status for a post, or None if unavailable."""
    if not post_id:
        return None
    post = get_post(post_id)
    if not post or not post.kanban_card_id:
        return None
    card = get_card(post.kanban_card_id)
    return card.status if card else None


@app.post("/api/copy/hooks")
async def api_copy_hooks(
    payload: GenerateHooksPayload,
    actor: ActorContext = Depends(resolve_request_actor),
):
    # Deterministic notes validation runs BEFORE quota consumption: a request
    # rejected without any LLM attempt must not spend a quota slot.
    valid, message = copy_engine.validate_notes(payload.notes)
    if not valid:
        raise HTTPException(status_code=400, detail=message or "Notatki nie przeszły walidacji")
    quota = check_agent_llm_quota(actor)
    reservation = quota.get("reservation")
    game = get_board_game(payload.game_id) if payload.game_id else None
    game_ctx = await _enrich_copy_context(_game_to_context(game) or _ref_to_context(payload.game_ref))
    versus_ctx = await _enrich_copy_context(_ref_to_context(payload.versus_game_ref))
    game_memory = _memory_for_game(game_ctx)
    try:
        result = await llm_copywriter.generate_hooks(
            HookGenerationRequest(
                raw_notes=payload.notes,
                game=game_ctx,
                content_angle=payload.content_angle,
                versus_game=versus_ctx,
                game_memory=game_memory,
                card_status=_card_status_for_post(payload.post_id),
            )
        )
        degraded = bool(getattr(result, "degraded", False))
        generation_error: Optional[str] = None
        if degraded:
            # No provider answered — the template produced the hooks, so the
            # consumed slot is refunded.
            release_agent_llm_quota(actor, reservation)
            generation_error = "LLM niedostępny — hooki z szablonu (quota zwrócona)"
        _record_generation_status(payload.post_id, actor, error=generation_error)
        return {
            "hooks": result.hooks,
            "engine": llm_copywriter.provider_name,
            "slop_score": result.slop_score,
            "flagged_phrases": result.flagged_phrases,
            "diversity_warnings": getattr(result, "diversity_warnings", []),
            "max_hook_similarity": getattr(result, "max_hook_similarity", 0.0),
            "degraded": degraded,
            "generation_error": generation_error,
        }
    except ValueError as e:
        # Reached only after quota consumption (the pre-validation path raised
        # above), so a ValueError here means no provider answered.
        release_agent_llm_quota(actor, reservation)
        _record_generation_status(payload.post_id, actor, error=str(e))
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Copy hooks generation failed")
        release_agent_llm_quota(actor, reservation)
        _record_generation_status(payload.post_id, actor, error=f"Błąd generowania hooków: {e}")
        raise HTTPException(
            status_code=502,
            detail="Generowanie hooków jest chwilowo niedostępne — spróbuj ponownie.",
        )
    except BaseException:
        # Client/proxy disconnect raises asyncio.CancelledError (BaseException),
        # bypassing `except Exception`. Always refund the reserved quota slot.
        release_agent_llm_quota(actor, reservation)
        raise


class ComposePostPayload(BaseModel):
    notes: str
    hook_variant: HookVariant
    game_id: Optional[str] = None
    game_ref: Optional[Dict[str, Any]] = None
    hook_text: Optional[str] = None
    tone: ToneStyle = "authentic_player"
    with_threads: bool = True
    content_angle: Optional[ContentAngle] = None
    versus_game_ref: Optional[Dict[str, Any]] = None
    post_id: Optional[str] = None


@app.post("/api/copy/compose")
async def api_copy_compose(
    payload: ComposePostPayload,
    actor: ActorContext = Depends(resolve_request_actor),
):
    # Deterministic notes validation runs BEFORE quota consumption: a request
    # rejected without any LLM attempt must not spend a quota slot.
    valid, message = copy_engine.validate_notes(payload.notes)
    if not valid:
        raise HTTPException(status_code=400, detail=message or "Notatki nie przeszły walidacji")
    quota = check_agent_llm_quota(actor)
    reservation = quota.get("reservation")
    game = get_board_game(payload.game_id) if payload.game_id else None
    game_ctx = await _enrich_copy_context(_game_to_context(game) or _ref_to_context(payload.game_ref))
    versus_ctx = await _enrich_copy_context(_ref_to_context(payload.versus_game_ref))
    game_memory = _memory_for_game(game_ctx)
    persona_profile = load_persona()
    persona_version = persona_profile.get("persona_version") if persona_profile else None
    if not isinstance(persona_version, int):
        persona_version = None
    pub_tag = None
    pub_name = None
    pub_names = (game.publishers if game else None) or (payload.game_ref or {}).get("publishers") or []
    for p in pub_names:
        tag = resolve_publisher_tag(p, DEFAULT_DB_PATH)
        if tag:
            pub_tag = tag
            pub_name = p
            break

    card_status = _card_status_for_post(payload.post_id)
    try:
        hook_text = (payload.hook_text or "").strip()
        if not hook_text:
            hooks_res = await llm_copywriter.generate_hooks(
                HookGenerationRequest(
                    raw_notes=payload.notes,
                    game=game_ctx,
                    game_memory=game_memory,
                    card_status=card_status,
                )
            )
            hook_text = hooks_res.hooks.get(payload.hook_variant) or next(
                iter(hooks_res.hooks.values()), ""
            )

        result = await llm_copywriter.compose_caption(
            notes=payload.notes,
            chosen_hook=hook_text,
            game=game_ctx,
            publisher_ig_handle=pub_tag,
            tone=payload.tone,
            publisher_name=pub_name,
            content_angle=payload.content_angle,
            versus_game=versus_ctx,
            game_memory=game_memory,
            card_status=card_status,
        )
        # Threads variant rides along in the same LLM call (or deterministic
        # trim of the composed caption) — no second provider round-trip.
        threads_caption = result.threads_text if payload.with_threads else None

        degraded = bool(getattr(result, "degraded", False))
        generation_error: Optional[str] = None
        if degraded:
            # No provider answered — the template produced the caption, so the
            # consumed slot is refunded.
            release_agent_llm_quota(actor, reservation)
            generation_error = "LLM niedostępny — caption z szablonu (quota zwrócona)"
        _record_generation_status(payload.post_id, actor, error=generation_error)

        return {
            "hook_type": payload.hook_variant,
            "hook": result.hook,
            "caption": result.full_caption,
            "threads_caption": threads_caption,
            "hashtags": " ".join(result.hashtags),
            "hashtag_count": str(len(result.hashtags)),
            "engine": llm_copywriter.provider_name,
            "persona_version": persona_version,
            "copy_engine": llm_copywriter.provider_name,
            "publisher_tag": result.publisher_tag,
            "degraded": degraded,
            "generation_error": generation_error,
        }
    except ValueError as e:
        # Reached only after quota consumption (the pre-validation path raised
        # above), so a ValueError here means no provider answered.
        release_agent_llm_quota(actor, reservation)
        _record_generation_status(payload.post_id, actor, error=str(e))
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Copy caption composition failed")
        release_agent_llm_quota(actor, reservation)
        _record_generation_status(payload.post_id, actor, error=f"Błąd składania captiona: {e}")
        raise HTTPException(
            status_code=502,
            detail="Składanie captiona jest chwilowo niedostępne — spróbuj ponownie.",
        )
    except BaseException:
        # Client/proxy disconnect raises asyncio.CancelledError (BaseException),
        # bypassing `except Exception`. Always refund the reserved quota slot.
        release_agent_llm_quota(actor, reservation)
        raise


class SanitizePayload(BaseModel):
    text: str


@app.post("/api/copy/sanitize")
def api_copy_sanitize(payload: SanitizePayload):
    """Re-parses caption text: strips LLM artifacts (em/en dashes, --, smart quotes, markdown)."""
    cleaned, applied = sanitize_llm_artifacts(payload.text)
    return {"cleaned": cleaned, "applied_rules": applied, "changed": cleaned != (payload.text or "")}


@app.get("/api/copy/engine-status")
async def api_copy_engine_status():
    """Reports the active copy engine provider (probes agent health if needed)."""
    # Forced provider always wins — user explicitly pinned it.
    # Fall back to _last_provider (last actual generation), then auto-resolve.
    if llm_copywriter._forced_provider:
        engine = await llm_copywriter._resolve_provider() or "template-fallback"
    elif llm_copywriter._last_provider:
        engine = llm_copywriter._last_provider
    else:
        engine = await llm_copywriter._resolve_provider() or "template-fallback"
    return {
        "engine": engine,
        "forced_provider": llm_copywriter._forced_provider,
        "cloud_provider_configured": llm_copywriter._detect_cloud_provider() is not None,
    }


class SetProviderPayload(BaseModel):
    provider: Optional[str] = None  # None / "" → clear override (auto-detect)


VALID_PROVIDERS = {"botex_cloud", "openrouter", "openai", "anthropic", "ollama"}


@app.put("/api/copy/provider")
async def api_copy_set_provider(
    payload: SetProviderPayload,
    _admin_actor: ActorContext = Depends(require_admin),
):
    """Pins the copywriter to a specific LLM provider for the current server session.
    Pass provider=null / "" to revert to automatic chain resolution."""
    p = (payload.provider or "").strip().lower() or None
    if p and p not in VALID_PROVIDERS:
        raise HTTPException(status_code=422, detail=f"Unknown provider '{p}'. Valid: {sorted(VALID_PROVIDERS)}")
    llm_copywriter._forced_provider = p
    # When pinning: return the chosen provider directly — no re-validation that
    # could silently fall back to a different one. At generation time _resolve_provider
    # will validate liveness and fall through if truly unavailable.
    # When clearing (auto): resolve to show which provider would be selected now.
    if p:
        engine = p
    else:
        engine = await llm_copywriter._resolve_provider() or "template-fallback"
    return {"forced_provider": p, "engine": engine}


class MockupPreviewPayload(BaseModel):
    caption: str
    game_id: Optional[str] = None
    image_path: Optional[str] = None


@app.post("/api/copy/render-mockup")
def api_render_copy_mockup(payload: MockupPreviewPayload):
    game = get_board_game(payload.game_id) if payload.game_id else None
    feed_pil = None
    if payload.image_path:
        safe_image_path = _safe_media_path_or_400(payload.image_path)
        norm_img = os.path.normpath(str(safe_image_path))
        if norm_img.startswith(os.path.normpath(os.getcwd()) + os.sep) and os.path.isfile(norm_img):
            try:
                feed_pil = load_pil_rgb_bounded(norm_img)
            except Exception:
                pass
    if feed_pil is None and game and game.image_local_path and Path(game.image_local_path).exists():
        try:
            feed_pil = load_pil_rgb_bounded(game.image_local_path)
        except Exception:
            pass

    mockup_img = composer.render_instagram_mockup(
        feed_image=feed_pil,
        caption=payload.caption,
        username="botan_gra_sam",
        game_title=game.name if game else None,
    )

    out_dir = Path("assets/uploads")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_filename = f"ig_mockup_{uuid4().hex[:8]}.png"
    out_path = out_dir / out_filename
    mockup_img.save(out_path, format="PNG")

    return {
        "mockup_url": f"/assets/uploads/{out_filename}",
        "mockup_path": str(out_path).replace("\\", "/"),
    }


# ============================================================
# Export Endpoints
# ============================================================

class ExportPostPayload(BaseModel):
    post_id: str
    feed_image_path: Optional[str] = None
    story_image_path: Optional[str] = None


@app.post("/api/export/post")
def api_export_post(
    payload: ExportPostPayload,
    _admin_actor: ActorContext = Depends(require_admin),
):
    post = get_post(payload.post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")

    card = get_card(post.kanban_card_id)
    game = get_board_game(card.board_game_id) if (card and card.board_game_id) else None

    # Load images if provided
    feed_pil = None
    if payload.feed_image_path:
        safe_feed_path = _safe_media_path_or_400(payload.feed_image_path)
        norm_feed = os.path.normpath(str(safe_feed_path))
        if norm_feed.startswith(os.path.normpath(os.getcwd()) + os.sep) and os.path.isfile(norm_feed):
            try:
                feed_pil = load_pil_rgb_bounded(norm_feed)
            except Exception:
                pass
    elif post.thumbnail_url:
        local_p = Path(post.thumbnail_url.lstrip("/"))
        if local_p.exists():
            try:
                feed_pil = load_pil_rgb_bounded(local_p)
            except Exception:
                pass
    if not feed_pil and post.media_paths:
        for mp in post.media_paths:
            p = Path(mp.lstrip("/")) if mp.startswith("/") else Path(mp)
            if p.exists():
                try:
                    feed_pil = load_pil_rgb_bounded(p)
                    break
                except Exception:
                    pass

    story_pil = None
    if payload.story_image_path:
        safe_story_path = _safe_media_path_or_400(payload.story_image_path)
        norm_story = os.path.normpath(str(safe_story_path))
        if norm_story.startswith(os.path.normpath(os.getcwd()) + os.sep) and os.path.isfile(norm_story):
            try:
                story_pil = load_pil_rgb_bounded(norm_story)
            except Exception:
                pass

    # Derive a story 9:16 candidate from the feed render when no explicit
    # story image was provided: center-crop to 9:16, downscale to 1080x1920
    # only when larger (never upscale).
    story_derived_from_feed = False
    if story_pil is None and feed_pil is not None:
        try:
            fw, fh = feed_pil.size
            if fw > 0 and fh > 0:
                target_aspect = 9 / 16
                src_aspect = fw / fh
                if src_aspect > target_aspect:
                    crop_w = int(fh * target_aspect)
                    crop_h = fh
                else:
                    crop_w = fw
                    crop_h = int(fw / target_aspect)
                left = (fw - crop_w) // 2
                top = (fh - crop_h) // 2
                derived = feed_pil.crop((left, top, left + crop_w, top + crop_h))
                if derived.width > 1080 or derived.height > 1920:
                    derived = derived.resize((1080, 1920), Image.LANCZOS)
                story_pil = derived
                story_derived_from_feed = True
        except Exception:
            story_pil = None
            story_derived_from_feed = False

    export_res = export_pipeline.export_post_package(
        post=post,
        game=game,
        feed_image=feed_pil,
        story_image=story_pil,
        story_derived_from_feed=story_derived_from_feed,
    )

    # Mark card as scheduled if desired
    if card:
        move_card(card.id, "scheduled", 0)

    return export_res


@app.get("/api/export/list")
def api_export_list():
    exports_dir = export_pipeline.exports_base_dir
    if not exports_dir.exists():
        return {"packages": []}

    packages = []
    for d in sorted(exports_dir.iterdir(), reverse=True):
        if d.is_dir():
            caption_file = d / "caption.txt"
            meta_file = d / "metadata.json"
            feed_file = d / "render_4k_feed_4x5.png"
            story_file = d / "render_story_9x16.png"
            mockup_file = d / "instagram_mockup_preview.png"

            meta = {}
            if meta_file.exists():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except Exception:
                    pass

            caption = caption_file.read_text(encoding="utf-8") if caption_file.exists() else ""

            packages.append({
                "folder_name": d.name,
                "folder_path": str(d).replace("\\", "/"),
                "caption": caption,
                "metadata": meta,
                "feed_url": f"/exports/{d.name}/render_4k_feed_4x5.png" if feed_file.exists() else None,
                "story_url": f"/exports/{d.name}/render_story_9x16.png" if story_file.exists() else None,
                "mockup_url": f"/exports/{d.name}/instagram_mockup_preview.png" if mockup_file.exists() else None,
            })

    return {"packages": packages}


# ============================================================
# Static Files & Frontend Routing
# ============================================================

app.mount("/assets", StaticFiles(directory="assets"), name="assets")
app.mount("/exports", StaticFiles(directory=EXPORTS_DIR), name="exports")
app.mount("/static", StaticFiles(directory="frontend"), name="static")


@app.api_route("/", methods=["GET", "HEAD"])
def serve_index():
    index_path = Path("frontend/index.html")
    if index_path.exists():
        return FileResponse(
            index_path,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
    return {"message": "Frontend index.html under construction"}

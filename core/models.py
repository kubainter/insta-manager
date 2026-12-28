from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional
from uuid import uuid4
from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger(__name__)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


KanbanStatus = Literal["ideas", "preparing", "studio", "approved", "scheduled", "published", "archived"]
PlatformType = Literal["instagram", "tiktok", "both"]
PublishTarget = Literal["instagram", "facebook", "threads"]
HookVariant = Literal["situational", "dilemma", "mechanic", "community"]
PublishStatus = Literal["processing", "published", "failed", "reconcile_pending"]
MediaFormat = Literal["own_photo", "template_radar", "threads_only"]
CandidateStatus = Literal["new", "triaged", "promoted", "rejected", "deferred", "expired", "needs_evidence"]
CandidateSourceType = Literal[
    "forum_drama",
    "forum_discussion",
    "solo_community",
    "crowdfunding",
    "fan_scenario",
    "publisher_news",
    "bgg_hotness",
    "shelf_activity",
    "community_activity",
]
RelationToShelf = Literal["owned", "adjacent", "external"]
TimeSensitivity = Literal["urgent_48h", "timely_7d", "evergreen"]
MediaAvailability = Literal["own_photos_available", "needs_capture", "cover_only", "external_only"]
RejectionReason = Literal[
    "no_media",
    "too_thin_evidence",
    "off_brand",
    "stale",
    "duplicate",
    "cooldown",
    "no_personal_angle",
]
RecommendedFormat = Literal["reels", "carousel", "photo", "threads"]

# Editorial angle of a card — set manually or suggested by the radar
# (publisher_news/community_activity -> NEWS_REACTION, crowdfunding_alert ->
# CROWDFUNDING_PICK). VERSUS uses angle_ref='bgg:<id>' for the opponent game;
# CROWDFUNDING_PICK uses 'gf:<slug>' for the campaign.
ContentAngle = Literal[
    "UNBOXING",
    "MID_CAMPAIGN",
    "CRITICAL_PERSPECTIVE",
    "VERSUS",
    "NEWS_REACTION",
    "CROWDFUNDING_PICK",
]

_ANGLE_REF_RE = re.compile(r"^(bgg:\d+|gf:[A-Za-z0-9_-]+|ks:[A-Za-z0-9_-]+)$")


def validate_angle_ref(v: Optional[str]) -> Optional[str]:
    if v is not None and not _ANGLE_REF_RE.match(v):
        raise ValueError("angle_ref must be 'bgg:<id>', 'gf:<slug>', or 'ks:<slug>'")
    return v

# Instagram Graph API hard limit for captions.
IG_CAPTION_MAX_CHARS = 2200
# Profile style limit — the copy contract enforces <=5 generated hashtags;
# user-edited captions are held to the same bar.
IG_HASHTAG_MAX = 5

_HASHTAG_RE = re.compile(r"(?<!\w)#\w+")


def validate_publishable(post: Optional["Post"]) -> List[str]:
    """
    Pre-flight checklist for scheduling/publishing. Returns a list of
    human-readable issues (empty = post is publishable).
    """
    if post is None:
        return ["Brak powiązanego posta."]

    issues: List[str] = []
    if not post.is_approved:
        issues.append("Post nie jest zatwierdzony (wymagany approval human-in-the-loop).")

    targets = set(post.publish_targets or ["instagram"])
    threads_only = bool(targets) and targets == {"threads"}
    caption = (post.caption or post.generated_caption or "").strip()
    if threads_only:
        caption = (post.threads_caption or caption).strip()
    if not caption:
        issues.append("Brak treści podpisu — wygeneruj lub wpisz caption.")
    elif len(caption) > IG_CAPTION_MAX_CHARS:
        issues.append(f"Podpis przekracza limit {IG_CAPTION_MAX_CHARS} znaków Instagrama (ma {len(caption)}).")
    if threads_only and len(caption) > 500:
        issues.append(f"Tekst Threads przekracza limit 500 znaków (ma {len(caption)}).")

    tag_count = len(_HASHTAG_RE.findall(caption))
    if tag_count > IG_HASHTAG_MAX:
        issues.append(f"Za dużo hashtagów ({tag_count}) — limit stylu profilu to {IG_HASHTAG_MAX}.")

    if not threads_only and not any(p for p in (post.media_paths or []) if p) and not (post.thumbnail_url or "").strip():
        issues.append("Brak mediów do publikacji (zdjęcie/render/wideo).")

    return issues


class KanbanCard(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    title: str
    status: KanbanStatus = "ideas"
    column_order: int = 0
    board_game_id: Optional[str] = None
    # JSON snapshot of a BGG game NOT on the shelf ({id, name, mechanics, ...}).
    # Used when the post is about a game outside the collection (in transit,
    # retail-only, etc.) — keeps board_games clean of non-owned items.
    game_ref: Optional[str] = None
    content_angle: Optional[ContentAngle] = None
    angle_ref: Optional[str] = None
    media_format: Optional[MediaFormat] = None
    recommended_format: Optional[RecommendedFormat] = None
    graphic_hook: Optional[str] = Field(default=None, max_length=220)
    scheduled_for: Optional[str] = None
    postpone_count: int = 0
    # Plan 070: rejected cards are stored as status='archived' with a reason
    # so the pipeline keeps a trace instead of a hard delete.
    rejection_reason: Optional[str] = None
    rejection_note: Optional[str] = None
    rejected_at: Optional[str] = None
    rejected_by: Optional[str] = None
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)

    @field_validator("angle_ref")
    @classmethod
    def _check_angle_ref(cls, v: Optional[str]) -> Optional[str]:
        return validate_angle_ref(v)


class KanbanCardCreate(BaseModel):
    title: str
    status: KanbanStatus = "ideas"
    board_game_id: Optional[str] = None
    content_angle: Optional[ContentAngle] = None
    angle_ref: Optional[str] = None
    media_format: Optional[MediaFormat] = None
    recommended_format: Optional[RecommendedFormat] = None
    graphic_hook: Optional[str] = Field(default=None, max_length=220)
    scheduled_for: Optional[str] = None
    draft_notes: Optional[str] = None
    is_test: bool = False

    @field_validator("angle_ref")
    @classmethod
    def _check_angle_ref(cls, v: Optional[str]) -> Optional[str]:
        return validate_angle_ref(v)

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Card title cannot be empty or whitespace only")
        return v.strip()


class KanbanCardUpdate(BaseModel):
    title: Optional[str] = None
    status: Optional[KanbanStatus] = None
    column_order: Optional[int] = None
    board_game_id: Optional[str] = None
    game_ref: Optional[str] = None
    content_angle: Optional[ContentAngle] = None
    angle_ref: Optional[str] = None
    media_format: Optional[MediaFormat] = None
    recommended_format: Optional[RecommendedFormat] = None
    graphic_hook: Optional[str] = Field(default=None, max_length=220)
    scheduled_for: Optional[str] = None
    postpone_count: Optional[int] = None
    draft_notes: Optional[str] = None

    @field_validator("angle_ref")
    @classmethod
    def _check_angle_ref(cls, v: Optional[str]) -> Optional[str]:
        return validate_angle_ref(v)

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not v.strip():
            raise ValueError("Card title cannot be empty or whitespace only")
        return v.strip() if v is not None else None


class RejectCardPayload(BaseModel):
    reason: RejectionReason
    note: Optional[str] = Field(default=None, max_length=500)


class DuplicateCardPayload(BaseModel):
    # "draft" keeps the legacy plain-draft clone; "radar" clones the card as a
    # template_radar/photo draft (Plan 072).
    mode: Literal["draft", "radar"] = "draft"


class Post(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    kanban_card_id: str
    platform: PlatformType = "instagram"  # legacy compatibility
    publish_targets: List[PublishTarget] = Field(default_factory=lambda: ["instagram"])
    caption: Optional[str] = None
    draft_notes: Optional[str] = None
    generated_caption: Optional[str] = None
    generated_caption_snapshot: Optional[str] = None
    threads_caption: Optional[str] = None
    first_comment: Optional[str] = None
    hook_type: Optional[str] = None
    persona_version: Optional[int] = None
    copy_engine: Optional[str] = None
    media_paths: List[str] = Field(default_factory=list)
    thumbnail_url: Optional[str] = None
    is_approved: bool = False
    published_at: Optional[str] = None
    bgg_hotness_rank: Optional[int] = None
    external_id: Optional[str] = None
    permalink: Optional[str] = None
    insights: Dict[str, Any] = Field(default_factory=dict)
    scheduled_for: Optional[str] = None
    publish_error: Optional[str] = None
    publish_status: Optional[PublishStatus] = None
    publish_attempts: int = 0
    last_container_id: Optional[str] = None
    is_test: bool = False
    handoff_state: Optional[Literal["ready_for_review", "blocked_needs_decision", "propose_discard"]] = None
    operator_note: Optional[str] = Field(default=None, max_length=1000)
    operator_note_author: Optional[str] = None
    operator_note_at: Optional[str] = None
    caption_version: int = 0
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)

    @field_validator("publish_targets", mode="before")
    @classmethod
    def parse_publish_targets(cls, v: Any) -> List[PublishTarget]:
        if v is None or v == "":
            return ["instagram"]
        if isinstance(v, str):
            try:
                parsed = json.loads(v)
            except Exception:
                parsed = [v]
        else:
            parsed = v
        if isinstance(parsed, str):
            parsed = [parsed]
        allowed = {"instagram", "facebook", "threads"}
        return [item for item in parsed if item in allowed] or ["instagram"]

    @field_validator("media_paths", mode="before")
    @classmethod
    def parse_media_paths(cls, v: Any) -> List[str]:
        if isinstance(v, str):
            try:
                parsed = json.loads(v)
                return parsed if isinstance(parsed, list) else [v]
            except Exception:
                return [v] if v else []
        return v or []

    @field_validator("insights", mode="before")
    @classmethod
    def parse_insights(cls, v: Any) -> Dict[str, Any]:
        if isinstance(v, str):
            try:
                parsed = json.loads(v)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}
        return v or {}


class PostCreate(BaseModel):
    kanban_card_id: str
    platform: PlatformType = "instagram"
    publish_targets: List[PublishTarget] = Field(default_factory=lambda: ["instagram"])
    caption: Optional[str] = None
    draft_notes: Optional[str] = None
    generated_caption: Optional[str] = None
    hook_type: Optional[str] = None
    media_paths: List[str] = Field(default_factory=list, max_length=10)
    thumbnail_url: Optional[str] = None
    is_approved: bool = False
    bgg_hotness_rank: Optional[int] = None
    is_test: bool = False


class PostUpdate(BaseModel):
    platform: Optional[PlatformType] = None
    publish_targets: Optional[List[PublishTarget]] = None
    caption: Optional[str] = None
    draft_notes: Optional[str] = None
    generated_caption: Optional[str] = None
    generated_caption_snapshot: Optional[str] = None
    threads_caption: Optional[str] = None
    first_comment: Optional[str] = None
    hook_type: Optional[str] = None
    persona_version: Optional[int] = None
    copy_engine: Optional[str] = None
    media_paths: Optional[List[str]] = Field(default=None, max_length=10)
    thumbnail_url: Optional[str] = None
    is_approved: Optional[bool] = None
    published_at: Optional[str] = None
    bgg_hotness_rank: Optional[int] = None
    external_id: Optional[str] = None
    permalink: Optional[str] = None
    insights: Optional[Dict[str, Any]] = None
    scheduled_for: Optional[str] = None
    publish_error: Optional[str] = None
    publish_status: Optional[PublishStatus] = None
    publish_attempts: int = 0
    last_container_id: Optional[str] = None
    is_test: Optional[bool] = None
    handoff_state: Optional[Literal["ready_for_review", "blocked_needs_decision", "propose_discard"]] = None
    operator_note: Optional[str] = Field(default=None, max_length=1000)
    operator_note_author: Optional[str] = None
    operator_note_at: Optional[str] = None
    base_caption_version: Optional[int] = None
    base_media_paths: Optional[List[str]] = None


class EvidenceItem(BaseModel):
    text: str = Field(min_length=1, max_length=1200)
    url: Optional[str] = Field(default=None, max_length=1000)
    source_label: Optional[str] = Field(default=None, max_length=160)


class ContentCandidate(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    source_type: CandidateSourceType
    source_ref: str = Field(min_length=1, max_length=1000)
    source_url: Optional[str] = Field(default=None, max_length=1000)
    title: str = Field(min_length=1, max_length=300)
    evidence_items: List[EvidenceItem] = Field(default_factory=list)
    game_id: Optional[str] = None
    game_name: Optional[str] = None
    relation_to_shelf: RelationToShelf = "external"
    suggested_angle: Optional[ContentAngle] = None
    urgency: Literal["high", "medium", "low"] = "medium"
    confidence_score: float = Field(default=0.5, ge=0.0, le=1.0)
    novelty: float = Field(default=0.5, ge=0.0, le=1.0)
    editorial_priority: int = 0
    time_sensitivity: TimeSensitivity = "timely_7d"
    media_availability: Optional[MediaAvailability] = None
    media_format: Optional[MediaFormat] = None
    source_format_hint: Optional[RecommendedFormat] = None
    shelf_context: Dict[str, Any] = Field(default_factory=dict)
    dedupe_key: str = Field(min_length=1, max_length=128)
    cluster_id: Optional[str] = None
    status: CandidateStatus = "new"
    source_published_at: Optional[str] = None
    last_verified_at: Optional[str] = None
    expires_at: Optional[str] = None
    defer_until: Optional[str] = None
    evidence_request: Optional[str] = Field(default=None, max_length=1000)
    evidence_owner: Optional[Literal["system", "operator", "agent"]] = None
    evidence_due_at: Optional[str] = None
    rejection_reason: Optional[RejectionReason] = None
    decision_note: Optional[str] = Field(default=None, max_length=1000)
    decided_by: Optional[str] = None
    decided_at: Optional[str] = None
    promoted_card_id: Optional[str] = None
    merged_into_candidate_id: Optional[str] = None
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Candidate title cannot be empty or whitespace only")
        return v.strip()

    @field_validator("evidence_items", mode="before")
    @classmethod
    def parse_evidence_items(cls, v: Any) -> List[EvidenceItem]:
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except (TypeError, ValueError):
                logger.warning("Discarding malformed evidence_items JSON", exc_info=True)
                return []
        if not isinstance(v, list):
            return []
        parsed: List[EvidenceItem] = []
        for item in v:
            if isinstance(item, EvidenceItem):
                parsed.append(item)
            elif isinstance(item, str) and item.strip():
                parsed.append(EvidenceItem(text=item.strip()))
            elif isinstance(item, dict):
                parsed.append(EvidenceItem(**item))
            else:
                logger.warning("Skipping invalid evidence item: %r", item)
        return parsed

    @field_validator("shelf_context", mode="before")
    @classmethod
    def parse_shelf_context(cls, v: Any) -> Dict[str, Any]:
        if isinstance(v, str):
            try:
                parsed = json.loads(v)
                return parsed if isinstance(parsed, dict) else {}
            except (TypeError, ValueError):
                logger.warning("Discarding malformed shelf_context JSON", exc_info=True)
                return {}
        return v if isinstance(v, dict) else {}


class CandidateDecision(BaseModel):
    action: Literal["promote", "promote_as_threads_only", "reject", "defer", "needs_evidence", "merge"]
    content_angle: Optional[ContentAngle] = None
    recommended_format: Optional[RecommendedFormat] = None
    media_format: Optional[MediaFormat] = None
    graphic_hook: Optional[str] = Field(default=None, max_length=220)
    decision_note: Optional[str] = Field(default=None, max_length=1000)
    rejection_reason: Optional[RejectionReason] = None
    defer_until: Optional[str] = None
    evidence_request: Optional[str] = Field(default=None, max_length=1000)
    evidence_owner: Optional[Literal["system", "operator", "agent"]] = None
    evidence_due_at: Optional[str] = None
    target_candidate_id: Optional[str] = None


class BatchCandidateDecision(CandidateDecision):
    action: Literal["reject", "defer", "needs_evidence"]


class PostAuditEvent(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    post_id: str
    card_id: Optional[str] = None
    actor_role: Literal["admin", "agent", "system"]
    action: str
    changed_fields: List[str] = Field(default_factory=list)
    before_state: Dict[str, Any] = Field(default_factory=dict)
    after_state: Dict[str, Any] = Field(default_factory=dict)
    client_ip: Optional[str] = None
    created_at: str = Field(default_factory=utc_now_iso)


class PersonaVersion(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    version_no: int
    status: Literal["candidate", "active", "superseded", "rejected"]
    profile: Dict[str, Any] = Field(default_factory=dict)
    sha256: str
    parent_version_no: Optional[int] = None
    source_type: Literal["import", "refresh", "suggestion", "manual", "rollback"]
    created_by: Literal["admin", "agent", "system"] = "system"
    note: Optional[str] = None
    created_at: str = Field(default_factory=utc_now_iso)
    activated_at: Optional[str] = None


class PersonaBrief(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    persona_version_no: int
    status: Literal["draft", "approved", "superseded"]
    brief: Dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)
    approved_at: Optional[str] = None


class PersonaSuggestion(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    base_version_no: int
    patch: Dict[str, Any] = Field(default_factory=dict)
    rationale: str = ""
    evidence: List[Dict[str, Any]] = Field(default_factory=list)
    flags: List[str] = Field(default_factory=list)
    payload_hash: str = ""
    status: Literal["pending", "accepted", "rejected", "conflicted"] = "pending"
    created_by: Literal["agent", "admin"] = "agent"
    created_at: str = Field(default_factory=utc_now_iso)
    reviewed_at: Optional[str] = None
    review_note: Optional[str] = None
    resolution_version_no: Optional[int] = None


class SecurityAuditEvent(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    actor_role: Literal["admin", "agent", "system"]
    auth_method: Optional[str] = None
    action: str
    object_type: Optional[str] = None
    object_ref: Optional[str] = None
    client_ip: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)


class PostComment(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    post_id: str
    media_id: str
    comment_id: str
    username: Optional[str] = None
    text: Optional[str] = None
    timestamp: Optional[str] = None
    is_read: bool = False
    replied: bool = False
    reply_comment_id: Optional[str] = None
    created_at: str = Field(default_factory=utc_now_iso)


class PostMetricsSnapshot(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    post_id: str
    captured_at: str = Field(default_factory=utc_now_iso)
    like_count: int = 0
    comments_count: int = 0
    saved_count: Optional[int] = None
    shares_count: Optional[int] = None
    reach: Optional[int] = None
    impressions: Optional[int] = None


class BoardGame(BaseModel):
    id: str
    name: str
    year_published: Optional[int] = None
    image_url: Optional[str] = None
    image_local_path: Optional[str] = None
    thumbnail_url: Optional[str] = None
    min_players: Optional[int] = None
    max_players: Optional[int] = None
    playing_time: Optional[int] = None
    rating_avg: Optional[float] = None
    user_rating: Optional[float] = None
    rating_std: Optional[float] = None
    weight: Optional[float] = None
    users_rated: Optional[int] = None
    categories: List[str] = Field(default_factory=list)
    mechanics: List[str] = Field(default_factory=list)
    publishers: List[str] = Field(default_factory=list)
    description: Optional[str] = None
    # True for BGG expansions (subtype=boardgameexpansion) — radar skips them,
    # a "retrospektywa solo" brief makes no sense for a stretch-goals box.
    is_expansion: bool = False
    # Authoritative BGG subtype when known ('boardgame', 'boardgameexpansion',
    # 'boardgameaccessory'). Once set, CSV re-syncs must not overwrite
    # is_expansion with the name heuristic.
    bgg_subtype: Optional[str] = None
    last_posted_at: Optional[str] = None
    cached_at: str = Field(default_factory=utc_now_iso)

    @field_validator("categories", "mechanics", "publishers", mode="before")
    @classmethod
    def parse_json_lists(cls, v: Any) -> List[str]:
        if isinstance(v, str):
            try:
                parsed = json.loads(v)
                return parsed if isinstance(parsed, list) else [v]
            except Exception:
                return [s.strip() for s in v.split(",") if s.strip()] if v else []
        return v or []


class PublisherMap(BaseModel):
    id: Optional[int] = None
    bgg_publisher_name: str
    ig_handle: str
    is_verified: bool = False
    notes: Optional[str] = None
    threads_handle: Optional[str] = None
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class PublisherMapCreate(BaseModel):
    bgg_publisher_name: str
    ig_handle: str
    is_verified: bool = False
    notes: Optional[str] = None
    threads_handle: Optional[str] = None


class PublisherMapUpdate(BaseModel):
    bgg_publisher_name: Optional[str] = None
    ig_handle: Optional[str] = None
    is_verified: Optional[bool] = None
    notes: Optional[str] = None
    threads_handle: Optional[str] = None


SignatureKind = Literal["caption", "first_comment", "threads"]


class Signature(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    name: str
    content: str
    kind: SignatureKind = "caption"
    is_default: bool = False
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class SignatureCreate(BaseModel):
    name: str
    content: str
    kind: SignatureKind = "caption"
    is_default: bool = False


class SignatureUpdate(BaseModel):
    name: Optional[str] = None
    content: Optional[str] = None
    kind: Optional[SignatureKind] = None
    is_default: Optional[bool] = None

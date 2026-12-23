"""
Plan 030 — minimized operator-approved agent persona brief:
projection guarantees, audited/quota'd agent reads, admin-only management.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import main
from core.db import (
    approve_persona_brief,
    create_persona_brief,
    create_persona_version,
    db_session,
    get_persona_brief,
    list_security_audit_events,
)
from services.auth import reset_agent_quotas, set_agent_access_enabled
from services.persona_brief import build_brief_projection, validate_brief

OP_TOKEN = "op_" + "a" * 36
AG_TOKEN = "ag_" + "b" * 36
LOCAL_HEADERS = {"X-Insta-Manager-Client": "local-ui"}

# Production-shape persona profile fixture with every sensitive key populated.
_FULL_PROFILE = {
    "style_summary": "Pisze krótko, z suchym humorem i konkretem.",
    "tone_traits": ["suchy humor", "konkret", "ironia"],
    "emoji_usage": "Rzadko, maksymalnie jedno emoji na post.",
    "sentence_style": "Krótkie zdania, bez dygresji.",
    "signature_phrases": ["no i git gra", "stół nie kłamie", "meepleowość"],
    "do": ["zaczynaj od konkretnej sytuacji", "kończ pytaniem"],
    "dont": ["nie używaj superlatywów", "bez ścian hashtagów"],
    "posts_analyzed": 42,
    "captions_analyzed": 42,
    "avg_caption_length": 650,
    "emoji_post_ratio": 0.31,
    "question_post_ratio": 0.55,
    "top_hashtags": ["#planszowki", "#boardgames", "#solo"],
    "engagement": {"total_likes": 1234, "total_comments": 56},
    "generated_at": "2026-12-17T10:00:00+00:00",
    "analysis_engine": "openrouter/test-model",
    "sources": {"media": "ig", "extra": "x"},
    "phrases_verified_in_corpus": True,
    "validation_flags": ["tone_traits:url"],
}


@pytest.fixture(autouse=True)
def _clean_state():
    """persona/brief/audit rows live in the shared throwaway test DB."""
    reset_agent_quotas()
    with db_session() as conn:
        conn.execute("DELETE FROM persona_briefs")
        conn.execute("DELETE FROM persona_versions")
        conn.execute("DELETE FROM security_audit_log")
    yield
    with db_session() as conn:
        conn.execute("DELETE FROM persona_briefs")
        conn.execute("DELETE FROM persona_versions")
        conn.execute("DELETE FROM security_audit_log")
    reset_agent_quotas()


@pytest.fixture
def public_mode(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "public")
    monkeypatch.setenv("OPERATOR_API_TOKEN", OP_TOKEN)
    monkeypatch.setenv("AGENT_API_TOKEN", AG_TOKEN)
    set_agent_access_enabled(True)
    yield
    set_agent_access_enabled(True)


def _agent_client():
    return TestClient(main.app, headers={"Authorization": f"Bearer {AG_TOKEN}"})


def _admin_client():
    admin = TestClient(main.app, base_url="https://testserver", headers=LOCAL_HEADERS)
    res = admin.post("/api/auth/login", json={"username": "operator", "password": OP_TOKEN})
    assert res.status_code == 200
    return admin


def _seed_active_with_approved_brief(profile=None, brief_extra=None):
    """Seeds active persona version + approved brief built by the projection."""
    version = create_persona_version(
        profile or dict(_FULL_PROFILE), source_type="import", status="active"
    )
    projection = build_brief_projection(version.profile)
    if brief_extra:
        projection.update(brief_extra)
    draft = create_persona_brief(version.version_no, projection)
    approved = approve_persona_brief(draft.id)
    return version, approved


# ---------- 1. projection never contains forbidden keys ----------


def test_projection_never_contains_forbidden_keys():
    brief = build_brief_projection(dict(_FULL_PROFILE))
    serialized = json.dumps(brief, ensure_ascii=False)

    # exact signature phrase content must not appear anywhere
    for phrase in _FULL_PROFILE["signature_phrases"]:
        assert phrase not in serialized
    # forbidden metadata keys absent
    for key in (
        "signature_phrases", "sources", "analysis_engine", "engagement",
        "generated_at", "phrases_verified_in_corpus", "validation_flags",
    ):
        assert key not in brief
    # raw stats absent as keys, exact avg number absent as value
    for key in ("posts_analyzed", "captions_analyzed", "avg_caption_length", "top_hashtags"):
        assert key not in brief
    assert "650" not in serialized
    # bucket present inside post_structure instead
    structure = brief.get("post_structure") or []
    assert any("medium" in s for s in structure)
    # actual hashtag strings never copied
    for tag in _FULL_PROFILE["top_hashtags"]:
        assert tag not in serialized
    # operational keys present
    assert brief["tone_traits"] == _FULL_PROFILE["tone_traits"]
    assert brief["sentence_style"] == _FULL_PROFILE["sentence_style"]
    assert brief["emoji_policy"] == _FULL_PROFILE["emoji_usage"]
    assert brief["must"] == _FULL_PROFILE["do"]
    assert brief["must_not"] == _FULL_PROFILE["dont"]
    assert brief["slop_deviations"]


# ---------- 2. agent read happy path ----------


def test_agent_read_happy_path(public_mode):
    _seed_active_with_approved_brief()

    res = _agent_client().get("/api/persona/agent-brief")

    assert res.status_code == 200
    body = res.json()
    assert body["exists"] is True
    assert body["brief_version"]
    assert body["persona_version_no"] == 1
    assert body["stale"] is False
    assert body["tone_traits"] == _FULL_PROFILE["tone_traits"]
    assert "slop_deviations" in body
    assert "hashtag_policy" in body
    # internal keys stripped
    assert not any(k.startswith("_") for k in body)


# ---------- 3. agent read audited ----------


def test_agent_read_audited(public_mode):
    _version, approved = _seed_active_with_approved_brief()

    res = _agent_client().get("/api/persona/agent-brief")
    assert res.status_code == 200

    events = list_security_audit_events(action="persona_brief_read")
    assert len(events) == 1
    event = events[0]
    assert event.actor_role == "agent"
    assert event.auth_method == "bearer"
    assert event.object_type == "persona_brief"
    assert event.object_ref == str(approved.id)
    assert event.client_ip
    # no brief content in audit metadata
    metadata_serialized = json.dumps(event.metadata, ensure_ascii=False)
    assert event.metadata["persona_version_no"] == 1
    assert event.metadata["stale"] is False
    for phrase in _FULL_PROFILE["signature_phrases"]:
        assert phrase not in metadata_serialized
    for trait in _FULL_PROFILE["tone_traits"]:
        assert trait not in metadata_serialized


# ---------- 4. rate limiting ----------


def test_agent_read_rate_limited(public_mode, monkeypatch):
    monkeypatch.setenv("AGENT_PERSONA_READ_HOURLY_LIMIT", "2")
    reset_agent_quotas()
    _seed_active_with_approved_brief()

    agent = _agent_client()
    assert agent.get("/api/persona/agent-brief").status_code == 200
    assert agent.get("/api/persona/agent-brief").status_code == 200
    res = agent.get("/api/persona/agent-brief")
    assert res.status_code == 429

    # admin reads are not quota-limited
    admin = _admin_client()
    assert admin.get("/api/persona/agent-brief").status_code == 200


# ---------- 5. unauthenticated + kill switch ----------


def test_unauthenticated_and_kill_switch(public_mode):
    _seed_active_with_approved_brief()

    anon = TestClient(main.app)
    assert anon.get("/api/persona/agent-brief").status_code == 401

    agent = _agent_client()
    try:
        set_agent_access_enabled(False)
        assert agent.get("/api/persona/agent-brief").status_code == 401
    finally:
        set_agent_access_enabled(True)
    assert agent.get("/api/persona/agent-brief").status_code == 200


# ---------- 6. fallback states ----------


def test_no_approved_brief_fallback_states(public_mode):
    agent = _agent_client()

    # no briefs at all -> exists:false (+ additive discoverability hint)
    res = agent.get("/api/persona/agent-brief")
    assert res.status_code == 200
    body = res.json()
    assert body["exists"] is False
    assert body["hint"] == main.AGENT_BRIEF_MISSING_HINT
    assert set(body) == {"exists", "hint"}

    # approved brief only for an older version -> stale:true
    v1 = create_persona_version(dict(_FULL_PROFILE), source_type="import", status="active")
    projection = build_brief_projection(v1.profile)
    draft = create_persona_brief(v1.version_no, projection)
    approve_persona_brief(draft.id)
    # a newer version becomes active with no approved brief
    v2 = create_persona_version(
        {**_FULL_PROFILE, "style_summary": "v2"}, source_type="refresh", status="active"
    )
    assert v2.version_no == 2

    res = agent.get("/api/persona/agent-brief")
    assert res.status_code == 200
    body = res.json()
    assert body["exists"] is True
    assert body["stale"] is True
    assert body["persona_version_no"] == 1

    # approved brief for the ACTIVE version -> stale:false
    projection2 = build_brief_projection(v2.profile)
    draft2 = create_persona_brief(v2.version_no, projection2)
    approve_persona_brief(draft2.id)
    res = agent.get("/api/persona/agent-brief")
    assert res.json()["stale"] is False
    assert res.json()["persona_version_no"] == 2


# ---------- 7. approve with operator edits ----------


def test_approve_with_operator_edits(public_mode):
    version = create_persona_version(dict(_FULL_PROFILE), source_type="import", status="active")
    projection = build_brief_projection(version.profile)
    draft = create_persona_brief(version.version_no, projection)

    # pre-approve one brief, then approve the edited draft -> first superseded
    first = approve_persona_brief(draft.id)
    draft2 = create_persona_brief(version.version_no, projection)

    admin = _admin_client()
    edited = dict(projection)
    edited["must"] = ["operatorowa edycja zasady"]
    res = admin.post(f"/api/persona/briefs/{draft2.id}/approve", json={"brief": edited})
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "approved"
    assert body["brief"]["must"] == ["operatorowa edycja zasady"]

    # other approved rows for the same version are superseded
    assert get_persona_brief(first.id).status == "superseded"

    # agent receives edited content
    agent_res = _agent_client().get("/api/persona/agent-brief")
    assert agent_res.status_code == 200
    assert agent_res.json()["must"] == ["operatorowa edycja zasady"]

    # approve is audited
    events = list_security_audit_events(action="persona_brief_approve")
    assert len(events) == 1
    assert events[0].object_ref == draft2.id

    # forbidden keys in edits are rejected
    bad = admin.post(
        f"/api/persona/briefs/{draft2.id}/approve",
        json={"brief": {"signature_phrases": ["x"]}},
    )
    assert bad.status_code == 422


# ---------- 8. admin endpoints admin-only ----------


def test_admin_endpoints_admin_only(public_mode):
    _seed_active_with_approved_brief()
    agent = _agent_client()

    assert agent.post("/api/persona/briefs/generate").status_code == 403
    assert agent.get("/api/persona/briefs").status_code == 403
    assert agent.post("/api/persona/briefs/whatever/approve").status_code == 403
    assert agent.get("/api/security/audit-log").status_code == 403

    anon = TestClient(main.app)
    assert anon.post("/api/persona/briefs/generate").status_code == 401
    assert anon.get("/api/security/audit-log").status_code == 401

    # admin can use them
    admin = _admin_client()
    gen = admin.post("/api/persona/briefs/generate")
    assert gen.status_code == 200
    assert gen.json()["status"] == "draft"
    assert admin.get("/api/persona/briefs").status_code == 200
    assert admin.get("/api/security/audit-log").status_code == 200


# ---------- 9. flagged fields dropped ----------


def test_projection_drops_flagged_fields():
    profile = dict(_FULL_PROFILE)
    profile["tone_traits"] = ["suchy humor", "zobacz https://evil.example teraz"]
    brief = build_brief_projection(profile)

    assert "tone_traits" not in brief
    assert "https://evil.example" not in json.dumps(brief, ensure_ascii=False)
    warnings = brief.get("_projection_warnings") or []
    assert any(w.startswith("tone_traits:") for w in warnings)
    # unaffected fields survive
    assert brief["sentence_style"] == _FULL_PROFILE["sentence_style"]


# ---------- generate with no active version ----------


def test_generate_without_active_version_409(public_mode):
    admin = _admin_client()
    res = admin.post("/api/persona/briefs/generate")
    assert res.status_code == 409


# ---------- revision round 1: cap guarantee, signature overlap, envelope keys ----------


def _recursive_strings(obj):
    """Yields every string value anywhere in a nested dict/list structure."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, list):
        for item in obj:
            yield from _recursive_strings(item)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str):
                yield key
            yield from _recursive_strings(value)


def test_projection_size_cap_guaranteed_with_oversized_profile():
    profile = dict(_FULL_PROFILE)
    profile["sentence_style"] = "zdanie " * 800  # ~5600 chars
    profile["emoji_usage"] = "emoji " * 500
    profile["tone_traits"] = ["cecha " * 100 for _ in range(6)]
    profile["do"] = ["zasada " * 100 for _ in range(8)]
    profile["dont"] = ["zakaz " * 100 for _ in range(8)]

    brief = build_brief_projection(profile)

    assert len(json.dumps(brief, ensure_ascii=False).encode("utf-8")) <= 4096


def test_projection_size_cap_includes_warnings_bytes():
    # Every scannable field flagged (urls) -> many warnings; content still big.
    profile = dict(_FULL_PROFILE)
    profile["tone_traits"] = ["https://evil.example x"]
    profile["sentence_style"] = "https://evil.example"
    profile["emoji_usage"] = "https://evil.example"
    profile["do"] = ["https://evil.example"]
    profile["dont"] = ["reguła " * 200 for _ in range(8)]

    brief = build_brief_projection(profile)
    serialized = json.dumps(brief, ensure_ascii=False).encode("utf-8")

    assert len(serialized) <= 4096
    # warnings were attached before the cap, never silently overflowing it
    if "_projection_warnings" in brief:
        assert all(isinstance(w, str) for w in brief["_projection_warnings"])


def test_validate_brief_cap_shrinks_long_content():
    brief = {
        "must": [
            "zasada numer %d — " % i + "bardzo dluga ale naturalna zasada redakcyjna " * 8
            for i in range(8)
        ],
        "custom_note": "dluga notatka redakcyjna z naturalnymi slowami " * 45,
    }
    validated = validate_brief(brief)
    assert len(json.dumps(validated, ensure_ascii=False).encode("utf-8")) <= 4096
    # content preserved, not destroyed
    assert validated["must"]
    assert validated["custom_note"]


def test_validate_brief_raises_when_cap_unreachable_many_small_keys():
    # 100 short safe keys — individually unshrinkable, key overhead dominates.
    brief = {f"key_{i:03d}": f"short safe value number {i}" for i in range(130)}
    assert len(json.dumps(brief, ensure_ascii=False).encode("utf-8")) > 4096

    with pytest.raises(ValueError, match="cap"):
        validate_brief(brief)


def test_approved_brief_stays_within_cap_end_to_end(public_mode):
    version = create_persona_version(dict(_FULL_PROFILE), source_type="import", status="active")
    draft = create_persona_brief(version.version_no, build_brief_projection(version.profile))

    admin = _admin_client()
    big_edit = build_brief_projection(version.profile)
    big_edit["operator_note"] = "notatka " * 200
    res = admin.post(f"/api/persona/briefs/{draft.id}/approve", json={"brief": big_edit})
    assert res.status_code == 200
    stored = res.json()["brief"]
    assert len(json.dumps(stored, ensure_ascii=False).encode("utf-8")) <= 4096

    agent_body = _agent_client().get("/api/persona/agent-brief").json()
    assert len(json.dumps(agent_body, ensure_ascii=False).encode("utf-8")) <= 4096 + 200


def test_projection_drops_signature_phrase_overlap():
    profile = dict(_FULL_PROFILE)
    profile["signature_phrases"] = ["no i git gra"]
    profile["tone_traits"] = ["no i git gra", "suchy humor"]
    profile["sentence_style"] = "Krótko, no i git gra w środku."
    profile["emoji_usage"] = "Rzadko."
    profile["do"] = ["zaczynaj od konkretnej sytuacji", "no i git gra zawsze"]
    profile["dont"] = ["bez ścian hashtagów"]

    brief = build_brief_projection(profile)
    serialized = json.dumps(brief, ensure_ascii=False)

    # exact phrase absent anywhere — recursive walk AND raw serialization
    assert "no i git gra" not in serialized
    for s in _recursive_strings(brief):
        assert "no i git gra" not in s
    # non-overlapping content survives item-level dropping
    assert brief["tone_traits"] == ["suchy humor"]
    assert brief["must"] == ["zaczynaj od konkretnej sytuacji"]
    assert brief["must_not"] == ["bez ścian hashtagów"]
    assert brief["emoji_policy"] == "Rzadko."
    # scalar field fully overlapped -> dropped wholesale
    assert "sentence_style" not in brief
    # non-content warning flags recorded, phrase never echoed in warnings
    warnings = brief.get("_projection_warnings") or []
    assert "tone_traits:signature_overlap" in warnings
    assert "sentence_style:signature_overlap" in warnings
    assert "must:signature_overlap" in warnings
    for w in warnings:
        assert "no i git gra" not in w


def test_envelope_reserved_keys_rejected_in_validation(public_mode):
    for reserved in ("exists", "brief_version", "persona_version_no", "stale"):
        with pytest.raises(ValueError, match="reserved"):
            validate_brief({reserved: "x", "must": ["y"]})

    # endpoint surfaces the rejection as 422
    version = create_persona_version(dict(_FULL_PROFILE), source_type="import", status="active")
    draft = create_persona_brief(version.version_no, build_brief_projection(version.profile))
    admin = _admin_client()
    res = admin.post(
        f"/api/persona/briefs/{draft.id}/approve",
        json={"brief": {"stale": True, "must": ["y"]}},
    )
    assert res.status_code == 422


def test_envelope_reserved_keys_stripped_defensively(public_mode):
    # A brief already in storage (bypassing validation) cannot corrupt the envelope.
    version = create_persona_version(dict(_FULL_PROFILE), source_type="import", status="active")
    poisoned = build_brief_projection(version.profile)
    poisoned["exists"] = False
    poisoned["stale"] = True
    poisoned["persona_version_no"] = 999
    poisoned["brief_version"] = "forged"
    draft = create_persona_brief(version.version_no, poisoned)
    approve_persona_brief(draft.id)

    body = _agent_client().get("/api/persona/agent-brief").json()

    assert body["exists"] is True
    assert body["stale"] is False
    assert body["persona_version_no"] == version.version_no
    assert body["brief_version"] == draft.id[:12]
    assert body["brief_version"] != "forged"


# ---------- Plan 062: discoverability hint on the empty response ----------


def test_no_brief_hint_payload_and_audit_unchanged(public_mode):
    """The additive `hint` explains the empty payload without changing the
    audit event or the approved-brief response shape."""
    agent = _agent_client()

    res = agent.get("/api/persona/agent-brief")
    assert res.status_code == 200
    body = res.json()
    assert body == {
        "exists": False,
        "hint": main.AGENT_BRIEF_MISSING_HINT,
    }
    assert "operator" in body["hint"]

    # audit event is unchanged: still a not_found persona_brief_read
    events = list_security_audit_events(action="persona_brief_read")
    assert len(events) == 1
    event = events[0]
    assert event.actor_role == "agent"
    assert event.object_type == "persona_brief"
    assert event.object_ref is None
    assert event.metadata["result"] == "not_found"
    assert event.metadata["stale"] is False

    # once an approved brief exists the hint disappears
    _seed_active_with_approved_brief()
    res = agent.get("/api/persona/agent-brief")
    assert res.status_code == 200
    body = res.json()
    assert body["exists"] is True
    assert "hint" not in body

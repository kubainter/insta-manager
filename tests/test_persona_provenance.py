"""Plan 033 — generated-caption snapshot and persona corpus hygiene."""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import main
from core.db import create_persona_version, db_session, init_db
from main import app
from services.persona import PersonaService, normalize_caption_for_compare


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@pytest.fixture
def client():
    client = TestClient(app, headers=LOCAL_CLIENT_HEADERS)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture(autouse=True)
def clean_persona_versions():
    with db_session() as conn:
        conn.execute("DELETE FROM persona_versions")
    yield
    with db_session() as conn:
        conn.execute("DELETE FROM persona_versions")


def _reset_persona_refresh_state():
    main._PERSONA_REFRESH_STATE.update(
        status="idle",
        started_at=None,
        finished_at=None,
        error=None,
        result=None,
    )
    main._PERSONA_REFRESH_TASK = None


def _create_card(client, title="Provenance test card"):
    res = client.post("/api/kanban", json={"title": title, "status": "ideas"})
    assert res.status_code == 200
    return res.json()


class _CapturingWriter:
    """Minimal copywriter stand-in that records the persona corpus it was fed."""

    provider_name = "fake-llm"

    def __init__(self):
        self.prompts = []

    async def _llm_call(self, system, user):
        self.prompts.append(user)
        return json.dumps({"style_summary": "rzeczowy, osobisty styl autora"})


async def _run_refresh_with(monkeypatch, tmp_path, media):
    writer = _CapturingWriter()
    svc = PersonaService(writer, path=tmp_path / "persona.json")

    async def fake_fetch(limit=25):
        return media

    async def fake_memory_refresh(*args, **kwargs):
        return {"enabled": False}

    monkeypatch.setattr(main.meta_publisher, "fetch_recent_media", fake_fetch)
    monkeypatch.setattr(main, "persona_service", svc)
    monkeypatch.setattr(main, "refresh_game_memory", fake_memory_refresh)
    monkeypatch.setenv("GAME_MEMORY_ENABLED", "0")

    _reset_persona_refresh_state()
    await main._run_persona_refresh_background(limit=10)
    state = dict(main._PERSONA_REFRESH_STATE)
    _reset_persona_refresh_state()
    assert state["status"] == "done", state.get("error")
    return state["result"], "\n".join(writer.prompts)


def test_new_db_and_legacy_posts_table_have_snapshot_column(tmp_path):
    new_db = tmp_path / "new.db"
    init_db(new_db)
    with sqlite3.connect(new_db) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()}
    assert "generated_caption_snapshot" in cols

    legacy_db = tmp_path / "legacy.db"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            """
            CREATE TABLE posts (
                id TEXT PRIMARY KEY,
                kanban_card_id TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT 'instagram',
                caption TEXT,
                generated_caption TEXT,
                hook_type TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
    init_db(legacy_db)
    with sqlite3.connect(legacy_db) as conn:
        migrated = {row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()}
    assert "generated_caption_snapshot" in migrated


def test_compose_response_includes_persona_version(client):
    version = create_persona_version(
        {"style_summary": "rzeczowy, osobisty styl"},
        source_type="import",
        status="active",
    )
    res = client.post(
        "/api/copy/compose",
        json={
            "notes": "W piątej rundzie brakło mi jednego tytanu, a potwór wszedł w korytarz.",
            "hook_variant": "situational",
        },
    )
    assert res.status_code == 200
    assert res.json()["persona_version"] == version.version_no


def test_no_version_when_legacy_file(client, monkeypatch):
    monkeypatch.setattr(main, "load_persona", lambda *a, **kw: {"style_summary": "z pliku"})
    res = client.post(
        "/api/copy/compose",
        json={
            "notes": "W piątej rundzie brakło mi jednego tytanu, a potwór wszedł w korytarz.",
            "hook_variant": "situational",
        },
    )
    assert res.status_code == 200
    assert res.json()["persona_version"] is None


def test_snapshot_written_once(client):
    card = _create_card(client, "Snapshot write-once")
    post_id = card["post"]["id"]
    try:
        first = client.put(
            f"/api/posts/{post_id}",
            json={
                "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
                "caption": "Pierwsza wersja AI",
                "generated_caption": "Pierwsza wersja AI",
                "generated_caption_snapshot": "Pierwsza wersja AI",
            },
        )
        assert first.status_code == 200
        assert first.json()["generated_caption_snapshot"] == "Pierwsza wersja AI"

        second = client.put(
            f"/api/posts/{post_id}",
            json={
                "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
                "caption": "Druga wersja AI",
                "generated_caption": "Druga wersja AI",
                "generated_caption_snapshot": "Druga wersja AI",
            },
        )
        assert second.status_code == 200
        body = second.json()
        assert body["generated_caption"] == "Druga wersja AI"
        assert body["generated_caption_snapshot"] == "Pierwsza wersja AI"
    finally:
        client.delete(f"/api/kanban/{card['id']}")


def test_normalize_caption_ignores_whitespace_and_width():
    assert normalize_caption_for_compare("  AI   tekst\n") == normalize_caption_for_compare("AI tekst")
    assert normalize_caption_for_compare("ＡＩ tekst") == normalize_caption_for_compare("AI tekst")


@pytest.mark.asyncio
async def test_unedited_ai_excluded_from_corpus(client, monkeypatch, tmp_path):
    card = _create_card(client, "Unedited AI post")
    post_id = card["post"]["id"]
    try:
        res = client.put(
            f"/api/posts/{post_id}",
            json={
                "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
                "caption": "AI caption o grze #solo",
                "generated_caption": "AI caption o grze #solo",
                "generated_caption_snapshot": "AI caption o grze #solo",
                "external_id": "m1",
            },
        )
        assert res.status_code == 200
        assert main._excluded_unedited_ai_media_ids() == {"m1"}

        media = [
            {"id": "m1", "caption": "AI caption o grze #solo", "like_count": 3},
            {"id": "m2", "caption": "Moj reczny opis gry", "like_count": 5},
        ]
        profile, corpus = await _run_refresh_with(monkeypatch, tmp_path, media)

        assert "AI caption o grze #solo" not in corpus
        assert "Moj reczny opis gry" in corpus
        assert profile["captions_excluded_unedited_ai"] == 1
        assert profile["captions_analyzed"] == 1
    finally:
        client.delete(f"/api/kanban/{card['id']}")


@pytest.mark.asyncio
async def test_edited_ai_included(client, monkeypatch, tmp_path):
    card = _create_card(client, "Edited AI post")
    post_id = card["post"]["id"]
    try:
        res = client.put(
            f"/api/posts/{post_id}",
            json={
                "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
                "caption": "AI caption o grze #solo — poprawione przez operatora",
                "generated_caption": "AI caption o grze #solo",
                "generated_caption_snapshot": "AI caption o grze #solo",
                "external_id": "m1",
            },
        )
        assert res.status_code == 200
        assert main._excluded_unedited_ai_media_ids() == set()

        media = [{"id": "m1", "caption": "AI caption o grze #solo — poprawione przez operatora"}]
        profile, corpus = await _run_refresh_with(monkeypatch, tmp_path, media)

        assert "poprawione przez operatora" in corpus
        assert profile["captions_excluded_unedited_ai"] == 0
        assert profile["captions_analyzed"] == 1
    finally:
        client.delete(f"/api/kanban/{card['id']}")


@pytest.mark.asyncio
async def test_legacy_posts_included(client, monkeypatch, tmp_path):
    card = _create_card(client, "Legacy post")
    post_id = card["post"]["id"]
    try:
        res = client.put(
            f"/api/posts/{post_id}",
            json={
                "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
                "caption": "Stary reczny opis",
                "external_id": "m1",
            },
        )
        assert res.status_code == 200
        assert main._excluded_unedited_ai_media_ids() == set()

        media = [{"id": "m1", "caption": "Stary reczny opis"}]
        profile, corpus = await _run_refresh_with(monkeypatch, tmp_path, media)

        assert "Stary reczny opis" in corpus
        assert profile["captions_excluded_unedited_ai"] == 0
        assert profile["captions_analyzed"] == 1
    finally:
        client.delete(f"/api/kanban/{card['id']}")

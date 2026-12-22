import asyncio
import threading
import time

from fastapi.testclient import TestClient

import main
from services.meta_publisher_impl import MetaPublisherError


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


def _reset_persona_refresh_state():
    main._PERSONA_REFRESH_STATE.update(
        status="idle", started_at=None, finished_at=None,
        error=None, result=None,
    )
    main._PERSONA_REFRESH_TASK = None


def _wait_persona_refresh(client, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        res = client.get("/api/persona/refresh-status")
        assert res.status_code == 200
        data = res.json()
        if data["status"] != "running":
            return data
        time.sleep(0.05)
    raise AssertionError("persona refresh did not finish in time")


def _patch_pipeline(monkeypatch, persona_refresh):
    async def fake_fetch(limit=25):
        return [{"id": "m1", "caption": "cap", "timestamp": "2024-01-15T10:00:00Z"}]

    async def fake_memory_refresh(publisher, llm, limit=100, media=None, db_path=None):
        return {"media_scanned": len(media or []), "games_matched": 0}

    monkeypatch.setattr(main.meta_publisher, "fetch_recent_media", fake_fetch)
    monkeypatch.setattr(main.persona_service, "refresh", persona_refresh)
    monkeypatch.setattr(main, "refresh_game_memory", fake_memory_refresh)


def test_status_idle_initially():
    _reset_persona_refresh_state()
    client = TestClient(main.app, headers=LOCAL_CLIENT_HEADERS)

    res = client.get("/api/persona/refresh-status")

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "idle"
    assert "result" not in body


def test_done_result_shape(monkeypatch):
    _reset_persona_refresh_state()

    async def fake_persona_refresh(publisher, limit=25, media=None, exclude_media_ids=None):
        return {"style_summary": "test style", "analysis_engine": "botex_cloud"}

    _patch_pipeline(monkeypatch, fake_persona_refresh)

    client = TestClient(main.app, headers=LOCAL_CLIENT_HEADERS)
    res = client.post("/api/persona/refresh")
    assert res.status_code == 202

    final = _wait_persona_refresh(client)

    assert final["status"] == "done"
    assert final["result"]["style_summary"] == "test style"
    assert final["result"]["game_memory"]["media_scanned"] == 1
    _reset_persona_refresh_state()


def test_single_flight_second_post_409(monkeypatch):
    _reset_persona_refresh_state()

    # Simulate an in-flight refresh: status running + a task that is not done.
    # (A real slow task cannot be used — the TestClient/anyio portal cancels
    # asyncio.create_task children when the request scope exits.)
    class _FakeTask:
        def done(self):
            return False

    main._PERSONA_REFRESH_STATE.update(status="running", started_at="t0")
    main._PERSONA_REFRESH_TASK = _FakeTask()

    client = TestClient(main.app, headers=LOCAL_CLIENT_HEADERS)
    res = client.post("/api/persona/refresh")
    assert res.status_code == 409

    # After the fake run ends, a new refresh is accepted again
    _reset_persona_refresh_state()

    async def fake_persona_refresh(publisher, limit=25, media=None, exclude_media_ids=None):
        return {"style_summary": "ok"}

    _patch_pipeline(monkeypatch, fake_persona_refresh)
    res2 = client.post("/api/persona/refresh")
    assert res2.status_code == 202
    final = _wait_persona_refresh(client)
    assert final["status"] == "done"
    _reset_persona_refresh_state()


def test_cancelled_task_recovers_state(monkeypatch):
    _reset_persona_refresh_state()
    gate = threading.Event()

    async def slow_persona_refresh(publisher, limit=25, media=None, exclude_media_ids=None):
        await asyncio.to_thread(gate.wait, 10)
        return {"style_summary": "slow"}

    _patch_pipeline(monkeypatch, slow_persona_refresh)

    client = TestClient(main.app, headers=LOCAL_CLIENT_HEADERS)
    res = client.post("/api/persona/refresh")
    assert res.status_code == 202

    # Cancel the background task (simulates shutdown/interruption); the
    # CancelledError path or the status-endpoint self-heal must recover state.
    task = main._PERSONA_REFRESH_TASK
    if task is not None and not task.done():
        task.get_loop().call_soon_threadsafe(task.cancel)

    deadline = time.time() + 10
    final = None
    while time.time() < deadline:
        final = client.get("/api/persona/refresh-status").json()
        if final["status"] != "running":
            break
        time.sleep(0.05)

    assert final is not None and final["status"] in ("idle", "failed")

    # state machine recovered — next refresh is accepted and completes
    gate.set()
    res2 = client.post("/api/persona/refresh")
    assert res2.status_code == 202
    final2 = _wait_persona_refresh(client)
    assert final2["status"] == "done"
    _reset_persona_refresh_state()


def test_failure_marks_failed_and_recovers(monkeypatch):
    _reset_persona_refresh_state()

    async def failing_fetch(limit=25):
        raise MetaPublisherError("ig unreachable")

    monkeypatch.setattr(main.meta_publisher, "fetch_recent_media", failing_fetch)

    client = TestClient(main.app, headers=LOCAL_CLIENT_HEADERS)
    res = client.post("/api/persona/refresh")
    assert res.status_code == 202

    final = _wait_persona_refresh(client)
    assert final["status"] == "failed"
    assert "ig unreachable" in (final["error"] or "")

    # state machine recovered — a new refresh is accepted, not 409
    res2 = client.post("/api/persona/refresh")
    assert res2.status_code == 202
    _wait_persona_refresh(client)
    _reset_persona_refresh_state()

"""Plan 077 contract tests for mixed video+image carousels.

All tests are mocked/local-only: they prove container payloads, preflight order,
and Threads carousel sequencing without touching Meta or Threads APIs.
"""

import sys
import types

import pytest

import services.crosspost as crosspost_mod
from services.media_links import media_links
from services.meta_publisher_impl import MetaPublisher, MetaPublisherError


def _publisher() -> MetaPublisher:
    pub = MetaPublisher(access_token="test-token", ig_user_id="ig_123")
    pub.poll_interval = 0
    return pub


@pytest.mark.asyncio
async def test_mixed_carousel_sends_media_type_video_for_video_child(monkeypatch):
    pub = _publisher()
    pub.poll_timeout = 12.0
    pub.video_poll_timeout = 34.0
    calls = []
    events = []
    waits = []

    async def fake_graph(method, path, params=None, data=None):
        params = dict(params or {})
        data = dict(data or {})
        calls.append((method, str(path), params, data))
        if method == "POST" and path == "ig_123/media":
            if data.get("media_type") == "CAROUSEL":
                events.append(("post", "parent"))
                return {"id": "cnt_parent"}
            if "video_url" in data:
                events.append(("post", "video_child"))
                return {"id": "cnt_video"}
            events.append(("post", "image_child"))
            return {"id": "cnt_image"}
        if method == "GET" and str(path).startswith("cnt_"):
            events.append(("poll", str(path)))
            return {"status_code": "FINISHED"}
        raise AssertionError(f"unexpected Graph call: {method} {path}")

    original_wait = pub._wait_for_container

    async def spy_wait(container_id, timeout=None):
        waits.append((container_id, timeout))
        return await original_wait(container_id, timeout=timeout)

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    monkeypatch.setattr(pub, "_wait_for_container", spy_wait)

    res = await pub.upload_media_container(
        "https://cdn.example.com/showcase.mp4,https://cdn.example.com/photo.jpg",
        "mixed caption",
        is_carousel=True,
    )

    assert res.container_id == "cnt_parent"
    post_payloads = [
        data for method, path, _params, data in calls
        if method == "POST" and path == "ig_123/media"
    ]
    video_payload = next(data for data in post_payloads if "video_url" in data)
    image_payload = next(data for data in post_payloads if "image_url" in data)
    parent_payload = next(data for data in post_payloads if data.get("media_type") == "CAROUSEL")

    assert video_payload == {
        "video_url": "https://cdn.example.com/showcase.mp4",
        "is_carousel_item": "true",
        "media_type": "VIDEO",
    }
    assert video_payload["media_type"] != "REELS"
    assert image_payload == {
        "image_url": "https://cdn.example.com/photo.jpg",
        "is_carousel_item": "true",
    }
    assert parent_payload["children"] == "cnt_video,cnt_image"
    assert parent_payload["caption"] == "mixed caption"

    assert waits == [("cnt_video", 34.0), ("cnt_image", 12.0)]
    parent_index = events.index(("post", "parent"))
    assert events.index(("poll", "cnt_video")) < parent_index
    assert events.index(("poll", "cnt_image")) < parent_index
    polls = [
        (path, params) for method, path, params, _data in calls
        if method == "GET" and path in {"cnt_video", "cnt_image"}
    ]
    assert polls == [
        ("cnt_video", {"fields": "status_code"}),
        ("cnt_image", {"fields": "status_code"}),
    ]


@pytest.mark.asyncio
async def test_carousel_video_child_preflight_enforces_60s_limit(monkeypatch, tmp_path):
    fake_cv2 = types.ModuleType("cv2")
    fake_cv2.CAP_PROP_FPS = 5
    fake_cv2.CAP_PROP_FRAME_COUNT = 7
    fake_cv2.CAP_PROP_FRAME_WIDTH = 3
    fake_cv2.CAP_PROP_FRAME_HEIGHT = 4

    class _FakeCapture:
        def __init__(self, _path):
            pass

        def isOpened(self):
            return True

        def get(self, prop):
            values = {
                fake_cv2.CAP_PROP_FPS: 30.0,
                fake_cv2.CAP_PROP_FRAME_COUNT: 30.0 * 75.0,
                fake_cv2.CAP_PROP_FRAME_WIDTH: 1080.0,
                fake_cv2.CAP_PROP_FRAME_HEIGHT: 1350.0,
            }
            return values.get(prop, 0.0)

        def release(self):
            pass

    fake_cv2.VideoCapture = _FakeCapture
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)

    video = tmp_path / "long.mp4"
    video.write_bytes(b"fake mp4 bytes")
    pub = MetaPublisher(
        access_token="test-token",
        ig_user_id="ig_123",
        public_base_url="https://public.example",
    )
    graph_calls = []
    resolve_calls = []

    async def forbidden_graph(method, path, params=None, data=None):
        graph_calls.append((method, path))
        return {"id": "should_not_be_created"}

    def forbidden_resolve(media_url_or_path, token_sink=None):
        resolve_calls.append(media_url_or_path)
        raise AssertionError("_resolve_media_url ran despite the 60s preflight failure")

    monkeypatch.setattr(pub, "_graph_request", forbidden_graph)
    monkeypatch.setattr(pub, "_resolve_media_url", forbidden_resolve)
    tokens_before = set(media_links._links)

    with pytest.raises(MetaPublisherError, match="60s"):
        await pub.upload_media_container(
            f"{video},https://cdn.example.com/photo.jpg",
            "mixed caption",
            is_carousel=True,
        )

    assert graph_calls == []
    assert resolve_calls == []
    assert set(media_links._links) == tokens_before


@pytest.mark.asyncio
async def test_threads_mixed_carousel_awaits_video_child_before_parent(monkeypatch):
    events = []
    creates = []
    publish_posts = []

    class _FakeResp:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeHttpxClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, data=None, params=None, headers=None):
            publish_posts.append((url, dict(data or {})))
            return _FakeResp({"id": "threads_post_1"})

        async def get(self, url, params=None, headers=None):
            raise AssertionError("status GET must be handled by the mocked _wait_container")

    async def fake_create_container(cl, **fields):
        kind = fields.get("media_type")
        if kind == "VIDEO":
            cid = "video_child"
        elif kind == "IMAGE":
            cid = "image_child"
        elif kind == "CAROUSEL":
            cid = "parent_carousel"
        else:
            cid = f"container_{len(creates)}"
        creates.append((cid, kind, dict(fields)))
        events.append(("create", cid))
        return cid

    async def fake_wait_container(cl, cid, timeout=120.0):
        events.append(("wait", cid))

    monkeypatch.setattr(crosspost_mod.httpx, "AsyncClient", lambda *a, **kw: _FakeHttpxClient())
    pub = crosspost_mod.ThreadsPublisher(token="test-token", user_id="me")
    monkeypatch.setattr(pub, "_create_container", fake_create_container)
    monkeypatch.setattr(pub, "_wait_container", fake_wait_container)

    result = await pub.publish(
        ["https://cdn.example.com/showcase.mp4", "https://cdn.example.com/photo.jpg"],
        "mixed caption",
    )

    assert result == {"service": "threads", "ok": True, "external_id": "threads_post_1"}
    video_create = next(fields for cid, _kind, fields in creates if cid == "video_child")
    image_create = next(fields for cid, _kind, fields in creates if cid == "image_child")
    parent_create = next(fields for cid, _kind, fields in creates if cid == "parent_carousel")
    assert video_create["media_type"] == "VIDEO"
    assert video_create["video_url"] == "https://cdn.example.com/showcase.mp4"
    assert image_create["media_type"] == "IMAGE"
    assert image_create["image_url"] == "https://cdn.example.com/photo.jpg"
    assert parent_create["media_type"] == "CAROUSEL"
    assert parent_create["children"] == "video_child,image_child"

    assert events.index(("wait", "video_child")) < events.index(("create", "parent_carousel"))
    assert ("wait", "image_child") not in events
    assert events.index(("create", "parent_carousel")) < events.index(("wait", "parent_carousel"))
    assert publish_posts[-1][0].endswith("/me/threads_publish")
    assert publish_posts[-1][1]["creation_id"] == "parent_carousel"

"""Focused Unified Login contract matrix for MetaPublisher.

All tests are mocked/local-only: they prove request construction and response
handling without touching the real Meta Graph API.
"""

import inspect

import pytest

from contracts.meta_publisher import PostNotApprovedError
from services.meta_publisher_impl import MetaPublisher, MetaPublisherError
from services.scheduler import PublishScheduler


class _FakeResponse:
    status = 200

    async def json(self, content_type=None):
        return {"ok": True}


class _FakeRequestContext:
    async def __aenter__(self):
        return _FakeResponse()

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    closed = False

    def __init__(self):
        self.calls = []

    def request(self, method, url, params=None, data=None, headers=None):
        self.calls.append({
            "method": method,
            "url": url,
            "params": params or {},
            "data": data or {},
            "headers": headers or {},
        })
        return _FakeRequestContext()


def _publisher() -> MetaPublisher:
    pub = MetaPublisher(access_token="test-token", ig_user_id="ig_123")
    pub.poll_interval = 0
    return pub


@pytest.mark.asyncio
async def test_unified_transport_uses_facebook_graph_and_bearer(monkeypatch):
    monkeypatch.setenv("META_UNIFIED_ACCESS_TOKEN", "unified-test-token")
    monkeypatch.delenv("META_API_VERSION", raising=False)
    env_pub = MetaPublisher()
    assert env_pub.base_url == "https://graph.facebook.com/v24.0"

    session = _FakeSession()
    pub = MetaPublisher(access_token="unified-test-token", ig_user_id="ig_123", session=session)
    await pub._graph_request("GET", "me", params={"fields": "id"})

    call = session.calls[0]
    assert call["url"] == "https://graph.facebook.com/v24.0/me"
    assert call["headers"]["Authorization"] == "Bearer unified-test-token"
    assert "access_token" not in call["params"]
    assert "access_token" not in call["url"]


@pytest.mark.asyncio
async def test_unified_verify_token_reads_configured_account(monkeypatch):
    pub = _publisher()
    calls = []

    async def fake_graph(method, path, params=None, data=None):
        calls.append((method, path, dict(params or {})))
        return {"id": "ig_123"}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    assert await pub.verify_token() is True
    assert calls == [("GET", "ig_123", {"fields": "id,username"})]

    async def no_id(method, path, params=None, data=None):
        return {"username": "missing-id"}

    monkeypatch.setattr(pub, "_graph_request", no_id)
    assert await pub.verify_token() is False


@pytest.mark.asyncio
async def test_unified_single_image_container_contract(monkeypatch):
    pub = _publisher()
    calls = []

    async def fake_graph(method, path, params=None, data=None):
        calls.append((method, path, dict(data or {})))
        return {"id": "cnt_img"}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    res = await pub.upload_media_container("https://cdn.example.com/image.jpg", "test caption")

    assert res.container_id == "cnt_img"
    assert calls == [(
        "POST",
        "ig_123/media",
        {"image_url": "https://cdn.example.com/image.jpg", "caption": "test caption"},
    )]


@pytest.mark.asyncio
async def test_unified_carousel_container_contract(monkeypatch):
    pub = _publisher()
    calls = []
    child_n = 0

    async def fake_graph(method, path, params=None, data=None):
        nonlocal child_n
        calls.append((method, path, dict(params or {}), dict(data or {})))
        if method == "POST" and path == "ig_123/media":
            child_n += 1
            return {"id": f"cnt_{child_n}"}
        if method == "GET" and str(path).startswith("cnt_"):
            return {"status_code": "FINISHED"}
        return {}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    res = await pub.upload_media_container(
        "https://cdn.example.com/a.jpg,https://cdn.example.com/b.jpg",
        "carousel caption",
        is_carousel=True,
    )

    parent_index = next(
        i for i, call in enumerate(calls)
        if call[0] == "POST" and call[3].get("media_type") == "CAROUSEL"
    )
    child_posts = [
        call for call in calls[:parent_index]
        if call[0] == "POST" and call[3].get("is_carousel_item") == "true"
    ]
    assert len(child_posts) == 2
    parent = calls[parent_index][3]
    assert parent["children"] == "cnt_1,cnt_2"
    assert parent["caption"] == "carousel caption"
    assert res.container_id == "cnt_3"


@pytest.mark.asyncio
async def test_unified_reels_container_contract(monkeypatch):
    pub = _publisher()
    sent = {}

    async def fake_graph(method, path, params=None, data=None):
        sent.update(data or {})
        return {"id": "cnt_reel"}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    res = await pub.upload_media_container("https://cdn.example.com/reel.mp4", "reel caption")

    assert res.container_id == "cnt_reel"
    assert sent["media_type"] == "REELS"
    assert sent["video_url"] == "https://cdn.example.com/reel.mp4"
    assert sent["caption"] == "reel caption"


@pytest.mark.asyncio
async def test_unified_publish_requires_approval_before_network(monkeypatch):
    pub = _publisher()
    called = False

    async def forbidden_network(method, path, params=None, data=None):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(pub, "_graph_request", forbidden_network)
    with pytest.raises(PostNotApprovedError):
        await pub.publish_post("cnt_1", is_approved=False)
    assert called is False


@pytest.mark.asyncio
async def test_unified_publish_flow_contract(monkeypatch):
    pub = _publisher()
    calls = []
    status_polls = 0

    async def fake_graph(method, path, params=None, data=None):
        nonlocal status_polls
        calls.append((method, str(path), dict(params or {}), dict(data or {})))
        if method == "GET" and path == "cnt_1":
            status_polls += 1
            return {"status_code": "IN_PROGRESS" if status_polls == 1 else "FINISHED"}
        if method == "POST" and path == "ig_123/media_publish":
            assert data == {"creation_id": "cnt_1"}
            return {"id": "media_1"}
        if method == "GET" and path == "media_1":
            assert params == {"fields": "permalink,timestamp"}
            raise MetaPublisherError("permalink temporarily unavailable")
        return {}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    res = await pub.publish_post("cnt_1", is_approved=True)

    assert status_polls == 2
    assert res.external_id == "media_1"
    assert res.permalink == ""
    assert res.published_at
    assert ("POST", "ig_123/media_publish", {}, {"creation_id": "cnt_1"}) in calls
    assert any(call[0] == "GET" and call[1] == "media_1" for call in calls)


@pytest.mark.asyncio
async def test_unified_account_insights_contract(monkeypatch):
    pub = _publisher()
    insight_params = {}

    async def fake_graph(method, path, params=None, data=None):
        if path == "ig_123":
            return {"username": "botan_gra_sam", "followers_count": 100, "media_count": 20}
        if path == "ig_123/insights":
            insight_params.update(params or {})
            return {"data": [
                {"name": "reach", "total_value": {"value": 55}},
                {"name": "views", "total_value": {"value": 77}},
            ]}
        return {}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    metrics = await pub.get_metrics()

    assert insight_params["metric"] == "reach,views"
    assert insight_params["period"] == "day"
    assert insight_params["metric_type"] == "total_value"
    assert metrics.reach_last_30d == 55
    assert metrics.impressions_last_30d == 77


@pytest.mark.asyncio
async def test_unified_post_insights_contract(monkeypatch):
    pub = _publisher()
    requested_metrics = []

    async def modern_graph(method, path, params=None, data=None):
        if path == "media_1":
            return {"like_count": 5, "comments_count": 2, "permalink": "https://instagram.com/p/x"}
        if path == "media_1/insights":
            requested_metrics.append(params["metric"])
            return {"data": [
                {"name": "views", "values": [{"value": 90}]},
                {"name": "reach", "values": [{"value": 70}]},
                {"name": "saved", "values": [{"value": 4}]},
                {"name": "shares", "values": [{"value": 3}]},
            ]}
        return {}

    monkeypatch.setattr(pub, "_graph_request", modern_graph)
    modern = await pub.get_post_insights("media_1")
    assert requested_metrics[0] == "views,reach,saved,shares"
    assert modern.impressions == 90
    assert modern.reach == 70
    assert modern.saved_count == 4
    assert modern.shares_count == 3

    fallback_metrics = []

    async def fallback_graph(method, path, params=None, data=None):
        if path == "media_1":
            return {"like_count": 5, "comments_count": 2, "permalink": "https://instagram.com/p/x"}
        if path == "media_1/insights":
            fallback_metrics.append(params["metric"])
            if params["metric"] == "views,reach,saved,shares":
                raise MetaPublisherError("metric views not support")
            return {"data": [{"name": "impressions", "values": [{"value": 33}]}]}
        return {}

    monkeypatch.setattr(pub, "_graph_request", fallback_graph)
    fallback = await pub.get_post_insights("media_1")
    assert fallback_metrics[:2] == ["views,reach,saved,shares", "impressions,reach,saved,shares"]
    assert fallback.impressions == 33


@pytest.mark.asyncio
async def test_unified_persona_media_read_contract(monkeypatch):
    pub = _publisher()
    captured = {}

    async def fake_graph(method, path, params=None, data=None):
        captured.update({"path": path, **(params or {})})
        return {"data": [{"id": "m1", "caption": "caption"}]}

    monkeypatch.setattr(pub, "_graph_request", fake_graph)
    items = await pub.fetch_recent_media(limit=500)

    assert captured["path"] == "ig_123/media"
    for field in ("caption", "timestamp", "media_type", "like_count", "comments_count", "permalink"):
        assert field in captured["fields"]
    assert captured["limit"] == "100"
    assert items == [{"id": "m1", "caption": "caption"}]

    captured.clear()
    await pub.fetch_recent_media(limit=0)
    assert captured["limit"] == "1"


def test_unified_lifecycle_has_no_instagram_refresh_dependency():
    assert not hasattr(MetaPublisher(access_token="t", ig_user_id="1"), "refresh_token")
    scheduler_source = inspect.getsource(PublishScheduler._daily_token_check)
    assert "self.publisher.refresh_token" not in scheduler_source

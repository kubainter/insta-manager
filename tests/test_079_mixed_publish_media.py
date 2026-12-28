"""Plan 079 contract test: mixed video+image carousels publish as CAROUSEL.

Proves the boundary between ``build_publish_media`` (the scheduler/publish
decision) and ``MetaPublisher.upload_media_container`` (the Graph payloads):
a mixed slide list produces a comma-joined carousel string consumed as a
CAROUSEL parent whose children keep input order, with VIDEO children for
video slides. Local-only mocks — no Meta calls.

Simplification note: ``execute_publish_pipeline`` end-to-end needs a
configured publisher, rate-limit counters and card moves; the
``build_publish_media`` tuple -> ``upload_media_container`` pair below is
the seam where the collapse bug lived, so it is the contract under test.
"""

import pytest

from core.db import create_card, create_post, init_db
from core.models import KanbanCardCreate, PostCreate
from services.meta_publisher_impl import MetaPublisher
from services.scheduler import build_publish_media


@pytest.fixture
def temp_db(tmp_path):
    db_file = tmp_path / "test_publisher.db"
    init_db(db_file)
    return db_file


def _mixed_post(db_path, card_id):
    return create_post(
        PostCreate(
            kanban_card_id=card_id,
            media_paths=[
                "https://cdn.example.com/a.png",
                "https://cdn.example.com/clip.mp4",
            ],
        ),
        db_path=db_path,
    )


def test_mixed_carousel_publish_tuple(temp_db):
    """build_publish_media emits one comma-joined CAROUSEL tuple for a
    mixed image+video slide list — not a single-video Reel collapse."""
    card = create_card(KanbanCardCreate(title="Mixed carousel"), db_path=temp_db)
    media, is_carousel, is_video = build_publish_media(_mixed_post(temp_db, card.id))

    assert media == "https://cdn.example.com/a.png,https://cdn.example.com/clip.mp4"
    assert is_carousel is True
    assert is_video is False


@pytest.mark.asyncio
async def test_mixed_carousel_children_order_and_parent(temp_db):
    """The exact tuple build_publish_media emits is accepted by
    upload_media_container: image child first (input order), video child
    with media_type=VIDEO, CAROUSEL parent last."""
    card = create_card(KanbanCardCreate(title="Mixed carousel 2"), db_path=temp_db)
    post = _mixed_post(temp_db, card.id)
    media, is_carousel, _is_video = build_publish_media(post)

    pub = MetaPublisher(access_token="test-token", ig_user_id="ig_123")
    pub.poll_interval = 0
    calls = []

    async def fake_graph(method, path, params=None, data=None):
        params = dict(params or {})
        data = dict(data or {})
        calls.append((method, str(path), params, data))
        if method == "POST" and path == "ig_123/media":
            if data.get("media_type") == "CAROUSEL":
                return {"id": "cnt_parent"}
            if "video_url" in data:
                return {"id": "cnt_video"}
            return {"id": "cnt_image"}
        if method == "GET" and str(path).startswith("cnt_"):
            return {"status_code": "FINISHED"}
        raise AssertionError(f"unexpected Graph call: {method} {path}")

    pub._graph_request = fake_graph  # type: ignore

    res = await pub.upload_media_container(media, "mixed caption", is_carousel=is_carousel)

    assert res.container_id == "cnt_parent"
    post_payloads = [
        data
        for method, path, _params, data in calls
        if method == "POST" and path == "ig_123/media"
    ]
    image_child = next(d for d in post_payloads if "image_url" in d)
    video_child = next(d for d in post_payloads if "video_url" in d)
    parent = next(d for d in post_payloads if d.get("media_type") == "CAROUSEL")

    assert image_child["image_url"] == "https://cdn.example.com/a.png"
    assert image_child["is_carousel_item"] == "true"
    assert video_child["video_url"] == "https://cdn.example.com/clip.mp4"
    assert video_child["media_type"] == "VIDEO"
    assert video_child["is_carousel_item"] == "true"
    # Input order preserved: image slide first -> cnt_image minted first.
    assert parent["children"] == "cnt_image,cnt_video"
    assert parent["caption"] == "mixed caption"

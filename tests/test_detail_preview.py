from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from main import app


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
UPLOADS = Path("assets/uploads")


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


@pytest.fixture
def nonuniform_image():
    """Deterministic non-uniform lossless image inside the upload root."""
    UPLOADS.mkdir(parents=True, exist_ok=True)
    path = UPLOADS / f"test_detail_src_{uuid4().hex}.png"
    rng = np.random.default_rng(42)
    arr = rng.integers(35, 220, (1600, 1200, 3), dtype=np.uint8)
    Image.fromarray(arr, mode="RGB").save(path, format="PNG")
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def _uploaded_file_from_url(url: str) -> Path:
    assert url.startswith("/assets/uploads/")
    return UPLOADS / url.rsplit("/", 1)[1]


def _request_detail(client, image_path: Path, **overrides):
    payload = {
        "image_path": image_path.as_posix(),
        "aspect_ratio": "4:5",
        "denoise_strength": 0,
        "wb_shift": 0,
    }
    payload.update(overrides)
    res = client.post("/api/photo/detail-preview", json=payload)
    assert res.status_code == 200, res.text
    data = res.json()
    before = _uploaded_file_from_url(data["before_url"])
    after = _uploaded_file_from_url(data["after_url"])
    return data, before, after


def test_spotlight_rejects_191_aspect(client):
    rejected = client.post("/api/render/spotlight", json={
        "aspect_ratio": "1.91:1",
        "custom_title": "x",
    })
    assert rejected.status_code == 422
    assert "Nieobsługiwany format kompozycji spotlight" in rejected.json()["detail"]

    accepted = client.post("/api/render/spotlight", json={
        "aspect_ratio": "4:5",
        "custom_title": "x",
    })
    assert accepted.status_code == 200, accepted.text
    render_path = Path(accepted.json()["render_path"])
    render_path.unlink(missing_ok=True)


def test_detail_preview_returns_both_images(client, nonuniform_image):
    data, before, after = _request_detail(client, nonuniform_image)
    try:
        assert data["before_url"]
        assert data["after_url"]
        assert before.exists()
        assert after.exists()
        assert 128 <= data["size"] <= 1024
    finally:
        before.unlink(missing_ok=True)
        after.unlink(missing_ok=True)


def test_detail_preview_before_differs_from_after(client, nonuniform_image):
    enhanced, enhanced_before, enhanced_after = _request_detail(
        client,
        nonuniform_image,
        clahe_clip=2.0,
        apply_clahe=True,
        sharpen_amount=1.0,
    )
    neutral, neutral_before, neutral_after = _request_detail(
        client,
        nonuniform_image,
        clahe_clip=1.0,
        apply_clahe=False,
        sharpen_amount=0.0,
        denoise_strength=0,
        wb_shift=0,
    )
    paths = (enhanced_before, enhanced_after, neutral_before, neutral_after)
    try:
        assert enhanced["size"] == neutral["size"]
        assert enhanced_before.read_bytes() != enhanced_after.read_bytes()
        assert neutral_before.read_bytes() == neutral_after.read_bytes()
    finally:
        for path in paths:
            path.unlink(missing_ok=True)


def test_detail_preview_bounds_validation(client, nonuniform_image):
    base = {"image_path": nonuniform_image.as_posix(), "aspect_ratio": "4:5"}

    too_large = client.post("/api/photo/detail-preview", json={**base, "detail_size": 4096})
    assert too_large.status_code == 422

    out_of_bounds = client.post("/api/photo/detail-preview", json={**base, "detail_cx": 1.5})
    assert out_of_bounds.status_code == 422

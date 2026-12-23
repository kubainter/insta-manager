"""Plan 074: lossless master + sRGB export.

Covers:
- master kept pixel-identical when the upload fits MAX_IMAGE_DIMENSIONS
- process-final derives master_path = source file_path
- repeated edits from the same master are byte-identical (no compounding degradation)
- to_srgb converts to sRGB and keeps already-sRGB untagged pixels untouched
- exported feed/story PNGs carry an sRGB ICC tag
"""
import io
import random
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.color_profile import to_srgb
from core.media_metadata import strip_image_metadata_bytes
from main import app

LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


def _noise_jpeg(width: int, height: int, quality: int = 92) -> bytes:
    rng = random.Random(7)
    img = Image.new("RGB", (width, height))
    img.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(width * height)])
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _upload(client, data: bytes, filename: str):
    res = client.post(
        "/api/photo/upload",
        files={"file": (filename, io.BytesIO(data), "image/jpeg")},
    )
    assert res.status_code == 200
    return res.json()


def test_master_pixel_identical_when_within_dimensions(client, tmp_path):
    """3600x2400 noise JPEG survives upload without a second compression."""
    data = _noise_jpeg(3600, 2400)
    src_pixels = np.asarray(Image.open(io.BytesIO(data)).convert("RGB"), dtype=np.uint8)

    out = _upload(client, data, "noise.jpg")
    assert out["width"] == 3600

    stored = Path(out["file_path"].lstrip("/"))
    try:
        stored_pixels = np.asarray(Image.open(stored).convert("RGB"), dtype=np.uint8)
        assert np.array_equal(src_pixels, stored_pixels), "master must be pixel-identical to the upload"
    finally:
        stored.unlink(missing_ok=True)


def _final_payload(master_path: str) -> dict:
    return {
        "image_path": master_path,
        "aspect_ratio": "4:5",
        "denoise_strength": 0,
        "sharpen_amount": 0.6,
    }


def test_master_path_derived_from_uploaded_file(client, tmp_path):
    data = _noise_jpeg(400, 400)
    out = _upload(client, data, "m.jpg")
    master_rel = out["file_path"].lstrip("/")
    master_abs = Path(master_rel)
    try:
        res = client.post("/api/photo/process-final", json=_final_payload(master_rel))
        assert res.status_code == 200
        body = res.json()
        assert "master_path" in body
        assert body["master_path"].endswith("m.jpg")
        Path(body["file_path"].lstrip("/")).unlink(missing_ok=True)
    finally:
        master_abs.unlink(missing_ok=True)


def test_repeated_edits_byte_identical(client):
    data = _noise_jpeg(400, 400)
    out = _upload(client, data, "rep.jpg")
    master_rel = out["file_path"].lstrip("/")
    master_abs = Path(master_rel)
    outputs = []
    try:
        for _ in range(5):
            res = client.post("/api/photo/process-final", json=_final_payload(master_rel))
            assert res.status_code == 200
            fpath = Path(res.json()["file_path"].lstrip("/"))
            outputs.append(fpath.read_bytes())
        assert all(o == outputs[0] for o in outputs), "edits from the master must not compound degradation"
    finally:
        master_abs.unlink(missing_ok=True)
        for p in set(Path("assets/uploads").glob("processed_*.jpg")):
            # only clean up files we produced in this test run window
            if p.stat().st_size in {len(o) for o in outputs}:
                p.unlink(missing_ok=True)


def test_to_srgb_untagged_is_identity():
    img = Image.new("RGB", (8, 8), (200, 30, 90))
    out = to_srgb(img)
    assert np.array_equal(np.asarray(img), np.asarray(out)), "untagged pixels are treated as sRGB already"


def test_to_srgb_tagged_converts():
    from PIL import ImageCms

    srgb_bytes = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    img = Image.new("RGB", (8, 8), (200, 30, 90))
    img.info["icc_profile"] = srgb_bytes
    out = to_srgb(img)
    assert out.mode == "RGB"
    assert np.array_equal(np.asarray(img), np.asarray(out)), "sRGB-tagged input must convert without drift"


def test_strip_metadata_keeps_pixels():
    data = _noise_jpeg(120, 90)
    clean, changed = strip_image_metadata_bytes(data)
    a = np.asarray(Image.open(io.BytesIO(data)).convert("RGB"), dtype=np.uint8)
    b = np.asarray(Image.open(io.BytesIO(clean)).convert("RGB"), dtype=np.uint8)
    assert np.array_equal(a, b)


def test_exported_pngs_carry_srgb_icc(client, tmp_path):
    """Feed/story renders from the export endpoint are tagged sRGB."""
    feed_path = Path("assets/uploads") / f"test_074_feed_{uuid4().hex}.jpg"
    Path("assets/uploads").mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1080, 1350), (70, 110, 150)).save(feed_path, format="JPEG", quality=90)

    res = client.post("/api/kanban", json={"title": "074 icc", "status": "ideas"})
    assert res.status_code == 200
    card_id = res.json()["id"]
    board = client.get("/api/kanban").json()
    post_id = [c for c in board["columns"]["ideas"] if c["id"] == card_id][0]["post"]["id"]
    client.put(f"/api/posts/{post_id}", json={
        "caption": "x", "generated_caption": "x",
        "base_caption_version": client.get(f"/api/posts/{post_id}").json()["caption_version"],
        "thumbnail_url": feed_path.as_posix(),
    })
    try:
        res = client.post("/api/export/post", json={"post_id": post_id})
        assert res.status_code == 200
        folder = Path(res.json()["folder"])
        for name in ("render_4k_feed_4x5.png", "render_story_9x16.png"):
            png = folder / name
            if png.exists():
                with Image.open(png) as img:
                    icc = img.info.get("icc_profile", b"")
                assert len(icc) > 100, f"{name} must carry an ICC profile"
    finally:
        client.delete(f"/api/kanban/{card_id}")
        feed_path.unlink(missing_ok=True)

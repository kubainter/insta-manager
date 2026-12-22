"""Plan 052: geometry.perspective (stage=geometry) + repair.inpaint."""
from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from main import app
from services import photo_ops


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
UPLOADS = Path("assets/uploads")

# TL, TR, BR, BL — a mild trapezoid inside a 400x400 frame
QUAD = [[0.20, 0.10], [0.80, 0.15], [0.75, 0.90], [0.25, 0.85]]
FULL_QUAD = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


def _run_op(img, op_id, params):
    resolved = photo_ops.validate_ops([{"op": op_id, "params": params}])[0]
    return resolved.spec.func(img, resolved.params)


@pytest.fixture
def photo_img():
    """400x400 BGR gradient — generic photo stand-in for op-level tests."""
    yy, xx = np.mgrid[0:400, 0:400]
    return np.stack(
        [(xx * 255 // 399).astype(np.uint8),
         (yy * 255 // 399).astype(np.uint8),
         np.full((400, 400), 128, np.uint8)], axis=-1)


def test_perspective_full_quad_near_identity():
    h, w = 200, 300
    yy, xx = np.mgrid[0:h, 0:w]
    img = np.stack([xx * 255 // (w - 1), yy * 255 // (h - 1),
                    ((xx + yy) % 256).astype(np.uint8)], axis=-1).astype(np.uint8)
    out = _run_op(img, "geometry.perspective",
                  {"quad": FULL_QUAD, "method": "rectify"})
    assert out.shape == img.shape
    diff = np.abs(out.astype(np.int16) - img.astype(np.int16))
    assert diff.mean() < 8.0  # warp resampling noise only


def test_perspective_rectify_inverts_trapezoid_warp():
    """Ground-truth test: warp a known rectified scene INTO the quad region
    of a photo, then rectify — output must reproduce the scene."""
    # scene = what the rectified output should look like (bbox-sized canvas)
    gh, gw = 320, 240  # bbox of QUAD on a 400x400 frame: x 80..320, y 40..360
    yy, xx = np.mgrid[0:gh, 0:gw]
    scene = np.stack(
        [xx * 255 // (gw - 1), yy * 255 // (gh - 1),
         ((xx * 3 + yy * 7) % 256).astype(np.uint8)], axis=-1).astype(np.uint8)

    # photo: warp scene so its corners land on the QUAD corners (px space)
    quad_px = np.array(QUAD, dtype=np.float32) * 400.0
    scene_corners = np.array(
        [[0, 0], [gw, 0], [gw, gh], [0, gh]], dtype=np.float32)
    m_in = cv2.getPerspectiveTransform(scene_corners, quad_px)
    photo = cv2.warpPerspective(scene, m_in, (400, 400),
                                flags=cv2.INTER_LINEAR,
                                borderMode=cv2.BORDER_CONSTANT,
                                borderValue=(0, 0, 0))

    out = _run_op(photo, "geometry.perspective",
                  {"quad": QUAD, "method": "rectify"})
    assert out.shape == scene.shape  # (gh, gw, 3)
    diff = np.abs(out.astype(np.int16) - scene.astype(np.int16))
    assert diff.mean() < 20.0  # two resampling passes, still close


# ---------------------------------------------------------------------------
# Catalog / stages
# ---------------------------------------------------------------------------

def test_geom_ops_registered_with_correct_stages(client):
    res = client.get("/api/photo/ops")
    assert res.status_code == 200
    catalog = {o["id"]: o for o in res.json()["ops"]}
    assert catalog["geometry.perspective"]["stage"] == "geometry"
    assert catalog["repair.inpaint"]["stage"] == "enhancement"
    # quad is required (no default) — the picker/agent must supply it
    assert "default" not in catalog["geometry.perspective"]["params"]["quad"]
    assert catalog["geometry.perspective"]["params"]["quad"]["type"] == "points4"
    assert catalog["repair.inpaint"]["params"]["regions"]["type"] == "json"


# ---------------------------------------------------------------------------
# geometry.perspective — validation
# ---------------------------------------------------------------------------

def test_perspective_degenerate_quad_rejected(photo_img):
    point = [0.5, 0.5]
    with pytest.raises(ValueError):
        _run_op(photo_img, "geometry.perspective",
                {"quad": [point, point, point, point], "method": "rectify"})
    # bow-tie ordering also rejected
    bowtie = [[0.1, 0.1], [0.9, 0.9], [0.9, 0.1], [0.1, 0.9]]
    with pytest.raises(ValueError):
        _run_op(photo_img, "geometry.perspective",
                {"quad": bowtie, "method": "rectify"})
    # out-of-range coords rejected
    with pytest.raises(ValueError):
        _run_op(photo_img, "geometry.perspective",
                {"quad": [[-0.1, 0], [1, 0], [1, 1], [0, 1]], "method": "rectify"})
    # non-numeric coords -> ValueError (422), never TypeError (500)
    with pytest.raises(ValueError):
        _run_op(photo_img, "geometry.perspective",
                {"quad": [[None, 0.5], [0.8, 0.2], [0.7, 0.9], [0.2, 0.8]],
                 "method": "rectify"})


def test_perspective_missing_quad_is_required_error():
    with pytest.raises(ValueError, match="missing required param"):
        photo_ops.validate_ops([{"op": "geometry.perspective", "params": {}}])


# ---------------------------------------------------------------------------
# repair.inpaint
# ---------------------------------------------------------------------------

def _gradient_with_blob(h=200, w=200):
    yy, xx = np.mgrid[0:h, 0:w]
    clean = np.stack(
        [(xx * 255 // (w - 1)), (yy * 255 // (h - 1)),
         np.full((h, w), 100, np.uint8)], axis=-1).astype(np.uint8)
    blob = clean.copy()
    cv2.circle(blob, (w // 2, h // 2), 25, (255, 255, 255), thickness=-1)
    return clean, blob


def test_inpaint_removes_blob():
    clean, blob = _gradient_with_blob()
    region = {"cx": 0.5, "cy": 0.5, "rx": 0.18, "ry": 0.18, "feather": 0.2}
    out = _run_op(blob, "repair.inpaint",
                  {"regions": [region], "method": "telea", "radius": 5})
    # blob interior should move back toward the clean gradient
    mask_zone = np.zeros(blob.shape[:2], np.uint8)
    cv2.circle(mask_zone, (100, 100), 20, 255, -1)
    zone = mask_zone > 0
    before_err = np.abs(blob[zone].astype(int) - clean[zone].astype(int)).mean()
    after_err = np.abs(out[zone].astype(int) - clean[zone].astype(int)).mean()
    assert after_err < before_err * 0.6


def test_inpaint_empty_regions_is_identity():
    _, blob = _gradient_with_blob()
    out = _run_op(blob, "repair.inpaint",
                  {"regions": [], "method": "telea", "radius": 5})
    assert np.array_equal(out, blob)


def test_inpaint_ns_method_works():
    _, blob = _gradient_with_blob()
    region = {"cx": 0.5, "cy": 0.5, "rx": 0.15, "ry": 0.15}
    out = _run_op(blob, "repair.inpaint",
                  {"regions": [region], "method": "ns", "radius": 4})
    assert out.shape == blob.shape and out.dtype == np.uint8


# ---------------------------------------------------------------------------
# End-to-end through the API
# ---------------------------------------------------------------------------

def _post(client, path: str, image_path: Path, **overrides):
    payload = {
        "image_path": image_path.as_posix(),
        "aspect_ratio": "4:5",
        "denoise_strength": 0,
        "wb_shift": 0,
    }
    payload.update(overrides)
    return client.post(path, json=payload)


@pytest.fixture
def upload_image(photo_img):
    UPLOADS.mkdir(parents=True, exist_ok=True)
    path = UPLOADS / f"test_geom_src_{uuid4().hex}.png"
    Image.fromarray(photo_img[:, :, ::-1], mode="RGB").save(path, format="PNG")
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def test_process_preview_perspective_plus_unsharp(client, upload_image):
    res = _post(client, "/api/photo/process-preview", upload_image, ops=[
        {"op": "geometry.perspective",
         "params": {"quad": QUAD, "method": "rectify"}},
        {"op": "enhance.unsharp", "params": {"amount": 1.0}},
    ])
    assert res.status_code == 200, res.text
    out = Path("assets/uploads") / res.json()["preview_url"].rsplit("/", 1)[1]
    data = out.read_bytes()
    out.unlink(missing_ok=True)
    assert len(data) > 0


def test_detail_preview_before_includes_geometry_op(client, upload_image):
    """'Before' must include geometry ops (rectified framing) but no
    enhancement — same contract as plan 050."""
    persp = {"op": "geometry.perspective",
             "params": {"quad": QUAD, "method": "rectify"}}
    unsharp_on = {"op": "enhance.unsharp", "params": {"amount": 2.0}}
    unsharp_off = {"op": "enhance.unsharp", "enabled": False,
                   "params": {"amount": 2.0}}

    def detail(ops):
        res = _post(client, "/api/photo/detail-preview", upload_image, ops=ops)
        assert res.status_code == 200, res.text
        d = res.json()
        b = Path("assets/uploads") / d["before_url"].rsplit("/", 1)[1]
        a = Path("assets/uploads") / d["after_url"].rsplit("/", 1)[1]
        return b.read_bytes(), a.read_bytes(), b, a

    before1, after1, b1, a1 = detail([persp, unsharp_on])
    before2, after2, b2, a2 = detail([persp, unsharp_off])
    try:
        assert before1 == before2   # geometry in both, enhancement excluded
        assert after1 != after2
    finally:
        for p in (b1, a1, b2, a2):
            p.unlink(missing_ok=True)


def test_perspective_degenerate_quad_422_via_api(client, upload_image):
    point = [0.5, 0.5]
    res = _post(client, "/api/photo/process-preview", upload_image, ops=[
        {"op": "geometry.perspective",
         "params": {"quad": [point] * 4, "method": "rectify"}},
    ])
    assert res.status_code == 422


def test_inpaint_validation_422_via_api(client, upload_image):
    bad_regions = _post(client, "/api/photo/process-preview", upload_image, ops=[
        {"op": "repair.inpaint",
         "params": {"regions": "notalist", "method": "telea", "radius": 5}},
    ])
    assert bad_regions.status_code == 422

    bad_method = _post(client, "/api/photo/process-preview", upload_image, ops=[
        {"op": "repair.inpaint",
         "params": {"regions": [], "method": "bogus", "radius": 5}},
    ])
    assert bad_method.status_code == 422

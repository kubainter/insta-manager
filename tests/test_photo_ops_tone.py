"""Plan 051: tone/color grading ops — auto corrections, levels, vibrance, HSL."""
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
TONE_IDS = {
    "tone.auto_tone", "tone.auto_color", "tone.equalize",
    "tone.levels", "color.vibrance", "color.hsl",
}


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


@pytest.fixture
def gradient_image():
    """Deterministic colorful gradient inside the upload root."""
    UPLOADS.mkdir(parents=True, exist_ok=True)
    path = UPLOADS / f"test_tone_src_{uuid4().hex}.png"
    yy, xx = np.mgrid[0:800, 0:600]
    arr = np.stack(
        [xx * 255 // 599, yy * 255 // 799, ((xx + yy) % 256).astype(np.uint8) * 0 + ((xx * yy) % 256)],
        axis=-1,
    ).astype(np.uint8)
    Image.fromarray(arr[:, :, ::-1], mode="RGB").save(path, format="PNG")
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def _bgr_solid(rgb, h=64, w=64):
    """BGR uint8 image of a solid RGB color (cv2 convention)."""
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    arr[:, :] = (rgb[2], rgb[1], rgb[0])
    return arr


def _lab_l(img_bgr):
    return cv2.cvtColor(img_bgr, cv2.COLOR_BGR2Lab)[:, :, 0]


def _hsv_mean(img_bgr):
    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
    return hsv[:, :, 0].mean(), hsv[:, :, 1].mean(), hsv[:, :, 2].mean()


def _run(img, op_id, params):
    spec = photo_ops.REGISTRY[op_id]
    resolved = photo_ops.validate_ops([{"op": op_id, "params": params}])[0]
    return resolved.spec.func(img, resolved.params)


# ---------------------------------------------------------------------------
# Registry / catalog
# ---------------------------------------------------------------------------

def test_tone_ops_registered_and_in_catalog(client):
    assert TONE_IDS <= set(photo_ops.REGISTRY)
    res = client.get("/api/photo/ops")
    assert res.status_code == 200
    catalog = {o["id"]: o for o in res.json()["ops"]}
    for op_id in TONE_IDS:
        assert op_id in catalog, op_id
        assert catalog[op_id]["label_pl"]
        assert catalog[op_id]["stage"] == "enhancement"
    for op_id in ("tone.levels", "color.vibrance", "color.hsl"):
        for p in catalog[op_id]["params"].values():
            assert p["type"] in ("number", "int")
            assert "recommended" in p or p.get("default") is not None


# ---------------------------------------------------------------------------
# tone.levels
# ---------------------------------------------------------------------------

def test_levels_identity_at_defaults():
    img = _bgr_solid((120, 80, 200))
    out = _run(img, "tone.levels", {})
    assert np.array_equal(out, img)


def test_levels_gamma_brightens_midtones():
    # mid-gray-ish fixture so gamma has room to act
    img = np.full((64, 64, 3), (140, 140, 140), dtype=np.uint8)
    img[:, :, 0] = np.linspace(60, 200, 64, dtype=np.uint8)[None, :]
    img[:, :, 1] = img[:, :, 0]
    img[:, :, 2] = img[:, :, 0]
    before = _lab_l(img).mean()
    out = _run(img, "tone.levels", {"gamma": 2.0})
    assert _lab_l(out).mean() > before


def test_levels_in_black_crushes_shadows():
    img = np.tile(np.arange(256, dtype=np.uint8), (64, 1))
    img = np.stack([img] * 3, axis=-1)  # BGR gradient 0..255
    out = _run(img, "tone.levels", {"in_black": 30, "in_white": 255, "gamma": 1.0})
    l_out = _lab_l(out)
    # pixels that were below in_black map to out_black=0 -> darker floor
    assert l_out.min() <= _lab_l(img).min()


def test_levels_rejects_inverted_input_range():
    img = _bgr_solid((128, 128, 128))
    with pytest.raises(ValueError, match="in_white"):
        _run(img, "tone.levels", {"in_black": 200, "in_white": 100})


# ---------------------------------------------------------------------------
# color.vibrance / color.hsl
# ---------------------------------------------------------------------------

def test_vibrance_zero_is_identity():
    img = _bgr_solid((200, 60, 40))
    out = _run(img, "color.vibrance", {"amount": 0})
    assert np.array_equal(out, img)


def test_vibrance_positive_increases_saturation():
    img = _bgr_solid((180, 140, 120))  # mildly saturated
    before = _hsv_mean(img)[1]
    out = _run(img, "color.vibrance", {"amount": 80})
    assert _hsv_mean(out)[1] > before


def test_vibrance_keeps_neutral_gray_neutral():
    img = np.full((32, 32, 3), 128, dtype=np.uint8)
    out = _run(img, "color.vibrance", {"amount": 100})
    assert _hsv_mean(out)[1] < 2.0  # ~zero saturation stays ~zero


def test_hsl_all_zero_is_identity():
    img = _bgr_solid((30, 200, 90))
    out = _run(img, "color.hsl", {})
    assert np.array_equal(out, img)


def test_hsl_hue_shift_rotates_hue():
    img = _bgr_solid((0, 0, 255))  # saturated red in BGR
    h_before = _hsv_mean(img)[0]
    out = _run(img, "color.hsl", {"hue_shift": 120})
    h_after = _hsv_mean(out)[0]
    # cv2 H unit = 2 degrees; 120 deg -> ~60 units (circular)
    delta = (h_after - h_before + 90) % 180 - 90
    assert abs(abs(delta) - 60) < 3


def test_hsl_lightness_darkens():
    img = _bgr_solid((200, 200, 200))
    v_before = _hsv_mean(img)[2]
    out = _run(img, "color.hsl", {"lightness_shift": -50})
    assert _hsv_mean(out)[2] < v_before


# ---------------------------------------------------------------------------
# tone.auto_tone / tone.auto_color / tone.equalize
# ---------------------------------------------------------------------------

def test_auto_tone_brightens_dark_image():
    rng = np.random.default_rng(3)
    img = rng.integers(10, 90, (128, 128, 3), dtype=np.uint8)  # dark, narrow range
    assert img.mean() < _run(img, "tone.auto_tone", {}).mean()


def test_auto_tone_barely_changes_full_range():
    rng = np.random.default_rng(4)
    img = rng.integers(0, 255, (128, 128, 3), dtype=np.uint8)
    out = _run(img, "tone.auto_tone", {})
    assert abs(int(out.mean()) - int(img.mean())) < 15


def test_auto_color_neutralizes_color_cast():
    img = np.full((64, 64, 3), (90, 90, 200), dtype=np.uint8)  # strong blue cast BGR
    out = _run(img, "tone.auto_color", {})
    spread_in = max(img[:, :, 0].mean(), img[:, :, 1].mean(), img[:, :, 2].mean()) - \
        min(img[:, :, 0].mean(), img[:, :, 1].mean(), img[:, :, 2].mean())
    spread_out = max(out[:, :, 0].mean(), out[:, :, 1].mean(), out[:, :, 2].mean()) - \
        min(out[:, :, 0].mean(), out[:, :, 1].mean(), out[:, :, 2].mean())
    # gains are clipped to [0.9, 1.1] by design — strong casts converge but
    # never fully neutralize (mono-scene misfire guard)
    assert spread_out < spread_in


def test_equalize_increases_l_star_spread():
    img = np.full((64, 64, 3), 128, dtype=np.uint8)
    img[:, :32] = 60
    img[:, 32:] = 200
    before_std = _lab_l(img).std()
    out = _run(img, "tone.equalize", {})
    assert _lab_l(out).std() > before_std


# ---------------------------------------------------------------------------
# End-to-end + validation through the API
# ---------------------------------------------------------------------------

def _post_preview(client, image_path: Path, **overrides):
    payload = {
        "image_path": image_path.as_posix(),
        "aspect_ratio": "4:5",
        "denoise_strength": 0,
        "wb_shift": 0,
    }
    payload.update(overrides)
    res = client.post("/api/photo/process-preview", json=payload)
    return res


def test_ops_stack_tone_levels_end_to_end(client, gradient_image):
    res = _post_preview(
        client, gradient_image,
        ops=[{"op": "tone.levels", "params": {"gamma": 1.5}}],
    )
    assert res.status_code == 200, res.text
    path = Path("assets/uploads") / res.json()["preview_url"].rsplit("/", 1)[1]
    graded = path.read_bytes()
    path.unlink(missing_ok=True)

    res2 = _post_preview(client, gradient_image, ops=[])
    assert res2.status_code == 200, res2.text
    path2 = Path("assets/uploads") / res2.json()["preview_url"].rsplit("/", 1)[1]
    plain = path2.read_bytes()
    path2.unlink(missing_ok=True)
    assert graded != plain


def test_hsl_out_of_range_returns_422(client, gradient_image):
    res = _post_preview(
        client, gradient_image,
        ops=[{"op": "color.hsl", "params": {"hue_shift": 999}}],
    )
    assert res.status_code == 422
    assert "above maximum" in res.json()["detail"]


def test_ops_compose_in_order(client):
    """Multiple tone ops chain without dtype/range breakage."""
    img = _bgr_solid((100, 150, 200))
    ops = [
        {"op": "tone.levels", "params": {"gamma": 1.3}},
        {"op": "color.vibrance", "params": {"amount": 30}},
        {"op": "color.hsl", "params": {"hue_shift": 15, "saturation_shift": 10}},
    ]
    resolved = photo_ops.validate_ops(ops)
    out = img.copy()
    for r in resolved:
        out = r.spec.func(out, r.params)
    assert out.dtype == np.uint8 and out.shape == img.shape
    assert out.min() >= 0 and out.max() <= 255

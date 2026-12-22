"""Plan 050: photo-op registry, executor contract, catalog, legacy parity."""
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from main import app
from services import photo_ops


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
UPLOADS = Path("assets/uploads")


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


@pytest.fixture
def nonuniform_image():
    """Deterministic non-uniform lossless image inside the upload root."""
    UPLOADS.mkdir(parents=True, exist_ok=True)
    path = UPLOADS / f"test_ops_src_{uuid4().hex}.png"
    rng = np.random.default_rng(7)
    arr = rng.integers(35, 220, (1600, 1200, 3), dtype=np.uint8)
    Image.fromarray(arr, mode="RGB").save(path, format="PNG")
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def _uploaded_file_from_url(url: str) -> Path:
    assert url.startswith("/assets/uploads/")
    return UPLOADS / url.rsplit("/", 1)[1]


def _post_process(client, image_path: Path, **overrides):
    payload = {
        "image_path": image_path.as_posix(),
        "aspect_ratio": "4:5",
        "denoise_strength": 0,
        "wb_shift": 0,
    }
    payload.update(overrides)
    res = client.post("/api/photo/process-preview", json=payload)
    assert res.status_code == 200, res.text
    path = _uploaded_file_from_url(res.json()["preview_url"])
    # preview filenames can collide across requests — capture bytes now
    return path, path.read_bytes()


def _clean(*paths):
    for p in paths:
        if p is not None:
            p.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

def test_catalog_exposes_core_ops_with_calibration_metadata(client):
    res = client.get("/api/photo/ops")
    assert res.status_code == 200, res.text
    ops = {o["id"]: o for o in res.json()["ops"]}
    assert {"denoise.fastnlm", "color.wb_clahe", "enhance.unsharp"} <= set(ops)

    wb_clahe = ops["color.wb_clahe"]
    assert wb_clahe["stage"] == "enhancement"
    clip = wb_clahe["params"]["clahe_clip"]
    assert clip["type"] == "number"
    assert clip["max"] == 3.0  # plan-045 cap is encoded in the catalog
    assert clip["recommended"] == [1.0, 2.0]
    assert "degraduje" in clip["note_pl"]


def test_registry_auto_discovery_registers_modules():
    # auto-discovery: later lanes (051/052) add ops — assert the 050 core set
    # is present, not that the registry is exclusive to it
    assert {"denoise.fastnlm", "color.wb_clahe", "enhance.unsharp"} <= set(
        photo_ops.REGISTRY
    )
    core_stages = {
        k: s.stage
        for k, s in photo_ops.REGISTRY.items()
        if k in {"denoise.fastnlm", "color.wb_clahe", "enhance.unsharp"}
    }
    assert set(core_stages.values()) == {"enhancement"}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def test_validate_ops_rejects_unknown_op():
    with pytest.raises(ValueError, match="unknown photo op"):
        photo_ops.validate_ops([{"op": "nope.op", "params": {}}])


def test_validate_ops_rejects_unknown_param_and_bad_range():
    with pytest.raises(ValueError, match="unknown params"):
        photo_ops.validate_ops([{"op": "enhance.unsharp", "params": {"bogus": 1}}])
    with pytest.raises(ValueError, match="above maximum"):
        photo_ops.validate_ops(
            [{"op": "enhance.unsharp", "params": {"amount": 9.9}}]
        )


def test_validate_ops_merges_defaults_and_skips_disabled():
    resolved = photo_ops.validate_ops(
        [
            {"op": "denoise.fastnlm", "enabled": False, "params": {"strength": 9}},
            {"op": "enhance.unsharp", "params": {}},
        ]
    )
    assert len(resolved) == 1
    assert resolved[0].spec.id == "enhance.unsharp"
    assert resolved[0].params["amount"] == pytest.approx(0.6)  # catalog default


# ---------------------------------------------------------------------------
# Executor stages
# ---------------------------------------------------------------------------

def test_run_photo_ops_stage_filter_geometry_only():
    rng = np.random.default_rng(1)
    img = rng.integers(0, 255, (400, 300, 3), dtype=np.uint8)
    ops = photo_ops.legacy_ops(
        denoise_strength=0, wb_shift=0, clahe_clip=1.0,
        apply_clahe=False, sharpen_amount=0.0,
    )
    full = photo_ops.run_photo_ops(img.copy(), ops, ratio=(4, 5))
    geo = photo_ops.run_photo_ops(
        img.copy(), ops, ratio=(4, 5), stages=("geometry",)
    )
    assert geo.shape == full.shape
    # Geometry-stage output must equal a crop-only run — proves no
    # enhancement op leaks into the "before" stage.
    crop_only = photo_ops.run_photo_ops(img.copy(), [], ratio=(4, 5))
    assert np.array_equal(geo, crop_only)
    assert geo.size > 0


def test_run_photo_ops_rejects_unknown_stage():
    with pytest.raises(ValueError, match="unknown op stages"):
        photo_ops.run_photo_ops(
            np.zeros((10, 10, 3), np.uint8), [], ratio=(1, 1), stages=("bogus",)
        )


# ---------------------------------------------------------------------------
# API contract: legacy ≡ ops pixel-identity + ops[] path
# ---------------------------------------------------------------------------

def test_process_preview_ops_stack_matches_legacy(client, nonuniform_image):
    """Same effective params via flat fields vs explicit ops[] must produce
    pixel-identical output (regression guard for the migration)."""
    legacy_path, legacy_bytes = _post_process(
        client, nonuniform_image,
        denoise_strength=0, wb_shift=10, clahe_clip=2.0,
        apply_clahe=True, sharpen_amount=0.8,
    )
    ops_path, ops_bytes = _post_process(
        client, nonuniform_image,
        ops=[
            {"op": "denoise.fastnlm", "params": {"strength": 0}},
            {"op": "color.wb_clahe", "params": {
                "wb_shift": 10, "clahe_clip": 2.0, "apply_clahe": True}},
            {"op": "enhance.unsharp", "params": {"amount": 0.8}},
        ],
    )
    try:
        assert legacy_bytes == ops_bytes
    finally:
        _clean(legacy_path, ops_path)


def test_process_preview_unknown_op_returns_422(client, nonuniform_image):
    res = client.post("/api/photo/process-preview", json={
        "image_path": nonuniform_image.as_posix(),
        "aspect_ratio": "4:5",
        "ops": [{"op": "bogus.op", "params": {}}],
    })
    assert res.status_code == 422
    assert "unknown photo op" in res.json()["detail"]


def test_process_preview_out_of_range_param_returns_422(client, nonuniform_image):
    res = client.post("/api/photo/process-preview", json={
        "image_path": nonuniform_image.as_posix(),
        "aspect_ratio": "4:5",
        "ops": [{"op": "enhance.unsharp", "params": {"amount": 99.0}}],
    })
    assert res.status_code == 422
    assert "above maximum" in res.json()["detail"]


def test_process_preview_disabled_op_skipped(client, nonuniform_image):
    enabled_path, enabled = _post_process(
        client, nonuniform_image,
        ops=[{"op": "enhance.unsharp", "params": {"amount": 1.5}}],
    )
    disabled_path, disabled = _post_process(
        client, nonuniform_image,
        ops=[{"op": "enhance.unsharp", "enabled": False,
              "params": {"amount": 1.5}}],
    )
    # preview filenames can collide — bytes are captured per request
    assert disabled != enabled
    _clean(enabled_path, disabled_path)


def test_detail_preview_before_is_geometry_only(client, nonuniform_image):
    """'Before' must show framing+geometry, never enhancement: with a strong
    op stack the before/after pair still differs, and a second request with
    enhancement disabled yields identical before images."""
    stack = [{"op": "enhance.unsharp", "params": {"amount": 2.0}}]
    _, before1, before1_bytes, after1, after1_bytes = _detail(
        client, nonuniform_image, ops=stack
    )
    _, before2, before2_bytes, after2, after2_bytes = _detail(
        client, nonuniform_image,
        ops=[{"op": "enhance.unsharp", "enabled": False,
              "params": {"amount": 2.0}}],
    )
    try:
        assert before1_bytes == before2_bytes  # same "before"
        assert after1_bytes != after2_bytes    # different "after"
    finally:
        _clean(before1, after1, before2, after2)


def _detail(client, image_path: Path, **overrides):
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
    # filenames can collide — capture bytes while the files are fresh
    return data, before, before.read_bytes(), after, after.read_bytes()


def test_auto_plan_returns_suggested_ops(client, nonuniform_image):
    res = client.post("/api/photo/auto-plan", json={
        "image_path": nonuniform_image.as_posix(),
        "aspect_ratio": "4:5",
    })
    assert res.status_code == 200, res.text
    plan = res.json()["plan"]
    ops = plan.get("suggested_ops")
    assert isinstance(ops, list) and len(ops) == 3
    ids = [o["op"] for o in ops]
    assert ids == ["denoise.fastnlm", "color.wb_clahe", "enhance.unsharp"]

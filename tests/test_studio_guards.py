from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from main import app


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


@pytest.fixture
def studio_image():
    """Creates one small lossless image in the upload root and cleans it up."""
    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    path = uploads / f"test_studio_guard_{uuid4().hex}.png"
    Image.new("RGB", (320, 240), (70, 110, 150)).save(path, format="PNG")
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)
        (uploads / f"{path.stem}.plan.json").unlink(missing_ok=True)


def test_photo_process_rejects_clahe_above_3(client, studio_image):
    payload = {
        "image_path": studio_image.as_posix(),
        "clahe_clip": 3.5,
        "aspect_ratio": "4:5",
    }
    rejected = client.post("/api/photo/process-preview", json=payload)
    assert rejected.status_code == 422

    payload["clahe_clip"] = 3.0
    accepted = client.post("/api/photo/process-preview", json=payload)
    assert accepted.status_code == 200
    preview_path = Path(accepted.json()["preview_path"])
    preview_path.unlink(missing_ok=True)


def test_auto_plan_clahe_never_exceeds_cap(client):
    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    dark_path = uploads / f"test_dark_auto_plan_{uuid4().hex}.png"
    # Pure black gives l_mean far below the threshold where the pre-cap formula
    # emitted 4.0+, making the calibrated 3.0 ceiling observable exactly.
    Image.new("RGB", (320, 240), (0, 0, 0)).save(dark_path, format="PNG")
    sidecar = uploads / f"{dark_path.stem}.plan.json"
    try:
        res = client.post("/api/photo/auto-plan", json={
            "image_path": dark_path.as_posix(),
            "aspect_ratio": "4:5",
        })
        assert res.status_code == 200
        plan = res.json()["plan"]
        assert plan["apply_clahe"] is True
        assert plan["clahe_clip_limit"] <= 3.0
        assert plan["clahe_clip_limit"] == 3.0
    finally:
        dark_path.unlink(missing_ok=True)
        sidecar.unlink(missing_ok=True)

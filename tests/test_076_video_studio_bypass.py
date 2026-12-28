"""Plan 076: video Studio bypass and photo endpoint guards."""
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from main import app

LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


def _upload_file(name: str) -> Path:
    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    return uploads / name


def _assert_no_filesystem_path_leak(detail: str):
    normalized = detail.replace("\\", "/").lower()
    cwd = str(Path.cwd()).replace("\\", "/").lower()
    assert cwd not in normalized
    assert "assets/uploads" not in normalized
    assert "cannot identify image file" not in normalized


def test_photo_endpoints_reject_video_cleanly_without_path_leak(client):
    video_path = _upload_file(f"test_076_video_{uuid4().hex}.mp4")
    video_path.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41")
    payload = {"image_path": video_path.as_posix(), "aspect_ratio": "4:5"}
    endpoints = [
        "/api/photo/process-final",
        "/api/photo/process-preview",
        "/api/photo/detail-preview",
        "/api/photo/auto-plan",
    ]
    try:
        for endpoint in endpoints:
            res = client.post(endpoint, json=payload)
            assert res.status_code == 400, f"{endpoint} accepted a video file: {res.text}"
            detail = res.json().get("detail", "")
            assert isinstance(detail, str)
            assert "wideo" in detail.lower()
            assert "obróbki" in detail.lower()
            _assert_no_filesystem_path_leak(detail)
    finally:
        video_path.unlink(missing_ok=True)


def test_photo_endpoint_corrupt_image_does_not_leak_path(client):
    corrupt_path = _upload_file(f"test_076_corrupt_{uuid4().hex}.jpg")
    corrupt_path.write_bytes(b"not a real jpeg payload")
    try:
        res = client.post("/api/photo/process-final", json={
            "image_path": corrupt_path.as_posix(),
            "aspect_ratio": "4:5",
        })
        assert res.status_code == 400
        detail = res.json().get("detail", "")
        assert isinstance(detail, str)
        assert "nie udało się odczytać" in detail.lower()
        assert corrupt_path.name not in detail
        _assert_no_filesystem_path_leak(detail)
    finally:
        corrupt_path.unlink(missing_ok=True)


def test_frontend_video_bypass_contract():
    app_js = (ROOT / "frontend/js/app.js").read_text(encoding="utf-8")
    index_html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")

    assert "const isUploadedVideo = computed(() => isVideoPath(uploadedImagePath.value));" in app_js
    assert "const uploadedVideoUrl = computed(() =>" in app_js

    setup_return = app_js[app_js.rfind("    return {"):]
    assert "      isUploadedVideo," in setup_return
    assert "      uploadedVideoUrl," in setup_return

    for function_name in (
        "processPhotoPreview",
        "refreshDetailPreview",
        "openDetailPreview",
        "applyAutoPlan",
    ):
        start = app_js.index(f"const {function_name} = async")
        prefix = app_js[start:start + 260]
        assert "if (!uploadedImagePath.value || isUploadedVideo.value) return;" in prefix

    use_start = app_js.index("const useProcessedPhoto = async")
    video_guard = app_js.index("if (isUploadedVideo.value)", use_start)
    process_final = app_js.index("'/api/photo/process-final'", use_start)
    assert video_guard < process_final
    assert "const saveRes = await putPostUpdate(postId" in app_js[use_start:process_final]
    put_start = app_js.index("const putPostUpdate = async")
    put_body = app_js[put_start:put_start + 1000]
    assert "apiFetch(`/api/posts/${postId}`" in put_body
    assert "method: 'PUT'" in put_body

    assert 'data-testid="studio-video-preview"' in index_html
    assert '<video' in index_html
    assert index_html.index('data-testid="studio-video-preview"') < index_html.index('Ciemnia gotowa do pracy')

    node = shutil.which("node")
    if node:
        result = subprocess.run(
            [node, "--check", "frontend/js/app.js"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr or result.stdout

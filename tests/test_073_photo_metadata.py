"""Plan 073: lossless EXIF/GPS/XMP/IPTC strip on ingest."""
import io
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin

from core.media_metadata import strip_image_metadata, strip_image_metadata_bytes
from main import app


LOCAL_CLIENT_HEADERS = {"X-Insta-Manager-Client": "local-ui"}
UPLOADS = Path("assets/uploads")

GPS_IFD = {1: "N", 2: (52.0, 13.0, 0.0), 3: "E", 4: (21.0, 2.0, 0.0)}


@pytest.fixture
def client():
    return TestClient(app, headers=LOCAL_CLIENT_HEADERS)


def _gps_exif(orientation=None) -> Image.Exif:
    ex = Image.Exif()
    if orientation is not None:
        ex[0x0112] = orientation
    ex[0x8825] = dict(GPS_IFD)
    return ex


def _noise_array(seed=0, shape=(48, 64, 3)):
    return np.random.default_rng(seed).integers(0, 255, shape, dtype=np.uint8)


def _gps_jpeg_bytes(seed=0, orientation=6):
    arr = _noise_array(seed)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG", exif=_gps_exif(orientation), quality=92)
    return arr, buf.getvalue()


def _pil_gps(img) -> dict:
    return dict(img.getexif().get_ifd(0x8825))


# ---------------------------------------------------------------------------
# Unit tests: the stripper itself
# ---------------------------------------------------------------------------

def test_strip_jpeg_removes_gps_keeps_orientation_and_pixels(tmp_path):
    arr, data = _gps_jpeg_bytes(seed=1, orientation=6)
    path = tmp_path / "photo.jpg"
    path.write_bytes(data)

    assert strip_image_metadata(path) is True
    stripped = path.read_bytes()

    img = Image.open(io.BytesIO(stripped))
    exif = img.getexif()
    assert dict(exif.get_ifd(0x8825)) == {}, "GPS IFD must be gone"
    assert exif.get(0x0112) == 6, "Orientation must survive lossless strip"
    assert b"http://ns.adobe.com/xap" not in stripped
    assert np.array_equal(np.array(img), np.array(Image.open(io.BytesIO(data)))), (
        "decoded pixels must be byte-identical (lossless)"
    )


def test_strip_jpeg_drops_orientation1_entirely(tmp_path):
    arr, data = _gps_jpeg_bytes(seed=2, orientation=1)
    path = tmp_path / "photo.jpg"
    path.write_bytes(data)

    assert strip_image_metadata(path) is True
    img = Image.open(io.BytesIO(path.read_bytes()))
    assert img.getexif().get(0x0112) is None
    assert dict(img.getexif().get_ifd(0x8825)) == {}
    assert np.array_equal(np.array(img), np.array(Image.open(io.BytesIO(data))))


def test_strip_clean_jpeg_is_untouched(tmp_path):
    buf = io.BytesIO()
    Image.fromarray(_noise_array(seed=3)).save(buf, format="JPEG", quality=90)
    data = buf.getvalue()
    path = tmp_path / "clean.jpg"
    path.write_bytes(data)

    assert strip_image_metadata(path) is False
    assert path.read_bytes() == data


def test_strip_png_removes_text_and_exif_keeps_pixels(tmp_path):
    arr = _noise_array(seed=4)
    meta = PngImagePlugin.PngInfo()
    meta.add_text("Comment", "secret location note")
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG", pnginfo=meta, exif=_gps_exif())
    data = buf.getvalue()
    path = tmp_path / "photo.png"
    path.write_bytes(data)

    assert strip_image_metadata(path) is True
    img = Image.open(io.BytesIO(path.read_bytes()))
    assert list(img.text.keys()) == []
    assert dict(img.getexif().get_ifd(0x8825)) == {}
    assert np.array_equal(np.array(img.convert("RGB")), arr)


def test_strip_webp_removes_exif_keeps_pixels(tmp_path):
    arr = _noise_array(seed=5)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="WEBP", exif=_gps_exif())
    data = buf.getvalue()
    path = tmp_path / "photo.webp"
    path.write_bytes(data)

    assert strip_image_metadata(path) is True
    stripped = path.read_bytes()
    img = Image.open(io.BytesIO(stripped))
    assert dict(img.getexif().get_ifd(0x8825)) == {}
    assert np.array_equal(np.array(img), np.array(Image.open(io.BytesIO(data))))
    # VP8X flags must not claim EXIF/XMP chunks that no longer exist.
    assert b"EXIF" not in stripped and b"XMP " not in stripped


def test_strip_unsupported_or_malformed_returns_false(tmp_path):
    path = tmp_path / "notanimage.jpg"
    path.write_bytes(b"this is not an image at all")
    before = path.read_bytes()
    assert strip_image_metadata(path) is False
    assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# Scrubber script
# ---------------------------------------------------------------------------

def test_scrubber_dry_run_then_real_run(tmp_path):
    arr, data = _gps_jpeg_bytes(seed=6, orientation=6)
    target = tmp_path / "photo_test.jpg"
    target.write_bytes(data)
    repo = Path(__file__).resolve().parent.parent
    script = repo / "scripts" / "strip_upload_metadata.py"

    dry = subprocess.run(
        [sys.executable, str(script), "--dry-run", "--dir", str(tmp_path)],
        capture_output=True, text=True, cwd=repo,
    )
    assert dry.returncode == 0
    assert "stripped=1" in dry.stdout and "dry-run" in dry.stdout
    assert target.read_bytes() == data, "dry-run must not write"

    real = subprocess.run(
        [sys.executable, str(script), "--dir", str(tmp_path)],
        capture_output=True, text=True, cwd=repo,
    )
    assert real.returncode == 0
    assert "stripped=1" in real.stdout and "dry-run" not in real.stdout
    img = Image.open(target)
    assert dict(img.getexif().get_ifd(0x8825)) == {}

    again = subprocess.run(
        [sys.executable, str(script), "--dir", str(tmp_path)],
        capture_output=True, text=True, cwd=repo,
    )
    assert "stripped=0 clean=1" in again.stdout


# ---------------------------------------------------------------------------
# API acceptance: upload -> process-final carries no location data
# ---------------------------------------------------------------------------

def test_upload_api_strips_gps_and_preserves_orientation_and_pixels(client):
    arr, data = _gps_jpeg_bytes(seed=7, orientation=6)
    produced = []
    try:
        res = client.post(
            "/api/photo/upload",
            files={"file": ("gps_test.jpg", data, "image/jpeg")},
        )
        assert res.status_code == 200, res.text
        file_path = res.json()["file_path"]
        disk = Path(file_path)
        produced.append(disk)

        img = Image.open(disk)
        assert dict(img.getexif().get_ifd(0x8825)) == {}, "uploaded file must not keep GPS"
        assert img.getexif().get(0x0112) == 6, "orientation must survive"
        assert b"http://ns.adobe.com/xap" not in disk.read_bytes()
        assert np.array_equal(np.array(img), np.array(Image.open(io.BytesIO(data))))
    finally:
        for p in produced:
            p.unlink(missing_ok=True)


def test_upload_then_process_final_output_has_no_exif(client):
    arr, data = _gps_jpeg_bytes(seed=8, orientation=1)
    produced = []
    try:
        res = client.post(
            "/api/photo/upload",
            files={"file": ("gps_test.jpg", data, "image/jpeg")},
        )
        assert res.status_code == 200, res.text
        file_path = res.json()["file_path"]
        produced.append(Path(file_path))

        res2 = client.post("/api/photo/process-final", json={
            "image_path": file_path,
            "aspect_ratio": "4:5",
            "denoise_strength": 0,
        })
        assert res2.status_code == 200, res2.text
        out = Path(res2.json()["file_path"])
        produced.append(out)

        with Image.open(out) as out_img:
            assert dict(out_img.getexif()) == {}, "process-final output must be EXIF-free"
        assert b"Exif\x00\x00" not in out.read_bytes()
    finally:
        for p in produced:
            p.unlink(missing_ok=True)

"""Plan 078: Carousel-aware video preflight validation unit tests."""
from pathlib import Path
import pytest
from PIL import Image

from core.media_validator import validate_media_for_instagram


@pytest.fixture
def temp_uploads_dir():
    uploads = Path("assets/uploads")
    uploads.mkdir(parents=True, exist_ok=True)
    return uploads


def _make_temp_image(uploads: Path, width: int, height: int, suffix: str = ".jpg") -> str:
    path = uploads / f"test_078_{width}x{height}_{suffix}"
    Image.new("RGB", (width, height), (100, 150, 200)).save(path, format="JPEG")
    return str(path)


def _make_temp_video(uploads: Path, name: str = "test.mp4") -> str:
    path = uploads / f"test_078_{name}"
    path.write_bytes(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 100)
    return str(path)


def test_standalone_reel_keeps_916_warning_and_900s_cap(temp_uploads_dir, monkeypatch):
    video_path = _make_temp_video(temp_uploads_dir, "standalone.mp4")
    try:
        def mock_probe(path):
            return {
                "ftyp_major_brand": "isom",
                "duration_s": 120.0,
                "width": 1080,
                "height": 1350, # 4:5 instead of 9:16
                "video_codec": "h264",
                "audio_codec": "aac",
            }
        monkeypatch.setattr("core.media_validator._probe_video_file", mock_probe)

        res = validate_media_for_instagram([video_path], publish_targets=["instagram"])
        assert res["ok"] is True
        assert any("not 9:16 vertical" in w for w in res["warnings"])

        # Test 900s cap vs over 900s
        def mock_probe_long(path):
            p = mock_probe(path)
            p["duration_s"] = 950.0
            return p
        monkeypatch.setattr("core.media_validator._probe_video_file", mock_probe_long)
        res_long = validate_media_for_instagram([video_path], publish_targets=["instagram"])
        assert res_long["ok"] is False
        assert any("3-900s" in b for b in res_long["blocking_issues"])
    finally:
        Path(video_path).unlink(missing_ok=True)


def test_mixed_carousel_4x5_video_and_photo_has_no_916_warning(temp_uploads_dir, monkeypatch):
    video_path = _make_temp_video(temp_uploads_dir, "carousel_vid.mp4")
    image_path = _make_temp_image(temp_uploads_dir, 1080, 1350, ".jpg")
    try:
        def mock_probe(path):
            return {
                "ftyp_major_brand": "isom",
                "duration_s": 7.5,
                "width": 1080,
                "height": 1350,
                "video_codec": "h264",
                "audio_codec": "aac",
            }
        monkeypatch.setattr("core.media_validator._probe_video_file", mock_probe)

        res = validate_media_for_instagram([video_path, image_path], publish_targets=["instagram"])
        assert res["ok"] is True
        assert res["blocking_issues"] == []
        assert res["warnings"] == []
    finally:
        Path(video_path).unlink(missing_ok=True)
        Path(image_path).unlink(missing_ok=True)


def test_carousel_video_over_60s_is_blocking(temp_uploads_dir, monkeypatch):
    video_path = _make_temp_video(temp_uploads_dir, "carousel_long.mp4")
    image_path = _make_temp_image(temp_uploads_dir, 1080, 1350, ".jpg")
    try:
        def mock_probe(path):
            return {
                "ftyp_major_brand": "isom",
                "duration_s": 65.0,
                "width": 1080,
                "height": 1350,
                "video_codec": "h264",
                "audio_codec": "aac",
            }
        monkeypatch.setattr("core.media_validator._probe_video_file", mock_probe)

        res = validate_media_for_instagram([video_path, image_path], publish_targets=["instagram"])
        assert res["ok"] is False
        assert any("3-60s (carousel)" in b for b in res["blocking_issues"])
    finally:
        Path(video_path).unlink(missing_ok=True)
        Path(image_path).unlink(missing_ok=True)


def test_carousel_916_video_with_4x5_photo_warns_aspect_mismatch(temp_uploads_dir, monkeypatch):
    video_path = _make_temp_video(temp_uploads_dir, "carousel_916.mp4")
    image_path = _make_temp_image(temp_uploads_dir, 1080, 1350, ".jpg")
    try:
        def mock_probe(path):
            return {
                "ftyp_major_brand": "isom",
                "duration_s": 7.5,
                "width": 1080,
                "height": 1920, # 9:16
                "video_codec": "h264",
                "audio_codec": "aac",
            }
        monkeypatch.setattr("core.media_validator._probe_video_file", mock_probe)

        res = validate_media_for_instagram([video_path, image_path], publish_targets=["instagram"])
        assert res["ok"] is True
        warnings_str = " ".join(res["warnings"])
        assert "outside the standard 4:5-1.91:1 feed range" in warnings_str
        assert "differs from slide 1" in warnings_str
    finally:
        Path(video_path).unlink(missing_ok=True)
        Path(image_path).unlink(missing_ok=True)


def test_odd_video_dimensions_emit_even_dimension_warning(temp_uploads_dir, monkeypatch):
    video_path = _make_temp_video(temp_uploads_dir, "carousel_odd.mp4")
    image_path = _make_temp_image(temp_uploads_dir, 1080, 1350, ".jpg")
    try:
        def mock_probe(path):
            return {
                "ftyp_major_brand": "isom",
                "duration_s": 7.5,
                "width": 1081, # odd width
                "height": 1350,
                "video_codec": "h264",
                "audio_codec": "aac",
            }
        monkeypatch.setattr("core.media_validator._probe_video_file", mock_probe)

        res = validate_media_for_instagram([video_path, image_path], publish_targets=["instagram"])
        assert res["ok"] is True
        warnings_str = " ".join(res["warnings"])
        assert "odd pixel count" in warnings_str
        assert "not 9:16 vertical" not in warnings_str
    finally:
        Path(video_path).unlink(missing_ok=True)
        Path(image_path).unlink(missing_ok=True)

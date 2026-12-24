"""
Media path containment and Instagram media validation helpers.

These helpers are deliberately boring: local files only, known image/video
formats only, and enough binary inspection to catch script files wearing a
media extension before they reach the publish pipeline.
"""
from __future__ import annotations

import os
import struct
import warnings
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from PIL import Image

ALLOWED_MEDIA_ROOTS = ("assets/uploads", "assets/covers", "exports")

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v"}
ALLOWED_UPLOAD_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}
VALID_FTYP_BRANDS = {b"isom", b"mp41", b"mp42", b"avc1", b"qt  ", b"M4V "}

MAX_IMAGE_PIXELS = 50_000_000
MAX_IMAGE_FILE_BYTES = 8 * 1024 * 1024
MAX_VIDEO_FILE_BYTES = 250 * 1024 * 1024
MIN_IMAGE_WIDTH = 320
MIN_IMAGE_ASPECT = 0.79
MAX_IMAGE_ASPECT = 1.92
MAX_CAROUSEL_ITEMS = 10
KNOWN_PUBLISH_TARGETS = frozenset({"instagram", "facebook", "threads"})
MIN_VIDEO_DURATION_S = 3.0
MAX_VIDEO_DURATION_S = 900.0
MAX_CAROUSEL_VIDEO_DURATION_S = 60.0
CAROUSEL_ASPECT_TOLERANCE = 0.05

Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


def _configured_export_roots() -> List[str]:
    configured = []
    for env_key in ("EXPORTS_DIR", "PUBLISHER_EXPORT_DIR"):
        value = os.getenv(env_key, "").strip()
        if value:
            configured.append(value)
    return configured or [ALLOWED_MEDIA_ROOTS[2]]


def _resolve_root(raw_root: str) -> Path:
    root = Path(raw_root)
    if not root.is_absolute():
        root = Path.cwd() / root
    return root.resolve()


def allowed_media_roots() -> Tuple[Path, ...]:
    """Returns the currently configured canonical media roots."""
    raw_roots = [ALLOWED_MEDIA_ROOTS[0], ALLOWED_MEDIA_ROOTS[1], *_configured_export_roots()]
    resolved: List[Path] = []
    seen = set()
    for raw_root in raw_roots:
        root = _resolve_root(raw_root)
        key = str(root).casefold()
        if key not in seen:
            seen.add(key)
            resolved.append(root)
    return tuple(resolved)


def resolve_safe_media_path(raw_path: str) -> Path:
    """
    Resolves a local media path and proves that it stays inside a media root.

    Web-style application paths such as '/assets/uploads/x.jpg' are treated as
    application-relative. Anything outside the roots, parent-directory jumps,
    URLs, and null bytes are rejected with ValueError.
    """
    if not isinstance(raw_path, str):
        raise ValueError("Media path must be a string")
    value = raw_path.strip()
    if not value:
        raise ValueError("Media path is empty")
    if "\x00" in value:
        raise ValueError("Media path contains a null byte")
    if value.startswith(("\\\\", "//")):
        raise ValueError("UNC media paths are not allowed")

    lowered = value.lower()
    if lowered.startswith(("http://", "https://", "file://")) or "://" in lowered:
        raise ValueError("External media URLs are not allowed")

    # Browser/URL-style media paths are common in this app ('/assets/...').
    # Treat exactly one leading slash as app-relative; UNC paths stay untouched.
    if (value.startswith("/") and not value.startswith("//")) or (
        value.startswith("\\") and not value.startswith("\\\\")
    ):
        value = value[1:]

    candidate = Path(value)
    if any(part == ".." for part in candidate.parts):
        raise ValueError("Media path must not contain parent-directory segments")
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate

    norm_str = os.path.normpath(str(candidate))
    matched_root: Optional[Path] = None
    for root in allowed_media_roots():
        root_str = os.path.normpath(str(root))
        if norm_str == root_str or norm_str.startswith(root_str + os.sep):
            matched_root = root
            break
    if matched_root is None:
        raise ValueError("Media path is outside allowed media roots")

    try:
        resolved = Path(os.path.realpath(norm_str))
    except (OSError, RuntimeError) as exc:
        raise ValueError("Media path cannot be resolved safely") from exc

    resolved_root_str = os.path.realpath(str(matched_root))
    resolved_str = str(resolved)
    if resolved_str == resolved_root_str or resolved_str.startswith(resolved_root_str + os.sep):
        return resolved
    raise ValueError("Media path is outside allowed media roots")


def _inspect_image_bytes(content: bytes) -> Dict[str, Any]:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(content)) as probe:
                probe.verify()
            with Image.open(BytesIO(content)) as img:
                image_format = (img.format or "").upper()
                width, height = img.size
    except Exception as exc:
        raise ValueError("Invalid or unsupported image data") from exc

    if image_format not in ALLOWED_IMAGE_FORMATS:
        raise ValueError(f"Unsupported image format: {image_format or 'unknown'}")
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions are invalid")
    if width * height > MAX_IMAGE_PIXELS:
        raise ValueError(f"Image exceeds the {MAX_IMAGE_PIXELS} pixel safety cap")
    return {
        "format": image_format,
        "width": int(width),
        "height": int(height),
    }


def _ftyp_major_brand(header: bytes) -> Optional[str]:
    if len(header) < 12 or header[4:8] != b"ftyp":
        return None
    major = header[8:12]
    if major not in VALID_FTYP_BRANDS:
        return None
    return major.decode("latin-1")


def validate_uploaded_bytes(filename: str, content: bytes) -> Dict[str, Any]:
    """
    Validates an upload before it is written to disk.

    Invalid input raises ValueError. Valid input returns a small metadata dict
    that the upload endpoint can merge into its response.
    """
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("Uploaded filename is empty")
    if "\x00" in filename:
        raise ValueError("Uploaded filename contains a null byte")
    if not content:
        raise ValueError("Uploaded file is empty")

    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_UPLOAD_EXTENSIONS:
        raise ValueError(
            "Unsupported media extension. Allowed: .jpg, .jpeg, .png, .webp, .mp4, .mov, .m4v"
        )

    result: Dict[str, Any] = {
        "ok": True,
        "filename": filename,
        "extension": suffix,
        "size_bytes": len(content),
    }

    if suffix in IMAGE_EXTENSIONS:
        result["media_kind"] = "image"
        result.update(_inspect_image_bytes(content))
        return result

    if len(content) > MAX_VIDEO_FILE_BYTES:
        raise ValueError("Video file exceeds the 250 MB limit")
    major_brand = _ftyp_major_brand(content[:64])
    if major_brand is None:
        raise ValueError("Invalid MP4/MOV container: missing or unsupported ftyp box")
    result["media_kind"] = "video"
    result["container"] = "iso-bmff"
    result["ftyp_major_brand"] = major_brand
    return result


def _iter_boxes(data: bytes, start: int = 0, end: Optional[int] = None) -> Iterator[Tuple[bytes, int, int]]:
    """Yields (box_type, payload_start, payload_end) for ISO-BMFF boxes."""
    stop = len(data) if end is None else min(end, len(data))
    pos = start
    while pos + 8 <= stop:
        size = struct.unpack_from(">I", data, pos)[0]
        box_type = data[pos + 4 : pos + 8]
        header_size = 8
        if size == 1:
            if pos + 16 > stop:
                break
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header_size = 16
        elif size == 0:
            size = stop - pos
        if size < header_size or pos + size > stop:
            break
        yield box_type, pos + header_size, pos + size
        pos += size


_CONTAINER_BOXES = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf", b"udta"}


def _walk_boxes(data: bytes, start: int, end: int, depth: int = 0) -> Iterator[Tuple[bytes, int, int]]:
    if depth > 6:
        return
    for box_type, payload_start, payload_end in _iter_boxes(data, start, end):
        yield box_type, payload_start, payload_end
        if box_type in _CONTAINER_BOXES:
            yield from _walk_boxes(data, payload_start, payload_end, depth + 1)


def _parse_mvhd_duration(payload: bytes) -> Optional[float]:
    if len(payload) < 20:
        return None
    version = payload[0]
    try:
        if version == 1:
            if len(payload) < 32:
                return None
            timescale = struct.unpack_from(">I", payload, 20)[0]
            duration = struct.unpack_from(">Q", payload, 24)[0]
        else:
            timescale = struct.unpack_from(">I", payload, 12)[0]
            duration = struct.unpack_from(">I", payload, 16)[0]
    except struct.error:
        return None
    if timescale <= 0:
        return None
    return duration / float(timescale)


def _parse_tkhd_dimensions(payload: bytes) -> Tuple[Optional[int], Optional[int]]:
    if len(payload) < 8:
        return None, None
    try:
        width_raw, height_raw = struct.unpack_from(">II", payload, len(payload) - 8)
    except struct.error:
        return None, None
    width = int(round(width_raw / 65536.0))
    height = int(round(height_raw / 65536.0))
    return width, height


def _read_top_level_box(path: Path, wanted_type: bytes, max_payload_bytes: int = 64 * 1024 * 1024) -> Optional[bytes]:
    """Reads one small metadata box from a video without loading mdat."""
    with path.open("rb") as handle:
        handle.seek(0, 2)
        file_size = handle.tell()
        pos = 0
        while pos + 8 <= file_size:
            handle.seek(pos)
            header = handle.read(8)
            if len(header) < 8:
                break
            size = struct.unpack(">I", header[:4])[0]
            box_type = header[4:8]
            header_size = 8
            if size == 1:
                extended = handle.read(8)
                if len(extended) < 8:
                    break
                size = struct.unpack(">Q", extended)[0]
                header_size = 16
            elif size == 0:
                size = file_size - pos
            if size < header_size or pos + size > file_size:
                break
            if box_type == wanted_type:
                payload_size = size - header_size
                if payload_size > max_payload_bytes:
                    return None
                handle.seek(pos + header_size)
                return handle.read(payload_size)
            pos += size
    return None


def _probe_video_file(path: Path) -> Dict[str, Any]:
    with path.open("rb") as handle:
        header = handle.read(64)
    probe: Dict[str, Any] = {
        "ftyp_major_brand": _ftyp_major_brand(header),
        "duration_s": None,
        "width": None,
        "height": None,
    }

    moov = _read_top_level_box(path, b"moov")
    if not moov:
        return probe

    for box_type, payload_start, payload_end in _walk_boxes(moov, 0, len(moov)):
        payload = moov[payload_start:payload_end]
        if box_type == b"mvhd" and probe["duration_s"] is None:
            probe["duration_s"] = _parse_mvhd_duration(payload)
        elif box_type == b"tkhd":
            width, height = _parse_tkhd_dimensions(payload)
            if width and height:
                probe["width"] = width
                probe["height"] = height
    return probe


def _add_issue(item: Dict[str, Any], blocking_issues: List[str], message: str) -> None:
    item["ok"] = False
    item["issues"].append(message)
    blocking_issues.append(f"{item['path']}: {message}")


def _add_warning(item: Dict[str, Any], warnings: List[str], message: str) -> None:
    item["warnings"].append(message)
    warnings.append(f"{item['path']}: {message}")


def _validate_image_file(path: Path, item: Dict[str, Any], blocking_issues: List[str], warnings: List[str]) -> None:
    size_bytes = item["size_bytes"]
    if size_bytes > MAX_IMAGE_FILE_BYTES:
        _add_issue(item, blocking_issues, "image file exceeds the 8 MB Instagram limit")
        return

    try:
        metadata = _inspect_image_bytes(path.read_bytes())
    except (OSError, ValueError) as exc:
        _add_issue(item, blocking_issues, "image cannot be decoded safely")
        return

    item.update(metadata)
    width = int(metadata["width"])
    height = int(metadata["height"])
    if width < MIN_IMAGE_WIDTH:
        _add_issue(item, blocking_issues, f"image width {width}px is below the 320px minimum")

    aspect = width / float(height)
    item["aspect_ratio"] = round(aspect, 4)
    if aspect < MIN_IMAGE_ASPECT or aspect > MAX_IMAGE_ASPECT:
        _add_issue(
            item,
            blocking_issues,
            f"image aspect ratio {aspect:.2f} is outside the allowed 0.79-1.92 range",
        )

    if metadata["format"] != "JPEG":
        _add_warning(
            item,
            warnings,
            f"image format is {metadata['format']}, not JPEG; confirm conversion before publishing",
        )


def _validate_video_file(
    path: Path,
    item: Dict[str, Any],
    blocking_issues: List[str],
    warnings: List[str],
    *,
    is_carousel: bool = False,
) -> None:
    size_bytes = item["size_bytes"]
    if size_bytes > MAX_VIDEO_FILE_BYTES:
        _add_issue(item, blocking_issues, "video file exceeds the 250 MB Instagram limit")
        return

    try:
        probe = _probe_video_file(path)
    except OSError as exc:
        _add_issue(item, blocking_issues, "video cannot be read")
        return

    item.update({k: v for k, v in probe.items() if v is not None})
    if probe["ftyp_major_brand"] is None:
        _add_issue(item, blocking_issues, "video is not a valid MP4/MOV file (missing supported ftyp box)")

    duration = probe["duration_s"]
    max_duration = MAX_CAROUSEL_VIDEO_DURATION_S if is_carousel else MAX_VIDEO_DURATION_S
    if duration is not None:
        item["duration_s"] = round(duration, 3)
        if duration < MIN_VIDEO_DURATION_S or duration > max_duration:
            range_label = "3-60s (carousel)" if is_carousel else "3-900s"
            _add_issue(
                item,
                blocking_issues,
                f"video duration {duration:.1f}s is outside the allowed {range_label} range",
            )

    width = probe["width"]
    height = probe["height"]
    if width and height:
        aspect = width / float(height)
        item["aspect_ratio"] = round(aspect, 4)
        if width % 2 != 0 or height % 2 != 0:
            _add_warning(
                item,
                warnings,
                f"video dimensions {width}x{height} have odd pixel count; prefer even dimensions (e.g. 1080x1350)",
            )
        if is_carousel:
            if aspect < MIN_IMAGE_ASPECT or aspect > MAX_IMAGE_ASPECT:
                _add_warning(
                    item,
                    warnings,
                    f"carousel video aspect ratio {aspect:.2f} ({width}x{height}) is outside the standard 4:5-1.91:1 feed range",
                )
        else:
            if abs(aspect - (9.0 / 16.0)) > 0.02:
                _add_warning(
                    item,
                    warnings,
                    f"video dimensions {width}x{height} are not 9:16 vertical",
                )


def validate_media_for_instagram(
    media_paths: List[str],
    publish_targets: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Runs the local Instagram media preflight for images, carousels, and videos.

    This function reports instead of raising: every path problem lands in
    blocking_issues, while softer publishing concerns land in warnings.
    publish_targets controls whether media are mandatory: Instagram cannot
    publish without media and the Facebook Page publisher requires it too,
    while text-only cross-post targets such as Threads can. When media are
    supplied they are still validated with Instagram's
    strictest common denominator rules.
    """
    targets = set(publish_targets or ["instagram"])

    blocking_issues: List[str] = []
    warnings: List[str] = []
    items: List[Dict[str, Any]] = []
    paths = list(media_paths or [])
    is_carousel = len(paths) > 1

    unknown_targets = sorted(targets - KNOWN_PUBLISH_TARGETS)
    if unknown_targets:
        warnings.append(f"unknown publish targets ignored: {', '.join(unknown_targets)}")

    if not paths and ({"instagram", "facebook"} & targets):
        blocking_issues.append("no media files supplied")
    if len(paths) > MAX_CAROUSEL_ITEMS:
        blocking_issues.append(f"carousel has {len(paths)} items; Instagram allows at most 10")

    for index, raw_path in enumerate(paths):
        item: Dict[str, Any] = {
            "index": index,
            "path": raw_path,
            "ok": True,
            "issues": [],
            "warnings": [],
        }
        items.append(item)

        try:
            resolved = resolve_safe_media_path(raw_path)
        except ValueError as exc:
            _add_issue(item, blocking_issues, "invalid or disallowed media path")
            continue
        item["resolved_path"] = str(resolved)

        if not resolved.exists():
            _add_issue(item, blocking_issues, "media file does not exist")
            continue
        if not resolved.is_file():
            _add_issue(item, blocking_issues, "media path is not a file")
            continue

        try:
            size_bytes = resolved.stat().st_size
        except OSError as exc:
            _add_issue(item, blocking_issues, "media file cannot be accessed")
            continue
        item["size_bytes"] = size_bytes

        suffix = resolved.suffix.lower()
        item["extension"] = suffix
        if suffix in IMAGE_EXTENSIONS:
            item["media_kind"] = "image"
            _validate_image_file(resolved, item, blocking_issues, warnings)
        elif suffix in VIDEO_EXTENSIONS:
            item["media_kind"] = "video"
            _validate_video_file(resolved, item, blocking_issues, warnings, is_carousel=is_carousel)
        else:
            item["media_kind"] = "unknown"
            _add_issue(item, blocking_issues, f"unsupported media extension '{suffix or 'none'}'")

    if is_carousel and len(items) > 1:
        first_aspect = items[0].get("aspect_ratio")
        if isinstance(first_aspect, (int, float)):
            for slide in items[1:]:
                slide_aspect = slide.get("aspect_ratio")
                if isinstance(slide_aspect, (int, float)) and abs(slide_aspect - first_aspect) > CAROUSEL_ASPECT_TOLERANCE:
                    _add_warning(
                        slide,
                        warnings,
                        f"slide {slide['index'] + 1} aspect ratio ({slide_aspect:.2f}) differs from slide 1 ({first_aspect:.2f}); Instagram crops all carousel slides to slide 1",
                    )

    return {
        "ok": not blocking_issues,
        "blocking_issues": blocking_issues,
        "warnings": warnings,
        "items": items,
    }


def inspect_and_validate_media(
    media_paths: List[str],
    publish_targets: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Compatibility wrapper using the name from the original Plan 021 scope."""
    return validate_media_for_instagram(media_paths, publish_targets)

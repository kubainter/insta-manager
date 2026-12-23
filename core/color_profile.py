"""
ICC color management — convert embedded profiles to sRGB and tag outputs.

cv2 decodes ignore embedded ICC profiles entirely, so a Display P3 or
AdobeRGB photo would be interpreted as sRGB and shift colors (handoff:
"Eksport w sRGB, żeby kolory nie siadały po publikacji"). Uploads keep the
ICC profile in the master (plan 073 strips EXIF/GPS but preserves ICC);
reads convert pixels to sRGB, and publishable outputs are tagged sRGB.
"""
from __future__ import annotations

from io import BytesIO
from typing import Optional

from PIL import Image, ImageCms

_SRGB_PROFILE = None


def _srgb_profile():
    global _SRGB_PROFILE
    if _SRGB_PROFILE is None:
        _SRGB_PROFILE = ImageCms.createProfile("sRGB")
    return _SRGB_PROFILE


def srgb_icc_bytes() -> Optional[bytes]:
    """Serialized sRGB ICC for embedding in publishable outputs."""
    try:
        return ImageCms.ImageCmsProfile(_srgb_profile()).tobytes()
    except Exception:
        return None


def to_srgb(img: Image.Image) -> Image.Image:
    """Converts an ICC-tagged image to sRGB pixels.

    Untagged images are returned unchanged (sRGB is the default
    interpretation). Conversion failures fall back to the input — this
    helper must never raise.
    """
    try:
        icc = img.info.get("icc_profile")
        if not icc:
            return img
        src = ImageCms.ImageCmsProfile(BytesIO(icc))
        rgb = img if img.mode == "RGB" else img.convert("RGB")
        converted = ImageCms.profileToProfile(
            rgb, src, _srgb_profile(), outputMode="RGB", renderingIntent=0
        )
        return converted or rgb
    except Exception:
        return img

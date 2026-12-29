from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

BACKGROUNDS_DIR = Path(__file__).resolve().parent.parent / "assets" / "backgrounds"
MANIFEST_PATH = BACKGROUNDS_DIR / "manifest.json"


@dataclass(frozen=True)
class RadarTheme:
    id: str
    label: str
    description: str
    file: str
    accent_rgb: Tuple[int, int, int] = (255, 176, 66)
    footer_rgb: Tuple[int, int, int] = (210, 218, 230)
    target_rgb: Tuple[int, int, int] = (180, 128, 56)
    swatch_colors: Tuple[str, ...] = ("#0F111D", "#2E2311", "#1A1C28")
    default_layout: str = "radar_v3"
    svg_file: Optional[str] = None

    @property
    def image_path(self) -> Path:
        return BACKGROUNDS_DIR / self.file

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "accent_hex": "#{:02X}{:02X}{:02X}".format(*self.accent_rgb),
            "swatch_colors": list(self.swatch_colors),
            "default_layout": self.default_layout,
            "preview_url": f"/assets/backgrounds/{self.file}",
        }


_BUILTIN_FALLBACK_THEMES: Tuple[RadarTheme, ...] = (
    RadarTheme(
        id="amber_navy",
        label="Bursztyn / Granat",
        description="Ciepły bursztyn i ciemny granat (styl Scoundrels).",
        file="hex_dark_gold_1080x1350.png",
        svg_file="hex_dark_gold_1080x1350.svg",
        accent_rgb=(255, 176, 66),
        footer_rgb=(205, 213, 225),
        target_rgb=(185, 130, 55),
        swatch_colors=("#0F111D", "#2E2311", "#231A13", "#1A1C28"),
        default_layout="radar_v3",
    ),
    RadarTheme(
        id="teal_olive",
        label="Turkus / Oliwka",
        description="Głęboki turkus-petrol i przygaszona oliwka (styl Rayman).",
        file="hex_teal_olive_1080x1350.png",
        svg_file="hex_teal_olive_1080x1350.svg",
        accent_rgb=(255, 184, 68),
        footer_rgb=(220, 226, 232),
        target_rgb=(35, 135, 155),
        swatch_colors=("#021F31", "#072436", "#1E2825", "#2A2D23"),
        default_layout="radar_v3",
    ),
)


def _parse_rgb(val: Any, default: Tuple[int, int, int]) -> Tuple[int, int, int]:
    if isinstance(val, (list, tuple)) and len(val) == 3:
        try:
            return (
                max(0, min(255, int(val[0]))),
                max(0, min(255, int(val[1]))),
                max(0, min(255, int(val[2]))),
            )
        except (TypeError, ValueError):
            return default
    return default


def load_radar_themes(manifest_path: Path = MANIFEST_PATH) -> List[RadarTheme]:
    """
    Loads all registered Radar background themes from assets/backgrounds/manifest.json.
    To add a new theme later: drop the PNG into assets/backgrounds/ and append an
    entry to manifest.json — no Python code changes needed.
    """
    if not manifest_path.exists():
        return list(_BUILTIN_FALLBACK_THEMES)
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        items = raw.get("themes") if isinstance(raw, dict) else None
        if not isinstance(items, list) or not items:
            return list(_BUILTIN_FALLBACK_THEMES)
        out: List[RadarTheme] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            tid = str(entry.get("id") or "").strip()
            tfile = str(entry.get("file") or "").strip()
            if not tid or not tfile:
                continue
            swatches = entry.get("swatch_colors")
            swatch_tuple = (
                tuple(str(c) for c in swatches[:6])
                if isinstance(swatches, list) and swatches
                else ("#0F111D", "#2E2311", "#1A1C28")
            )
            out.append(
                RadarTheme(
                    id=tid,
                    label=str(entry.get("label") or tid),
                    description=str(entry.get("description") or ""),
                    file=tfile,
                    svg_file=str(entry.get("svg_file")) if entry.get("svg_file") else None,
                    accent_rgb=_parse_rgb(entry.get("accent_rgb"), (255, 176, 66)),
                    footer_rgb=_parse_rgb(entry.get("footer_rgb"), (210, 218, 230)),
                    target_rgb=_parse_rgb(entry.get("target_rgb"), (185, 130, 55)),
                    swatch_colors=swatch_tuple,
                    default_layout=str(entry.get("default_layout") or "radar_v3"),
                )
            )
        return out or list(_BUILTIN_FALLBACK_THEMES)
    except Exception:
        return list(_BUILTIN_FALLBACK_THEMES)


def get_radar_theme(theme_id: Optional[str]) -> RadarTheme:
    """Returns the matching theme by ID, falling back to the default theme."""
    themes = load_radar_themes()
    if theme_id:
        clean = theme_id.strip().lower()
        for t in themes:
            if t.id.lower() == clean:
                return t
    return themes[0]


def _rgb_to_hue_sat_val(rgb: Tuple[float, float, float]) -> Tuple[float, float, float]:
    r, g, b = rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0
    mx, mn = max(r, g, b), min(r, g, b)
    diff = mx - mn
    if diff == 0:
        h = 0.0
    elif mx == r:
        h = (60.0 * ((g - b) / diff) + 360.0) % 360.0
    elif mx == g:
        h = (60.0 * ((b - r) / diff) + 120.0) % 360.0
    else:
        h = (60.0 * ((r - g) / diff) + 240.0) % 360.0
    s = 0.0 if mx == 0 else diff / mx
    return h, s, mx


def _hue_distance(h1: float, h2: float) -> float:
    d = abs(h1 - h2) % 360.0
    return min(d, 360.0 - d)


def pick_theme_for_image(
    cover_img: Optional[Image.Image],
    themes: Optional[List[RadarTheme]] = None,
) -> RadarTheme:
    """
    Automatically selects the best-harmonizing background theme based on the
    dominant chromatic hue of the cover art. Falls back to the first theme
    when no cover is available or the cover is mostly neutral/grayscale.
    """
    available = themes or load_radar_themes()
    if not available:
        return _BUILTIN_FALLBACK_THEMES[0]
    if cover_img is None:
        return available[0]

    try:
        thumb = cover_img.convert("RGB").resize((48, 48), Image.Resampling.BILINEAR)
        pixels = list(thumb.getdata())
    except Exception:
        return available[0]

    # Weight pixels by saturation * mid-brightness so vivid key-art colors lead
    best_theme = available[0]
    best_score = -1.0
    weighted_hues: List[Tuple[float, float]] = []
    for rgb in pixels:
        h, s, v = _rgb_to_hue_sat_val(rgb)
        if s >= 0.22 and 0.18 <= v <= 0.95:
            weighted_hues.append((h, s * (1.0 - abs(v - 0.55))))

    if not weighted_hues:
        return available[0]

    total_w = sum(w for _, w in weighted_hues) or 1.0
    for theme in available:
        th, _, _ = _rgb_to_hue_sat_val(theme.target_rgb)
        # Reward themes whose target hue is close to a large share of cover pixels
        score = sum(
            w * math.exp(-((_hue_distance(h, th) / 55.0) ** 2))
            for h, w in weighted_hues
        ) / total_w
        if score > best_score:
            best_score = score
            best_theme = theme

    return best_theme


def load_theme_background(theme: RadarTheme, size: Tuple[int, int]) -> Image.Image:
    """Loads and resizes the theme PNG asset (falls back to a dark canvas if missing)."""
    path = theme.image_path
    if path.exists():
        img = Image.open(path).convert("RGBA")
        if img.size != size:
            img = img.resize(size, Image.Resampling.LANCZOS)
        return img
    return Image.new("RGBA", size, (15, 17, 29, 255))

"""Repair ops (plan 052): parametric inpaint — small blemishes only.

`stage="enhancement"` — regions are normalized to the POST-CROP image (the
framed photo the agent sees in preview), NOT the original upload.
ComfyUI generative fill for large removals stays in plan 020.
"""
from __future__ import annotations

from typing import List

import cv2
import numpy as np

from .base import OpSpec, ParamSpec

_METHOD_FLAGS = {"telea": cv2.INPAINT_TELEA, "ns": cv2.INPAINT_NS}


def _validate_region(img: np.ndarray, r, idx: int) -> tuple:
    h, w = img.shape[:2]
    if not isinstance(r, dict):
        raise ValueError(f"repair.inpaint: regions[{idx}] must be an object")
    try:
        cx = float(r["cx"]); cy = float(r["cy"])
        rx = float(r["rx"]); ry = float(r["ry"])
        feather = float(r.get("feather", 0.0))
    except (KeyError, TypeError, ValueError):
        raise ValueError(
            f"repair.inpaint: regions[{idx}] needs numeric cx,cy,rx,ry (+optional feather)"
        )
    if not all(0.0 <= v <= 1.0 for v in (cx, cy)):
        raise ValueError(f"repair.inpaint: regions[{idx}] cx,cy must be 0..1")
    if rx <= 0 or ry <= 0:
        raise ValueError(f"repair.inpaint: regions[{idx}] rx,ry must be > 0")
    if rx > 1.0 or ry > 1.0:
        raise ValueError(f"repair.inpaint: regions[{idx}] rx,ry must be <= 1.0")
    if not (0.0 <= feather <= 0.5):
        raise ValueError(f"repair.inpaint: regions[{idx}] feather must be 0..0.5")
    return cx * w, cy * h, rx * w, ry * h, feather


def _inpaint(img: np.ndarray, params: dict) -> np.ndarray:
    regions = params.get("regions")
    if regions is None:
        raise ValueError("repair.inpaint: 'regions' is required (use [] for no-op)")
    if not isinstance(regions, list):
        raise ValueError("repair.inpaint: 'regions' must be a list")
    if not regions:
        return img

    h, w = img.shape[:2]
    mask = np.zeros((h, w), dtype=np.uint8)
    feather_sigmas = []
    for i, r in enumerate(regions):
        cx, cy, rx, ry, feather = _validate_region(img, r, i)
        axes = (max(int(round(rx)), 1), max(int(round(ry)), 1))
        cv2.ellipse(mask, (int(round(cx)), int(round(cy))), axes,
                    0, 0, 360, 255, thickness=-1)
        # feather = fraction of the smaller ellipse radius, in px
        feather_px = feather * min(rx, ry)
        if feather_px >= 1.0:
            feather_sigmas.append(feather_px)

    if mask.sum() == 0:
        return img  # all regions landed outside the frame

    # union mask is binary for inpaint; feather softens via a single blur
    # pass proportional to the largest requested feather
    if feather_sigmas:
        k = int(round(max(feather_sigmas)))
        ksize = min(2 * k + 1, 99)
        if ksize >= 3:
            mask = cv2.GaussianBlur(mask, (ksize, ksize), 0)
            mask = np.where(mask > 0, 255, 0).astype(np.uint8)

    method = params.get("method", "telea")
    radius = int(params.get("radius", 5))
    return cv2.inpaint(img, mask, radius, flags=_METHOD_FLAGS[method])


OPS: List[OpSpec] = [
    OpSpec(
        id="repair.inpaint",
        stage="enhancement",
        label_pl="Naprawa punktowa (inpaint)",
        description_pl=(
            "Usuwa drobne skazy (palec w kadrze, smuga światła, kurz) metodą "
            "cv2.inpaint Telea/NS na eliptycznych maskach. Tylko małe obszary — "
            "duże usunięcia wymagają ComfyUI (plan 020). Regiony są "
            "znormalizowane do OBRAZU PO KADROWANIU (to, co widać w podglądzie), "
            "nie do oryginalnego uploadu."
        ),
        params={
            "regions": ParamSpec(
                type="json",
                description_pl=(
                    "Lista obszarów {cx, cy, rx, ry, feather} — wszystkie "
                    "znormalizowane 0..1 do obrazu po kadrowaniu; cx,cy = środek "
                    "elipsy, rx,ry = promienie, feather = 0..0.5 frakcji "
                    "mniejszego promienia. [] = brak zmian."
                ),
                note_pl="elipsy muszą realnie nakładać się na skazę; za duży obszar = smużenie, nie naprawa",
            ),
            "method": ParamSpec(
                type="select",
                options=["telea", "ns"],
                default="telea",
                description_pl="Algorytm inpaint (telea = szybki Telea, ns = Navier-Stokes)",
            ),
            "radius": ParamSpec(
                type="int", min=1, max=15, step=1, default=5,
                description_pl="Promień wypełniania cv2.inpaint (px)",
                note_pl="większy radius = gładsze wypełnienie, ryzyko rozmycia faktury",
            ),
        },
        func=_inpaint,
    ),
]

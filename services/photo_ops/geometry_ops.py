"""Geometry ops (plan 052): perspective rectify — runs BEFORE the framing crop.

`stage="geometry"` means the warp receives the full uncropped image and its
output feeds the normal crop stage; detail-preview "before"/"after" share the
same rectified framing (both go through the same executor).
"""
from __future__ import annotations

from typing import List

import cv2
import numpy as np

from .base import OpSpec, ParamSpec

_MIN_OUTPUT_PX = 32
_MIN_QUAD_AREA_FRAC = 0.01


def _validate_quad(quad, h: int, w: int) -> np.ndarray:
    """Return denormalized (x_px, y_px) float32 array shape (4,2) or raise."""
    if not isinstance(quad, (list, tuple)) or len(quad) != 4:
        raise ValueError("geometry.perspective: 'quad' must be 4 points")
    pts = []
    for p in quad:
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            raise ValueError("geometry.perspective: each quad point must be [x, y]")
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError):
            raise ValueError("geometry.perspective: quad coords must be numeric")
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise ValueError("geometry.perspective: quad coords must be normalized 0..1")
        pts.append((x * w, y * h))
    arr = np.array(pts, dtype=np.float32)

    # shoelace area — catches collapsed/bow-tie quads
    area = 0.5 * abs(
        np.dot(arr[:, 0], np.roll(arr[:, 1], -1))
        - np.dot(arr[:, 1], np.roll(arr[:, 0], -1))
    )
    if area < _MIN_QUAD_AREA_FRAC * w * h:
        raise ValueError("geometry.perspective: quad area too small (<1% of frame)")

    # convexity: cross products of consecutive edges must share one sign —
    # a bow-tie/self-intersecting quad alternates signs
    edges = np.roll(arr, -1, axis=0) - arr
    crosses = edges[:, 0] * np.roll(edges[:, 1], -1) - edges[:, 1] * np.roll(edges[:, 0], -1)
    nz = crosses[np.abs(crosses) > 1e-6]
    if nz.size and (nz > 0).any() and (nz < 0).any():
        raise ValueError("geometry.perspective: quad is self-intersecting (bow-tie)")
    return arr


def _perspective(img: np.ndarray, params: dict) -> np.ndarray:
    quad = params.get("quad")
    h, w = img.shape[:2]
    src = _validate_quad(quad, h, w)

    # dst = the quad's bounding rect AS the output canvas: quad corners map
    # to the canvas corners, output size = bbox size (no resampling surprises
    # pre-crop). dst coords live in OUTPUT space (0..dst_w, 0..dst_h).
    min_xy = src.min(axis=0)
    max_xy = src.max(axis=0)
    dst_w = int(round(max_xy[0] - min_xy[0]))
    dst_h = int(round(max_xy[1] - min_xy[1]))
    if dst_w < _MIN_OUTPUT_PX or dst_h < _MIN_OUTPUT_PX:
        raise ValueError(
            f"geometry.perspective: output {dst_w}x{dst_h}px too small "
            f"(min {_MIN_OUTPUT_PX}px)"
        )
    dst = np.array(
        [[0.0, 0.0], [dst_w, 0.0], [dst_w, dst_h], [0.0, dst_h]],
        dtype=np.float32,
    )
    m = cv2.getPerspectiveTransform(src, dst)
    return cv2.warpPerspective(
        img, m, (dst_w, dst_h),
        flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE,
    )


OPS: List[OpSpec] = [
    OpSpec(
        id="geometry.perspective",
        stage="geometry",
        label_pl="Prostowanie perspektywy",
        description_pl=(
            "Prostuje płaszczyznę (np. stół) do prostokąta PRZED kadrowaniem. "
            "quad = 4 rogi płaszczyzny w znormalizowanych współrzędnych 0..1, "
            "kolejność TL→TR→BR→BL (zgodnie z ruchem wskazówek zegara od lewego "
            "górnego). Wynik zasila normalny crop — koordynaty zawsze na "
            "oryginalnym uploadzie, nie na wyprostowanym obrazie."
        ),
        params={
            "quad": ParamSpec(
                type="points4",
                description_pl=(
                    "4 rogi kwadry PLANE do wyprostowania, "
                    "[[x,y],[x,y],[x,y],[x,y]] znormalizowane 0..1, TL→TR→BR→BL"
                ),
                note_pl="kwadra musi być wypukła i nie może być wędką (self-intersecting); degenerate → 422",
            ),
            "method": ParamSpec(
                type="select",
                options=["rectify"],
                default="rectify",
                description_pl="Metoda (obecnie tylko rectify — keystone zarezerwowane)",
            ),
        },
        func=_perspective,
    ),
]

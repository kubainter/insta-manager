"""Tone/color grading ops (plan 051): auto corrections, levels, vibrance, HSL.

All ops are `enhancement`-stage, pure numpy/cv2 LUT math, BGR uint8 in/out.
Tonal ops deliberately work on the Lab L* channel only (same color-space
discipline as CLAHE in photo_engine) — per-channel RGB grading is a product
decision, not an oversight.
"""
from __future__ import annotations

from typing import List

import cv2
import numpy as np

from .base import OpSpec, ParamSpec


def _auto_tone(img: np.ndarray, params: dict) -> np.ndarray:
    """Per-channel BGR percentile stretch: [p1, p99] -> [0, 255]."""
    out = img.copy()
    xs = np.arange(256, dtype=np.float64)
    for c in range(3):
        lo, hi = np.percentile(img[:, :, c], [1.0, 99.0])
        if hi <= lo:
            continue
        lut = np.clip((xs - lo) * 255.0 / (hi - lo), 0.0, 255.0)
        lut = np.rint(lut).astype(np.uint8)
        out[:, :, c] = lut[img[:, :, c]]
    return out


def _auto_color(img: np.ndarray, params: dict) -> np.ndarray:
    """Gray-world white balance: per-channel gains toward the mean channel
    mean, clipped to [0.9, 1.1] so monochrome scenes don't get color casts
    (the known auto_plan WB misfire mode)."""
    means = img.reshape(-1, 3).mean(axis=0)
    target = float(means.mean())
    gains = np.clip(target / np.maximum(means, 1e-6), 0.9, 1.1)
    xs = np.arange(256, dtype=np.float64)
    out = img.copy()
    for c in range(3):
        lut = np.rint(np.clip(xs * float(gains[c]), 0.0, 255.0)).astype(np.uint8)
        out[:, :, c] = lut[img[:, :, c]]
    return out


def _equalize(img: np.ndarray, params: dict) -> np.ndarray:
    """Histogram equalization on the Lab L* channel only (a/b untouched)."""
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2Lab)
    l, a, b = cv2.split(lab)
    merged = cv2.merge([cv2.equalizeHist(l), a, b])
    return cv2.cvtColor(merged, cv2.COLOR_Lab2BGR)


def _levels(img: np.ndarray, params: dict) -> np.ndarray:
    """Levels curve on Lab L*: out = ((in-in_black)/(in_white-in_black))^(1/gamma)
    rescaled to [out_black, out_white], 256-entry LUT."""
    in_black = params["in_black"]
    in_white = params["in_white"]
    gamma = params["gamma"]
    out_black = params["out_black"]
    out_white = params["out_white"]
    if in_white <= in_black:
        raise ValueError("tone.levels: 'in_white' must be greater than 'in_black'")
    if in_black == 0 and in_white == 255 and gamma == 1.0 \
            and out_black == 0 and out_white == 255:
        return img
    xs = np.arange(256, dtype=np.float64)
    t = np.clip((xs - in_black) / max(in_white - in_black, 1), 0.0, 1.0)
    curve = out_black + (out_white - out_black) * np.power(t, 1.0 / gamma)
    lut = np.rint(np.clip(curve, 0.0, 255.0)).astype(np.uint8)

    lab = cv2.cvtColor(img, cv2.COLOR_BGR2Lab)
    l, a, b = cv2.split(lab)
    merged = cv2.merge([lut[l], a, b])
    return cv2.cvtColor(merged, cv2.COLOR_Lab2BGR)


def _vibrance(img: np.ndarray, params: dict) -> np.ndarray:
    """Saturation gain weighted INVERSELY by existing saturation: near-grays
    get the most boost, already-saturated pixels barely move. Neutrals stay
    neutral. amount=0 -> identity; negative desaturates gently."""
    amount = params["amount"]
    if amount == 0:
        return img
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    h, s, v = cv2.split(hsv)
    s_norm = s.astype(np.float32) / 255.0
    factor = 1.0 + (amount / 100.0) * (1.0 - s_norm)
    s_new = np.rint(np.clip(s_norm * factor, 0.0, 1.0) * 255.0).astype(np.uint8)
    return cv2.cvtColor(cv2.merge([h, s_new, v]), cv2.COLOR_HSV2BGR)


def _hsl(img: np.ndarray, params: dict) -> np.ndarray:
    """Global shift in HSV: H circular (+hue_shift degrees), S scaled by
    (1+saturation_shift/100), V scaled by (1+lightness_shift/100).
    All-zero -> identity."""
    hue_shift = params["hue_shift"]
    sat_shift = params["saturation_shift"]
    light_shift = params["lightness_shift"]
    if hue_shift == 0 and sat_shift == 0 and light_shift == 0:
        return img
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    h = hsv[:, :, 0].astype(np.float32)
    s = hsv[:, :, 1].astype(np.float32)
    v = hsv[:, :, 2].astype(np.float32)
    # OpenCV H is 0-179 for 0-360 deg -> param degrees halve into cv2 units
    h = np.mod(h + hue_shift / 2.0, 180.0)
    s = np.clip(s * (1.0 + sat_shift / 100.0), 0.0, 255.0)
    v = np.clip(v * (1.0 + light_shift / 100.0), 0.0, 255.0)
    out = cv2.merge([
        np.rint(h).astype(np.uint8),
        np.rint(s).astype(np.uint8),
        np.rint(v).astype(np.uint8),
    ])
    return cv2.cvtColor(out, cv2.COLOR_HSV2BGR)


OPS: List[OpSpec] = [
    OpSpec(
        id="tone.auto_tone",
        stage="enhancement",
        label_pl="Auto tonowanie (stretch per kanał)",
        description_pl=(
            "Automatyczne rozciąganie kontrastu per kanał BGR: percentyle 1/99 "
            "mapowane na 0-255. Deterministyczna korekta ekspozycji bez parametrów."
        ),
        params={},
        func=_auto_tone,
    ),
    OpSpec(
        id="tone.auto_color",
        stage="enhancement",
        label_pl="Auto balans bieli (gray-world)",
        description_pl=(
            "Gray-world WB: wzmocnienia kanałów wyrównują średnie kolory do ich "
            "średniej, ucięte do [0.9, 1.1] — bezpieczne na monochromatycznych scenach."
        ),
        params={},
        func=_auto_color,
    ),
    OpSpec(
        id="tone.equalize",
        stage="enhancement",
        label_pl="Wyrównanie histogramu (Lab L*)",
        description_pl=(
            "Wyrównanie histogramu tylko na kanale jasności L* (przestrzeń Lab) — "
            "kontrast bez zmiany balansu barw."
        ),
        params={},
        func=_equalize,
    ),
    OpSpec(
        id="tone.levels",
        stage="enhancement",
        label_pl="Poziomy (krzywa na L*)",
        description_pl=(
            "Standardowa krzywa poziomów na kanale L*: zakres wejściowy, gamma i "
            "zakres wyjściowy. Domyślne wartości = identyczność."
        ),
        params={
            "in_black": ParamSpec(
                type="int", min=0, max=254, step=1, default=0,
                description_pl="Czerń wejściowa (0-254)",
            ),
            "in_white": ParamSpec(
                type="int", min=1, max=255, step=1, default=255,
                description_pl="Biel wejściowa (1-255)",
            ),
            "gamma": ParamSpec(
                type="number", min=0.1, max=10.0, step=0.05, default=1.0,
                recommended=(0.8, 1.3),
                description_pl="Gamma midtonów (<1 ciemniej, >1 jaśniej)",
                note_pl="gamma 1.2-1.5 rozjaśnia cienie na zdjęciach stołu; >2 zaczyna plaetizować",
            ),
            "out_black": ParamSpec(
                type="int", min=0, max=255, step=1, default=0,
                description_pl="Czerń wyjściowa (0-255)",
            ),
            "out_white": ParamSpec(
                type="int", min=0, max=255, step=1, default=255,
                description_pl="Biel wyjściowa (0-255)",
            ),
        },
        func=_levels,
    ),
    OpSpec(
        id="color.vibrance",
        stage="enhancement",
        label_pl="Vibrance (nasycenie ważone)",
        description_pl=(
            "Wzmocnienie nasycenia odwrotnie proporcjonalne do istniejącego — "
            "szarości dostają najwięcej, już nasycone piksele mało. Naturalniejszy "
            "odpowiednik nasycenia; ujemne wartości delikatnie odbarwiają."
        ),
        params={
            "amount": ParamSpec(
                type="int", min=-100, max=100, step=5, default=0,
                recommended=(-40, 60),
                description_pl="Siła vibrance (-100..100)",
                note_pl="preferuj nad saturacją dla naturalnego looku; 20-50 typowo dla stołu",
            ),
        },
        func=_vibrance,
    ),
    OpSpec(
        id="color.hsl",
        stage="enhancement",
        label_pl="HSL — globalny shift barw",
        description_pl=(
            "Globalna korekta w HSV: obrót odcienia (kołowy), skala nasycenia i "
            "jasności. Wszystkie zera = identyczność."
        ),
        params={
            "hue_shift": ParamSpec(
                type="int", min=-180, max=180, step=5, default=0,
                description_pl="Obrót odcienia w stopniach (-180..180)",
            ),
            "saturation_shift": ParamSpec(
                type="int", min=-100, max=100, step=5, default=0,
                recommended=(-30, 30),
                description_pl="Skala nasycenia procentowo (-100..100)",
                note_pl="ujemne = odbarwienie; łącz z color.vibrance oszczędnie — sumaryczny efekt się mnoży",
            ),
            "lightness_shift": ParamSpec(
                type="int", min=-100, max=100, step=5, default=0,
                recommended=(-20, 20),
                description_pl="Skala jasności procentowo (-100..100)",
                note_pl="to skala V w HSV, nie percepcyjna jasność — wol preferować tone.levels gamma",
            ),
        },
        func=_hsl,
    ),
]

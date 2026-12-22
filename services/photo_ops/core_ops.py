"""Core photo ops migrated from the legacy flat-fields pipeline (plan 050).

These wrap the existing PhotoEngine primitives — the flat-fields request path
derives to exactly this sequence, keeping output pixel-identical.
"""
from __future__ import annotations

from typing import List

import numpy as np

from core.photo_engine import PhotoEngine

from .base import OpSpec, ParamSpec

_engine = PhotoEngine()


def _denoise(img: np.ndarray, params: dict) -> np.ndarray:
    return _engine.denoise(img, params["strength"])


def _wb_clahe(img: np.ndarray, params: dict) -> np.ndarray:
    return _engine.adjust_color(
        img,
        wb_shift=params["wb_shift"],
        clahe_clip=params["clahe_clip"],
        apply_clahe=params["apply_clahe"],
    )


def _unsharp(img: np.ndarray, params: dict) -> np.ndarray:
    return _engine.sharpen(img, amount=params["amount"])


OPS: List[OpSpec] = [
    OpSpec(
        id="denoise.fastnlm",
        stage="enhancement",
        label_pl="Odszumianie (fastNlMeans)",
        description_pl=(
            "Redukcja szumu matrycy (fastNlMeansDenoisingColored). "
            "strength 0 = wyłączone; 1-10 skaluje parametr h."
        ),
        params={
            "strength": ParamSpec(
                type="int",
                min=0,
                max=10,
                step=1,
                default=0,
                recommended=(1, 6),
                description_pl="Siła odszumiania 0-10",
                note_pl="0 = wyłączone; pełna siła liczona dopiero przy finalu (preview działa na proxy)",
            ),
        },
        func=_denoise,
    ),
    OpSpec(
        id="color.wb_clahe",
        stage="enhancement",
        label_pl="Balans bieli + CLAHE",
        description_pl=(
            "Jednoprzebiegowa korekta w przestrzeni Lab: shift kanałów a/b (stylizowany "
            "bilans bieli) + CLAHE na kanale L*. Główna kontrola kontrastu i balansu bieli."
        ),
        params={
            "wb_shift": ParamSpec(
                type="int",
                min=-30,
                max=30,
                step=5,
                default=0,
                recommended=(-10, 10),
                description_pl="Przesunięcie balansu bieli w Lab a/b",
                note_pl="ujemne = chłodniej (błękit), dodatnie = cieplej (żółć); |wartość| ≥ 20 = silna korekta",
            ),
            "clahe_clip": ParamSpec(
                type="number",
                min=1.0,
                max=3.0,
                step=0.1,
                default=1.5,
                recommended=(1.0, 2.0),
                description_pl="Limit kontrastu CLAHE na kanale L*",
                note_pl="clip ≥ 3.5 degraduje zdjęcia stołu (banding/halo — kalibracja operatora 2026-12); sufit 3.0; dla stołu zwykle 1.0-1.5",
            ),
            "apply_clahe": ParamSpec(
                type="bool",
                default=True,
                description_pl="Czy aplikować CLAHE (false = tylko WB shift)",
            ),
        },
        func=_wb_clahe,
    ),
    OpSpec(
        id="enhance.unsharp",
        stage="enhancement",
        label_pl="Wyostrzanie (Unsharp Mask)",
        description_pl="Unsharp mask — wyostrza krawędzie komponentów. amount 0 = wyłączone.",
        params={
            "amount": ParamSpec(
                type="number",
                min=0.0,
                max=2.5,
                step=0.1,
                default=0.6,
                recommended=(0.4, 1.3),
                description_pl="Siła wyostrzania",
            ),
        },
        func=_unsharp,
    ),
]

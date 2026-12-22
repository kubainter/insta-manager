"""Ordered photo-op registry: spec types, catalog, validation, executor.

Every photo edit is an op `{op, params}` executed in list order. Ops with
`stage="geometry"` run on the full image BEFORE the framing crop; ops with
`stage="enhancement"` run AFTER the crop. Framing itself (smart/manual crop)
is not an op — it always runs between the two stages.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

STAGES = ("geometry", "enhancement")
_STAGE_ORDER = {"geometry": 0, "enhancement": 1}


@dataclass
class ParamSpec:
    """Parameter schema + agent-facing calibration metadata.

    `default=None` means the param is REQUIRED (must be supplied by the caller).
    `recommended` is the advisory safe interval; `note_pl` carries calibration
    constants (e.g. plan-045 CLAHE cap) — this metadata IS the agent's docs.
    """

    type: str  # number | int | bool | select | points4 | json
    min: Optional[float] = None
    max: Optional[float] = None
    step: Optional[float] = None
    default: Any = None
    recommended: Optional[Tuple[float, float]] = None
    options: Optional[List[Any]] = None
    description_pl: str = ""
    note_pl: str = ""


@dataclass
class OpSpec:
    id: str  # "domain.action", unique across the registry
    stage: str  # "geometry" | "enhancement"
    label_pl: str
    description_pl: str
    params: Dict[str, ParamSpec]
    func: Callable[[np.ndarray, dict], np.ndarray]


@dataclass
class ResolvedOp:
    spec: OpSpec
    params: Dict[str, Any]


REGISTRY: Dict[str, OpSpec] = {}


def register_ops(specs: List[OpSpec]) -> None:
    for spec in specs:
        if spec.id in REGISTRY:
            raise ValueError(f"duplicate photo op id: {spec.id}")
        if spec.stage not in STAGES:
            raise ValueError(f"photo op {spec.id}: unknown stage {spec.stage!r}")
        REGISTRY[spec.id] = spec


def _param_to_dict(p: ParamSpec) -> dict:
    d = {"type": p.type}
    for attr in ("min", "max", "step", "default", "options", "description_pl", "note_pl"):
        v = getattr(p, attr)
        if v is not None:
            d[attr] = list(v) if isinstance(v, tuple) else v
    if p.recommended is not None:
        d["recommended"] = list(p.recommended)
    return d


def catalog() -> List[dict]:
    """JSON-serializable op catalog for GET /api/photo/ops (and the Studio UI)."""
    return [
        {
            "id": s.id,
            "stage": s.stage,
            "label_pl": s.label_pl,
            "description_pl": s.description_pl,
            "params": {name: _param_to_dict(p) for name, p in s.params.items()},
        }
        for s in sorted(REGISTRY.values(), key=lambda s: (_STAGE_ORDER.get(s.stage, 9), s.id))
    ]


def _validate_param(op_id: str, name: str, ps: ParamSpec, value: Any) -> Any:
    t = ps.type
    if t == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"op {op_id}: param {name!r} must be a boolean")
        return value
    if t in ("number", "int"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"op {op_id}: param {name!r} must be a number")
        v = float(value)
        if t == "int":
            if not v.is_integer():
                raise ValueError(f"op {op_id}: param {name!r} must be an integer")
            v = int(v)
        if ps.min is not None and v < ps.min:
            raise ValueError(f"op {op_id}: param {name!r}={v} below minimum {ps.min}")
        if ps.max is not None and v > ps.max:
            raise ValueError(f"op {op_id}: param {name!r}={v} above maximum {ps.max}")
        return v
    if t == "select":
        if value not in (ps.options or []):
            raise ValueError(f"op {op_id}: param {name!r} must be one of {ps.options}")
        return value
    # points4 / json — structural validation belongs to the op func itself
    return value


def validate_ops(raw_ops) -> List[ResolvedOp]:
    """Normalize request ops [{op, enabled, params}] -> ResolvedOp list.

    Raises ValueError on unknown op ids, unknown params, missing required
    params, or out-of-range values — callers map it to HTTP 422.
    """
    resolved: List[ResolvedOp] = []
    for item in raw_ops or []:
        if not isinstance(item, Mapping):
            raise ValueError("each ops[] entry must be an object {op, enabled, params}")
        op_id = item.get("op")
        if not isinstance(op_id, str) or not op_id:
            raise ValueError("ops[] entry missing 'op' id")
        spec = REGISTRY.get(op_id)
        if spec is None:
            raise ValueError(
                f"unknown photo op {op_id!r}; valid ops: {', '.join(sorted(REGISTRY))}"
            )
        if not item.get("enabled", True):
            continue
        params_in = item.get("params") or {}
        if not isinstance(params_in, dict):
            raise ValueError(f"op {op_id}: 'params' must be an object")
        merged: Dict[str, Any] = {}
        for name, ps in spec.params.items():
            if name in params_in:
                merged[name] = _validate_param(op_id, name, ps, params_in[name])
            elif ps.default is not None:
                merged[name] = ps.default
            else:
                raise ValueError(f"op {op_id}: missing required param {name!r}")
        extra = sorted(set(params_in) - set(spec.params))
        if extra:
            raise ValueError(f"op {op_id}: unknown params {extra}")
        resolved.append(ResolvedOp(spec=spec, params=merged))
    return resolved


_engine = None


def _get_engine():
    global _engine
    if _engine is None:
        from core.photo_engine import PhotoEngine

        _engine = PhotoEngine()
    return _engine


def run_photo_ops(
    img: np.ndarray,
    ops,
    *,
    ratio: tuple,
    crop_zoom: Optional[float] = None,
    crop_cx: Optional[float] = None,
    crop_cy: Optional[float] = None,
    stages: Tuple[str, ...] = ("geometry", "enhancement"),
    engine=None,
) -> np.ndarray:
    """Execute the op stack: geometry ops -> framing crop -> enhancement ops.

    `stages` filters which op stages run; framing ALWAYS runs (it is not an
    op stage). `stages=("geometry",)` yields the detail-preview "before"
    image: same framing, zero enhancement.
    """
    eng = engine or _get_engine()
    resolved = validate_ops(ops)
    wanted = set(stages)
    unknown = wanted - set(STAGES)
    if unknown:
        raise ValueError(f"unknown op stages: {sorted(unknown)}")

    for r in resolved:
        if r.spec.stage == "geometry" and "geometry" in wanted:
            img = r.spec.func(img, r.params)

    if crop_zoom is not None:
        img = eng.manual_crop(
            img,
            ratio,
            zoom=float(crop_zoom),
            center_x=crop_cx if crop_cx is not None else 0.5,
            center_y=crop_cy if crop_cy is not None else 0.5,
        )
    else:
        img = eng.smart_crop(img, ratio)

    for r in resolved:
        if r.spec.stage == "enhancement" and "enhancement" in wanted:
            img = r.spec.func(img, r.params)
    return img


def legacy_ops(
    *,
    denoise_strength: int,
    wb_shift: int,
    clahe_clip: float,
    apply_clahe: bool,
    sharpen_amount: float,
) -> List[dict]:
    """Derive the ops[] equivalent of the legacy flat PhotoProcessPayload
    fields — same order as the pre-050 pipeline (denoise -> WB+CLAHE ->
    sharpen), so the flat path stays pixel-identical."""
    return [
        {"op": "denoise.fastnlm", "params": {"strength": int(denoise_strength)}},
        {
            "op": "color.wb_clahe",
            "params": {
                "wb_shift": int(wb_shift),
                "clahe_clip": float(clahe_clip),
                "apply_clahe": bool(apply_clahe),
            },
        },
        {"op": "enhance.unsharp", "params": {"amount": float(sharpen_amount)}},
    ]

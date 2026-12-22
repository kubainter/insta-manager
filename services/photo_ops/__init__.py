"""Photo ops registry — auto-discovers op modules (each exposes OPS: list[OpSpec]).

Adding a new op = dropping a new module file with an `OPS` list into this
package. Auto-discovery means parallel lanes never edit shared files.
"""
from __future__ import annotations

import importlib
import pkgutil

from . import base  # noqa: F401 — imported first so submodule `from .base import` resolves
from .base import (  # noqa: F401 — re-exported public API
    REGISTRY,
    OpSpec,
    ParamSpec,
    ResolvedOp,
    catalog,
    legacy_ops,
    register_ops,
    run_photo_ops,
    validate_ops,
)

_DISCOVERED = False


def _discover() -> None:
    global _DISCOVERED
    if _DISCOVERED:
        return
    _DISCOVERED = True
    for mod in pkgutil.iter_modules(__path__):
        if mod.name.startswith("_") or mod.name == "base":
            continue
        module = importlib.import_module(f"{__name__}.{mod.name}")
        register_ops(getattr(module, "OPS", []))


_discover()

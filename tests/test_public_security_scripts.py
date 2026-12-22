from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "verify_public_security_headers.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("verify_public_security_headers", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parse_csp_keeps_semicolons_inside_quoted_sources():
    module = _load_script()
    directives = module._parse_csp(
        "default-src 'self'; script-src 'self' 'nonce-a;b'; img-src 'self' data:"
    )
    assert directives["script-src"] == ["'self'", "'nonce-a;b'"]
    assert directives["img-src"] == ["'self'", "data:"]


def test_parse_csp_handles_whitespace_and_trailing_semicolon():
    module = _load_script()
    directives = module._parse_csp("  default-src 'self' ;  frame-ancestors 'none' ; ")
    assert directives == {"default-src": ["'self'"], "frame-ancestors": ["'none'"]}

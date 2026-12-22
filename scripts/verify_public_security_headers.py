#!/usr/bin/env python3
"""
Public security-header verification harness (stdlib only).

Checks the app-shell CSP on a deployed origin: no dead CDN script sources,
no bare `https:` image source, and baseline hardening headers present.

Usage:
    python scripts/verify_public_security_headers.py --url https://example.com [--report-only-ok]
"""

import argparse
import http.client
import re
import sys
import urllib.error
import urllib.request

DEAD_SCRIPT_CDNS = ("cdn.jsdelivr.net", "unpkg.com", "esm.sh")


def _fetch_headers(url: str, timeout: float = 15.0):
    """HEAD first, falling back to GET; returns response headers or raises."""
    last_error = None
    for method in ("HEAD", "GET"):
        request = urllib.request.Request(url, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.headers
        except urllib.error.HTTPError as exc:
            last_error = exc
            if method == "HEAD" and exc.code in (400, 403, 405, 501):
                continue
            if method == "GET":
                # Some edges reject GET but still expose headers on the error.
                if exc.headers:
                    return exc.headers
            break
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            last_error = exc
            break
    raise RuntimeError(f"request failed: {last_error}")


def _split_directives(policy: str):
    """Split a CSP header on ';' while respecting quoted source expressions."""
    chunks = []
    current = []
    quote = ""
    for ch in policy:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            current.append(ch)
        elif ch == ";":
            chunks.append("".join(current))
            current = []
        else:
            current.append(ch)
    if current:
        chunks.append("".join(current))
    return chunks


def _parse_csp(policy: str):
    directives = {}
    for chunk in _split_directives(policy):
        parts = chunk.strip().split()
        if not parts:
            continue
        directives[parts[0].lower()] = [p.lower() for p in parts[1:]]
    return directives


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify the public edge CSP and baseline security headers."
    )
    parser.add_argument("--url", required=True, help="Public origin to verify (https://...)")
    parser.add_argument(
        "--report-only-ok",
        action="store_true",
        help="Accept Content-Security-Policy-Report-Only as an acceptable policy header",
    )
    args = parser.parse_args(argv)

    url = args.url.strip()
    if not re.match(r"^https?://", url, re.IGNORECASE):
        print("FAIL url: must start with http:// or https://")
        return 1

    try:
        headers = _fetch_headers(url)
    except RuntimeError as exc:
        print(f"FAIL request: {exc}")
        return 1

    results = []

    def _check(condition: bool, label: str) -> None:
        results.append((bool(condition), label))

    csp = headers.get("Content-Security-Policy")
    if not csp and args.report_only_ok:
        csp = headers.get("Content-Security-Policy-Report-Only")
    if not csp:
        if headers.get("Content-Security-Policy-Report-Only"):
            print("FAIL csp: only Report-Only policy present (not yet enforced)")
        else:
            print("FAIL csp: no Content-Security-Policy header")
        return 1

    directives = _parse_csp(csp)
    script_src = directives.get("script-src", [])
    img_src = directives.get("img-src", [])

    _check(bool(script_src), "csp script-src directive present")
    _check("'self'" in script_src, "csp script-src allows 'self'")
    for host in DEAD_SCRIPT_CDNS:
        _check(host not in script_src, f"csp script-src excludes {host}")
    _check("https:" not in img_src, "csp img-src excludes bare https:")
    _check(
        "nosniff" in (headers.get("X-Content-Type-Options") or "").lower(),
        "header X-Content-Type-Options: nosniff",
    )
    frame_denied = "DENY" in (headers.get("X-Frame-Options") or "").upper()
    frame_ancestors = directives.get("frame-ancestors", [])
    _check(
        frame_denied or "'none'" in frame_ancestors,
        "frame control (X-Frame-Options: DENY or frame-ancestors 'none')",
    )

    failed = 0
    for ok, label in results:
        print(f"{'PASS' if ok else 'FAIL'} {label}")
        if not ok:
            failed += 1

    if failed:
        print(f"RESULT: FAIL ({failed} check(s) failed)")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

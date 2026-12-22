#!/usr/bin/env python3
"""
Public surface scanner — stdlib only.

Scans tracked files for high-risk disclosure patterns.
Exits 1 if any finding exists, 0 otherwise.
"""

import os
import re
import subprocess
import sys
from pathlib import Path


def main():
    repo_root = Path(__file__).resolve().parent.parent
    os.chdir(repo_root)

    # Get tracked files
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"],
            capture_output=True,
            check=True,
        )
        tracked_files = result.stdout.decode("utf-8", errors="replace").split("\0")
        tracked_files = [f for f in tracked_files if f]
    except subprocess.CalledProcessError as e:
        print(f"ERROR: git ls-files failed: {e}", file=sys.stderr)
        return 1

    # Patterns to skip
    skip_patterns = [
        re.compile(r"\.env(\..*)?$"),  # .env, .env.*
        re.compile(r"^ops/"),  # files under ops/
        re.compile(r"\.(png|jpg|jpeg|gif|bmp|ico|svg|woff|woff2|ttf|eot|pdf|zip|gz|tar|db|key|pem|crt|lock)$", re.I),  # binary extensions
    ]

    # Forbidden patterns (name, regex)
    forbidden = [
        ("personal_windows_user_path", re.compile(r"[CD]:\\Users\\")),
        # requires at least one real path segment pair — a lone `X:\` prefix
        # false-positives on escape sequences in JS strings (e.g. `U:\n`)
        ("personal_absolute_path", re.compile(r"[A-Z]:\\(?:[\w .-]+\\)+[\w .-]*")),
        ("unix_home_path", re.compile(r"/(home|Users)/[^/<>\s\"']+")),
        ("private_ai_layout", re.compile(r"\.ai\\(devin_mcp|antigravity_ls_mcp|harness)|(devin_mcp|antigravity_ls_mcp|harness)\\server\.py")),
        ("operator_hostname", re.compile(r"(jg-webtech\.pl|insta\.jg-webtech\.pl)")),
        ("local_project_path", re.compile("Matrix" "Diffusion")),
    ]

    # Allowlist for unix_home_path false positives
    unix_home_allowlist = [
        "/home/<user>",  # explicit placeholder
        "/home/user",    # common placeholder
        "/home/runner",  # GitHub Actions runner
        "/home/circleci",
        "/home/gitlab-runner",
    ]

    findings = []

    for rel_path in tracked_files:
        # Skip based on patterns
        skip = False
        for pat in skip_patterns:
            if pat.search(rel_path):
                skip = True
                break
        if skip:
            continue

        full_path = repo_root / rel_path
        if not full_path.is_file():
            continue

        try:
            content = full_path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError) as exc:
            print(f"WARNING: could not read {rel_path}: {exc}", file=sys.stderr)
            continue

        lines = content.splitlines()
        for i, line in enumerate(lines, 1):
            for name, pattern in forbidden:
                if pattern.search(line):
                    # Special handling for unix_home_path allowlist
                    if name == "unix_home_path":
                        allowed = False
                        for allow in unix_home_allowlist:
                            if allow in line:
                                allowed = True
                                break
                        if allowed:
                            continue
                    findings.append(f"{rel_path}:{i}:{name}")

    if findings:
        for f in findings:
            print(f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

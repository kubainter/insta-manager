"""Audit .env keys against what the codebase actually reads.

SECURITY: never prints or exposes env VALUES — key NAMES only.
Usage:  .venv\\Scripts\\python.exe scripts\\audit_env.py
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ENV_READ = re.compile(
    r"""(?:os\.environ(?:\.get)?|os\.getenv|getenv)\s*[\[\(]\s*['"]([A-Z0-9_]+)['"]"""
)
SKIP_DIRS = {".venv", "node_modules", ".git", "scratch", "data", "__pycache__", "tests"}


def collect_used_keys():
    """Env keys read anywhere in production code (tests excluded — they set their own)."""
    used = {}
    for root, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if not f.endswith(".py"):
                continue
            path = os.path.join(root, f)
            try:
                src = open(path, encoding="utf-8").read()
            except OSError:
                continue
            for m in ENV_READ.finditer(src):
                rel = os.path.relpath(path, ROOT)
                used.setdefault(m.group(1), set()).add(rel)
    return used


def read_env_keys(path):
    """Parse KEY= lines — returns names only, values are never touched."""
    keys = []
    if not os.path.exists(path):
        return keys
    for line in open(path, encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        keys.append(line.split("=", 1)[0].strip())
    return keys


def read_env_pairs(path):
    """Parse KEY=VALUE pairs. Values stay in memory only and are NEVER printed —
    used solely for local equality comparison against .env.example defaults."""
    pairs = {}
    if not os.path.exists(path):
        return pairs
    for line in open(path, encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        pairs[key.strip()] = val.strip()
    return pairs


def main():
    used = collect_used_keys()
    example_keys = read_env_keys(os.path.join(ROOT, ".env.example"))
    env_keys = read_env_keys(os.path.join(ROOT, ".env"))

    if not env_keys:
        print("! .env not found or empty — run from the project root")
        return 1

    known = set(used) | set(example_keys)
    active = [k for k in env_keys if k in used]
    example_only = [k for k in env_keys if k not in used and k in example_keys]
    unknown = [k for k in env_keys if k not in known]
    missing = [k for k in sorted(used) if k not in env_keys]

    print(f"== .env audit ({len(env_keys)} keys in .env) ==\n")
    print(f"[USED] {len(active)} keys read by the code:")
    for k in active:
        print(f"  {k}  <- {sorted(used[k])[0]}")
    print(f"\n[DEAD CANDIDATES] {len(example_only)} keys in .env.example but NOT read by any code:")
    for k in example_only:
        print(f"  {k}")
    print(f"\n[UNKNOWN] {len(unknown)} keys in neither .env.example nor the code:")
    for k in unknown:
        print(f"  {k}")
    print(f"\n[READ BUT ABSENT] {len(missing)} keys the code reads but .env does not set "
          "(fine when optional/defaulted):")
    for k in missing:
        print(f"  {k}  <- {sorted(used[k])[0]}")

    # Redundancy scan: .env entries whose value EXACTLY matches the .env.example
    # default. Values are compared in memory only — only key names are printed.
    env_pairs = read_env_pairs(os.path.join(ROOT, ".env"))
    ex_pairs = read_env_pairs(os.path.join(ROOT, ".env.example"))
    redundant = [
        k for k in env_keys
        if k in ex_pairs and ex_pairs[k] and env_pairs.get(k) == ex_pairs[k]
    ]
    empty = [k for k in env_keys if not env_pairs.get(k)]
    print(f"\n[REDUNDANT] {len(redundant)} keys whose value EXACTLY matches the "
          ".env.example default — safe to DELETE (code has the same default):")
    for k in redundant:
        print(f"  {k}")
    print(f"\n[EMPTY] {len(empty)} keys set to an empty value "
          "(same as deleting them, unless intentional):")
    for k in empty:
        print(f"  {k}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

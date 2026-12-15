"""
One-shot verification of a Meta Unified Login (BISU / system-user) token.

Reads META_UNIFIED_ACCESS_TOKEN and INSTAGRAM_BUSINESS_ACCOUNT_ID from the
environment / .env — never prints secret values.

Checks:
  1. debug_token introspection (validity, expiry, scopes)
  2. /me identity (system user, client_business_id)
  3. /me/assigned_instagram_accounts — including the configured IG account id
  4. read test on the configured IG professional account (profile + one media)
  5. insights-permission probe (account insights endpoint, dry read)

Optional operator-approved write probes (off by default):
  --probe-container <public-image-url>
  --probe-publish <public-image-url> [--i-understand-this-publishes]

Usage:
  .venv\\Scripts\\python.exe scripts\\verify_meta_unified.py
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone

import aiohttp
from dotenv import load_dotenv

REQUIRED_SCOPES = {
    "instagram_basic",
    "instagram_content_publish",
    "instagram_manage_comments",
    "instagram_manage_insights",
}

SUMMARY_KEYS = [
    "token_valid",
    "system_user",
    "assigned_account",
    "configured_account",
    "profile_read",
    "media_read",
    "insights_read",
    "scopes",
    "container_probe",
    "publish_probe",
]


def ts_to_iso(ts) -> str:
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return str(ts)
    if ts == 0:
        return "never (0)"
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def scrub(text: object, token: str) -> str:
    value = str(text)
    return value.replace(token, "***") if token else value


async def get(
    session: aiohttp.ClientSession,
    base: str,
    token: str,
    path: str,
    params: dict | None = None,
):
    url = f"{base}/{path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with session.get(url, params=params or {}, headers=headers) as resp:
            try:
                data = await resp.json(content_type=None)
            except Exception:
                data = {"_unparseable": await resp.text()}
            return resp.status, data
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        return 0, {"error": {"message": f"network error: {scrub(e, token)}"}}


async def post(
    session: aiohttp.ClientSession,
    base: str,
    token: str,
    path: str,
    data: dict | None = None,
):
    url = f"{base}/{path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with session.post(url, data=data or {}, headers=headers) as resp:
            try:
                payload = await resp.json(content_type=None)
            except Exception:
                payload = {"_unparseable": await resp.text()}
            return resp.status, payload
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        return 0, {"error": {"message": f"network error: {scrub(e, token)}"}}


def fmt_err(data, token: str) -> str:
    err = (data or {}).get("error") or {}
    text = f"{err.get('message', data)} (code={err.get('code')}, subcode={err.get('error_subcode')})"
    return scrub(text, token)


def has_error(status: int, data) -> bool:
    return status >= 400 or (isinstance(data, dict) and "error" in data)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify a Meta Unified Login token without printing secrets."
    )
    parser.add_argument(
        "--probe-container",
        metavar="PUBLIC_IMAGE_URL",
        help="operator-approved write probe: create one image container and poll it, but never publish it",
    )
    parser.add_argument(
        "--probe-publish",
        metavar="PUBLIC_IMAGE_URL",
        help="operator-approved write probe: create and publish one real Instagram post",
    )
    parser.add_argument(
        "--i-understand-this-publishes",
        action="store_true",
        help="required non-interactive confirmation for --probe-publish",
    )
    return parser.parse_args()


def validate_public_image_url(url: str | None) -> bool:
    return bool(url and url.startswith(("https://", "http://")))


def print_summary(summary: dict[str, str]) -> None:
    print("SUMMARY " + " ".join(f"{key}={summary[key]}" for key in SUMMARY_KEYS))


async def create_container_and_poll(
    session: aiohttp.ClientSession,
    base: str,
    token: str,
    ig_id: str,
    image_url: str,
    caption: str,
) -> tuple[str | None, str]:
    status, data = await post(
        session,
        base,
        token,
        f"{ig_id}/media",
        {"image_url": image_url, "caption": caption},
    )
    if has_error(status, data):
        print(f"  container create FAIL ({status}): {fmt_err(data, token)}")
        return None, "FAIL"
    container_id = str((data or {}).get("id") or "")
    if not container_id:
        print(f"  container create FAIL: missing container id in response {scrub(data, token)}")
        return None, "FAIL"
    print(f"  container created: id={container_id}; polling status")

    for attempt in range(20):
        status, data = await get(
            session,
            base,
            token,
            container_id,
            {"fields": "status_code"},
        )
        if has_error(status, data):
            print(f"  container status FAIL ({status}): {fmt_err(data, token)}")
            return container_id, "FAIL"
        container_status = (data or {}).get("status_code")
        print(f"  container status[{attempt + 1}]: {container_status}")
        if container_status == "FINISHED":
            return container_id, "PASS"
        if container_status in ("ERROR", "EXPIRED"):
            return container_id, "FAIL"
        await asyncio.sleep(3)

    print("  container status FAIL: polling timeout")
    return container_id, "FAIL"


async def main() -> int:
    args = parse_args()

    # Publish confirmation is validated before any network traffic at all.
    if args.probe_publish and not args.i_understand_this_publishes:
        if sys.stdin.isatty():
            try:
                typed = input(
                    "Type exactly PUBLISH to create and publish a real Instagram post: "
                ).strip()
            except EOFError:
                typed = ""
            if typed != "PUBLISH":
                print("REFUSED: publish probe confirmation did not match PUBLISH.")
                return 2
        else:
            print(
                "REFUSED: --probe-publish requires --i-understand-this-publishes "
                "in non-interactive mode."
            )
            return 2

    for url in (args.probe_container, args.probe_publish):
        if url and not validate_public_image_url(url):
            print("FAIL: probe media must be an already-public http(s) URL, not a local path.")
            return 2

    load_dotenv()
    token = os.getenv("META_UNIFIED_ACCESS_TOKEN", "").strip()
    configured_ig_id = os.getenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "").strip()
    api_version = os.getenv("META_UNIFIED_API_VERSION", "v24.0").strip()
    base = f"https://graph.facebook.com/{api_version}"

    summary = {key: "SKIP" for key in SUMMARY_KEYS}
    if not token:
        print("FAIL: META_UNIFIED_ACCESS_TOKEN is not set in environment/.env")
        summary["token_valid"] = "FAIL"
        print_summary(summary)
        return 1

    print(f"token loaded: len={len(token)} (value never printed)")
    print(f"graph base:   {base}\n")
    failures = 0

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        # ---- 1. debug_token -------------------------------------------------
        print("== 1. debug_token introspection ==")
        status, data = await get(s, base, token, "debug_token", {"input_token": token})
        info = (data or {}).get("data") or {}
        if status >= 400 or not info:
            print(f"  WARN ({status}): {fmt_err(data, token)}")
            print("  note: some system-user tokens cannot introspect themselves;")
            print("        continuing with live probes instead.\n")
            summary["token_valid"] = "WARN"
            summary["scopes"] = "SKIP"
        else:
            print(f"  is_valid:              {info.get('is_valid')}")
            print(f"  type:                  {info.get('type')}")
            print(f"  app_id:                {info.get('app_id')}")
            print(f"  expires_at:            {ts_to_iso(info.get('expires_at', 0))}")
            print(f"  data_access_expires_at:{ts_to_iso(info.get('data_access_expires_at', 0))}")
            if info.get("is_valid") is True:
                summary["token_valid"] = "PASS"
            else:
                summary["token_valid"] = "FAIL"
                failures += 1

            scopes = info.get("scopes") or []
            granular = info.get("granular_scopes") or []
            granular_flat = sorted({
                part.strip()
                for g in granular
                if isinstance(g, dict)
                for part in (g.get("scope") or "").split(",")
                if part.strip()
            })
            if granular_flat:
                print(f"  granular scopes:       {', '.join(granular_flat)}")
            if scopes:
                print(f"  scopes:                {', '.join(scopes)}")

            if "scopes" not in info and "granular_scopes" not in info:
                print("  WARNING: debug_token did not report scope data")
                summary["scopes"] = "SKIP"
            else:
                have = {str(s).strip() for s in scopes if str(s).strip()} | set(granular_flat)
                missing = sorted(REQUIRED_SCOPES - have)
                if missing:
                    print(f"  MISSING permissions:   {', '.join(missing)}  <-- add to configuration, regenerate token")
                    summary["scopes"] = "FAIL"
                    failures += 1
                else:
                    print("  all 4 required instagram_* permissions present")
                    summary["scopes"] = "PASS"
            print()

        # ---- 2. /me identity -------------------------------------------------
        print("== 2. /me (system user identity) ==")
        status, data = await get(s, base, token, "me", {"fields": "id,name,client_business_id"})
        if has_error(status, data):
            print(f"  FAIL ({status}): {fmt_err(data, token)}\n")
            summary["system_user"] = "FAIL"
            failures += 1
        else:
            print(f"  id:                  {data.get('id')}")
            print(f"  name:                {data.get('name')}")
            print(f"  client_business_id:  {data.get('client_business_id')}\n")
            summary["system_user"] = "PASS" if data.get("client_business_id") else "WARN"

        # ---- 3. assigned instagram accounts ---------------------------------
        print("== 3. /me/assigned_instagram_accounts ==")
        status, data = await get(
            s,
            base,
            token,
            "me/assigned_instagram_accounts",
            {"fields": "id,username,name"},
        )
        accounts = (data or {}).get("data") or []
        ig_id = None
        if has_error(status, data):
            print(f"  FAIL ({status}): {fmt_err(data, token)}\n")
            summary["assigned_account"] = "FAIL"
            failures += 1
        elif not accounts:
            print("  FAIL: empty list — the IG account was not shared with this token.\n")
            summary["assigned_account"] = "FAIL"
            failures += 1
        else:
            summary["assigned_account"] = "PASS"
            for a in accounts:
                print(f"  ig account: id={a.get('id')}  username=@{a.get('username')}  name={a.get('name')}")
            print()
            account_ids = {str(a.get("id")) for a in accounts}
            if configured_ig_id:
                if configured_ig_id in account_ids:
                    ig_id = configured_ig_id
                    summary["configured_account"] = "PASS"
                    print(f"  configured account id {configured_ig_id} is visible to this token.\n")
                else:
                    print("FAIL: INSTAGRAM_BUSINESS_ACCOUNT_ID is not visible to this unified token.")
                    print(f"  configured id: {configured_ig_id}\n")
                    summary["configured_account"] = "FAIL"
                    failures += 1
            else:
                ig_id = str(accounts[0].get("id"))
                summary["configured_account"] = "WARN"
                print(
                    "  WARNING: INSTAGRAM_BUSINESS_ACCOUNT_ID is not set; "
                    "using the first assigned account for diagnostics only.\n"
                )

        # ---- 4. profile + media read ----------------------------------------
        if ig_id:
            print(f"== 4. read test on configured IG account {ig_id} ==")
            status, data = await get(
                s,
                base,
                token,
                str(ig_id),
                {"fields": "id,username,name,followers_count,media_count,profile_picture_url"},
            )
            if has_error(status, data):
                print(f"  profile FAIL ({status}): {fmt_err(data, token)}")
                summary["profile_read"] = "FAIL"
                failures += 1
            else:
                print(f"  @{data.get('username')} — {data.get('name')}")
                print(f"  followers={data.get('followers_count')}  media_count={data.get('media_count')}")
                summary["profile_read"] = "PASS"

            status, data = await get(
                s,
                base,
                token,
                f"{ig_id}/media",
                {"fields": "id,caption,timestamp,media_type,permalink", "limit": "1"},
            )
            items = (data or {}).get("data") or []
            if has_error(status, data):
                print(f"  media FAIL ({status}): {fmt_err(data, token)}")
                summary["media_read"] = "FAIL"
                failures += 1
            else:
                summary["media_read"] = "PASS"
                if items:
                    m = items[0]
                    cap = (m.get("caption") or "")[:60].replace("\n", " ")
                    print(f"  latest media: {m.get('id')} [{m.get('media_type')}] {m.get('timestamp')} \"{cap}...\"")
                else:
                    print("  media endpoint readable; account currently returned no media items")
            print()

            # ---- 5. insights probe -------------------------------------------
            print("== 5. insights permission probe ==")
            status, data = await get(
                s,
                base,
                token,
                f"{ig_id}/insights",
                {"metric": "reach", "period": "day", "metric_type": "total_value"},
            )
            if has_error(status, data):
                print(f"  insights FAIL ({status}): {fmt_err(data, token)}")
                print("  -> token lacks instagram_manage_insights (or wrong metric/period combo).")
                summary["insights_read"] = "FAIL"
                failures += 1
            else:
                rows = (data or {}).get("data") or []
                print(f"  insights OK — {len(rows)} metric row(s) returned (reach/day).")
                summary["insights_read"] = "PASS"
            print()
        else:
            print("== 4/5. profile/media/insights probes SKIP — no usable configured account ==\n")

        # ---- Optional operator-approved write probes -------------------------
        if args.probe_container or args.probe_publish:
            print("== optional write probe ==")
            if not ig_id:
                print("  SKIP: no usable configured IG account.")
            else:
                probe_url = args.probe_publish or args.probe_container
                caption = "Unified Login verification probe"
                container_id, container_result = await create_container_and_poll(
                    s, base, token, ig_id, probe_url, caption
                )
                summary["container_probe"] = container_result
                if container_result != "PASS":
                    failures += 1
                    summary["publish_probe"] = "SKIP"
                elif args.probe_publish:
                    status, data = await post(
                        s,
                        base,
                        token,
                        f"{ig_id}/media_publish",
                        {"creation_id": container_id},
                    )
                    if has_error(status, data):
                        print(f"  publish FAIL ({status}): {fmt_err(data, token)}")
                        summary["publish_probe"] = "FAIL"
                        failures += 1
                    else:
                        print(f"  publish PASS — media id: {(data or {}).get('id')}")
                        summary["publish_probe"] = "PASS"
                else:
                    print("  container-only probe finished; nothing was published.")
            print()

    print("=" * 50)
    print_summary(summary)
    if failures:
        print(f"RESULT: {failures} problem(s) — see FAIL lines above.")
        return 1
    print("RESULT: unified token verification completed without FAIL items.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

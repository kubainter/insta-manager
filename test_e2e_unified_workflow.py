import asyncio
import os
import re
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
from playwright.async_api import async_playwright


def free_port() -> int:
    """Allocate a free localhost port using a temporary socket bind."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# Headers required by the API trust boundary for mutating calls
LOCAL_CLIENT_HEADER = "X-Insta-Manager-Client"
LOCAL_CLIENT_VALUE = "local-ui"

MUTATING_HEADERS = {LOCAL_CLIENT_HEADER: LOCAL_CLIENT_VALUE}


async def run_e2e() -> None:
    # Isolated throwaway DB — E2E must never write into production publisher.db
    test_db = Path(tempfile.mkdtemp(prefix="insta_e2e_")) / "e2e_publisher.db"
    test_exports = tempfile.mkdtemp(prefix="insta_e2e_exports_")

    # Force deterministic/offline behavior for copy generation:
    # pin the chain to ollama and point it at a dead port — every real
    # provider (cloud keys, botex_cloud) is skipped, template fallback wins.
    env = {
        **os.environ,
        "PUBLISHER_DB": str(test_db),
        "PUBLISHER_EXPORT_DIR": test_exports,
        "LLM_PROVIDER_CHAIN": "ollama",
        "OLLAMA_BASE_URL": "http://127.0.0.1:9",
        "RADAR_AUTOPOPULATE_ENABLED": "0",
        "PUBLISHER_DISABLE_DOTENV": "1",
    }

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    server = subprocess.Popen([
        r".\.venv\Scripts\python.exe",
        "-m", "uvicorn",
        "main:app",
        "--host", "127.0.0.1",
        "--port", str(port),
    ], env=env)

    # Wait for server readiness via HTTP polling
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if httpx.get(f"{base_url}/api/kanban", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    else:
        raise RuntimeError("E2E server did not become ready")

    card_id = None
    browser = None
    media_file = None
    try:
        # Create a card with draft notes and game.
        # board_game_id FKs into board_games — the shelf CSV sync runs during
        # server startup, so retry until the seed data is in place.
        res = None
        for _ in range(30):
            res = httpx.post(
                f"{base_url}/api/kanban",
                json={
                    "title": "E2E Nemesis Solo Play",
                    "status": "ideas",
                    "draft_notes": "Królowa intruzów pokonana w ostatniej turze dzięki granatowi!",
                    "board_game_id": "167791",  # Terraforming Mars or similar in DB
                },
                headers=MUTATING_HEADERS,
            )
            if res.status_code == 200:
                break
            time.sleep(1)
        assert res is not None and res.status_code == 200
        card_data = res.json()
        card_id = card_data["id"]

        # Seed a deterministic pre-existing post state BEFORE opening the
        # browser — staged generation must not overwrite it, and undo must
        # restore it exactly.
        PREEXISTING_CAPTION = "E2E preexisting caption"
        post_res = httpx.get(f"{base_url}/api/posts/by-card/{card_id}")
        assert post_res.status_code == 200
        post_id = post_res.json()["id"]
        seed = httpx.put(
            f"{base_url}/api/posts/{post_id}",
            json={
                "base_caption_version": post_res.json()["caption_version"],
                "caption": PREEXISTING_CAPTION,
                "generated_caption": PREEXISTING_CAPTION,
                "threads_caption": None,
                "hook_type": None,
            },
            headers=MUTATING_HEADERS,
        )
        assert seed.status_code == 200, seed.text

        def backend_post():
            r = httpx.get(f"{base_url}/api/posts/by-card/{card_id}")
            assert r.status_code == 200
            return r.json()

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page()

            # 1. Open Dashboard
            await page.goto(f"{base_url}/")
            await page.wait_for_selector(f"[data-card-id='{card_id}']", timeout=5000)
            card_el = page.locator(f"[data-card-id='{card_id}']")

            # Check closed card summary + explicit details expansion (Plan 005)
            card_text = await card_el.inner_text()
            assert "Rozwijaj post w Studio" in card_text
            details_toggle = card_el.get_by_role("button", name="Pokaż szczegóły karty")
            await details_toggle.click()
            await page.wait_for_timeout(150)
            expanded_text = await card_el.inner_text()
            assert "Królowa intruzów pokonana" in expanded_text
            print("[OK] Card renders summary, expands details with notes preview, and has 'Rozwijaj post w Studio'")

            # 2. Click 'Rozwijaj post w Studio'
            studio_btn = card_el.locator("button:has-text('Rozwijaj post w Studio')")
            await studio_btn.click()
            await page.wait_for_timeout(500)

            # Check Global Active Banner appeared
            banner = page.locator("text=Aktywny Projekt")
            assert await banner.is_visible()
            assert await page.locator("text=E2E Nemesis Solo Play").first.is_visible()
            print("[OK] Global Active Project Banner appeared with card title")

            # Check we transitioned to Studio 4K tab
            assert await page.locator("text=Tabletop Studio 4K").is_visible()
            print("[OK] Transitioned automatically to Studio 4K")

            # 3. Check quick jump to Copywriter from the banner (role-based selector)
            copy_btn = page.get_by_role("button", name="Copywriter").first
            await copy_btn.click()
            await page.wait_for_timeout(500)

            # Check we transitioned to Copywriter
            assert await page.locator("text=Anti-Slop Copywriting Studio").is_visible()
            # Check creatorNotes textarea is pre-filled with the draft notes
            notes_val = await page.locator("textarea[placeholder*='W 5. rund']").input_value()
            assert "Królowa intruzów pokonana" in notes_val
            print(f"[OK] Copywriter textarea pre-filled with notes: '{notes_val}'")

            # 4. Staged generation contract (plan 039):
            #    hooks -> free selection -> explicit compose -> apply -> undo.

            # Both cost-bearing buttons must advertise their LLM cost
            gen_btn = page.locator('[data-testid="generate-hooks-btn"]')
            assert "(1 LLM)" in await gen_btn.inner_text()
            print("[OK] Generate button label exposes '(1 LLM)'")

            # 4a. Generate hooks — must NOT mutate the post
            await gen_btn.click()
            await page.wait_for_selector(".grid button:has-text('Sytuacyjny')", timeout=10000)
            print("[OK] Hooks generated successfully")

            post_data = backend_post()
            assert post_data["generated_caption"] == PREEXISTING_CAPTION, \
                f"hooks generation mutated post: {post_data['generated_caption']!r}"
            print("[OK] Hook generation did not mutate backend post")

            # 4b. Selecting a hook is free/local — no compose, no writes.
            # Pick a NON-default variant (Dylemat) so the undo-symmetry
            # assertions below can tell the operator-visible selection apart
            # from the 'situational' fallback default (plan 047).
            dilemma_hook = page.locator(".grid button:has-text('Dylemat')").first
            await dilemma_hook.click()
            await page.wait_for_timeout(1000)
            post_data = backend_post()
            assert post_data["generated_caption"] == PREEXISTING_CAPTION, \
                f"hook selection mutated post: {post_data['generated_caption']!r}"
            assert await page.locator('[data-testid="caption-proposal"]').count() == 0
            print("[OK] Hook selection is local — post unchanged, no proposal composed")

            # 4c. Explicit compose — staged only, still no backend mutation
            compose_btn = page.locator('[data-testid="compose-caption-btn"]')
            assert "(1 LLM)" in await compose_btn.inner_text()
            print("[OK] Compose button label exposes '(1 LLM)'")
            await compose_btn.click()
            await page.wait_for_selector('[data-testid="caption-proposal"]', timeout=10000)
            post_data = backend_post()
            assert post_data["generated_caption"] == PREEXISTING_CAPTION, \
                f"compose mutated post before apply: {post_data['generated_caption']!r}"
            print("[OK] Composed caption is a staged proposal — post still unchanged")

            # Plan 047: while a proposal is staged, the preview hashtag counter
            # reflects the PROPOSAL and carries the '(propozycja)' honesty suffix.
            counter = page.locator("text=/\\(propozycja\\)/").first
            assert await counter.is_visible(), "staged proposal must mark the counter with '(propozycja)'"
            counter_text = await counter.inner_text()
            assert re.search(r"hashtagi: \d+/5 \(propozycja\)", counter_text), f"counter: {counter_text!r}"
            print(f"[OK] Staged proposal drives the hashtag counter: '{counter_text.strip()}'")

            # 4d. Apply — NOW the post is written with generated content
            await page.locator('[data-testid="apply-caption-proposal"]').click()
            await page.wait_for_selector('[data-testid="undo-caption-apply"]', timeout=5000)
            deadline = time.time() + 5
            post_data = backend_post()
            while post_data["generated_caption"] == PREEXISTING_CAPTION and time.time() < deadline:
                await page.wait_for_timeout(250)
                post_data = backend_post()
            assert post_data["generated_caption"] != PREEXISTING_CAPTION
            assert post_data["generated_caption"] and len(post_data["generated_caption"]) > 0
            assert post_data["caption"] == post_data["generated_caption"]
            print("[OK] Apply wrote generated caption to backend post")

            # Plan 047 counter honesty: after apply the proposal is gone, so the
            # '(propozycja)' suffix must disappear from the counter.
            await page.wait_for_timeout(500)
            assert await page.locator("text=/\\(propozycja\\)/").count() == 0, \
                "applied proposal must not keep the '(propozycja)' counter suffix"
            print("[OK] Counter suffix gone after apply")

            # Plan 047 undo symmetry trap: change the visible hook selection
            # AFTER apply. Undo must restore what the operator saw BEFORE apply
            # (Dylemat), not merely the persisted hook_type (null here).
            situational_hook = page.locator(".grid button:has-text('Sytuacyjny')").first
            if await situational_hook.count() > 0:
                await situational_hook.click()
                await page.wait_for_timeout(300)

            # 4e. Undo — restores the exact pre-apply text state
            await page.locator('[data-testid="undo-caption-apply"]').click()
            await page.wait_for_timeout(1000)
            deadline = time.time() + 5
            post_data = backend_post()
            while post_data["generated_caption"] != PREEXISTING_CAPTION and time.time() < deadline:
                await page.wait_for_timeout(250)
                post_data = backend_post()
            assert post_data["caption"] == PREEXISTING_CAPTION, f"undo caption: {post_data['caption']!r}"
            assert post_data["generated_caption"] == PREEXISTING_CAPTION
            assert post_data["threads_caption"] is None, f"undo threads: {post_data['threads_caption']!r}"
            assert post_data["hook_type"] is None, f"undo hook_type: {post_data['hook_type']!r}"
            print("[OK] Undo restored exact pre-apply caption/threads/hook state")

            # Plan 047: undo restores the operator-VISIBLE hook selection (what
            # they saw before apply — Dylemat), not the post-apply fiddle
            # (Sytuacyjny) and not only the persisted hook_type.
            dilemma_cls = await page.locator(".grid button:has-text('Dylemat')").first.get_attribute("class") or ""
            assert "ig-ring" in dilemma_cls, \
                f"undo must restore the pre-apply visible hook selection (Dylemat); class={dilemma_cls!r}"
            situational_cls = await page.locator(".grid button:has-text('Sytuacyjny')").first.get_attribute("class") or ""
            assert "ig-ring" not in situational_cls, \
                f"post-apply selection fiddle must not survive undo; class={situational_cls!r}"
            print("[OK] Undo restored the operator-visible hook selection (Dylemat)")

            # 4f. Two browser sessions editing the same caption must not be
            # last-write-wins: session B sees a conflict panel and can choose
            # the server version explicitly.
            page_b = await browser.new_page()
            await page_b.goto(f"{base_url}/#/copy/{card_id}")
            await page_b.wait_for_selector('[data-app-ready="true"]', timeout=10000)
            await page_b.wait_for_selector('#live-caption', timeout=5000)

            conflict_a = "E2E conflict version A"
            conflict_b = "E2E conflict version B"
            await page.locator('#live-caption').fill(conflict_a)
            deadline = time.time() + 6
            post_data = backend_post()
            while post_data["caption"] != conflict_a and time.time() < deadline:
                time.sleep(0.2)
                post_data = backend_post()
            assert post_data["caption"] == conflict_a, f"session A autosave did not persist: {post_data['caption']!r}"

            await page_b.locator('#live-caption').fill(conflict_b)
            await page_b.wait_for_selector('[data-testid="caption-conflict-panel"]', timeout=6000)
            panel_text = await page_b.locator('[data-testid="caption-conflict-panel"]').inner_text()
            assert conflict_a in panel_text, f"conflict panel missing server version A: {panel_text!r}"
            assert conflict_b in panel_text, f"conflict panel missing local/attempted version B: {panel_text!r}"
            print("[OK] Second browser session surfaced caption conflict instead of overwriting")

            await page_b.locator('[data-testid="caption-conflict-use-server"]').click()
            deadline = time.time() + 5
            while await page_b.locator('#live-caption').input_value() != conflict_a and time.time() < deadline:
                await page_b.wait_for_timeout(150)
            assert await page_b.locator('#live-caption').input_value() == conflict_a
            await page_b.close()
            post_data = backend_post()
            assert post_data["caption"] == conflict_a, f"session B silently overwrote server caption: {post_data['caption']!r}"
            print("[OK] Conflict resolution loaded server version without silent overwrite")

            # Approval is gated server-side by the media preflight (Plan 021+):
            # a post without valid Instagram media cannot be approved, so attach
            # a conforming 1080x1350 JPEG before clicking "Zatwierdź".
            from PIL import Image
            uploads = Path("assets/uploads")
            uploads.mkdir(parents=True, exist_ok=True)
            media_file = uploads / f"e2e_media_{card_id}.jpg"
            Image.new("RGB", (1080, 1350), (65, 105, 145)).save(media_file, format="JPEG", quality=90)
            media_update = httpx.put(
                f"{base_url}/api/posts/{post_data['id']}",
                json={"media_paths": [media_file.as_posix()]},
                headers=MUTATING_HEADERS,
            )
            assert media_update.status_code == 200, media_update.text
            print("[OK] Valid 4:5 JPEG attached to post (pre-approval media gate requirement)")

            # 5. Approve the card from the top banner
            approve_btn = page.locator("button:has-text('Zatwierdź')").first
            await approve_btn.click()
            await page.wait_for_timeout(500)

            # Check Kanban board reflects approved status - use role-based tab selector
            pipeline_tab = page.get_by_role("tab", name="Pipeline")
            await pipeline_tab.click()
            await page.wait_for_timeout(500)
            approved_col = page.locator("#kanban-col-approved")
            assert await approved_col.locator(f"[data-card-id='{card_id}']").is_visible()
            print("[OK] Card moved to 'approved' column in Kanban!")

            # 6. Expand card details and click 'Eksportuj pakiet'
            approved_card = approved_col.locator(f"[data-card-id='{card_id}']")
            approved_toggle = approved_card.get_by_role("button", name="Pokaż szczegóły karty")
            if await approved_toggle.count() > 0:
                await approved_toggle.click()
                await page.wait_for_timeout(150)
            export_btn = approved_card.locator("button:has-text('Eksportuj pakiet')")
            await export_btn.click()
            await page.wait_for_timeout(1000)

            # Check we transitioned to Export tab
            assert await page.locator("text=Pakiety Publikacyjne").is_visible()
            print("[OK] Transitioned to Export tab, export package generated!")

            await browser.close()
            browser = None
            print("\nALL E2E WORKFLOW TESTS PASSED PERFECTLY!")

    finally:
        # Cleanup: delete the created card if creation succeeded
        if card_id is not None:
            try:
                httpx.delete(f"{base_url}/api/kanban/{card_id}", headers=MUTATING_HEADERS)
            except Exception:
                pass  # Best effort

        # Close browser if still open
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass

        # Remove the generated validation media
        if media_file is not None:
            try:
                media_file.unlink(missing_ok=True)
            except Exception:
                pass

        # Terminate the server process tree on Windows
        try:
            subprocess.run(
                f"taskkill /F /T /PID {server.pid}",
                shell=True,
                capture_output=True,
                timeout=5,
            )
        except Exception:
            pass  # Best effort - process may already be gone


if __name__ == "__main__":
    asyncio.run(run_e2e())
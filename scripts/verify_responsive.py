"""Automated responsive, touch-target, and keyboard verification matrix (Plan 004, Plan 064, Plan 065).

Spawns an isolated uvicorn instance on a free localhost port with a throwaway
SQLite DB and export directory, seeds a sample Kanban card, and verifies five
viewports plus keyboard tab navigation via Playwright.

Plan 064 extends the mobile viewport (390x844) to every tab: overflow, clipped
elements, the 13 px mobile font floor and the 44 px touch-target floor, plus the
mobile stage-tab Pipeline and the active-project bar with a card active.

Plan 065 adds content-tab ergonomics at 390x844: Copywriter preview above the
handoff stack, Studio preview above the control toolbelt with a short mobile
canvas, the Candidates mobile font floor + due-only checkbox/label sizes, and Shelf
button hit areas.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from playwright.async_api import async_playwright

MUTATING_HEADERS = {"X-Insta-Manager-Client": "local-ui"}


@dataclass(frozen=True)
class ViewportSpec:
    name: str
    width: int
    height: int
    touch: bool


VIEWPORTS: tuple[ViewportSpec, ...] = (
    ViewportSpec("mobile", 390, 844, touch=True),
    ViewportSpec("tablet", 768, 1024, touch=True),
    ViewportSpec("small laptop", 1024, 768, touch=False),
    ViewportSpec("laptop", 1280, 800, touch=False),
    ViewportSpec("wide desktop", 1920, 1080, touch=False),
)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_server(base_url: str, timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            resp = httpx.get(f"{base_url}/api/kanban", timeout=1.0)
            if resp.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"Server at {base_url} did not become ready within {timeout_s}s")


def seed_sample_card(base_url: str) -> str:
    """Create a sample Kanban card so card controls and move <select> are verified."""
    last_status = None
    for _ in range(20):
        resp = httpx.post(
            f"{base_url}/api/kanban",
            json={
                "title": "Responsive Matrix Verification Card",
                "status": "ideas",
                "draft_notes": "Krótka notatka do weryfikacji responsywności kart Kanban.",
            },
            headers=MUTATING_HEADERS,
            timeout=5.0,
        )
        last_status = resp.status_code
        if resp.status_code == 200:
            return str(resp.json()["id"])
        time.sleep(0.5)
    raise RuntimeError(f"Failed to seed sample Kanban card (last HTTP {last_status})")


VIEWPORT_EVAL_JS = """
({ isTouch, fontFloor = 11 }) => {
  const isVisible = (el) => {
    if (!el || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };

  const labelFor = (el) => {
    const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
    const aria = el.getAttribute('aria-label') || '';
    const title = el.getAttribute('title') || '';
    const tag = el.tagName.toLowerCase();
    const label = aria || text || title || el.id || el.className.toString().slice(0, 40);
    return `${tag}(${label.slice(0, 45)})`;
  };

  // 1. Horizontal overflow
  const bodyScrollW = document.body.scrollWidth;
  const clientW = document.documentElement.clientWidth;
  const overflow = bodyScrollW > clientW;

  // 2. Active tab count
  const activeTabs = Array.from(document.querySelectorAll('[role="tab"][aria-selected="true"]')).filter(isVisible);

  // 3. Visible tabpanel count
  const visiblePanels = Array.from(document.querySelectorAll('[role="tabpanel"]')).filter(isVisible);

  // 4. Button target sizes (24px floor everywhere; 44px on touch unless explicit inline-icon exception)
  const minBtnHeight = isTouch ? 44 : 24;
  const smallButtons = [];
  for (const btn of document.querySelectorAll('button')) {
    if (!isVisible(btn)) continue;
    const rect = btn.getBoundingClientRect();
    if (rect.height < 24) {
      smallButtons.push(`${labelFor(btn)}:${rect.height.toFixed(1)}px<24px`);
    } else if (isTouch && rect.height < minBtnHeight) {
      // Allow documented inline icon exception only if explicitly marked
      if (btn.dataset.touchException === 'inline-icon') continue;
      smallButtons.push(`${labelFor(btn)}:${rect.height.toFixed(1)}px<${minBtnHeight}px`);
    } else if (isTouch && rect.width < minBtnHeight) {
      // Icon-only controls (no visible text) must also be 44px wide on touch
      const text = (btn.innerText || btn.textContent || '').replace(/\\s+/g, '');
      if (!text && btn.dataset.touchException !== 'inline-icon') {
        smallButtons.push(`${labelFor(btn)}:${rect.width.toFixed(1)}px<${minBtnHeight}px(width)`);
      }
    }
  }

  // 5. Minimum font-size floor for visible text-bearing elements
  const smallFonts = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const checkedEls = new Set();
  let node;
  while ((node = walker.nextNode())) {
    if (!node.nodeValue || !node.nodeValue.trim()) continue;
    const el = node.parentElement;
    if (!el || checkedEls.has(el) || !isVisible(el)) continue;
    checkedEls.add(el);
    if (el.getAttribute('aria-hidden') === 'true' || el.dataset.decorative === 'true') continue;
    const fs = parseFloat(window.getComputedStyle(el).fontSize || '0');
    if (fs > 0 && fs < fontFloor) {
      smallFonts.push(`${labelFor(el)}:${fs.toFixed(1)}px<${fontFloor}px`);
    }
  }

  // 6. Header overlap with first visible main heading
  let headerOverlap = false;
  let headerOverlapDetail = '';
  const header = document.querySelector('header');
  const main = document.querySelector('main');
  if (header && main && isVisible(header)) {
    const hRect = header.getBoundingClientRect();
    const headings = Array.from(main.querySelectorAll('h1, h2, h3')).filter(isVisible);
    if (headings.length > 0) {
      const firstH = headings[0].getBoundingClientRect();
      // Sticky header should not cover the entire or top half of the first heading
      if (firstH.bottom <= hRect.bottom || firstH.top < hRect.bottom - 4) {
        headerOverlap = true;
        headerOverlapDetail = `header.bottom=${hRect.bottom.toFixed(1)} vs heading.top=${firstH.top.toFixed(1)}`;
      }
    }
  }

  return {
    bodyScrollW,
    clientW,
    overflow,
    activeTabCount: activeTabs.length,
    visiblePanelCount: visiblePanels.length,
    smallButtons: smallButtons.slice(0, 8),
    smallButtonCount: smallButtons.length,
    smallFonts: smallFonts.slice(0, 8),
    smallFontCount: smallFonts.length,
    headerOverlap,
    headerOverlapDetail,
    coarsePointer: window.matchMedia('(pointer: coarse)').matches,
  };
}
"""


TAB_EVAL_JS = """
({ isTouch, activeBarOnly, fontFloor = 11 }) => {
  const isVisible = (el) => {
    if (!el || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
      return false;
    }
    if (el.classList && el.classList.contains('sr-only')) return false;
    if (style.clip && style.clip !== 'auto') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };

  const labelFor = (el) => {
    const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
    const aria = el.getAttribute('aria-label') || '';
    const title = el.getAttribute('title') || '';
    const tag = el.tagName.toLowerCase();
    const label = aria || text || title || el.id || el.className.toString().slice(0, 40);
    return `${tag}(${label.slice(0, 45)})`;
  };

  let root = document.body;
  let barHeight = null;
  if (activeBarOnly) {
    const header = document.querySelector('header');
    const bar = header ? header.nextElementSibling : null;
    if (!bar || !(bar.textContent || '').includes('Aktywny projekt')) {
      return { missingBar: true };
    }
    root = bar;
    barHeight = bar.getBoundingClientRect().height;
  }

  const clientW = document.documentElement.clientWidth;
  const scrollW = document.body.scrollWidth;

  // Clipping: a visible element may not extend past the viewport unless it sits inside
  // a horizontally scrollable container (the container itself is still checked).
  const insideScrollableX = (el) => {
    let p = el.parentElement;
    while (p && p !== document.documentElement) {
      const cs = window.getComputedStyle(p);
      if (cs.overflowX === 'auto' || cs.overflowX === 'scroll') return true;
      p = p.parentElement;
    }
    return false;
  };
  const clipped = [];
  const candidates = root === document.body ? document.body.querySelectorAll('*') : [root, ...root.querySelectorAll('*')];
  for (const el of candidates) {
    if (!isVisible(el)) continue;
    const rect = el.getBoundingClientRect();
    if (rect.right > clientW + 1 || rect.left < -1) {
      if (insideScrollableX(el)) continue;
      clipped.push(`${labelFor(el)}:left=${rect.left.toFixed(0)},right=${rect.right.toFixed(0)}`);
    }
  }

  // Touch targets: 44px floor for buttons (height always, width for icon-only)
  const minBtnHeight = isTouch ? 44 : 24;
  const smallButtons = [];
  for (const btn of root.querySelectorAll('button')) {
    if (!isVisible(btn)) continue;
    const rect = btn.getBoundingClientRect();
    if (rect.height < 24) {
      smallButtons.push(`${labelFor(btn)}:${rect.height.toFixed(1)}px<24px`);
    } else if (isTouch && rect.height < minBtnHeight) {
      if (btn.dataset.touchException === 'inline-icon') continue;
      smallButtons.push(`${labelFor(btn)}:${rect.height.toFixed(1)}px<${minBtnHeight}px`);
    } else if (isTouch && rect.width < minBtnHeight) {
      const text = (btn.innerText || btn.textContent || '').replace(/\\s+/g, '');
      if (!text && btn.dataset.touchException !== 'inline-icon') {
        smallButtons.push(`${labelFor(btn)}:${rect.width.toFixed(1)}px<${minBtnHeight}px(width)`);
      }
    }
  }

  // Minimum font-size floor for visible text-bearing elements
  const smallFonts = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const checkedEls = new Set();
  let node;
  while ((node = walker.nextNode())) {
    if (!node.nodeValue || !node.nodeValue.trim()) continue;
    const el = node.parentElement;
    if (!el || checkedEls.has(el) || !isVisible(el)) continue;
    checkedEls.add(el);
    if (el.getAttribute('aria-hidden') === 'true' || el.dataset.decorative === 'true') continue;
    const fs = parseFloat(window.getComputedStyle(el).fontSize || '0');
    if (fs > 0 && fs < fontFloor) {
      smallFonts.push(`${labelFor(el)}:${fs.toFixed(1)}px<${fontFloor}px`);
    }
  }

  return {
    missingBar: false,
    scrollW,
    clientW,
    overflow: scrollW > clientW + 1,
    clipped: clipped.slice(0, 6),
    clippedCount: clipped.length,
    smallButtons: smallButtons.slice(0, 8),
    smallButtonCount: smallButtons.length,
    smallFonts: smallFonts.slice(0, 8),
    smallFontCount: smallFonts.length,
    barHeight,
    coarsePointer: window.matchMedia('(pointer: coarse)').matches,
  };
}
"""

MOBILE_TAB_IDS: tuple[str, ...] = ("kanban", "photo", "copy", "shelf", "candidates", "forum", "export")
MOBILE_KANBAN_STAGES: tuple[str, ...] = ("ideas", "preparing", "studio", "approved", "scheduled", "published", "archived")


async def visible_kanban_columns(page) -> list[str]:
    """Ids of Kanban column card-lists whose ancestor chain is displayed."""
    return await page.evaluate(
        """() => Array.from(document.querySelectorAll('[id^="kanban-col-"]'))
            .filter((el) => {
              let node = el;
              while (node && node !== document.body) {
                if (window.getComputedStyle(node).display === 'none') return false;
                node = node.parentElement;
              }
              return true;
            })
            .map((el) => el.id)"""
    )


async def check_all_tabs(page, card_id: str) -> list[str]:
    """Plan 064: verify every tab at 390x844 (overflow, clipping, fonts, touch floor)."""
    failures: list[str] = []

    for tab in MOBILE_TAB_IDS:
        await page.click(f"#tab-{tab}")
        await page.wait_for_timeout(300)
        res = await page.evaluate(TAB_EVAL_JS, {"isTouch": True, "activeBarOnly": False, "fontFloor": 12.5})
        issues: list[str] = []
        if res["overflow"]:
            issues.append(f"overflow({res['scrollW']}>{res['clientW']})")
        if res["clippedCount"] > 0:
            issues.append(f"clipped({res['clippedCount']}): {', '.join(res['clipped'])}")
        if res["smallFontCount"] > 0:
            issues.append(f"smallFonts({res['smallFontCount']}): {', '.join(res['smallFonts'])}")
        if res["smallButtonCount"] > 0:
            issues.append(f"smallButtons({res['smallButtonCount']}): {', '.join(res['smallButtons'])}")
        status = "PASS" if not issues else "FAIL"
        if issues:
            failures.append(f"tab {tab}: {'; '.join(issues)}")
        summary = "ok" if not issues else "; ".join(issues)
        print(
            f"[{status}] mobile tab {tab:<10} | w={res['scrollW']}/{res['clientW']} | {summary}"
        )

    # Pipeline on a phone: one stage column at a time, 7-button stage strip
    await page.click("#tab-kanban")
    await page.wait_for_timeout(300)
    stage_issues: list[str] = []
    stage_buttons = await page.locator("[data-testid^='mobile-stage-']").count()
    if stage_buttons != len(MOBILE_KANBAN_STAGES):
        stage_issues.append(
            f"stage strip has {stage_buttons} buttons, expected {len(MOBILE_KANBAN_STAGES)}"
        )
    visible_cols = await visible_kanban_columns(page)
    if visible_cols != ["kanban-col-ideas"]:
        stage_issues.append(f"default stage shows {visible_cols}")
    if await page.locator("[data-testid='mobile-stage-preparing']").count() == 1:
        await page.click("[data-testid='mobile-stage-preparing']")
        await page.wait_for_timeout(300)
        visible_cols = await visible_kanban_columns(page)
        if visible_cols != ["kanban-col-preparing"]:
            stage_issues.append(f"after clicking preparing stage shows {visible_cols}")
        await page.click("[data-testid='mobile-stage-ideas']")
        await page.wait_for_timeout(300)
    else:
        stage_issues.append("missing [data-testid='mobile-stage-preparing']")
    status = "PASS" if not stage_issues else "FAIL"
    if stage_issues:
        failures.append("mobile kanban stages: " + "; ".join(stage_issues))
    print(
        f"[{status}] mobile stages      | 1 column + 7 stage tabs | "
        f"{'ok' if not stage_issues else '; '.join(stage_issues)}"
    )

    # Active card: the active-project bar must wrap instead of clipping
    await page.click(f"[data-card-id='{card_id}'] [data-testid='card-open-studio']")
    await page.wait_for_timeout(400)
    bar = await page.evaluate(TAB_EVAL_JS, {"isTouch": True, "activeBarOnly": True, "fontFloor": 12.5})
    bar_issues: list[str] = []
    if bar.get("missingBar"):
        bar_issues.append("active-project bar not rendered")
    else:
        if bar["clippedCount"] > 0:
            bar_issues.append(f"clipped({bar['clippedCount']}): {', '.join(bar['clipped'])}")
        if bar["smallFontCount"] > 0:
            bar_issues.append(f"smallFonts({bar['smallFontCount']}): {', '.join(bar['smallFonts'])}")
        if bar["smallButtonCount"] > 0:
            bar_issues.append(
                f"smallButtons({bar['smallButtonCount']}): {', '.join(bar['smallButtons'])}"
            )
    status = "PASS" if not bar_issues else "FAIL"
    if bar_issues:
        failures.append("active-project bar: " + "; ".join(bar_issues))
    bar_height = "n/a" if bar.get("missingBar") else f"{bar['barHeight']:.0f}px"
    print(
        f"[{status}] mobile active bar  | height={bar_height} | "
        f"{'ok' if not bar_issues else '; '.join(bar_issues)}"
    )

    return failures


async def check_content_ergonomics(page) -> list[str]:
    """Plan 065: content-tab ergonomics at 390x844 with an active card open."""
    failures: list[str] = []

    def report(label: str, detail: str, issues: list[str], failure_key: str) -> None:
        status = "PASS" if not issues else "FAIL"
        if issues:
            failures.append(f"{failure_key}: {'; '.join(issues)}")
        print(f"[{status}] {label:<22} | {detail} | {'ok' if not issues else '; '.join(issues)}")

    # 1. Studio: preview canvas above the control toolbelt, short mobile canvas
    await page.click("#tab-photo")
    await page.wait_for_timeout(300)
    studio = await page.evaluate(
        """() => {
          const root = document.querySelector('#tabpanel-photo');
          if (!root) return { missing: 'tabpanel-photo' };
          const preview = root.querySelector('.tabletop-grid-bg');
          let toolbelt = null;
          for (const el of root.querySelectorAll('div')) {
            const cls = typeof el.className === 'string' ? el.className : '';
            if (cls.includes('lg:col-span-4') && cls.includes('space-y-5')) { toolbelt = el; break; }
          }
          if (!preview || !toolbelt) return { missing: 'preview or toolbelt' };
          const pr = preview.getBoundingClientRect();
          const tr = toolbelt.getBoundingClientRect();
          return {
            previewTop: pr.top + window.scrollY,
            toolbeltTop: tr.top + window.scrollY,
            previewHeight: pr.height,
          };
        }"""
    )
    studio_issues: list[str] = []
    if studio.get("missing"):
        studio_issues.append(f"missing {studio['missing']}")
        studio_detail = "missing"
    else:
        if studio["previewTop"] >= studio["toolbeltTop"]:
            studio_issues.append(
                f"preview.top={studio['previewTop']:.0f} >= toolbelt.top={studio['toolbeltTop']:.0f}"
            )
        if studio["previewHeight"] > 320:
            studio_issues.append(f"preview height {studio['previewHeight']:.0f}px > 320px")
        studio_detail = (
            f"preview.top={studio['previewTop']:.0f} < panel.top={studio['toolbeltTop']:.0f} | "
            f"h={studio['previewHeight']:.0f}px<=320"
        )
    report("mobile studio preview", studio_detail, studio_issues, "mobile studio preview")

    # 2. Copywriter: live preview panel above the handoff/preflight/audit stack
    await page.click("#tab-copy")
    await page.wait_for_timeout(300)
    copy = await page.evaluate(
        """() => {
          const root = document.querySelector('#tabpanel-copy');
          if (!root) return { missing: 'tabpanel-copy' };
          const h3s = Array.from(root.querySelectorAll('h3'));
          const previewH = h3s.find((h) => (h.textContent || '').trim() === 'Podgląd na żywo');
          const handoffH = h3s.find((h) => (h.textContent || '').trim().startsWith('Handoff'));
          const previewPanel = previewH ? previewH.closest('.rounded-2xl') : null;
          const handoffPanel = handoffH ? handoffH.closest('.rounded-2xl') : null;
          if (!previewPanel || !handoffPanel) return { missing: 'preview or handoff panel' };
          const pr = previewPanel.getBoundingClientRect();
          const hr = handoffPanel.getBoundingClientRect();
          return {
            previewTop: pr.top + window.scrollY,
            handoffTop: hr.top + window.scrollY,
          };
        }"""
    )
    copy_issues: list[str] = []
    if copy.get("missing"):
        copy_issues.append(f"missing {copy['missing']}")
        copy_detail = "missing"
    else:
        if copy["previewTop"] >= copy["handoffTop"]:
            copy_issues.append(
                f"preview.top={copy['previewTop']:.0f} >= handoff.top={copy['handoffTop']:.0f}"
            )
        copy_detail = (
            f"preview.top={copy['previewTop']:.0f} < handoff.top={copy['handoffTop']:.0f}"
        )
    report("mobile copy preview", copy_detail, copy_issues, "mobile copy preview")

    # 3. Candidates: mobile 13 px font floor, due-only label >= 44 px, checkbox >= 20x20 px
    await page.click("#tab-candidates")
    await page.wait_for_timeout(300)
    candidates = await page.evaluate(
        """() => {
          const root = document.querySelector('#tabpanel-candidates');
          if (!root) return { missing: 'tabpanel-candidates' };
          const isVisible = (el) => {
            if (!el || !el.isConnected) return false;
            const style = window.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) return false;
            if (style.clip && style.clip !== 'auto') return false;
            const rect = el.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0;
          };
          let minFont = null;
          const below = [];
          const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
          const seen = new Set();
          let node;
          while ((node = walker.nextNode())) {
            if (!node.nodeValue || !node.nodeValue.trim()) continue;
            const el = node.parentElement;
            if (!el || seen.has(el) || !isVisible(el)) continue;
            seen.add(el);
            if (el.getAttribute('aria-hidden') === 'true' || el.dataset.decorative === 'true') continue;
            const fs = parseFloat(window.getComputedStyle(el).fontSize || '0');
            if (fs <= 0) continue;
            if (minFont === null || fs < minFont) minFont = fs;
            if (fs < 12.5) below.push(`${el.tagName.toLowerCase()}(${(el.textContent || '').trim().slice(0, 30)}):${fs.toFixed(1)}px`);
          }
          const label = Array.from(root.querySelectorAll('label')).find(
            (l) => (l.textContent || '').includes('tylko gotowe do decyzji')
          );
          const checkbox = label ? label.querySelector('input[type="checkbox"]') : null;
          const lr = label ? label.getBoundingClientRect() : null;
          const cr = checkbox ? checkbox.getBoundingClientRect() : null;
          return {
            minFont,
            belowCount: below.length,
            below: below.slice(0, 6),
            labelHeight: lr ? lr.height : null,
            checkboxW: cr ? cr.width : null,
            checkboxH: cr ? cr.height : null,
          };
        }"""
    )
    cand_issues: list[str] = []
    if candidates.get("missing"):
        cand_issues.append(f"missing {candidates['missing']}")
        cand_detail = "missing"
    else:
        if candidates["belowCount"] > 0:
            cand_issues.append(
                f"fonts<13px({candidates['belowCount']}): {', '.join(candidates['below'])}"
            )
        if candidates["labelHeight"] is None or candidates["checkboxW"] is None:
            cand_issues.append("due_only label/checkbox not found")
        else:
            if candidates["labelHeight"] < 44:
                cand_issues.append(f"due_only label height {candidates['labelHeight']:.1f}px < 44px")
            if candidates["checkboxW"] < 20 or candidates["checkboxH"] < 20:
                cand_issues.append(
                    f"due_only checkbox {candidates['checkboxW']:.1f}x{candidates['checkboxH']:.1f}px < 20x20"
                )
        min_font = candidates["minFont"] if candidates["minFont"] is not None else 0.0
        label_h = candidates["labelHeight"] or 0.0
        cb_w = candidates["checkboxW"] or 0.0
        cb_h = candidates["checkboxH"] or 0.0
        cand_detail = (
            f"minFont={min_font:.1f}px>=13 | label={label_h:.0f}px>=44 | "
            f"checkbox={cb_w:.0f}x{cb_h:.0f}px>=20"
        )
    report("mobile candidates", cand_detail, cand_issues, "mobile candidates")

    # 4. Shelf: every visible button >= 44 px tall (>= 44 px wide when icon-only)
    await page.click("#tab-shelf")
    await page.wait_for_timeout(300)
    shelf = await page.evaluate(
        """() => {
          const root = document.querySelector('#tabpanel-shelf');
          if (!root) return { missing: 'tabpanel-shelf' };
          const isVisible = (el) => {
            if (!el || !el.isConnected) return false;
            const style = window.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) return false;
            if (style.clip && style.clip !== 'auto') return false;
            const rect = el.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0;
          };
          let count = 0;
          let exceptions = 0;
          let minH = null;
          let minIconW = null;
          const small = [];
          for (const btn of root.querySelectorAll('button')) {
            if (!isVisible(btn)) continue;
            if (btn.dataset.touchException === 'inline-icon') { exceptions += 1; continue; }
            count += 1;
            const rect = btn.getBoundingClientRect();
            const text = (btn.innerText || btn.textContent || '').replace(/\\s+/g, '');
            if (minH === null || rect.height < minH) minH = rect.height;
            if (!text && (minIconW === null || rect.width < minIconW)) minIconW = rect.width;
            if (rect.height < 44 || (!text && rect.width < 44)) {
              const name = (btn.getAttribute('aria-label') || btn.innerText || btn.textContent || '').trim().slice(0, 30);
              small.push(`button(${name}):${rect.width.toFixed(0)}x${rect.height.toFixed(0)}px`);
            }
          }
          return {
            count,
            exceptions,
            minH,
            minIconW,
            smallCount: small.length,
            small: small.slice(0, 8),
          };
        }"""
    )
    shelf_issues: list[str] = []
    if shelf.get("missing"):
        shelf_issues.append(f"missing {shelf['missing']}")
        shelf_detail = "missing"
    else:
        if shelf["smallCount"] > 0:
            shelf_issues.append(
                f"smallButtons({shelf['smallCount']}): {', '.join(shelf['small'])}"
            )
        min_h = shelf["minH"] or 0.0
        min_w = shelf["minIconW"]
        width_txt = f"{min_w:.0f}px" if min_w is not None else "n/a"
        shelf_detail = (
            f"buttons={shelf['count']} | minH={min_h:.0f}px>=44 | minIconW={width_txt} | "
            f"exceptions={shelf['exceptions']}"
        )
    report("mobile shelf targets", shelf_detail, shelf_issues, "mobile shelf targets")

    # 5. Mobile progressive disclosure and geometry introduced in the adapt pass:
    # setup/admin panels collapse below md, while the primary task enters the first viewport.
    disclosure_issues: list[str] = []
    shelf_disclosure = await page.evaluate(
        """() => {
          const panel = document.getElementById('shelf-import-methods');
          const toggle = document.querySelector('[data-testid="shelf-import-toggle"]');
          const visible = (el) => !!el && getComputedStyle(el).display !== 'none' && el.getBoundingClientRect().height > 0;
          return { panelHidden: !!panel && !visible(panel), toggleVisible: visible(toggle) };
        }"""
    )
    if not shelf_disclosure["toggleVisible"]:
        disclosure_issues.append("shelf import toggle not visible on mobile")
    if not shelf_disclosure["panelHidden"]:
        disclosure_issues.append("shelf import methods are expanded by default on mobile")
    await page.click("[data-testid='shelf-import-toggle']")
    await page.wait_for_timeout(200)
    if not await page.locator("#shelf-import-methods").is_visible():
        disclosure_issues.append("shelf import toggle did not expand methods")

    await page.click("#tab-copy")
    await page.wait_for_timeout(300)
    await page.evaluate("window.scrollTo(0, 0)")
    copy_disclosure = await page.evaluate(
        """() => {
          const visible = (el) => !!el && getComputedStyle(el).display !== 'none' && el.getBoundingClientRect().height > 0;
          const persona = document.getElementById('persona-review-console');
          const brief = document.getElementById('agent-brief-console');
          const copyGame = document.getElementById('copy-game');
          const briefToggle = document.querySelector('[data-testid="brief-console-mobile-toggle"]');
          const briefRect = briefToggle ? briefToggle.getBoundingClientRect() : null;
          const gameRect = copyGame ? copyGame.getBoundingClientRect() : null;
          return {
            personaHidden: !!persona && !visible(persona),
            briefHidden: !!brief && !visible(brief),
            personaToggle: visible(document.querySelector('[data-testid="persona-review-mobile-toggle"]')),
            briefToggle: visible(briefToggle),
            copyGameAfterBriefGap: (briefRect && gameRect) ? (gameRect.top + window.scrollY) - (briefRect.bottom + window.scrollY) : null,
          };
        }"""
    )
    if not copy_disclosure["personaToggle"] or not copy_disclosure["briefToggle"]:
        disclosure_issues.append("copy admin disclosure toggles not visible on mobile")
    if not copy_disclosure["personaHidden"] or not copy_disclosure["briefHidden"]:
        disclosure_issues.append("copy admin consoles are expanded by default on mobile")
    if copy_disclosure["copyGameAfterBriefGap"] is None:
        disclosure_issues.append("copy game control or brief toggle not found")
    elif copy_disclosure["copyGameAfterBriefGap"] > 240:
        disclosure_issues.append(
            f"copy workspace is {copy_disclosure['copyGameAfterBriefGap']:.0f}px below brief toggle > 240px"
        )
    await page.click("[data-testid='persona-review-mobile-toggle']")
    await page.wait_for_timeout(200)
    if not await page.locator("#persona-review-console").is_visible():
        disclosure_issues.append("persona toggle did not expand review console")
    await page.click("[data-testid='brief-console-mobile-toggle']")
    await page.wait_for_timeout(200)
    if not await page.locator("#agent-brief-console").is_visible():
        disclosure_issues.append("brief toggle did not expand brief console")

    await page.click("#tab-kanban")
    await page.wait_for_timeout(300)
    geometry = await page.evaluate(
        """() => {
          const rail = document.querySelector('[aria-label="Etapy Pipeline"]');
          const header = document.querySelector('header');
          const nav = header ? header.querySelector('nav[role="tablist"]') : null;
          const api = header ? Array.from(header.querySelectorAll('button')).find((b) => (b.textContent || '').trim() === 'API') : null;
          const railRect = rail ? rail.getBoundingClientRect() : null;
          const navRect = nav ? nav.getBoundingClientRect() : null;
          const apiRect = api ? api.getBoundingClientRect() : null;
          return {
            railHeight: railRect ? railRect.height : null,
            railScrollable: rail ? rail.scrollWidth > rail.clientWidth + 8 : false,
            navAfterApiDom: !!(api && nav && (api.compareDocumentPosition(nav) & Node.DOCUMENT_POSITION_FOLLOWING)),
            navBelowApiVisual: !!(apiRect && navRect && apiRect.bottom <= navRect.top + 2),
          };
        }"""
    )
    if geometry["railHeight"] is None:
        disclosure_issues.append("mobile Pipeline stage rail not found")
    else:
        if geometry["railHeight"] > 64:
            disclosure_issues.append(f"Pipeline stage rail height {geometry['railHeight']:.0f}px > 64px")
        if not geometry["railScrollable"]:
            disclosure_issues.append("Pipeline stage rail is not horizontally scrollable")
    if not geometry["navAfterApiDom"] or not geometry["navBelowApiVisual"]:
        disclosure_issues.append(
            f"header order mismatch domAfter={geometry['navAfterApiDom']} visualBelow={geometry['navBelowApiVisual']}"
        )
    report(
        "mobile disclosure",
        "shelf/persona/brief collapsed; stage rail + header order",
        disclosure_issues,
        "mobile disclosure",
    )

    return failures


async def check_keyboard_and_controls(page, card_id: str) -> list[str]:
    """Run Plan 004 Step 3 keyboard and Kanban move-select checks."""
    failures: list[str] = []

    # 1. Focus active tab and test ArrowRight
    active_tab = page.locator('[role="tab"][aria-selected="true"]').first
    await active_tab.focus()
    initial_id = await active_tab.get_attribute("id")

    # Verify focus-visible outline on focused tab (via keyboard Tab/Arrow)
    await page.keyboard.press("ArrowRight")
    await page.wait_for_timeout(150)

    next_active = page.locator('[role="tab"][aria-selected="true"]').first
    next_id = await next_active.get_attribute("id")
    if next_id == initial_id:
        failures.append(f"ArrowRight did not change active tab (remained {initial_id})")

    focused_id = await page.evaluate("() => document.activeElement?.id || ''")
    if focused_id != next_id:
        failures.append(f"ArrowRight did not move focus to active tab (focused={focused_id}, active={next_id})")

    outline_info = await page.evaluate(
        """() => {
          const el = document.activeElement;
          if (!el) return { style: 'none', width: 0 };
          const cs = window.getComputedStyle(el);
          return { style: cs.outlineStyle, width: parseFloat(cs.outlineWidth || '0') };
        }"""
    )
    if outline_info["style"] == "none" or outline_info["width"] <= 0:
        failures.append(f"No focus-visible outline on active tab after keyboard nav: {outline_info}")

    # 2. Press End and Home
    all_tabs = page.locator('[role="tab"]')
    tab_count = await all_tabs.count()
    first_tab_id = await all_tabs.first.get_attribute("id")
    last_tab_id = await all_tabs.nth(tab_count - 1).get_attribute("id")

    await page.keyboard.press("End")
    await page.wait_for_timeout(150)
    end_active_id = await page.locator('[role="tab"][aria-selected="true"]').first.get_attribute("id")
    if end_active_id != last_tab_id:
        failures.append(f"End key selected {end_active_id}, expected {last_tab_id}")

    await page.keyboard.press("Home")
    await page.wait_for_timeout(150)
    home_active_id = await page.locator('[role="tab"][aria-selected="true"]').first.get_attribute("id")
    if home_active_id != first_tab_id:
        failures.append(f"Home key selected {home_active_id}, expected {first_tab_id}")

    # 3. Verify card move <select>, explicit stage buttons, and keyboard details toggle on Kanban tab
    card_el = page.locator(f"[data-card-id='{card_id}']")
    move_select = card_el.locator("select")
    if await move_select.count() < 1:
        failures.append(f"No move <select> found on Kanban card {card_id}")

    prev_btn = card_el.locator("[data-testid='card-step-prev']")
    next_btn = card_el.locator("[data-testid='card-step-next']")
    if await prev_btn.count() < 1 or await next_btn.count() < 1:
        failures.append(f"Missing explicit non-DnD stage buttons on Kanban card {card_id}")

    toggle_btn = card_el.locator("[data-testid='card-toggle-details']")
    if await toggle_btn.count() < 1:
        failures.append(f"Missing details toggle button on Kanban card {card_id}")
    else:
        await toggle_btn.focus()
        before_expanded = await toggle_btn.get_attribute("aria-expanded")
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(150)
        after_expanded = await toggle_btn.get_attribute("aria-expanded")
        if before_expanded != "false" or after_expanded != "true":
            failures.append(
                f"Details toggle Enter did not expand (before={before_expanded}, after={after_expanded})"
            )
        # Collapse back
        await page.keyboard.press("Space")
        await page.wait_for_timeout(150)

    return failures


async def check_agent_control_names(page) -> list[str]:
    """Verify that generated Studio controls and Copywriter search inputs expose agent-readable names."""
    failures: list[str] = []
    names_js = """
    (rootSelector) => {
      const root = document.querySelector(rootSelector) || document.body;
      const isVisible = (el) => {
        if (!el || !el.isConnected) return false;
        const st = getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
      const accessibleName = (el) => {
        const aria = clean(el.getAttribute('aria-label'));
        if (aria) return aria;
        const labelledby = (el.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean)
          .map(id => clean(document.getElementById(id)?.innerText || document.getElementById(id)?.textContent)).filter(Boolean).join(' ');
        if (labelledby) return labelledby;
        if (el.labels && el.labels.length) return clean(Array.from(el.labels).map(l => l.innerText || l.textContent).join(' '));
        const wrappingLabel = el.closest('label');
        if (wrappingLabel) return clean(wrappingLabel.innerText || wrappingLabel.textContent);
        return '';
      };
      return Array.from(root.querySelectorAll('input, select, textarea'))
        .filter(el => isVisible(el) && el.type !== 'hidden')
        .map(el => ({
          tag: el.tagName.toLowerCase(), type: el.type || '', id: el.id || '',
          testid: el.dataset.testid || '', name: accessibleName(el)
        }));
    }
    """

    await page.click("#tab-photo")
    await page.click("[data-testid='ops-mode-advanced']")
    await page.wait_for_selector("[data-testid='ops-advanced-panel']", timeout=5000)
    await page.wait_for_timeout(500)
    advanced = await page.evaluate(names_js, "[data-testid='ops-advanced-panel']")
    if not advanced:
        failures.append("advanced ops panel exposes no controls")
    else:
        unlabeled = [x for x in advanced if not x["name"]]
        missing_testid = [x for x in advanced if not x["testid"]]
        if unlabeled:
            failures.append(f"advanced ops unlabeled controls: {len(unlabeled)}")
        if missing_testid:
            failures.append(f"advanced ops controls missing data-testid: {len(missing_testid)}")

    await page.click("#tab-copy")
    await page.wait_for_timeout(350)
    copy_controls = await page.evaluate(names_js, "#tabpanel-copy")
    copy_unlabeled = [x for x in copy_controls if not x["name"]]
    if copy_unlabeled:
        failures.append(f"copy tab unlabeled controls: {len(copy_unlabeled)}")
    bgg_search = await page.locator("[data-testid='copy-bgg-search-input']").count()
    if bgg_search != 1:
        failures.append("copy BGG search input missing stable data-testid")

    return failures


async def run_matrix() -> int:
    tmp_db_dir = tempfile.mkdtemp(prefix="insta_resp_db_")
    tmp_export_dir = tempfile.mkdtemp(prefix="insta_resp_exp_")
    test_db = Path(tmp_db_dir) / "responsive_publisher.db"

    env = {
        **os.environ,
        "PUBLISHER_DB": str(test_db),
        "PUBLISHER_EXPORT_DIR": tmp_export_dir,
        "RADAR_AUTOPOPULATE_ENABLED": "0",
        "PUBLISHER_DISABLE_DOTENV": "1",
    }

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    any_failed = False
    try:
        wait_for_server(base_url)
        card_id = seed_sample_card(base_url)

        print(f"Responsive Verification Matrix ({base_url}, temp DB, card_id={card_id})")
        print("-" * 92)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                for vp in VIEWPORTS:
                    context = await browser.new_context(
                        viewport={"width": vp.width, "height": vp.height},
                        has_touch=vp.touch,
                        is_mobile=vp.touch,
                    )
                    page = await context.new_page()
                    await page.goto(f"{base_url}/", wait_until="networkidle")
                    await page.wait_for_selector(f"[data-card-id='{card_id}']", timeout=8000)

                    res = await page.evaluate(VIEWPORT_EVAL_JS, {"isTouch": vp.touch, "fontFloor": 12.5 if vp.width < 640 else 11})
                    issues: list[str] = []

                    if res["overflow"]:
                        issues.append(f"overflow({res['bodyScrollW']}>{res['clientW']})")
                    if res["activeTabCount"] != 1:
                        issues.append(f"activeTabs={res['activeTabCount']}")
                    if res["visiblePanelCount"] != 1:
                        issues.append(f"visiblePanels={res['visiblePanelCount']}")
                    if res["smallButtonCount"] > 0:
                        issues.append(
                            f"smallButtons({res['smallButtonCount']}): {', '.join(res['smallButtons'])}"
                        )
                    if res["smallFontCount"] > 0:
                        issues.append(
                            f"smallFonts({res['smallFontCount']}): {', '.join(res['smallFonts'])}"
                        )
                    if res["headerOverlap"]:
                        issues.append(f"headerOverlap({res['headerOverlapDetail']})")

                    status = "PASS" if not issues else "FAIL"
                    if issues:
                        any_failed = True
                    mode = "touch" if vp.touch else "desktop"
                    summary = "ok" if not issues else "; ".join(issues)
                    print(
                        f"[{status}] {vp.name:<13} {vp.width:>4}x{vp.height:<4} ({mode:<7}) | "
                        f"w={res['bodyScrollW']}/{res['clientW']} | {summary}"
                    )

                    if vp.name == "mobile":
                        tab_issues = await check_all_tabs(page, card_id)
                        if tab_issues:
                            any_failed = True
                        ergonomics_issues = await check_content_ergonomics(page)
                        if ergonomics_issues:
                            any_failed = True

                    if vp.name == "laptop":
                        kb_issues = await check_keyboard_and_controls(page, card_id)
                        if kb_issues:
                            any_failed = True
                            print(f"[FAIL] keyboard/controls ({vp.name}): {'; '.join(kb_issues)}")
                        else:
                            print(
                                f"[PASS] keyboard/controls ({vp.name}): "
                                "ArrowRight/Home/End + focus-visible + card move <select>"
                            )
                        agent_name_issues = await check_agent_control_names(page)
                        if agent_name_issues:
                            any_failed = True
                            print(f"[FAIL] agent control names ({vp.name}): {'; '.join(agent_name_issues)}")
                        else:
                            print(f"[PASS] agent control names ({vp.name}): advanced ops + Copywriter inputs")

                    await context.close()
            finally:
                await browser.close()

        print("-" * 92)
        print("Manual verification checklist (cannot be judged purely by automation):")
        print("  - Mobile/tablet: vertical scroll works without accidental horizontal panning.")
        print("  - Touch scroll over Kanban does not accidentally drag cards; move <select> works.")
        print("  - Studio sliders are operable by touch; modals fit small height & close on Escape.")
        print("  - Wide desktop (1920px): cards and text stay within a readable measure.")
        return 1 if any_failed else 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tmp_db_dir, ignore_errors=True)
        shutil.rmtree(tmp_export_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_matrix()))

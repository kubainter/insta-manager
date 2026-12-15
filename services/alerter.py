"""
Alerter — fire-and-forget push notifications for a self-hosted instance.

Set ALERT_WEBHOOK_URL to one of:
  - Discord webhook  (https://discord.com/api/webhooks/...)   -> {"content": msg}
  - Telegram bot API (https://api.telegram.org/bot<tok>/sendMessage)
                     -> {"chat_id": ALERT_TELEGRAM_CHAT_ID, "text": msg}
  - Slack/generic incoming webhook                           -> {"text": msg}

Never raises, never blocks the caller meaningfully (5s timeout) — an alerting
channel that can crash the publish pipeline would defeat its own purpose.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

import aiohttp

logger = logging.getLogger(__name__)


def _payload_for(url: str, text: str) -> Dict[str, Any]:
    if "api.telegram.org" in url:
        return {"chat_id": os.getenv("ALERT_TELEGRAM_CHAT_ID", ""), "text": text}
    if "discord" in url:
        return {"content": text}
    return {"text": text}


async def send_alert(text: str, webhook_url: Optional[str] = None) -> bool:
    """POSTs a plain-text alert to the configured webhook. Returns success."""
    url = (webhook_url if webhook_url is not None else os.getenv("ALERT_WEBHOOK_URL", "")).strip()
    if not url:
        return False
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=5)
        ) as session:
            async with session.post(url, json=_payload_for(url, text)) as resp:
                if resp.status >= 400:
                    logger.warning(f"Alert webhook returned HTTP {resp.status}")
                    return False
        return True
    except Exception as e:
        # Never log the raw exception — aiohttp errors can embed the webhook
        # URL, which is itself a secret (bot token / webhook id).
        detail = getattr(e, "message", None) or type(e).__name__
        logger.warning(f"Alert webhook failed (non-fatal): {type(e).__name__}: {detail}")
        return False

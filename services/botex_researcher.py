"""
services/botex_researcher.py — Backward-compatibility wrapper.
Forum research and synthesis has moved to services/forum_researcher.py (ForumResearcher),
which connects directly to OpenRouter via Tier 1 non-ZDR keys, with graceful fallbacks.
"""
from services.forum_researcher import ForumResearcher, BotexResearcher, FORUM_ANALYSIS_PROMPT

__all__ = ["ForumResearcher", "BotexResearcher", "FORUM_ANALYSIS_PROMPT"]

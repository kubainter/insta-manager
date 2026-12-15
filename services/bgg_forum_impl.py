import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import List, Optional

import feedparser
from contracts.bgg_forum_scraper import BGGForumScraperContract, ForumThread
from services.bgg import BGGClient
from core.db import list_board_games, search_board_games

logger = logging.getLogger(__name__)

# Znane ID gildii i adresy RSS (działają w 100% BEZ tokena BGG)
GUILD_1_PLAYER = "1303"
RSS_HOT_THREADS = "https://boardgamegeek.com/recentadditions/rss?infilters%5B0%5D=thread"

DRAMA_PATTERN = re.compile(
    r"\b("
    r"drama|scandal|controversy|controversial|"
    r"scam|scams|scammed|scammer|ripoff|rip-off|"
    r"boycott|lawsuit|sued|sues|plagiarism|plagiarized|"
    r"fraud|toxic|unplayable|unbalanced|disaster|"
    r"shady|terrible|ruined|horrible|"
    r"ai art|ai-generated|review bomb|review-bombing|"
    r"failed fulfillment|money back|stolen art"
    r")\b",
    re.IGNORECASE,
)

NOISE_PATTERN = re.compile(
    r"\b("
    r"microbadge|microbadges|geekbadge|badge|badges|avatar|"
    r"wts|wtb|wtt|geekmarket|math trade|for sale|buying|selling|auction|trade list|"
    r"bug report|bug reports|site bug|forum bug|bgg bug|site issue|site error|error 404|glitch|login issue|password reset|technical issue|"
    r"pbf|play-by-forum|play by forum|pbm|play by mail|game in progress|"
    r"geeklist|contest|giveaway|raffle|sweepstakes|"
    r"looking for players|lfg|meetup|meet-up|"
    r"print and play|pnp|"
    r"hot deals?|dotd"
    r")\b|"
    r"\[(pbf|pbm|fs|ft|wtt|wts|wtb)\]|"
    r"\brules? (question|clarification)s?\b|"
    r"\b(how do i|how do we|how does|quick question|noob question)\b",
    re.IGNORECASE,
)

SOLO_PATTERN = re.compile(
    r"\b(solo|1-player|1 player|automa|single player|solitaire)\b",
    re.IGNORECASE,
)

# Discussion-worthy signals — a thread must match at least one gate (drama,
# solo, shelf match or this pattern) to be curated. Random rules questions
# and small chatter never reach the panel or the idea pipeline.
POST_WORTHY_PATTERN = re.compile(
    r"\b("
    r"vs\.?|versus|better than|worse than|worst|best|overrated|underrated|"
    r"worth (it|buying|the hype)|regret|disappoint\w*|"
    r"impressions?|thoughts|reviews?|first plays?|recommend\w*|compar\w+|"
    r"favou?rite|hate|love|broken|unplayable|house rules?|homebrew|variants?|"
    r"expansions?|reprints?|new edition|announced?|reveal\w*|teaser|"
    r"kickstarter|gamefound|crowdfunding|backers?|pledge|refunds?|delayed?|"
    r"campaigns?|legacy"
    r")\b",
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def is_noise_thread(title: str, forum_name: str = "") -> bool:
    """Detects noise threads: microbadges, marketplace, bugs, and play-by-forum."""
    full = f"{title} {forum_name}"
    return bool(NOISE_PATTERN.search(full))


def classify_thread(title: str, forum_name: str = "", summary: str = "", is_drama: bool = False) -> str:
    """Categorizes thread into DRAMA, SOLO, or DEBATA."""
    if is_drama or DRAMA_PATTERN.search(title) or DRAMA_PATTERN.search(summary):
        return "DRAMA"
    if "1 player" in forum_name.lower() or "solo" in forum_name.lower() or SOLO_PATTERN.search(title):
        return "SOLO"
    return "DEBATA"


def is_post_worthy(
    title: str,
    forum_name: str = "",
    summary: str = "",
    game_names_mentioned: Optional[List[str]] = None,
) -> bool:
    """
    Quality gate for curation — keeps only threads that could plausibly
    become a post: community drama, solo content, threads about games on the
    user's shelf, or genuine discussions (versus/review/impressions/
    crowdfunding). Plain rules questions and misc chatter stay out.
    """
    full = f"{title} {summary}"
    if DRAMA_PATTERN.search(full):
        return True
    low_forum = forum_name.lower()
    if "1 player" in low_forum or "solo" in low_forum or SOLO_PATTERN.search(full):
        return True
    # Rules Q&A is dead weight for content — even about shelf games.
    # House-rules/homebrew threads survive (variant design = real content).
    rules_thread = "(rules" in low_forum or bool(
        "(variants" not in low_forum
        and re.search(r"\brules?\b", title or "", re.IGNORECASE)
        and not re.search(r"house rules?|homebrew", title or "", re.IGNORECASE)
    )
    if rules_thread:
        return False
    if game_names_mentioned:
        return True
    return bool(POST_WORTHY_PATTERN.search(full))


class BGGForumScraper(BGGForumScraperContract):
    """
    Scraper for BGG Forums that operates purely on token-free RSS feeds and public search.
    Does NOT require a BGG XMLAPI2 token, avoiding HTTP 401 errors.
    Includes noise filtering, categorization (DRAMA/SOLO/DEBATA), and batch caching.
    """
    def __init__(self, bgg_client: Optional[BGGClient] = None):
        self.bgg = bgg_client or BGGClient()
        self._curated_cache: List[ForumThread] = []
        self._cache_timestamp: float = 0.0
        self._cache_ttl_s: float = 900.0  # 15 minutes

    def _is_drama(self, title: str) -> bool:
        """
        Detects genuine community drama or controversy using word boundaries.
        Avoids naive substring false-positives (e.g. 'bad' inside 'microbadge').
        """
        return bool(DRAMA_PATTERN.search(title or ""))

    def _clean_title_and_forum(self, raw_title: str) -> tuple[str, str]:
        """
        Parses BGG RSS titles like:
        'Thread: Terraforming Mars:: General:: The Spreadsheet (updated)'
        into (clean_title, forum_name).
        """
        title = re.sub(r'^(Thread|Reply):\s*', '', raw_title)
        forum_name = "General Gaming"
        if "::" in title:
            parts = [p.strip() for p in title.split("::")]
            if len(parts) >= 3:
                # e.g. [Game, ForumCategory, ActualSubject]
                forum_name = f"{parts[0]} ({parts[1]})"
                title = "::".join(parts[2:])
            elif len(parts) == 2:
                forum_name = parts[0]
                title = parts[1]
        return title, forum_name

    def _parse_iso(self, date_str: str) -> str:
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(date_str)
            return dt.isoformat()
        except Exception:
            return date_str

    async def fetch_hot_threads(self, limit: int = 20) -> List[ForumThread]:
        """
        Pobiera najnowsze aktywne wątki z BGG za pomocą publicznego RSS recentadditions.
        Działa bez tokena API. Filtruje szumy i przypisuje kategorie.
        """
        threads: List[ForumThread] = []
        try:
            await self.bgg.throttler.acquire()
            session = await self.bgg._get_session()
            async with session.get(RSS_HOT_THREADS) as resp:
                if resp.status == 200:
                    rss_content = await resp.text()
                    parsed = feedparser.parse(rss_content)
                    
                    for entry in parsed.entries[:limit * 3]:
                        link = entry.link
                        if "/thread/" not in link:
                            continue
                        
                        m = re.search(r'/thread/(\d+)', link)
                        thread_id = m.group(1) if m else entry.id
                        clean_title, forum_name = self._clean_title_and_forum(entry.title)

                        if is_noise_thread(clean_title, forum_name):
                            continue
                        
                        summary = re.sub(r'<[^>]+>', '', entry.get("summary", "")).strip()
                        summary = re.sub(r'^by\s+[^\n]+\s*', '', summary)
                        
                        is_dr = self._is_drama(clean_title)
                        cat = classify_thread(clean_title, forum_name, summary, is_drama=is_dr)

                        threads.append(ForumThread(
                            thread_id=thread_id,
                            title=clean_title,
                            forum_name=forum_name,
                            author=entry.get("author", "Unknown"),
                            reply_count=0,  # RSS doesn't expose reply counts
                            last_post_at=self._parse_iso(entry.get("published", "")),
                            url=link,
                            summary_snippet=summary[:250],
                            is_drama=is_dr or cat == "DRAMA",
                            category=cat,
                        ))
                        if len(threads) >= limit:
                            break
        except Exception as e:
            logger.error(f"Failed to fetch hot threads via RSS: {e}")
        
        return threads

    async def fetch_solo_gaming_discussions(self, limit: int = 15) -> List[ForumThread]:
        """
        Pobiera dyskusje z 1 Player Guild przez RSS (gildia 1303).
        Działa bez tokena API. Filtruje szumy i przypisuje kategorie.
        """
        url = f"https://boardgamegeek.com/rss/guild/{GUILD_1_PLAYER}"
        threads: List[ForumThread] = []
        
        try:
            await self.bgg.throttler.acquire()
            session = await self.bgg._get_session()
            async with session.get(url) as resp:
                if resp.status == 200:
                    rss_content = await resp.text()
                    parsed = feedparser.parse(rss_content)
                    
                    for entry in parsed.entries[:limit * 2]:
                        link = entry.link
                        m = re.search(r'/thread/(\d+)', link)
                        thread_id = m.group(1) if m else (link.split("/thread/")[1].split("/")[0] if "/thread/" in link else entry.id)
                        
                        clean_title, _ = self._clean_title_and_forum(entry.title)

                        if is_noise_thread(clean_title, "1 Player Guild"):
                            continue

                        summary = re.sub(r'<[^>]+>', '', entry.get("summary", "")).strip()
                        summary = re.sub(r'^by\s+[^\n]+\s*', '', summary)

                        is_dr = self._is_drama(clean_title)
                        cat = "DRAMA" if is_dr else "SOLO"
                        
                        threads.append(ForumThread(
                            thread_id=thread_id,
                            title=clean_title,
                            forum_name="1 Player Guild",
                            author=entry.get("author", "Unknown"),
                            reply_count=0,  # RSS doesn't expose reply counts
                            last_post_at=self._parse_iso(entry.get("published", "")),
                            url=entry.link,
                            summary_snippet=summary[:250],
                            is_drama=is_dr,
                            category=cat,
                        ))
                        if len(threads) >= limit:
                            break
        except Exception as e:
            logger.error(f"Failed to fetch solo gaming discussions via RSS: {e}")
        
        return threads

    async def search_threads_for_game(self, game_name: str, limit: int = 10) -> List[ForumThread]:
        """
        Wyszukuje wątki konkretnej gry pobierając dedykowany RSS /rss/thing/{game_id}.
        Działa w 100% bez tokena API. Filtruje szumy.
        """
        threads: List[ForumThread] = []
        try:
            # 1. Sprawdź najpierw w lokalnej bazie gier
            game_id: Optional[str] = None
            local_matches = search_board_games(game_name)
            if local_matches:
                game_id = local_matches[0].id
            else:
                # 2. Jeśli nie ma lokalnie, użyj search_games z BGGClient (omija Cloudflare, bez tokena)
                bgg_search = await self.bgg.search_games(game_name)
                if bgg_search:
                    game_id = str(bgg_search[0].get("id"))

            if not game_id:
                logger.warning(f"Nie znaleziono ID gry dla zapytania: {game_name}")
                return []

            # 3. Pobierz RSS thing dla znalezionej gry
            thing_rss_url = f"https://boardgamegeek.com/rss/thing/{game_id}"
            await self.bgg.throttler.acquire()
            session = await self.bgg._get_session()
            async with session.get(thing_rss_url) as resp:
                if resp.status == 200:
                    rss_content = await resp.text()
                    parsed = feedparser.parse(rss_content)
                    
                    for entry in parsed.entries:
                        link = entry.link
                        if "/thread/" not in link:
                            continue
                        
                        m = re.search(r'/thread/(\d+)', link)
                        thread_id = m.group(1) if m else entry.id
                        clean_title, forum_name = self._clean_title_and_forum(entry.title)

                        if is_noise_thread(clean_title, forum_name):
                            continue

                        summary = re.sub(r'<[^>]+>', '', entry.get("summary", "")).strip()
                        summary = re.sub(r'^by\s+[^\n]+\s*', '', summary)

                        is_dr = self._is_drama(clean_title)
                        cat = classify_thread(clean_title, forum_name, summary, is_drama=is_dr)

                        threads.append(ForumThread(
                            thread_id=thread_id,
                            title=clean_title,
                            forum_name=forum_name,
                            author=entry.get("author", "Unknown"),
                            reply_count=0,  # RSS doesn't expose reply counts
                            last_post_at=self._parse_iso(entry.get("published", "")),
                            url=link,
                            summary_snippet=summary[:250],
                            is_drama=is_dr or cat == "DRAMA",
                            category=cat,
                        ))
                        if len(threads) >= limit:
                            break
                            
        except Exception as e:
            logger.error(f"Failed to search threads for game '{game_name}' via RSS: {e}")

        return threads

    def _match_shelf_games(self, context: str, title: str, shelf_names: List[str]) -> List[str]:
        """
        Matches a thread to games on the user's shelf. `context` carries the
        'Game (Forum)' part parsed from the RSS title; `title` is checked as a
        fallback (e.g. guild threads have no game prefix).
        """
        norm_ctx = _normalize(context)
        norm_title = _normalize(title)
        matched = []
        for name in shelf_names:
            nn = _normalize(name)
            if len(nn) < 4:
                continue
            if nn in norm_ctx or nn in norm_title:
                matched.append(name)
        return matched

    async def curate_threads(self, force_refresh: bool = False, limit_per_source: int = 15) -> List[ForumThread]:
        """
        Batches and curates threads from BGG:
        1. Fetches hot threads and solo discussions.
        2. Filters out noise (marketplace, bugs, rules questions, geeklists).
        3. Quality gate: only post-worthy threads survive (drama / solo /
           shelf match / real discussion patterns).
        4. Categorizes each into DRAMA, SOLO, or DEBATA and tags shelf games.
        5. Caches results for instant UI retrieval.
        """
        now = time.time()
        if not force_refresh and self._curated_cache and (now - self._cache_timestamp < self._cache_ttl_s):
            return self._curated_cache

        hot_task = self.fetch_hot_threads(limit=limit_per_source)
        solo_task = self.fetch_solo_gaming_discussions(limit=limit_per_source)

        results = await asyncio.gather(hot_task, solo_task, return_exceptions=True)

        all_threads: List[ForumThread] = []
        for r in results:
            if isinstance(r, list):
                all_threads.extend(r)
            elif isinstance(r, Exception):
                logger.warning(f"Error fetching threads for curation: {r}")

        try:
            shelf_names = [g.name for g in list_board_games(limit=1000) if g.name]
        except Exception as e:
            logger.warning(f"Shelf lookup for forum matching failed (non-fatal): {e}")
            shelf_names = []

        curated: List[ForumThread] = []
        seen_ids = set()

        for t in all_threads:
            if t.thread_id in seen_ids:
                continue
            seen_ids.add(t.thread_id)

            if is_noise_thread(t.title, t.forum_name):
                continue

            t.game_names_mentioned = self._match_shelf_games(t.forum_name, t.title, shelf_names)
            t.category = classify_thread(t.title, t.forum_name, t.summary_snippet or "", is_drama=t.is_drama)
            if not is_post_worthy(t.title, t.forum_name, t.summary_snippet or "", t.game_names_mentioned):
                continue
            if t.category == "DRAMA":
                t.is_drama = True

            curated.append(t)

        # Stable two-pass sort: newest first, then category + shelf-match priority.
        curated.sort(key=lambda t: t.last_post_at or "", reverse=True)
        curated.sort(key=lambda t: (
            {"DRAMA": 0, "SOLO": 1, "DEBATA": 2}.get(t.category, 3),
            0 if t.game_names_mentioned else 1,
        ))
        self._curated_cache = curated
        self._cache_timestamp = now
        return curated

import pytest
import feedparser
from unittest.mock import AsyncMock, MagicMock

from services.bgg_forum_impl import BGGForumScraper, is_post_worthy


def test_match_shelf_games_word_boundary():
    scraper = BGGForumScraper()

    # Substring false positives must NOT match
    assert scraper._match_shelf_games("Terraforming Mars (General)", "some title", ["Terra"]) == []
    assert scraper._match_shelf_games("General Gaming", "Rooted in deep strategy", ["Root"]) == []

    # Exact shelf game matches the game part of the forum name
    assert scraper._match_shelf_games("Gloomhaven (General)", "campaign impressions", ["Gloomhaven"]) == ["Gloomhaven"]

    # Word-boundary match inside the title still works (guild threads)
    assert scraper._match_shelf_games("1 Player Guild", "My thoughts on Ark Nova", ["Ark Nova"]) == ["Ark Nova"]


def test_is_post_worthy_shelf_game_still_needs_quality():
    # Shelf match alone must not let storage/setup chatter through
    assert is_post_worthy("Ark Nova storage solution", "Ark Nova (General)", "", ["Ark Nova"]) is False
    assert is_post_worthy("How to organize Ark Nova tokens", "Ark Nova (General)", "", ["Ark Nova"]) is False

    # Discussion-worthy shelf threads still pass
    assert is_post_worthy("Ark Nova impressions after 10 plays", "Ark Nova (General)", "", ["Ark Nova"]) is True

    # Drama/solo about shelf games still pass
    assert is_post_worthy("Ark Nova scandal over AI art", "Ark Nova (General)", "", ["Ark Nova"]) is True


def test_entry_to_thread_incomplete_entries():
    scraper = BGGForumScraper()

    good = feedparser.FeedParserDict({
        "link": "https://boardgamegeek.com/thread/12345/some-slug",
        "title": "Thread: Gloomhaven:: General:: Campaign impressions",
        "id": "https://boardgamegeek.com/thread/12345",
        "author": "User",
        "published": "Wed, 20 Sep 2026 10:00:00 +0000",
        "summary": "by User - some thoughts",
    })
    t = scraper._entry_to_thread(good)
    assert t is not None
    assert t.thread_id == "12345"
    assert t.title == "Campaign impressions"
    assert t.forum_name == "Gloomhaven (General)"

    # Missing link -> None, no exception
    bad = feedparser.FeedParserDict({"title": "Thread: no link here"})
    assert scraper._entry_to_thread(bad) is None

    # Missing title/id -> still produces a thread instead of raising
    partial = feedparser.FeedParserDict({"link": "https://boardgamegeek.com/thread/999/x"})
    t2 = scraper._entry_to_thread(partial)
    assert t2 is not None
    assert t2.thread_id == "999"

    # forum_override (solo guild path)
    solo = feedparser.FeedParserDict({
        "link": "https://boardgamegeek.com/thread/555/solo-slug",
        "title": "Nemesis solo win rate",
    })
    t3 = scraper._entry_to_thread(solo, forum_override="1 Player Guild")
    assert t3 is not None
    assert t3.forum_name == "1 Player Guild"
    assert t3.category == "SOLO"


def _rss_xml(entries):
    items = "".join(
        f"<item><title>{t}</title><link>{link}</link><guid>{link}</guid></item>"
        for t, link in entries
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>BGG</title>{items}</channel></rss>"""


def _mock_session(monkeypatch, scraper, rss_content):
    resp = AsyncMock()
    resp.status = 200
    resp.text = AsyncMock(return_value=rss_content)

    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=resp)
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    session.closed = False

    monkeypatch.setattr(scraper.bgg, "_get_session", AsyncMock(return_value=session))
    monkeypatch.setattr(scraper.bgg.throttler, "acquire", AsyncMock())


@pytest.mark.asyncio
async def test_search_threads_for_game_quality_gate(monkeypatch):
    scraper = BGGForumScraper()

    fake_game = MagicMock()
    fake_game.id = "174430"
    monkeypatch.setattr("services.bgg_forum_impl.search_board_games", lambda q: [fake_game])

    rss = _rss_xml([
        ("Thread: Gloomhaven:: Rules:: line of sight question", "https://boardgamegeek.com/thread/301/rules-q"),
        ("Thread: Gloomhaven:: General:: My impressions after 10 scenarios", "https://boardgamegeek.com/thread/302/impressions"),
    ])
    _mock_session(monkeypatch, scraper, rss)

    threads = await scraper.search_threads_for_game("Gloomhaven")

    # The rules question must be filtered out by the quality gate
    assert len(threads) == 1
    assert "impressions" in threads[0].title.lower()
    # Game name attribution is set on surviving threads
    assert threads[0].game_names_mentioned == ["Gloomhaven"]


@pytest.mark.asyncio
async def test_fetch_hot_threads_survives_broken_entries(monkeypatch):
    scraper = BGGForumScraper()

    # One item missing <link> entirely — must not kill the whole feed
    items = (
        "<item><title>Thread: broken entry without link</title></item>"
        "<item><title>Thread: Gloomhaven:: General:: impressions</title>"
        "<link>https://boardgamegeek.com/thread/401/ok</link>"
        "<guid>https://boardgamegeek.com/thread/401/ok</guid></item>"
    )
    rss = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>BGG</title>{items}</channel></rss>"""

    _mock_session(monkeypatch, scraper, rss)

    threads = await scraper.fetch_hot_threads(limit=5)
    assert len(threads) == 1
    assert threads[0].thread_id == "401"

import pytest
from contracts.meta_publisher import (
    MetaPublisherContract,
    PostNotApprovedError,
    PublishResult,
    MediaUploadResult,
    AccountMetrics,
)
from contracts.bgg_forum_scraper import BGGForumScraperContract, ForumThread
from contracts.gamefound_scraper import GamefoundScraperContract, CrowdfundingCampaign


class DummyMetaPublisher(MetaPublisherContract):
    async def verify_token(self) -> bool:
        return True

    async def upload_media_container(self, image_url_or_path: str, caption: str, is_carousel: bool = False) -> MediaUploadResult:
        return MediaUploadResult(media_id="media_123", container_id="cnt_123", status="uploaded")

    async def publish_post(self, container_id: str, is_approved: bool, scheduled_publish_time: str | None = None) -> PublishResult:
        if not is_approved:
            raise PostNotApprovedError("CRITICAL: Human approval required before publishing.")
        return PublishResult(
            external_id="ig_post_999",
            permalink="https://instagram.com/p/mock999",
            published_at="2026-09-19T23:30:00Z",
        )

    async def get_metrics(self) -> AccountMetrics:
        return AccountMetrics(username="botan_gra_sam", followers_count=1200, media_count=45)

    async def get_post_insights(self, media_id: str):
        from contracts.meta_publisher import PostInsights
        return PostInsights(
            media_id=media_id,
            permalink=f"https://instagram.com/p/{media_id}",
            like_count=184,
            comments_count=24,
            reach=1250,
        )


@pytest.mark.asyncio
async def test_meta_publisher_contract_guardrail():
    pub = DummyMetaPublisher()
    assert await pub.verify_token() is True

    # Check that unapproved post MUST raise PostNotApprovedError
    with pytest.raises(PostNotApprovedError, match="Human approval required"):
        await pub.publish_post("cnt_123", is_approved=False)

    # Approved post succeeds
    res = await pub.publish_post("cnt_123", is_approved=True)
    assert res.external_id == "ig_post_999"


def test_scraper_models_validation():
    thread = ForumThread(
        thread_id="12345",
        title="Solo rules in 2026",
        forum_name="Solo Board Games",
        author="Kuba",
        reply_count=12,
        last_post_at="2026-09-19",
        url="https://boardgamegeek.com/thread/12345",
        game_names_mentioned=["Nemesis", "Spirit Island"],
    )
    assert thread.thread_id == "12345"
    assert "Nemesis" in thread.game_names_mentioned

    campaign = CrowdfundingCampaign(
        campaign_id="gf_99",
        title="Epic Space Explorer Solo",
        publisher_name="Awaken Realms",
        funding_percent=450.5,
        amount_raised=250000.0,
        backers_count=3200,
        days_left=5,
        has_solo_mode=True,
        url="https://gamefound.com/projects/epic-space",
    )
    assert campaign.has_solo_mode is True
    assert campaign.funding_percent == 450.5


from contracts.llm_copywriter import (
    LLMCopywriterContract,
    HookGenerationRequest,
    HookGenerationResult,
    RefinedCaptionResult,
    BoardGameContext,
)
from contracts.proactive_radar import (
    ProactiveRadarContract,
    ShelfGameSummary,
    HotnessGame,
    IdeaSuggestion,
    ProactiveRadarReport,
)


class DummyLLMCopywriter(LLMCopywriterContract):
    async def generate_hooks(self, request: HookGenerationRequest) -> HookGenerationResult:
        return HookGenerationResult(
            hooks={
                "situational": f"Klimatyczna partia w {request.game.name if request.game else 'grę'}...",
                "dilemma": "Wybór w 4. rundzie zaważył na wszystkim...",
                "mechanic": "Kombo z kartami dało niesamowitą przewagę...",
                "community": "Jakie są Wasze ulubione strategie?",
            },
            slop_score=0.05,
        )

    async def compose_caption(self, notes, chosen_hook, game=None, publisher_ig_handle=None, tone="authentic_player") -> RefinedCaptionResult:
        return RefinedCaptionResult(
            full_caption=f"{chosen_hook}\n\n{notes}\n\n#botangrasam #gryplanszowe",
            hook=chosen_hook,
            body=notes,
            publisher_tag=publisher_ig_handle,
            hashtags=["#botangrasam", "#gryplanszowe"],
            word_count=25,
            char_count=180,
        )

    def audit_anti_slop(self, text: str):
        banned = ["game-changer", "w dzisiejszym zabieganym świecie"]
        found = [b for b in banned if b in text.lower()]
        return (len(found) == 0, found)


class DummyProactiveRadar(ProactiveRadarContract):
    async def scan_hotness_cross_reference(self, shelf, hotness):
        shelf_ids = {s.id for s in shelf}
        matches = []
        for h in hotness:
            if h.id in shelf_ids:
                matches.append(
                    IdeaSuggestion(
                        id=f"sug_{h.id}",
                        game_id=h.id,
                        game_name=h.name,
                        suggested_title=f"{h.name} wskoczył na #{h.rank} BGG Hotness!",
                        starter_notes=f"Trending game from shelf: {h.name}",
                        trigger_type="bgg_hotness_surge",
                        reasoning="Wysokie zainteresowanie społeczności w tym tygodniu.",
                        bgg_hotness_rank=h.rank,
                    )
                )
        return matches

    async def scan_neglected_shelf_gems(self, shelf, min_rating=7.5, days_since_last_post=60):
        return [
            IdeaSuggestion(
                id=f"neg_{s.id}",
                game_id=s.id,
                game_name=s.name,
                suggested_title=f"Klasyk z półki: {s.name}",
                starter_notes="Dawno nie publikowana perełka.",
                trigger_type="shelf_neglected_gem",
                reasoning=f"Oceniona na {s.rating_avg}, nie była na profilu od dawna.",
            )
            for s in shelf if (s.rating_avg or 0) >= min_rating
        ]

    async def generate_weekly_pipeline_proposals(self, shelf, hotness, proposals_count=3):
        hot_matches = await self.scan_hotness_cross_reference(shelf, hotness)
        neglected = await self.scan_neglected_shelf_gems(shelf)
        combined = (hot_matches + neglected)[:proposals_count]
        return ProactiveRadarReport(
            generated_at="2026-09-20T14:45:00Z",
            total_shelf_games=len(shelf),
            hotness_matches_count=len(hot_matches),
            suggested_ideas=combined,
            recommended_post_day="Czwartek 19:00",
        )


@pytest.mark.asyncio
async def test_llm_copywriter_contract_flow():
    writer = DummyLLMCopywriter()
    req = HookGenerationRequest(
        raw_notes="Ciężka runda solo, zabrakło tytanu.",
        game=BoardGameContext(id="167791", name="Terraformacja Marsa"),
    )
    res = await writer.generate_hooks(req)
    assert len(res.hooks) == 4
    assert res.slop_score < 0.1

    is_clean, violations = writer.audit_anti_slop("To prawdziwy game-changer na stole!")
    assert is_clean is False
    assert "game-changer" in violations


@pytest.mark.asyncio
async def test_proactive_radar_contract_flow():
    radar = DummyProactiveRadar()
    shelf = [
        ShelfGameSummary(id="167791", name="Terraformacja Marsa", rating_avg=8.4),
        ShelfGameSummary(id="2453", name="Blokus", rating_avg=7.2),
    ]
    hotness = [
        HotnessGame(id="167791", rank=3, name="Terraformacja Marsa"),
        HotnessGame(id="9999", rank=1, name="Inna Gra"),
    ]
    report = await radar.generate_weekly_pipeline_proposals(shelf, hotness, proposals_count=3)
    assert report.hotness_matches_count == 1
    assert len(report.suggested_ideas) >= 1
    assert report.suggested_ideas[0].game_name == "Terraformacja Marsa"


import pytest
from PIL import Image
from core.models import BoardGame
from core.renderer import Composer4K


def test_composer_render_spotlight():
    composer = Composer4K()
    game = BoardGame(
        id="167791",
        name="Terraforming Mars",
        year_published=2016,
        min_players=1,
        max_players=5,
        playing_time=120,
        rating_avg=8.38,
        weight=3.26,
    )

    # Render 4:5 standard
    img_4x5 = composer.render_spotlight(game=game, aspect_ratio=(4, 5), high_res=False)
    assert isinstance(img_4x5, Image.Image)
    assert img_4x5.size == (1080, 1350)

    # Render 9:16 standard
    img_9x16 = composer.render_spotlight(game=game, aspect_ratio=(9, 16), high_res=False)
    assert isinstance(img_9x16, Image.Image)
    assert img_9x16.size == (1080, 1920)


def test_composer_render_instagram_mockup():
    composer = Composer4K()
    dummy_feed = Image.new("RGB", (600, 600), (40, 60, 80))
    img = composer.render_instagram_mockup(
        feed_image=dummy_feed,
        caption="To jest testowy opis na Instagramie! #botangrasam #gryplanszowe",
        username="botan_gra_sam",
        game_title="Terraformacja Marsa",
    )
    assert isinstance(img, Image.Image)
    assert img.size == (1080, 1920)

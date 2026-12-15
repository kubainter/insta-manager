import tempfile
from pathlib import Path
import pytest
from core.db import (
    init_db,
    create_card,
    get_card,
    list_cards,
    update_card,
    delete_card,
    move_card,
    postpone_card,
    create_post,
    get_post,
    get_post_by_card_id,
    update_post,
    upsert_board_game,
    get_board_game,
    search_board_games,
    update_game_last_posted,
    upsert_publisher_map,
    get_publisher_by_name,
    verify_publisher,
    create_signature,
    list_signatures,
    update_signature,
    set_signature_default,
    delete_signature,
)
from core.models import (
    BoardGame,
    KanbanCardCreate,
    KanbanCardUpdate,
    PostCreate,
    PostUpdate,
    PublisherMapCreate,
    SignatureCreate,
    SignatureUpdate,
)


@pytest.fixture
def temp_db(tmp_path):
    db_file = tmp_path / "test_publisher.db"
    init_db(db_file)
    return db_file


def test_kanban_cards_crud(temp_db):
    # 1. Create
    card = create_card(KanbanCardCreate(title="Solo run in Nemesis", status="ideas"), db_path=temp_db)
    assert card.id is not None
    assert card.title == "Solo run in Nemesis"
    assert card.status == "ideas"

    # 2. Get
    fetched = get_card(card.id, db_path=temp_db)
    assert fetched is not None
    assert fetched.title == card.title

    # 3. List
    cards = list_cards(status="ideas", db_path=temp_db)
    assert len(cards) == 1

    # 4. Move
    moved = move_card(card.id, "preparing", 1, db_path=temp_db)
    assert moved.status == "preparing"
    assert moved.column_order == 1

    # 5. Postpone
    postponed = postpone_card(card.id, hours=24, db_path=temp_db)
    assert postponed.postpone_count == 1
    assert postponed.scheduled_for is not None

    # 6. Delete
    deleted = delete_card(card.id, db_path=temp_db)
    assert deleted is True
    assert get_card(card.id, db_path=temp_db) is None


def test_posts_crud(temp_db):
    card = create_card(KanbanCardCreate(title="Test card"), db_path=temp_db)
    post = create_post(PostCreate(
        kanban_card_id=card.id,
        platform="instagram",
        caption="Epic board game photo",
        is_approved=False,
    ), db_path=temp_db)

    assert post.id is not None
    assert post.is_approved is False

    # Get by card ID
    fetched = get_post_by_card_id(card.id, db_path=temp_db)
    assert fetched is not None
    assert fetched.id == post.id

    # Update approval
    updated = update_post(post.id, PostUpdate(is_approved=True), db_path=temp_db)
    assert updated.is_approved is True


def test_board_games_crud(temp_db):
    game = BoardGame(
        id="167791",
        name="Terraforming Mars",
        year_published=2016,
        min_players=1,
        max_players=5,
        playing_time=120,
        rating_avg=8.38,
        weight=3.26,
        categories=["Sci-Fi", "Economic"],
        mechanics=["Tile Placement", "Solo / Solitaire Game"],
        publishers=["FryxGames", "Rebel"],
    )
    saved = upsert_board_game(game, db_path=temp_db)
    assert saved.id == "167791"

    fetched = get_board_game("167791", db_path=temp_db)
    assert fetched is not None
    assert fetched.name == "Terraforming Mars"
    assert "Tile Placement" in fetched.mechanics

    # Search
    search_res = search_board_games("Terraform", db_path=temp_db)
    assert len(search_res) == 1
    assert search_res[0].id == "167791"

    # Update last posted
    update_game_last_posted("167791", timestamp="2026-09-19T20:00:00", db_path=temp_db)
    updated_game = get_board_game("167791", db_path=temp_db)
    assert updated_game.last_posted_at == "2026-09-19T20:00:00"


def test_publishers_map_crud(temp_db):
    pub = upsert_publisher_map(
        PublisherMapCreate(
            bgg_publisher_name="Portal Games",
            ig_handle="@portalgamespl",
            is_verified=False,
        ),
        db_path=temp_db,
    )
    assert pub.id is not None
    assert pub.is_verified is False

    # Verify
    verified = verify_publisher(pub.id, is_verified=True, db_path=temp_db)
    assert verified.is_verified is True


def test_signature_crud_and_default_per_kind(temp_db):
    first = create_signature(
        SignatureCreate(name="CTA", content="Pełna recenzja w komentarzu", kind="caption"),
        db_path=temp_db,
    )
    second = create_signature(
        SignatureCreate(name="Sign-off", content="Botan gra sam", kind="caption", is_default=True),
        db_path=temp_db,
    )
    assert first.id != second.id
    assert second.is_default is True

    listed = list_signatures(kind="caption", db_path=temp_db)
    assert len(listed) == 2
    assert sum(1 for s in listed if s.is_default) == 1
    assert listed[0].id == second.id

    updated = update_signature(first.id, SignatureUpdate(content="Zmieniona treść"), db_path=temp_db)
    assert updated.content == "Zmieniona treść"

    defaulted = set_signature_default(first.id, db_path=temp_db)
    assert defaulted.id == first.id
    assert defaulted.is_default is True
    listed = list_signatures(kind="caption", db_path=temp_db)
    assert sum(1 for s in listed if s.is_default) == 1

    assert delete_signature(first.id, db_path=temp_db) is True
    assert delete_signature(first.id, db_path=temp_db) is False


def test_signature_kind_filter(temp_db):
    create_signature(SignatureCreate(name="Caption", content="caption", kind="caption"), db_path=temp_db)
    create_signature(SignatureCreate(name="Comment", content="comment", kind="first_comment"), db_path=temp_db)

    comments = list_signatures(kind="first_comment", db_path=temp_db)

    assert len(comments) == 1
    assert comments[0].kind == "first_comment"

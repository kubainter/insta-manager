import pytest
from core.copy_engine import CopyEngine, AntiSlopViolation
from core.models import BoardGame


def test_copy_engine_rejects_empty_or_short_notes():
    engine = CopyEngine()
    valid, msg = engine.validate_notes("")
    assert not valid

    valid, msg = engine.validate_notes("fajna gra")
    assert not valid
    assert "tylko 2 słów" in msg


def test_copy_engine_rejects_blacklisted_ai_slop():
    engine = CopyEngine()
    valid, msg = engine.validate_notes("Ta gra to prawdziwy hit na moim stole.")
    assert not valid
    assert "banał marketingowy" in msg

    with pytest.raises(AntiSlopViolation):
        engine.sanitize_text("Niezapomniane chwile przy planszy z przyjaciółmi!")


def test_copy_engine_generates_4_hooks_and_strict_hashtags():
    engine = CopyEngine()
    notes = "Runda piąta w solo Nemesis, królowa weszła do śluzy powietrznej, a mnie został 1 nabój."
    game = BoardGame(
        id="193738",
        name="Nemesis",
        mechanics=["Solo / Solitaire Game", "Hidden Roles"],
    )

    hooks = engine.generate_hooks(notes, game=game)
    assert len(hooks) == 4
    assert "situational" in hooks
    assert "dilemma" in hooks
    assert "mechanic" in hooks
    assert "community" in hooks

    # Test full composition
    composed = engine.compose_full_post(
        notes=notes,
        hook_variant="situational",
        game=game,
        publisher_handle="@awakenrealms",
    )

    assert "Nemesis" in composed["caption"]
    assert "@awakenrealms" in composed["caption"]

    # Verify hashtag count strictly between 3 and 5
    tag_count = int(composed["hashtag_count"])
    assert 3 <= tag_count <= 5
    assert "#botangrasam" in composed["hashtags"]

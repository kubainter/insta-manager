import pytest
from core.bgg_csv_parser import parse_bgg_csv


SAMPLE_BGG_CSV = """objectid,objectname,yearpublished,minplayers,maxplayers,playingtime,rating,avgweight,own,categories,mechanics,publishers
167791,Terraforming Mars,2016,1,5,120,8.38,3.26,1,Economic;Sci-Fi,Drafting;Tile Placement,FryxGames;Rebel
224517,Brass: Birmingham,2018,2,4,120,8.59,3.88,1,Economic;Industry,Hand Management;Network Building,Roxley;PHALANX
123456,Unowned Wishlist Game,2023,1,4,60,7.50,2.10,0,Card Game,Set Collection,Indie Pub
"""


def test_parse_bgg_csv_all():
    games = parse_bgg_csv(SAMPLE_BGG_CSV, only_owned=False)
    assert len(games) == 3

    g1 = games[0]
    assert g1.id == "167791"
    assert g1.name == "Terraforming Mars"
    assert g1.year_published == 2016
    assert g1.min_players == 1
    assert g1.max_players == 5
    assert g1.playing_time == 120
    assert g1.rating_avg == 8.38
    assert g1.user_rating == 8.38
    assert g1.weight == 3.26
    assert "Tile Placement" in g1.mechanics
    assert "FryxGames" in g1.publishers


def test_parse_bgg_csv_only_owned():
    games = parse_bgg_csv(SAMPLE_BGG_CSV, only_owned=True)
    assert len(games) == 2
    game_names = [g.name for g in games]
    assert "Terraforming Mars" in game_names
    assert "Brass: Birmingham" in game_names
    assert "Unowned Wishlist Game" not in game_names


def test_parse_bgg_csv_windows_1250_polish():
    polish_csv = (
        "objectid,objectname,yearpublished,own\n"
        "99901,Brzdęk! Nie drażnij smoka,2016,1\n"
        "99902,Wsiąść do pociągu: Europa,2005,1\n"
    )
    raw_bytes = polish_csv.encode("cp1250")
    games = parse_bgg_csv(raw_bytes, only_owned=True)
    assert len(games) == 2
    assert games[0].name == "Brzdęk! Nie drażnij smoka"
    assert games[1].name == "Wsiąść do pociągu: Europa"


def test_parse_bgg_csv_malformed_rows():
    malformed_csv = (
        "objectid,objectname,yearpublished,own\n"
        "88801,Short Row\n"
        "88802,Valid Row,2022,1\n"
    )
    games = parse_bgg_csv(malformed_csv, only_owned=False)
    assert len(games) == 2
    assert games[0].id == "88801"
    assert games[0].name == "Short Row"
    assert games[0].year_published is None
    assert games[1].id == "88802"

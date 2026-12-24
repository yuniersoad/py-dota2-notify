from dota2_notify.models.match import HERO_NAMES, Player


def test_hero_names_includes_bex_and_bogg():
    player = Player(
        account_id=12345,
        player_slot=0,
        hero_id=150,
        kills=5,
        deaths=2,
        assists=10,
    )
    assert HERO_NAMES[150] == "Bex & Bogg"
    assert player.hero_name == "Bex & Bogg"


def test_unknown_hero_name():
    player = Player(
        account_id=12345,
        player_slot=0,
        hero_id=9999,
        kills=0,
        deaths=0,
        assists=0,
    )
    assert player.hero_name == "Unknown Hero (ID: 9999)"

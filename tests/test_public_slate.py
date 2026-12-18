"""Public CFB slate is descriptive only."""

from datetime import datetime, timezone
from types import SimpleNamespace

from cfbmodel import export, matrix


def _form(off_ppa=0.2, stuff=0.2):
    return matrix.TeamForm(
        off_ppa=off_ppa, off_successRate=0.45, off_explosiveness=1.3,
        off_stuffRate=stuff, def_ppa=0.15, def_successRate=0.40,
        def_explosiveness=1.1, def_stuffRate=0.22, plays=68.0,
    )


def _forecast(away="Away U", home="Home U"):
    return SimpleNamespace(home=home, away=away, neutral=False)


def test_completed_bowl_keeps_actual_date_and_score_without_a_new_forecast():
    payload = export.public_slate(season=2026, week=17, forms={}, forecasts=[], slate_games=[{
        "awayTeam": "Away U", "homeTeam": "Home U", "startDate": "2026-12-15T22:30:00Z",
        "completed": True, "awayPoints": 17, "homePoints": 24, "neutralSite": True,
    }])
    game = payload["games"][0]
    assert game["kickoff_utc"] == "2026-12-15T22:30:00Z"
    assert game["game_state"] == "final" and game["away_score"] == 17 and game["home_score"] == 24


def test_public_slate_ranks_form_and_drops_prices():
    forms = {"Home U": _form(0.3, 0.1), "Away U": _form(0.1, 0.3)}
    kickoff = datetime(2026, 9, 19, 19, 0, tzinfo=timezone.utc)
    payload = export.public_slate(
        season=2026, week=4,
        slate_games=[{
            "homeTeam": "Home U", "awayTeam": "Away U",
            "completed": False, "neutralSite": False, "venueId": 1,
        }],
        forecasts=[(_forecast(), kickoff)],
        forms=forms,
        season_games=[{
            "homeTeam": "Home U", "awayTeam": "Away U",
            "completed": True, "homePoints": 31, "awayPoints": 17,
        }],
    )
    assert payload["schema"] == "chase-public-slate/1"
    game = payload["games"][0]
    assert game["away_name"] == "Away U"
    assert game["home_record"] == "1-0"
    assert game["away_record"] == "0-1"
    away_ppa = game["away_form"]["rates"]["off_ppa"]
    home_ppa = game["home_form"]["rates"]["off_ppa"]
    assert home_ppa["rank"] == 1
    assert away_ppa["rank"] == 2
    assert away_ppa["of"] == 2
    assert away_ppa["better"] == "high"
    stuff = game["away_form"]["rates"]["off_stuffRate"]
    assert stuff["better"] == "low"
    assert stuff["rank"] == 2  # 0.3 stuffed is worse than 0.1
    assert game["home_recent"][0]["won"] is True
    assert game["away_recent"][0]["won"] is False
    leaked = export._PUBLIC_FORBIDDEN & export._walk_keys(payload)
    assert not leaked


def test_public_slate_omits_incomplete_form():
    payload = export.public_slate(
        season=2026, week=1,
        slate_games=[{"homeTeam": "A", "awayTeam": "B"}],
        forecasts=[],
        forms={"A": matrix.TeamForm()},
    )
    game = payload["games"][0]
    assert "home_form" not in game
    assert "away_form" not in game


def test_form_ranks_are_places_among_fbs_only():
    # Owner 2026-11-13: no rank past the number of teams in the cohort. FCS
    # schools stay out of the pool; an FCS opponent is placed on the FBS scale.
    forms = {"Home U": _form(0.3), "Away U": _form(0.1), "Other U": _form(0.2),
             "FCS A": _form(0.5), "FCS B": _form(-0.4)}
    payload = export.public_slate(
        season=2026, week=4,
        slate_games=[{"homeTeam": "Home U", "awayTeam": "FCS B", "completed": False,
                      "neutralSite": False, "venueId": 1}],
        forecasts=[(_forecast(away="FCS B"), None)],
        forms=forms,
        fbs={"Home U", "Away U", "Other U"},
    )
    game = payload["games"][0]
    home, away = game["home_form"]["rates"]["off_ppa"], game["away_form"]["rates"]["off_ppa"]
    assert (home["rank"], home["of"]) == (1, 3)
    assert (away["rank"], away["of"]) == (3, 3), "below every FBS school, still within the scale"


def test_both_slate_writers_pass_the_fbs_cohort():
    # The production build (site.py) writes the published slate.json; the CLI
    # export writes the same file. Both must rank among FBS only.
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "src" / "cfbmodel"
    for name in ("site.py", "cli.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert "fbs=({g.home for g in current_games if g.home_is_fbs}" in text, name

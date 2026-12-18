"""Postseason boards retain season identity, all assigned games and TBD rounds."""
from datetime import datetime, timezone

import pytest

from scripts import build_current
from cfbmodel import authority, export, forecast, site
from cfbmodel.sources import cfbd, espn_box, espn_schedule, espn_odds, oddsapi
from cfbmodel.sources.espn_odds import lines as espn_lines


@pytest.mark.parametrize("now", [datetime(2026, 12, 15, tzinfo=timezone.utc),
                                datetime(2027, 1, 15, tzinfo=timezone.utc)])
def test_postseason_selection_keeps_starting_season(monkeypatch, now):
    monkeypatch.setattr(cfbd, "games", lambda season, **kw: [
        {"week": 1, "startDate": "2026-12-15T22:30Z"}])
    assert build_current.current_season(now) == 2026
    assert build_current.official_week(now, 2026) == 17


def test_bowl_schedule_does_not_replace_upcoming_army_navy(monkeypatch):
    def games(season, **kw):
        return [{"week": 1, "startDate": "2026-12-15T22:30Z"}] if kw else [
            {"week": 15, "startDate": "2026-12-12T20:00Z"}]
    monkeypatch.setattr(cfbd, "games", games)
    assert build_current.official_week(datetime(2026, 12, 10, tzinfo=timezone.utc), 2026) == 15


def test_cfbd_postseason_queries_and_model_identity(monkeypatch):
    calls = []
    def get(path, **kw):
        calls.append(path)
        return [{"week": 1, "homeClassification": "fbs", "awayClassification": "fbs"}]
    monkeypatch.setattr(cfbd, "get", get)
    monkeypatch.setattr(cfbd, "_week_is_settled", lambda *a: False)
    monkeypatch.setattr(cfbd, "_season_is_closed", lambda *a: False)
    assert cfbd.games(2026, week=17)[0]["week"] == 17
    cfbd.lines(2026, week=17)
    cfbd.game_advanced_stats(2026, week=17)
    assert calls == ["/games?year=2026&seasonType=postseason&classification=fbs&week=1",
                     "/lines?year=2026&seasonType=postseason&week=1",
                     "/stats/game/advanced?year=2026&week=1&seasonType=postseason&excludeGarbageTime=true"]


def test_postseason_espn_cache_cannot_reuse_september_week_one(monkeypatch):
    cached, urls = [], []
    monkeypatch.setattr(espn_box, "_cached", lambda name: cached.append(name))
    monkeypatch.setattr(espn_box, "_get", lambda url: urls.append(url) or {"events": []})
    espn_box.week_events(2026, 17)
    assert cached == ["scoreboard_2026_3_1.json"]
    assert "seasontype=3" in urls[0] and "week=1" in urls[0] and "dates=2026" in urls[0]


def _event(event_id, home_id, away_id, headline):
    return {"id": event_id, "date": "2027-01-15T00:30Z", "status": {"type": {"completed": False}},
            "competitions": [{"neutralSite": True, "notes": [{"headline": headline}],
                              "competitors": [{"homeAway": side, "team": {
                                  "id": team_id, "displayName": name, "abbreviation": name}}
                                  for side, team_id, name in (("home", home_id, "Home" if home_id != "-1" else "TBD"),
                                                              ("away", away_id, "Away" if away_id != "-2" else "TBD"))]}]}


def test_all_assigned_playoff_games_required_and_tbd_rounds_distinct(monkeypatch):
    events = [_event("1", "10", "20", "Bowl"),
              _event("2", "-1", "-2", "Playoff semifinal"),
              _event("3", "-1", "-2", "Playoff championship")]
    monkeypatch.setattr(espn_box, "week_events", lambda *a: events)
    games = [{"week": 17, "homeId": 10, "awayId": 20, "homeTeam": "Home", "awayTeam": "Away",
              "homeClassification": "fbs", "awayClassification": "fbs"}]
    rows, receipt = espn_schedule.refresh(games, 2026, 17)
    assert receipt["complete"] and receipt["matched"] == 1
    assert [g["event_id"] for g in receipt["pending_games"]] == ["2", "3"]
    assert rows[0]["notes"] == "Bowl" and rows[0]["neutralSite"]
    events.append(_event("4", "30", "40", "Another assigned bowl"))
    assert not espn_schedule.refresh(games, 2026, 17)[1]["complete"]


def test_pending_rounds_render_without_inventing_forecasts(monkeypatch):
    monkeypatch.setattr(site, "_conference_table", lambda *a: "")
    pending = {"event_id": "3", "event_name": "Playoff championship", "away": "TBD",
               "home": "TBD", "kickoff": "2027-01-25T00:30Z", "forecast_state": "awaiting_matchup"}
    payload = export.payload(season=2026, week=17, rows=[], pending_games=[pending])
    assert payload["games"] == [] and payload["pending_games"] == [pending]
    page = site.render(season=2026, week=17, rows=[], rating_table={}, authority=authority.current(),
                       health={"schedule_verification": {"pending_games": [pending]}})
    assert "Bowls &amp; Playoff Board" in page
    assert "Playoff championship" in page and "Prediction pending" in page


def test_postseason_odds_target_the_same_season_and_slate(monkeypatch):
    urls = []
    event = _event("1", "10", "20", "Bowl")
    event["competitions"][0]["odds"] = [{"provider": {"name": "DraftKings"}, "overUnder": 50,
        "pointSpread": {"home": {"close": {"line": "-3.5"}}}}]
    def get(url):
        urls.append(url)
        return {"season": {"year": 2026, "type": 3}, "week": {"number": 1}, "events": [event]}
    monkeypatch.setattr(espn_odds, "_get", get)
    quotes, _ = espn_lines(season=2026, week=17)
    assert len(urls) == 1 and "dates=2026&seasontype=3&week=1" in urls[0]
    assert quotes[0]["home_spread"] == -3.5 and quotes[0]["total"] == 50


def test_empty_aggregate_odds_recover_from_eastern_dated_scoreboards(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(espn_odds, "datetime", Clock)
    event = _event("1", "10", "20", "Playoff semifinal")
    pending = _event("2", "-1", "-2", "Unassigned final")
    calls = []
    def get(url):
        calls.append(url)
        if "dates=20270114" in url:
            quoted = {**event, "competitions": [{**event["competitions"][0], "odds": [
                {"provider": {"name": "DraftKings"}, "overUnder": 50},
                {"provider": {"name": "OtherBook"}, "overUnder": 99}]}]}
            return {"events": [quoted]}
        return {"season": {"type": 3}, "week": {"number": 1}, "events": [event, pending]}
    monkeypatch.setattr(espn_odds, "_get", get)
    quotes, _ = espn_lines(season=2026, week=17)
    assert len(calls) == 2 and "dates=20270114" in calls[-1]
    assert len(quotes) == 1 and quotes[0]["total"] == 50


def test_build_prices_the_exact_scoreboard_it_verified_without_a_second_aggregate(monkeypatch):
    event = _event("1", "10", "20", "Bowl")
    event["competitions"][0]["odds"] = [{"provider": {"name": "DraftKings"}, "overUnder": 50,
        "pointSpread": {"home": {"close": {"line": "-3.5"}}}}]
    def unwanted(*a, **kw):
        raise AssertionError("a second aggregate or paid request must not replace verified quotes")
    monkeypatch.setattr(espn_odds, "lines", espn_lines)
    monkeypatch.setattr(espn_odds, "_get", unwanted)
    monkeypatch.setattr(oddsapi, "remaining", unwanted)
    prices = oddsapi.fetch_lines({"Home": None, "Away": None}, needed={("Home", "Away")},
                                season=2026, week=17, events=[event])
    assert prices[("Home", "Away")].home_spread == -3.5
    assert prices[("Home", "Away")].total == 50


def test_independent_proxy_requires_current_same_book_and_matching_fixture(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 18, tzinfo=timezone.utc)
    monkeypatch.setattr(espn_odds, 'datetime', Clock)
    events = [{"id": str(i), "date": "2026-12-19T20:00Z"} for i in range(1, 6)]
    events[-1]['date'] = '2026-12-17T20:00Z'
    base = {"id": "1", "kickoff_utc": "2026-12-19T20:00Z", "home": {"name": "Home"},
            "away": {"name": "Away"}, "lines": {"provider": "DraftKings", "home_current": -3, "total_current": 50}}
    rows = [base, {**base, "id": "2", "lines": {**base['lines'], "provider": "OtherBook"}},
            {**base, "id": "3", "kickoff_utc": "2026-12-20T20:00Z"},
            {**base, "id": "4", "home": {}},
            {**base, "id": "5", "kickoff_utc": "2026-12-17T20:00Z"}, {**base, "id": "999"}]
    calls = []
    monkeypatch.setattr(espn_odds, '_get', lambda url: calls.append(url) or {"games": rows})
    out = espn_odds._proxy_quotes([f'202612{day}' for day in range(18, 28)], events, 'draftkings')
    assert len(calls) == 2 and all(len(u.split('dates=')[1].split(',')) <= 8 for u in calls)
    assert len(out) == 1 and out[0]['event_id'] == '1' and out[0]['home_spread'] == -3
    assert out[0]['source'] == 'ESPN scoreboard via Chase Analytics'

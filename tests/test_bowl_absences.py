"""A draft opt-out reaches the board: Mestemaker, 2026-12-29."""
from datetime import datetime, timedelta, timezone

from cfbmodel import forecast as fc
from cfbmodel.sources import bowl_absences as ba
from cfbmodel.sources import cfbd, portal

KICK = datetime(2026, 12, 29, 22, 30, tzinfo=timezone.utc)
ROW = "<tr><td><small>{}</small></td><td><small>{}</small></td><td>1</td><td><small>{}</small></td></tr>"
PAGE = ("<h3>Pop-Tarts Bowl: Oklahoma State vs. Clemson</h3><ul><li><strong>Date:</strong> Tuesday, Dec. 29, 2026</li></ul>"
        '<h3><b><img alt="x"> </b>Oklahoma State opt-outs, injuries &amp; transfers</h3><table>'
        + ROW.format("Drew Mestemaker, QB", "Opt-out (NFL Draft)", "3,926 passing yards")
        + ROW.format("Evan Jackson, SAF", "Injured", "Hasn't played since Week 12")
        + ROW.format("Tre Page III, RB", "Transfer portal", "130 rushing yards")
        + "</table><h3>Clemson opt-outs, injuries &amp; transfers</h3><table>"
        + ROW.format("London Merritt, EDGE", "Suspended", "Suspended for first half")
        + ROW.format("Jarvis Green, RB", "Injured", "Out (411 rushing yards, 1 TD)") + "</table>")


def test_only_stated_absences_are_read():
    got = {(r["school"], r["player"]): (r["status"], r["date"]) for r in ba.parse_covers(PAGE)}
    assert got == {("Oklahoma State", "Drew Mestemaker"): ("out", "2026-12-29"),
                   ("Clemson", "London Merritt"): ("out_first_half", "2026-12-29"),
                   ("Clemson", "Jarvis Green"): ("out", "2026-12-29")}


def _reports(kick, tracker):
    return ba.reports([("Oklahoma State", kick), ("Tulsa", kick)],
                      {"Oklahoma State", "Tulsa"}, tracker=tracker)[0]


def test_the_opt_out_files_a_report_even_when_the_tracker_is_down():
    report = _reports(KICK, [])[("Oklahoma State", "2026-12-29")]
    assert report.status_of("Drew Mestemaker") == "out"


def test_a_school_with_no_row_is_unknown_not_healthy():
    assert not any(school == "Tulsa" for school, _ in _reports(KICK, ba.parse_covers(PAGE)))


def test_an_absence_applies_to_its_own_game_only():
    assert _reports(KICK + timedelta(days=17), ba.parse_covers(PAGE)) == {}


def test_the_edge_is_withheld_and_names_the_list(monkeypatch):
    from test_portal_bowl_availability import _forecast
    held = fc.withhold_for_availability(_forecast("Clemson", "Oklahoma State"), {"Oklahoma State": {
        "starting_qb": "Drew Mestemaker", "starting_qb_status": "out",
        "report": {"conference": ba.SOURCE}}})
    assert held.edge_points is None
    assert "listed out on the bowl absence list" in held.edge_withheld_reason


def test_a_week_nobody_played_costs_no_call(monkeypatch):
    asked = []
    schedule = [{"week": 15, "completed": True, "startDate": "2026-12-12T20:00:00Z"}]
    monkeypatch.setattr(cfbd, "_utc_now", lambda: datetime(2026, 12, 29, tzinfo=timezone.utc))
    monkeypatch.setattr(cfbd, "_current_season", lambda: 2026)
    monkeypatch.setattr(cfbd, "get", lambda path, **k: asked.append(path) or (schedule if "/games" in path else [{}]))
    assert cfbd.game_advanced_stats(2026, week=16) == [] and cfbd.games(2026, week=16) == []
    assert not any("week=16" in p for p in asked)
    assert cfbd.game_advanced_stats(2026, week=15) == [{}]


def test_the_portal_is_never_pinned_to_the_permanent_cache(monkeypatch):
    seen = {}
    monkeypatch.setattr(cfbd, "get", lambda path, **k: seen.update(k) or [])
    portal.departures(2026)
    assert seen == {"cacheable": False}

"""Bowl availability: a departure is the only part published as data.

Conferences require an availability report for *conference* games. A bowl is
non-conference, so none is filed and `availability.report_for` returns None for
every bowl team. On 2026-12-22 the board priced 33 bowl games and withheld
nothing, while 39 quarterbacks from those schools had entered the portal.
"""
from datetime import datetime, timezone

import pytest

from cfbmodel import forecast as fc
from cfbmodel.sources import portal

KICKOFF = datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc)


def dep(player, position="QB", entered="2026-12-01T00:00:00.000Z"):
    return portal.Departure(player=player, position=position, entered=entered, destination=None)


def test_only_departures_before_kickoff_count():
    """A player who left after the game was played did not miss it."""
    entries = (dep("Early Leaver", entered="2026-12-01T00:00:00.000Z"),
               dep("Late Leaver", entered="2027-01-09T00:00:00.000Z"))
    kept = portal.before(entries, KICKOFF)
    assert [d.player for d in kept] == ["Early Leaver"]


def test_a_departure_with_no_date_is_kept():
    """CFBD occasionally files an entry with no date; dropping it would hide
    a real absence, and the desk prints the blank."""
    assert len(portal.before((dep("No Date", entered=None),), KICKOFF)) == 1


def test_no_kickoff_keeps_every_departure():
    assert len(portal.before((dep("A"), dep("B")), None)) == 2


def test_gone_matches_the_starter_by_name_key():
    """The same key the availability report matches names with, so a suffix or
    a punctuation difference does not miss a departure."""
    entries = (dep("Baylor Hayes"),)
    assert portal.gone(entries, "Baylor Hayes", KICKOFF).player == "Baylor Hayes"
    assert portal.gone(entries, "Someone Else", KICKOFF) is None
    assert portal.gone(entries, None, KICKOFF) is None


def test_gone_ignores_a_departure_after_kickoff():
    assert portal.gone((dep("Late", entered="2027-02-01T00:00:00.000Z"),), "Late", KICKOFF) is None


def test_an_empty_portal_is_not_an_error():
    assert portal.before(None, KICKOFF) == ()
    assert portal.gone(None, "Anyone", KICKOFF) is None


def test_a_portal_quarterback_withholds_the_edge():
    """The gate that already exists for a conference designation must fire for
    the one absence a bowl can actually show."""
    assert "transfer_portal" in fc.QB_UNAVAILABLE


def test_the_withheld_reason_does_not_claim_a_report_exists():
    """No conference files a bowl report, so the sentence must not say one
    listed him - it says he entered the portal, and when."""
    status = {"Tulsa": {"starting_qb": "Baylor Hayes",
                        "starting_qb_status": "transfer_portal",
                        "starting_qb_portal_date": "2026-12-01T00:00:00.000Z"}}
    base = _forecast("Tulsa", "Kennesaw State")
    held = fc.withhold_for_availability(base, status)
    assert held.edge_points is None
    assert "entered the transfer portal on 2026-12-01" in held.edge_withheld_reason
    assert "availability report" not in held.edge_withheld_reason


def test_a_conference_designation_still_reads_as_one():
    status = {"Tulsa": {"starting_qb": "Someone", "starting_qb_status": "out"}}
    held = fc.withhold_for_availability(_forecast("Tulsa", "Kennesaw State"), status)
    assert "listed out on the availability report" in held.edge_withheld_reason


def _forecast(home, away):
    from dataclasses import fields
    kwargs = {}
    for f in fields(fc.Forecast):
        kwargs[f.name] = None
    kwargs.update(home=home, away=away, edge_points=3.0, market_margin=-2.5)
    if "authority" in kwargs:
        kwargs["authority"] = _Authority()
    return fc.Forecast(**kwargs)


class _Authority:
    def action_for(self, edge, has_price):
        return "NO_ACTION"

"""Build the dashboard for whatever week it currently is.

Season and week can be pinned with IN_SEASON / IN_WEEK (the deploy workflow wires
those to its dispatch inputs); otherwise both are inferred from the clock.

    python scripts/build_current.py --out _site/index.html
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from cfbmodel import site  # noqa: E402
from cfbmodel.sources import cfbd  # noqa: E402
from cfbmodel.season import POSTSEASON_WEEK  # noqa: E402

# Week 1 moves with the calendar. Anchor the fallback to Labor Day rather than
# a fixed August date. Weeks are capped at 15 so a postseason run does not ask
# CFBD for a nonexistent regular-season week.
MAX_WEEK = 15


def current_season(now: dt.datetime) -> int:
    """A season is labelled by the calendar year it starts in."""
    return now.year if now.month >= 7 else now.year - 1


def current_week(now: dt.datetime, season: int) -> int:
    september_first = dt.datetime(season, 9, 1, tzinfo=dt.timezone.utc)
    labor_day = september_first + dt.timedelta(days=(7 - september_first.weekday()) % 7)
    start = labor_day - dt.timedelta(days=7)
    return max(1, min(MAX_WEEK, ((now - start).days // 7) + 1))


def _kickoff(game: dict) -> dt.datetime | None:
    """UTC kickoff for a CFBD game row, or None when it cannot be read."""
    raw = game.get("startDate") or game.get("start_date")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.timezone.utc)


def first_unfinished_week(season: int) -> int | None:
    """The first regular-season week that still has an unplayed game.

    CFBD's calendar keeps a week "current" for a grace day past its endDate, so
    on Tue Sep 8 2026 it still answered week 1 -- a window that ran Aug 29 to
    Sep 7 and was fully played. Publishing that shows a finished slate as the
    current one, and a finished week has no live book lines left, so the
    production guard in site.build fails the deploy outright.

    Keys off `completed` rather than a missing score: two 2026 week-1 games
    against non-D1 opposition are flagged completed with no points recorded, so
    "first week with an unscored game" would pin to week 1 all season.

    Returns None when the schedule cannot be read, so a CFBD outage degrades to
    the calendar rule instead of failing the build.
    """
    try:
        games = cfbd.games(season)
    except Exception as exc:  # noqa: BLE001 - any source failure degrades, not fails
        print(f"schedule lookup unavailable ({exc}); using the calendar rule")
        return None
    # Kickoffs decide the week, with `completed` only as a tie-break. The
    # schedule is fixed months ahead; completion flags are only as current as
    # the last successful fetch. When the 2026 call allowance ran out, the
    # freshest schedule available had been captured before week 2 kicked off,
    # so "first unfinished week" answered 2 for days while week 3 was being
    # played -- the board froze on a slate that had already happened.
    now = dt.datetime.now(dt.timezone.utc)
    last_kickoff: dict[int, dt.datetime] = {}
    for game in games:
        week, moment = game.get("week"), _kickoff(game)
        if week is None or moment is None:
            continue
        week = int(week)
        if week not in last_kickoff or moment > last_kickoff[week]:
            last_kickoff[week] = moment
    upcoming = [week for week, moment in last_kickoff.items() if moment >= now]
    if upcoming:
        return max(1, min(MAX_WEEK, min(upcoming)))
    if last_kickoff:
        return max(1, min(MAX_WEEK, max(last_kickoff)))

    unfinished = [int(g["week"]) for g in games
                  if g.get("week") is not None and not g.get("completed")]
    if not unfinished:
        return None
    return max(1, min(MAX_WEEK, min(unfinished)))


def official_week(now: dt.datetime, season: int) -> int:
    """Resolve the week to publish.

    Schedule first (the first week with an unplayed game), then CFBD's calendar,
    then the clock. The calendar alone will name a completed week during its
    grace day; the schedule will not.
    """
    # CFBD numbers the entire bowl/CFP slate as postseason week 1. Keep a
    # monotonic model week so it cannot collide with the September board.
    if now.month in (12, 1, 2):
        try:
            starts = [moment for game in cfbd.games(season, season_type="postseason")
                      if (moment := _kickoff(game)) is not None]
            if starts and now >= min(starts) - dt.timedelta(days=1):
                return POSTSEASON_WEEK
        except cfbd.CFBDError as exc:
            raise RuntimeError("Cannot verify the postseason schedule") from exc
    unfinished = first_unfinished_week(season)
    if unfinished is not None:
        return unfinished
    try:
        periods = [p for p in cfbd.calendar(season)
                   if str(p.get("seasonType", "regular")).lower() == "regular"]
        dated = []
        for period in periods:
            start = dt.datetime.fromisoformat(str(period["startDate"]).replace("Z", "+00:00"))
            end = dt.datetime.fromisoformat(str(period["endDate"]).replace("Z", "+00:00"))
            dated.append((start, end, int(period["week"])))
        for start, end, week in dated:
            if start <= now <= end + dt.timedelta(days=1):
                return week
        begun = [week for start, _, week in dated if start <= now]
        if begun:
            return max(begun)
    except Exception as exc:
        print(f"calendar lookup unavailable ({exc}); using clock fallback")
    return current_week(now, season)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="_site/index.html")
    ap.add_argument("--season", type=int)
    ap.add_argument("--week", type=int)
    args = ap.parse_args()

    now = dt.datetime.now(dt.timezone.utc)
    season = args.season or int(os.environ.get("IN_SEASON") or 0) or current_season(now)
    week = args.week or int(os.environ.get("IN_WEEK") or 0) or official_week(now, season)

    print(f"building season={season} week={week}")
    path = site.build(season=season, week=week, out=Path(args.out))
    print(f"wrote {path} ({path.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

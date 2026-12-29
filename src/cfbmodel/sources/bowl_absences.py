"""Who is sitting out a bowl, when no conference files a report saying so.

A bowl is non-conference, so the reports `availability` reads do not exist for
one, and `portal` covers only players who left the program. A draft opt-out
does neither: on 2026-12-29 the board still had Drew Mestemaker starting the
Pop-Tarts Bowl seventeen days after he opted out of it.

Two sources, read together and filed as an ordinary `TeamReport`, so the
projections, the quarterback gate and the site all treat an opt-out exactly as
they treat a player a conference listed out:

* Covers' bowl tracker: one table per school under a heading for each bowl.
  Every row is read against that bowl's own date, so last year's page or an
  earlier round cannot rule anyone out of this game.
* `bowl_absences.json`: absences confirmed by the school or by two outlets,
  each with its source. It covers what the tracker states loosely ("Injured")
  and still stands when the tracker cannot be read.

Only a stated absence is listed. A tracker row that says just "Injured" is not
a designation, and a player in the portal may still play his bowl, so neither
is turned into "out" here. A school with no row gets no report: unknown, never
healthy.
"""

from __future__ import annotations

import html
import json
import re
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from . import availability
from .availability import OUT, OUT_FIRST_HALF, SEVERITY, Designation, TeamReport, name_key

COVERS_URL = "https://www.covers.com/ncaaf/bowl-game-opt-out-tracker"
USER_AGENT = "ChaseAnalytics/1.0 (+https://chase-analytics.com)"
CONFIRMED = Path(__file__).resolve().parents[1] / "bowl_absences.json"
SOURCE = "Bowl absences"
STAGE = "Bowl absence list"

_HEADING = re.compile(r"<h[23][^>]*>(.*?)</h[23]>", re.S)
_DATE = re.compile(r"Date:\s*(?:</strong>)?\s*\w+,\s+(\w{3})\w*\.?\s+(\d{1,2}),\s+(\d{4})")


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment or "")).split())


def _tracker_status(status: str, note: str) -> str | None:
    """The designation a tracker row states, or None when it states none."""
    label = status.lower()
    if label.startswith("opt-out"):
        return OUT
    if label.startswith("suspended"):
        return OUT_FIRST_HALF if "first half" in note.lower() else OUT
    if label.startswith("injured") and re.match(r"out\b", note.lower()):
        return OUT
    return None


def parse_covers(page: str) -> list[dict]:
    """[{school, date, player, position, status, reason}] from the tracker."""
    out: list[dict] = []
    day = None
    marks = list(_HEADING.finditer(page))
    for i, mark in enumerate(marks):
        title = _text(mark[1])
        body = page[mark.end(): marks[i + 1].start() if i + 1 < len(marks) else len(page)]
        found = _DATE.search(body)
        if found:
            try:
                day = datetime.strptime(" ".join(found.groups()), "%b %d %Y").date().isoformat()
            except ValueError:
                day = None
        team = re.match(r"(.+?) opt-outs, injuries", title)
        if not team or not day:
            continue
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.S):
            cells = [_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
            if len(cells) < 4 or "," not in cells[0]:
                continue
            player, position = (part.strip() for part in cells[0].rsplit(",", 1))
            status = _tracker_status(cells[1], cells[3])
            if status and player:
                out.append({"school": team[1], "date": day, "player": player,
                            "position": position, "status": status, "reason": cells[1]})
    return out


def _fetch_tracker() -> dict:
    request = urllib.request.Request(COVERS_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        rows = parse_covers(response.read().decode("utf-8", "replace"))
    if not rows:  # a redesign must read as an outage, not as nobody sitting out
        raise ValueError("no absences parsed from the bowl tracker")
    return {"rows": rows}


def _confirmed() -> list[dict]:
    return json.loads(CONFIRMED.read_text(encoding="utf-8"))["absences"]


def _near(day: str, kickoff: datetime) -> bool:
    """Same game: the tracker dates it in Eastern time, kickoff is UTC."""
    try:
        held = datetime.fromisoformat(day).date()
    except ValueError:
        return False
    return abs(held - (kickoff - timedelta(hours=5)).date()) <= timedelta(days=1)


def reports(games: list[tuple[str, datetime]], schools, *,
            tracker: list[dict] | None = None) -> tuple[dict[tuple[str, str], TeamReport], dict]:
    """((school, game date) -> report, source status) for the slate's schools.

    `games` is (school, kickoff) for every side on the slate.
    """
    status = {"source": SOURCE, "state": "fresh"}
    if tracker is None:
        payload, status = availability._cached("bowl_absences", _fetch_tracker, lambda p: p)
        status = {**status, "source": SOURCE}
        tracker = (payload or {}).get("rows") or []
    listed: dict[str, list[dict]] = {}
    # Confirmed rows first: the first row for a player is the one kept.
    for row in _confirmed() + tracker:
        school = availability.school_for(row["school"], schools)
        if school:
            listed.setdefault(school, []).append(row)
    out: dict[tuple[str, str], TeamReport] = {}
    for school, kickoff in games:
        if kickoff is None:
            continue
        day = kickoff.date().isoformat()
        seen: dict[str, Designation] = {}
        for row in listed.get(school, []):
            if not _near(row["date"], kickoff):
                continue
            seen.setdefault(name_key(row["player"]), Designation(
                conference=SOURCE, team=row["school"], player=row["player"],
                position=row["position"], jersey="", status=row["status"],
                report=STAGE, published="", game_date=day,
                reason=row.get("label") or row["reason"]))
        if seen:
            ordered = sorted(seen.values(), key=lambda d: (SEVERITY.index(d.status), d.position, d.player))
            out[(school, day)] = TeamReport(school, SOURCE, day, STAGE, "", tuple(ordered))
    return out, status

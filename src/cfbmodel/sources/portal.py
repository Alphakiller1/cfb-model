"""Who has left each school for the transfer portal.

Bowl season is the one part of the year when the availability reports this
model leans on do not exist. Conferences require a public availability report
for *conference* games; a bowl is by definition non-conference, so no report is
filed for any of them and `availability.report_for` returns None for every
bowl team. The model then rates a roster it cannot see: on 2026-12-22 it priced
33 bowl games and withheld nothing, while 39 quarterbacks from those same
schools had already entered the portal.

The portal is the part of that absence which is published as structured data.
CFBD's /player/portal carries every entry with the school left, the position
and the date, so a departure before kickoff is a fact, not an inference. It is
keyed by the *next* season: players leaving during the 2026 bowls appear under
year=2027.

What this is not: a roster. A player in the portal has left the program and
does not play its bowl, but the reverse does not hold - a player who is simply
sitting the game out to prepare for the NFL draft never enters the portal.
`bowl_absences` reads those. This source covers departures only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from . import cfbd


@dataclass(frozen=True)
class Departure:
    """One player who entered the portal, and when."""

    player: str
    position: str | None
    entered: str | None          # ISO date, as CFBD publishes it
    destination: str | None      # where he landed, when he already has

    @property
    def entered_date(self) -> datetime | None:
        if not self.entered:
            return None
        try:
            moment = datetime.fromisoformat(str(self.entered).replace("Z", "+00:00"))
        except ValueError:
            return None
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _name(row: dict) -> str:
    return " ".join(part for part in (row.get("firstName"), row.get("lastName")) if part).strip()


def departures(season: int) -> dict[str, tuple[Departure, ...]]:
    """{school left: departures, most recent first} for this season's portal.

    `season` is the season being played; CFBD files the window that opens
    during it under the following year.
    """
    path = f"/player/portal?year={season + 1}"
    try:
        # Never the permanent cache: the window is open, and a copy kept on
        # 2026-12-24 hid everyone who left after it.
        rows = cfbd.get(path, cacheable=False)
    except Exception:
        # Nobody un-enters the portal. An older copy misses the latest
        # departures but every name on it is right.
        held = cfbd._cache_path(path)
        try:
            rows = json.loads(held.read_text(encoding="utf-8"))
            taken = datetime.fromtimestamp(held.stat().st_mtime, timezone.utc)
        except (OSError, ValueError):
            return {}
        cfbd._record(path, "stale_snapshot", rows, fetched_at=cfbd._stamp(taken), stale=True)
    if not isinstance(rows, list):
        return {}
    out: dict[str, list[Departure]] = {}
    for row in rows:
        origin, player = row.get("origin"), _name(row)
        if not origin or not player:
            continue
        out.setdefault(str(origin), []).append(Departure(
            player=player,
            position=row.get("position"),
            entered=row.get("transferDate"),
            destination=row.get("destination") or None,
        ))
    return {school: tuple(sorted(items, key=lambda d: d.entered or "", reverse=True))
            for school, items in out.items()}


def before(entries: tuple[Departure, ...] | None, kickoff: datetime | None) -> tuple[Departure, ...]:
    """Only the departures that had happened by kickoff.

    A player who enters the portal after a game was played did not miss it, and
    a board rebuilt weeks later must not say he did.
    """
    if not entries:
        return ()
    if kickoff is None:
        return tuple(entries)
    kept = []
    for entry in entries:
        moment = entry.entered_date
        if moment is None or moment <= kickoff:
            kept.append(entry)
    return tuple(kept)


def gone(entries: tuple[Departure, ...] | None, player: str | None,
         kickoff: datetime | None = None) -> Departure | None:
    """The departure matching this player, if he has left by kickoff."""
    if not player:
        return None
    from .availability import name_key

    wanted = name_key(player)
    for entry in before(entries, kickoff):
        if name_key(entry.player) == wanted:
            return entry
    return None

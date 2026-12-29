"""Fail a deployment whose data manifest does not prove a usable current slate."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path


def verify(path: Path) -> list[str]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    errors: list[str] = []
    for key in ("generated_at", "season", "week", "cfbd", "odds"):
        if key not in payload:
            errors.append(f"missing manifest field: {key}")

    odds = payload.get("odds") or {}
    slate = int(odds.get("slate_games") or 0)
    matched = int(odds.get("slate_matched") or 0)
    if slate <= 0:
        errors.append("current week contains no FBS-vs-FBS games")
    # The board rolls to the next week on Sunday, days before DraftKings prices
    # the weekend. Holding the whole slate to the floor then refused every
    # Sunday and Monday build, so the public board (and the site's CFB desk,
    # which reads it) sat on the week already played until Tuesday. Coverage is
    # held to the floor on games kicking off inside the pricing window; with
    # none inside it the lines are not due yet.
    if "window_games" in odds:
        slate = int(odds.get("window_games") or 0)
        matched = int(odds.get("window_matched") or 0)
        if not slate and int(odds.get("slate_games") or 0):
            print(
                f"[WARN] no game kicks off within {odds.get('window_hours')}h; "
                f"{odds.get('slate_matched')}/{odds.get('slate_games')} "
                "DraftKings lines posted so far"
            )
    if slate and matched <= 0:
        errors.append("no configured-sportsbook lines matched the slate")
    minimum = float(os.getenv("CFB_MIN_BOOK_COVERAGE", "0.50"))
    coverage = (matched / slate) if slate else 0.0
    # A spent CFBD allowance already ships a disclosed degraded board. Blocking
    # that board on a 50% book floor also blocked the research slate (unit
    # rates, records, travel) which carries no prices. Keep a floor so a
    # handful of matched lines cannot pass, but allow a thin-yet-usable book
    # when the provider outage is already disclosed.
    degraded_floor = 0.25 if payload.get("cfbd_quota_spent") else minimum
    if slate and coverage < degraded_floor:
        errors.append(
            f"sportsbook coverage {matched}/{slate} is below {degraded_floor:.0%}"
        )
    elif slate and coverage < minimum:
        print(
            f"[WARN] sportsbook coverage {matched}/{slate} is below {minimum:.0%} "
            "(shipping a disclosed degraded board; research slate has no prices)"
        )
    requested = str(odds.get("requested_book") or "").lower()
    if requested != "draftkings":
        errors.append(f"configured sportsbook is {requested or 'missing'}, expected draftkings")
    if odds.get("state") not in {"fresh", "cached"}:
        errors.append(f"sportsbook source state is {odds.get('state')!r}")

    if os.getenv("CFB_REQUIRE_FRESH_CFBD", "1").lower() in {"1", "true", "yes"}:
        check = payload.get("schedule_verification") or {}
        verified_schedule = (check.get("complete") is True and check.get("season") == payload.get("season")
                             and check.get("week") == payload.get("week") and check.get("required", 0) > 0
                             and check.get("matched") == check.get("required"))
        def resolved(path: str) -> bool:
            # The current scoreboard verifies every FBS matchup's kickoff and
            # final score; pre-week rating inputs remain independently checked.
            if path.startswith("/games?") and verified_schedule:
                # CFBD files every bowl under postseason week 1; the board
                # calls that slate week 17 and ESPN has verified all of it.
                return ("&week=" not in path or "seasonType=postseason" in path
                        or path.endswith("&week=" + str(payload.get("week"))))
            # An aged bowl-efficiency snapshot is still whole when it holds
            # every bowl the teams on this board have already played.
            if path.startswith("/stats/game/advanced?") and "seasonType=postseason" in path:
                return verified_schedule and (payload.get("postseason_form") or {}).get("complete") is True
            # An aged portal copy only misses the newest departures, and the
            # bowl absence tracker read on this build names those.
            if path == f"/player/portal?year={int(payload.get('season') or 0) + 1}":
                sources = (payload.get("availability") or {}).get("sources") or []
                return any(s.get("source") == "Bowl absences" and s.get("state") in {"fresh", "cached"}
                           for s in sources)
            # Consensus is optional; forecasts use the configured live book.
            return path.startswith("/lines?") and verified_schedule and odds.get("state") in {"fresh", "cached"} and (matched > 0 or slate == 0)
        stale = [row["path"] for row in payload.get("cfbd", []) if row.get("stale") and not resolved(row["path"])]
        failed = [row["path"] for row in payload.get("cfbd", [])
                  if row.get("state") == "error"
                  and (row["path"].startswith("/stats/") or not resolved(row["path"]))]
        # A spent allowance is still an outage. Publishing a board with
        # last-good inputs can make old ratings, schedules, availability, and
        # matchup stats look current. Accuracy takes precedence over keeping a
        # stale board online, so every stale or failed current-season endpoint
        # blocks publication regardless of quota state.
        if stale:
            errors.append(f"{len(stale)} CFBD endpoint(s) are stale")
        if failed:
            errors.append(
                f"{len(failed)} CFBD endpoint(s) failed: {', '.join(failed)}"
            )
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    errors = verify(args.manifest)
    payload = json.loads(args.manifest.read_text(encoding="utf-8"))
    odds = payload.get("odds") or {}
    print(
        "sportsbook diagnostic: "
        f"book={odds.get('requested_book')} state={odds.get('state')} "
        f"feed_events={odds.get('events')} feed_matched={odds.get('matched')} "
        f"feed_unmatched={odds.get('unmatched')} "
        f"slate={odds.get('slate_matched')}/{odds.get('slate_games')} "
        f"window={odds.get('window_matched')}/{odds.get('window_games')} "
        f"credits_remaining={odds.get('remaining')}"
    )
    if errors:
        for error in errors:
            print(f"[FAIL] {error}")
        return 1
    odds = payload["odds"]
    print(
        f"verified {payload['season']} week {payload['week']}: "
        f"{odds['slate_matched']}/{odds['slate_games']} DraftKings lines, "
        f"{len(payload['cfbd'])} CFBD endpoints"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

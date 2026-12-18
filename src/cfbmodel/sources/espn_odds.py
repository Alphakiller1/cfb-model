"""DraftKings game lines as published on ESPN's public scoreboard.

The Odds API is the primary source, but its monthly quota can run dry mid-slate
(2 credits left on 2026-09-28), and a Sunday/Monday rebuild reuses last week's
cached feed; both failed the production build and froze the public board. ESPN's scoreboard carries the same DraftKings numbers -
spread, total and both moneylines - at no cost. The board stays single-book:
a quote is used only when ESPN names DraftKings as its provider, never
whichever book happens to be listed.
"""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timezone
from cfbmodel.season import POSTSEASON_WEEK, source_week

SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard"
MARKET_PROXY = "https://chase-analytics.com/api/market-lines?sport=cfb&dates="
TIMEOUT = 30


# ESPN's edge refuses some agents some of the time (the same plain
# "Mozilla/5.0" passed at one hour and 403'd the next), so try a short list
# and take the first that answers.
AGENTS = (None, "curl/8.5.0", "Mozilla/5.0", "python-requests/2.32")


def _get(url: str) -> dict:
    last: Exception | None = None
    for agent in AGENTS:
        headers = {"User-Agent": agent} if agent else {}
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # 403 from the edge, a timeout: try the next agent
            last = exc
    raise last if last else RuntimeError("ESPN scoreboard unavailable")


def _num(value, *, low: float, high: float) -> float | None:
    try:
        # Totals are quoted "o41.5" / "u41.5"; spreads "+2.5".
        number = float(str(value).strip().lstrip("ouOU").replace("+", ""))
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def _close(block: dict | None, side: str, key: str):
    side_block = (block or {}).get(side) or {}
    return ((side_block.get("close") or {}).get(key)
            if side_block.get("close") else (side_block.get("open") or {}).get(key))


def lines(requested: str = "draftkings", *, season: int | None = None,
          week: int | None = None, events: list[dict] | None = None) -> tuple[list[dict], str]:
    """Return raw per-event quotes for the current week and the fetch time.

    Each item: home/away display names, commence time, home spread, total,
    both moneylines, and ESPN's event id.
    """
    # FBS only (group 80); without it the scoreboard pages to a subset.
    base = f"{SCOREBOARD}?groups=80&limit=400"
    if season is not None and week is not None:
        period, provider_week = source_week(week)
        base += f"&dates={season}&seasontype={3 if period == 'postseason' else 2}&week={provider_week}"
    data = _get(base) if events is None else {"events": events}
    fetched = datetime.now(timezone.utc).isoformat(timespec="seconds")
    events = list(data.get("events") or [])
    # The scoreboard sits on the current week until it is over; the next
    # week's lines are already posted, so read both.
    source_period = (data.get("week") or {}).get("number")
    season_type = (3 if week is not None and week >= POSTSEASON_WEEK else
                   (data.get("season") or {}).get("type") or 2)
    if source_period and season_type != 3:
        try:
            nxt = _get(f"{SCOREBOARD}?groups=80&limit=400&week={int(source_period) + 1}"
                       f"&seasontype={season_type}" + (f"&dates={season}" if season else ""))
            seen = {e.get("id") for e in events}
            events += [e for e in nxt.get("events") or [] if e.get("id") not in seen]
        except Exception:
            pass
    out = _quotes(events, requested)
    if not out and season_type == 3:
        providers = sorted({str(o.get("provider", {}).get("name", ""))
                            for e in events for c in e.get("competitions", []) for o in c.get("odds", [])})
        print(f"ESPN postseason market diagnostics: {len(events)} events; providers={providers}")
        # ESPN's aggregate postseason response can omit odds while individual
        # dated scoreboards still carry the same named book. Retry by fixture
        # date, retaining provider identity and never substituting another book.
        from concurrent.futures import ThreadPoolExecutor
        from zoneinfo import ZoneInfo
        days = set()
        for event in events:
            comp = (event.get("competitions") or [{}])[0]
            if any(str(c.get("team", {}).get("id", "")).startswith("-")
                   for c in comp.get("competitors", [])):
                continue
            try:
                moment = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
                if moment > datetime.now(timezone.utc):
                    days.add(moment.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d"))
            except (KeyError, ValueError):
                continue
        def dated(day):
            try:
                return _get(f"{SCOREBOARD}?groups=80&limit=400&dates={day}").get("events") or []
            except Exception:
                return []
        with ThreadPoolExecutor(max_workers=4) as pool:
            batches = list(pool.map(dated, sorted(days)))
        unique = {str(event["id"]): event for batch in batches for event in batch if event.get("id")}
        out = _quotes(list(unique.values()), requested)
        if not out:
            providers = sorted({str(o.get("provider", {}).get("name", ""))
                                for e in unique.values() for c in e.get("competitions", []) for o in c.get("odds", [])})
            print(f"ESPN dated market diagnostics: {len(days)} dates; {len(unique)} events; providers={providers}")
            out = _proxy_quotes(sorted(days), events, requested)
    return out, fetched


def _proxy_quotes(days: list[str], events: list[dict], requested: str) -> list[dict]:
    """The site's independent ESPN proxy caches at most 60 seconds; never a model board."""
    expected = {str(e["id"]): e.get("date") for e in events if e.get("id")}
    out = {}
    for start in range(0, len(days), 8):
        try:
            rows = _get(MARKET_PROXY + ",".join(days[start:start + 8])).get("games") or []
        except Exception:
            continue
        for row in rows:
            ident = str(row.get("id", ""))
            line = row.get("lines") or {}
            if ident not in expected or str(line.get("provider", "")).strip().lower() != requested:
                continue
            try:
                kickoff = datetime.fromisoformat(row["kickoff_utc"].replace("Z", "+00:00"))
                scheduled = datetime.fromisoformat(expected[ident].replace("Z", "+00:00"))
                if kickoff != scheduled or kickoff <= datetime.now(timezone.utc):
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            spread = _num(line.get("home_current"), low=-80, high=80)
            total = _num(line.get("total_current"), low=10, high=120)
            home, away = row.get("home") or {}, row.get("away") or {}
            if (spread is None and total is None) or not home.get("name") or not away.get("name"):
                continue
            out[ident] = {"event_id": ident, "home_name": home["name"], "away_name": away["name"],
                          "commence_time": row["kickoff_utc"], "home_spread": spread, "total": total,
                          "home_moneyline": None, "away_moneyline": None,
                          "source": "ESPN scoreboard via Chase Analytics"}
    return list(out.values())


def _quotes(events: list[dict], requested: str) -> list[dict]:
    out = []
    for event in events:
        comp = (event.get("competitions") or [{}])[0]
        odds = [o for o in (comp.get("odds") or [])
                if str(((o.get("provider") or {}).get("name") or "")).strip().lower() == requested]
        if not odds:
            continue
        quote = odds[0]
        teams = {c.get("homeAway"): (c.get("team") or {}) for c in comp.get("competitors") or []}
        if "home" not in teams or "away" not in teams:
            continue
        total = _num(_close((quote.get("total") or {}), "over", "line")
                     or quote.get("overUnder"), low=10.0, high=120.0)
        home_spread = _num(_close(quote.get("pointSpread"), "home", "line"), low=-80.0, high=80.0)
        out.append({
            "event_id": str(event.get("id") or ""),
            "home_name": teams["home"].get("displayName") or "",
            "away_name": teams["away"].get("displayName") or "",
            "commence_time": event.get("date"),
            "home_spread": home_spread,
            "total": total,
            "home_moneyline": _num(_close(quote.get("moneyline"), "home", "odds"),
                                   low=-100000.0, high=100000.0),
            "away_moneyline": _num(_close(quote.get("moneyline"), "away", "odds"),
                                   low=-100000.0, high=100000.0),
        })
    return out

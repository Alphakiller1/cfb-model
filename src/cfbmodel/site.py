"""Static dashboard generator.

Emits one self-contained HTML file. CSS is inlined from `static/`; the only
external requests are Google Fonts and the CFBD logo CDN, both of which a GitHub
Pages host can reach.

Design contract: the vendored `chase_tokens.css` is the canonical Chase identity
and is never edited here -- deep navy #08090F, violet #9A6BFF/#7C4DFF, gold
#E8C24A for eyebrow labels only, DM Sans body / Roboto Condensed display /
Oswald wordmark, hairline borders with layered shadows rather than heavy
outlines. `board.css` holds only CFB-specific structure.

The page leads with the authority gate rather than the numbers, for the same
reason nfl-model does: the independent model has not cleared the ATS gate, and a
dashboard that opened with a big confident number would be lying about that.
"""

from __future__ import annotations

import gzip
import html
import json
import os
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cfbmodel import authority as auth_mod
from cfbmodel import forecast as fc
from cfbmodel import best_bets, export, ledger, matrix, ratings, sharp, teams, tiers, totals
from cfbmodel.season import POSTSEASON_WEEK, label as week_label

_STATIC = Path(__file__).resolve().parent / "static"

# Games kicking off within this many hours of a build are the ones the
# sportsbook coverage gate holds to its floor.
PRICING_WINDOW_HOURS = 72

_FONTS = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?'
    "family=DM+Sans:wght@400;500;700&"
    "family=Roboto+Condensed:wght@700;800&"
    "family=Oswald:wght@600;700&display=swap\" rel=\"stylesheet\">"
)

# The tokens file names these; declared here so the page never depends on a
# font stack it did not ask for.
_FONT_VARS = """:root{
--sans:'DM Sans',-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
--display:'Roboto Condensed','DM Sans',sans-serif;
--wordmark:'Oswald','Roboto Condensed',sans-serif;
}
.hero-title,.sec-title,.tile-v,.gn-v,.rt-rating,.side-name{font-stretch:125%}
"""

# Human labels for the matrix features, so a breakdown reads as football rather
# than as variable names.
_FEATURE_LABELS = {
    "off_successRate": "Offense · success rate",
    "off_explosiveness": "Offense · explosiveness",
    "off_ppa": "Offense · PPA per play",
    "off_stuffRate": "Offense · stuffed rate",
    "def_successRate": "Defense · success rate allowed",
    "def_explosiveness": "Defense · explosiveness allowed",
    "def_ppa": "Defense · PPA allowed",
    "def_stuffRate": "Defense · stuff rate",
}

_ORDER = ["off_successRate", "off_explosiveness", "off_ppa", "off_stuffRate",
          "def_successRate", "def_explosiveness", "def_ppa", "def_stuffRate"]


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def _css() -> str:
    v1 = _STATIC / "chase-tokens-v1.css"
    tokens = (v1.read_text(encoding="utf-8") + "\n") if v1.is_file() else ""
    tokens += (_STATIC / "chase_tokens.css").read_text(encoding="utf-8")
    board = (_STATIC / "board.css").read_text(encoding="utf-8")
    return tokens + "\n" + _FONT_VARS + "\n" + board


def _fmt(value: float | None, places: int = 1, sign: bool = True) -> str:
    if value is None:
        return "—"
    return f"{value:+.{places}f}" if sign else f"{value:.{places}f}"


# CFB kickoffs are quoted in Eastern time by every book and broadcaster, and a
# board that spans a Thursday-to-Monday slate has to agree with them: a 10:30pm
# ET Saturday game is 02:30 UTC *Sunday*, so labelling in UTC would file it
# under the wrong day. `tzdata` is not a dependency (this package has none), so
# a host without a zone database falls back to UTC rather than failing the build.
try:  # pragma: no cover - depends on host tz database
    from zoneinfo import ZoneInfo

    _EASTERN: ZoneInfo | None = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - Windows/slim images without tzdata
    _EASTERN = None


def _started(game: dict, now: datetime) -> bool:
    """Has this game kicked off? Unknown kickoff counts as not started."""
    moment = _parse_kickoff(game.get("startDate"))
    return moment is not None and moment <= now


def _parse_kickoff(raw: str | None) -> datetime | None:
    """CFBD `startDate` -> aware UTC datetime, or None when absent/unparseable."""
    if not raw:
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def _kickoff_label(moment: datetime | None) -> str | None:
    """`Sat Sep 5 · 7:30 PM ET` -- day included because a week spans five days."""
    if moment is None:
        return None
    # Tested on the SOURCE moment, not the local one: a date with no time parses
    # to midnight UTC, which converts to a perfectly plausible 8pm ET kickoff the
    # evening before. Checking after conversion would invent a time that the feed
    # never published, and file the game under the wrong day while doing it.
    time_known = not (moment.hour == 0 and moment.minute == 0)
    if _EASTERN is not None and time_known:
        local, suffix = moment.astimezone(_EASTERN), "ET"
    else:
        local, suffix = moment, "UTC"
    day = f"{local:%a} {local:%b} {local.day}"
    if not time_known:
        return f"{day} · time TBA"
    clock = f"{local:%I:%M %p}".lstrip("0")
    return f"{day} · {clock} {suffix}"


@dataclass(frozen=True)
class Row:
    forecast: fc.Forecast
    kickoff: str | None
    home_form: matrix.TeamForm | None
    away_form: matrix.TeamForm | None
    # Full CFBD `startDate` (UTC, ISO 8601). `kickoff` is the formatted label;
    # this is what the board sorts on, so ordering never depends on how the
    # label happens to be rendered.
    kickoff_utc: datetime | None = None
    # Per side ("home"/"away"): the conference availability report summary that
    # `player_props.build_slate` publishes. None = no report filed.
    availability: dict | None = None
    event_name: str | None = None

    @property
    def sort_key(self) -> tuple[int, float]:
        """Chronological, with unscheduled games last rather than first."""
        if self.kickoff_utc is None:
            return (1, 0.0)
        return (0, self.kickoff_utc.timestamp())


# ── fragments ────────────────────────────────────────────────────────────────
def _nav(season: int, week: int) -> str:
    return f"""<header class="chase-header"><div class="wrap"><nav class="chase-nav">
<div class="chase-logo"><span class="chase-wordmark">CHASE<em>ANALYTICS</em></span></div>
<div class="nav-links">
<a class="nav-link" href="#best-bets">Best Bets</a>
<a class="nav-link" href="#sharp">Sharp Money</a>
<a class="nav-link" href="#board">Board</a>
<a class="nav-link" href="props/">Player Props</a>
<a class="nav-link" href="results/">Graded Results</a>
<a class="nav-link" href="#ratings">Power Ratings</a>
<a class="nav-link" href="#conferences">Conferences</a>
<a class="nav-link" href="#method">Methodology</a>
</div>
<div class="chase-status"><span class="product-tag">CFB MODEL</span>
<span class="pill">{esc(season)} · {esc(week_label(week))}</span></div>
</nav></div></header>"""


def _authority_block(authority: auth_mod.Authority) -> str:
    met = "".join(
        f'<span class="gate gate-met">✓ {esc(g.replace("_", " "))}</span>'
        for g in auth_mod.SATISFIED_GATES
    )
    unmet = "".join(
        f'<span class="gate gate-unmet">○ {esc(g.replace("_", " "))}</span>'
        for g in authority.unmet_gates
    )
    return f"""<div class="authority">
<div class="authority-head">
<span class="authority-level">{esc(authority.level.value)}</span>
<span class="pill">may_bet = {"true" if authority.may_bet else "false"}</span>
<span class="pill">{len(authority.unmet_gates)} of {len(auth_mod.REQUIRED_GATES)} gates unmet</span>
</div>
<p class="authority-sub">{esc(authority.evidence)}</p>
<div class="authority-gates">{met}{unmet}</div>
</div>"""


def _tiles() -> str:
    data = [
        ("12.5423", "Independent model MAE", "1,548 games · weeks 1–6 · 2021–2025"),
        ("11.8741", "Market MAE", "same games · market remains better"),
        ("52.42%", "ATS disagreements", "95% CI [49.91, 54.92] · still unproven"),
        ("62.5%", "Underdog-side share", "69.2% before transition calibration"),
    ]
    return '<div class="tiles">' + "".join(
        f'<div class="tile"><span class="tile-v">{esc(v)}</span>'
        f'<span class="tile-l">{esc(label)}</span><span class="tile-n">{esc(note)}</span></div>'
        for v, label, note in data
    ) + "</div>"


def _age_label(seconds: int | None) -> str:
    if seconds is None:
        return "unknown age"
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _health_block(health: dict | None, record: dict | None) -> str:
    if not health:
        return ""
    odds = health.get("odds") or {}
    state = health.get("state", "unknown")
    state_label = "All production checks passed" if state == "fresh" else "Data degraded"
    state_class = "ops-ok" if state == "fresh" else "ops-warn"
    matched, slate = odds.get("window_matched", odds.get("slate_matched", 0)), odds.get("window_games", odds.get("slate_games", 0))
    book = str(odds.get("requested_book") or "sportsbook").replace("draftkings", "DraftKings")
    remaining = odds.get("remaining")
    remaining_label = "—" if remaining is None else remaining
    graded = (record or {}).get("games_graded", 0)
    model_mae = (record or {}).get("model_mae")
    forecast_mae = (record or {}).get("forecast_mae")
    record_value = f"{graded} games" if graded else "collecting"
    if forecast_mae is not None:
        record_note = f"forecast MAE {forecast_mae:.2f}"
        if model_mae is not None:
            record_note += f" · independent {model_mae:.2f}"
    elif model_mae is not None:
        record_note = f"independent MAE {model_mae:.2f}"
    else:
        record_note = "latest pre-kickoff snapshots"
    issues = health.get("issues") or []
    issue_html = "" if not issues else (
        '<div class="ops-issues">' + "".join(f"<span>{esc(issue)}</span>" for issue in issues)
        + "</div>"
    )
    return f"""<section class="ops {state_class}" aria-label="Production data health">
<div class="ops-head"><span class="ops-dot"></span><b>{esc(state_label)}</b>
<span>verified {esc(health.get('generated_at', ''))}</span></div>
<div class="ops-grid">
<div><span class="ops-k">CFBD inputs</span><strong>{esc(health.get('cfbd_state', 'unknown'))}</strong>
<small>{esc(health.get('cfbd_endpoint_count', 0))} endpoints · {('completed games before build time' if health.get('feature_cutoff', {}).get('before_utc') else 'features before week ' + esc(health.get('week', '—')))}</small></div>
<div><span class="ops-k">{esc(book)} lines</span><strong>{matched}/{slate} matched</strong>
<small>{esc(odds.get('state', 'not run'))} · {esc(remaining_label)} credits remain</small></div>
<div><span class="ops-k">Model lineage</span><strong>{esc(matrix.LINEAGE_VERSION)}</strong>
<small>{'transition blend' if health.get('week', 1) < fc.FIRST_VALIDATED_WEEK else 'full efficiency regime'}</small></div>
<div><span class="ops-k">2026 shadow record</span><strong>{esc(record_value)}</strong>
<small>{esc(record_note)}</small></div>
</div>{issue_html}</section>"""


def _side(season: int, school: str, home: bool, score: float | None = None) -> str:
    team = teams.get(season, school)
    logo = (f'<img class="side-logo" src="{esc(team.logo)}" alt="" loading="lazy">'
            if team.logo else '<span class="side-logo"></span>')
    accent = (f'<span class="side-accent" style="background:{esc(team.color)}"></span>'
              if team.color else "")
    conf = f'<div class="side-conf">{esc(team.conference)}</div>' if team.conference else ""
    ident = f'<div class="side-id"><div class="side-name">{esc(school)}</div>{conf}</div>'
    pts = f'<div class="side-score">{score:.0f}</div>' if score is not None else ""
    # A true reflection: away reads accent|logo|name|score, home reads score|name|logo|accent,
    # so the halves mirror around the centre column and the two projected scores sit either
    # side of it like a scoreboard. The earlier row-reverse pushed the accent to the inside
    # edge on the home side, which broke the reflection.
    body = f'{pts}{ident}{logo}{accent}' if home else f'{accent}{logo}{ident}{pts}'
    return f'<div class="side{" side--home" if home else ""}">{body}</div>'


def _bd_row(label: str, away, home, points, *, kind: str = "") -> str:
    """One symmetric breakdown row: same quantity for both teams, then its effect.

    `away`/`home` are the raw inputs so the two columns are directly comparable;
    `points` is what the pair is worth to the home margin. Passing None leaves a
    cell blank rather than printing a zero that looks measured.
    """
    def cell(v):
        if v is None:
            return ""
        return f"{v:,.2f}" if abs(v) >= 100 else f"{v:.3f}" if abs(v) < 1 else f"{v:.2f}"

    if points is None:
        pts, cls = "", ""
    else:
        pts = f"{points:+.2f}"
        cls = "bd-c--pos" if points > 0 else ("bd-c--neg" if points < 0 else "")
    return (f'<div class="bd-row {kind}"><span class="bd-k">{esc(label)}</span>'
            f'<span class="bd-a">{cell(away)}</span><span class="bd-h">{cell(home)}</span>'
            f'<span class="bd-c {cls}">{pts}</span></div>')


def _bd_section(title: str) -> str:
    return f'<div class="bd-sec">{esc(title)}</div>'


def _bd_shell(row: Row, season: int, body: str, footnote: str) -> str:
    f = row.forecast
    return f"""<details class="bd"><summary>Breakdown · how the model got there</summary>
<div class="bd-body">
<div class="bd-head-row"><span>Factor</span><span>{esc(teams.get(season, f.away).short)}</span>
<span>{esc(teams.get(season, f.home).short)}</span><span>Pts</span></div>
{body}
<p class="foot-note" style="margin-top:10px">{footnote}</p>
</div></details>"""


def _projection_rows(row: Row, season: int) -> str:
    """Closing section shared by both regimes: margin, total, and the scoreline."""
    f = row.forecast
    out = [_bd_section("Projection")]
    if f.tier_adjustment:
        out.append(_bd_row("P4 vs G5 adjustment", None, None, f.tier_adjustment))
    if f.model_margin is not None:
        out.append(_bd_row("Model margin", None, None, f.model_margin, kind="bd-row--total"))
    if (f.raw_model_margin is not None and f.model_margin is not None
            and f.raw_model_margin != f.model_margin):
        raw_label = ("Pre-calibration transition estimate"
                     if f.model_regime == "transition_blend" else "Raw preseason prior")
        out.append(_bd_row(raw_label, None, None,
                           f.raw_model_margin, kind="bd-row--total"))
    if f.independent_total is not None:
        out.append(
            f'<div class="bd-row"><span class="bd-k">Independent model total</span>'
            f'<span class="bd-a"></span><span class="bd-h"></span>'
            f'<span class="bd-c">{f.independent_total:.1f}</span></div>')
    if f.market_total is not None:
        out.append(
            f'<div class="bd-row"><span class="bd-k">Market total (consensus)</span>'
            f'<span class="bd-a"></span><span class="bd-h"></span>'
            f'<span class="bd-c">{f.market_total:.1f}</span></div>')
    # The two team columns hold per-team values, so a book spread and total must
    # not sit in them -- they are game-level numbers and belong in the Pts column,
    # one row each, the same way the consensus total is shown.
    book = f" · {f.book_name}" if f.book_name else ""
    if f.book_margin is not None:
        out.append(
            f'<div class="bd-row"><span class="bd-k">Live book spread{esc(book)}</span>'
            f'<span class="bd-a"></span><span class="bd-h"></span>'
            f'<span class="bd-c">{f.book_margin:+.1f}</span></div>')
    if f.book_total is not None:
        out.append(
            f'<div class="bd-row"><span class="bd-k">Live book total{esc(book)}</span>'
            f'<span class="bd-a"></span><span class="bd-h"></span>'
            f'<span class="bd-c">{f.book_total:.1f}</span></div>')
    if f.projected_total is not None:
        if f.total_model_weight >= 1.0:
            blend = " (model)"
        elif f.total_model_weight > 0.0:
            blend = f" ({f.total_model_weight:.0%} independent)"
        else:
            blend = " (market)"
        out.append(
            f'<div class="bd-row bd-row--total"><span class="bd-k">Model total{esc(blend)}</span>'
            f'<span class="bd-a"></span><span class="bd-h"></span>'
            f'<span class="bd-c">{f.projected_total:.1f}</span></div>')
    if f.projected_home_score is not None:
        out.append(
            f'<div class="bd-row bd-row--total"><span class="bd-k">Model score</span>'
            f'<span class="bd-a">{f.projected_away_score:.0f}</span>'
            f'<span class="bd-h">{f.projected_home_score:.0f}</span>'
            f'<span class="bd-c"></span></div>')
    return "".join(out)


def _ratings_breakdown(row: Row, season: int, rating_table: dict[str, float],
                       comps: dict | None) -> str:
    """Breakdown for the ratings-only regime (weeks 1-4, or a team without form).

    There is no efficiency form to decompose, so this decomposes the thing that
    *did* produce the number: the preseason rating itself, term by term, for both
    teams side by side. The earlier version listed "home power rating" and "away
    power rating" as separate one-sided rows, which was neither symmetric nor
    informative about where those ratings came from.
    """
    f = row.forecast
    home_r = rating_table.get(f.home)
    away_r = rating_table.get(f.away)
    if home_r is None or away_r is None:
        return ""

    parts: list[str] = []
    hc = (comps or {}).get(f.home)
    ac = (comps or {}).get(f.away)
    unavailable: list[str] = []
    if hc and ac:
        # The model intercept is identical for both teams and cancels out of the
        # margin, so it is not shown -- a permanent "+0.00" row is noise.
        parts.append(_bd_section("Preseason rating inputs"))
        derived = getattr(hc, "talent_source", "published") == "reconstructed"
        away_rows = {label: (raw, points) for label, raw, points in ac.rows()}
        home_rows = {label: (raw, points) for label, raw, points in hc.rows()}
        base_order = [label for label, _, _ in ac.rows()[:5]]
        labels = base_order + sorted((set(away_rows) | set(home_rows)) - set(base_order))
        for label in labels:
            a_raw, a_pts = away_rows.get(label, (None, 0.0))
            h_raw, h_pts = home_rows.get(label, (None, 0.0))
            # A term whose input is identically zero for BOTH teams is not a
            # measurement of parity -- it is a feed that has not published yet.
            if label in base_order and a_raw == 0.0 and h_raw == 0.0:
                unavailable.append(label)
                parts.append(_bd_row(f"{label} (not published yet)", None, None, None))
                continue
            shown = label
            if derived and label == "Recruiting talent":
                shown = "Recruiting talent (reconstructed)"
            parts.append(_bd_row(shown, a_raw, h_raw, h_pts - a_pts))

    parts.append(_bd_section("Power rating"))
    parts.append(_bd_row("Rating", away_r, home_r, home_r - away_r, kind="bd-row--total"))

    parts.append(_bd_section("Game context"))
    home_field = 0.0 if f.neutral else f.home_field_points
    parts.append(_bd_row("Home field" if not f.neutral else "Neutral site",
                         None, None, home_field))
    parts.append(_bd_row("Calibration", None, None, fc.RATING_BIAS_CORRECTION))
    parts.append(_projection_rows(row, season))

    note = ("No opponent-adjusted form exists yet this season, so the rating above is the "
            "preseason projection and the <b>Pts</b> column is each input&rsquo;s effect on "
            "the home margin.")
    if unavailable:
        note += (" " + esc(", ".join(unavailable)) +
                 " has not been published for this season, so it contributes nothing —"
                 " that is a missing feed, not a measured tie.")
    if hc and getattr(hc, "talent_source", "published") == "reconstructed":
        note += (" CFBD has not published a talent composite for this season, so it is "
                 "rebuilt from the last four recruiting classes — correlation 0.935 with "
                 "the published figure, validated leave-one-year-out.")
    return _bd_shell(row, season, "".join(parts), note)


def _breakdown(row: Row, season: int, rating_table: dict[str, float],
               comps: dict | None = None) -> str:
    """Full-regime breakdown: every opponent-adjusted feature, then the roll-up."""
    f = row.forecast
    if not (row.home_form and row.away_form and row.home_form.complete()
            and row.away_form.complete()):
        return _ratings_breakdown(row, season, rating_table, comps)

    c = matrix.COEFFICIENTS
    parts: list[str] = []
    for group, keys in (("Offense", _ORDER[:4]), ("Defense", _ORDER[4:])):
        parts.append(_bd_section(group))
        for key in keys:
            hv = getattr(row.home_form, key)
            av = getattr(row.away_form, key)
            parts.append(_bd_row(_FEATURE_LABELS[key], av, hv, c[key] * (hv - av)))
    efficiency = matrix.margin_points(row.home_form, row.away_form) or 0.0
    parts.append(_bd_row("Efficiency edge", None, None, efficiency, kind="bd-row--total"))

    parts.append(_bd_section("Power rating & context"))
    home_r = rating_table.get(f.home)
    away_r = rating_table.get(f.away)
    if home_r is not None and away_r is not None:
        gap = home_r - away_r
        home_field = 0.0 if f.neutral else f.home_field_points
        # Rating and home field are INPUTS to the contribution below, not separate
        # addends -- the coefficient is applied to their sum. Giving them their own
        # Pts values made the column stop reconciling with the model margin.
        parts.append(_bd_row("Rating", away_r, home_r, None))
        parts.append(_bd_row("Home field" if not f.neutral else "Neutral site (no home field)",
                             None, home_field if not f.neutral else None, None))
        # The rating term is down-weighted because opponent-adjusted efficiency
        # now carries much of what the ratings alone used to.
        parts.append(_bd_row(f"Rating + home field, x{c['rating_margin']:.2f}",
                             None, None, c["rating_margin"] * (gap + home_field)))
    parts.append(_bd_row("Intercept", None, None, c["intercept"]))
    if 0.0 < f.efficiency_reliability < 1.0:
        parts.append(_bd_section("Early-season reliability blend"))
        parts.append(_bd_row("Preseason-prior margin", None, None, f.preseason_margin))
        parts.append(_bd_row("Full efficiency margin", None, None, f.efficiency_margin))
        parts.append(_bd_row(
            f"Observed-form reliability ({f.efficiency_reliability:.0%})",
            None, None, f.raw_model_margin, kind="bd-row--total"
        ))
        if f.model_margin != f.raw_model_margin:
            parts.append(_bd_row("Outcome-scale calibration", None, None,
                                 f.model_margin, kind="bd-row--total"))
    parts.append(_projection_rows(row, season))

    note = ("Values are opponent-adjusted, so they are comparable across schedules. "
            "<b>Pts</b> is each factor&rsquo;s effect on the home margin: positive favours "
            f"{esc(f.home)}. Allowed statistics are inverted, so a lower number is a "
            "better defence.")
    if 0.0 < f.efficiency_reliability < 1.0:
        note += (f" Early-season form is weighted {f.efficiency_reliability:.0%}; the balance "
                 "stays on the preseason prior until the sample matures.")
    return _bd_shell(row, season, "".join(parts), note)


_FAMILY_LABEL = {"spread": "Spreads", "total": "Totals", "prop": "Player props"}


def _record_line(record: dict) -> str:
    bits = []
    for family in ("spread", "total", "prop"):
        r = record.get(family)
        if not r:
            continue
        graded = r["win"] + r["loss"] + r["push"]
        if not graded:
            bits.append(f"{_FAMILY_LABEL[family]}: no graded picks yet")
            continue
        units = r.get("units", 0.0)
        clv = f", mean CLV {r['mean_clv']:+.2f}" if r.get("mean_clv") is not None else ""
        bits.append(f"{_FAMILY_LABEL[family]} {r['win']}-{r['loss']}-{r['push']} "
                    f"({units:+.1f}u{clv})")
    return " · ".join(bits) if bits else "No best bets graded yet this season."


GATE_MIN_PICKS = 200
BREAKEVEN = 0.5238


def _gate_line(record: dict) -> str:
    """Progress toward the evidence bar for calling these picks an edge: enough
    graded spread/total picks, and a win-rate interval wholly above breakeven."""
    wins = sum((record.get(f) or {}).get("win", 0) for f in ("spread", "total"))
    losses = sum((record.get(f) or {}).get("loss", 0) for f in ("spread", "total"))
    n = wins + losses
    if not n:
        return (f"Evidence bar: {GATE_MIN_PICKS} graded spread/total picks with a 95% win-rate "
                f"interval above {BREAKEVEN:.1%}. None graded yet.")
    rate = wins / n
    z = 1.96
    lower = ((rate + z * z / (2 * n) - z * ((rate * (1 - rate) + z * z / (4 * n)) / n) ** 0.5)
             / (1 + z * z / n))
    met = n >= GATE_MIN_PICKS and lower > BREAKEVEN
    return (f"Evidence bar: {n} of {GATE_MIN_PICKS} graded picks, win rate {rate:.1%} "
            f"(95% lower bound {lower:.1%} vs {BREAKEVEN:.1%} breakeven) - "
            + ("met." if met else "not met; these stay research picks."))


def _best_bets_section(picks: list, record: dict, week: int) -> str:
    """The week's best bets, each with the angle that produced it, and their record."""
    cards = []
    for family in ("spread", "total", "prop"):
        group = [p for p in picks if p.family == family]
        if not group:
            continue
        items = []
        for pick in group:
            matchup = f"{pick.away} @ {pick.home}"
            price = f"{pick.price:+d}" if pick.price else ""
            edge = (f"{pick.edge:.1f} pts" if family != "prop" else f"+{pick.edge:.0%} vs book")
            tags = "".join(f'<span class="bb-tag">{esc(t)}</span>' for t in pick.tags)
            items.append(f"""<article class="bb">
<div class="bb-head"><span class="bb-pick">{esc(pick.selection)}</span>
<span class="bb-price">{esc(price)}</span></div>
<div class="bb-meta">{esc(matchup)} · model {pick.model_number:g} vs book {pick.book_number:g}
 · edge {esc(edge)} · est. {pick.probability:.0%} to hit{tags}</div>
<p class="bb-angle"><b>The angle:</b> {esc(pick.angle)}</p>
</article>""")
        cards.append(f'<h3 class="bb-family">{_FAMILY_LABEL[family]}</h3>'
                     f'<div class="bb-list">{"".join(items)}</div>')
    body = "".join(cards) or (
        '<p class="dim">No game clears the minimum disagreement this week, and no prop lines '
        'are posted yet for the priced games (props are pulled about a day before kickoff).</p>')
    return f"""<section id="best-bets">
<div class="sec-eyebrow">00 · Picks</div>
<h2 class="sec-title">{esc(week_label(week))} Best Bets</h2>
<p class="sec-blurb">The board&rsquo;s strongest disagreements with DraftKings, each with the
angle behind it. Each pick is graded at the line it was first published at.
Hit estimates give the model only the weight it earned against
the market in held-out seasons, so they sit close to 50%. Every pick is logged
before kickoff and graded.
<b>Season record:</b> {esc(_record_line(record))}. {esc(_gate_line(record))} Research picks, not advice: authority
is RESEARCH_ONLY until the record earns otherwise.</p>
{body}
</section>"""


def _sharp_section(spots: list, record: dict, week: int) -> str:
    """Where the money is concentrated against the tickets, and how the line moved."""
    bits = []
    for family, label in (("spread", "Spreads"), ("total", "Totals")):
        r = record.get(family)
        if r and (r["win"] + r["loss"] + r["push"]):
            clv = (f", mean CLV {r['mean_clv']:+.2f}" if r.get("mean_clv") is not None else "")
            bits.append(f"{label} {r['win']}-{r['loss']}-{r['push']} ({r['units']:+.1f}u{clv})")
    line = " · ".join(bits) if bits else "no sharp spots graded yet this season"
    rows = []
    for spot in spots:
        move = (f"{spot.open_line:+g} &rarr; {spot.line:+g}" if spot.family == "spread"
                and spot.open_line is not None else
                f"{spot.open_line:g} &rarr; {spot.line:g}" if spot.open_line is not None
                else "&ndash;")
        tags = []
        if spot.reverse:
            tags.append('<span class="bb-tag">reverse line move</span>')
        if spot.model_agrees is not None:
            verdict = "agrees" if spot.model_agrees else "disagrees"
            tags.append(f'<span class="bb-tag">model {verdict}</span>')
        rows.append(f"""<article class="bb"><div class="bb-head">
<span class="bb-pick">{esc(spot.selection)}</span>
<span class="bb-price">concentration {spot.concentration:.0f}</span></div>
<div class="bb-meta">{esc(spot.away)} @ {esc(spot.home)} · {spot.handle_pct:.0f}% of money /
 {spot.bets_pct:.0f}% of bets · line {move}{"".join(tags)}</div>
<p class="bb-angle">{esc(spot.note)}</p></article>""")
    body = "".join(rows) or ('<p class="dim">No game has money running 10+ points ahead of '
                             'its ticket share yet.</p>')
    return f"""<section id="sharp">
<div class="sec-eyebrow">00b · Market</div>
<h2 class="sec-title">{esc(week_label(week))} Sharp Money &amp; Line Moves</h2>
<p class="sec-blurb">DraftKings&rsquo; public splits: where the share of money runs well ahead
of the share of bets (fewer, larger wagers), ranked with how far the line has moved toward
that side since it was first logged. <b>Season record of these spots:</b> {esc(line)}.
Market observations, not model picks.</p>
<div class="bb-list">{body}</div>
</section>"""


# Severe-first, so the card names the players who matter before the probables.
_AVAIL_LABEL = {
    "out": "Out", "out_first_half": "Out 1H", "doubtful": "Doubtful",
    "questionable": "Questionable", "game_time_decision": "GTD", "probable": "Probable",
}
_AVAIL_SHOWN = 4


def _availability(row: Row) -> str:
    """One line per side from the conference availability report.

    A side with no report says so: an unlisted team is unknown, not healthy.
    """
    sides = row.availability or {}
    f = row.forecast
    if not any(sides.get(side) and sides[side].get("report") for side in ("away", "home")):
        return ""
    lines = []
    for side, school in (("away", f.away), ("home", f.home)):
        info = sides.get(side) or {}
        report = info.get("report")
        if not report:
            lines.append(f'<div class="avail-row"><b>{esc(school)}</b> · no availability report</div>')
            continue
        listed = report.get("designations") or []
        qb, qb_status = info.get("starting_qb"), info.get("starting_qb_status")
        qb_html = ""
        if qb and qb_status:
            cls = ("avail-qb--out" if qb_status in fc.QB_UNAVAILABLE else "avail-qb--q")
            qb_html = (f' · <span class="{cls}">QB {esc(qb)}: '
                       f'{esc(_AVAIL_LABEL.get(qb_status, qb_status))}</span>')
        named = [d for d in listed if d.get("status") != "probable"]
        shown = ", ".join(
            f"{esc(' '.join(filter(None, (d.get('position'), d.get('player')))))} "
            f"({esc(_AVAIL_LABEL.get(d.get('status'), d.get('status') or ''))})"
            for d in named[:_AVAIL_SHOWN]
        )
        more = len(named) - _AVAIL_SHOWN
        detail = (shown + (f" +{more} more" if more > 0 else "")) if named else "nobody listed out"
        stage = esc(report.get("report") or "report")
        lines.append(f'<div class="avail-row"><b>{esc(school)}</b> · {stage}{qb_html} · {detail}</div>')
    return f'<div class="avail">{"".join(lines)}</div>'


def _game_card(row: Row, season: int, rating_table: dict[str, float],
               comps: dict | None = None) -> str:
    f = row.forecast
    # An edge is coloured; a withheld gap is not. Colouring the preseason
    # difference green/red made an information gap look like a directional call.
    edge_label = "Edge" if f.edge_points is not None else "Gap"
    edge_value = f.edge_points if f.edge_points is not None else f.market_gap
    edge_cls = ""
    if f.edge_points is not None:
        edge_cls = "gn-v--edge-pos" if f.edge_points > 0 else "gn-v--edge-neg"
    elif f.market_gap is not None:
        edge_cls = "gn-v--gap"
    badge = {
        "BET": "badge-bet", "MONITOR": "badge-monitor",
        "REVIEW": "badge-review", "AVOID": "badge-avoid",
    }.get(f.action.value, "badge-avoid")
    total_star = ""
    if f.book_total is not None:
        total_sub = (f"{f.total_model_weight:.0%} model signal"
                     if f.total_model_weight else "DraftKings")
    elif f.market_total is not None:
        total_sub = f"consensus {f.market_total:.1f}"
    elif f.total_basis == "preseason_scoring_prior":
        total_sub = "preseason prior"
    else:
        total_sub = ""
    gap_sub = ('<span class="gn-sub">not an edge</span>'
               if f.edge_points is None and f.market_gap is not None else "")
    note = "model only — no market price" if not f.has_price else (
        "independent model vs the live book")
    if f.edge_withheld_reason:
        note = f.edge_withheld_reason
    elif not f.used_efficiency:
        note = "preseason prior — no observed form yet"
    # Last, because it outranks the others: a programme in its first FBS season
    # has no prior FBS rating to carry, and the pooled __FCS__ bucket is not a
    # substitute (it is the average of hundreds of programmes). The model
    # abstains rather than inventing a number, and the card says so.
    if f.model_margin is None:
        note = "no FBS rating yet — first season at this level"
    when = f'<div class="game-when">{esc(row.kickoff)}</div>' if row.kickoff else ""
    if row.event_name:
        when = f'<div class="game-when">{esc(row.event_name)}</div>' + when
    # On a neutral field neither team is hosting, so the card must not say "AT".
    # CFBD still designates a nominal home side (it is what the market quotes
    # against), and the board keeps that side on the right for consistency --
    # but "VS" plus an explicit tag is the honest label, and it matches the
    # breakdown, which zeroes the 4.53-point home-field term for these games.
    joiner = "VS" if f.neutral else "AT"
    neutral = ('<div class="game-when game-neutral">neutral site · no home field</div>'
               if f.neutral else "")
    home_short = teams.get(season, f.home).short
    if f.book_name:
        spread = _fmt(-f.book_margin) if f.book_margin is not None else "—"
        book_total = _fmt(f.book_total, sign=False) if f.book_total is not None else "—"
        updated = f"updated {esc(f.book_last_update)}" if f.book_last_update else "update time unavailable"
        quote = f"""<div class="quote">
<div class="quote-source"><span class="live-dot"></span><b>{esc(f.book_name)}</b><small>{updated}</small></div>
<div class="quote-val"><span>{esc(home_short)} spread</span><strong>{spread}</strong></div>
<div class="quote-val"><span>Game total</span><strong>{book_total}</strong></div>
</div>"""
    else:
        quote = """<div class="quote quote--missing"><div class="quote-source">
<b>Live sportsbook line unavailable</b><small>This game was not matched to the configured book.</small>
</div></div>"""
    return f"""<article class="game">
<div class="game-top">
{_side(season, f.away, home=False, score=f.projected_away_score)}
<div class="game-mid"><span class="game-at">{joiner}</span>{when}{neutral}</div>
{_side(season, f.home, home=True, score=f.projected_home_score)}
</div>
{quote}
<div class="game-nums">
<div class="gn"><span class="gn-l">Independent</span>
<span class="gn-v{"" if f.model_margin is not None else " gn-v--na"}">{_fmt(f.model_margin)}</span></div>
<div class="gn"><span class="gn-l">Forecast</span>
<span class="gn-v{"" if f.margin is not None else " gn-v--na"}">{_fmt(f.margin)}</span>
<span class="gn-sub">{esc(f.forecast_source.replace('_', ' '))}</span></div>
<div class="gn"><span class="gn-l">Total</span>
<span class="gn-v{"" if f.projected_total is not None else " gn-v--na"}">{_fmt(f.projected_total, sign=False)}{total_star}</span>
<span class="gn-sub">{total_sub}</span></div>
<div class="gn"><span class="gn-l">{edge_label}</span>
<span class="gn-v {edge_cls}">{_fmt(edge_value)}</span>{gap_sub}</div>
</div>
{_availability(row)}
{_breakdown(row, season, rating_table, comps)}
<div class="game-foot"><span class="badge {badge}">{esc(f.action.value)}</span>
<span class="foot-note">{esc(note)}</span></div>
</article>"""


def _conference_members(name, rating_table, conference_of) -> str:
    """Ranked members of one conference, as a collapsed list.

    The within-league ordering is the well-identified half of a conference
    rating -- teams inside a conference play each other, so the solve has plenty
    of edges connecting them. It is offered here next to the aggregate for that
    reason, while the cross-league comparison carries the `x-conf` caveat.
    """
    members = sorted(
        ((team, rating_table[team]) for team, conf in conference_of.items()
         if conf == name and team in rating_table and team != ratings.FCS),
        key=lambda pair: -pair[1],
    )
    if not members:
        return ""
    body = "".join(
        f'<li><span class="cm-rank">{place}</span>'
        f'<span class="cm-team">{esc(team)}</span>'
        f'<span class="cm-val {"rt-pos" if value > 0 else "rt-neg"}">{value:+.2f}</span></li>'
        for place, (team, value) in enumerate(members, start=1)
    )
    return (f'<details class="cm"><summary>{esc(name)} — {len(members)} teams</summary>'
            f'<ol class="cm-list">{body}</ol></details>')


def _conference_table(rows, rating_table=None, conference_of=None) -> str:
    """Conference ratings. `depth` and `x-conf` are shown because a bare mean
    invites a cross-league comparison the sparse schedule cannot support."""
    if not rows:
        return '<p class="sec-blurb">No conference had enough rated members.</p>'
    body = "".join(
        f'<tr><td class="rt-rank">{index}</td>'
        f'<td class="cf-name">{esc(row.name)}</td>'
        f'<td class="dim">{row.teams}</td>'
        f'<td class="r"><span class="rt-rating '
        f'{"rt-pos" if row.mean > 0 else "rt-neg"}">{row.mean:+.2f}</span></td>'
        f'<td class="r dim">{row.median:+.2f}</td>'
        f'<td class="r dim">{row.top_mean:+.2f}</td>'
        f'<td class="r"><span class="{"cf-deep" if row.depth > 0 else "cf-top"}">'
        f'{row.depth:+.2f}</span></td>'
        f'<td class="r dim">{row.cross_games}</td>'
        f'<td class="dim">{esc(row.best[0])} ({row.best[1]:+.1f})</td></tr>'
        for index, row in enumerate(rows, start=1)
    )
    table = (
        '<table class="rt cf"><thead><tr><th></th><th>Conference</th><th>Teams</th>'
        '<th class="r">Mean</th><th class="r">Median</th><th class="r">Top 4</th>'
        '<th class="r">Depth</th><th class="r">x-conf</th><th>Best</th>'
        f'</tr></thead><tbody>{body}</tbody></table>'
    )
    table = '<div class="rt-wrap" tabindex="0" role="region" aria-label="Conference ratings">' + table + '</div>'
    if not (rating_table and conference_of):
        return table
    members = "".join(
        _conference_members(row.name, rating_table, conference_of) for row in rows
    )
    return table + f'<div class="cm-wrap">{members}</div>' if members else table


def _ratings_table(season: int, table: dict[str, float], limit: int = 40) -> str:
    ranked = sorted(((v, k) for k, v in table.items() if k != ratings.FCS), reverse=True)[:limit]
    if not ranked:
        return '<p class="dim">No ratings available.</p>'
    span = max(abs(v) for v, _ in ranked) or 1.0
    rows = []
    for i, (value, school) in enumerate(ranked, 1):
        team = teams.get(season, school)
        logo = (f'<img class="rt-logo" src="{esc(team.logo)}" alt="" loading="lazy">'
                if team.logo else '<span class="rt-logo"></span>')
        cls = "rt-pos" if value > 0 else "rt-neg"
        width = min(100.0, abs(value) / span * 100.0)
        side = "left:50%" if value > 0 else "right:50%"
        rows.append(
            f'<tr><td class="rt-rank">{i}</td>'
            f'<td><div class="rt-team">{logo}<span>{esc(school)}</span></div></td>'
            f'<td class="dim">{esc(team.conference or "—")}</td>'
            f'<td class="r"><span class="rt-rating {cls}">{value:+.2f}</span></td>'
            f'<td><div class="rt-bar"><i style="{side};width:{width/2:.1f}%"></i></div></td></tr>')
    return f"""<div class="rt-wrap"><table class="rt">
<thead><tr><th>#</th><th>Team</th><th>Conference</th><th class="r">Rating</th><th>vs average</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>"""


def _methodology() -> str:
    off = "".join(f"<tr><td>{esc(k.replace('_', ' '))}</td><td>{v:.4f}</td></tr>"
                  for k, v in matrix.OFFENSE_WEIGHTS.items())
    dfn = "".join(f"<tr><td>{esc(k.replace('_', ' '))}</td><td>{v:.4f}</td></tr>"
                  for k, v in matrix.DEFENSE_WEIGHTS.items())
    return f"""<div class="mth">
<div class="mth-card"><div class="mth-h">Power ratings</div>
<p>Opponent-adjusted scoring margin, solved iteratively. Home field is removed
before rating, so a soft home schedule earns nothing. The 4.53-point average is
then adjusted per game for elevation gain, travel, and eastward body-clock
shift — centred so a typical game still gets 4.53. Frequent FCS opponents are
rated as themselves instead of one pooled bucket.</p>
<p>Margins are compressed through <code>cap · tanh(margin / cap)</code> at cap 32.
36% of FBS games are decided by 28+ points — the NFL figure is nearer 8% — so an
unadjusted mean lets garbage time drive the ratings. Capping is worth about half
a point of MAE.</p>
<table class="mth-tbl">
<tr><td>Home field (average)</td><td>{matrix.HOME_FIELD_POINTS:.2f} pts</td></tr>
<tr><td>Blowout cap</td><td>{matrix.BLOWOUT_CAP:.0f}</td></tr>
<tr><td>Recency half-life</td><td>{matrix.RECENCY_HALFLIFE_WEEKS:.0f} wks</td></tr>
<tr><td>Margin SD</td><td>{matrix.MARGIN_SD:.1f} pts</td></tr></table></div>

<div class="mth-card"><div class="mth-h">Offense weights</div>
<p>Standardised importance from a leave-one-season-out fit on opponent-adjusted
features. Success rate dominates.</p>
<table class="mth-tbl">{off}</table></div>

<div class="mth-card"><div class="mth-h">Defense weights</div>
<p>Allowed statistics enter inverted, so giving up less rates better.</p>
<table class="mth-tbl">{dfn}</table></div>

<div class="mth-card"><div class="mth-h">Why opponent adjustment</div>
<p>Raw season efficiency is confounded by schedule, and CFB schedules barely
overlap. Adjusting is worth 0.30 points of MAE overall and 0.70 in weeks 5–7.</p>
<p>It also revived a signal: raw explosiveness fitted at 0.016 and looked
worthless. Opponent-adjusted it fits at 0.153. The feature was never weak — the
measurement was confounded.</p></div>

<div class="mth-card"><div class="mth-h">Totals &amp; projected scores</div>
<p>Margin asks who is better, so it uses feature <em>differences</em>. A total asks how
much scoring the two teams generate together, so it uses <em>sums</em> plus pace —
drives and plays per game. CFB tempo varies far more than the NFL&rsquo;s.</p>
<table class="mth-tbl">
<tr><td>League-mean total</td><td>13.6544</td></tr>
<tr><td>Model total</td><td>13.0446</td></tr>
<tr><td>Market total</td><td>12.5055</td></tr>
<tr><td>Total residual SD</td><td>{totals.TOTAL_SD:.2f}</td></tr></table>
<p>The headline score is algebra on the independent margin and total, then the
mean of 10,000 residual draws. The sportsbook line is shown next to it as the
benchmark. On 3,256 games the independent MAE is still worse than the close
(12.53 vs 12.16); this board publishes the disagreement anyway, because a
market-anchored number cannot beat the market. Authority stays RESEARCH_ONLY.</p></div>

<div class="mth-card"><div class="mth-h">Current-season form</div>
<p>Ratings and scoring priors start from last year, then fold in this year&rsquo;s
scored games as they arrive &mdash; 14% of the blend per completed week, the
share measured on weeks 1&ndash;4. A final that CFBD has not yet flagged
<code>completed</code> still counts if both scores are on the box. Week 1 is
still last year only; by week 3 this year already carries 28% of the rating
and of the scoring prior, on top of opponent-adjusted efficiency from the
games already played.</p></div>

<div class="mth-card"><div class="mth-h">Simulated scoreline</div>
<p>The published score is the mean of 10,000 independent draws from the residual
margin (SD 24.2) and total (SD 16.36). That is the sample size where the
standard error of the mean (~0.24 pts) sits an order of magnitude below the
model&rsquo;s MAE, so more draws do not change a displayed score. The stream is
seeded from the matchup, so a rebuild with the same inputs reprints the same
board. Mean scores are the projection; a single draw is not.</p></div>

<div class="mth-card"><div class="mth-h">Independent challenger</div>
<p>A nested leave-one-season-out audit covered 3,702 games from 2021–2025. The
market remains the better MAE forecast. Publishing it as the headline made every
projection sit on the sportsbook line, which cannot produce an edge. The board
now publishes the independent margin and total as the forecast, with DraftKings
kept as the live benchmark. ATS on disagreements is still 51.11% with a CI that
straddles 52.38% breakeven, so this is a challenger, not a cleared betting
model.</p></div>

<div class="mth-card"><div class="mth-h">Point-in-time</div>
<p>Every feature is queried strictly before the week being forecast. CFBD&rsquo;s
<code>endWeek</code> is a real filter, so a backtest cannot see its own answer.</p></div>

<div class="mth-card"><div class="mth-h">Early-season reliability</div>
<p>Weeks 2–4 no longer treat one or two games of efficiency as a mature sample.
The full efficiency estimate is blended at 30%, 50%, and 80% respectively, with
the fitted preseason prior carrying the balance. On 778 games from 2021–2025,
the blend lowered MAE from 13.65 to 13.22. Outcome-scale calibration in weeks
2–3 lowered the final transition MAE to 12.72; week 4 calibration was rejected
because it made error worse.</p></div>

<div class="mth-card"><div class="mth-h">Where this is not validated</div>
<p>Week 1 is preseason-only; weeks 2–4 are a separately measured transition, not
the mature full matrix. Across weeks 1–6 the updated model MAE is 12.54 against
the market&rsquo;s 11.87. Treat the market as the better estimate early.</p></div>
</div>"""


# ── page ─────────────────────────────────────────────────────────────────────
def render(*, season: int, week: int, rows: list[Row], rating_table: dict[str, float],
           authority: auth_mod.Authority, comps: dict | None = None,
           conference_rows: list | None = None,
           conference_of: dict[str, str] | None = None,
           health: dict | None = None,
           record: dict | None = None,
           generated_at: datetime | None = None,
           picks: list | None = None, spots: list | None = None) -> str:
    conference_table = _conference_table(conference_rows or [], rating_table,
                                         conference_of or {})
    generated = (generated_at or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M UTC")
    in_regime = week >= fc.FIRST_VALIDATED_WEEK
    regime_pill = ('<span class="pill pill-ok">validated regime</span>' if in_regime
                   else '<span class="pill pill-warn">outside validated regime</span>')
    if in_regime:
        early_notice = ""
    elif week == 1:
        early_notice = (
            '<div class="notice"><b>Week 1 is preseason-only.</b> No current-season '
            "form exists. The held-out scale correction improves the independent estimate, "
            "but the market remains more accurate and the difference is not an edge.</div>"
        )
    else:
        reliability = matrix.EARLY_EFFICIENCY_RELIABILITY.get(week, 0.0)
        early_notice = (
            f'<div class="notice"><b>Week {week} is a transition regime.</b> '
            f"Observed form carries {reliability:.0%}; the preseason prior carries the balance. "
            "The season-opening audit still favors the market (11.87 MAE vs 12.54), so the "
            "difference is withheld as an edge.</div>"
        )

    cards = "".join(_game_card(r, season, rating_table, comps) for r in rows) or (
        '<p class="dim">No FBS-vs-FBS games found for this week.</p>')
    pending = (health or {}).get("schedule_verification", {}).get("pending_games", [])
    pending_cards = "".join(
        '<article class="game"><div class="game-when">' + esc(g["event_name"]) +
        ' · ' + esc(_kickoff_label(_parse_kickoff(g.get("kickoff")))) +
        '</div><p>' + esc(g["away"]) + ' vs ' + esc(g["home"]) +
        '</p><p class="dim">Prediction pending — both playoff teams must be assigned.</p></article>'
        for g in pending)

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CFB Model — Chase Analytics</title>
<meta name="description" content="College football research dashboard: opponent-adjusted power ratings, independent game forecasts versus DraftKings, and an explicit authority gate.">
{_FONTS}
<style>{_css()}</style>
</head>
<body>
{_nav(season, week)}
<main>
<div class="wrap">
{_health_block(health, record)}
<section class="hero" style="margin-top:0">
<span class="hero-eyebrow"><span class="hero-eyebrow-dot"></span>CHASE ANALYTICS MODEL LAB</span>
<h1 class="hero-title">College Football Model</h1>
<nav class="model-review-links" aria-label="Model results and projections"><a href="props/">Player prop matrix</a><a href="results/">Graded predictions &amp; projections</a><a href="tracking/">Weekly record &amp; CLV</a></nav>
<p class="hero-sub">A point-in-time CFB forecasting system that publishes its own
spread and total against verified DraftKings quotes, with opponent-adjusted team
strength, early-season reliability weighting, and a timestamped shadow record.</p>
<div class="hero-meta">{regime_pill}
<span class="pill">{len(rows)} games</span>
<span class="pill">{len([r for r in rating_table if r != ratings.FCS])} FBS teams rated</span>
<span class="pill">generated {esc(generated)}</span></div>
{_authority_block(authority)}
{_tiles()}
</section>

{_best_bets_section(picks or [], (record or {}).get("best_bets") or {}, week)}

{_sharp_section(spots or [], (record or {}).get("sharp_spots") or {}, week)}

<section id="board">
<div class="sec-eyebrow">01 · Slate</div>
<h2 class="sec-title">{esc(week_label(week))} Board</h2>
<p class="sec-blurb">Forecast margin is the home side and comes from the independent
model. DraftKings is the live benchmark it is trying to beat, not the published
number. Expand any game for the full breakdown. Authority remains RESEARCH_ONLY:
historical ATS on disagreements has not cleared 52.38% breakeven.</p>
{early_notice}
<div class="games">{cards}</div>
<div class="games">{pending_cards}</div>
</section>

<section id="ratings">
<div class="sec-eyebrow">02 · Ratings</div>
<h2 class="sec-title">Power Ratings</h2>
<p class="sec-blurb">Points relative to an average FBS team on a neutral field, so the
projected neutral margin between two teams is the difference of their ratings.</p>
{_ratings_table(season, rating_table)}
</section>

<section id="conferences">
<div class="sec-eyebrow">03 · Conferences</div>
<h2 class="sec-title">Conference Ratings</h2>
<p class="sec-blurb"><b>Depth</b> is median minus mean: positive is a deep league,
negative means the mean is carried by its top teams. <b>x-conf</b> counts the
completed out-of-conference games informing the rating — cross-conference
scheduling is sparse, so a league&rsquo;s <i>level</i> is less firmly identified
than the ordering inside it.</p>
{conference_table}
</section>

<section id="method">
<div class="sec-eyebrow">04 · Method</div>
<h2 class="sec-title">Methodology</h2>
<p class="sec-blurb">2026 season audit: 414 games, with 241 later-week validation games. Tested matrix reweights worsened validation and were rejected. Player revision 2.0 normalizes role pools, redistributes absent players&rsquo; work, and publishes fitted outcome ranges and availability assumptions. <a href="audit/">Read the revision evidence</a>.</p>
<p class="sec-blurb">Every constant below was measured on 3,256 out-of-sample games rather
than assumed. Full evidence lives in <code>reports/BASELINE_2019_2025.md</code>.</p>
{_methodology()}
</section>
</div>
</main>
<footer><div class="wrap">
<p><b>Analysis infrastructure, not betting advice.</b> The model does not beat the closing
market and its authority is RESEARCH_ONLY; nothing here is a recommendation to wager.</p>
<p>If gambling stops being fun, call 1-800-GAMBLER.</p>
<p>Chase Analytics model lab · generated {esc(generated)}</p>
</div></footer>
</body>
</html>"""


def postseason_form(season_games: list[dict], slate: list[dict], cfbd, season: int, week: int) -> dict:
    """Does the efficiency feed hold every bowl the upcoming teams have played?

    A playoff team carries its earlier rounds into the next forecast. This is
    what decides whether an aged snapshot is still complete for the games being
    priced: a bowl finished by two teams that are done does not change them.
    """
    upcoming = {g.get(side) for g in slate if not g.get("completed") for side in ("homeTeam", "awayTeam")}
    required = {(g.get(side), g.get(other)) for g in season_games
                if g.get("week") == week and g.get("completed")
                for side, other in (("homeTeam", "awayTeam"), ("awayTeam", "homeTeam"))
                if g.get(side) in upcoming}
    try:
        held = {(r.get("team"), r.get("opponent")) for r in cfbd.game_advanced_stats(season, week=week)}
    except cfbd.CFBDError:
        return {"required": len(required), "missing": sorted(map(list, required)), "complete": False}
    missing = sorted(list(pair) for pair in required - held)
    return {"required": len(required), "missing": missing, "complete": not missing}


def build(*, season: int, week: int, out: Path) -> Path:
    """Fetch, forecast, and write the dashboard."""
    from cfbmodel import cli  # local import: cli owns the data assembly
    from cfbmodel.sources import availability, cfbd, dk_splits, espn_box, oddsapi

    generated_at = datetime.now(timezone.utc).replace(microsecond=0)
    cfbd.clear_run_state()
    teams.load.cache_clear()
    authority = auth_mod.current()
    postseason = week >= POSTSEASON_WEEK
    rating_bundle = cli.build_rating_bundle(
        season, week, include_scored_this_week=postseason,
    )
    rating_table = rating_bundle.table
    comps = rating_bundle.components
    forms = cli._forms(season, week, include_scored_this_week=postseason)
    preseason_totals = cli._preseason_totals(season)
    current_games = cli._current_season_games(
        season, week, include_scored_this_week=postseason,
    )
    market_rows = cli.consensus_lines(season, week)
    market, market_total = cli._markets(market_rows)
    # Fetch only weeks whose games can affect this build. The unbounded current-
    # season endpoint has produced upstream 502s; week-scoped calls are smaller,
    # point-in-time correct, and sufficient both for the slate and ledger grades.
    season_games: list[dict] = []
    for game_week in range(1, week + 1):
        season_games.extend(cli.cfbd.games(season, week=game_week))
    from .sources import espn_schedule
    scoreboard_events = None
    try:
        scoreboard_events = espn_box.week_events(season, week)
        season_games, schedule_receipt = espn_schedule.refresh(season_games, season, week, events=scoreboard_events)
    except Exception as exc:
        schedule_receipt = {"source": "ESPN", "complete": False, "error": type(exc).__name__}
    if postseason and not schedule_receipt.get("complete"):
        raise RuntimeError(f"Postseason schedule verification failed: {schedule_receipt}")
    venues = cli._venue_context(season, season_games)

    # A missing quote is an explicit source state, not an empty dictionary that
    # looks indistinguishable from a successful refresh with no coverage.
    odds_error = None
    slate = [g for g in season_games if g.get("week") == week
             and g.get("homeClassification") == "fbs"
             and g.get("awayClassification") == "fbs"]
    # ESPN drops a game's odds block the moment it kicks off, and free-first
    # only skips the paid call when every needed game has a complete ESPN
    # quote. Counting a game that has already started makes that test
    # unsatisfiable for the rest of the slate, forces an Odds API request the
    # spent allowance cannot serve, and froze the public board on 2026-11-25
    # and 2026-11-27. A started game is not one this board prices.
    now_utc = datetime.now(timezone.utc)
    open_games = {(g.get("homeTeam"), g.get("awayTeam")) for g in slate
                  if not g.get("completed") and g.get("homeTeam") and g.get("awayTeam")
                  and not _started(g, now_utc)}
    try:
        book_lines = oddsapi.fetch_lines(teams.load(season), needed=open_games, season=season, week=week,
                                        events=scoreboard_events)
    except Exception as exc:
        book_lines = {}
        odds_error = f"{type(exc).__name__}: {exc}"

    rows: list[Row] = []
    for g in slate:
        if postseason and _started(g, generated_at):
            continue  # Results grade frozen ledger snapshots; never reforecast them with their own scores.
        home, away = g["homeTeam"], g["awayTeam"]
        forecast = fc.game(
            home=home, away=away, team_ratings=rating_table,
            neutral=bool(g.get("neutralSite")),
            home_form=forms.get(home), away_form=forms.get(away),
            market_margin=market.get((home, away)),
            market_total=market_total.get((home, away)),
            preseason_total=cli._total_prior(
                home, away, week, preseason_totals, current_games),
            book=book_lines.get((home, away)),
            authority=authority, week=week, season=season,
            home_field=cli._home_field(
                venues, home, away,
                neutral=bool(g.get("neutralSite")),
                venue_id=cli._venue_id(g),
            ),
            tier_orientation=tiers.orientation(
                home, g.get("homeConference"), away, g.get("awayConference"), season),
        )
        moment = _parse_kickoff(g.get("startDate"))
        rows.append(Row(forecast, _kickoff_label(moment), forms.get(home),
                        forms.get(away), kickoff_utc=moment, event_name=g.get("notes")))

    # Chronological. Sorting by |edge| ranked the board by the size of the
    # model's disagreement with the price. Kickoff order is what a slate
    # actually is, and it stops the ordering from implying a conviction the
    # authority gate says the model has not earned.
    rows.sort(key=lambda r: (r.sort_key, r.forecast.away, r.forecast.home))
    # Conference ratings are an aggregate of the table above, not a separate
    # model, so they are computed here rather than fetched.
    try:
        from cfbmodel import conferences, teams as teams_mod
        meta = teams_mod.load(season)
        conference_of = {n: t.conference for n, t in meta.items() if t.conference}
        completed = cli._to_games([g for g in season_games if g.get("completed")])
        conference_rows = conferences.rate(
            rating_table, conference_of,
            cross_counts=conferences.cross_conference_games(completed, conference_of),
        )
    except Exception:
        conference_rows, conference_of = [], {}

    # Grade prior snapshots before recording this build. The ledger refuses to
    # record a game after kickoff, which protects the record from hindsight.
    # Conference availability reports: who is listed out, and whether that
    # includes a team's usual starting quarterback.
    try:
        raw_reports, availability_status = availability.fetch_all()
        team_reports = availability.team_reports(raw_reports, teams.load(season))
    except Exception as exc:
        team_reports = {}
        availability_status = [{"source": "all", "state": "error",
                                "error": f"{type(exc).__name__}: {exc}"}]
    if postseason:
        # No conference files a report for a bowl. A filed one still wins.
        from .sources import bowl_absences
        sides = [(school, row.kickoff_utc) for row in rows
                 for school in (row.forecast.home, row.forecast.away)]
        try:
            absences, absence_status = bowl_absences.reports(sides, teams.load(season))
        except Exception as exc:
            absences, absence_status = {}, {"source": bowl_absences.SOURCE, "state": "error",
                                            "error": f"{type(exc).__name__}: {exc}"}
        kickoffs = {school: kickoff for school, kickoff in sides if kickoff}
        team_reports.update({key: report for key, report in absences.items()
                             if availability.report_for(team_reports, key[0],
                                                        kickoffs[key[0]].isoformat()) is None})
        availability_status.append(absence_status)
    board_rows = [(row.forecast, row.kickoff_utc) for row in rows]
    player_payload = export.player_projections(season, week, board_rows, team_reports)
    team_status = player_payload[1].get("teams") or {}
    rows = [replace(row,
                    forecast=fc.withhold_for_availability(row.forecast, team_status),
                    availability={"home": team_status.get(row.forecast.home),
                                  "away": team_status.get(row.forecast.away)})
            for row in rows]
    board_rows = [(row.forecast, row.kickoff_utc) for row in rows]
    try:
        # Box scores grade the player rows. Completed games are cached
        # permanently, so this is a cheap re-read on every build after the first.
        player_boxes = espn_box.season_boxes(season, through_week=week)
    except Exception:
        player_boxes = []
    # Best bets. Props are priced only for the highest-total games with a book
    # line, because each game's props cost Odds API credits.
    prop_games = sorted(
        (row for row in rows if row.forecast.book_total is not None),
        key=lambda row: -(row.forecast.book_total or 0.0),
    )
    try:
        prop_quotes = oddsapi.fetch_player_props(
            teams.load(season),
            [(row.forecast.home, row.forecast.away, row.kickoff_utc) for row in prop_games],
        )
    except Exception as exc:
        prop_quotes = []
        issues_props = f"{type(exc).__name__}: {exc}"
    else:
        issues_props = None
    from . import props_view
    props_view.attach_quotes(player_payload[0], prop_quotes)
    try:
        picks = best_bets.build(
            rows, season=season, week=week, forms=forms, team_status=team_status,
            projections=player_payload[0], quotes=prop_quotes,
            fbs_schools=set(teams.load(season)),
        )
    except Exception as exc:
        picks = []
        issues_props = f"best bets failed: {type(exc).__name__}: {exc}"

    # Sharp money: DraftKings handle vs bets, against the line history the
    # ledger has already logged for each game this week.
    try:
        splits = dk_splits.fetch("cfb")
        index = oddsapi.build_index(teams.load(season))
        history = ledger._load(ledger.DEFAULT_PATH).get("snapshots", [])
        spots = sharp.build(rows, splits, history, season=season, week=week,
                            resolve=lambda name: oddsapi.match_team(name, index))
    except Exception as exc:
        spots = []
        failure = f"sharp money failed: {type(exc).__name__}: {exc}"
        issues_props = f"{issues_props}; {failure}" if issues_props else failure

    record_summary: dict = {}
    ledger_payload: dict | None = None
    ledger_error = None
    try:
        ledger_payload = ledger.update(
            season=season, week=week,
            forecasts=board_rows,
            season_games=season_games,
            player_projections=player_payload[0],
            player_boxes=player_boxes,
            availability=team_status,
            best_bets=[pick.to_json() for pick in picks],
            sharp_spots=[spot.to_json() for spot in spots],
            recorded_at=generated_at,
        )
        record_summary = ledger_payload.get("summary", {})
    except Exception as exc:
        ledger_error = f"{type(exc).__name__}: {exc}"
        ledger_payload = ledger._load(ledger.DEFAULT_PATH)
        record_summary = ledger.summary(ledger_payload, season=season)

    endpoint_status = cfbd.status_report()
    current_status = [status for status in endpoint_status
                      if str(season) in status["path"]]
    stale = [status for status in current_status if status.get("stale")]
    failed = [status for status in current_status if status.get("state") == "error"]
    live_ages = [status["age_seconds"] for status in current_status
                 if status.get("age_seconds") is not None]
    odds_status = oddsapi.status_report()
    matched_on_slate = sum(row.forecast.book_name is not None for row in rows)
    # DraftKings prices the weekend slate days after the board rolls to it on
    # Sunday. Coverage of games still most of a week out says nothing about the
    # feed, so the release gate measures coverage on the games inside this
    # window (every game kicking off before its end, played ones included).
    near_cutoff = generated_at + timedelta(hours=PRICING_WINDOW_HOURS)
    future_rows = [row for row in rows if row.kickoff_utc is None or row.kickoff_utc > generated_at]
    near_rows = [row for row in future_rows
                 if row.kickoff_utc is None or row.kickoff_utc <= near_cutoff]
    odds_status.update({
        "slate_matched": matched_on_slate,
        "slate_games": len(rows),
        "window_hours": PRICING_WINDOW_HOURS,
        "window_matched": sum(row.forecast.book_name is not None for row in near_rows),
        "window_games": len(near_rows),
    })
    issues: list[str] = []
    if schedule_receipt.get("complete") and (stale or failed):
        issues.append(f"CFBD has limited availability; ESPN verified {schedule_receipt['matched']}/{schedule_receipt['required']} current matchups. DraftKings supplies posted benchmarks.")
    else:
        if stale:
            issues.append(f"{len(stale)} CFBD endpoint(s) served a bounded last-good snapshot")
        if failed:
            issues.append(f"{len(failed)} CFBD endpoint(s) failed and supplied no current input")
    if odds_error:
        issues.append(f"Live sportsbook feed failed: {odds_error}")
    elif rows and matched_on_slate == 0:
        issues.append("DraftKings returned no matched lines for this slate")
    elif matched_on_slate < len(future_rows):
        issues.append(f"DraftKings has not posted or matched {len(future_rows) - matched_on_slate} upcoming game(s)")
    if ledger_error:
        issues.append(f"Shadow ledger unavailable: {ledger_error}")
    if issues_props:
        issues.append(f"Best bets / props: {issues_props}")
    failed_reports = [st["source"] for st in availability_status if st.get("state") == "error"]
    if failed_reports:
        issues.append(f"Availability report source(s) unavailable: {', '.join(failed_reports)}")
    # From week 2 every rated matchup should carry observed form. In September
    # 2026 weeks 3-5 shipped on preseason ratings alone for days because the
    # efficiency feed was empty, and nothing on the board said so.
    if week >= 2:
        rated = [row for row in rows if row.forecast.model_margin is not None]
        missing = sum(not row.forecast.used_efficiency for row in rated)
        if rated and missing > len(rated) // 4:
            issues.append(f"Observed form missing for {missing} of {len(rated)} games; "
                          "those forecasts fell back to preseason ratings")

    # The odds event and CFBD kickoff should describe the same game. A broad
    # threshold tolerates rescheduling while still catching a wrong team match.
    for row in rows:
        book_time = _parse_kickoff(row.forecast.book_commence_time)
        if book_time and row.kickoff_utc:
            delta = abs((book_time - row.kickoff_utc).total_seconds())
            if delta > 6 * 60 * 60:
                issues.append(
                    f"Kickoff mismatch for {row.forecast.away} at {row.forecast.home}"
                )

    health = {
        "schedule_verification": schedule_receipt,
        "postseason_form": (postseason_form(season_games, slate, cfbd, season, week)
                            if postseason else None),
        "feature_cutoff": ({"season": season, "before_utc": generated_at.isoformat(),
                            "completed_postseason_games": True} if postseason else
                           {"season": season, "before_week": week}),
        "state": "fresh" if not issues else "degraded",
        "generated_at": generated_at.strftime("%Y-%m-%d %H:%M UTC"),
        "season": season,
        "week": week,
        "cfbd_state": ("Pre-week form; ESPN slate verified" if schedule_receipt.get("complete") else "source error" if failed else
                       "bounded snapshot" if stale else "fresh"),
        "cfbd_endpoint_count": len(current_status),
        # A spent provider allowance is a disclosed outage, not a mystery
        # failure: the release gate may publish a degraded board through it
        # while still refusing one whose slate or market is unsound.
        "cfbd_quota_spent": cfbd.quota_spent(),
        "max_live_age_seconds": max(live_ages) if live_ages else None,
        "cfbd": endpoint_status,
        "odds": odds_status,
        "props": oddsapi.prop_status(),
        "splits": dk_splits.status(),
        "sharp_spots": len(spots),
        "best_bets": len(picks),
        "availability": {
            "sources": availability_status,
            "team_reports": len(team_reports),
            "edges_withheld_for_qb": sum(
                "starting QB" in (row.forecast.edge_withheld_reason or "")
                for row in rows
            ),
        },
        "issues": list(dict.fromkeys(issues)),
    }

    if os.getenv("CFB_REQUIRE_LIVE_ODDS", "").lower() in {"1", "true", "yes"}:
        if odds_error or (rows and matched_on_slate == 0):
            raise RuntimeError("production build requires at least one verified live book line; "
                               f"source={odds_status.get('state')}; error={odds_error}")

    html_text = render(season=season, week=week, rows=future_rows,
                       rating_table=rating_table, authority=authority, comps=comps,
                       conference_rows=conference_rows, conference_of=conference_of,
                       health=health, record=record_summary, generated_at=generated_at,
                       picks=picks, spots=spots)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_text, encoding="utf-8")

    # Publish machine-readable evidence beside the page. Monitoring can inspect
    # freshness and sportsbook coverage without scraping presentation markup.
    export.write(
        export.payload(season=season, week=week, rows=board_rows,
                       authority=authority, generated_at=generated_at,
                       player_projections=player_payload,
                       fixtures=slate,
                       pending_games=schedule_receipt.get("pending_games", []),
                       best_bets=[pick.to_json() for pick in picks],
                       sharp_spots=[spot.to_json() for spot in spots]),
        out.parent / "board.json",
    )
    export.write(
        export.public_slate(
            season=season,
            week=week,
            slate_games=slate,
            forecasts=board_rows,
            forms=forms,
            season_games=season_games,
            venue_ctx=venues,
            generated_at=generated_at,
            fbs=({g.home for g in current_games if g.home_is_fbs}
                 | {g.away for g in current_games if g.away_is_fbs}) or None,
        ),
        out.parent / "slate.json",
    )
    props_view.publish(player_payload[0], player_payload[1], out.parent, season=season,
                       week=week, generated_at=generated_at.isoformat())
    audit_dir = out.parent / "audit"
    audit_dir.mkdir(exist_ok=True)
    report_dir = Path(__file__).resolve().parents[2] / "reports"
    audit_text = (report_dir / "CFB_2026_REVISION_2026-11-21.md").read_text(encoding="utf-8")
    (audit_dir / "evidence.json").write_text((report_dir / "CFB_2026_REVISION.json").read_text(encoding="utf-8"), encoding="utf-8")
    (audit_dir / "index.html").write_text('<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>CFB revision evidence</title>'
        + _FONTS + '<style>' + _css() + 'pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;line-height:1.7}'
        '</style></head><body><main class="wrap"><p><a href="../">CFB model</a> · '
        '<a href="../props/">Player matrix</a> · <a href="../results/">Graded results</a> · '
        '<a href="evidence.json">Aggregate evidence JSON</a></p><pre>' + html.escape(audit_text)
        + '</pre></main></body></html>', encoding="utf-8")
    (out.parent / "build.json").write_text(
        json.dumps(health, indent=2) + "\n", encoding="utf-8"
    )
    (out.parent / "record.json").write_text(
        json.dumps(record_summary, indent=2) + "\n", encoding="utf-8"
    )
    if ledger_payload is not None:
        from . import results_view
        results_view.publish(ledger_payload, out.parent, season=season)
        # The published copy is the durable one: CI restores from it when the
        # Actions cache has been evicted, so the record never silently restarts.
        (out.parent / "plays.json").write_text(
            json.dumps(ledger.plays(ledger_payload, season=season), indent=2) + "\n",
            encoding="utf-8",
        )
        (out.parent / "ledger.json.gz").write_bytes(
            gzip.compress(json.dumps(ledger_payload).encode("utf-8"), mtime=0)
        )
    return out

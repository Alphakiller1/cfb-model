"""Game forecast: opponent-adjusted efficiency over power ratings.

Two prediction regimes, because they were validated separately and mixing them
would be a fit applied outside where it was measured:

* **Full** -- both teams have complete opponent-adjusted form. Uses the jointly
  fitted model: `intercept + rating_margin * base + efficiency`. MAE 12.5251.
* **Ratings-only fallback** -- either side is missing form (always week 1, or a
  team with no prior games). The joint coefficients cannot be used here: the rating
  term carries only 0.4476 because efficiency carries the rest, so applying it
  alone would shrink every margin toward zero. Falls back to the separately
  validated ratings path with its own bias correction. MAE 12.9749.

The published number is the independent model (`lam = 1`). A market-anchored
board cannot beat the close: it *is* the close. The sportsbook line stays on
the card as the thing the model is trying to beat.

That is a product choice, not a cleared gate. Across 3,256 out-of-sample games
the model's MAE is 12.5251 against the market's 12.1596, and ATS on
disagreements is 51.11% (95% CI [49.39%, 52.84%]) against a 52.38% breakeven.
Authority stays RESEARCH_ONLY. `lam = 0` remains available as the MAE-optimal
anchor.

* **Early transition** -- weeks 2-4 blend the full estimate at its measured
  reliability (30%, 50%, 80%). Weeks 2-3 then receive separately held-out scale
  calibration. This prevents a one-game sample from masquerading as mature form.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from cfbmodel import calibration, matrix, ratings, simulate, tiers, totals
from cfbmodel.authority import Action, Authority, current

# Fraction of model-vs-market disagreement retained in the published number.
# 1.0 publishes the independent model so the board can disagree with the book.
# 0.0 is the MAE-optimal anchor measured in PREDICTIVE-OVERHAUL-2026-09-11.md.
DEFAULT_LAM = 1.0

# Independent totals are the published totals. Market totals remain on the
# card as the benchmark; `total_edge` is independent minus that benchmark.
TOTAL_MODEL_WEIGHT_BY_WEEK = {1: 1.0, 2: 1.0, 3: 1.0, 4: 1.0}
MATURE_TOTAL_MODEL_WEIGHT = 1.0

# Correction for the ratings-only fallback. `ratings.projected_margin` runs
# +2.123 points high for the home side; this is measured directly, and the
# independently fitted intercept of the old single-regime model matched it to
# three decimals. Only used when efficiency form is unavailable -- the full
# model has its own jointly fitted intercept.
RATING_BIAS_CORRECTION = -2.1204

# The backtest covered weeks 5+ of FBS-vs-FBS games. Earlier weeks have no
# current-season form and lean entirely on discounted carryover ratings, and
# week-1 slates are full of power-vs-Group-of-5 mismatches that barely occur
# later. On the 2026 week 1 slate the model read Indiana -12 against a market of
# -40.8, and the market was right.
FIRST_VALIDATED_WEEK = 5


@dataclass(frozen=True)
class Forecast:
    home: str
    away: str
    neutral: bool
    raw_model_margin: float | None
    model_margin: float | None
    market_margin: float | None
    margin: float | None
    win_probability: float | None
    # Signed difference between the model and the price, published ONLY where it
    # is a disagreement the model has earned. See `_edge` for why the preseason
    # path returns None here and reports `market_gap` instead.
    edge_points: float | None
    # The raw model-minus-market difference, always present when both exist. In
    # the preseason regime this is dominated by information the market has and
    # the model does not, so it is a diagnostic, not an opportunity.
    market_gap: float | None
    market_anchored: bool
    action: Action
    authority: Authority
    in_validated_regime: bool = True
    used_efficiency: bool = False
    model_regime: str = "ratings_only"
    # Early weeks blend the independently fitted preseason path with the noisy
    # first observations. These fields make that transition auditable.
    preseason_margin: float | None = None
    efficiency_margin: float | None = None
    efficiency_reliability: float = 0.0
    # Why `edge_points` is None despite a price being available. None when the
    # edge is published.
    edge_withheld_reason: str | None = None
    projected_total: float | None = None
    projected_home_score: float | None = None
    projected_away_score: float | None = None
    total_modelled: bool = False
    total_basis: str = "unavailable"
    independent_total: float | None = None
    total_model_weight: float = 0.0
    forecast_source: str = "independent_model"
    market_total: float | None = None
    # Live sportsbook line, distinct from the CFBD consensus used as the model's
    # benchmark. Present only when an odds feed is configured and matched.
    book_name: str | None = None
    book_margin: float | None = None
    book_total: float | None = None
    book_last_update: str | None = None
    book_commence_time: str | None = None
    simulations: int = 0
    simulated_margin: float | None = None
    simulated_win_probability: float | None = None
    home_field_points: float = 0.0
    # Points added toward the Power-4 side of a P4-vs-G5 game (tiers.py).
    tier_adjustment: float = 0.0

    @property
    def has_price(self) -> bool:
        return self.book_margin is not None or self.market_margin is not None

    @property
    def total_edge(self) -> float | None:
        """Independent total minus the freshest available market total."""
        reference = self.book_total if self.book_total is not None else self.market_total
        if self.independent_total is None or reference is None:
            return None
        return self.independent_total - reference


def _total_model_weight(week: int | None) -> float:
    if week is None:
        return MATURE_TOTAL_MODEL_WEIGHT
    return TOTAL_MODEL_WEIGHT_BY_WEEK.get(week, MATURE_TOTAL_MODEL_WEIGHT)


def _model_margin(
    base: float,
    home_form: matrix.TeamForm | None,
    away_form: matrix.TeamForm | None,
    *,
    week: int | None = None,
) -> tuple[float, bool, float, float | None, float]:
    """Return model, form flag, preseason, full-efficiency, and form weight."""
    preseason_margin = base + RATING_BIAS_CORRECTION
    if home_form is not None and away_form is not None:
        efficiency = matrix.margin_points(home_form, away_form)
        if efficiency is not None:
            c = matrix.COEFFICIENTS
            full_margin = c["intercept"] + c["rating_margin"] * base + efficiency
            reliability = matrix.EARLY_EFFICIENCY_RELIABILITY.get(week, 1.0)
            model = ((1.0 - reliability) * preseason_margin
                     + reliability * full_margin)
            return model, True, preseason_margin, full_margin, reliability
    return preseason_margin, False, preseason_margin, None, 0.0


def _edge(
    market_gap: float | None,
    *,
    used_efficiency: bool,
    in_regime: bool,
) -> tuple[float | None, str | None]:
    """Decide whether the model-minus-market difference is publishable as an edge.

    It is not, on the preseason path -- but for a different reason than the one
    first written here, and the correction matters.

    Measured 2026-08-27 over 1,015 completed preseason-path games (2021-2025,
    weeks 1-6), the calibration slope of actual margin on model margin is
    **1.020**. The model is correctly SCALED. An earlier reading of a single
    2026 week-1 board put that slope near 0.5 and concluded the estimate was
    compressed; against real outcomes on a sample twenty times larger it is not.
    Week 1 is the most buy-game-heavy week of the season and 49 games was too
    few to see it.

    What survives is an information gap, not a scale error. On the same games
    the model's MAE is 13.9129 against the market's 12.0770 -- **1.84 points
    worse** -- and its dispersion is 0.81 of the market's. Both estimators are
    calibrated; the market simply conditions on more (transfer portal beyond
    what is fitted here, injuries, availability, everything priced between the
    Sunday opener and kickoff). In the validated regime the same gap is 0.54
    points and dispersion 0.95.

    So the difference between the two numbers is dominated by what the market
    knows and the model does not. Publishing it as an "edge" would assert that
    the model has found something, when what it has found is its own blind spot.
    The difference stays visible as `market_gap` and is not called an edge.
    """
    if market_gap is None:
        return None, None
    if not used_efficiency:
        return None, "preseason prior — difference is the information gap, not an edge"
    if not in_regime:
        return None, f"week < {FIRST_VALIDATED_WEEK} — outside the validated regime"
    return market_gap, None


def game(
    *,
    home: str,
    away: str,
    team_ratings: dict[str, float],
    neutral: bool = False,
    home_form: matrix.TeamForm | None = None,
    away_form: matrix.TeamForm | None = None,
    market_margin: float | None = None,
    lam: float = DEFAULT_LAM,
    authority: Authority | None = None,
    week: int | None = None,
    market_total: float | None = None,
    book: object | None = None,
    preseason_total: float | None = None,
    total_lam: float | None = None,
    season: int | None = None,
    simulations: int | None = None,
    home_field: float | None = None,
    tier_orientation: int = 0,
) -> Forecast:
    """Forecast one game. `market_margin` is the expected HOME margin."""
    auth = authority or current()
    in_regime = True if week is None else week >= FIRST_VALIDATED_WEEK

    if home_field is None:
        home_field = 0.0 if neutral else ratings.HOME_FIELD_POINTS
    base = ratings.projected_margin(
        team_ratings, home, away, neutral=neutral, home_field=home_field,
    )
    if base is None:
        raw_model_margin, used_efficiency = None, False
        preseason_margin, efficiency_margin, efficiency_reliability = None, None, 0.0
    else:
        (raw_model_margin, used_efficiency, preseason_margin,
         efficiency_margin, efficiency_reliability) = _model_margin(
            base, home_form, away_form, week=week
        )

    # Week 1 is a distinct, historically under-dispersed regime. Apply only the
    # correction measured on held-out Week 1 seasons; never stretch later weeks
    # or the full efficiency model by analogy.
    if week == 1 and not used_efficiency:
        model_margin = calibration.WEEK1.apply(raw_model_margin)
    elif week in calibration.EARLY_TRANSITION and used_efficiency:
        model_margin = calibration.EARLY_TRANSITION[week].apply(raw_model_margin)
    else:
        model_margin = raw_model_margin
    # P4-vs-G5 correction, fitted season-held-out (see tiers.py). Applied after
    # calibration so the scale corrections, fitted on all games, are unchanged.
    tier_adjustment = 0.0
    if model_margin is not None and tier_orientation:
        tier_adjustment = tiers.SHIFT_POINTS["validated" if in_regime else "early"]             * tier_orientation
        model_margin += tier_adjustment

    book_margin = getattr(book, "home_margin", None)
    book_total = getattr(book, "total", None)
    # A timestamp-validated live book quote is the current predictive anchor.
    # CFBD consensus remains the historical benchmark and the fallback.
    reference_margin = book_margin if book_margin is not None else market_margin
    reference_total = book_total if book_total is not None else market_total

    if reference_margin is None:
        published, anchored, market_gap = model_margin, False, None
        forecast_source = "independent_model"
    else:
        market_gap = None if model_margin is None else model_margin - reference_margin
        if market_gap is None:
            published, anchored = reference_margin, True
            forecast_source = "draftkings" if book_margin is not None else "cfbd_consensus"
        else:
            published = reference_margin + lam * market_gap
            anchored = lam < 1.0
            if lam >= 1.0:
                forecast_source = "independent_model"
            elif lam <= 0.0:
                forecast_source = ("draftkings" if book_margin is not None
                                   else "cfbd_consensus")
            else:
                forecast_source = "blended"
    edge, withheld = _edge(market_gap, used_efficiency=used_efficiency, in_regime=in_regime)

    win_p = None if published is None else ratings.win_probability(published)
    independent_projection = totals.project(
        model_margin, home_form, away_form, preseason=preseason_total
    )
    total_weight = _total_model_weight(week) if total_lam is None else total_lam
    if reference_total is None:
        predictive_total = independent_projection.total
        total_basis = independent_projection.basis
        # With no market anchor the independent projection is the entire
        # forecast, regardless of the normal week-specific blend weight.
        total_weight = 1.0 if predictive_total is not None else 0.0
    elif independent_projection.total is None:
        predictive_total = reference_total
        total_basis = ("draftkings" if book_total is not None else forecast_source)
        total_weight = 0.0
    else:
        predictive_total = (reference_total + total_weight
                            * (independent_projection.total - reference_total))
        if total_weight >= 1.0:
            total_basis = "independent_model"
        elif total_weight <= 0.0:
            total_basis = ("draftkings" if book_total is not None else forecast_source)
        else:
            total_basis = f"{forecast_source}_anchored"
    projection = totals.scoreline(
        published,
        predictive_total,
        modelled=independent_projection.modelled,
        basis=total_basis,
    )
    sim_n = simulate.DEFAULT_SIMULATIONS if simulations is None else simulations
    sim_margin = None
    sim_win = None
    if (sim_n > 0 and published is not None and predictive_total is not None
            and projection.home_score is not None):
        summary = simulate.average_outcomes(
            margin=published,
            total=predictive_total,
            n=sim_n,
            seed=simulate.matchup_seed(home, away, season=season, week=week),
        )
        projection = totals.Projection(
            total=predictive_total,
            home_score=summary.home_score,
            away_score=summary.away_score,
            modelled=independent_projection.modelled,
            basis=f"{projection.basis}_sim_mean",
        )
        sim_margin = summary.margin
        sim_win = summary.win_probability
        win_p = summary.win_probability
    else:
        sim_n = 0
    return Forecast(
        home=home, away=away, neutral=neutral,
        raw_model_margin=raw_model_margin,
        model_margin=model_margin, market_margin=market_margin,
        margin=published, win_probability=win_p, edge_points=edge,
        market_gap=market_gap,
        market_anchored=anchored,
        action=auth.action_for(edge, reference_margin is not None),
        authority=auth,
        in_validated_regime=in_regime,
        used_efficiency=used_efficiency,
        model_regime=("full_efficiency" if efficiency_reliability == 1.0
                      else "transition_blend" if efficiency_reliability > 0.0
                      else "ratings_only"),
        preseason_margin=preseason_margin,
        efficiency_margin=efficiency_margin,
        efficiency_reliability=efficiency_reliability,
        edge_withheld_reason=withheld,
        projected_total=projection.total,
        projected_home_score=projection.home_score,
        projected_away_score=projection.away_score,
        total_modelled=independent_projection.modelled,
        total_basis=projection.basis,
        independent_total=independent_projection.total,
        total_model_weight=total_weight,
        forecast_source=forecast_source,
        market_total=market_total,
        book_name=getattr(book, "book_title", None),
        book_margin=book_margin,
        book_total=book_total,
        book_last_update=getattr(book, "last_update", None),
        book_commence_time=getattr(book, "commence_time", None),
        simulations=sim_n,
        simulated_margin=sim_margin,
        simulated_win_probability=sim_win,
        home_field_points=0.0 if neutral else home_field,
        tier_adjustment=tier_adjustment,
    )


# Designations that take a starting quarterback off the field for the model's
# purposes. Questionable stays in: it is close to a coin flip in college and the
# price already carries it.
#
# transfer_portal is not a designation any conference files - it is a departure
# from the program, and it is the only one of these that reaches a bowl, where
# no availability report exists at all (sources/portal.py).
QB_UNAVAILABLE = frozenset({"out", "doubtful", "out_first_half", "transfer_portal"})


def withhold_for_availability(forecast: Forecast, team_status: dict) -> Forecast:
    """Withhold the edge when either usual starting QB is listed unavailable.

    The ratings describe the team with its usual quarterback. Without him the
    model is rating a team that is not taking the field, and unlike the NFL board
    there is no fitted college QB adjustment yet (no report archive before 2024),
    so the honest move is to stop calling the gap an edge - not to guess a size.
    The margin is untouched; only `edge_points` and the action change.
    """
    reasons = []
    for side, school in (("home", forecast.home), ("away", forecast.away)):
        info = (team_status or {}).get(school) or {}
        status = info.get("starting_qb_status")
        if status not in QB_UNAVAILABLE:
            continue
        if status == "transfer_portal":
            entered = info.get("starting_qb_portal_date")
            reasons.append(f"{school} starting QB {info.get('starting_qb')} entered the "
                           f"transfer portal{' on ' + entered[:10] if entered else ''}")
        else:
            # A bowl has no conference report; name the list that has him out.
            bowl = (info.get("report") or {}).get("conference") == "Bowl absences"
            reasons.append(f"{school} starting QB {info.get('starting_qb')} listed "
                           f"{status.replace('_', ' ')} on the "
                           f"{'bowl absence list' if bowl else 'availability report'}")
    if not reasons or forecast.edge_points is None:
        return forecast
    has_price = forecast.book_margin is not None or forecast.market_margin is not None
    return replace(
        forecast,
        edge_points=None,
        edge_withheld_reason="; ".join(reasons),
        action=forecast.authority.action_for(None, has_price),
    )

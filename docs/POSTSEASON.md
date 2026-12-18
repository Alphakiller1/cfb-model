# Bowl and playoff forecasts

The automatic builder selects the postseason starting one day before the first bowl. January retains the season's starting year. Model week 17 maps to CFBD and ESPN postseason week 1; the provider queries and ESPN cache keys keep it separate from September week 1.

Every assigned FBS matchup must match the fresh ESPN postseason scoreboard before publication. Bowl names and neutral-site status are retained. All remaining bracket fixtures travel in `board.json.pending_games` with unique event IDs and `forecast_state: awaiting_matchup`; no score, probability, or market is invented for TBD teams. They render as pending on the producer page and the Chase Analytics Model Center.

Live postseason rebuilds include completed earlier bowl/playoff games in power, efficiency, and player box-score inputs. Unplayed games supply no observed results. The feature receipt records the build-time cutoff; walk-forward defaults remain strictly before the forecast week. Ledger snapshots still require recording before kickoff.

After kickoff, a postseason fixture leaves the active forecast board. Its final score grades the frozen ledger prediction; the model never republishes a new forecast for that game using its own result. Completed fixtures retain their dates and scores in the descriptive slate.

December and January refresh every two hours, alongside the existing schedule. Live lines remain single-book DraftKings, preferring ESPN's named DraftKings quotes; missing markets and unavailable reports retain their existing source states. Existing smoke, freshness, and sportsbook coverage gates remain required.

Quotes explicitly target the same season and postseason week as the schedule. When ESPN's aggregate postseason response omits odds, the client retries its assigned upcoming fixtures on their Eastern calendar dates, using bounded parallel requests and the same named book. It does not query or price unassigned teams.

If the runner's direct ESPN responses still omit all quotes, the final fallback reads the site's independent ESPN market-line proxy (maximum 60-second cache), in groups of at most eight dates. It accepts only the requested book and exact verified event ID/kickoff, labels that source in the build receipt, and never reads prices from a prior model board.

Validation: `python -m pytest -q`, token/core checks, a fresh `scripts/build_current.py` run, `scripts/smoke_site.py`, and `scripts/verify_build.py`.

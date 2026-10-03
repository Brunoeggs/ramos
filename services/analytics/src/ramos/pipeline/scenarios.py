"""Running a scenario against one portfolio, or against several.

**No second return engine.** A historical replay is Phase 2's `analyze()` called
with `window_start` and `window_end` pinned to the scenario's dates. Every figure
it reports — cumulative return, drawdown, worst day, volatility, the wealth path,
the per-security contributions — is the Phase 2 metric of the same name, computed
from the one canonical `PortfolioSeries`. Phase 6 adds a window, a coverage
policy, and a vocabulary for what it means; it adds no arithmetic.

**What a replay claims, exactly.** Not "this portfolio lost 44% in 2008" — the
portfolio did not exist in 2008, and most of its holdings were owned by somebody
else. The claim is: *the composition held today, evaluated over that window, using
each holding's own measured returns, under the stated rebalancing convention.*
The screen says so in those words, because the shorter sentence is the one a
reader will otherwise supply for themselves.

**Coverage, and the one place renormalization happens.** A holding with no history
in the window cannot be replayed. It is not forward-filled, not given a zero
return, not proxied by an index, and not quietly dropped either — dropping it
without adjustment would leave its weight to be read as cash, which asserts that
the unknown part earned exactly nothing.

Instead the covered holdings and the portfolio's cash are re-based onto one, in
the proportion they already stand in, and the result is labelled throughout as the
covered sleeve rather than as the portfolio. That is a renormalization, and §10 of the brief
forbids a *silent* one: it is disclosed in the status, in the coverage block, in a
finding, and on the screen, and below `MINIMUM_GROSS_COVERAGE` no figure is
produced at all. When coverage is complete the rescaling is the identity.

**And a replay can be read against a benchmark, through Phase 3 rather than
through anything new here.** `replay_comparison` pins `pipeline.comparison`'s own
window to the scenario's dates and asks it for the model and the chosen
benchmarks. That reuse is the point: `AlignedComparison` already intersects the
subjects onto one calendar, already re-indexes every wealth path to 1.0 on the
window's first shared day, and already thins every line on one stride so the
lines stay comparable point for point. A second alignment written here would be a
second opinion about which days the comparison covers.

Two things follow from doing it that way, and both are disclosed rather than
smoothed over:

- **The compared window can be shorter than the replayed one.** A benchmark whose
  constituents have less stored history than the model's moves the shared start
  forward, and the payload says so in `window.effective_start` and
  `window.constraining`. The model's *own* scenario figures still come from the
  canonical `HistoricalReplay` over the full window, so the two are not
  interchangeable and the screen labels which is which.
- **Only a historical replay has a time path at all.** An immediate shock has a
  size and no duration; a covariance stress changes risk and never return. So
  `replay_comparison` refuses any other kind by name instead of returning an empty
  series that a caller might draw as a flat line.
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import math
import time
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any
from uuid import UUID

from ramos.analytics.engine import analyze
from ramos.analytics.series import wealth_index
from ramos.config import settings
from ramos.db import analytics as store
from ramos.db import benchmarks as benchmark_store
from ramos.db import portfolios as portfolio_store
from ramos.db import scenarios as scenario_store
from ramos.pipeline.analytics import load_security_inputs
from ramos.pipeline.risk import PortfolioNotFound, build_state
from ramos.pipeline.analytics import build_security_inputs
from ramos.comparison.relative import beta as ols_beta
from ramos.analytics.stats import compound
from ramos.db import risk as risk_store
from ramos.portfolio.types import ConstructionMode, Holding, PortfolioDraft
from ramos.portfolio.view import build_view
from ramos.enrichment import etf
from ramos.scenarios import registry
from ramos.pipeline.analytics import analyze_version
from ramos.scenarios.engine import replay_findings, run_shock, run_stress
from ramos.scenarios.modeled import (
    OBSERVED_SESSION_FLOOR,
    USABLE_COVERAGE_FLOOR,
    LookThrough,
    ModeledStress,
    StressDiagnostic,
    StressProvenance,
    StressWithheld,
    StressedHolding,
    levered_path,
    look_through,
    observed_path,
    overlay,
    path_reconciles,
    provenance_of,
    summarise,
)
from ramos.scenarios.shock import propagate_market_beta
from ramos.scenarios.types import (
    MINIMUM_GROSS_COVERAGE,
    Coverage,
    ExclusionReason,
    HistoricalReplay,
    HoldingCoverage,
    ImmediateShock,
    MoveSource,
    PropagationModel,
    RiskStress,
    ScenarioDefinition,
    ScenarioKind,
    ScenarioRun,
    ScenarioStatus,
    SecurityMove,
    sanitize,
)

log = logging.getLogger(__name__)


# =================================================================== coverage


def _why_uncovered(
    *,
    listed_on: date | None,
    delisted_on: date | None,
    first_stored: date | None,
    last_stored: date | None,
    start: date,
) -> dict[str, Any]:
    """The cause of an absence, claimed only where the evidence supports it.

    Four outcomes, in the order they can be established:

    1. **Not yet listed.** The security's own listing date falls after the window
       opened, so it did not exist to be replayed. This is the only case in which
       "had not yet listed" is a true sentence, and the date is quoted so a reader
       can check it.
    2. **Delisted.** Its `delisting_date` is before the window opened.
    3. **History ends before the window.** It was listed in time, and the series
       Ramos holds stops before the window starts. Deliberately NOT reported as a
       data gap: a series that stops and a security that stopped trading look the
       same from here, and `delisting_date` is populated far less reliably than
       `ipo_date`, so claiming "we are missing this" would be the same kind of
       overclaim this function exists to remove.
    4. **No stored history.** It was listed in time and the history Ramos holds
       begins after the window. THAT one is a gap in this system rather than a
       fact about the security, and the distinction matters because it is fixable
       by ingesting data.
    5. **Undetermined.** No listing date on file. The holding is still excluded;
       the decision never needed a cause. What changes is that no cause is
       invented for it.

    Order matters: the listing tests come first because they are facts about the
    security, and the stored-range tests after, because they are facts about
    Ramos.

    T-Mobile is why this function exists. `ipo_date` 2007-04-19, a GFC window
    opening 2007-10-09, and an earliest stored bar of 2013-05-01: case 3, reported
    for years as case 1.
    """
    if listed_on is not None and listed_on > start:
        return {
            "reason_code": ExclusionReason.NOT_YET_LISTED,
            "reason": (
                f"Listed {listed_on.isoformat()}, after this window opened on "
                f"{start.isoformat()}, so there is nothing to replay."
            ),
        }
    if delisted_on is not None and delisted_on < start:
        return {
            "reason_code": ExclusionReason.DELISTED,
            "reason": (
                f"Delisted {delisted_on.isoformat()}, before this window opened "
                f"on {start.isoformat()}."
            ),
        }
    if listed_on is not None:
        if last_stored is not None and last_stored < start:
            return {
                "reason_code": ExclusionReason.HISTORY_ENDS_BEFORE_WINDOW,
                "reason": (
                    f"Listed {listed_on.isoformat()}, and the last bar held for "
                    f"it is {last_stored.isoformat()}, before this window opened "
                    f"on {start.isoformat()}. Nothing on file says whether it "
                    f"stopped trading or the history simply ends there."
                ),
            }
        held = (
            f" The earliest bar held for it is {first_stored.isoformat()}."
            if first_stored is not None
            else " No price history is stored for it at all."
        )
        return {
            "reason_code": ExclusionReason.NO_STORED_HISTORY,
            "reason": (
                f"Listed {listed_on.isoformat()}, so it was trading over this "
                f"window, but no stored history covers it.{held} This is a gap in "
                f"Ramos's data rather than a fact about the security."
            ),
        }
    return {
        "reason_code": ExclusionReason.UNDETERMINED,
        "reason": (
            "No stored session inside this window, and no listing date on file "
            "to say why. The holding is left out of the figures rather than "
            "given a return it did not have."
        ),
    }


def _coverage(
    conn: Any,
    weights: Mapping[str, float],
    cash: float,
    *,
    start: date,
    end: date,
) -> tuple[Coverage, int]:
    """Which holdings the window can speak for, and how many sessions it holds."""
    stored = scenario_store.window_coverage(conn, weights.keys(), start=start, end=end)
    spine = scenario_store.sessions_in(conn, start=start, end=end)
    # WHY a holding is missing, read from the security master rather than assumed.
    # The coverage decision below does not use this and does not depend on it --
    # `stored` alone still decides covered/uncovered, and the arithmetic is
    # untouched. This only answers "why", which the screen was previously
    # answering on its own with a single guess applied to every case.
    #
    # Only asked when something is actually missing. `_coverage` runs for every
    # subject of every replay -- the model and each benchmark -- and the common
    # case is a fully covered book, where this query's result would be built and
    # never read.
    missing = [t for t in weights if t not in stored]
    evidence = scenario_store.listing_evidence(conn, missing) if missing else {}

    holdings: list[HoldingCoverage] = []
    net_covered = gross_covered = 0.0
    net_total = gross_total = 0.0

    for ticker in sorted(weights):
        weight = weights[ticker]
        net_total += weight
        gross_total += abs(weight)
        found = stored.get(ticker)
        if found is None:
            listed_on, delisted_on, first_stored, last_stored = evidence.get(
                ticker, (None, None, None, None)
            )
            holdings.append(
                HoldingCoverage(
                    ticker=ticker,
                    weight=weight,
                    covered=False,
                    listed_on=listed_on,
                    first_stored=first_stored,
                    last_stored=last_stored,
                    **_why_uncovered(
                        listed_on=listed_on,
                        delisted_on=delisted_on,
                        first_stored=first_stored,
                        last_stored=last_stored,
                        start=start,
                    ),
                )
            )
            continue
        first, last, sessions = found
        # A holding present for only part of the window is still "covered": the
        # engine's own alignment will narrow the effective window and name it as
        # the constraint, which is a more precise report than excluding it here.
        # What is excluded is a holding with nothing in the window at all.
        holdings.append(
            HoldingCoverage(
                ticker=ticker,
                weight=weight,
                covered=True,
                first_session=first,
                last_session=last,
                sessions=sessions,
                reason=(
                    ""
                    if spine and sessions >= spine
                    else f"{sessions} of {spine} sessions in this window."
                ),
            )
        )
        net_covered += weight
        gross_covered += abs(weight)

    return (
        Coverage(
            holdings=tuple(holdings),
            net_covered=net_covered,
            gross_covered=gross_covered,
            net_total=net_total,
            gross_total=gross_total,
            cash_weight=cash,
        ),
        spine,
    )


def _data_fingerprint(days: Sequence[date], columns: Mapping[str, Sequence[float]]) -> str:
    """A hash of the exact return series a replay consumed.

    §50: a config fingerprint records the *methodology* and cannot notice that the
    bars underneath an unchanged window were revised. This one can. It is kept
    strictly separate from `config_hash` because the two answer different
    questions — "was this computed the same way" and "was it computed from the same
    numbers" — and a single hash conflating them would answer neither reliably.

    Deliberately cheap: rounded to 10 decimal places so that a float printed
    differently by two Python builds does not read as revised data, and built from
    the aligned series rather than from raw bars so it covers exactly what was used.
    """
    digest = hashlib.sha256()
    if days:
        digest.update(f"{days[0].isoformat()}|{days[-1].isoformat()}|{len(days)}".encode())
    for ticker in sorted(columns):
        digest.update(b"\x00")
        digest.update(ticker.encode())
        for value in columns[ticker]:
            digest.update(f"{value:.10f}".encode())
    return digest.hexdigest()[:32]


def _names(items: Sequence[str]) -> str:
    """A readable list. Two names get "and"; more get commas and a final "and"."""
    items = list(items)
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _verb(items: Sequence[str]) -> str:
    return "has" if len(items) == 1 else "have"


# ============================================================ historical replay


def replay(
    conn: Any,
    definition: ScenarioDefinition,
    portfolio_id: UUID | str,
    *,
    version_no: int | None = None,
    subject: PortfolioDraft | None = None,
    subject_name: str = "",
) -> HistoricalReplay:
    """One historical replay of one pinned portfolio version, or of any draft.

    `subject` replays a `PortfolioDraft` the caller already holds, skipping the
    portfolio lookup. Everything after it is unchanged, and that is the whole
    point: **a benchmark replayed this way goes through the same coverage
    threshold, the same rescale, the same window and the same `analyze` call as a
    model.** Its line on a scenario chart is therefore the same kind of object as
    the model's line, rather than a second measurement that happens to be drawn
    beside it.

    It exists because a benchmark is not a row in `portfolio`. Phase 3 already
    solved that with `BenchmarkDefinition.as_draft()`, which turns one into an
    ordinary draft; this parameter is the other half of that -- somewhere to put
    the draft. `pipeline.comparison` cannot serve here: it intersects its subjects
    onto the days they *share*, so a model holding an ETF listed in 2024 has an
    empty intersection with 2008 and the chart comes back blank. The scenario
    engine's own policy is the right one for a scenario -- rescale to the covered
    sleeve and disclose it -- and this is how a benchmark gets it too.
    """
    window = definition.window
    if subject is not None:
        record: Mapping[str, Any] = {"name": subject_name or "Benchmark"}
        draft_override: PortfolioDraft | None = subject
    else:
        found = portfolio_store.get_portfolio(
            conn, portfolio_id, version_no=version_no
        )
        if found is None:
            raise PortfolioNotFound(str(portfolio_id))
        record = found
        draft_override = None

    base = HistoricalReplay(
        scenario_key=definition.key,
        portfolio_id=str(portfolio_id),
        portfolio_name=record.get("name") or "Portfolio",
        portfolio_version_no=record.get("version_no"),
        portfolio_version_id=str(record.get("version_id") or "") or None,
        requested_start=window.start if window else None,
        requested_end=window.end if window else None,
        config_hash=definition.config_hash(),
    )

    problem = definition.validate()
    if problem or window is None:
        return dataclasses.replace(
            base,
            status=ScenarioStatus.INVALID_SCENARIO,
            note=problem or "This scenario has no window.",
        )

    draft = (
        draft_override
        if draft_override is not None
        else portfolio_store.as_draft(record)
    )
    if not draft.holdings:
        return dataclasses.replace(
            base,
            status=ScenarioStatus.INSUFFICIENT_HISTORY,
            note="This portfolio version has no holdings to replay.",
        )

    # Weights for the coverage arithmetic.
    #
    # **A share count is not a weight.** Review found that using raw quantities for
    # a share-quantity book made one share of a $2 security count the same as one
    # share of a $2,000 one, so a million penny shares alongside a single
    # six-figure position that has no history in the window reported 99.99%
    # coverage while 99% of the book's actual value was missing. That inverts the
    # entire purpose of the threshold. Quantities are valued at the most recent
    # stored close — deliberately *today's* prices, because coverage asks how much
    # of the book as it stands now the window can speak for, and the holding the
    # window cannot price is precisely the one whose size matters most.
    weights: dict[str, float] = {}
    if draft.construction_mode is ConstructionMode.POSITION_ACTUAL:
        prices = scenario_store.latest_closes(conn, draft.tickers)
        for holding in draft.holdings:
            quantity = float(holding.signed_quantity or 0.0)
            price = prices.get(holding.ticker)
            if price is None:
                # No stored price at all. Its size is unknown, so it is counted at
                # zero rather than at its share count — which would be a number
                # from a different unit — and it will be uncovered anyway.
                weights[holding.ticker] = 0.0
                continue
            weights[holding.ticker] = quantity * price
    else:
        for holding in draft.holdings:
            weights[holding.ticker] = float(holding.signed_weight or 0.0)

    coverage, spine_sessions = _coverage(
        conn, weights, draft.cash, start=window.start, end=window.end
    )
    # One session seeds the return series; the rest are returns.
    expected = max(0, spine_sessions - 1)
    base = dataclasses.replace(base, expected_sessions=expected)
    status = coverage.status()
    if status is ScenarioStatus.INSUFFICIENT_COVERAGE:
        return dataclasses.replace(
            base,
            coverage=coverage,
            status=status,
            note=(
                f"Only {coverage.gross_share * 100:.0f}% of this book's gross "
                f"exposure has history over {window.name}. Below "
                f"{MINIMUM_GROSS_COVERAGE * 100:.0f}% the remaining holdings are not "
                "a useful stand-in for the portfolio, so no figure is reported "
                "rather than a misleading one."
            ),
            findings=replay_findings(
                dataclasses.replace(base, coverage=coverage, status=status)
            ),
        )
    if status is ScenarioStatus.INSUFFICIENT_HISTORY:
        return dataclasses.replace(
            base,
            coverage=coverage,
            status=status,
            note=(
                f"None of this book's holdings has stored history over "
                f"{window.name}."
            ),
        )

    covered = {h.ticker for h in coverage.holdings if h.covered}
    kept = tuple(h for h in draft.holdings if h.ticker in covered)

    # The rescaling. Covered securities are put back on a base of one so the
    # excluded weight is not read as cash earning nothing.
    #
    # **Cash is re-based with them, not held constant.** Dividing by
    # `covered + cash` keeps the covered holdings and the cash in the proportion
    # the investor actually holds them: a book of 50% covered, 30% uncovered and
    # 20% cash becomes 71.4% and 28.6%, still 2.5:1. The alternative -- scaling
    # only the securities so cash keeps its original 20% -- would reallocate the
    # dropped holding's weight into equities alone and describe a sleeve more
    # exposed than anything in the book. Review proposed exactly that, which is
    # why this paragraph now says which of the two is meant.
    #
    # **Net, not gross.** `build_portfolio_series` derives cash as
    # `1 - sum(signed weights)`, so the rescale has to restore *that* identity. An
    # earlier version divided by gross exposure, which for a covered set mixing
    # longs and shorts left the weights summing to something other than one — and
    # the engine then filled the difference with exactly the phantom cash this
    # rescale exists to prevent. Measured on a covered set of +0.65/+0.65/-0.10:
    # gross gave a 14.3% cash position nobody asked for; net gives zero.
    #
    # `draft.cash` is not rescaled here because `_resolve_weights` never reads it
    # in weight mode — the previous line doing so was dead code that looked load
    # bearing. In share mode the engine recomputes weights from quantities over the
    # remaining net asset value, which reaches the same place from the other
    # direction, so only weight mode needs doing by hand.
    if draft.construction_mode is not ConstructionMode.POSITION_ACTUAL:
        if not coverage.complete:
            denominator = math.fsum(
                float(h.signed_weight or 0.0) for h in kept
            ) + float(draft.cash)
            if denominator <= 0.0:
                # Dropping the uncovered holdings has left a sleeve with no
                # positive net value to scale against — a covered remainder that is
                # net short, or nets to nothing. There is no rescaling that makes
                # that sleeve stand in for the book, so no figure is reported.
                return dataclasses.replace(
                    base,
                    coverage=coverage,
                    status=ScenarioStatus.INSUFFICIENT_COVERAGE,
                    note=(
                        "Once the holdings without history over this window are set "
                        "aside, what remains has no positive net value to measure "
                        "against. A return needs something to be a return *of*, so "
                        "no figure is reported."
                    ),
                )
            factor = 1.0 / denominator
            kept = tuple(
                dataclasses.replace(
                    h,
                    target_weight=(
                        None
                        if h.target_weight is None
                        else float(h.target_weight) * factor
                    ),
                )
                for h in kept
            )

    draft = draft.with_holdings(kept)
    if definition.rebalance_override:
        from ramos.portfolio.types import RebalancePolicy

        try:
            draft = dataclasses.replace(
                draft, rebalance_policy=RebalancePolicy(definition.rebalance_override)
            )
        except ValueError:
            return dataclasses.replace(
                base,
                coverage=coverage,
                status=ScenarioStatus.INVALID_SCENARIO,
                note=(
                    f"{definition.rebalance_override!r} is not a rebalancing policy "
                    "this engine implements."
                ),
            )

    facts = portfolio_store.security_facts(conn, draft.tickers)
    view = build_view(draft, facts)
    conventions = settings.conventions
    securities = load_security_inputs(
        conn,
        view,
        return_basis=conventions.return_basis,
        start=window.start,
        end=window.end,
    )
    curve = store.load_risk_free_curve(conn, conventions.risk_free_tenor)

    result = analyze(
        view,
        securities,
        risk_free=curve,
        trading_days_per_year=conventions.trading_days_per_year,
        return_basis=conventions.return_basis,
        risk_free_tenor=conventions.risk_free_tenor,
        risk_free_interpolation=conventions.risk_free_interpolation,
        window_start=window.start,
        window_end=window.end,
        window_spec=definition.key,
        portfolio_version_id=str(record.get("version_id") or "") or None,
        portfolio_version_no=record.get("version_no"),
        basis=record.get("basis") or "simulated",
    )

    if not result.has_series:
        return dataclasses.replace(
            base,
            coverage=coverage,
            status=ScenarioStatus.INSUFFICIENT_HISTORY,
            rebalance_policy=draft.rebalance_policy.value,
            note=(
                result.message
                or "No return series could be built over this window."
            ),
        )

    series = result.series
    drawdown = result.drawdown
    # Phase 2 already builds the wealth path while computing the underwater curve,
    # so it is read rather than rebuilt; `wealth_index` is the same function that
    # produced it and is the fallback if the drawdown family did not run.
    path = (
        list(drawdown.wealth)
        if drawdown is not None and drawdown.wealth
        else wealth_index(series.returns)
    )
    episode = drawdown.worst if drawdown is not None else None

    # Phase 2's Carino-linked contributions, reused rather than recomputed. Their
    # semantic precondition holds here: one portfolio, one window, no benchmark.
    # Marked `DIRECT` because every one of them is measured — there is nothing
    # modelled anywhere in a replay, and the source label is what the screen keys
    # its observed/modelled styling off.
    contributions: list[SecurityMove] = []
    if result.contribution is not None:
        for row in result.contribution.entries:
            contributions.append(
                SecurityMove(
                    ticker=row.ticker,
                    weight=row.average_weight if row.average_weight is not None else 0.0,
                    move=row.own_return,
                    source=MoveSource.DIRECT,
                    contribution=row.contribution,
                    note="Measured over the effective window.",
                )
            )

    warnings: list[str] = []
    if coverage.uncovered:
        warnings.append(
            f"{len(coverage.uncovered)} holding(s) have no history over this window "
            "and are excluded. The remaining holdings are rescaled against the "
            "portfolio's own cash so the excluded weight is not read as cash, and "
            "the figures describe that covered sleeve rather than the whole book."
        )
    if result.window.observations < expected:
        # Two different causes, and they need different sentences. A holding whose
        # history *begins* inside the window shortens it from the front; holdings
        # that merely missed a session each cost one day apiece to the alignment,
        # which keeps only days every holding traded.
        #
        # `result.window.constraining` is not the right source for either: it names
        # every holding tied at the latest start, which for a window all eight
        # holdings span is all eight of them — a true statement that explains
        # nothing, rendered with singular grammar over a list.
        late = [
            h.ticker
            for h in coverage.holdings
            if h.covered and h.first_session and h.first_session > window.start
        ]
        thin = sorted(
            h.ticker
            for h in coverage.holdings
            if h.covered and spine_sessions and h.sessions < spine_sessions
        )
        shortfall = expected - result.window.observations
        if late:
            warnings.append(
                f"The replay starts on {result.window.start.isoformat()} rather than "
                f"{window.start.isoformat()}, because "
                f"{_names(late)} {_verb(late)} no history before then."
            )
        elif thin:
            warnings.append(
                f"{shortfall} session(s) of {expected} are not in the replay: "
                f"{_names(thin)} did not trade on every session of this window, and "
                "a day any holding is missing is dropped rather than filled in."
            )
        else:
            warnings.append(
                f"The replay covers {result.window.observations} of the {expected} "
                "sessions this window holds."
            )

    replay_result = dataclasses.replace(
        base,
        effective_start=result.window.start,
        effective_end=result.window.end,
        sessions=result.window.observations,
        expected_sessions=expected,
        coverage=coverage,
        cumulative_return=result.returns.cumulative.value if result.returns else None,
        max_drawdown=drawdown.max_drawdown.value if drawdown else None,
        peak_to_trough=episode.depth if episode else None,
        trough_day=episode.trough_on if episode else None,
        recovered_on=episode.recovered_on if episode else None,
        worst_day=result.returns.worst_day.value if result.returns else None,
        worst_day_on=result.returns.worst_day_on if result.returns else None,
        best_day=result.returns.best_day.value if result.returns else None,
        best_day_on=result.returns.best_day_on if result.returns else None,
        volatility=result.risk.volatility.value if result.risk else None,
        path=tuple(path),
        path_days=tuple(series.days),
        contributions=tuple(contributions),
        rebalance_policy=draft.rebalance_policy.value,
        status=status,
        warnings=tuple(warnings),
        data_fingerprint=_data_fingerprint(series.days, series.asset_returns),
    )
    return dataclasses.replace(
        replay_result, findings=replay_findings(replay_result)
    )


def replay_benchmark(
    conn: Any,
    definition: ScenarioDefinition,
    benchmark: Any,
) -> HistoricalReplay:
    """One benchmark replayed over one scenario window.

    `benchmark` is a `BenchmarkDefinition` from the Phase 3 registry. It becomes a
    `PortfolioDraft` through the conversion Phase 3 already owns, and then it is an
    ordinary replay: same coverage threshold, same rescale, same window, same
    `analyze`. No arithmetic is added and no second engine is introduced.

    The identity is `benchmark:<key>` rather than a uuid, so a caller keying
    subjects by id cannot collide a benchmark with a portfolio.
    """
    draft = benchmark.as_draft()
    return replay(
        conn,
        definition,
        f"benchmark:{benchmark.key}",
        subject=draft,
        subject_name=benchmark.name,
    )


# ============================================================== modeled stress


def _betas(conn: Any, bundle: Any) -> tuple[dict[str, float | None], str]:
    """Per-security betas against the stamped benchmark, for a market shock.

    Phase 4 already regresses every security individually against the benchmark
    series it loaded; this reuses those numbers rather than fitting new ones, so a
    market shock and the Risk screen's factor table cannot disagree about a
    holding's beta.

    **The map and the label are independent.** An empty map means Phase 4
    produced no per-security regression; the label still names the benchmark,
    because that is a different question and a caller printing it is not
    asserting a beta. `modeled_stress` fills a gap in the map through
    `_measured_betas` and shows the label either way.
    """
    from ramos.risk.factor import factor_split

    # **The label names the benchmark, not the regression**, so it is resolved
    # before anything can refuse. It used to come back empty alongside an empty
    # map -- one value standing for two independent facts, where the benchmark
    # can be perfectly well resolved and named while the regression over it is
    # withheld. `modeled_stress` carries this string onto the result, so an
    # empty one reached the screen: the "Market move" figure's note read
    # ", measured" with nothing in front of the comma, and the withheld page's
    # Driver row went blank about a benchmark the run had resolved.
    #
    # It matters more now than it did. Before `_measured_betas` an empty map
    # meant no modeled rows at all, so the label's one per-row consumer was
    # unreachable; with the fill a book can have modeled rows and no Phase 4
    # split, which is exactly the case this returned nothing for.
    label = bundle.benchmark.name if bundle.benchmark else "the market"
    if not bundle.benchmark_returns:
        return {}, label
    split = factor_split(
        bundle.state,
        list(bundle.benchmark_returns),
        benchmark_label=bundle.benchmark.name if bundle.benchmark else "",
    )
    return {s.ticker: s.beta for s in split.securities}, label



#: How many paired sessions a constituent needs before its beta is used.
#:
#: The same floor `analytics` applies to any ratio built on a mean, and for the
#: same reason: a slope fitted on a handful of days is a number rather than a
#: measurement. A constituent below it is UNRESOLVED, never a beta of one and
#: never a move of zero.
MIN_LOOKTHROUGH_SESSIONS = 60

#: Slack on the usable-coverage comparison, in share terms. Float addition of
#: four ratios does not land on 0.8 exactly.
COVERAGE_EPSILON = 1e-9

#: How far the reassembled driver may sit from the replay's own cumulative
#: return before the scenario path is refused.
#:
#: Looser than `RECONCILIATION_TOLERANCE` on purpose. That one guards an
#: identity -- two expressions that are the same expression -- and 1e-9 is the
#: right size for it. This one compares two compoundings of the same several
#: hundred returns through different call paths, where the ordering of a
#: floating-point product is not guaranteed to be identical; measured here the
#: gap is around 1e-16, and 1e-9 would still be two orders of magnitude of
#: headroom. 1e-7 leaves the check able to catch a genuinely different window
#: -- which is what it is for -- while never firing on arithmetic noise.
DRIVER_TOLERANCE = 1e-7


def _security_inputs(
    conn: Any, tickers: Sequence[str], *, end: date | None = None
) -> dict[str, Any]:
    """Each ticker as Phase 2 sees it: its series, or why there is none.

    **No second return engine.**

    `build_security_inputs` is the function Phase 2, Phase 4 and every benchmark
    already go through, so a constituent's returns are produced by exactly the
    rules a holding's are -- the same adjustment basis, the same dividend
    treatment, the same refusal where the basis is unclassified. One batched
    read for the whole set, as `pipeline.comparison` does.
    """
    wanted = sorted({t.upper() for t in tickers if t})
    if not wanted:
        return {}
    bars = store.load_price_bars(conn, wanted, end=end)
    dividends = store.load_dividends(conn, wanted)
    bases = store.load_adjustment_bases(conn, wanted)
    facts = portfolio_store.security_facts(conn, wanted)
    return build_security_inputs(
        wanted,
        bars=bars,
        dividends=dividends,
        bases=bases,
        facts=facts,
        return_basis=settings.conventions.return_basis,
    )


def _security_series(
    conn: Any, tickers: Sequence[str], *, end: date | None = None
) -> dict[str, Any]:
    """The usable half of `_security_inputs`, which is what most callers want.

    Split rather than duplicated: a caller that has to SAY WHY a security has no
    series needs the input Phase 2 refused, and this one discards it. Two reads
    of the same bars would be two reads; one read with two views is one.
    """
    inputs = _security_inputs(conn, tickers, end=end)
    return {t: i.series for t, i in inputs.items() if i.usable and i.series is not None}


def _window_return(series: Any, start: date, end: date, floor: float) -> tuple[
    float | None, int
]:
    """What this security did over the window, if its own history covers it.

    By DATE, never by position: the sessions are selected on the day itself and
    compounded in calendar order. A series that reaches only part of the window
    returns `None` rather than a return over a shorter period wearing this
    window's name -- which is the defect `OBSERVED_SESSION_FLOOR` exists for one
    layer up, applied here to a constituent.

    **`start` is EXCLUDED, and the strict inequality is the whole of it.** This
    series is built over the security's full stored history, so it carries a
    return dated on the window's first session -- computed from the close
    BEFORE the window, which is a move that happened outside it. Every other
    figure this estimate is assembled from loads bars from `window.start`, so
    its first return falls on the second session: `replay_benchmark`, which
    produces `market_move`, and the level-1 observed pass, which produces the
    returns these are summed beside. Including it here would give an observed
    constituent one extra day that a beta-modeled one does not have, and a
    window opening on a nine-percent fall is where that stops being a rounding
    difference. It also makes the floor exact: `expected` is `spine - 1`, which
    is the count of returns inside a window of `spine` sessions.
    """
    picked = [
        r for day, r in zip(series.days, series.returns) if start < day <= end
    ]
    if not picked or len(picked) < floor:
        return None, len(picked)
    return compound(picked), len(picked)


def _paired_beta(series: Any, benchmark: Mapping[date, float]) -> float | None:
    """One OLS slope against the benchmark, on the days they actually share.

    **Over the security's OWN lifetime, not the scenario window.** A holding
    that listed in 2024 has no observations in 2008 and three years of real ones
    since; those three years are what its sensitivity is measured from. Nothing
    is extrapolated backwards and no price is invented for a day the security
    did not exist.

    Paired on the date, so a session either side has no value and is simply not
    in the regression. Below `MIN_LOOKTHROUGH_SESSIONS` the slope is withheld.
    """
    xs: list[float] = []
    ys: list[float] = []
    for day, r in zip(series.days, series.returns):
        market = benchmark.get(day)
        if market is None:
            continue
        ys.append(r)
        xs.append(market)
    if len(xs) < MIN_LOOKTHROUGH_SESSIONS:
        return None
    return ols_beta(ys, xs)


#: Why a holding has no measured sensitivity, at the grain a reader can act on.
#:
#: Four different repairs hide behind one empty beta, and "no sensitivity could
#: be measured" sends a reader to look for all four. These are appended to the
#: holding's own note, which is the per-row mechanism this product already has
#: -- not a second diagnostics system beside `StressWithheld`, which answers the
#: PAGE's question rather than this one.
BETA_STAGE_NO_HISTORY = (
    "Ramos holds no return series for this holding, so there is nothing to "
    "regress against the market."
)
#: **A quarantined basis is not an absence of history and must not read as
#: one.** `_security_series` returns only the inputs Phase 2 calls usable, so a
#: security with twenty years of bars and an undetermined adjustment basis
#: arrives here looking exactly like one with no bars at all -- and the repair
#: for the first is a reclassification, not more data. Phase 2's own sentence
#: for that security is carried through rather than replaced.
BETA_STAGE_UNUSABLE = "This holding's return series could not be used. %s"
BETA_STAGE_NO_OVERLAP = (
    "This holding and the benchmark share %d sessions of stored history, under "
    "the %d a regression slope is reported from, so its sensitivity is withheld "
    "rather than fitted on too few days."
)
BETA_STAGE_NO_FIT = (
    "A sensitivity could not be fitted for this holding over the %d sessions it "
    "shares with the benchmark."
)
BETA_STAGE_READ_FAILED = (
    "The read that would have measured this holding's sensitivity failed. That "
    "is a fault to be looked into rather than a statement about this holding."
)
#: Keyed on the `StressWithheld` value `_driver` returned, because an empty
#: driver map has four causes and only one of them is "the benchmark has no
#: daily returns". A short window never asked for them; a failed read is a
#: fault rather than a finding. The default is the honest general case: they
#: were not read for this run.
BETA_STAGE_NO_DRIVER = {
    StressWithheld.DRIVER_READ_FAILED.value: (
        "The benchmark's own daily returns could not be read, so nothing could "
        "be measured against them. A failure, not a finding."
    ),
    StressWithheld.DRIVER_WINDOW_TOO_SHORT.value: (
        "This window is too short to drive a path, so the benchmark's daily "
        "returns were never read and no sensitivity was measured against them."
    ),
    StressWithheld.DRIVER_UNRESOLVED.value: (
        "No benchmark is resolved for this book, so there is nothing to measure "
        "this holding's sensitivity against."
    ),
}
BETA_STAGE_NO_DRIVER_DEFAULT = (
    "The benchmark's own daily returns were not read for this run, so no "
    "sensitivity was measured against them."
)


def _measured_betas(
    conn: Any,
    known: Mapping[str, float | None],
    tickers: Sequence[str],
    market: Mapping[date, float],
    *,
    driver_code: str = "",
) -> tuple[dict[str, float | None], dict[str, str], set[str], bool]:
    """Fill in a sensitivity Phase 4 did not produce, by Phase 4's own regression.

    **Phase 4's per-security betas are all-or-nothing, and that is the defect
    this exists for.** `_betas` reads them off `risk.factor.factor_split`, which
    returns `securities=()` -- every beta, gone -- on SEVEN early returns, none
    of which is a statement about any holding in it: a factor series that is not
    on the state's calendar, a shared window under `MIN_DAYS_FOR_FACTOR`, no
    holdings, a benchmark that never moved, a portfolio series with no variance,
    a book whose positions offset to under `MIN_VOLATILITY_FOR_SPLIT`, and a
    portfolio-level slope that could not be computed. `_betas` short-circuits
    before any of them on an eighth: an empty `RiskBundle.benchmark_returns`,
    itself all-or-nothing, since `pipeline.risk._benchmark_series` returns `()`
    if the benchmark lacks a stored observation for ONE session of the
    portfolio's window, or cannot be analysed at all.

    Any one of those eight leaves level 3 with `beta is None` for every holding
    at once -- including holdings carrying years of real post-inception history,
    against a benchmark carrying years of it too. Each then falls to UNAVAILABLE
    and the modeled share is exactly zero, beside a driver the same run has just
    proved complete. Measured here against a real book: with the map emptied,
    nineteen holdings give 33.3% observed, 0.0% modeled, 66.7% unavailable and a
    withheld figure; with the fill, 33.3% observed and 66.7% modeled.

    **No second definition of beta.** `_paired_beta` calls
    `comparison.relative.beta`, which is the identical OLS slope `factor_split`
    runs per security, against the identical benchmark. It is already this
    module's way of measuring a LOOK-THROUGH constituent that did not exist
    during the event; this is that same measurement at the holding grain, which
    is what the waterfall said the modeled level was all along.

    Two things differ from `factor_split`'s number and both are deliberate. The
    WINDOW: `factor_split` regresses over the risk state's own calendar and this
    pairs by date over the security's whole overlap with the benchmark, so the
    two coincide exactly where the calendars do -- measured on a real book, all
    nineteen agree to 0.0 when this is given the state's own days. And the
    FLOOR: `MIN_LOOKTHROUGH_SESSIONS` is equal in value to
    `MIN_DAYS_FOR_FACTOR` but is not the same rule -- that one floors the shared
    window once, this one floors each security's paired days.

    Phase 4's figure therefore WINS wherever it exists -- `known` is never
    overwritten -- so a holding the Risk screen reports a beta for carries that
    beta here, and this only ever fills a gap Phase 4 left.

    Returns the merged map; for each ticker still without one, the stage it
    stopped at; which tickers this measured rather than inherited, so a row can
    say which window its number came from; and whether the read itself failed,
    which the caller must report as a FAULT rather than as an absence.
    """
    filled: dict[str, float | None] = dict(known)
    stage: dict[str, str] = {}
    measured: set[str] = set()

    def _missing(ticker: str) -> bool:
        value = filled.get(ticker)
        return value is None or not math.isfinite(float(value))

    # **Keyed by the caller's own spelling, read by the uppercase one.**
    # `_security_series` normalises its keys and every other map here --
    # `betas`, `observed`, `rebuilt_paths` -- is keyed by the ticker as the
    # risk state carries it. Writing the measured slope back under a
    # normalised key instead would file it where nothing looks for it, and a
    # beta nobody reads is indistinguishable from one that was never measured.
    wanted = {t.upper(): t for t in tickers if t and _missing(t)}
    if not wanted:
        return filled, stage, measured, False
    if not market:
        # `_driver` returns an EMPTY map on the branches that refuse before the
        # benchmark's own history is wanted, and leaves it empty deliberately --
        # populating it there would move the look-through figures. Honoured
        # rather than worked around: no history is read here either, and each
        # holding says which of the four causes applied, from the code `_driver`
        # itself returned.
        reason = BETA_STAGE_NO_DRIVER.get(driver_code, BETA_STAGE_NO_DRIVER_DEFAULT)
        for original in wanted.values():
            stage[original] = reason
        return filled, stage, measured, False
    try:
        # Savepointed for the reason `_driver` and `_lookthrough` are: this runs
        # on the request's connection, and in Postgres one failed statement
        # aborts the whole transaction, so a statement timeout here would
        # surface as `InFailedSqlTransaction` inside somebody else's handler and
        # be reported as something unrelated.
        with conn.transaction():
            inputs = _security_inputs(conn, sorted(wanted))
    except Exception:  # noqa: BLE001 - one level of the hierarchy, never the page
        log.exception("modeled stress: the per-holding sensitivity read failed")
        for original in wanted.values():
            stage[original] = BETA_STAGE_READ_FAILED
        # **Reported as a fault, not as an absence.** The caller turns this into
        # a warning and a code of its own; without it a failed read rendered as
        # "no holding carries a measurable sensitivity", which tells a reader to
        # wait for longer history about a database that did not answer.
        return filled, stage, measured, True
    for key, original in sorted(wanted.items()):
        entry = inputs.get(key)
        if entry is None or not entry.usable or entry.series is None:
            # Phase 2's own sentence, which names the security and the problem,
            # rather than one sentence covering four different repairs.
            detail = getattr(entry, "problem_note", "") if entry else ""
            stage[original] = (
                BETA_STAGE_UNUSABLE % detail.strip()
                if detail and detail.strip()
                else BETA_STAGE_NO_HISTORY
            )
            continue
        column = entry.series
        slope = _paired_beta(column, market)
        if slope is None or not math.isfinite(slope):
            # Counted, not assumed. `_paired_beta` withholds for too few paired
            # sessions and for a slope it could not compute, and a reader who
            # is told "insufficient overlap" about the second one goes looking
            # for history that is already there.
            overlap = sum(1 for day in column.days if day in market)
            stage[original] = (
                BETA_STAGE_NO_OVERLAP % (overlap, MIN_LOOKTHROUGH_SESSIONS)
                if overlap < MIN_LOOKTHROUGH_SESSIONS
                else BETA_STAGE_NO_FIT % overlap
            )
            continue
        filled[original] = float(slope)
        measured.add(original)
    return filled, stage, measured, False


def _benchmark_days(conn: Any, benchmark: Any) -> dict[date, float]:
    """The benchmark's own daily returns over its whole stored history.

    Keyed by day, because every consumer of it pairs by date.

    **One path, for one and for many tickers.** The first version branched: a
    single-ticker benchmark read `_security_series` and a blend went to a second
    function -- which called `load_security_inputs(conn, list(tickers))` when
    that function's second parameter is a `PortfolioView` it immediately reads
    `.holdings` off. `AttributeError` on every blended benchmark, swallowed by
    the look-through pass's own `except`, so every fund would have fallen back
    to beta with nothing on the screen saying so. Two reviewers found it
    independently and neither a test nor a run could have: the default benchmark
    is a single ETF today, so the branch is unreachable until somebody changes
    `DEFAULT_BENCHMARK` to one of the two blends the registry already ships.

    A blend is a portfolio, so it goes through the conversion Phase 3 owns and
    the engine Phase 2 owns -- `as_draft()`, `build_view`, `analyze` -- which is
    exactly what `pipeline.risk._benchmark_series` does and is the only reason
    the factor model's market series is the same kind of object as a
    portfolio's. A single ticker takes the same path; a one-holding draft is a
    one-holding portfolio and needs no special case to stay correct.
    """
    tickers = sorted({t.upper() for t in benchmark.tickers if t})
    if not tickers:
        return {}
    draft = benchmark.as_draft()
    facts = portfolio_store.security_facts(conn, tickers)
    inputs = build_security_inputs(
        tickers,
        bars=store.load_price_bars(conn, tickers),
        dividends=store.load_dividends(conn, tickers),
        bases=store.load_adjustment_bases(conn, tickers),
        facts=facts,
        return_basis=settings.conventions.return_basis,
    )
    result = analyze(
        build_view(draft, facts),
        inputs,
        trading_days_per_year=settings.conventions.trading_days_per_year,
        return_basis=settings.conventions.return_basis,
    )
    if result.series is None:
        return {}
    return dict(zip(result.series.days, result.series.returns))


def _driver(
    conn: Any, bench_replay: Any, benchmark: Any
) -> tuple[
    tuple[date, ...], tuple[float, ...], dict[date, float], str, str
]:
    """The historical event's own market path: one measured return per session.

    This is the thing the whole modeled estimate is carried by, so where it
    comes from matters more than how it is computed.

    **The spine is `replay_benchmark`'s own sessions.** `market_move` -- the
    figure the screen prints as the market move and the figure every holding is
    levered off -- is that replay's cumulative return over exactly these days.
    Taking the spine from anywhere else would let the path cover a window the
    headline was not measured over, which is the mislabelling this codebase has
    had to fix twice already on timeframe fallbacks.

    **The values are the stored returns, looked up BY DATE.** Differencing the
    replay's wealth path would also work arithmetically and was rejected: it
    recovers each return by division and then multiplies them back, so the one
    quantity a reader can check against the headline would be reconstructed
    rather than read. `_benchmark_days` is the same `build_security_inputs` path
    the replay itself went through, so for a session strictly inside the window
    it returns the identical number -- the two differ only on the window's first
    session, which neither includes, because a return there would be computed
    from a close before the window.

    **It fails closed, and every refusal says which one it was.** The first
    version returned a bare empty pair for five different conditions and the
    screen printed one sentence for all of them -- an absence-shaped sentence
    about the window, for what may be a read fault or a reconciliation defect.
    A reviewer was right that the missing-session case in particular is
    actionable: the useful thing to say is WHICH session the benchmark has no
    stored return for, and only the log had it.

    **The read runs in its own savepoint**, and that is not tidiness. It is on
    the REQUEST's connection, beside `_lookthrough`, `replay_comparison` and
    the benchmark availability read. In Postgres one failed statement aborts the
    whole transaction, so a statement timeout here -- caught and turned into an
    empty result exactly as intended -- would leave every later statement
    raising `InFailedSqlTransaction`, each caught by somebody else's handler and
    reported as something unrelated. The reader would be told the published
    compositions could not be read, for a fault in a benchmark series. This
    codebase has shipped that defect once already, in RC16 Part 2.6.1's
    `tickers_with_composition`, and the fix is the same one.

    Returns `(spine, driver, by_day, reason, code)`. `by_day` is handed back
    so the look-through pass can pair its constituents against the same map
    rather than running the benchmark's whole-history analysis a second time
    in the same request. **It is a computational input, not a report**, so a
    branch that refuses before the map is wanted returns it empty rather
    than filling it in for a reader's benefit -- see the short-spine guard.

    `code` is a `StressWithheld` value beside the sentence. The sentence is
    for the reader and the code is for telling two deployments apart, which
    prose cannot do: a missing nineteen years of benchmark history and a
    one-session hole in a window both read as 'the benchmark has no ...'.
    """
    # `bench_replay.path_days` directly rather than through `getattr(..., ())`.
    # A default would turn a renamed attribute into a feature that disables
    # itself permanently while the warning blamed the window -- the quietest
    # possible way to lose a chart.
    spine = tuple(bench_replay.path_days or ())
    target = bench_replay.cumulative_return
    if benchmark is None:
        return (), (), {}, (
            "This book has no resolved benchmark to drive a path."
        ), StressWithheld.DRIVER_UNRESOLVED.value
    if target is None:
        return (), (), {}, (
            "The benchmark has no measured move over this window to drive a "
            "path with."
        ), StressWithheld.DRIVER_HISTORY_UNAVAILABLE.value
    # A single session is a point, not a path, and `_stress_chart` would drop it
    # with nothing said. Refused here so the reason reaches the reader.
    #
    # **It returns an EMPTY map, and that is load-bearing rather than
    # tidy.** RC16.1.2 briefly read `by_day` above this guard so the
    # caller could report the driver's own first and last stored day on
    # this branch. `market_days` is passed to `_lookthrough`, which does
    # `market = dict(market_days)` and then runs `_paired_beta` over it --
    # so populating it here turns a constituent that was correctly
    # unmeasurable into `slope * market_move`, moving the look-through
    # figures, the represented share and possibly the 80% gate for a
    # one-session window. A diagnostic that changes a number is not a
    # diagnostic. The caller reads the bounds through `_driver_bounds`
    # instead, which touches nothing.
    if len(spine) < 2:
        return (), (), {}, (
            f"This window holds {len(spine)} benchmark session(s), which is not "
            "enough to draw a series through."
        ), StressWithheld.DRIVER_WINDOW_TOO_SHORT.value
    try:
        with conn.transaction():
            by_day = _benchmark_days(conn, benchmark)
    except Exception:  # noqa: BLE001 - the headline survives; the chart does not
        log.exception("modeled stress: the driver series could not be read")
        return (), (), {}, (
            "The benchmark's own daily returns could not be read. This is a "
            "failure rather than a finding: it says nothing about what the "
            "market did over this window."
        ), StressWithheld.DRIVER_READ_FAILED.value
    values: list[float] = []
    for day in spine:
        move = by_day.get(day)
        if move is None or not math.isfinite(move):
            log.info(
                "modeled stress: no stored benchmark return for %s, so no "
                "scenario path is drawn",
                day,
            )
            return (), (), by_day, (
                f"The benchmark has no stored return for {day.isoformat()}, "
                "one of this window's own sessions, so the market path has a "
                "hole in it. A hole in the driver is a hole in every modeled "
                "holding at once, and is not filled in."
            ), StressWithheld.DRIVER_PATH_INCOMPLETE.value
        values.append(float(move))
    rebuilt = compound(values)
    if not math.isfinite(rebuilt) or abs(rebuilt - target) > DRIVER_TOLERANCE:
        log.warning(
            "modeled stress: the driver compounds to %r against a measured "
            "market move of %r, so no scenario path is drawn",
            rebuilt,
            target,
        )
        return (), (), by_day, (
            "The benchmark's daily returns do not compound back to its own "
            "measured move over this window, so the two disagree about what "
            "the market did and no path is drawn from either. A blended "
            "benchmark whose weights drift can reach this."
        ), StressWithheld.DRIVER_COMPOUNDING_MISMATCH.value
    return spine, tuple(values), by_day, "", ""


def _driver_bounds(
    conn: Any, benchmark: Any
) -> tuple[date | None, date | None, bool]:
    """The first and last day the driver has a stored return for.

    **Only ever called on a refusal.** It costs one benchmark analysis, which
    is why it is not folded into the success path: there `_driver` has already
    read the same map and the bounds come off it for free.

    It exists for one question, and it is the question this whole closure pass
    is about: *does this deployment hold enough benchmark history to model
    2008 at all?* A screen that says "no measured market move over the global
    financial crisis" is true and answers nothing -- the reader cannot tell a
    missing nineteen years of SPY from a scenario Ramos got wrong. Two dates
    settle it without anybody opening a database.

    Runs inside its own savepoint, because a diagnostic that can abort the
    caller's transaction is worse than no diagnostic: this is on the
    request's connection beside every other read in the section.

    Returns `(first, last, failed)`. **The third value is the point.**
    Without it a read that RAISED and a benchmark with no stored history
    at all both come back as two `None`s, render as two dashes, and sit
    under a sentence telling the operator to go and load price data --
    which is right for one of them and sends the other to fix something
    that is not broken.
    """
    if benchmark is None:
        return None, None, False
    try:
        with conn.transaction():
            by_day = _benchmark_days(conn, benchmark)
    except Exception:  # noqa: BLE001 - a diagnostic never costs the section
        # `exception`, not `warning`: this is the read whose failure the
        # flag above exists to report, so the trace belongs in the log
        # where somebody can act on it.
        log.exception("modeled stress: driver bounds could not be read")
        return None, None, True
    if not by_day:
        return None, None, False
    return min(by_day), max(by_day), False


def _lookthrough(
    conn: Any,
    candidates: Sequence[str],
    *,
    start: date,
    end: date,
    session_floor: float,
    market_move: float,
    benchmark: Any,
    spine: Sequence[date] = (),
    driver: Sequence[float] = (),
    market_days: Mapping[date, float] | None = None,
) -> dict[str, LookThrough]:
    """Rebuild each candidate fund from its own published composition.

    **Level 2 of the provenance hierarchy, and it is only reached where level 1
    could not be.** A fund with real stored history over the window keeps that
    history; this is for the fund that did not exist yet, or had not listed, and
    whose constituents largely did.

    Each constituent is resolved by exactly the two rules a top-level holding is:

      1. its own stored returns over the window, compounded, where its history
         covers the window -- OBSERVED, at the constituent grain;
      2. otherwise `beta * market_move`, with beta an OLS slope of that
         constituent against the SAME benchmark whose measured move is being
         carried, fitted over the constituent's own real post-inception history.

    A constituent that reaches neither resolves to nothing, and
    `modeled.look_through` refuses the whole fund if too little of it resolves.

    **The composition is today's and the arithmetic cannot pretend otherwise.**
    `etf_holding` accumulates snapshots but nothing in this database holds a
    2008 constituent list for a fund that listed in 2024, so what this produces
    is what a basket like the one the fund holds NOW would have done. That is a
    different claim from the fund's historical performance, it is labelled
    `LOOKTHROUGH` rather than `OBSERVED` for exactly that reason, and the note
    on every such holding says so in words.
    """
    out: dict[str, LookThrough] = {}
    if not candidates or benchmark is None:
        return out

    # **Every read below is inside ONE savepoint, and that is not tidiness.**
    #
    # These run on the REQUEST's connection, beside `replay_comparison` and the
    # benchmark availability read that follow them in `scenarios_screen`. In
    # Postgres a single failed statement aborts the whole transaction, so a
    # statement timeout here -- caught and turned into an empty result by the
    # `except` below, exactly as intended -- would leave every LATER statement
    # on that connection raising `InFailedSqlTransaction`, each caught by
    # somebody else's handler and reported as something unrelated. The reader
    # would be told the benchmark comparison could not be built, for a fault in
    # a fund's composition. This codebase has already shipped that defect once,
    # in RC16 Part 2.6.1's `tickers_with_composition`, and the fix is the same
    # one: roll the failure back locally and leave the caller's transaction
    # usable.
    try:
        with conn.transaction():
            return _rebuild(
                conn,
                candidates,
                start=start,
                end=end,
                session_floor=session_floor,
                market_move=market_move,
                benchmark=benchmark,
                spine=spine,
                driver=driver,
                market_days=market_days,
            )
    except Exception:  # noqa: BLE001 - one level of the hierarchy, never the page
        log.exception("look-through: the composition pass failed")
        # **Named, not silent.** A lost rebuild drops those holdings to level 3
        # or 4, which changes the coverage figures and can push the whole
        # estimate under the usable floor. `LOOKTHROUGH_FAILED` is the sentinel
        # the caller turns into a warning, so a reader is told the rebuild was
        # lost rather than being shown a thinner result with no explanation.
        return {LOOKTHROUGH_FAILED: LookThrough(
            ticker=LOOKTHROUGH_FAILED,
            move=None,
            resolved=0.0,
            disclosed=0.0,
            constituents=0,
            reason=(
                "The published compositions could not be read, so no fund was "
                "rebuilt from its holdings. Every fund below is estimated from "
                "its own sensitivity instead, or is unavailable. This is a "
                "failure rather than a finding: it does not mean these funds "
                "have no composition."
            ),
        )}


#: The key `_lookthrough` returns a failure under. Not a ticker -- a ticker is
#: what every other key is, and a sentinel that could collide with one is a
#: fund silently acquiring somebody else's refusal.
LOOKTHROUGH_FAILED = "*"


def _rebuild(
    conn: Any,
    candidates: Sequence[str],
    *,
    start: date,
    end: date,
    session_floor: float,
    market_move: float,
    benchmark: Any,
    spine: Sequence[date] = (),
    driver: Sequence[float] = (),
    market_days: Mapping[date, float] | None = None,
) -> dict[str, LookThrough]:
    """The look-through pass proper. Runs inside `_lookthrough`'s savepoint.

    **With a spine, every constituent resolves to a PATH and its move is that
    path's end.** The fund's own path is then the resolved-weight overlay of its
    constituents', rescaled by `resolved` exactly as `look_through` rescales the
    single-period move -- so the rebuilt fund's line ends where the rebuilt
    fund's figure says it does, by the same expression rather than by agreement
    between two.

    Deriving each constituent's move FROM its path is the whole of what keeps
    that true. Computing the move one way and the path another is how the two
    come apart, and a fund whose line disagreed with its figure would be
    indistinguishable from one that agreed.

    Without a spine -- no stored driver, or a driver that would not reconcile --
    this is RC16.1's single-period arithmetic, unchanged, and no fund gets a
    path. The headline survives a chart that cannot be drawn.
    """
    paths_of: dict[str, tuple[float, ...]] = {}
    path_mode = bool(spine) and bool(driver) and len(spine) == len(driver)
    path_floor = len(spine) * OBSERVED_SESSION_FLOOR if path_mode else 0.0
    out: dict[str, LookThrough] = {}
    compositions: dict[str, dict[str, Any]] = {}
    for ticker in candidates:
        snapshot = risk_store.preferred_snapshot(conn, ticker)
        if snapshot and snapshot.get("constituents"):
            compositions[ticker] = snapshot
    if not compositions:
        return out

    # **Every weighted row, including the ones with no usable ticker.**
    #
    # The investable rows are what gets PRICED; the rest -- cash, a bill with
    # no symbol, a currency line -- are what the fund is still made of. Dropping
    # them from the denominator was a review finding and a real one: a fund 60%
    # in unsymbolled bills would have read as 100% published and 100% resolved,
    # and the floors that exist to stop a rescale asserting something could
    # never have fired on it. They are carried with a move of `None`, so they
    # count as published and unresolved, which is what they are.
    universe = {
        str(row.get("key") or "").upper()
        for snapshot in compositions.values()
        for row in snapshot["constituents"]
        if row.get("key") and row.get("weight") is not None
    }
    if not universe:
        return out

    # **Narrowed to what the security master actually knows, before the bars.**
    # Most of a broad fund's constituents are not securities this deployment
    # holds -- SPY publishes 250 names against a master of about thirty -- and
    # `build_security_inputs` would answer `unknown_ticker` for every one of
    # them after `load_price_bars` had already been asked for their history.
    known = portfolio_store.security_facts(conn, sorted(universe))
    wanted = sorted(t for t in universe if getattr(known.get(t), "known", False))

    series = _security_series(conn, wanted) if wanted else {}
    # The driver already ran the benchmark's whole-history analysis for this
    # request. Reusing its map rather than repeating that analysis is the one
    # batching change in this pass, and it changes no figure: the two calls
    # return the same mapping for the same benchmark on the same connection.
    if market_days is not None:
        market = dict(market_days)
    else:
        market = _benchmark_days(conn, benchmark) if wanted else {}

    moves: dict[str, float | None] = {}
    measured: set[str] = set()
    for ticker in wanted:
        column = series.get(ticker)
        if column is None:
            moves[ticker] = None
            continue
        if path_mode:
            walked, seen = observed_path(spine, column.days, column.returns)
            if seen >= path_floor:
                paths_of[ticker] = walked
                moves[ticker] = walked[-1] - 1.0
                measured.add(ticker)
                continue
            slope = _paired_beta(column, market) if market else None
            levered = (
                levered_path(driver, float(slope)) if slope is not None else None
            )
            # **Never zero for an unmeasurable constituent**, and never a
            # levered path that wiped out. A beta of zero asserts the security
            # is uncorrelated with the market, which is a strong claim and
            # usually a false one; a path that passed through a total loss is
            # arithmetic about a position that no longer exists. Both are
            # absences and are carried as one.
            if levered is None:
                moves[ticker] = None
                continue
            paths_of[ticker] = levered
            moves[ticker] = levered[-1] - 1.0
            continue
        observed, _sessions = _window_return(column, start, end, session_floor)
        if observed is not None:
            moves[ticker] = observed
            measured.add(ticker)
            continue
        slope = _paired_beta(column, market) if market else None
        # **Never zero for an unmeasurable constituent.** A beta of zero asserts
        # the security is uncorrelated with the market, which is a strong claim
        # and usually a false one; the absence of a slope is a different
        # statement and is carried as one.
        moves[ticker] = None if slope is None else slope * market_move

    for ticker, snapshot in compositions.items():
        pairs: list[tuple[float, float | None]] = []
        observed_count = 0
        for row in snapshot["constituents"]:
            weight = row.get("weight")
            if weight is None:
                continue
            key = str(row.get("key") or "").upper()
            move = moves.get(key) if key else None
            if move is not None and key in measured:
                observed_count += 1
            pairs.append((float(weight), move))
        disclosed = snapshot.get("disclosed_weight")
        result = look_through(
            ticker,
            pairs,
            disclosed=float(disclosed) if disclosed else None,
            observed=observed_count,
        )
        # The fund's own line, on the same resolved set and the same scale the
        # figure was computed on. Every resolved constituent must have a path or
        # the fund gets none: a basket missing one of its own members for part
        # of the window is not that basket, and the endpoint would no longer be
        # the figure printed beside it.
        if result.move is not None and path_mode and result.resolved > 0.0:
            parts = [
                (float(w) / result.resolved, paths_of[key])
                for w, key in (
                    (row.get("weight"), str(row.get("key") or "").upper())
                    for row in snapshot["constituents"]
                )
                if w is not None and key in paths_of
            ]
            resolved_members = sum(
                1
                for row in snapshot["constituents"]
                if row.get("weight") is not None
                and moves.get(str(row.get("key") or "").upper()) is not None
            )
            if len(parts) == resolved_members:
                result = dataclasses.replace(
                    result, path=overlay(parts, len(spine))
                )
            else:
                # **The rebuild is withdrawn, not quietly left without a line.**
                #
                # Two reviewers found this independently. Keeping `move` while
                # dropping `path` left the fund out of `rebuilt_paths`, so level
                # 3 levered it by its own beta -- and `_tag`, which keyed off
                # `rebuild.move`, still labelled the row LOOKTHROUGH and still
                # printed "Rebuilt from N of this fund's published holdings"
                # over a single-beta number. A modeled figure wearing an
                # observed-composition label is exactly the provenance lie this
                # hierarchy exists to prevent, and it would also have inflated
                # `lookthrough_share` against the 80% usable floor with weight
                # that contributed nothing.
                #
                # So a fund that cannot be drawn is not rebuilt at all: it takes
                # the ordinary refusal route, falls to its own sensitivity, and
                # says why.
                log.info(
                    "look-through: %s resolved %s of %s constituents to a path, "
                    "so its rebuild is withdrawn",
                    ticker,
                    len(parts),
                    resolved_members,
                )
                result = dataclasses.replace(
                    result,
                    move=None,
                    path=(),
                    reason=(
                        f"{ticker}'s published holdings could not all be "
                        "followed session by session over this window, so a "
                        "rebuild would not have produced a line that agrees "
                        "with its own figure. It is estimated from its own "
                        "sensitivity instead."
                    ),
                )
        out[ticker] = result
    return out


def modeled_stress(
    conn: Any,
    definition: ScenarioDefinition,
    portfolio_id: UUID | str,
    *,
    version_no: int | None = None,
) -> ModeledStress:
    """Today's book against a historical environment. **Modeled, never observed.**

    See `ramos.scenarios.modeled` for the methodology and for why this is a
    separate product from `replay` rather than a relaxation of it. Nothing here
    changes `replay`, its coverage threshold or its refusal.

    **Every input is something this system already measures.**

      - the weights are the ones the book carries today, off the current
        `RiskState`, and are never rescaled;
      - the market move is the benchmark's OWN observed total return over the
        window, through `replay_benchmark` -- the same Phase 2 path as every
        other benchmark figure;
      - the betas are Phase 4's own regressions of each security against that
        same benchmark over its real post-inception history, through `_betas`,
        which is what the market-beta shock already uses;
      - a holding with real history over the window keeps it, as an override,
        so it enters the model observed rather than estimated.

    **The benchmark is `bundle.benchmark` and that is load-bearing.** The betas
    and the market move have to be against the SAME index or the product
    `beta * move` is a slope from one regression applied to a different
    regressor. Taking both from the bundle makes that true by construction
    rather than by two call sites agreeing.
    """
    window = definition.window
    base = ModeledStress(
        scenario_key=definition.key,
        scenario_name=(window.name if window else definition.key),
        start=window.start if window else None,
        end=window.end if window else None,
    )
    problem = definition.validate()
    if problem or window is None:
        return dataclasses.replace(
            base,
            status=ScenarioStatus.INVALID_SCENARIO,
            note=problem or "This scenario has no window.",
            chart_withheld_code=StressWithheld.INVALID_SCENARIO.value,
        )

    record = portfolio_store.get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        raise PortfolioNotFound(str(portfolio_id))
    base = dataclasses.replace(
        base, portfolio_name=record.get("name") or "Portfolio"
    )
    draft = portfolio_store.as_draft(record)
    if not draft.holdings:
        return dataclasses.replace(
            base,
            status=ScenarioStatus.INSUFFICIENT_HISTORY,
            note="This portfolio version has no holdings to stress.",
            chart_withheld_code=StressWithheld.NO_HOLDINGS.value,
        )

    try:
        bundle = build_state(conn, str(portfolio_id), version_no=version_no)
    except Exception as exc:  # noqa: BLE001 - one section, never the page
        log.warning("modeled stress: risk state failed for %s: %s", portfolio_id, exc)
        return dataclasses.replace(
            base,
            status=ScenarioStatus.INSUFFICIENT_HISTORY,
            note=(
                "This book's risk model could not be built, so no sensitivity "
                "could be measured for any holding."
            ),
            chart_withheld_code=StressWithheld.RISK_MODEL_FAILED.value,
        )
    state = bundle.state
    if state is None or not state.tickers:
        return dataclasses.replace(
            base,
            status=ScenarioStatus.INSUFFICIENT_HISTORY,
            note=(
                "This book has no usable return history, so no holding's "
                "sensitivity to the market could be estimated."
            ),
            chart_withheld_code=(
                StressWithheld.RISK_MODEL_UNAVAILABLE.value
            ),
        )

    betas, benchmark_label = _betas(conn, bundle)
    benchmark = getattr(bundle, "benchmark", None)
    if benchmark is None:
        return dataclasses.replace(
            base,
            status=ScenarioStatus.INSUFFICIENT_HISTORY,
            note=(
                "No benchmark is resolved for this book, so there is no measured "
                "market move to carry to its holdings."
            ),
            chart_withheld_code=StressWithheld.DRIVER_UNRESOLVED.value,
        )

    bench_replay = replay_benchmark(conn, definition, benchmark)
    market_move = bench_replay.cumulative_return
    if market_move is None:
        # **The branch a deployment without deep benchmark history lands
        # on, and the one the sentence alone cannot diagnose.** "No stored
        # history over the global financial crisis" is true whether the
        # series begins in 2006 and has a gap, begins in 2015, or was
        # never loaded -- three different repairs. The driver's own first
        # and last stored day separate them, and are read here rather than
        # left to a database somebody may not have.
        first, last, bounds_failed = _driver_bounds(conn, benchmark)
        return dataclasses.replace(
            base,
            benchmark_label=benchmark_label,
            status=ScenarioStatus.INSUFFICIENT_HISTORY,
            note=(
                f"{benchmark_label or 'The benchmark'} has no stored history over "
                f"{window.name}, so there is no measured market move to model "
                "anything against. Nothing is assumed in its place."
            ),
            chart_withheld_code=(
                StressWithheld.DRIVER_HISTORY_UNAVAILABLE.value
            ),
            diagnostic=StressDiagnostic(
                # `window_sessions` is deliberately left unset. The
                # coverage pass has not run at this point, so this
                # refusal has not measured the window and must not
                # print a zero that reads as having measured it.
                driver_sessions=len(bench_replay.path_days or ()),
                driver_first=first,
                driver_last=last,
                driver_bounds_failed=bounds_failed,
            ),
        )

    # --- who has real history over the window, and what did it do?
    weights: dict[str, float] = {}
    if draft.construction_mode is ConstructionMode.POSITION_ACTUAL:
        prices = scenario_store.latest_closes(conn, draft.tickers)
        for holding in draft.holdings:
            price = prices.get(holding.ticker)
            weights[holding.ticker] = (
                float(holding.signed_quantity or 0.0) * price if price else 0.0
            )
    else:
        for holding in draft.holdings:
            weights[holding.ticker] = float(holding.signed_weight or 0.0)

    coverage, spine_sessions = _coverage(
        conn, weights, draft.cash, start=window.start, end=window.end
    )
    # **Covered is not the same question as observable, and conflating them was
    # the worst defect in the first version of this function.**
    #
    # `Coverage` marks a holding covered when it has any stored bar inside the
    # window, which is right for its own purpose -- deciding whether a replay can
    # speak for the book. It is not enough to call a holding's return OBSERVED
    # over that window: `analyze_version` intersects the calendars of everything
    # it is given, so one holding that listed near the window's close drags every
    # other holding's "observed" return down to those few sessions, and the
    # result was then summed beside modeled holdings carrying the benchmark's
    # move over the whole window.
    #
    # So a holding joins the observed set only if its OWN history covers the
    # window, and the pass is checked against the window afterwards as well.
    expected = max(0, spine_sessions - 1)
    floor = expected * OBSERVED_SESSION_FLOOR
    observable = frozenset(
        h.ticker
        for h in coverage.holdings
        if h.covered and expected > 0 and h.sessions >= floor
    )
    # How many of the window's sessions each holding's OWN history covers, kept
    # so the holding table can show the evidence behind an observed row rather
    # than asserting one. Read from the coverage pass, which is the thing that
    # counted them.
    observed_sessions_by = {h.ticker: int(h.sessions) for h in coverage.holdings}
    uncovered = frozenset(
        h.ticker for h in coverage.holdings if h.ticker not in observable
    )
    # --- the event's own market path, and whether a scenario path is possible.
    #
    # Everything below branches on `path_mode`. With a driver, every holding
    # resolves session by session and its move is the end of its own line; with
    # none, this is RC16.1's single-period arithmetic exactly as it shipped. The
    # fallback is deliberate rather than defensive: a chart that cannot be drawn
    # must not take the headline with it.
    spine, driver, market_days, no_path_because, driver_code = _driver(
        conn, bench_replay, benchmark
    )
    path_mode = bool(spine) and bool(driver)
    path_floor = len(spine) * OBSERVED_SESSION_FLOOR if path_mode else 0.0

    # **In path mode the driver's own sessions are the denominator, and that
    # corrects a defect rather than relaxing a rule.**
    #
    # `observable` measures each holding against `scenario_store.sessions_in`,
    # which counts the distinct dates `price_bar` holds for the window across
    # EVERY security in the database -- not the sessions this window actually
    # traded. Any security whose stored history carries dates the market did not
    # trade inflates it for everybody. This deployment has exactly that: the
    # comparison fixtures carry a bar on every calendar day, weekends included,
    # which is already recorded in CLAUDE.md as the reason SPY legitimately
    # lacks 279 of 899 "sessions" on those books.
    #
    # Measured here on the COVID window: `sessions_in` returns 34 against the 23
    # sessions the benchmark actually traded, so the floor came out at 31.35 and
    # every holding -- each with a complete 24 of 24 -- was refused as
    # insufficiently observed. MODEL 1 reported 0% observed and 100% modeled for
    # a book whose holdings all existed and all have stored prices throughout.
    # Correct history was being thrown away and replaced with a beta estimate.
    #
    # The driver spine is the window's sessions by definition: it is the
    # benchmark's own measured trading days, and it is the calendar every
    # modeled holding is levered along. Measuring observed coverage against
    # anything else compares two different windows. The FLOOR is unchanged --
    # `OBSERVED_SESSION_FLOOR` still has to be cleared, and a holding that
    # cannot still falls to its sensitivity -- only the denominator is now the
    # window rather than the database.
    #
    # The candidate set is every holding with any stored bar inside the window,
    # which is what `covered` means, and `observed_path` then counts what it
    # actually found. Nothing is admitted on the strength of being a candidate.
    # **Intersected with the risk state, and that is load-bearing.** Only a
    # holding `propagate_market_beta` walks can carry a contribution into
    # `impact`, so only such a holding may carry a path into the overlay. See
    # the note on the overlay itself.
    spine_candidates = frozenset(
        h.ticker for h in coverage.holdings if h.covered
    ) & frozenset(state.tickers)

    observed: dict[str, float] = {}
    observed_paths: dict[str, tuple[float, ...]] = {}
    observed_window = None
    columns_failed = False
    demoted: list[str] = []
    if path_mode and spine_candidates:
        # **The holding's own stored returns, walked along the event's sessions.**
        #
        # `_security_series` is the canonical `build_security_inputs` path --
        # the same adjustment basis, the same dividend treatment, the same
        # refusal on an unclassified basis that Phase 2 applies -- so this is
        # not a second return engine; it is the one engine asked for columns
        # instead of for a portfolio.
        #
        # It also replaces a whole second `analyze_version` of the book, which
        # is the one performance change in this pass and is a removal rather
        # than a cache.
        # Savepointed for the reason `_driver` and `_lookthrough` are: this runs
        # on the request's connection, and a failed statement left unrolled-back
        # makes every later one raise for a cause nobody can trace back here.
        try:
            with conn.transaction():
                columns = _security_series(
                    conn, sorted(spine_candidates), end=window.end
                )
        except Exception as exc:  # noqa: BLE001 - every holding falls to beta
            log.warning("modeled stress: observed columns failed: %s", exc)
            columns = {}
            # **A failure, not an absence**, and the distinction is the whole
            # point. Without this the reader is told the book's holdings "could
            # not be measured over this window" -- a sentence about insufficient
            # history -- when what happened is that a read failed and every
            # holding was silently demoted to a beta estimate, which materially
            # changes the headline.
            columns_failed = True
        for ticker in sorted(spine_candidates):
            column = columns.get(ticker)
            if column is None:
                continue
            walked, seen = observed_path(spine, column.days, column.returns)
            if not walked or seen < path_floor:
                # Covered the window by the coverage pass's own test and not by
                # this one. It is not observed over these sessions, so it drops
                # to its sensitivity rather than being relabelled.
                #
                # **Named, because only logging it leaves the row
                # inexplicable.** A holding with 19 of 23 sessions stored
                # otherwise appears as a pure beta estimate, with no evidence
                # column and nothing saying why its real history was not used.
                log.info(
                    "modeled stress: %s has %s of %s driver sessions, so it is "
                    "estimated rather than observed",
                    ticker,
                    seen,
                    len(spine),
                )
                demoted.append(ticker)
                observed_sessions_by[ticker] = seen
                continue
            observed_paths[ticker] = walked
            observed[ticker] = walked[-1] - 1.0
            observed_sessions_by[ticker] = seen
    elif observable:
        # **`omit` renormalises the subset's weights and that is harmless here.**
        # The only field read back is `own_return`, which is that security's own
        # compounded column and reads no weight vector -- the guarantee
        # `pipeline.export._reduced_risk` already rests on and measures. Without
        # `omit` the alignment intersects to nothing, because a holding with no
        # bar inside the window empties the shared calendar.
        try:
            reduced = analyze_version(
                conn,
                portfolio_id,
                version_no=version_no,
                start=window.start,
                end=window.end,
                omit=uncovered,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("modeled stress: observed pass failed: %s", exc)
            reduced = None
        if reduced is not None:
            # The second guard. Even with every contributor covering the window
            # individually, the intersection can come up short -- a holiday one
            # of them does not trade, a vendor gap. If what was measured does not
            # reach the window, the values are not returns over this scenario and
            # are refused rather than relabelled.
            measured = getattr(reduced, "window", None)
            reaches = (
                measured is not None
                and measured.observations >= floor
                and expected > 0
            )
            if reaches:
                observed_window = measured
                for holding in reduced.holdings:
                    if holding.own_return is not None:
                        observed[holding.ticker] = float(holding.own_return)
            else:
                log.info(
                    "modeled stress: observed pass covered %s of %s sessions for "
                    "%s, so every holding is estimated instead",
                    getattr(measured, "observations", 0),
                    expected,
                    portfolio_id,
                )

    # --- LEVEL 2. A fund with no history of its own, rebuilt from its holdings.
    #
    # Only for holdings level 1 could not answer, and only for securities typed
    # as funds -- an ordinary share has no composition and asking for one is a
    # query per holding that can only ever come back empty. `is_fund_candidate`
    # is the same predicate the master Bloomberg workbook uses to decide which
    # securities to request a composition FOR, so the set this looks through is
    # by construction the set Ramos has compositions for.
    lookthrough: dict[str, LookThrough] = {}
    candidates: list[str] = []
    try:
        facts = portfolio_store.security_facts(conn, list(state.tickers))
        candidates = [
            ticker
            for ticker in state.tickers
            if ticker not in observed
            and etf.is_fund_candidate(getattr(facts.get(ticker), "asset_type", None))
        ]
        lookthrough = _lookthrough(
            conn,
            candidates,
            start=window.start,
            end=window.end,
            session_floor=floor,
            market_move=market_move,
            benchmark=benchmark,
            spine=spine,
            driver=driver,
            market_days=market_days,
        )
    except Exception:  # noqa: BLE001 - one level of the hierarchy, never the page
        # Only a fault building the CANDIDATE list can reach here; the pass
        # itself has its own savepoint and returns the sentinel rather than
        # raising. Either way the reader is told, below.
        log.exception("modeled stress: look-through pass failed for %s", portfolio_id)
        lookthrough = {LOOKTHROUGH_FAILED: LookThrough(
            ticker=LOOKTHROUGH_FAILED,
            move=None,
            resolved=0.0,
            disclosed=0.0,
            constituents=0,
            reason=(
                "The published compositions could not be read, so no fund was "
                "rebuilt from its holdings."
            ),
        )}

    # **A lost rebuild is a warning, not a quieter number.**
    #
    # The first version set `lookthrough = {}` and a comment claimed the table
    # and the coverage figures "both show" the loss. They do not: `_tag` finds
    # no entry, writes no reason, and the holding simply appears on the beta
    # path -- indistinguishable from a fund that has no stored composition at
    # all. It can also push `represented` under the usable floor and withdraw
    # the whole figure, for a reason the reader is never given. A failure is not
    # an absence, which is a rule this codebase states in five other places.
    lookthrough_failure = lookthrough.pop(
        LOOKTHROUGH_FAILED, None
    )

    rebuilt = {
        ticker: result.move
        for ticker, result in lookthrough.items()
        if result.move is not None
    }
    rebuilt_paths = {
        ticker: result.path
        for ticker, result in lookthrough.items()
        if result.move is not None and result.path
    }

    # --- LEVEL 3. Everything left, levered off the driver by its own beta.
    #
    # One path per holding rather than one number: `beta * r_market,t` on each
    # session of the event, compounded. That is the §4 methodology and it is
    # also what makes the holding's figure and the holding's line the same
    # object.
    #
    # **The sensitivities are completed first, and that is the RC16.1.3 repair.**
    # `_betas` alone is all-or-nothing -- see `_measured_betas` for the eight
    # book-level conditions that empty it -- so a deployment could reach this
    # line with a complete driver, every holding carrying years of real
    # post-inception history, and not one beta. Every one of them then fell to
    # UNAVAILABLE and the modeled share was exactly zero. Phase 4's figure still
    # wins wherever Phase 4 produced one; this only fills the gaps, by the same
    # regression against the same benchmark.
    #
    # **It runs in both modes, and the non-path case is a change rather than a
    # no-op.** `_driver` hands back a populated map on
    # `DRIVER_PATH_INCOMPLETE` and `DRIVER_COMPOUNDING_MISMATCH`, where
    # `path_mode` is False and the single-period `beta * market_move` is what
    # the holding gets -- so a filled beta can move the headline and the
    # represented share on exactly the branches whose daily driver is in doubt.
    # Run anyway, for two reasons: `market_move` is `replay_benchmark`'s own
    # measured total return and is not what either of those codes impugns, and
    # `_lookthrough` has always fitted its constituents against that same map.
    # Refusing here would leave a constituent measurable and the holding that
    # contains it not. The driver's own refusal still reaches the reader as a
    # warning, unchanged.
    placed_already = (
        set(observed_paths) | set(rebuilt_paths)
        if path_mode
        else set(observed) | set(rebuilt)
    )
    betas, beta_stage, beta_measured, beta_read_failed = _measured_betas(
        conn,
        betas,
        [t for t in state.tickers if t not in placed_already],
        market_days,
        driver_code=driver_code,
    )
    modeled_paths: dict[str, tuple[float, ...]] = {}
    wiped: set[str] = set()
    if path_mode:
        for ticker in state.tickers:
            if ticker in observed_paths or ticker in rebuilt_paths:
                continue
            beta = betas.get(ticker)
            if beta is None or not math.isfinite(beta):
                continue
            levered = levered_path(driver, float(beta))
            if levered is None:
                # A levered session took the position to nothing or past it.
                # Reported as unavailable with its own reason rather than as a
                # number, and never clamped: a clamp would print a -100% loss as
                # though the model had produced one.
                wiped.add(ticker)
                continue
            modeled_paths[ticker] = levered

    # **Level 1 wins, then level 2, then level 3.** `observed` is applied last
    # in the merge and is never overwritten: real stored history is not replaced
    # by a rebuild because a rebuild is easier, which is the rule the provenance
    # hierarchy exists to state. The three sets are disjoint by construction --
    # `candidates` excludes what level 1 answered, and level 3 skips both -- so
    # the ordering is a statement of intent rather than a tie-break anything
    # relies on.
    placed_paths: dict[str, tuple[float, ...]] = {
        **modeled_paths,
        **rebuilt_paths,
        **observed_paths,
    }
    if path_mode:
        # **Every move is the end of a line, and a holding with no line is not
        # placed at all.** Mixing the two -- a figure from one construction and
        # a graph from another -- is precisely what §7 forbids and what the
        # single-period version could not avoid. A holding whose path could not
        # be built therefore has no move either, and arrives UNAVAILABLE below
        # with the reason it earned.
        overrides = {
            ticker: path[-1] - 1.0 for ticker, path in placed_paths.items()
        }
        # Emptied deliberately. With a driver, anything a beta could answer has
        # already been answered by `modeled_paths`, so leaving the betas here
        # would let a holding its own levered path REFUSED come back with a
        # single-period move -- a number from the construction this replaced,
        # beside a graph that does not contain it.
        beta_input: Mapping[str, float | None] = {}
    else:
        overrides = {**rebuilt, **observed}
        beta_input = betas

    moves, _diagnostics, status, note = propagate_market_beta(
        state,
        market_move,
        beta_input,
        overrides=overrides,
        benchmark_label=benchmark_label,
    )
    if path_mode and not overrides:
        # In path mode the betas are consumed before this call, so its own
        # refusal -- "no holding has a usable beta" -- is not the true reason
        # and would be read as one. A holding can also have a perfectly good
        # beta and still be here, because its levered path wiped out.
        note = (
            "No holding in this book could be followed session by session "
            "through this window, by its own history, by its fund's published "
            "holdings or by its measured sensitivity."
        )

    def _tag(move: SecurityMove) -> StressedHolding:
        """One propagated move, in this product's own vocabulary.

        **A rebuilt fund is re-tagged here and that is deliberate.**
        `propagate_market_beta` takes an override and reports it `DIRECT`,
        which `provenance_of` reads as OBSERVED -- correct for level 1, where
        the override IS the security's own stored return, and false for level
        2, where it is a weighted sum over a composition. The override
        mechanism is reused because it is the one place a per-security move
        enters the shock; what must not be reused is the word, so the tag is
        corrected from the look-through result rather than inferred from the
        move.
        """
        rebuild = lookthrough.get(move.ticker)
        # **In path mode, membership of `rebuilt_paths` is what makes a row a
        # look-through**, never the presence of a move on the rebuild result.
        # The two can only disagree if a rebuild was withdrawn above, and keying
        # off the weaker of them is how a beta estimate came to wear a
        # composition's label. Belt and braces: the withdrawal already clears
        # `move`, and this would hold even if it did not.
        rebuilt_here = (
            move.ticker in rebuilt_paths
            if path_mode
            else (rebuild is not None and rebuild.move is not None)
        )
        if rebuild is not None and rebuilt_here:
            return StressedHolding(
                ticker=move.ticker,
                weight=move.weight,
                move=move.move,
                contribution=move.contribution,
                provenance=StressProvenance.LOOKTHROUGH,
                note=(
                    f"Rebuilt from {rebuild.constituents} of this fund's "
                    "published holdings, each measured over this window or "
                    "modeled from its own history. The composition is the one "
                    "Ramos holds today, not the one the fund held during the "
                    "event, so this is what a basket like it would have done "
                    "rather than what this fund did."
                ),
                resolved_share=rebuild.resolved,
                disclosed_share=rebuild.disclosed,
                constituents=rebuild.constituents,
            )
        # **In path mode the provenance is known here, not inferred from the
        # move.** Every placed holding arrives as an override, which
        # `propagate_market_beta` reports `DIRECT` and `provenance_of` reads as
        # OBSERVED -- true of level 1 and false of the other two. The override
        # mechanism is reused because it is the one place a per-security move
        # enters the shock; what must not be reused is the word.
        beta = betas.get(move.ticker)
        # **Which window the number came from.** A Phase 4 beta is regressed
        # over the risk state's own shared calendar and a filled one over this
        # security's whole overlap with the benchmark. They are the same
        # regression and they are not the same sample, so a table mixing them
        # says which is which rather than printing two windows under one word.
        beta_window = (
            " It is measured over this holding's whole stored overlap with "
            "that index rather than over the risk model's shared window, "
            "which Phase 4 could not fit here."
            if move.ticker in beta_measured
            else ""
        )
        if path_mode and move.ticker in modeled_paths:
            kind = StressProvenance.MODELED
            coefficient = beta
            note = (
                f"Beta of {beta:.2f} against {benchmark_label}, applied to that "
                "index's measured return on each session of this window and "
                f"compounded.{beta_window}"
                if benchmark_label and beta is not None
                else "Estimated from this holding's own measured sensitivity."
            )
        elif path_mode and move.ticker in observed_paths:
            kind = StressProvenance.OBSERVED
            coefficient = None
            note = move.note
        elif path_mode and move.ticker in wiped:
            kind = StressProvenance.UNAVAILABLE
            coefficient = beta
            note = (
                "A session of this window, scaled by this holding's own beta, "
                "takes it to a total loss or past one. There is no wealth left "
                "to compound after that, so no estimate is reported rather than "
                "a figure the arithmetic cannot support."
            )
        else:
            kind = provenance_of(move)
            coefficient = move.coefficient
            note = move.note
            if kind is StressProvenance.UNAVAILABLE:
                # **The stage it actually stopped at.** Without this every one
                # of these rows says the same sentence about a sensitivity that
                # could not be measured, which is true of a holding with no
                # stored history, a holding with eleven sessions against the
                # benchmark, and a read that failed -- three different repairs
                # behind one word.
                reason = beta_stage.get(move.ticker)
                if reason:
                    note = f"{note} {reason}".strip()
        if rebuild is not None and rebuild.reason:
            # The fund WAS offered a rebuild and refused one. Saying why beside
            # the beta estimate is the difference between "modeled because that
            # is all there is" and "modeled because the rebuild was declined,
            # and here is the threshold it missed".
            note = f"{note} {rebuild.reason}".strip()
        return StressedHolding(
            ticker=move.ticker,
            weight=move.weight,
            move=move.move,
            contribution=move.contribution,
            provenance=kind,
            coefficient=coefficient,
            note=note,
            observed_sessions=(
                observed_sessions_by.get(move.ticker)
                if move.ticker in observed
                else None
            ),
        )

    holdings = [_tag(move) for move in moves]

    # **A holding the risk model dropped is still in the book.**
    #
    # `propagate_market_beta` walks `state.tickers`, and a security with too
    # little history to enter the covariance is not there at all -- so without
    # this it would vanish from the table AND from the denominator, and the
    # remaining holdings' shares would silently sum to one over a smaller book.
    # That is renormalisation by omission, which is the one thing this product
    # must not do.
    modeled_tickers = {h.ticker for h in holdings}
    # **Enumerated from the DRAFT, not from the analysis.**
    #
    # The first version read `bundle.analysis.holdings`, which is empty whenever
    # Phase 2 refused the book -- and a refused book is precisely the case this
    # product exists for. A holding missing from both that list and the risk
    # state then vanished from the table AND from the denominator, so the
    # remaining shares summed to one over a smaller book. That is renormalisation
    # by omission, which is the one thing this must not do. The draft is the
    # authority on what the book contains and is always populated.
    analysis = getattr(bundle, "analysis", None)
    known = {
        h.ticker: float(h.target_weight)
        for h in (getattr(analysis, "holdings", ()) or ())
        if h.target_weight is not None
    }
    for holding_row in sorted(draft.holdings, key=lambda h: h.ticker):
        ticker = holding_row.ticker
        if ticker in modeled_tickers:
            continue
        weight = known.get(ticker)
        if weight is None:
            # No NAV fraction anywhere for it. Its weight is unknown rather than
            # zero, and a zero here would quietly shrink the denominator -- so
            # the signed weight the draft carries is used where there is one, and
            # the holding is still listed either way.
            weight = float(getattr(holding_row, "signed_weight", 0.0) or 0.0)
        holdings.append(
            StressedHolding(
                ticker=ticker,
                weight=weight,
                move=None,
                contribution=None,
                provenance=StressProvenance.UNAVAILABLE,
                note=(
                    "Too little stored history for this holding to enter the risk "
                    "model, so no sensitivity could be measured for it."
                ),
            )
        )

    rows = tuple(sorted(holdings, key=lambda h: -abs(h.weight)))
    impact, direct, lookthrough_share, modeled_share, unavailable = summarise(rows)
    # How many holdings carry a usable sensitivity at all. Counted off the
    # betas rather than off the paths, because the two refusals below are
    # distinguished by exactly this: no beta anywhere is a different fact
    # about the book from betas that existed and produced no line.
    usable_betas = sum(
        1
        for t in state.tickers
        if betas.get(t) is not None and math.isfinite(betas[t])
    )
    # How far the driver reaches, for a reader comparing two deployments.
    #
    # `market_days` is the map `_driver` already read, so where it is
    # populated the bounds and the found-count cost nothing. Where it is
    # not -- `_driver` refused before wanting it -- the bounds are read
    # separately rather than inferred, because this is the one figure a
    # reader comparing two deployments actually needs and it must not be
    # absent on the refusals.
    #
    # `driver_returns_in_window` is counted rather than assumed equal to
    # the spine. They differ by exactly the hole that
    # `DRIVER_PATH_INCOMPLETE` names, so reporting the spine twice would
    # show a driver with a hole in it as complete.
    driver_days = tuple(bench_replay.path_days or ())
    if market_days:
        first_day: date | None = min(market_days)
        last_day: date | None = max(market_days)
        bounds_failed = False
        # **The same test `_driver` applies**, not merely "is the key there".
        # `_driver` refuses a session whose stored return is absent OR not
        # finite, so counting membership alone would report a driver with a
        # NaN in it as complete -- and complete is exactly what
        # `DRIVER_PATH_INCOMPLETE` says it is not.
        found: int | None = sum(
            1
            for day in driver_days
            if (value := market_days.get(day)) is not None
            and math.isfinite(value)
        )
    else:
        first_day, last_day, bounds_failed = _driver_bounds(conn, benchmark)
        found = None
    diagnostic = StressDiagnostic(
        window_sessions=spine_sessions,
        driver_sessions=len(driver_days),
        driver_returns_in_window=found,
        driver_first=first_day,
        driver_last=last_day,
        driver_bounds_failed=bounds_failed,
    )
    warnings: list[str] = []
    # **Set wherever the path is withheld, beside the warning rather
    # than instead of it.** The warning belongs in the section's notes
    # with every other caveat; this is the one the CHART's own slot
    # prints, and it is recorded here because here is the only place
    # that knows which of the four causes applied.
    chart_withheld = ""
    chart_withheld_code = ""
    # **The CHART's reason and the FIGURE's reason are two different
    # questions, and one field could not answer both.**
    #
    # A book can lose its chart to a driver fault and then lose its
    # headline to a coverage shortfall -- both true, different stages,
    # different repairs. The first version assigned them to one name, so
    # the coverage gate overwrote a recorded Ramos FAULT with a data
    # ABSENCE, and the refusal return inherited a chart-stage code while
    # printing a note about sensitivities.
    #
    # The rule is that **the code always names the stage the sentence
    # beside it names**, because that sentence is what the reader is
    # shown. So the figure keeps its own, set only where the figure is
    # refused, and the chart's survives in `warnings` either way.
    figure_withheld_code = ""

    # --- the portfolio's own line.
    #
    # `overlay` is `1 + SUM w_i (W_i,t - 1)` over exactly the holdings that have
    # a path, at exactly the weights `summarise` summed, so its final value IS
    # `impact`. Not approximately, and not by two implementations agreeing: one
    # expression, evaluated twice over the same terms.
    #
    # Weight that resolved to nothing is simply not in the sum. It is not a flat
    # series and it is not a zero return -- the line starts at 1.0 regardless,
    # and `unavailable_share` is what says how much of the book is missing from
    # it. A holding held flat would instead assert that it went nowhere during a
    # crisis, which is a claim and a false-looking one.
    portfolio_path: tuple[float, ...] = ()
    driver_wealth: tuple[float, ...] = ()
    if path_mode and placed_paths:
        portfolio_path = overlay(
            [
                (h.weight, placed_paths[h.ticker])
                for h in rows
                # **`contribution is not None` is the second half of the
                # identity, not a tidy-up.** `impact` is the sum of exactly the
                # contributions `summarise` could take, so the overlay must be
                # over exactly those rows. Keying on the path dict alone let a
                # row with a path and no contribution into the line but not into
                # the headline, which broke the identity for a data condition
                # and reported it as a defect.
                if h.contribution is not None and h.ticker in placed_paths
            ],
            len(spine),
        )
        driver_wealth = tuple(wealth_index(list(driver)))
        if not path_reconciles(impact, portfolio_path):
            # **The chart goes, the headline stays.** Two routes to one number
            # disagreeing means one of them is wrong and nothing here can say
            # which, so the one a reader would read as the other's evidence is
            # the one withheld. Logged loudly because the identity is exact by
            # construction: reaching this is a defect, not a data condition.
            log.error(
                "modeled stress: the scenario path ends at %r against a headline "
                "of %r for %s over %s, so no path is reported",
                portfolio_path[-1] - 1.0 if portfolio_path else None,
                impact,
                portfolio_id,
                definition.key,
            )
            portfolio_path = ()
            driver_wealth = ()
            chart_withheld = (
                "The estimated path and the estimated impact did not agree, "
                "so the path is withheld rather than drawn beside a figure "
                "it contradicts. This is a fault in Ramos, not a finding "
                "about this book."
            )
            chart_withheld_code = (
                StressWithheld.PATH_RECONCILIATION_FAILED.value
            )
            warnings.append(chart_withheld)
    elif not path_mode:
        chart_withheld = (
            f"No session-by-session path could be assembled for "
            f"{benchmark_label or 'the benchmark'} over this window, so the "
            "estimate above is a single figure for the whole window rather "
            f"than a series through it. {no_path_because}".strip()
        )
        # **The driver's own code, carried rather than re-derived.**
        # `_driver` is the only thing that knows which of its five
        # refusals applied, and a second classification here -- off the
        # sentence, or off whatever happens to be empty -- is exactly the
        # inference-from-prose this pass exists to remove.
        chart_withheld_code = (
            driver_code or StressWithheld.DRIVER_PATH_INCOMPLETE.value
        )
        warnings.append(chart_withheld)
    elif not placed_paths:
        # **The third branch, and it had no warning at all.** A path was
        # possible and not one holding reached it, so the chart was absent for a
        # reason the reader was never given -- indistinguishable from a section
        # that never had a chart.
        chart_withheld = (
            "No holding in this book resolved to a session-by-session path, "
            "so there is nothing to draw. Every figure above is unaffected."
        )
        # **Two different repairs, so two different codes.** A book no
        # holding of which carries a measurable sensitivity needs longer
        # post-inception samples; a book whose sensitivities exist and
        # whose levered paths all wiped out, or whose stored columns could
        # not be read, does not. Collapsing them sends one of the two
        # readers to the wrong place, which is what a generic "no data"
        # does to all of them.
        chart_withheld_code = (
            StressWithheld.BETA_UNAVAILABLE.value
            if not usable_betas
            else StressWithheld.MODELED_PATH_UNAVAILABLE.value
        )
        warnings.append(chart_withheld)
    if beta_read_failed:
        # **A failure, said at the page's own grain.** Every affected row
        # already carries `BETA_STAGE_READ_FAILED`, but the figure's own
        # refusal is chosen from `usable_betas` -- which a failed read drives to
        # zero -- so without this the headline told the reader no holding
        # carries a measurable sensitivity and to wait for longer history, about
        # a database that did not answer. The same distinction `columns_failed`
        # draws one level up.
        warnings.append(
            "The read that measures each holding's sensitivity failed, so "
            "holdings Phase 4 had no beta for could not be estimated either. "
            "That is a fault to be looked into rather than a statement about "
            "this book."
        )
    if columns_failed:
        # **Appended to the chart's own reason, not instead of it.** A
        # read failure can be the whole story behind an empty path --
        # every column fails, nothing resolves -- and the sentence that
        # says so contains neither the word chart nor the word path,
        # which is exactly how the old substring selector lost it.
        if chart_withheld:
            chart_withheld = (
                chart_withheld
                + " The stored price history for this book's holdings could "
                "not be read, which may be why."
            )
        warnings.append(
            "The stored price history for this book's holdings could not be "
            "read, so every holding below is estimated from its sensitivity "
            "rather than measured. This is a failure rather than a finding: it "
            "does not mean these holdings have no history over this window."
        )
    if demoted:
        shown = sorted(demoted)[:8]
        more = (
            f" {len(demoted) - 8} more are not named here."
            if len(demoted) > 8
            else ""
        )
        warnings.append(
            f"{_names(shown)} {_verb(shown)} stored history over part of this "
            "window but not enough of it to stand for the whole, so "
            f"{'it is' if len(shown) == 1 else 'they are'} estimated rather "
            "than observed. The sessions each one actually covers are on its "
            f"row.{more}"
        )
    looked_at = spine_candidates if path_mode else observable
    if looked_at and not observed and not columns_failed:
        # Said out loud. Holdings with real history over this window were found
        # and then could not be measured, so every one of them is on the beta
        # path -- which a reader would otherwise read as "this book has no
        # history here", a different and stronger claim.
        warnings.append(
            "Holdings with stored history over this window could not be measured "
            "over it, so every holding below is estimated rather than observed."
        )
    if unavailable > 0.0:
        warnings.append(
            f"{unavailable * 100:.1f}% of gross exposure could not be modeled and "
            "contributes nothing to the figure above. Its weight is kept in the "
            "denominator rather than being rescaled away."
        )
    if lookthrough_failure is not None and candidates:
        warnings.append(
            f"{lookthrough_failure.reason} Every fund below is estimated from "
            "its own sensitivity instead, or is unavailable. This is a failure "
            "rather than a finding: it does not mean these funds have no "
            "published composition."
        )
    if bench_replay.status is ScenarioStatus.PARTIAL_COVERAGE:
        warnings.append(
            f"{benchmark_label or 'The benchmark'} itself has only partial history "
            "over this window, so the market move it supplies is measured over "
            "fewer sessions than the window holds."
        )

    # **The usable-coverage floor, and it is a different question from the
    # replay's.** `replay` asks how much of the book has stored bars inside the
    # window and refuses below 80%, which is right and unchanged -- a third of a
    # book is not a stand-in for the book. This asks how much of the book
    # resolved to SOME defensible basis: observed history, a rebuild from a
    # published composition, or a measured sensitivity. A modern book over 2008
    # scores a third on the first question and can legitimately score most of
    # the way on the second.
    #
    # It still fails closed. A book that is 40% unavailable reports no figure,
    # because an impact covering 60% of gross exposure is not this portfolio's
    # impact however carefully it is labelled.
    represented = direct + lookthrough_share + modeled_share
    # The epsilon is not decoration. `represented` is a sum of ratios of sums of
    # floats, so a book that is exactly 80% represented computes
    # 0.7999999999999999 about as often as it computes 0.8 -- and refusing a
    # figure for a book that meets the policy, in a sentence quoting "80.0%"
    # back at the reader, is the least explicable failure this gate could have.
    if status is not ScenarioStatus.INSUFFICIENT_HISTORY and (
        represented < USABLE_COVERAGE_FLOOR - COVERAGE_EPSILON
    ):
        status = ScenarioStatus.INSUFFICIENT_HISTORY
        note = (
            f"{represented * 100:.1f}% of this book's gross exposure could be "
            "measured, rebuilt from a published composition, or modeled from a "
            f"measured sensitivity. Below "
            f"{USABLE_COVERAGE_FLOOR * 100:.0f}% the remaining holdings are not "
            "a stand-in for the book, so no estimated impact is reported. The "
            "per-holding detail below is unaffected."
        )
        figure_withheld_code = (
            StressWithheld.REPRESENTED_COVERAGE_BELOW_THRESHOLD.value
        )

    if status is ScenarioStatus.INSUFFICIENT_HISTORY:
        return dataclasses.replace(
            base,
            benchmark_label=benchmark_label,
            market_move=market_move,
            holdings=rows,
            direct_share=direct,
            lookthrough_share=lookthrough_share,
            modeled_share=modeled_share,
            unavailable_share=unavailable,
            cash_weight=_cash_fraction(state, draft),
            book_holdings=len(draft.holdings),
            status=status,
            note=note,
            warnings=tuple(warnings),
            # **The whole FIGURE is withheld here, and this names why the
            # FIGURE is gone -- never why the chart was.** `note` on this
            # branch is either the coverage gate's sentence or
            # `propagate_market_beta`'s, and that one refuses for a single
            # reason: no holding carries a usable sensitivity. Inheriting
            # the chart's code here printed a driver-stage code above a
            # sentence about betas.
            chart_withheld_code=(
                figure_withheld_code
                or StressWithheld.BETA_UNAVAILABLE.value
            ),
            diagnostic=diagnostic,
        )

    result = dataclasses.replace(
        base,
        benchmark_label=benchmark_label,
        market_move=market_move,
        holdings=rows,
        impact=impact,
        direct_share=direct,
        lookthrough_share=lookthrough_share,
        modeled_share=modeled_share,
        unavailable_share=unavailable,
        cash_weight=_cash_fraction(state, draft),
        book_holdings=len(draft.holdings),
        path=portfolio_path,
        path_days=tuple(spine) if portfolio_path else (),
        driver_path=driver_wealth,
        # In path mode the observed window IS the driver's window: every
        # observed holding was walked along those sessions and no other. The
        # `analyze_version` pass that used to supply these only runs on the
        # fallback, so reading them off it there is the same statement by the
        # same route.
        # **Only claimed when something was actually observed.** Set from the
        # spine unconditionally, a book with nothing observed still reported an
        # observed window covering the whole event -- a true-looking sentence
        # about a set that is empty.
        observed_start=(
            spine[0] if path_mode and observed_paths
            else getattr(observed_window, "start", None)
        ),
        observed_end=(
            spine[-1] if path_mode and observed_paths
            else getattr(observed_window, "end", None)
        ),
        observed_sessions=(
            len(spine) if path_mode and observed_paths
            else getattr(observed_window, "observations", 0)
        ),
        status=(
            ScenarioStatus.AVAILABLE
            if not any(
                h.provenance is StressProvenance.UNAVAILABLE for h in rows
            )
            else ScenarioStatus.PARTIAL_COVERAGE
        ),
        warnings=tuple(warnings),
        chart_withheld=chart_withheld,
        chart_withheld_code=chart_withheld_code,
        diagnostic=diagnostic,
    )
    # **The shares not accounting for the whole book is a refusal too, and
    # it had no code because only the screen was testing for it.** An API
    # consumer therefore got a withheld figure with an empty reason. Read
    # off the property rather than recomputed, so there is one definition
    # of "reconciles" and this cannot drift from the thing the screen
    # checks.
    if not result.reconciles:
        return dataclasses.replace(
            result,
            chart_withheld_code=(
                StressWithheld.SHARES_DO_NOT_RECONCILE.value
            ),
        )
    return result


def _cash_fraction(state: Any, draft: Any) -> float:
    """The book's cash as a NAV FRACTION, which is what the field promises.

    `draft.cash` is a currency amount for a share-quantity book, so quoting it
    as a weight would print a dollar figure under a percentage heading. The risk
    state carries the signed fraction and is preferred; the draft's value is the
    fallback only for a weight model, where the two are the same number.
    """
    fraction = getattr(state, "cash_weight", None)
    if isinstance(fraction, (int, float)) and not isinstance(fraction, bool):
        return float(fraction)
    mode = getattr(draft, "construction_mode", None)
    if mode is ConstructionMode.POSITION_ACTUAL:
        return 0.0
    return float(getattr(draft, "cash", 0.0) or 0.0)


def _sector_members(conn: Any, tickers: Sequence[str], sector: str) -> list[str]:
    """Holdings classified in one canonical sector.

    Reuses Phase 0's `sector_canonical` rather than deriving a second taxonomy. A
    fund is normally unclassified and therefore not a member: Phase 4's look-through
    is a *current* snapshot and using it to decide a fund's sector membership inside
    a scenario would import today's constituents into an answer that does not say it
    did. Where propagation is enabled the fund still moves — estimated from the
    covariance, which is a sounder route than assuming its published holdings.
    """
    if not tickers:
        return []
    rows = conn.execute(
        """
        SELECT ticker FROM security
        WHERE ticker = ANY(%s) AND sector_canonical = %s
        """,
        (sorted({t.upper() for t in tickers}), sector),
    ).fetchall()
    return sorted(r[0] for r in rows)


def run(
    conn: Any,
    definition: ScenarioDefinition,
    portfolio_id: UUID | str,
    *,
    version_no: int | None = None,
) -> ScenarioRun:
    """One scenario against one portfolio version, whichever parts apply."""
    started = time.perf_counter()

    record = portfolio_store.get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        raise PortfolioNotFound(str(portfolio_id))
    # Resolve "current" once, here, and pin everything below to it — the fix Phase 5
    # had to make after two unpinned reads could straddle a version switch.
    pinned = version_no if version_no is not None else record.get("version_no")
    name = record.get("name") or "Portfolio"

    replay_result: HistoricalReplay | None = None
    shock_result: ImmediateShock | None = None
    stress_result: RiskStress | None = None

    if definition.kind is ScenarioKind.HISTORICAL_REPLAY:
        replay_result = replay(conn, definition, portfolio_id, version_no=pinned)
    else:
        bundle = build_state(conn, str(portfolio_id), version_no=pinned)
        state = bundle.state

        if definition.kind is ScenarioKind.IMMEDIATE_SHOCK:
            betas, label = ({}, "")
            if definition.market_move is not None:
                betas, label = _betas(conn, bundle)
            members = (
                _sector_members(conn, state.tickers, definition.sector)
                if definition.sector and definition.sector_move is not None
                else []
            )
            shock_result = run_shock(
                definition,
                state,
                portfolio_id=str(portfolio_id),
                portfolio_name=name,
                portfolio_version_no=pinned,
                betas=betas,
                benchmark_label=label,
                sector_members=members,
            )

        if definition.stress.active:
            stress_result = run_stress(
                definition,
                state,
                portfolio_id=str(portfolio_id),
                portfolio_name=name,
                portfolio_version_no=pinned,
            )

    return ScenarioRun(
        definition=definition,
        portfolio_id=str(portfolio_id),
        portfolio_name=name,
        portfolio_version_no=pinned,
        replay=replay_result,
        shock=shock_result,
        stress=stress_result,
        compute_ms=int((time.perf_counter() - started) * 1000),
    )


def failed_run(
    definition: ScenarioDefinition, portfolio_id: str, note: str
) -> ScenarioRun:
    """A result carrying `ENGINE_ERROR`, shaped for the kind that was asked for.

    Used wherever something raised. `ScenarioStatus.ENGINE_ERROR` exists precisely
    so a crash is distinguishable from a legitimate absence, and a status nothing
    ever assigns is a distinction that lives only in the enum.
    """
    kind = definition.kind
    return ScenarioRun(
        definition=definition,
        portfolio_id=portfolio_id,
        portfolio_name="Portfolio",
        replay=(
            HistoricalReplay(
                scenario_key=definition.key,
                portfolio_id=portfolio_id,
                status=ScenarioStatus.ENGINE_ERROR,
                note=note,
            )
            if kind is ScenarioKind.HISTORICAL_REPLAY
            else None
        ),
        shock=(
            ImmediateShock(
                scenario_key=definition.key,
                portfolio_id=portfolio_id,
                status=ScenarioStatus.ENGINE_ERROR,
                note=note,
            )
            if kind is ScenarioKind.IMMEDIATE_SHOCK
            else None
        ),
        stress=(
            RiskStress(
                scenario_key=definition.key,
                portfolio_id=portfolio_id,
                status=ScenarioStatus.ENGINE_ERROR,
                note=note,
            )
            if kind is ScenarioKind.RISK_STRESS or definition.stress.active
            else None
        ),
    )


def run_safely(
    conn: Any,
    definition: ScenarioDefinition,
    portfolio_id: UUID | str,
    *,
    version_no: int | None = None,
) -> ScenarioRun:
    """`run`, with an unexpected failure reported rather than raised.

    `PortfolioNotFound` still propagates: a portfolio that does not exist is a fact
    about the request and belongs in a 404, not in a payload describing a scenario
    for a book that is not there.
    """
    try:
        return run(conn, definition, portfolio_id, version_no=version_no)
    except PortfolioNotFound:
        raise
    except Exception:  # noqa: BLE001 - reported as a status, not a bare 500
        log.exception("scenario %s failed for %s", definition.key, portfolio_id)
        return failed_run(
            definition,
            str(portfolio_id),
            "Something failed while computing this scenario. That is a fault to be "
            "looked into, not a statement about the portfolio.",
        )


def run_many(
    conn: Any,
    definition: ScenarioDefinition,
    portfolio_ids: Sequence[UUID | str],
    *,
    versions: Mapping[str, int] | None = None,
) -> list[ScenarioRun]:
    """**One** scenario definition, evaluated against several portfolios.

    The definition is passed to each run and never copied or mutated — the pattern
    Phase 3 established with `BenchmarkDefinition.as_draft()`, and the reason every
    result in the list is comparable: they are answers to the same question rather
    than to N questions that resemble each other.

    A portfolio that cannot be found is skipped rather than failing the batch; a
    portfolio whose scenario cannot be computed still appears, carrying its status,
    because a comparison that silently omits the portfolio that failed is a
    comparison of the survivors presented as a comparison of everything.
    """
    versions = dict(versions or {})
    out: list[ScenarioRun] = []
    for portfolio_id in portfolio_ids:
        key = str(portfolio_id)
        try:
            out.append(
                run(conn, definition, portfolio_id, version_no=versions.get(key))
            )
        except PortfolioNotFound:
            log.info("scenario %s: no portfolio %s", definition.key, key)
        except Exception:  # noqa: BLE001 - one portfolio's failure is reported
            log.exception("scenario %s failed for %s", definition.key, key)
            out.append(
                failed_run(
                    definition,
                    key,
                    "Something failed while running this scenario for this "
                    "portfolio. The other results are unaffected.",
                )
            )
    return out


# ================================================================= comparability


def comparability(runs: Sequence[ScenarioRun]) -> dict[str, Any]:
    """What differs between these results besides the portfolios themselves.

    §39: two portfolios must not be ranked without disclosing that one of them had
    materially less history behind its number. The scenario's own assumptions are
    identical by construction — there is one definition — so the only thing that can
    differ is coverage, and it is reported rather than left for a reader to notice.
    """
    shares = [
        (r.portfolio_name, r.replay.coverage.gross_share)
        for r in runs
        if r.replay is not None and r.replay.coverage.gross_total
    ]
    if not shares:
        return {"comparable": True, "coverage_spread": 0.0, "note": ""}

    lowest = min(shares, key=lambda s: s[1])
    highest = max(shares, key=lambda s: s[1])
    spread = highest[1] - lowest[1]
    note = ""
    # Two points of gross coverage is noise; ten is a different book being measured.
    if spread > 0.10:
        note = (
            f"These results do not rest on the same amount of history: "
            f"{highest[0]} has {highest[1] * 100:.0f}% of its gross exposure covered "
            f"and {lowest[0]} has {lowest[1] * 100:.0f}%. Ranking them by outcome "
            "alone would partly be ranking them by how much of each book the window "
            "can speak for."
        )
    return {
        "comparable": spread <= 0.10,
        "coverage_spread": spread,
        "lowest": {"portfolio": lowest[0], "gross_share": lowest[1]},
        "highest": {"portfolio": highest[0], "gross_share": highest[1]},
        "note": note,
    }


# ================================================================ serialization


#: The benchmark a scenario is read against when the caller names none.
#:
#: `sp500` rather than the string "SPY": the registry key resolves through
#: `db.benchmarks.list_benchmarks` to a definition whose single component happens
#: to be SPY today, and going through the key means a blend or a replacement proxy
#: needs no change here. Hard-coding the ticker is what §5 of the brief forbids.
DEFAULT_SCENARIO_BENCHMARK = "sp500"

#: How many subjects one scenario chart carries. The engine takes any number.
#:
#: Four, matching `api.comparison.MAX_CHARTED`, and for the same reason: past
#: four lines on one pair of axes a reader stops being able to follow any of
#: them. The cap is applied where the request is read, so a caller asking for
#: six is told that two were dropped rather than being handed a chart nobody
#: can use.
MAX_SCENARIO_SUBJECTS = 4


def replay_comparison(
    conn: Any,
    definition: ScenarioDefinition,
    portfolio_id: UUID | str,
    *,
    version_no: int | None = None,
    benchmarks: Sequence[str] = (),
) -> dict[str, Any]:
    """One scenario window, the model and its comparison subjects, one engine.

    Every subject is replayed by `replay` -- the model from its stored version, each
    benchmark from `BenchmarkDefinition.as_draft()`. So each line on the resulting
    chart is a `HistoricalReplay` over the *same requested window*, produced by the
    same coverage policy, the same rescale, the same `analyze` call and the same
    conventions. There is no second engine and no second alignment.

    **Why not `pipeline.comparison`.** That is the right layer for a
    "model against benchmark, over all the history they share" question, and it was
    the first thing tried here. It intersects its subjects onto their shared days,
    which is correct for its own purpose and wrong for this one: a model holding an
    ETF listed in 2024 shares no days at all with 2008, so the comparison came back
    with zero observations and a blank chart -- for a scenario the canonical engine
    replays quite happily at 28% coverage, saying so. A scenario asks "what would
    this composition have done then", and the scenario engine's answer to a holding
    with no history is to rescale the covered sleeve and disclose it, not to shorten
    the window until every subject fits.

    **What is disclosed rather than smoothed.** Subjects can end up with different
    effective windows -- a benchmark is usually covered for the whole window and a
    model often is not. `aligned` says whether every subject that produced a path
    covers the same first and last session; when it is false the payload carries
    each subject's own window and the screen says so, because two cumulative
    returns measured over different periods must not be read as a difference in
    performance.
    """
    if definition.kind is not ScenarioKind.HISTORICAL_REPLAY:
        # Refused by name, and this is the structural half of the brief's evidence
        # rule. An immediate shock has a size and no duration; a covariance stress
        # changes risk and never return. Returning an empty series instead would
        # let a caller draw a flat line through a window nothing was measured over.
        return {
            "refused": (
                f"A {definition.kind.value.replace('_', ' ')} has no time path, so "
                f"there is nothing to draw one subject against another over."
            ),
            "kind": definition.kind.value,
        }

    window = definition.window
    if window is None:  # pragma: no cover - a replay always carries one
        return {
            "refused": "This scenario carries no window.",
            "kind": definition.kind.value,
        }

    wanted = [k for k in benchmarks if k] or [DEFAULT_SCENARIO_BENCHMARK]
    # De-duplicated in order, then capped. `dict.fromkeys` rather than a set so the
    # caller's order survives: the first benchmark is the one the screen treats as
    # the reference.
    wanted = list(dict.fromkeys(wanted))
    room = MAX_SCENARIO_SUBJECTS - 1
    dropped, wanted = wanted[room:], wanted[:room]

    registry_by_key = {d.key: d for d in benchmark_store.list_benchmarks(conn)}
    missing = [k for k in wanted if k not in registry_by_key]
    wanted = [k for k in wanted if k in registry_by_key]

    subjects: list[dict[str, Any]] = []

    # --- the model, from the canonical replay
    try:
        own = replay(conn, definition, portfolio_id, version_no=version_no)
    except PortfolioNotFound:
        return {
            "refused": "That model could not be read.",
            "kind": definition.kind.value,
        }
    subjects.append(_subject_line(own, key="model", is_reference=False))

    # --- each benchmark, through the same engine
    for key in wanted:
        bench = registry_by_key[key]
        try:
            got = replay_benchmark(conn, definition, bench)
        except Exception as exc:  # noqa: BLE001 - one benchmark, never the screen
            # One benchmark that cannot be built must not cost the others or the
            # model. Named in `unavailable` so a reader learns which line is
            # absent, rather than counting the legend and guessing.
            log.warning(
                "scenarios: benchmark %s could not be replayed over %s: %s",
                key,
                definition.key,
                exc,
            )
            subjects.append(
                {
                    "key": f"benchmark:{key}",
                    "label": bench.name,
                    "kind": "benchmark",
                    "is_reference": key == (wanted[0] if wanted else ""),
                    "available": False,
                    "why": f"could not be replayed ({type(exc).__name__})",
                }
            )
            continue
        subjects.append(
            _subject_line(
                got,
                key=f"benchmark:{key}",
                is_reference=key == wanted[0],
                kind="benchmark",
                proxy_note=getattr(bench, "proxy_note", "") or "",
            )
        )

    drawn = [s for s in subjects if s.get("points")]
    firsts = {s["first_day"] for s in drawn}
    lasts = {s["last_day"] for s in drawn}
    aligned = len(firsts) <= 1 and len(lasts) <= 1

    payload: dict[str, Any] = {
        "scenario": {
            "key": definition.key,
            "name": window.name,
            "requested_start": window.start.isoformat(),
            "requested_end": window.end.isoformat(),
            "recovery_note": window.recovery_note or "",
        },
        "subjects": subjects,
        "drawn": len(drawn),
        "aligned": aligned,
        "requested_benchmarks": list(wanted),
        "config_hash": definition.config_hash(),
    }
    if dropped:
        payload["dropped_benchmarks"] = list(dropped)
    if missing:
        payload["unknown_benchmarks"] = list(missing)
    if not drawn:
        payload["refused"] = (
            "No subject could be replayed over this window, so there is no path "
            "to draw. The scenario's own figures below say why."
        )
    return payload


def _subject_line(
    result: HistoricalReplay,
    *,
    key: str,
    is_reference: bool,
    kind: str = "model",
    proxy_note: str = "",
) -> dict[str, Any]:
    """One subject's line and its headline figures, read off its own replay.

    Every figure here is a field of `HistoricalReplay` -- nothing is recomputed
    from the path, and the path is not recomputed from anything. `points` is empty
    whenever the replay produced no path, which is how a refused subject reaches
    the screen as a named absence rather than as a flat line at zero.
    """
    path = result.path or ()
    days = result.path_days or ()
    points = [
        # Cumulative return, not the wealth index. The index starts at 1.0 and a
        # legend reading "1.0000" beside a table reading "0.0%" for the same
        # subject is the confusion `api.comparison._overlay` already had to fix
        # with an `offset` parameter. Converted once, here, so no consumer has to.
        {"day": day.isoformat(), "value": value - 1.0}
        for day, value in zip(days, path)
    ]
    # **The opening point, at exactly zero, on the window's first session.**
    #
    # `path` is Phase 2's wealth curve, whose first element is already
    # `1 * (1 + r0)` -- the first day's return, not the starting level. So without
    # this the first plotted point is whatever the market did on day one, every
    # line starts somewhere different, and "each line starts at 0%" -- the one
    # thing that makes several cumulative-return lines comparable by eye -- is
    # false. Measured before the fix: SPY's first point over the COVID round trip
    # was -0.24%, the Nasdaq's -0.29%.
    #
    # The anchor is `requested_start`, and it is a definition rather than a
    # measurement: cumulative return since the window's start is zero *at* the
    # window's start. `effective_start` is no use for it -- measured, it equals
    # `path_days[0]`, the first day the series reports a *return* for, which is
    # one session later than the day returns are measured from.
    #
    # Guarded on `sessions == expected_sessions`, so the anchor is only added when
    # the replay actually covered the window's whole spine. When coverage
    # shortened it, the session the series is measured from is one before
    # `path_days[0]` and this function does not know which day that was -- so it
    # prepends nothing rather than putting a zero on a day it guessed. The first
    # plotted point is then the first measured day, which is honest and is
    # disclosed by `effective_start` travelling in the payload beside it.
    #
    # Prepended rather than subtracted from every value: re-basing would change
    # what every point means and would make the last one disagree with
    # `cumulative_return`, which is the engine's own figure.
    anchored = False
    if (
        points
        and result.requested_start is not None
        and result.sessions == result.expected_sessions
    ):
        opening = result.requested_start.isoformat()
        if opening < points[0]["day"]:
            points.insert(0, {"day": opening, "value": 0.0})
            anchored = True
    return {
        # Whether this line begins at exactly zero on the window's own start, or
        # at its first measured session. Carried rather than left to be inferred
        # from `points[0]["value"]`, because a first-session return that happens
        # to round to zero is not the same statement as an anchor -- and because a
        # caller comparing lines needs to know they share whichever case it is.
        "anchored": anchored,
        "key": key,
        "label": result.portfolio_name,
        "kind": kind,
        "is_reference": is_reference,
        "available": bool(points),
        "why": result.note or "",
        "status": result.status.value,
        "proxy_note": proxy_note,
        "points": points,
        "first_day": points[0]["day"] if points else "",
        "last_day": points[-1]["day"] if points else "",
        "sessions": result.sessions,
        "effective_start": (
            result.effective_start.isoformat() if result.effective_start else None
        ),
        "effective_end": (
            result.effective_end.isoformat() if result.effective_end else None
        ),
        "cumulative_return": result.cumulative_return,
        "max_drawdown": result.max_drawdown,
        "trough_day": result.trough_day.isoformat() if result.trough_day else None,
        "recovered_on": (
            result.recovered_on.isoformat() if result.recovered_on else None
        ),
        "worst_day": result.worst_day,
        "worst_day_on": (
            result.worst_day_on.isoformat() if result.worst_day_on else None
        ),
        "volatility": result.volatility,
        "coverage_gross": result.coverage.gross_share,
        "coverage_net": result.coverage.net_share,
        # **The holdings to blame, largest first, each with its own cause.**
        #
        # §1 of the brief asks for these by name, and the ordering is the reason
        # they are useful: naming the holdings is actionable where "28% coverage"
        # alone is not. Sorted by the weight the coverage arithmetic itself used
        # -- `abs`, because a short leg's absence costs the replay exactly as much
        # as a long one's.
        #
        # THE REASON TRAVELS WITH THE TICKER, and it did not used to. This carried
        # bare ticker strings, so the screen had nothing to render but a single
        # sentence covering all of them -- and the sentence it chose,
        # "had not yet listed", was a causal claim the engine never made. For
        # T-Mobile it was false: `ipo_date` 2007-04-19 against a window opening
        # 2007-10-09. `_why_uncovered` establishes the cause per holding from the
        # security master; this stops the screen having to guess one.
        #
        # Capped at eight. Past that the sentence stops being a sentence, and the
        # per-holding coverage table further down the screen carries the rest.
        "late_holdings": [
            h.ticker
            for h in sorted(
                result.coverage.uncovered,
                key=lambda h: abs(h.weight),
                reverse=True,
            )[:8]
        ],
        "late_reasons": [
            {
                "ticker": h.ticker,
                "reason_code": h.reason_code.value if h.reason_code else None,
                "reason": h.reason,
                "listed_on": h.listed_on.isoformat() if h.listed_on else None,
                "first_stored": h.first_stored.isoformat() if h.first_stored else None,
                "last_stored": h.last_stored.isoformat() if h.last_stored else None,
            }
            for h in sorted(
                result.coverage.uncovered,
                key=lambda h: abs(h.weight),
                reverse=True,
            )[:8]
        ],
        "late_total": len(result.coverage.uncovered),
    }


def scenario_payload(run: ScenarioRun) -> dict[str, Any]:
    """One serialized result. The screen and the JSON route both read this."""
    return sanitize(run.as_dict())


def comparison_payload(
    definition: ScenarioDefinition, runs: Sequence[ScenarioRun]
) -> dict[str, Any]:
    """One scenario across several portfolios, plus what differs between them."""
    return sanitize(
        {
            "definition": definition.as_dict(),
            "runs": [r.as_dict() for r in runs],
            "comparability": comparability(runs),
        }
    )


def catalogue(conn: Any | None = None) -> dict[str, Any]:
    """Every scenario a caller can run, shipped and stored."""
    payload = registry.definition()
    if conn is not None:
        try:
            # Reconciling the table against the Python registry moved to
            # `ramos.jobs.seed` in Phase 8. It used to happen here, on the reasoning
            # that a table synced only at boot drifts when the registry is edited
            # without a restart — which was right, and is now the seeder's job,
            # because a request is scoped to a tenant and a tenant may not write a
            # system row. The shipped definitions are still the source of truth and
            # the table is still a projection of them; only the moment of
            # projection changed.
            payload["stored"] = scenario_store.list_scenarios(conn)
        except Exception:  # noqa: BLE001 - the shipped registry still stands alone
            log.exception("stored scenarios could not be synced")
            payload["stored"] = []
    return payload

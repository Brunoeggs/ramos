"""The frontier laboratory: one calculation, five readings.

RC16 Part 6. This module adds **no** mathematics and runs **no** second
optimisation. It calls `frontier.build` once -- which itself sweeps
`solver.minimum_volatility_at_return` and takes its gates from
`engine.optimize` -- and then derives everything the five Part-6 sections need
from the *same* annualized covariance, the *same* expected-return vector and
the *same* feasible box that sweep consumed.

---------------------------------------------------------------------------
WHY THIS IS ONE OBJECT AND NOT FIVE CALCULATIONS
---------------------------------------------------------------------------

The Efficient Frontier Assets table, the correlation matrix, the chart, the
transition map and the hundred-portfolio table all describe the same analysis.
Built independently they would agree today and diverge the first time one of
them learned to annualize, or chose its own window, or rebuilt a covariance
from the columns. That is the single failure a frontier laboratory can produce
that looks exactly like success: five panels, each defensible alone, and no two
of them describing the same world.

So the contract is **calculate once, render many times**. Everything below is
read off one `RiskState`, one `Frontier`, one box and one vector, and the UI is
handed this object and nothing else.

---------------------------------------------------------------------------
WHAT IS DERIVED, AND FROM WHAT
---------------------------------------------------------------------------

    Expected return (asset)   expected.vector(state.tickers) -- the very
                              vector the sweep maximised against.
    Standard deviation        sqrt of the diagonal of
                              `state.covariance.annualize()`, which is the
                              matrix the sweep minimised. Annualized ONCE, by
                              the idempotent conversion the engine performs.
    Sharpe (asset)            (mu - rf) / sigma, at the rate this run resolved.
                              **Absent without a rate**, never computed at an
                              assumed zero.
    Min / Max weight          `engine._box`, the one function that turns
                              constraints into a feasible set. Per asset, so a
                              locked holding shows the bounds it actually has
                              rather than the form's generic pair.
    Correlation               `risk.matrix.correlation_matrix` of that same
                              covariance. Derived from the cells, never
                              recomputed from the columns -- which is what
                              guarantees it describes the same sample.

---------------------------------------------------------------------------
ORDER AND COLOUR ARE ONE DECISION, MADE ONCE
---------------------------------------------------------------------------

`assets` is in **lab order**: ranked by the largest absolute weight a security
reaches in the provided book or anywhere on the solved frontier, ties on
ticker. That order is the asset number, the correlation row and column order,
the transition map's stacking order, the weight-column order of the hundred-
portfolio table and the colour slot -- one ordering, so no two surfaces can
disagree about which security is which.

**The proposal's weights are deliberately NOT part of that ranking.** Changing
the selected objective changes the proposal and must not repaint a single
security anywhere on this page; a colour that moved when the objective changed
would make two readings of the same chart incomparable. The ranking is a
function of the context and the constraints alone.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ramos import palette
from ramos.optimize import frontier as frontier_engine
from ramos.optimize.types import (
    Constraints,
    ExpectedReturns,
    OptimizationStatus,
)
from ramos.risk.matrix import correlation_matrix

#: How many frontier portfolios the laboratory requests.
#:
#: A hundred, because that is what the section is called -- and a hundred is
#: what a successful laboratory contains, not what it asked for.
#: `frontier.build` refuses a curve it could not complete, so `ok` implies
#: `solved == requested`. A table headed "100 Efficient Frontier Portfolios"
#: showing ninety-seven is the outcome this constant must not produce, and the
#: honest alternative to it is an explicit unavailable state rather than a
#: partial curve with its gaps annotated.
LAB_POINTS = 100

#: A correlation diagonal at or below this is a security that never moved.
#:
#: `correlation_matrix` gives such a security a row, a column **and a diagonal**
#: of zero -- deliberately, because a correlation of one would claim it moves
#: perfectly with itself. The consequence for a reader is the trap: every pair
#: it belongs to reads `0.00`, which is indistinguishable from perfect
#: diversification, and drawn without a guard an untraded security becomes the
#: best diversifier in the book. The same detector `risk.pairs.measurable` uses.
MEASURABLE_DIAGONAL = 0.5

#: Below this, an uninvested remainder is rounding rather than a cash position.
#:
#: `frontier.build` zeroes weights under `engine.MINIMUM_WEIGHT` (5e-5) after
#: the solve, so a fully invested portfolio's weights no longer sum to exactly
#: one. One order of magnitude above that zeroing threshold, times a plausible
#: holding count: enough to absorb the residue and far below any cash position
#: anybody would set.
CASH_DUST = 1e-3


@dataclass(frozen=True, slots=True)
class LabAsset:
    """One eligible frontier asset, as every Part-6 surface sees it."""

    #: 1-based, in lab order. The asset number on every surface.
    index: int
    ticker: str
    name: str | None = None
    expected_return: float | None = None
    #: Annual, from the diagonal of the same matrix the sweep minimised.
    volatility: float | None = None
    #: `None` without a risk-free rate, or where the denominator is degenerate.
    #: Never zero: a Sharpe of zero is a real reading somebody could mean.
    sharpe: float | None = None
    min_weight: float = 0.0
    max_weight: float = 0.0
    #: Whether this security's own column moved at all. A `False` here makes
    #: every correlation it belongs to an absence rather than a zero.
    measurable: bool = True
    #: The one colour this security wears everywhere in Part 6.
    tone: str = palette.NEUTRAL_TONE
    #: What the provided book holds, so the chart can size its dot and the
    #: transition map can be compared against the starting position.
    provided_weight: float = 0.0


@dataclass(frozen=True, slots=True)
class AssetTransition:
    """One security's shape along the frontier, low risk to high risk."""

    asset: LabAsset
    #: Frontier portfolio numbers. `None` on all four when the security is
    #: held in none of the solved portfolios -- which is a real finding about
    #: a constrained frontier and is reported rather than omitted.
    enters_at: int | None = None
    leaves_at: int | None = None
    peak_weight: float | None = None
    peak_at: int | None = None
    columns_held: int = 0

    @property
    def held(self) -> bool:
        return self.columns_held > 0


@dataclass(frozen=True, slots=True)
class FrontierLab:
    """Everything the five Part-6 sections read, from one analysis."""

    status: OptimizationStatus
    message: str = ""
    assets: tuple[LabAsset, ...] = ()
    #: The risk state's own ticker order. Frontier weight tuples are indexed by
    #: it, while `assets` is in lab order -- see `_slot`.
    state_order: tuple[str, ...] = ()
    #: Row-major, in lab order. `None` is an undefined correlation and is
    #: rendered as a marked absence -- never as `0.00`, which is a real
    #: coefficient a reader would act on.
    correlations: tuple[tuple[float | None, ...], ...] = ()
    #: The canonical curve. Its `points` are the hundred requested targets, in
    #: low-risk to high-risk order, each carrying its own status and weights.
    frontier: frontier_engine.Frontier | None = None
    #: How many targets were asked for. `solved` says how many came back.
    requested: int = LAB_POINTS
    risk_free_rate: float | None = None
    #: True when the laboratory had to reuse a hue, so the screen can say so.
    colours_repeat: bool = False
    #: Identity, for the stale-context check. Read off what was CONSUMED.
    context_hash: str = ""
    config_hash: str = ""
    risk_config_hash: str = ""
    window_start: str = ""
    window_end: str = ""
    observations: int = 0

    @property
    def ok(self) -> bool:
        return self.status is OptimizationStatus.OK

    @property
    def points(self) -> tuple[frontier_engine.FrontierPoint, ...]:
        """The frontier portfolios, in order from lowest risk to highest return.

        All solved: a laboratory that is `ok` could not have been built from a
        curve with an unsolved target in it.
        """
        return self.frontier.points if self.frontier is not None else ()

    @property
    def solved(self) -> int:
        """How many of the requested targets came back as real portfolios."""
        return len(self.frontier.drawn) if self.frontier is not None else 0

    @property
    def complete(self) -> bool:
        """Did every requested target solve?

        **Guaranteed true whenever `ok` is**, since `frontier.build` refuses a
        partial curve outright. Kept as the explicit statement of that
        invariant rather than as a condition anything branches on: a property
        that can be read is a property a test can pin.
        """
        return self.solved == self.requested

    @property
    def markers(self) -> tuple[frontier_engine.FrontierMarker, ...]:
        return self.frontier.markers if self.frontier is not None else ()

    def numbered(
        self,
    ) -> tuple[tuple[int, frontier_engine.FrontierPoint], ...]:
        """`(number, point)` for every requested target, numbered from one.

        **The number belongs to the TARGET, not to the position in a list.**
        Portfolio #12 is the same portfolio in the chart, the hover, the
        transition map and the table. Numbering a filtered subset instead
        would renumber the whole frontier the moment the filter changed --
        silently, and differently on each render.
        """
        return tuple(enumerate(self.points, start=1))

    def weight_of(
        self, point: frontier_engine.FrontierPoint, ticker: str
    ) -> float | None:
        """One security's weight in one frontier portfolio.

        `None` rather than `0.0` when the point carries no weight for it at
        all, because those are different statements: a zero is a portfolio
        that chose to hold none, and an absence is a portfolio this system
        cannot describe. The hundred-row table renders them differently.
        """
        index = self._slot(ticker)
        if index is None or index >= len(point.weights):
            return None
        value = float(point.weights[index])
        return value if math.isfinite(value) else None

    def cash_of(self, point: frontier_engine.FrontierPoint) -> float | None:
        """What this frontier portfolio leaves uninvested.

        `1 - sum(w)`, which under the box's equality is the cash floor the
        constraints asked for. Reported rather than hidden: a ring or a column
        that renormalises the securities to a whole shows a book holding 12%
        cash and a fully invested book as the same portfolio.

        **Dust is not cash.** `frontier.build` zeroes weights below
        `MINIMUM_WEIGHT`, so a fully invested portfolio comes back summing to
        something like 0.9994 and `1 - sum` is a residue of that rounding
        rather than a position. Reported as such it put "Cash 0.00%" -- and,
        for a negative residue, "-0.00%" -- in every row of the hundred-row
        table and a zero-height band in every column of the transition map.
        Below the threshold it is exactly 0.0, which is what it means.
        """
        if not point.weights:
            return None
        total = math.fsum(float(w) for w in point.weights)
        if not math.isfinite(total):
            return None
        residue = 1.0 - total
        return 0.0 if abs(residue) < CASH_DUST else residue

    def solved_columns(
        self,
    ) -> tuple[tuple[int, frontier_engine.FrontierPoint], ...]:
        """The solved portfolios, numbered, in frontier order.

        What the transition map draws, and the reason it draws *columns*: each
        one is a portfolio that was actually solved, standing at its own
        number. An unsolved target leaves a gap, which the screen discloses --
        the alternative is a continuous band that spans the gap and asserts an
        allocation nobody computed.
        """
        return tuple((n, p) for n, p in self.numbered() if p.ok)

    def transitions(self) -> tuple[AssetTransition, ...]:
        """Where each security enters, leaves and peaks along the frontier.

        **The accessible reading of the transition map**, and deliberately not
        a hundred more rows: the hundred-portfolio table already carries every
        weight, and repeating it would give the page two tables of the same
        numbers. What this adds is the thing the picture is *for* -- which
        securities hold the low-risk end, which take over at the high-risk end,
        and which never appear at all -- stated rather than left to be read off
        a band of colour.

        Derived from `solved_columns`, so it describes the same portfolios the
        map draws. A security held in none of them is reported as such rather
        than omitted, because a name missing from both the map and its own
        summary is indistinguishable from a security nobody asked about.
        """
        columns = self.solved_columns()
        out: list[AssetTransition] = []
        for asset in self.assets:
            held: list[tuple[int, float]] = []
            index = self._slot(asset.ticker)
            if index is None:
                out.append(AssetTransition(asset=asset))
                continue
            for number, point in columns:
                if index >= len(point.weights):
                    continue
                weight = float(point.weights[index])
                if abs(weight) > 0.0:
                    held.append((number, weight))
            if not held:
                out.append(AssetTransition(asset=asset))
                continue
            peak_at, peak = max(held, key=lambda row: (abs(row[1]), -row[0]))
            out.append(
                AssetTransition(
                    asset=asset,
                    enters_at=held[0][0],
                    leaves_at=held[-1][0],
                    peak_weight=peak,
                    peak_at=peak_at,
                    columns_held=len(held),
                )
            )
        return tuple(out)

    def _slot(self, ticker: str) -> int | None:
        """This security's index into a frontier point's weight tuple.

        Frontier weights are in the RISK STATE's order; `assets` is in lab
        order. Reading one with the other's index is a wrong weight under a
        correct ticker, so the translation lives in exactly one place.
        """
        try:
            return self.state_order.index(ticker)
        except ValueError:
            return None

    def sharpe_of(
        self, point: frontier_engine.FrontierPoint
    ) -> float | None:
        """This portfolio's Sharpe ratio, at the rate the run resolved.

        One definition, used by the chart's hover text and by the hundred-row
        table, so the two cannot disagree. `None` without a rate and `None` at
        a degenerate denominator -- a ratio divided by a volatility of zero is
        an artefact of the division rather than a reading of the portfolio.
        """
        return sharpe_of(
            point.expected_return, point.volatility, self.risk_free_rate
        )


def sharpe_of(
    expected: float | None, volatility: float | None, rate: float | None
) -> float | None:
    """`(mu - rf) / sigma`, or an honest absence.

    Module level and shared by the asset rows, the frontier rows and the
    markers, because three implementations of one ratio is how a security's
    Sharpe on one table comes to disagree with the same security's Sharpe on
    the next. Every refusal below is a case where the answer would otherwise
    be a plausible number standing in for a missing one:

      - no rate: an excess return measured against an assumed zero is not an
        excess return, and this system refuses to assume one elsewhere;
      - no volatility or no expected return: an absent input cannot produce a
        present ratio;
      - a volatility at or below zero: the quotient is then a fact about the
        denominator rather than about the portfolio.
    """
    if rate is None or expected is None or volatility is None:
        return None
    if not math.isfinite(volatility) or volatility <= 0.0:
        return None
    if not math.isfinite(expected) or not math.isfinite(rate):
        return None
    value = (expected - rate) / volatility
    return value if math.isfinite(value) else None


def _lab_order(
    tickers: Sequence[str],
    provided: Sequence[float],
    curve: frontier_engine.Frontier,
) -> tuple[str, ...]:
    """The one ordering: by the largest weight a security reaches here.

    "Here" is the provided book plus every solved frontier portfolio, and
    **not** the proposal -- see the module docstring. Magnitude rather than
    signed weight, so a hedge is ranked by how much of the book it is rather
    than sent to the tail of the palette for having a sign.

    Delegates the tie-break and the ranking itself to `palette.rank`, which is
    where that rule already lives.
    """
    peak: dict[str, float] = {t: 0.0 for t in tickers}
    for ticker, weight in zip(tickers, provided):
        peak[ticker] = max(peak[ticker], abs(float(weight)))
    for point in curve.drawn:
        if len(point.weights) != len(tickers):
            continue
        for ticker, weight in zip(tickers, point.weights):
            peak[ticker] = max(peak[ticker], abs(float(weight)))
    return palette.rank(peak)


def _diagonal(cells: Sequence[Sequence[float]], i: int) -> float | None:
    """`sqrt(Sigma_ii)`, or `None` when that is not a number.

    **`max(0.0, nan)` is `0.0` in Python**, so the obvious floor-at-zero guard
    turns an unmeasurable security into the calmest holding on the chart --
    plotted on the return axis, which is exactly where a reader looks for a
    free lunch. The same trap `frontier.volatility_of` exists to avoid, one
    object down.
    """
    try:
        raw = float(cells[i][i])
    except (IndexError, TypeError, ValueError):
        return None
    if not math.isfinite(raw) or raw < 0.0:
        return None
    return math.sqrt(raw)


def build(
    state: Any,
    rules: Constraints | None = None,
    expected: ExpectedReturns | None = None,
    *,
    points: int = LAB_POINTS,
    risk_free_rate: float | None = None,
    provided_weights: Sequence[float] | None = None,
    proposed_weights: Sequence[float] | None = None,
    proposed_label: str = "Optimized Portfolio",
    names: Mapping[str, str] | None = None,
    context_hash: str = "",
    config_hash: str = "",
) -> FrontierLab:
    """Build the laboratory for one state, under one set of constraints.

    One `frontier.build`, and everything else derived from what that call
    consumed. A refusal from the curve is this laboratory's refusal, verbatim:
    there is no arrangement in which the assets table and the correlation
    matrix render beside a frontier the optimizer would not solve, because
    they are not built unless it does.
    """
    # Imported here rather than at module scope: `engine` imports `solver` and
    # `frontier`, and `frontier` imports `engine` inside its own function for
    # the same reason. Closing the circle at import time is the alternative.
    from ramos.optimize import engine

    rules = rules or Constraints()
    requested = max(2, int(points))

    curve = frontier_engine.build(
        state,
        rules,
        expected,
        points=requested,
        risk_free_rate=risk_free_rate,
        provided_weights=provided_weights,
        proposed_weights=proposed_weights,
        proposed_label=proposed_label,
        context_hash=context_hash,
        config_hash=config_hash,
    )
    if not curve.ok:
        # **The curve's refusal, unchanged.** Rewording it here would give one
        # analysis two explanations, and the frontier's own sentences already
        # name the specific thing that was missing.
        return FrontierLab(
            status=curve.status,
            message=curve.message,
            frontier=curve,
            requested=requested,
            risk_free_rate=risk_free_rate,
            context_hash=context_hash,
            config_hash=config_hash,
            risk_config_hash=curve.risk_config_hash,
            window_start=curve.window_start,
            window_end=curve.window_end,
        )

    tickers = tuple(state.tickers)
    if tuple(state.covariance.tickers) != tickers:
        # **The whole optimizer assumes these two agree** -- `engine._box`
        # walks `state.tickers` while `solver.variance` indexes the matrix's
        # cells, and `pipeline.risk` builds the matrix from the series' own
        # order, so they do. Checked here rather than assumed because this
        # module is the first to index the matrix BY NAME: a disagreement
        # would put one pair's coefficient under another pair's heading, which
        # is a wrong number wearing a correct label.
        return FrontierLab(
            status=OptimizationStatus.SOLVER_FAILED,
            message=(
                "The covariance matrix and the portfolio disagree about which "
                "securities are in this analysis, so nothing here could be "
                "labelled reliably."
            ),
            frontier=curve,
            requested=requested,
            risk_free_rate=risk_free_rate,
            context_hash=context_hash,
            config_hash=config_hash,
            risk_config_hash=curve.risk_config_hash,
            window_start=curve.window_start,
            window_end=curve.window_end,
        )

    provided = list(provided_weights or state.weights)
    if len(provided) != len(tickers):
        # Not padded with zeros. A short vector against this matrix is a
        # portfolio nobody asked for, and sizing the missing holdings at zero
        # would report a book the reader does not hold.
        return FrontierLab(
            status=OptimizationStatus.SOLVER_FAILED,
            message=(
                "The provided weights do not cover this analysis's securities, "
                "so the frontier could not be described against the portfolio "
                "it is meant to explain."
            ),
            frontier=curve,
            requested=requested,
            risk_free_rate=risk_free_rate,
            context_hash=context_hash,
            config_hash=config_hash,
            risk_config_hash=curve.risk_config_hash,
            window_start=curve.window_start,
            window_end=curve.window_end,
        )

    # ------------------------------------------- the same three the sweep used
    #
    # `annualize()` is idempotent and is the one conversion `engine.optimize`
    # and `frontier.build` each perform. Reading the diagonal off a PERIODIC
    # matrix while the frontier's x axis is annual is the factor-of-252 defect
    # this codebase has already shipped once, in a Sharpe ratio.
    covariance = state.covariance.annualize()
    cells = [list(row) for row in covariance.cells]
    box = engine._box(state, rules)
    vector = expected.vector(tickers) if expected is not None else None
    if vector is None:
        # Unreachable through the branch above -- `frontier.build` refuses a
        # missing vector before any sweep starts -- and kept because a guard
        # whose absence would produce a silent zero is worth having twice.
        return FrontierLab(
            status=OptimizationStatus.MISSING_EXPECTED_RETURNS,
            message=(
                "No expected-return vector is available for this universe, so "
                "the asset table would have to invent its own axis."
            ),
            frontier=curve,
            requested=requested,
            risk_free_rate=risk_free_rate,
            context_hash=context_hash,
            config_hash=config_hash,
            risk_config_hash=curve.risk_config_hash,
            window_start=curve.window_start,
            window_end=curve.window_end,
        )

    correlation = correlation_matrix(covariance)
    position = {t: i for i, t in enumerate(tickers)}
    # One detector, read by the asset rows, the chart dots and the correlation
    # grid alike. Three copies of it is how one surface comes to call a
    # security measurable while the next calls it dead.
    measurable = {
        ticker: float(correlation.cells[i][i]) > MEASURABLE_DIAGONAL
        for ticker, i in position.items()
    }
    order = _lab_order(tickers, provided, curve)
    tones = palette.security_tones(order)
    labels = dict(names or {})

    assets: list[LabAsset] = []
    for slot, ticker in enumerate(order):
        i = position[ticker]
        sigma = _diagonal(cells, i)
        mu = float(vector[i]) if math.isfinite(float(vector[i])) else None
        assets.append(
            LabAsset(
                index=slot + 1,
                ticker=ticker,
                name=labels.get(ticker),
                expected_return=mu,
                # **A security that never moved has NO volatility, not a
                # volatility of zero.** `_diagonal` returns sqrt(0) = 0.0 for
                # it, and a dot at (0, mu) is the best risk-adjusted holding on
                # the chart -- the free-lunch corner a reader's eye goes to
                # first. The same trap `pairs.measurable` guards on the chord
                # diagram and `_sc_axis` guards on the risk scatter. The
                # detector is already computed for the correlation grid; this
                # reads it.
                volatility=sigma if measurable[ticker] else None,
                sharpe=(
                    sharpe_of(mu, sigma, risk_free_rate)
                    if measurable[ticker]
                    else None
                ),
                min_weight=float(box.lower[i]),
                max_weight=float(box.upper[i]),
                measurable=measurable[ticker],
                tone=tones.get(ticker, palette.NEUTRAL_TONE),
                provided_weight=float(provided[i]),
            )
        )

    # Row-major in LAB ORDER, which is not the matrix's own order: `RiskMatrix`
    # is indexed alphabetically and this table is indexed by weight. Reading a
    # cell at the wrong index would label one pair's coefficient with another
    # pair's names, which is a wrong number wearing a correct heading.
    grid: list[tuple[float | None, ...]] = []
    for a in assets:
        row: list[float | None] = []
        i = position[a.ticker]
        for b in assets:
            j = position[b.ticker]
            if not a.measurable or not b.measurable:
                # **NOT ZERO.** An undefined correlation rendered as 0.00 makes
                # a security that never traded the best diversifier in the book.
                row.append(None)
                continue
            value = float(correlation.cells[i][j])
            row.append(value if math.isfinite(value) else None)
        grid.append(tuple(row))

    return FrontierLab(
        status=OptimizationStatus.OK,
        assets=tuple(assets),
        state_order=tickers,
        correlations=tuple(grid),
        frontier=curve,
        requested=requested,
        risk_free_rate=risk_free_rate,
        colours_repeat=palette.repeats(len(assets)),
        context_hash=context_hash,
        config_hash=config_hash,
        risk_config_hash=curve.risk_config_hash,
        window_start=curve.window_start,
        window_end=curve.window_end,
        observations=int(getattr(covariance, "observations", 0) or 0),
    )

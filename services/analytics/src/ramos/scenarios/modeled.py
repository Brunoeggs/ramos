"""Modeled full-portfolio stress: today's book against a historical environment.

Pure and I/O-free, like every other module in this package. Orchestration is
`pipeline.scenarios.modeled_stress`.

**This is not a historical replay and must never be shown as one.** A replay says
what a composition *did*, from observed prices, and refuses below
`MINIMUM_GROSS_COVERAGE` because a third of a book is not a stand-in for the
book. That refusal is correct, it is unchanged, and nothing here weakens it.

What it does not answer is the question a portfolio manager actually has about a
book holding securities that did not exist in 2008: *how might what I hold now
behave in an environment like that one?* That question has an answer, it is a
modeled one, and the two must be different products on the screen because they
are different claims.

    Historical Replay         observed prices, this composition, that window
    Modeled Stress            current weights, measured sensitivities, that
                              window's measured market move

**The methodology, exactly.**

  1. The scenario's market move is the BENCHMARK'S OWN OBSERVED total return
     over the window -- `replay_benchmark`, the same Phase 2 path every other
     benchmark figure goes through. It is measured, not assumed, and not taken
     from the registry's rationale text, which records a close-to-close index
     move and is a different quantity.
  2. A holding with real stored history over the window keeps it. Its move is
     its own compounded return over those sessions -- OBSERVED, and it enters
     the model unchanged.
  3. A holding without that history is estimated SESSION BY SESSION as
     `beta * r_market,t`, where beta is Phase 4's own regression of that
     security against the benchmark over its REAL post-inception history. A
     2024 listing has three years of actual observations; that is what is used.
     No price is invented for 2008 and no predecessor history is spliced.
  4. A holding whose beta cannot be estimated is UNAVAILABLE. Never zero -- zero
     asserts it is uncorrelated with the market, which is a strong claim and
     usually a false one.

**Current weights are preserved and nothing is renormalized.** The weight vector
is the one the book carries today, taken straight off the `RiskState`, and an
unavailable holding keeps its weight and contributes nothing. That is the whole
difference between this and the thing it must not become: dropping the
unavailable holdings and rescaling the rest to one would report a different
portfolio's modeled outcome under this portfolio's name, which is the failure
`Coverage` was built to make visible in the first place.

**So the impact is a partial sum, and it says so.** `represented_share` is how
much of the book the figure speaks for. A reader must be able to see that a
-31% impact covering 97% of gross exposure is a different statement from one
covering 64%.

**Every holding resolves to a PATH, and the headline is that path's end.**

RC16.1 shipped this as a single period: each holding's move was `beta * M` with
`M` the benchmark's total return over the window, and the headline was the
weighted sum of those. That is a defensible endpoint and it is not a scenario a
chart can draw -- there is no value for any date between the two ends, so the
screen could only ever show the benchmark's own observed history beside a
headline computed some other way. Two numbers from two constructions, with
nothing making them agree.

So the arithmetic moved one level down. The driver is the benchmark's measured
daily return on each session of the window; a modeled holding is levered by its
own beta on each of those sessions and compounded; an observed holding
compounds its own stored returns; a look-through fund is the weighted average
of its constituents' wealth paths. Each holding therefore has a wealth path
`W_i,t` indexed to 1.0 before the window, and its `move` is `W_i,n - 1`.

The portfolio is the buy-and-hold overlay of those paths at today's weights:

    V_t = 1 + SUM_i w_i * (W_i,t - 1)

which is 1.0 at t=0 by construction and, at the close,

    V_n - 1 = SUM_i w_i * move_i

-- exactly the weighted sum `summarise` already returns. **The headline and the
end of the graph are therefore the same arithmetic rather than two routes to one
number**, and `path_reconciles` is the guard that says so. Buy-and-hold is the
right overlay here for a reason beyond the identity: a scenario makes no claim
that anybody traded during the event, and a daily-rebalanced reading would
quietly assert that somebody did.

Weight that resolved to nothing contributes nothing at every t, not a zero
return -- it is simply absent from the sum, which is what leaves `V_0 = 1` and
leaves `unavailable_share` to say how much of the book is missing from the line.

The residual limitation, stated rather than buried: a single-factor beta model
holds idiosyncratic risk at zero, so this says what each holding does ON AVERAGE
for a market move of that size. A real outcome differs by exactly the
idiosyncratic part, which Phase 4 measures separately and which is larger in a
crisis than in the sample the beta was fitted on. This is a lens, not a forecast.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from collections.abc import Sequence
from typing import Any

from ramos.scenarios.types import MoveSource, ScenarioStatus, SecurityMove

__all__ = [
    "LOOKTHROUGH_DISCLOSED_FLOOR",
    "LOOKTHROUGH_RESOLVED_FLOOR",
    "RECONCILIATION_TOLERANCE",
    "USABLE_COVERAGE_FLOOR",
    "LookThrough",
    "ModeledStress",
    "StressDiagnostic",
    "StressProvenance",
    "StressWithheld",
    "StressedHolding",
    "look_through",
    "levered_path",
    "observed_path",
    "overlay",
    "path_reconciles",
    "provenance_of",
    "summarise",
]

#: How far the four exposure shares may drift from one before they are refused.
RECONCILIATION_TOLERANCE = 1e-9

#: How much of the scenario window a holding's own stored history must cover
#: before its return counts as OBSERVED rather than being estimated.
#:
#: **This exists because the obvious version of the observed pass was wrong, and
#: three reviewers found it independently.** `Coverage` marks a holding covered
#: if it has even one stored bar inside the window -- correct for its own
#: purpose, which is deciding whether a replay can speak for the book at all --
#: and the return pass then intersects the calendars of everything covered. So a
#: fund that listed two months before the window closed would drag every other
#: holding's "observed" return down to those two months, and the result was
#: summed beside modeled holdings carrying the benchmark's move over the WHOLE
#: window and labelled "real stored prices over this window".
#:
#: 0.95 rather than 1.0: a vendor gap of a few sessions in an eighteen-month
#: window does not stop a holding's return describing that window, and demanding
#: every session would push sound holdings onto the beta path for no gain.
OBSERVED_SESSION_FLOOR = 0.95

#: How much of a fund must be DISCLOSED before its composition may stand in for
#: it, and how much of that disclosure must itself resolve to a move.
#:
#: **Both floors exist to keep one renormalisation small enough to be honest.**
#: A fund's own return is approximately the weighted sum over ALL its holdings.
#: With only part of it resolvable, the best estimate of the whole is the
#: weighted mean over the part -- which is a rescale, and rescaling a fund to
#: its disclosed head is exactly the claim `etf_holding_summary.residual_weight`
#: and `risk.lookthrough` were built to avoid making: SPY publishes 250 of 503
#: holdings and IWM 250 of 1,941, and the undisclosed tail does not resemble the
#: disclosed head.
#:
#: So look-through is offered only where the rescale is immaterial.
#:
#: **Both are measured against the WHOLE FUND, and getting that wrong was a
#: review finding.** The resolved floor first read `resolved / covered`, which
#: with a disclosed floor of 0.95 guarantees only `0.95 x 0.95 = 0.9025` of the
#: fund -- a scale factor reaching 1.108, against the "within 1.053" the comment
#: beside it claimed. Two floors composed into a weaker bound than either one
#: stated. `resolved` is now compared against 1.0 directly, so the unresolved
#: remainder really is at most five percent of the fund and the scale factor
#: really is within 1.053 of one. The disclosed floor is kept because it fires
#: FIRST and names a different repair: a fund publishing 44% of itself needs a
#: better composition, not more price history.
#:
#: Below either floor the fund is NOT looked through; it falls back to its own
#: beta, exactly as before.
LOOKTHROUGH_DISCLOSED_FLOOR = 0.95
LOOKTHROUGH_RESOLVED_FLOOR = 0.95

#: How much of the book, by gross exposure, must resolve to SOME basis before a
#: modeled stress figure is reported at all.
#:
#: Deliberately the same number as `scenarios.types.MINIMUM_GROSS_COVERAGE`,
#: and deliberately not an import of it. That constant is the HISTORICAL
#: coverage policy -- what fraction of the book a literal replay can speak for
#: -- and the two answer different questions over different evidence: one counts
#: stored bars inside the window, this one counts holdings that resolved to
#: observed, look-through or modeled. Importing it would say the two are one
#: policy and a later change to the replay floor would silently move this one.
#: They agree today because 80% is this firm's threshold for "enough of the book
#: to report on", and that judgement is the same in both places.
USABLE_COVERAGE_FLOOR = 0.80


class StressWithheld(str, Enum):
    """Why a modeled stress has no chart, or no figure at all.

    **A sentence is for the reader; this is for the diagnosis.** `note` and
    `chart_withheld` say what happened in words, which is what a portfolio
    manager needs and is the wrong instrument for telling two deployments
    apart: prose cannot be compared, and two unrelated causes can be phrased
    alike. A code can be read off a screenshot and matched against this list
    with no interpretation in between.

    **Every member names a DIFFERENT repair.** That is the point of having
    more than one, and the reason none of them may be collapsed into a
    generic "unavailable": a driver with no history needs price data loaded,
    a hole in the driver's path needs one session backfilled, an
    unmeasurable sensitivity needs a longer post-inception sample, a
    represented share under the floor needs more of the book to resolve, and
    a failed reconciliation is a fault in Ramos that needs a fix here.
    Telling a reader "no data" for all five sends four of them to the wrong
    place.

    A FAILURE is never filed as an ABSENCE. `DRIVER_READ_FAILED` is a
    statement about a query, not about the market -- it says nothing
    whatever about what the benchmark did over the window -- and it is kept
    apart from `DRIVER_HISTORY_UNAVAILABLE` for the reason this codebase
    separates `ScoreStatus.ERROR` from `RISK_UNAVAILABLE`.
    """

    #: The scenario itself does not describe a window.
    INVALID_SCENARIO = "INVALID_SCENARIO"
    #: The version carries nothing to stress.
    NO_HOLDINGS = "NO_HOLDINGS"
    #: The whole estimate raised. Nothing below it was reached, so
    #: nothing below it may be reported as measured either.
    MODELED_STRESS_FAILED = "MODELED_STRESS_FAILED"
    #: Phase 4's state carries no usable return history, so no holding
    #: has a measurable sensitivity to anything. An ABSENCE.
    RISK_MODEL_UNAVAILABLE = "RISK_MODEL_UNAVAILABLE"
    #: Building that state RAISED. A failure, and kept apart from the
    #: line above for the reason the whole enum exists: the absence is
    #: usually an adjustment basis nobody can settle, and the failure is
    #: usually transient. One sentence cannot serve both.
    RISK_MODEL_FAILED = "RISK_MODEL_FAILED"
    #: No benchmark is resolved for this book at all, so there is no driver
    #: to carry a historical environment to its holdings.
    DRIVER_UNRESOLVED = "DRIVER_UNRESOLVED"
    #: A benchmark is resolved and its stored history does not reach this
    #: window -- no measured move, or too few sessions to form a series.
    #: **This is the one a deployment missing deep benchmark history
    #: produces**, and `driver_first`/`driver_last` on the diagnostic are how
    #: a reader confirms it without a database.
    DRIVER_HISTORY_UNAVAILABLE = "DRIVER_HISTORY_UNAVAILABLE"
    #: The driver reaches the window and the window holds fewer than two
    #: of its sessions. A point is not a path. Distinct from the line
    #: above because the benchmark has a measured move here -- telling
    #: this operator to load benchmark history would be wrong.
    DRIVER_WINDOW_TOO_SHORT = "DRIVER_WINDOW_TOO_SHORT"
    #: The driver's own returns could not be READ. A failure, not an
    #: absence: it says nothing about what the market did.
    DRIVER_READ_FAILED = "DRIVER_READ_FAILED"
    #: The driver reaches the window but not every session of it -- a
    #: missing stored return inside the span, or daily returns that do not
    #: compound back to the measured move. A hole in the driver is a hole in
    #: every modeled holding at once and is never filled in.
    DRIVER_PATH_INCOMPLETE = "DRIVER_PATH_INCOMPLETE"
    #: The driver has every session and its daily returns do not
    #: compound back to its own measured move over the window. Nothing
    #: is missing; the two readings disagree, which a blended benchmark
    #: whose weights drift can produce. Not a hole, so not the code for
    #: one.
    DRIVER_COMPOUNDING_MISMATCH = "DRIVER_COMPOUNDING_MISMATCH"
    #: A driver exists and not one holding carries a usable sensitivity, so
    #: nothing could be levered along it.
    BETA_UNAVAILABLE = "BETA_UNAVAILABLE"
    #: A driver exists, sensitivities exist, and no holding still resolved
    #: to a session-by-session line -- every levered path wiped out, or the
    #: stored columns could not be read.
    MODELED_PATH_UNAVAILABLE = "MODELED_PATH_UNAVAILABLE"
    #: The assembled path does not end where the headline says it should.
    #: Exact by construction, so reaching this is a defect in Ramos rather
    #: than a condition of the data.
    PATH_RECONCILIATION_FAILED = "PATH_RECONCILIATION_FAILED"
    #: Less of the book than `USABLE_COVERAGE_FLOOR` resolved to any basis,
    #: so no estimated impact is reported for it.
    REPRESENTED_COVERAGE_BELOW_THRESHOLD = "REPRESENTED_COVERAGE_BELOW_THRESHOLD"
    #: The four exposure shares do not account for the whole book. Decided
    #: on the screen off `reconciles`, and named here so the vocabulary has
    #: one home.
    SHARES_DO_NOT_RECONCILE = "SHARES_DO_NOT_RECONCILE"


@dataclass(frozen=True)
class StressDiagnostic:
    """What separates one withheld stress from another.

    **Deliberately only what is NOT already on the payload.** The scenario,
    its window, the benchmark's name, the four exposure shares and every
    holding's provenance all travel on `ModeledStress` already; repeating
    them here would be a second copy to keep in agreement. What is missing
    from that payload, and what a reader comparing two deployments actually
    needs, is how far the DRIVER reaches.

    **Nothing here is sensitive.** Three counts, two dates and a flag,
    about an index this screen already names in full. No query text, no
    path, no identifier, no stack, no per-security enumeration.

    **Every count is `int | None` and every absence stays absent.** A
    field this object could not measure renders as a dash, because a
    zero in any of these rows is a sentence -- "this window has no
    stored data", "the driver supplied nothing" -- and a refusal that
    returned before the measurement has said no such thing.
    """

    #: How many sessions this window is expected to hold, from the coverage
    #: pass. Counted across stored history rather than from a market
    #: calendar -- Ramos has no market calendar -- so it is an upper bound
    #: and is labelled as one on the screen.
    #:
    #: **`None`, never `0`.** The coverage pass runs well into
    #: `modeled_stress`, so the refusals before it have not measured this
    #: and must not appear to have. A zero here reads as "this window
    #: holds no stored data", which on the branch this diagnostic exists
    #: for -- a benchmark that cannot reach 2008 -- is both false and
    #: exactly the wrong conclusion.
    window_sessions: int | None = None
    #: How many sessions the benchmark's own replay of this window
    #: covers. **The window's length as the replay measured it, not a
    #: count of stored returns found** -- those are the line below, and
    #: conflating them would make a driver with a hole in it look
    #: complete.
    driver_sessions: int | None = None
    #: How many of those sessions the driver actually has a stored return
    #: for. Short of `driver_sessions` means a hole, which is a hole in
    #: every modeled holding at once.
    driver_returns_in_window: int | None = None
    #: The earliest and latest day the driver has a stored return for, over
    #: its WHOLE history rather than this window. A deployment whose
    #: benchmark series begins in 2015 cannot model 2008, and these two
    #: dates say so without anybody opening a database.
    driver_first: date | None = None
    driver_last: date | None = None
    #: Whether the attempt to read those two dates RAISED.
    #:
    #: Without it a failed read and a benchmark with no stored history at
    #: all both render as two dashes, under a code whose own text tells
    #: the operator to go and load price data. One of those two readers
    #: would be sent to fix something that is not broken, which is the
    #: failure-as-absence conflation this whole pass is about.
    driver_bounds_failed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "window_sessions": self.window_sessions,
            "driver_sessions": self.driver_sessions,
            "driver_returns_in_window": self.driver_returns_in_window,
            "driver_bounds_failed": self.driver_bounds_failed,
            "driver_first": (
                self.driver_first.isoformat() if self.driver_first else None
            ),
            "driver_last": (
                self.driver_last.isoformat() if self.driver_last else None
            ),
        }


class StressProvenance(str, Enum):
    """Where one holding's stressed move came from.

    The brief's own three words, and they are deliberately NOT `MoveSource`'s.
    That enum's `DIRECT` means "the user specified this move" in an immediate
    shock, which is an ASSUMED claim; here the same branch carries a MEASURED
    one. Reusing the word would tell a reader the 2008 return of a holding that
    existed in 2008 was something somebody typed.
    """

    #: Real stored prices over the scenario window. It happened.
    OBSERVED = "observed"
    #: Rebuilt from the fund's own published composition, each constituent then
    #: observed or modeled in turn. **Not this fund's historical performance**
    #: -- the composition is the one Ramos holds TODAY, so this says what a
    #: basket like the one the fund holds now would have done, which is a
    #: different claim from what the fund did and is labelled as one.
    LOOKTHROUGH = "lookthrough"
    #: Estimated from this security's own measured sensitivity. It did not
    #: happen, and the screen has to say so.
    MODELED = "modeled"
    #: Neither available. Keeps its weight, contributes nothing, is named.
    UNAVAILABLE = "unavailable"


#: How `shock.propagate_market_beta`'s vocabulary maps onto this one.
#:
#: The arithmetic is reused and the words are not, for the reason on
#: `StressProvenance`. `UNCHANGED` cannot occur on this path -- nothing here
#: holds a security still -- and is mapped to UNAVAILABLE rather than being
#: allowed to fall through to a default, because a silent default is how an
#: unhandled source would come to read as a measured zero.
_FROM_MOVE_SOURCE = {
    MoveSource.DIRECT: StressProvenance.OBSERVED,
    MoveSource.PROPAGATED: StressProvenance.MODELED,
    MoveSource.UNAVAILABLE: StressProvenance.UNAVAILABLE,
    MoveSource.UNCHANGED: StressProvenance.UNAVAILABLE,
}


def observed_path(
    spine: Sequence[date],
    days: Sequence[date],
    returns: Sequence[float],
) -> tuple[tuple[float, ...], int]:
    """A security's own wealth path over the scenario spine, and what it covers.

    **Paired by DATE, one session at a time, and never by position.** The spine
    is the benchmark's own sessions over the window; a security's series is its
    whole stored history. Walking the spine and looking the day up is the only
    construction under which a holding's level at a session is that holding's
    level at THAT session -- zipping two independently built series, or
    truncating to the shorter, puts a Tuesday's return on a Wednesday for every
    day after the first gap, silently and in the right general shape.

    A spine session this security has no stored return for advances the level by
    nothing. That is not a return of zero being invented: it is the absence of a
    return, and the level simply does not move on a day there is no observation
    to move it by. It is also EXACTLY the arithmetic `_window_return` already
    performs one level up -- that function compounds the days a security has and
    ignores the ones it does not -- so this makes an accepted rule visible per
    session rather than introducing a new one. What bounds it is
    `OBSERVED_SESSION_FLOOR`: a security covering less of the window than that
    is not OBSERVED at all, so the carried days can never be most of the line.

    Returns `(path, observed_sessions)`. The count is the evidence the screen
    prints beside the row, so a reader can see 354 of 356 rather than taking
    "observed" on trust.
    """
    index = {day: r for day, r in zip(days, returns)}
    out: list[float] = []
    level = 1.0
    seen = 0
    for day in spine:
        move = index.get(day)
        if move is not None and math.isfinite(move):
            step = 1.0 + move
            if step <= 0.0:
                # **The same refusal `levered_path` makes, and for the same
                # reason.** A stored return at or below -100% takes the level to
                # zero or through it; from there every later session compounds
                # arithmetic about a position that no longer exists, and a
                # negative level flips the sign of every subsequent move and can
                # end positive. In practice this is a bad bar rather than a real
                # total loss, and either way the honest answer is that this
                # security was not followed through this window. Returning
                # nothing drops it to its sensitivity, which the caller reports.
                return (), 0
            level *= step
            seen += 1
        out.append(level)
    return tuple(out), seen


def levered_path(
    driver: Sequence[float], beta: float
) -> tuple[float, ...] | None:
    """`PROD(1 + beta * r_t)` -- the driver's path, levered by one sensitivity.

    This is the modeled holding's whole claim: on each session of the event the
    security is estimated to have moved `beta` times what the market measurably
    did, and those estimates compound the way returns compound. Nothing is
    invented for a day the market did not trade, because the driver supplies the
    sessions.

    **A step that wipes the position out returns `None` rather than a number.**
    `1 + beta * r_t <= 0` is a total loss or worse, at which point there is no
    wealth left to compound and every later session is arithmetic about a
    quantity that does not exist -- a negative level would then flip the sign of
    every subsequent move and could even end positive. A high beta against a
    severe session is exactly where that becomes reachable, which is to say
    exactly where a reader would most trust the answer. The holding is reported
    UNAVAILABLE instead, with its reason, which is this product's standing rule
    for an estimate it cannot stand behind.
    """
    if not math.isfinite(beta):
        return None
    out: list[float] = []
    level = 1.0
    for move in driver:
        step = 1.0 + beta * move
        if not math.isfinite(step) or step <= 0.0:
            return None
        level *= step
        out.append(level)
    return tuple(out)


def overlay(
    parts: Sequence[tuple[float, Sequence[float]]], sessions: int
) -> tuple[float, ...]:
    """`1 + SUM w_i * (W_i,t - 1)` -- buy-and-hold, at today's weights.

    The one combining rule in this module, used at both grains: a portfolio over
    its holdings, and a fund over its constituents (there with each weight
    divided by the resolved share, which is the rescale `look_through` already
    applies to the single-period move).

    Two properties make it the right one, and both are arithmetic rather than
    preference. It is 1.0 at t=0 whatever the weights sum to, so weight that
    resolved to nothing leaves the line starting where it should instead of
    dragging it; and its final value is `SUM w_i * move_i`, which is the number
    `summarise` already computes and the screen already prints. The headline and
    the end of the graph are one expression evaluated once, not two expressions
    that have to be kept in step.

    A part whose path is the wrong length is dropped rather than padded. Padding
    is how a short series comes to describe a window it does not cover.
    """
    out = [1.0] * sessions
    for weight, path in parts:
        if len(path) != sessions or not math.isfinite(weight):
            continue
        for i, level in enumerate(path):
            out[i] += weight * (level - 1.0)
    return tuple(out)


def path_reconciles(
    impact: float | None, path: Sequence[float], *, tolerance: float | None = None
) -> bool:
    """Does the graph end where the headline says it does?

    The identity is exact by construction -- `overlay`'s last value IS the
    weighted sum -- so, like `shock.reconcile`, this exists to catch a future
    edit that computes one of them some other way. A graph whose last point
    disagrees with the figure printed above it is the single worst thing this
    section could render, because both look equally settled.
    """
    if impact is None or not path:
        return False
    limit = RECONCILIATION_TOLERANCE if tolerance is None else tolerance
    return abs((path[-1] - 1.0) - impact) <= limit


def provenance_of(move: SecurityMove) -> StressProvenance:
    """One propagated move's provenance, in this module's vocabulary."""
    return _FROM_MOVE_SOURCE.get(move.source, StressProvenance.UNAVAILABLE)


@dataclass(frozen=True, slots=True)
class StressedHolding:
    """One holding's modeled response, and the basis for claiming it."""

    ticker: str
    #: The weight the book carries TODAY. Never rescaled.
    weight: float
    move: float | None
    contribution: float | None
    provenance: StressProvenance
    #: The beta that produced a modeled move. `None` for an observed one, which
    #: needed no coefficient.
    coefficient: float | None = None
    note: str = ""
    #: **Look-through only.** How much of the fund resolved to a move, and how
    #: much of the fund its published composition covers at all. Carried so the
    #: holding-level table can show what the estimate rests on rather than
    #: asking a reader to take the number on trust.
    resolved_share: float | None = None
    disclosed_share: float | None = None
    constituents: int = 0
    #: The window a holding's OWN observations cover, where it has any. `None`
    #: for a modeled or look-through holding, which observed nothing itself.
    observed_sessions: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight": self.weight,
            "move": self.move,
            "contribution": self.contribution,
            "provenance": self.provenance.value,
            "coefficient": self.coefficient,
            "note": self.note,
            "resolved_share": self.resolved_share,
            "disclosed_share": self.disclosed_share,
            "constituents": self.constituents,
            "observed_sessions": self.observed_sessions,
        }


@dataclass(frozen=True, slots=True)
class ModeledStress:
    """Today's portfolio against a historical environment. **Modeled.**

    Deliberately a different type from `HistoricalReplay`, and it stays one:
    no `max_drawdown`, no `worst_day`, no `recovered_on`, no `volatility`. Those
    are readings of what a book actually did, and a reader who found them here
    would have no way to tell this from a replay.

    **It does now carry a path, and that reverses a decision this file used to
    state.** The earlier reasoning was that a single-factor estimate of a
    window's TOTAL move has no daily path -- true of that construction, and the
    reason the construction changed. The estimate is now assembled session by
    session off the benchmark's own measured daily returns, so a path is not an
    interpolation of the headline; the headline is the end of the path. The
    header note sets out the arithmetic and `path_reconciles` enforces it.

    The path is a SCENARIO-LOCAL object. It is never a price, never a return
    series for any security, and nothing writes it anywhere near stored history.
    """

    scenario_key: str
    scenario_name: str
    start: date | None = None
    end: date | None = None

    #: What the book is called, for the chart's legend. A line labelled "This
    #: portfolio" beside a benchmark named in full reads as a line nobody owns.
    portfolio_name: str = ""

    #: The benchmark whose measured move drives the model, and that move.
    benchmark_label: str = ""
    market_move: float | None = None

    holdings: tuple[StressedHolding, ...] = ()
    #: Sum of `weight * move` over observed and modeled holdings, which is also
    #: the final value of `path`. A PARTIAL sum whenever anything is
    #: unavailable, which `represented_share` quantifies.
    impact: float | None = None

    #: The portfolio's modeled wealth path over the window, indexed to 1.0
    #: before the first session, with `path_days` its sessions. Empty when no
    #: path could be built, which is not the same as a flat one.
    path: tuple[float, ...] = ()
    path_days: tuple[date, ...] = ()
    #: The driver's OWN observed wealth path over the same sessions. Carried so
    #: the chart can show the market conditions beside the estimate they
    #: produced, and labelled observed because that is what it is.
    driver_path: tuple[float, ...] = ()

    #: How many holdings the BOOK has, counted independently of `holdings`.
    #:
    #: The reconciliation's second term, and the reason it is not decorative.
    #: `reconciles` compared three shares that are all computed from one tuple by
    #: dividing by that tuple's own total -- so they summed to one for ANY input,
    #: including a book half of whose holdings had been dropped before it got
    #: here. A guard that cannot fail is worse than no guard, because it reads as
    #: one. Counted from the portfolio draft, which is the authority on what the
    #: book contains.
    book_holdings: int = 0

    #: The window the OBSERVED returns actually cover, which is not always the
    #: scenario's own. Carried so the screen can say so rather than implying the
    #: two are the same.
    observed_start: date | None = None
    observed_end: date | None = None
    observed_sessions: int = 0

    #: Shares of GROSS exposure. Gross for the reason `Coverage` uses it: a
    #: long/short book can be fully covered on net while most of its risk is
    #: missing.
    direct_share: float = 0.0
    #: Gross exposure rebuilt from a fund's published composition.
    lookthrough_share: float = 0.0
    modeled_share: float = 0.0
    unavailable_share: float = 0.0
    cash_weight: float = 0.0

    status: ScenarioStatus = ScenarioStatus.INSUFFICIENT_HISTORY
    note: str = ""
    warnings: tuple[str, ...] = ()

    #: Why there is no path to draw, recorded WHERE the path is
    #: withheld. Empty whenever `path` is populated.
    #:
    #: It exists because the screen used to work this out by matching
    #: `"chart"` or `"path"` against the warning text -- which missed a
    #: read failure, whose sentence contains neither word, and which a
    #: book holding UiPath (ticker `PATH`) could satisfy with a coverage
    #: note. A cause inferred from prose is a cause that can be wrong,
    #: and an absence stating the wrong reason is worse than one stating
    #: none: it sends the reader to fix something that is not broken.
    chart_withheld: str = ""

    #: The same reason as a `StressWithheld` value. **Set wherever
    #: `chart_withheld` is, and also on the branches that withhold the
    #: whole FIGURE rather than only the chart** -- an unresolved
    #: benchmark, a window the driver does not reach, a represented
    #: share under the floor. Those return before a chart is ever
    #: considered, so a code carried only beside `chart_withheld`
    #: would be empty for exactly the cases that most need
    #: identifying.
    chart_withheld_code: str = ""

    #: How far the driver reaches, for a reader comparing two
    #: deployments. Populated on every refusal that got far enough to
    #: know, and on success too, so the figures a reader checks
    #: against are the same ones either way.
    diagnostic: StressDiagnostic | None = None

    @property
    def represented_share(self) -> float:
        """How much of the book the impact figure actually speaks for.

        Observed plus look-through plus modeled. **This is the availability test
        for a modeled stress**, and it is a different question from the one
        `Coverage.gross_covered` answers for a replay: that one asks how much of
        the book has stored bars inside the window, and the answer for a book
        holding 2024 listings is correctly a third. A modeled stress asks how
        much of the book resolved to SOME defensible basis, which is what
        `USABLE_COVERAGE_FLOOR` is measured against.
        """
        return self.direct_share + self.lookthrough_share + self.modeled_share

    @property
    def reconciles(self) -> bool:
        """Do the three shares account for the whole book?

        The invariant the screen's percentages rest on, and it has TWO terms
        because the first one alone could not fail.

        The shares summing to one is necessary and says almost nothing: they are
        four slices of one tuple divided by that tuple's own total, so they sum
        to one whether or not the tuple is the whole book. The second term is
        what makes this a measurement -- the holdings accounted for here have to
        be as many as the book actually has, counted from the draft rather than
        from the same list being checked.
        """
        total = (
            self.direct_share
            + self.lookthrough_share
            + self.modeled_share
            + self.unavailable_share
        )
        if not self.holdings:
            return total == 0.0 and self.book_holdings == 0
        if abs(total - 1.0) > RECONCILIATION_TOLERANCE:
            return False
        # An independent count, or nothing to check against. Zero is treated as
        # "not supplied" rather than as "an empty book", because a caller that
        # forgot to set it must not thereby pass.
        return self.book_holdings > 0 and len(self.holdings) == self.book_holdings

    @property
    def available(self) -> bool:
        return self.status in (
            ScenarioStatus.AVAILABLE,
            ScenarioStatus.PARTIAL_COVERAGE,
        )

    def by_provenance(self, kind: StressProvenance) -> tuple[StressedHolding, ...]:
        return tuple(h for h in self.holdings if h.provenance is kind)

    def as_dict(self) -> dict[str, Any]:
        return {
            "scenario_key": self.scenario_key,
            "scenario_name": self.scenario_name,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "benchmark_label": self.benchmark_label,
            "portfolio_name": self.portfolio_name,
            "market_move": self.market_move,
            # Days as ISO strings: the payload crosses into a renderer and a
            # `date` is not JSON. The chart pairs by the string, which is the
            # same identity the engine paired by.
            "path": [
                {"day": day.isoformat(), "value": level - 1.0}
                for day, level in zip(self.path_days, self.path)
            ],
            "driver_path": [
                {"day": day.isoformat(), "value": level - 1.0}
                for day, level in zip(self.path_days, self.driver_path)
            ],
            "path_sessions": len(self.path),
            "path_final": (self.path[-1] - 1.0) if self.path else None,
            "path_reconciles": path_reconciles(self.impact, self.path),
            "holdings": [h.as_dict() for h in self.holdings],
            "impact": self.impact,
            "book_holdings": self.book_holdings,
            "observed_start": (
                self.observed_start.isoformat() if self.observed_start else None
            ),
            "observed_end": (
                self.observed_end.isoformat() if self.observed_end else None
            ),
            "observed_sessions": self.observed_sessions,
            "direct_share": self.direct_share,
            "lookthrough_share": self.lookthrough_share,
            "modeled_share": self.modeled_share,
            "unavailable_share": self.unavailable_share,
            "represented_share": self.represented_share,
            "cash_weight": self.cash_weight,
            "reconciles": self.reconciles,
            "status": self.status.value,
            "note": self.note,
            "warnings": list(self.warnings),
            "chart_withheld": self.chart_withheld,
            "chart_withheld_code": self.chart_withheld_code,
            "diagnostic": (
                self.diagnostic.as_dict() if self.diagnostic else None
            ),
            #: Said in the payload as well as on the screen, so an API consumer
            #: cannot read these as observed history either.
            "evidence": "modeled",
        }


def summarise(
    holdings: tuple[StressedHolding, ...],
) -> tuple[float | None, float, float, float, float]:
    """`(impact, direct, lookthrough, modeled, unavailable)`.

    Shares are of GROSS exposure and are computed from the weights the book
    carries today. Nothing is renormalized: the denominator is the whole book's
    gross weight, so an unavailable holding reduces the represented share rather
    than quietly inflating everyone else's.

    `impact` is `None` when nothing could be placed at all, which is a different
    statement from an impact of zero and renders differently.
    """
    gross = math.fsum(abs(h.weight) for h in holdings)
    if gross <= 0.0:
        return None, 0.0, 0.0, 0.0, 0.0

    def share(kind: StressProvenance) -> float:
        return (
            math.fsum(abs(h.weight) for h in holdings if h.provenance is kind) / gross
        )

    direct = share(StressProvenance.OBSERVED)
    lookthrough = share(StressProvenance.LOOKTHROUGH)
    modeled = share(StressProvenance.MODELED)
    unavailable = share(StressProvenance.UNAVAILABLE)

    placed = [h for h in holdings if h.contribution is not None]
    impact = math.fsum(h.contribution for h in placed) if placed else None
    return impact, direct, lookthrough, modeled, unavailable


@dataclass(frozen=True, slots=True)
class LookThrough:
    """One fund's window move, rebuilt from its own published composition.

    `move` is `None` when the fund could not be rebuilt, and `reason` says which
    of the three refusals applied. Nothing here is renormalised silently:
    `resolved` and `disclosed` are both carried so a reader can see exactly how
    much of the fund the estimate rests on.
    """

    ticker: str
    move: float | None
    #: Weight of the fund that resolved to a constituent move, as a fraction of
    #: the fund rather than of the portfolio.
    resolved: float
    #: Weight of the fund its published composition covers at all.
    disclosed: float
    constituents: int
    #: The rebuilt fund's own wealth path over the scenario spine, indexed to
    #: 1.0. Empty where no path could be assembled, which is a different state
    #: from a refused rebuild and is why it is not simply `move is None`.
    path: tuple[float, ...] = ()
    #: How the resolved constituents were resolved. **Carried because without it
    #: a rebuild made entirely of beta estimates is indistinguishable from one
    #: made of measured history, and the two are not the same claim.** The
    #: holding-level table prints the split.
    observed_constituents: int = 0
    modeled_constituents: int = 0
    reason: str = ""


def look_through(
    ticker: str,
    constituents: Sequence[tuple[float, float | None]],
    *,
    disclosed: float | None = None,
    observed: int = 0,
) -> LookThrough:
    """A fund's modeled window move from `(weight, move)` pairs. **Pure.**

    Each pair is one published constituent: its weight as a fraction of the fund,
    and the move estimated for it over the scenario window -- `None` where none
    could be. Which of those moves is observed and which is itself modeled is
    decided by the caller and recorded there; this function does the arithmetic
    and the refusals, and nothing else.

        move = sum(w_i * m_i) / sum(w_i)   over the constituents that resolved

    **The division is a rescale and it is the reason both floors exist.** A
    fund's return is the weighted sum over all of its holdings, so estimating it
    from part of them means assuming the rest behaved like the part -- which is
    the claim this codebase refuses to make about an ETF's undisclosed tail
    everywhere else. It is permitted here only because the floors keep the part
    at 95% or more of the whole, and the share it rests on is reported beside
    the figure rather than being absorbed into it.

    Refused, by name, when:

      * the composition covers less than `LOOKTHROUGH_DISCLOSED_FLOOR` of the
        fund -- a fund disclosing 44% of itself is not described by its top 250
        names;
      * less than `LOOKTHROUGH_RESOLVED_FLOOR` of the disclosure resolves to a
        move -- constituents with no price history and no measurable
        sensitivity;
      * nothing resolves at all, or the resolved weight is not positive.

    **A composition carrying a negative weight is refused outright**, and that
    is the resolution of a contradiction review found between this code and its
    own comment. The first version took `abs()` of every weight and then claimed
    in prose that a published short reduced the fund's move; it did the opposite,
    adding the short's move as though it were a long -- the exact error
    `risk.decomposition` refuses to make one layer up.

    Signing the numerator alone does not fix it, because the DIVISOR then has no
    honest form: net resolved weight approaches zero for an offsetting
    composition and the rescale explodes, while gross overstates the fund and
    lets `resolved` exceed `disclosed` so the floors pass when they should not.
    A long/short composition has no defensible single-scale rebuild, so it does
    not get one. CLIP's shape -- positive bills against a negative cash line,
    netting to 100% and grossing to 110% -- is the real case this refuses, and
    refusing costs it nothing: it has its own long history and is measured or
    modeled like any other holding.

    A refusal returns `move=None`, never a zero and never a partial figure
    presented as a whole one.
    """
    # **No metric in this application is ever NaN or infinity**, and a
    # composition comes from a database rather than from a constructor that
    # already refused one. A NaN weight would sail through every comparison
    # below -- `nan < 0.95` is False, so the floors would PASS -- and return
    # `move=nan`, which `Metric.of` and the `design.py` formatters would then
    # each refuse further downstream, having already been counted into the
    # represented share. Dropped at the door instead: a row whose weight is not
    # a real number is not a published weight, and a move that is not a real
    # number did not resolve.
    pairs = [
        (float(w), m if m is not None and math.isfinite(m) else None)
        for w, m in constituents
        if w
    ]
    count = sum(1 for _, m in pairs if m is not None)
    unreadable = [w for w, _ in pairs if not math.isfinite(w)]
    negative = [w for w, _ in pairs if w < 0.0]
    published = math.fsum(w for w, _ in pairs)
    # The summary's own disclosed weight where the caller has one and it says
    # something, because that is the fund's statement about itself. A NULL
    # `disclosed_weight` is coerced to 0.0 one layer down, so zero means "the
    # summary does not know" rather than "the fund publishes nothing" -- the
    # published rows are the fallback, and `_lookthrough` now hands over EVERY
    # weighted row including the ones with no usable ticker, so that fallback is
    # the whole composition rather than only its investable part.
    covered = (
        float(disclosed) if disclosed is not None and disclosed > 0.0 else published
    )
    resolved = math.fsum(w for w, m in pairs if m is not None)

    def no(reason: str) -> LookThrough:
        return LookThrough(
            ticker=ticker,
            move=None,
            resolved=resolved,
            disclosed=covered,
            constituents=count,
            observed_constituents=min(observed, count),
            modeled_constituents=max(0, count - min(observed, count)),
            reason=reason,
        )

    if unreadable:
        # **Refused, not dropped.** Skipping the row would take its weight out
        # of the denominator too, so a fund with one unreadable line would read
        # as fully published and fully resolved -- the floors would pass on a
        # composition nobody can total. A weight that is not a real number means
        # this snapshot cannot be totalled, which is a refusal.
        return no(
            f"{ticker} publishes {len(unreadable)} holding(s) whose weight is "
            "not a readable number, so its composition cannot be totalled."
        )
    if not pairs or covered <= 0.0 or not math.isfinite(covered):
        return no(f"{ticker} has no stored composition to rebuild it from.")
    if negative:
        return no(
            f"{ticker} publishes {len(negative)} holding(s) at a negative "
            "weight, so it has no single scale a rebuild could be measured on. "
            "It is estimated from its own sensitivity instead rather than "
            "having a short counted as a long."
        )
    if covered < LOOKTHROUGH_DISCLOSED_FLOOR:
        return no(
            f"{ticker} publishes {covered * 100:.1f}% of itself, below the "
            f"{LOOKTHROUGH_DISCLOSED_FLOOR * 100:.0f}% a rebuild needs. Its "
            "undisclosed remainder is not assumed to resemble what it does "
            "publish."
        )
    if resolved <= 0.0:
        return no(
            f"None of {ticker}'s published holdings could be measured or "
            "modeled over this window."
        )
    # **Against the whole fund, not against what it discloses.** See the note on
    # the floors: composing two 95% checks guarantees only 90.25%.
    if resolved < LOOKTHROUGH_RESOLVED_FLOOR:
        return no(
            f"Only {resolved * 100:.1f}% of {ticker} could be measured or "
            f"modeled holding by holding, below the "
            f"{LOOKTHROUGH_RESOLVED_FLOOR * 100:.0f}% a rebuild needs."
        )

    weighted = math.fsum(w * m for w, m in pairs if m is not None)
    return LookThrough(
        ticker=ticker,
        move=weighted / resolved,
        resolved=resolved,
        disclosed=covered,
        constituents=count,
        observed_constituents=min(observed, count),
        modeled_constituents=max(0, count - min(observed, count)),
    )

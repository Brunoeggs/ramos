"""One historical-window replay, over an already-aligned return matrix.

**The definition of what a historical stress period MEANS, in one place.**

`pipeline.scenarios.replay` arrives at that definition the long way: it loads
price bars from `window.start`, runs Phase 2's `analyze` pinned to the window,
and reads `result.returns.cumulative` and `result.drawdown.max_drawdown` off
it. That is the authoritative semantic, and it is authoritative because it is
what the Scenarios screen has always published.

What it cannot do is answer for a portfolio that is not in the database. The
Strategies Risk surface compares a saved book against a PROPOSAL -- weights
that exist only inside the request -- and it runs with the database session
already closed. So the two surfaces cannot share a function that takes a
connection and a portfolio id; they have to share the arithmetic underneath
one.

This is that arithmetic, expressed over the aligned matrix both surfaces
already hold, composed from exactly the primitives `analyze` composes:

    build_portfolio_series   the weights, the policy, the drift
    return_metrics           the cumulative return
    drawdown_metrics         the maximum drawdown, and the worst episode

---------------------------------------------------------------------------
THE TWO RULES THAT WERE GETTING THIS WRONG
---------------------------------------------------------------------------

Part 7 first measured a stress period by slicing the portfolio's own path for
the whole analysis window. It produced plausible numbers that disagreed with
the Scenarios screen for a period of the same name, and the disagreement was
disclosed in prose rather than resolved. Both halves of it live here now:

**THE OPENING SESSION IS A BASE, NOT A RETURN.** `load_security_inputs(start=
window.start)` loads bars *from* that date, so the first return Phase 2 sees
is dated on the window's SECOND session -- the move into the peak belongs to
the period before. A slice of a continuous series includes that move, because
its return dated on the window's first day was computed against the bar
before it. One window, one extra day of crash, no indication.

**WEIGHTS START AT THE WINDOW.** A replay builds the series from the window's
first session, so the weights entering it are the portfolio's stated weights
and they drift from there under its own policy. A slice inherits whatever
drift had accumulated since the analysis began, which for a book analysed
over nineteen years is not the portfolio anybody asked about.

---------------------------------------------------------------------------
WHERE THE EQUIVALENCE HOLDS, AND WHERE IT DOES NOT
---------------------------------------------------------------------------

Stated rather than implied, because "the same calculation" is a claim that
has to be true at its edges as well as its middle.

It holds for a WEIGHT-MODEL book: the vector handed in is the portfolio's own
target weights, which is what `analyze` resolves for such a book whatever
window it is pinned to.

It does NOT hold for a SHARE-QUANTITY book. `analyze` re-values the share
quantities at the window's own first priced session, so the weights entering
the period are that day's, while this is handed one vector valued at the
analysis start. The caller knows which kind of book it has and is the one
that must say so -- `optimize.history` does, on the screen.

It is also narrower in one direction by design: this refuses a period the
analysis calendar cannot reach, where `replay` may still publish one from its
own price load. Refusing to answer is not a disagreement about an answer.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from ramos.analytics.metrics import (
    DrawdownEpisode,
    drawdown_metrics,
    return_metrics,
)
from ramos.analytics.series import (
    UnsupportedRebalancePolicy,
    build_portfolio_series,
)
from ramos.portfolio.types import RebalancePolicy
from ramos.scenarios.types import HistoricalWindow

# **THERE IS NO MINIMUM-SESSION THRESHOLD HERE, AND THERE WAS ONE.**
#
# Part 7 shipped `MINIMUM_SESSIONS = 10`, which read as prudence and was a
# second coverage rule on one of the two surfaces: the canonical calculation
# has no such floor, so a short period Scenarios reports, Strategies Risk
# refused -- for the same portfolio, over the same dates, under the same name.
#
# The canonical rule is `pipeline.scenarios.replay`'s, and the claim made here
# is narrow on purpose: **its only test of LENGTH is `result.has_series`.** A
# replay publishes a figure when a portfolio return series could be built over
# the window and declines when one could not, and it applies no session count
# above that. It does have other refusals -- gross coverage below
# `MINIMUM_GROSS_COVERAGE`, a book with no holdings, a covered sleeve with no
# positive net value -- and none of them is a length test, which is why they
# are not reproduced here and why this is not a claim that the two surfaces
# refuse in all the same places. The paragraph on scope above says where they
# differ.
#
# The metrics carry the same length rule a layer down. `return_metrics` and
# `drawdown_metrics` withhold everything on an EMPTY series, and the figures
# this reading publishes -- the cumulative return and the maximum drawdown --
# carry no floor at all. Their `MIN_DAYS_FOR_*` constants are real and
# untouched, but they guard the annualized return, the volatility, the ratios
# and the tail, none of which is read here. A cumulative return and a maximum
# drawdown are defined on one return, and that is the definition both screens
# now answer from.


@dataclass(frozen=True, slots=True)
class WindowReading:
    """What one portfolio did over one historical window.

    **Two metrics, two names, and they are never merged.** A window's
    cumulative total return and its deepest peak-to-trough fall are different
    quantities; neither is annualized, because annualizing a five-week crash
    produces a number nobody can act on.
    """

    available: bool = False
    #: Returns actually used. One fewer than the window's sessions where the
    #: analysis reaches back before it, because the first is then the base the
    #: rest are measured against -- and all of them where the analysis begins
    #: INSIDE the period, because there is no move into it to exclude.
    sessions: int = 0
    #: The first and last day carrying a RETURN in this reading.
    effective_start: date | None = None
    effective_end: date | None = None
    cumulative_return: float | None = None
    max_drawdown: float | None = None
    worst: DrawdownEpisode | None = None
    note: str = ""


def _finite(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return value


def replay_over(
    window: HistoricalWindow,
    days: Sequence[date],
    asset_returns: Mapping[str, Sequence[float]],
    weights: Mapping[str, float],
    *,
    policy: RebalancePolicy = RebalancePolicy.QUARTERLY,
    threshold_bps: int | None = None,
    trading_days_per_year: int = 252,
) -> WindowReading:
    """Replay one window from an aligned matrix, as the Scenarios screen does.

    `days` and every column of `asset_returns` must already be on one
    calendar; that is `marketdata.calendar.align_series`' job and doing it
    again here would be a second interpretation of the window.

    `weights` are signed fractions of net asset value, which is the same
    precondition `build_portfolio_series` states -- `1 - sum(weights)` is read
    as cash.
    """
    span = [i for i, day in enumerate(days) if window.start <= day <= window.end]
    if not span:
        return WindowReading(
            note="This analysis holds no sessions inside the period."
        )

    # **Drop the opening session -- but only when it IS the move into the
    # period.**
    #
    # `pipeline.scenarios.replay` loads bars from `window.start`, so its first
    # bar is a base and its first return is the next session. A return dated
    # on the window's first session in a CONTINUOUS matrix was measured
    # against the bar before it, which is outside the period, so dropping it
    # reproduces that.
    #
    # That argument needs the calendar to actually reach back before the
    # window. Where the analysis BEGINS inside the period -- every window this
    # code marks "partial" -- the first aligned session's return was measured
    # against a bar before the calendar, not before the window, and dropping
    # it throws away a genuine return and shifts the weights a session late.
    # Both reviewers found this independently.
    used = span[1:] if days[0] <= window.start else span

    # **The only LENGTH test is the canonical one: is there a return at all?**
    #
    # `replay` publishes a figure exactly when `analyze` could build a series
    # over the window, and withholds one when it could not. No session floor
    # sits above that anywhere on the canonical path, so none sits here -- a
    # short period is measured, and it carries its own session count and its
    # own effective dates so a reader can see how little it covers.
    if not used:
        return WindowReading(
            note=(
                "This analysis holds one session inside the period, and it is "
                "the base a return would be measured from rather than a return."
            )
        )

    # **AN UNREPLAYABLE WEIGHT VECTOR REFUSES. IT DOES NOT RETURN ZERO.**
    #
    # `build_portfolio_series` takes an early return on an empty ticker set
    # and yields a series of 0.0, and it books a weighted ticker with no
    # column as cash. Either way the reading came back `available=True` with
    # "returned 0.00% and never drew down" -- measured, and for a book nobody
    # had measured at all. A holding silently becoming idle cash is the same
    # failure one step quieter: a real figure, diluted, with nothing to say so.
    if not weights:
        return WindowReading(
            note=(
                "No weight vector is available for this portfolio, so it "
                "cannot be replayed over this period."
            )
        )
    misaligned = sorted(
        ticker
        for ticker, column in asset_returns.items()
        if len(column) != len(days)
    )
    if misaligned:
        return WindowReading(
            note=(
                "These holdings are not aligned to this analysis's calendar, "
                "so the period cannot be replayed: " + ", ".join(misaligned)
            )
        )
    uncovered = sorted(t for t in weights if t not in asset_returns)
    if uncovered:
        return WindowReading(
            note=(
                "These holdings carry weight but have no return column, so "
                "their weight would be read as cash: " + ", ".join(uncovered)
            )
        )

    sub_days = [days[i] for i in used]
    sub_returns = {
        ticker: [column[i] for i in used] for ticker, column in asset_returns.items()
    }
    if not sub_returns:
        return WindowReading(
            note="No security column covers this period on the shared calendar."
        )

    # **Weights as stated, drifting from the window's own start.** The same
    # builder, the same policy and the same cash rule `analyze` uses one layer
    # up, which is what makes this the Scenarios screen's own arithmetic
    # rather than a second opinion about it.
    try:
        series = build_portfolio_series(
            days=sub_days,
            asset_returns=sub_returns,
            target_weights=dict(weights),
            policy=policy,
            threshold_bps=threshold_bps,
        )
    except UnsupportedRebalancePolicy as exc:
        # A threshold policy needs its basis-point figure, which this caller
        # does not carry. An unavailable reading with the reason beats a 500
        # on a page whose other six sections are fine.
        return WindowReading(note=f"This period could not be replayed: {exc}")
    if not series.returns:
        return WindowReading(
            note="No portfolio return series could be built over this period."
        )

    returns = return_metrics(series, trading_days_per_year=trading_days_per_year)
    drawdown = drawdown_metrics(series)
    return WindowReading(
        available=True,
        sessions=len(series.returns),
        effective_start=series.days[0] if series.days else None,
        effective_end=series.days[-1] if series.days else None,
        cumulative_return=_finite(returns.cumulative.value),
        max_drawdown=_finite(drawdown.max_drawdown.value),
        worst=drawdown.worst,
    )

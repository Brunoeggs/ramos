"""One historical-stress semantic, pinned. RC16 Part 7 closure.

Part 7 first measured a stress period by slicing the portfolio's own
continuous path for the whole analysis window, while `pipeline.scenarios`
loads price bars from `window.start` and runs Phase 2 pinned to the window.
The same named period produced two different numbers depending on which
screen you opened, and the first version of this feature disclosed that in
prose instead of fixing it.

`scenarios.windowed.replay_over` holds the semantic now. These tests pin the
two rules that were wrong and the refusals that used to be confident zeroes.
Pure: no database, no fixtures from the workspace.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from ramos.analytics.metrics import drawdown_metrics, return_metrics
from ramos.analytics.series import build_portfolio_series
from ramos.analytics.stats import compound
from ramos.portfolio.types import RebalancePolicy
from ramos.scenarios.types import HistoricalWindow
from ramos.scenarios.windowed import replay_over

WINDOW = HistoricalWindow(
    key="covid_crash_2020",
    name="COVID crash",
    start=date(2020, 2, 19),
    end=date(2020, 3, 23),
)
WEIGHTS = {"AAA": 0.6, "BBB": 0.4}


def _book(start: date = date(2019, 6, 3), sessions: int = 400):
    """A calendar that spans the window, and two very different holdings."""
    days = [start + timedelta(days=i) for i in range(sessions)]
    aaa = [
        0.0015
        if d < WINDOW.start
        else (-0.012 if d <= WINDOW.end else 0.004)
        for d in days
    ]
    bbb = [0.0002 for _ in days]
    return days, {"AAA": aaa, "BBB": bbb}


def test_the_opening_session_is_a_base_and_not_a_return():
    """**The rule that was costing a full percentage point.**

    `load_security_inputs(start=window.start)` loads bars FROM that date, so
    the first return Phase 2 sees is dated on the window's second session. A
    slice of a continuous series carries a return dated on the first session,
    measured against the bar before it -- which for a window opening at a
    market peak is the whole first leg of the fall.

    Measured on this book: -19.451% against -20.448%, 0.9965 points apart.
    """
    days, columns = _book()
    reading = replay_over(WINDOW, days, columns, WEIGHTS)
    assert reading.available, reading.note

    span = [i for i, d in enumerate(days) if WINDOW.start <= d <= WINDOW.end]
    assert reading.sessions == len(span) - 1
    assert reading.effective_start == days[span[1]]

    # What the slice produced, and it must not be what we produce now.
    whole = build_portfolio_series(
        days=days,
        asset_returns=columns,
        target_weights=WEIGHTS,
        policy=RebalancePolicy.QUARTERLY,
    )
    sliced = compound(list(whole.returns[span[0] : span[-1] + 1]))
    assert reading.cumulative_return is not None
    assert abs(reading.cumulative_return - sliced) > 1e-6, (
        "the opening session is still being counted as a return"
    )


def test_the_opening_session_is_kept_when_the_analysis_starts_inside_it():
    """A partial window has no move INTO it to exclude.

    The drop reproduces a price load that begins before the window. Where the
    calendar itself begins inside the period, the first aligned session's
    return was measured against a bar before the CALENDAR, not before the
    window -- so dropping it throws away a real return and starts the weights
    a session late. Both reviewers found this independently.
    """
    days, columns = _book(start=date(2020, 3, 1), sessions=120)
    assert days[0] > WINDOW.start
    span = [i for i, d in enumerate(days) if WINDOW.start <= d <= WINDOW.end]
    reading = replay_over(WINDOW, days, columns, WEIGHTS)
    assert reading.available, reading.note
    assert reading.sessions == len(span), "a genuine return was dropped"
    assert reading.effective_start == days[span[0]]


def test_the_weights_are_the_stated_ones_not_the_drifted_ones():
    """A replay starts from the portfolio's weights at the period, not from
    whatever drift had accumulated since the analysis began."""
    days, columns = _book()
    even = replay_over(WINDOW, days, columns, {"AAA": 0.6, "BBB": 0.4})
    heavy = replay_over(WINDOW, days, columns, {"AAA": 0.9, "BBB": 0.1})
    assert even.available and heavy.available
    assert even.cumulative_return != heavy.cumulative_return


def test_the_metrics_are_phase_2s_own():
    """Not "the same kind of figure" -- the same functions, bit for bit.

    `pipeline.scenarios.replay` reads `result.returns.cumulative` and
    `result.drawdown.max_drawdown` off `analyze`. This composes the identical
    builder and the identical two metric families over the window.
    """
    days, columns = _book()
    reading = replay_over(WINDOW, days, columns, WEIGHTS)
    span = [i for i, d in enumerate(days) if WINDOW.start <= d <= WINDOW.end]
    used = span[1:]
    pinned = build_portfolio_series(
        days=[days[i] for i in used],
        asset_returns={k: [v[i] for i in used] for k, v in columns.items()},
        target_weights=WEIGHTS,
        policy=RebalancePolicy.QUARTERLY,
    )
    assert reading.cumulative_return == return_metrics(pinned).cumulative.value
    assert reading.max_drawdown == drawdown_metrics(pinned).max_drawdown.value


def test_cumulative_return_and_max_drawdown_stay_two_quantities():
    """Neither is the other, and neither is annualized.

    A five-week crash annualized is a number nobody can act on, and this
    codebase has shipped the confusion of merging a window return with a
    peak-to-trough fall before.
    """
    days, columns = _book()
    reading = replay_over(WINDOW, days, columns, WEIGHTS)
    assert reading.cumulative_return is not None
    assert reading.max_drawdown is not None
    # The drawdown is measured against a running peak, so it is at least as
    # deep as the straight-line fall over the same window.
    assert reading.max_drawdown <= reading.cumulative_return + 1e-12


def test_an_unreplayable_weight_vector_refuses_instead_of_returning_zero():
    """**The confident zero this closed.**

    `build_portfolio_series` returns a series of 0.0 for an empty ticker set,
    and books a weighted ticker with no column as cash. Either way the reading
    came back available, with "returned 0.00% and never drew down" -- about a
    book nobody had measured.
    """
    days, columns = _book()
    for weights, why in (
        ({}, "no weight vector"),
        ({"ZZZ": 1.0}, "a weight with no column"),
    ):
        reading = replay_over(WINDOW, days, columns, weights)
        assert not reading.available, why
        assert reading.cumulative_return is None
        assert reading.max_drawdown is None
        assert reading.note

    short = {"AAA": columns["AAA"], "BBB": columns["BBB"][:-1]}
    misaligned = replay_over(WINDOW, days, short, WEIGHTS)
    assert not misaligned.available, "a misaligned column must refuse"
    assert "BBB" in misaligned.note


def test_a_window_the_analysis_cannot_reach_is_unavailable():
    """Never estimated, never extrapolated backwards."""
    days, columns = _book()
    gfc = HistoricalWindow(
        key="gfc_2008",
        name="Global financial crisis",
        start=date(2007, 10, 9),
        end=date(2009, 3, 9),
    )
    reading = replay_over(gfc, days, columns, WEIGHTS)
    assert not reading.available
    assert reading.cumulative_return is None
    assert reading.note


def test_a_short_window_is_measured_rather_than_refused_by_a_local_threshold():
    """**There is no session floor on this surface, and there was one.**

    `MINIMUM_SESSIONS = 10` was a second coverage rule that existed on one of
    the two screens: a short period the canonical calculation reports, this
    refused -- same portfolio, same dates, same name. The canonical gate is
    `replay`'s own `has_series`, which is satisfied by one return, so six
    returns are measured and the reading carries its own session count.
    """
    days, columns = _book(start=date(2020, 3, 18), sessions=90)
    span = [i for i, d in enumerate(days) if WINDOW.start <= d <= WINDOW.end]
    assert 0 < len(span) < 10, "this fixture must sit under the removed floor"

    reading = replay_over(WINDOW, days, columns, WEIGHTS)
    assert reading.available, reading.note
    assert reading.sessions == len(span)
    assert reading.effective_start == days[span[0]]
    assert reading.cumulative_return is not None
    assert reading.max_drawdown is not None


def test_one_return_is_enough_because_that_is_the_canonical_floor():
    """**The boundary the removed floor was hiding, pinned at exactly one.**

    The test above runs six returns, so a reinstated floor of anything up to
    six would still pass it. This is the smallest reading the canonical rule
    admits: a calendar reaching back before the period, two sessions inside
    it, the first spent as the base. Any floor of two or more fails here.

    The figure is asserted against hand-computed arithmetic rather than
    against `is not None`, because a hardcoded zero satisfies the weaker form
    -- and a confident zero is the exact failure this module was written to
    close.
    """
    days = [
        WINDOW.start - timedelta(days=4),
        WINDOW.start,
        WINDOW.start + timedelta(days=1),
    ]
    columns = {"AAA": [0.001, -0.02, -0.05], "BBB": [0.0, 0.0, 0.01]}
    reading = replay_over(WINDOW, days, columns, WEIGHTS)

    assert reading.available, reading.note
    assert reading.sessions == 1, "the opening session is the base, not a return"
    assert reading.effective_start == days[2]
    assert reading.effective_end == days[2]
    # One session of a 60/40 book: 0.6 * -0.05 + 0.4 * 0.01.
    expected = 0.6 * -0.05 + 0.4 * 0.01
    assert reading.cumulative_return == pytest.approx(expected)
    assert reading.max_drawdown == pytest.approx(expected)


def test_a_period_holding_no_return_is_unavailable():
    """The canonical gate is not a threshold -- it is whether a return exists.

    One session inside the period, with the calendar reaching back before it,
    is the base a return would be measured from rather than a return. That is
    `analyze` declining to build a series, which is the one condition
    `pipeline.scenarios.replay` withholds a figure on.

    The note is asserted, not merely required to be non-empty: three later
    guards also refuse with a reason, and a test that accepts any of them
    cannot tell this branch from a series that failed to build.
    """
    days = [WINDOW.start - timedelta(days=4), WINDOW.start]
    columns = {"AAA": [0.001, -0.02], "BBB": [0.0, 0.0]}
    reading = replay_over(WINDOW, days, columns, WEIGHTS)
    assert not reading.available
    assert reading.sessions == 0
    assert reading.cumulative_return is None
    assert reading.max_drawdown is None
    assert "one session" in reading.note, reading.note
    assert "base" in reading.note, reading.note

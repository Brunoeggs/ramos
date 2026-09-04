"""Pure tests for the correlation, diversification and geometry modules.

No database, no engine, no HTTP. Everything here is a function of a matrix and a
weight vector, which is what makes these the tests worth having: the failure modes
they cover are all ones that produce a confident wrong number rather than an
error, so nothing downstream would catch them.
"""

from __future__ import annotations

import math

import pytest

from ramos.cockpit import chord
from ramos.cockpit import diversification as div
from ramos.risk import pairs as pairing
from ramos.risk.matrix import RiskMatrix


def matrix(tickers, rho):
    """A correlation matrix with every off-diagonal equal to `rho`."""
    order = len(tickers)
    cells = tuple(
        tuple(1.0 if i == j else rho for j in range(order)) for i in range(order)
    )
    return RiskMatrix(tickers=tuple(tickers), cells=cells, basis="correlation")


def from_pairs(tickers, values):
    """A matrix from an explicit `{(a, b): rho}` mapping. Diagonal is 1.0."""
    rows = []
    for i, a in enumerate(tickers):
        row = []
        for j, b in enumerate(tickers):
            if i == j:
                row.append(1.0)
            else:
                row.append(values.get((a, b), values.get((b, a), 0.0)))
        rows.append(tuple(row))
    return RiskMatrix(tickers=tuple(tickers), cells=tuple(rows), basis="correlation")


# ============================================================ measurability


def test_a_security_that_never_moved_is_not_a_perfect_diversifier():
    """The single most dangerous reading in this whole area.

    `correlation_matrix` gives a zero-variance security a diagonal of 0.0 rather
    than 1.0, so every pair involving it reads exactly 0.0 — indistinguishable
    from a genuinely uncorrelated holding if you only look at the cell. Ranked
    naively it becomes the best diversifier in the book and gets shown to somebody
    as a finding about their portfolio.
    """
    cells = (
        (1.0, 0.8, 0.0),
        (0.8, 1.0, 0.0),
        (0.0, 0.0, 0.0),  # FLAT never moved: whole row, column and diagonal zero
    )
    m = RiskMatrix(tickers=("AAA", "BBB", "FLAT"), cells=cells, basis="correlation")

    assert pairing.measurable(m) == ("AAA", "BBB")
    assert pairing.unmeasurable(m) == ("FLAT",)

    ranked = pairing.ranked(m, {"AAA": 0.4, "BBB": 0.4, "FLAT": 0.2})
    assert [(p.a, p.b) for p in ranked] == [("AAA", "BBB")]
    assert all("FLAT" not in (p.a, p.b) for p in ranked)

    least = pairing.extremes(m, {"AAA": 0.4, "BBB": 0.4, "FLAT": 0.2})[1]
    assert least is not None and "FLAT" not in (least.a, least.b)


def test_the_unmeasurable_holding_is_reported_not_dropped():
    cells = ((1.0, 0.5, 0.0), (0.5, 1.0, 0.0), (0.0, 0.0, 0.0))
    m = RiskMatrix(tickers=("AAA", "BBB", "FLAT"), cells=cells, basis="correlation")
    built = chord.build(m, {"AAA": 0.4, "BBB": 0.4, "FLAT": 0.2})
    assert built.available
    assert built.unmeasurable == ("FLAT",)
    assert [s.ticker for s in built.segments] == ["AAA", "BBB"]


@pytest.mark.parametrize("diagonal", [0.0, 0.2, 0.5])
def test_a_diagonal_at_or_below_the_threshold_is_unmeasurable(diagonal):
    cells = ((diagonal, 0.9), (0.9, 1.0))
    m = RiskMatrix(tickers=("AAA", "BBB"), cells=cells, basis="correlation")
    assert "AAA" not in pairing.measurable(m)


# ============================================================ pairs


def test_ranking_never_emits_a_self_pair_or_a_duplicate():
    m = matrix(("A", "B", "C", "D"), 0.5)
    ranked = pairing.ranked(m, {t: 0.25 for t in "ABCD"})
    assert len(ranked) == 6  # C(4,2)
    assert all(p.a != p.b for p in ranked)
    assert len({frozenset((p.a, p.b)) for p in ranked}) == 6


def test_material_ordering_puts_a_big_pair_ahead_of_a_stronger_tiny_one():
    """The reason `by="material"` exists.

    A 0.99 correlation between two 0.4% holdings is arithmetically the top of the
    list and practically nothing. Ordering by correlation alone puts it first and
    tells a reader their risk comes from somewhere it does not.
    """
    m = from_pairs(("BIG1", "BIG2", "TINY1", "TINY2"), {
        ("BIG1", "BIG2"): 0.60,
        ("TINY1", "TINY2"): 0.99,
    })
    weights = {"BIG1": 0.45, "BIG2": 0.45, "TINY1": 0.004, "TINY2": 0.004}

    by_rho = pairing.ranked(m, weights, by="correlation")
    assert (by_rho[0].a, by_rho[0].b) == ("TINY1", "TINY2")

    by_material = pairing.ranked(m, weights, by="material")
    assert (by_material[0].a, by_material[0].b) == ("BIG1", "BIG2")


def test_two_shorts_are_as_jointly_material_as_two_longs():
    m = matrix(("A", "B"), 0.8)
    longs = pairing.ranked(m, {"A": 0.3, "B": 0.2})[0]
    shorts = pairing.ranked(m, {"A": -0.3, "B": -0.2})[0]
    assert longs.joint == pytest.approx(shorts.joint)
    assert shorts.joint == pytest.approx(0.06)


def test_diversifying_reads_the_sign_and_not_the_magnitude():
    m = from_pairs(("A", "B", "C"), {("A", "B"): -0.4, ("A", "C"): 0.1})
    ranked = pairing.ranked(m, {"A": 0.4, "B": 0.3, "C": 0.3})
    ab = pairing.pair_of(ranked, "A", "B")
    ac = pairing.pair_of(ranked, "A", "C")
    assert ab is not None and ab.diversifying
    assert ac is not None and not ac.diversifying


def test_neighbours_always_puts_the_requested_ticker_first():
    m = matrix(("A", "B", "C"), 0.5)
    for p in pairing.neighbours(m, "B", {t: 1 / 3 for t in "ABC"}):
        assert p.a == "B"


def test_extremes_returns_both_or_neither():
    empty = RiskMatrix(tickers=(), cells=(), basis="correlation")
    assert pairing.extremes(empty, {}) == (None, None)
    one = RiskMatrix(tickers=("A",), cells=((1.0,),), basis="correlation")
    assert pairing.extremes(one, {"A": 1.0}) == (None, None)
    two = matrix(("A", "B"), 0.5)
    most, least = pairing.extremes(two, {"A": 0.5, "B": 0.5})
    assert most is not None and least is not None


def test_average_correlation_is_none_rather_than_zero_when_there_is_no_pair():
    """Zero is a correlation. "There is no pair" is not one."""
    one = RiskMatrix(tickers=("A",), cells=((1.0,),), basis="correlation")
    assert pairing.average_correlation(one, {"A": 1.0}) is None


# ============================================================ clusters


def test_clusters_group_at_the_threshold_and_singletons_survive():
    m = from_pairs(("A", "B", "LONE"), {
        ("A", "B"): 0.85,
        ("A", "LONE"): 0.10,
        ("B", "LONE"): 0.05,
    })
    groups = pairing.clusters(m)
    assert ("A", "B") in groups
    assert ("LONE",) in groups


def test_clusters_use_absolute_correlation_so_a_hedge_is_one_bet():
    """A short leg at -0.9 against its own hedge is one bet expressed twice."""
    m = from_pairs(("LONG", "HEDGE", "OTHER"), {
        ("LONG", "HEDGE"): -0.92,
        ("LONG", "OTHER"): 0.1,
        ("HEDGE", "OTHER"): 0.1,
    })
    groups = pairing.clusters(m)
    assert ("HEDGE", "LONG") in groups


def test_clusters_are_deterministic():
    """Two screenshots of the same portfolio must not disagree."""
    m = from_pairs(("A", "B", "C", "D", "E"), {
        ("A", "B"): 0.8, ("B", "C"): 0.75, ("D", "E"): 0.9,
    })
    first = pairing.clusters(m)
    for _ in range(20):
        assert pairing.clusters(m) == first


def test_single_linkage_chains_and_that_is_documented_behaviour():
    """A-B at 0.72 and B-C at 0.72 puts A and C together whatever A-C is.

    Pinned because it is the known property of the method, not a bug: the screen
    names the threshold and shows the pairs so a reader can see it.
    """
    m = from_pairs(("A", "B", "C"), {
        ("A", "B"): 0.72, ("B", "C"): 0.72, ("A", "C"): 0.05,
    })
    assert pairing.clusters(m) == (("A", "B", "C"),)


# ============================================================ the chord geometry


def test_arc_lengths_are_proportional_to_gross_weight():
    m = matrix(("BIG", "SMALL"), 0.5)
    built = chord.build(m, {"BIG": 0.75, "SMALL": 0.25})
    big = next(s for s in built.segments if s.ticker == "BIG")
    small = next(s for s in built.segments if s.ticker == "SMALL")
    assert (big.end - big.start) == pytest.approx(3 * (small.end - small.start))


def test_a_short_leg_occupies_the_room_it_takes_up():
    m = matrix(("LONG", "SHORT"), 0.5)
    built = chord.build(m, {"LONG": 0.5, "SHORT": -0.5})
    widths = {s.ticker: s.end - s.start for s in built.segments}
    assert widths["LONG"] == pytest.approx(widths["SHORT"])
    assert next(s for s in built.segments if s.ticker == "SHORT").tone == "short"


def test_every_arc_has_positive_width_at_any_holding_count():
    """The bug the segment cap exists for.

    Without a cap, `GAP_DEGREES * len(keep)` passes 360 at about 164 holdings and
    every arc gets a negative width. Nothing raises: the diagram silently stops
    representing the portfolio.
    """
    for n in (2, 8, 30, 100, 200, 500):
        tickers = tuple(f"T{i:04d}" for i in range(n))
        m = matrix(tickers, 0.4)
        built = chord.build(m, {t: 1.0 / n for t in tickers})
        assert built.available, n
        assert len(built.segments) <= chord.MAX_SEGMENTS, n
        assert all(s.end > s.start for s in built.segments), n
        assert all(0.0 <= s.start < 360.0 for s in built.segments), n
        assert all(s.end <= 360.0 for s in built.segments), n


def test_the_trimmed_perimeter_reports_what_it_left_out():
    n = 60
    tickers = tuple(f"T{i:03d}" for i in range(n))
    m = matrix(tickers, 0.4)
    built = chord.build(m, {t: 1.0 / n for t in tickers})
    assert len(built.hidden_holdings) == n - chord.MAX_SEGMENTS
    assert built.hidden_weight > 0.0
    # Nothing drawn is also reported as hidden.
    drawn = {s.ticker for s in built.segments}
    assert not (drawn & set(built.hidden_holdings))


def test_the_largest_holdings_keep_their_arcs():
    tickers = tuple(f"T{i:03d}" for i in range(40))
    weights = {t: 0.001 for t in tickers}
    weights["T000"] = 0.5
    weights["T001"] = 0.3
    m = matrix(tickers, 0.4)
    built = chord.build(m, weights)
    drawn = {s.ticker for s in built.segments}
    assert "T000" in drawn and "T001" in drawn


def test_ribbons_are_capped_and_the_shortfall_is_reported():
    tickers = tuple(f"T{i:02d}" for i in range(20))
    m = matrix(tickers, 0.5)
    built = chord.build(m, {t: 0.05 for t in tickers})
    assert built.drawn == chord.MAX_RIBBONS
    assert built.hidden == built.total_pairs - built.drawn
    assert built.total_pairs == 190  # C(20,2)


def test_every_ribbon_anchors_to_a_drawn_segment():
    """A ribbon whose endpoints have no arc would be silently skipped, and then
    `hidden` would count pairs the drawing never intended to show."""
    n = 50
    tickers = tuple(f"T{i:03d}" for i in range(n))
    m = matrix(tickers, 0.4)
    built = chord.build(m, {t: 1.0 / n for t in tickers})
    drawn = {s.ticker for s in built.segments}
    for r in built.ribbons:
        assert r.a in drawn and r.b in drawn


def test_a_negative_correlation_is_toned_offset():
    m = from_pairs(("A", "B", "C"), {("A", "B"): -0.5, ("A", "C"): 0.5, ("B", "C"): 0.5})
    built = chord.build(m, {"A": 0.4, "B": 0.3, "C": 0.3})
    ab = next(r for r in built.ribbons if {r.a, r.b} == {"A", "B"})
    ac = next(r for r in built.ribbons if {r.a, r.b} == {"A", "C"})
    assert ab.tone == "offset"
    assert ac.tone == "link"


def test_ribbon_width_is_never_zero_and_never_beyond_the_ceiling():
    tickers = ("A", "B", "C", "D")
    m = matrix(tickers, 0.5)
    built = chord.build(m, {"A": 0.9, "B": 0.05, "C": 0.03, "D": 0.02})
    assert all(chord.MIN_WIDTH <= r.width <= chord.MAX_WIDTH for r in built.ribbons)
    assert all(math.isfinite(r.width) for r in built.ribbons)


def test_geometry_is_finite_everywhere():
    tickers = ("A", "B", "C")
    m = matrix(tickers, 0.5)
    built = chord.build(m, {t: 1 / 3 for t in tickers})
    for s in built.segments:
        assert all(math.isfinite(v) for v in (s.start, s.end, s.hub_x, s.hub_y))
        assert "nan" not in s.path and "inf" not in s.path
    for r in built.ribbons:
        assert "nan" not in r.path and "inf" not in r.path


@pytest.mark.parametrize(
    "tickers,weights,expect",
    [
        ((), {}, "no correlation matrix"),
        (("A",), {"A": 1.0}, "Fewer than two"),
        (("A", "B"), {"A": 0.0, "B": 0.0}, "zero weight"),
    ],
)
def test_a_degenerate_book_refuses_with_a_reason(tickers, weights, expect):
    m = matrix(tickers, 0.5) if tickers else None
    built = chord.build(m, weights)
    assert not built.available
    assert expect in built.why


def test_no_matrix_at_all_is_a_refusal_not_a_crash():
    built = chord.build(None, {"A": 1.0})
    assert not built.available and built.why


# ============================================================ the effect


def test_the_effect_is_the_difference_between_two_base_scores():
    from ramos.alignment.scale import score_for_volatility

    e = div.effect(modeled_volatility=0.20, undiversified_volatility=0.26)
    assert e.available
    assert e.diversified == score_for_volatility(0.20)
    assert e.undiversified == score_for_volatility(0.26)
    assert e.points == e.undiversified - e.diversified


def test_the_effect_is_never_negative():
    for modeled in (0.05, 0.10, 0.20, 0.40, 0.80):
        e = div.effect(
            modeled_volatility=modeled, undiversified_volatility=modeled * 1.5
        )
        assert e.points is not None and e.points >= 0


def test_more_correlation_is_worth_fewer_points():
    """Monotonic in the ratio, which is the property the number claims."""
    weak = div.effect(modeled_volatility=0.20, undiversified_volatility=0.21)
    strong = div.effect(modeled_volatility=0.20, undiversified_volatility=0.40)
    assert (weak.points or 0) <= (strong.points or 0)


def test_a_hedged_book_gets_no_effect_and_says_why():
    e = div.effect(
        modeled_volatility=0.02, undiversified_volatility=0.90, fragile=True
    )
    assert not e.available
    assert e.points is None
    assert "offsetting positions" in e.why


def test_a_missing_volatility_is_an_absence_and_never_a_zero():
    for modeled, undiv in ((None, 0.2), (0.2, None), (None, None)):
        e = div.effect(modeled_volatility=modeled, undiversified_volatility=undiv)
        assert not e.available
        assert e.points is None
        assert e.diversified is None and e.undiversified is None
        assert e.why


def test_a_zero_volatility_cannot_be_scored():
    e = div.effect(modeled_volatility=0.0, undiversified_volatility=0.0)
    assert not e.available and "zero" in e.why


def test_an_impossible_matrix_reports_nothing_rather_than_a_negative_benefit():
    """Sum |w|s is an upper bound on sqrt(wTSw) for any valid covariance, so this
    cannot happen. If it does, the matrix is not what it claims, and putting a
    negative benefit on screen would report that as a finding about the book."""
    e = div.effect(modeled_volatility=0.30, undiversified_volatility=0.20)
    assert not e.available
    assert "not possible" in e.why


def test_a_book_that_moves_as_one_thing_reports_zero_rather_than_nothing():
    """No benefit is a finding. A blank where a zero belongs reads as missing."""
    e = div.effect(
        modeled_volatility=0.20, undiversified_volatility=0.20, ratio=1.0
    )
    assert e.available
    assert e.points == 0
    assert not e.material


def test_the_effect_is_bounded_by_the_published_axis():
    from ramos.alignment.scale import SCORE_MAX, SCORE_MIN

    e = div.effect(modeled_volatility=0.001, undiversified_volatility=5.0)
    assert e.available
    assert SCORE_MIN <= e.diversified <= SCORE_MAX
    assert SCORE_MIN <= e.undiversified <= SCORE_MAX

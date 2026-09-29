"""The fund allocation ring: what it draws, and what it refuses to pretend.

No database. Every test here is about the arithmetic that decides the slices
and the markup that draws them, both of which are pure --
`enrichment.etf.allocation_slices` takes a `HoldingRow` list and
`api.charts.donut_chart` takes the `Allocation` it returns.

**The property worth protecting is that the ring cannot flatter the fund.** A
donut is the easiest chart in which to make a false statement, because a full
circle looks finished and a partial one looks broken -- so the temptation to
scale the slices up until they close the ring is constant, and doing it asserts
that whatever a fund has not disclosed resembles what it has. SPY publishes 250
of 503 holdings; IWM publishes 250 of 1,941. `risk/lookthrough.py`,
`etf_holding_summary.residual_weight` and `WeightAudit` were each built
separately to avoid making that claim, and this is the fourth place it could
have got in.
"""

from __future__ import annotations

import ast
import inspect
import re
import textwrap

import pytest

from ramos.api import charts
from ramos.enrichment import etf


def rows(*weights, names=None):
    """Constituents with the given weights, largest-first as a fund would list."""
    return [
        etf.HoldingRow(
            key=f"K{i}",
            name=(names[i] if names else f"Holding {i}"),
            weight=w,
        )
        for i, w in enumerate(weights)
    ]


# ------------------------------------------------------- top ten, and the rest


def test_more_than_ten_constituents_gives_ten_named_slices_and_one_other():
    allocation = etf.allocation_slices(rows(*[0.08] * 9, 0.05, 0.04, 0.03), limit=10)
    assert allocation.named == 10
    assert allocation.has_other
    assert allocation.slices[-1].is_other
    assert allocation.slices[-1].label == "Other"


def test_other_is_everything_the_snapshot_holds_beyond_the_named_ten():
    """Top ten plus Other equals the snapshot's own total, exactly.

    Not approximately, and not by the call site adding things up carefully:
    `other` is `audit_weights(rows).total` less the named weights, so every
    countable weight is either its own arc or inside the remainder and nothing
    can be double-counted or lost between them.
    """
    every = [0.10, 0.09, 0.08, 0.07, 0.06, 0.05, 0.04, 0.03, 0.02, 0.01, 0.015, 0.005]
    allocation = etf.allocation_slices(rows(*every), limit=10)
    assert allocation.drawn == pytest.approx(sum(every))
    assert allocation.coverage == pytest.approx(sum(every))
    named = sum(s.weight for s in allocation.slices if not s.is_other)
    other = next(s.weight for s in allocation.slices if s.is_other)
    assert named + other == pytest.approx(sum(every))
    # The remainder is the two SMALLEST weights, not the two listed last:
    # `top_holdings` ranks by weight, so 0.015 makes the cut and 0.01 does not.
    # Writing `0.015 + 0.005` here -- the last two in the list -- is the
    # mistake this comment exists to stop the next reader repeating.
    assert other == pytest.approx(0.01 + 0.005)
    assert sorted(s.weight for s in allocation.slices if not s.is_other)[0] == (
        pytest.approx(0.015)
    )


@pytest.mark.parametrize("count", [1, 2, 5, 9, 10])
def test_ten_or_fewer_constituents_gets_no_other_slice(count):
    """Each holding is itself and there is no remainder to describe."""
    allocation = etf.allocation_slices(rows(*[0.05] * count), limit=10)
    assert allocation.named == count
    assert not allocation.has_other


def test_exactly_ten_does_not_sprout_a_hairline_other_from_float_noise():
    """Ten weights summed one way and the same ten summed another differ around
    1e-16, and a slice drawn for that would read as a real holding nobody can
    find in the table below."""
    allocation = etf.allocation_slices(rows(*[0.1] * 10), limit=10)
    assert not allocation.has_other
    assert allocation.shortfall == pytest.approx(0.0, abs=1e-9)


# ---------------------------------------------- reported, never renormalized


def test_an_under_disclosed_fund_draws_a_partial_ring():
    """IWM's shape: 43.87% published. The ring is 43.87% full and says so.

    THE TEST THIS MODULE EXISTS FOR. Scaling these arcs to close the circle
    would assert that the 1,691 undisclosed holdings resemble the 250 disclosed
    ones. They do not, and a reader cannot tell by looking.
    """
    allocation = etf.allocation_slices(rows(*[0.043] * 10, 0.0087), limit=10)
    assert allocation.coverage == pytest.approx(0.4387)
    assert allocation.denominator == 1.0
    assert allocation.shortfall == pytest.approx(0.5613)
    # Not one published weight was altered to make the picture tidier.
    assert allocation.slices[0].weight == pytest.approx(0.043)


def test_weights_totalling_under_a_hundred_are_left_alone():
    """98.7% stays 98.7%. The chart must not quietly pretend it is 100%."""
    allocation = etf.allocation_slices(rows(0.5, 0.487), limit=10)
    assert allocation.coverage == pytest.approx(0.987)
    assert allocation.denominator == 1.0
    assert allocation.shortfall == pytest.approx(0.013)
    assert sum(s.weight for s in allocation.slices) == pytest.approx(0.987)


def test_weights_totalling_over_a_hundred_close_the_ring_without_shrinking_a_slice():
    """QQQ reads 104.12% and NVDY 103.18% -- both observed, both real.

    The denominator grows to the drawn total so the ring closes, and no
    individual arc is reduced below its published share. `overflow` is what the
    screen prints to explain it.
    """
    allocation = etf.allocation_slices(rows(*[0.104] * 10, 0.0012), limit=10)
    assert allocation.coverage == pytest.approx(1.0412)
    assert allocation.denominator == pytest.approx(1.0412)
    assert allocation.overflow == pytest.approx(0.0412)
    assert allocation.shortfall == 0.0
    assert allocation.slices[0].weight == pytest.approx(0.104)


def test_overflow_is_measured_against_the_denominator_and_not_against_coverage():
    """The CLIP shape, and the bug this property was written to close.

    CLIP publishes positive bills against a NEGATIVE cash line, so its weights
    total 100% while the arcs that can be drawn total 110% -- a negative has no
    arc. Read off `coverage`, `overflow` would be zero, the screen would say
    nothing, and a holding labelled 50.00% would be drawn as 45.5% of a circle
    with nothing anywhere to explain the gap.
    """
    clip = rows(0.5, 0.4, 0.2, -0.1)
    allocation = etf.allocation_slices(clip, limit=10)
    assert allocation.coverage == pytest.approx(1.0)
    assert allocation.denominator == pytest.approx(1.1)
    assert allocation.overflow == pytest.approx(0.1)


def test_nothing_in_the_allocation_path_renormalizes():
    """Asserted on the source, because the arithmetic could be right today and
    a well-meaning `/ total` could be added tomorrow."""
    source = inspect.getsource(etf.allocation_slices)
    assert "/ total" not in source
    assert "normalis" not in source.lower()
    assert "normaliz" not in source.lower()


# ---------------------------------------- what cannot be an arc, and is named


def test_a_negative_weight_gets_no_arc_and_is_named():
    """A short or an offsetting cash line is not a sector of a circle.

    Taking its magnitude would draw a hedge as though it were a second long
    position -- the reading `risk/decomposition.py` already refuses to produce.
    """
    allocation = etf.allocation_slices(rows(0.6, 0.5, -0.1), limit=10)
    assert allocation.negative == 1
    assert allocation.named == 2
    assert all(s.weight > 0 for s in allocation.slices)
    labels = [label for label, _why in allocation.excluded]
    assert "Holding 2" in labels
    assert any("-10" in why or "10" in why for _l, why in allocation.excluded)


def test_a_constituent_with_no_weight_gets_no_arc_and_is_named():
    """A holding Ramos could not size is still a holding, and is not a zero."""
    unsized = rows(0.5, 0.3) + [etf.HoldingRow(key="NW", name="Unsized", weight=None)]
    allocation = etf.allocation_slices(unsized, limit=10)
    assert allocation.unsized == 1
    assert allocation.named == 2
    assert ("Unsized", "no published weight") in allocation.excluded


def test_an_excluded_constituent_does_not_leak_into_other():
    """An unsized holding is not part of `coverage`, so it cannot fall into the
    remainder and must not be made to look as though it did."""
    unsized = rows(0.4, 0.3) + [etf.HoldingRow(key="NW", name="Unsized", weight=None)]
    allocation = etf.allocation_slices(unsized, limit=10)
    assert not allocation.has_other
    assert allocation.drawn == pytest.approx(0.7)


# ------------------------------------------------ classification is irrelevant


def test_a_constituent_with_no_gics_still_gets_its_slice():
    """The chart is about ALLOCATION, not classification.

    A Treasury bill has no equity sector and CLIP's constituents have no GICS
    at all. Dropping an unclassified constituent from the ring would make a
    Treasury fund look empty while its table listed every bill.
    """
    bills = [
        etf.HoldingRow(key="B1", name="B 0 07/02/26", weight=0.55,
                       asset_class="Governments", gics_sector=None, bics_sector=None),
        etf.HoldingRow(key="B2", name="B 0 07/09/26", weight=0.45,
                       asset_class="Governments", gics_sector=None, bics_sector=None),
    ]
    allocation = etf.allocation_slices(bills, limit=10)
    assert allocation.named == 2
    assert allocation.drawn == pytest.approx(1.0)


def test_a_constituent_with_no_name_falls_back_to_its_identifier():
    """Never blank: an unlabelled arc is one a reader cannot match to a row."""
    anonymous = [etf.HoldingRow(key="BBG000B9XRY4", name=None, ticker="AAPL", weight=0.5)]
    assert etf.allocation_slices(anonymous, limit=10).slices[0].label == "AAPL"

    keyed = [etf.HoldingRow(key="BBG000B9XRY4", name=None, ticker=None, weight=0.5)]
    assert etf.allocation_slices(keyed, limit=10).slices[0].label == "BBG000B9XRY4"


# ------------------------------------------------------------------- the markup


def test_a_fund_with_no_composition_draws_nothing_at_all():
    """An empty state, not an empty circle.

    A zero-slice ring is a grey doughnut that reads as "this fund is empty"
    rather than "Ramos holds no composition for it", and the screen already has
    a worded empty state a few lines below.
    """
    allocation = etf.allocation_slices([], limit=10)
    assert not allocation.available
    assert charts.donut_chart(allocation) == ""


def test_the_ring_draws_one_arc_per_slice():
    allocation = etf.allocation_slices(rows(*[0.08] * 12), limit=10)
    html = charts.donut_chart(allocation)
    assert html.count('class="ring-arc"') == len(allocation.slices) == 11
    assert html.count('class="ring-key"') == len(allocation.slices)


def test_the_arcs_sweep_in_proportion_to_the_published_weights():
    """Read off the drawn geometry, not off the inputs.

    A half-weight holding must occupy half the circle. This parses the `A`
    command's own endpoint back out of the path, which is what a browser will
    draw, rather than trusting that the sweep was computed correctly.
    """
    allocation = etf.allocation_slices(rows(0.5, 0.25, 0.25), limit=10)
    html = charts.donut_chart(allocation)
    paths = re.findall(r'class="ring-arc" d="M ([\d.]+) ([\d.]+) A', html)
    assert len(paths) == 3
    # The first arc starts at twelve o'clock: x at the centre, y at the top.
    assert float(paths[0][0]) == pytest.approx(charts.RING_CENTRE, abs=0.05)
    assert float(paths[0][1]) == pytest.approx(
        charts.RING_CENTRE - charts.RING_RADIUS, abs=0.05
    )
    # The second starts at the bottom, because the first swept half the circle.
    assert float(paths[1][1]) == pytest.approx(
        charts.RING_CENTRE + charts.RING_RADIUS, abs=0.5
    )


def test_the_legend_prints_the_published_percentage_beside_every_slice():
    allocation = etf.allocation_slices(rows(0.5, 0.487), limit=10)
    html = charts.donut_chart(allocation)
    assert "50.00%" in html
    assert "48.70%" in html


def test_the_undrawn_remainder_gets_its_own_worded_legend_row():
    """An empty arc nobody explains reads as a rendering fault."""
    html = charts.donut_chart(etf.allocation_slices(rows(0.4, 0.3), limit=10))
    assert "Not accounted for" in html
    assert "30.00%" in html


def test_a_remainder_below_a_tenth_of_a_percent_is_not_given_a_row():
    """Rounding, not a holding. A legend entry reading 0.00% teaches a reader to
    distrust the ones above it."""
    html = charts.donut_chart(etf.allocation_slices(rows(0.6, 0.3999), limit=10))
    assert "Not accounted for" not in html


def test_the_ring_is_hidden_from_assistive_technology_and_the_legend_is_not():
    """The pattern `api/stats.py`'s chord diagram established.

    A circle of eleven arcs does not fit in an `aria-label`, so the SVG is
    hidden and the legend beside it -- ordinary text, in the document, needing
    no script -- is the accessible reading.
    """
    html = charts.donut_chart(etf.allocation_slices(rows(0.5, 0.5), limit=10))
    assert 'aria-hidden="true"' in html
    assert "ring-keys" in html
    assert "aria-hidden" not in html.split("ring-keys")[1]


def test_every_label_is_escaped():
    """Constituent names are vendor data and reach the document as text."""
    nasty = [etf.HoldingRow(key="X", name='<img src=x onerror=alert(1)>', weight=1.0)]
    html = charts.donut_chart(etf.allocation_slices(nasty, limit=10))
    assert "<img" not in html
    assert "&lt;img" in html


def test_the_chart_computes_no_weight_of_its_own():
    """It turns shares into arcs and reads no snapshot.

    Asserted on the source: a `donut_chart` that opened a connection or summed
    a holding list would be the second fund-data path this release was told not
    to create.
    """
    # THE DOCSTRING IS STRIPPED FIRST, and the first draft of this test did not
    # do it -- `conn` matched inside the word "connection" in the very sentence
    # promising there is no connection. Assert on what RUNS, never on what is
    # written about it: this codebase has made that mistake twice before, in
    # `test_aws_deployment.py`, where `assert "head-object" in script` passed
    # on a comment saying not to use head-object.
    tree = ast.parse(textwrap.dedent(inspect.getsource(charts.donut_chart)))
    body = tree.body[0].body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        tree.body[0].body = body[1:]
    executable = ast.unparse(tree)
    for forbidden in ("session(", "conn", "preferred_snapshot", "etf_holding"):
        assert forbidden not in executable, forbidden


def test_the_shortfall_sentence_quotes_what_the_ring_DRAWS_not_the_net_total():
    """FOUND IN REVIEW, on a fund carrying a large short.

    `coverage` is the snapshot's NET total; the arcs are the POSITIVE weights,
    because a negative line has no arc. On an ordinary long-only fund the two
    are the same number and nothing shows. On a fund whose short is large they
    diverge completely: +0.90, +0.05, -0.95 nets to ZERO while the ring
    visibly covers 95% of the circle -- and the callout read "This snapshot
    accounts for 0.00% of the fund" directly beside it.

    `shortfall` was always measured against `drawn`, so quoting `drawn` makes
    the sentence and the picture the same statement rather than two.
    """
    from ramos.api import funds as funds_ui

    rows = [
        etf.HoldingRow(key="A", name="Long", weight=0.90),
        etf.HoldingRow(key="C", name="Small", weight=0.05),
        etf.HoldingRow(key="B", name="Short", weight=-0.95),
    ]
    allocation = etf.allocation_slices(rows, limit=10)
    assert allocation.coverage == pytest.approx(0.0)
    assert allocation.drawn == pytest.approx(0.95)

    html = funds_ui._allocation(
        {"ticker": "ZZ", "holdings_count": 3, "allocation": allocation}
    )
    assert "accounts for <strong>95.00%" in html
    assert "accounts for <strong>0.00%" not in html
    # The net total is still reported -- it is a real fact about the fund --
    # but as its own sentence, named as net, rather than as the headline.
    assert "net of the negative" in html
    assert "0.00%" in html


def test_an_ordinary_fund_is_not_handed_a_sentence_about_shorts():
    """The net/gross note appears only when the two figures actually differ."""
    from ramos.api import funds as funds_ui

    allocation = etf.allocation_slices(rows(0.5, 0.3), limit=10)
    html = funds_ui._allocation(
        {"ticker": "ZZ", "holdings_count": 2, "allocation": allocation}
    )
    assert "accounts for <strong>80.00%" in html
    assert "net of the negative" not in html


# ====================================================== the categorical palette
#
# The ring drew one hue mixed toward the surface at eleven strengths, so the
# largest holding and the smallest were the same colour at different dilutions.
# Size is already printed on every legend row and again in the table; what a
# reader could not do was carry an arc to its legend entry. These pin the
# replacement and, as much as they pin anything, pin what it must NOT touch.


def test_every_drawn_slice_wears_its_own_declared_hue():
    """Ten constituents, ten different tokens -- not ten strengths of one."""
    tones = [charts._ring_tone(i, 10, False) for i in range(10)]
    assert tones == [f"var(--fund-{n})" for n in range(1, 11)]
    assert len(set(tones)) == 10, "a repeated hue says two holdings are one"
    assert not any("color-mix" in t for t in tones), "that is the old ramp"


def test_the_remainder_is_a_neutral_and_never_the_eleventh_hue():
    """`Other` is a bag of holdings, not the smallest one."""
    other = charts._ring_tone(10, 11, True)
    assert "var(--ink-2)" in other
    assert "--fund-" not in other


def test_a_slot_past_the_palette_folds_rather_than_cycling():
    """A repeated hue asserts that two unrelated holdings are the same one.

    Unreachable today -- `funds.TOP_HOLDINGS` is ten -- which is exactly why it
    is worth pinning: raising the cap must fold, not wrap around to `--fund-1`.
    """
    beyond = charts._ring_tone(charts.FUND_SLOTS, 12, False)
    assert beyond == charts._ring_tone(0, 12, True)
    assert "--fund-" not in beyond


def test_a_holding_keeps_its_colour_when_the_slice_count_changes():
    """Colour follows the entity, never the count of its neighbours.

    The ramp read `total`, so publishing one more constituent repainted every
    arc behind it. A reader comparing two funds -- or one fund before and after
    a rebalance -- was comparing colours that meant different things.
    """
    for index in range(charts.FUND_SLOTS):
        assert charts._ring_tone(index, 10, False) == charts._ring_tone(
            index, 4, False
        ), index
    assert "total" not in inspect.getsource(charts._ring_tone).split('"""')[2]


def _theme_scopes():
    """tokens.css sliced into the three scopes that actually style a reader.

    Counting occurrences across the whole file cannot do this job, and the
    first version of these tests proved it: the block was pasted TWICE into
    the @media scope and left out of :root[data-theme="dark"] entirely, and a
    `count(...) == 3` assertion passed on that. Three occurrences, two scopes,
    every arc resolving to nothing for a reader who used the in-app toggle.
    """
    from pathlib import Path

    text = (
        Path(charts.__file__).parent / "static" / "css" / "tokens.css"
    ).read_text(encoding="utf-8")
    # Both scope markers must be UNIQUE, because test_frontend.py's own
    # test_both_themes_define_every_token locates the same three blocks with
    # `css.index(...)` on these strings. A comment that merely QUOTES one
    # moves that index into the wrong block and empties a whole scope -- which
    # is not hypothetical: a comment added here saying which rule serves the
    # in-app toggle broke that test by naming the selector.
    for marker in ("@media (prefers-color-scheme: dark)", ':root[data-theme="dark"]'):
        assert text.count(marker) == 1, (
            f"{marker!r} appears {text.count(marker)} times; scope detection "
            "here and in test_frontend.py locates blocks by it"
        )
    media = text.index("@media (prefers-color-scheme: dark)")
    toggle = text.index(':root[data-theme="dark"] {')
    assert media < toggle, "the file's scope order changed; re-read this test"
    return {
        "light": text[text.index(":root {") : media],
        "os-dark": text[media:toggle],
        "toggle-dark": text[toggle:],
    }


def test_the_palette_is_declared_in_every_theme_scope():
    """A token missing from one scope is a chart with no colour in it.

    Not a contrast problem -- `var(--fund-3)` that resolves to nothing is an
    invalid value, so the arc and its legend swatch lose their fill entirely.
    And `test_both_themes_define_every_token` does NOT cover this family: its
    token list is a literal naming no --fund-*, --series-* or --corr-*. So
    this is the only thing checking it.
    """
    for name, body in _theme_scopes().items():
        for n in range(1, charts.FUND_SLOTS + 1):
            assert body.count(f"--fund-{n}:") == 1, (
                f"--fund-{n} appears {body.count(f'--fund-{n}:')} times in the "
                f"{name} scope; expected exactly once"
            )


def test_the_dark_steps_are_selected_and_not_an_automatic_flip():
    """The two dark scopes must agree, and differ from light somewhere.

    They are separate CSS rules serving the same reader in two ways -- OS
    preference and in-app toggle -- so a hue that differs between them is a
    chart that changes colour when somebody flips a switch.
    """
    scopes = _theme_scopes()
    differing = []
    for n in range(1, charts.FUND_SLOTS + 1):
        found = {
            name: re.findall(rf"--fund-{n}:\s*(#[0-9a-f]{{6}})", body)
            for name, body in scopes.items()
        }
        assert all(len(v) == 1 for v in found.values()), (n, found)
        light = found["light"][0]
        assert found["os-dark"][0] == found["toggle-dark"][0], (
            f"--fund-{n} differs between the two dark scopes"
        )
        if found["os-dark"][0] != light:
            differing.append(n)
    assert differing, "no dark step was chosen -- this is a flip, not a palette"


def test_the_strategies_ring_is_untouched_by_the_fund_palette():
    """A slice carrying its own tone still wins, which is the whole seam.

    Part 2's allocation rings colour by ENTITY across two portfolios, decided
    once from both so a holding keeps its hue when optimisation reorders it.
    That set is eight and is a different question from a fund's ten. This
    change was scoped to the fallback and must stay there.
    """

    class Carries:
        is_other = False
        tone = "var(--series-3)"

    assert charts._tone_of(Carries(), 0, 9) == "var(--series-3)"

    class Bare:
        is_other = False

    assert charts._tone_of(Bare(), 0, 9) == "var(--fund-1)"


# ============================================ the remainder, at the widest case
#
# Ten named holdings plus `Other` is the most the ring ever draws, and it is
# the case where a categorical palette is likeliest to be stretched into an
# eleventh hue. These pin that it is not.


def _oklab(hexv):
    def lin(c):
        c /= 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(int(hexv[i : i + 2], 16)) for i in (1, 3, 5))
    import math

    l = math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    m = math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    s = math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    return (
        0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
        1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
        0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s,
    )


def _chroma(hexv):
    import math

    _, a, b = _oklab(hexv)
    return math.hypot(a, b)


def _widest():
    """Thirteen constituents, so the ring folds into ten named plus `Other`."""
    return etf.allocation_slices(
        rows(0.20, 0.12, 0.10, 0.09, 0.08, 0.07, 0.06, 0.05, 0.04, 0.03, 0.02, 0.015, 0.01),
        limit=10,
    )


def test_the_widest_ring_is_ten_named_holdings_and_one_remainder():
    allocation = _widest()
    assert len(allocation.slices) == 11
    assert [s.is_other for s in allocation.slices] == [False] * 10 + [True]
    assert allocation.slices[-1].label == "Other"


def test_the_remainder_never_wears_a_named_holdings_colour():
    """`Other` is a bag of holdings, so it must not borrow one's identity."""
    allocation = _widest()
    html = charts.donut_chart(allocation, label="x")
    arcs = re.findall(r'ring-arc[^>]*--ring-tone:([^;"]+)', html)

    assert len(arcs) == 11
    assert len(set(arcs)) == 11, "two slices share a colour"
    assert sum(1 for t in arcs if t.startswith("var(--fund-")) == 10
    assert not arcs[-1].startswith("var(--fund-")
    assert "--ink-2" in arcs[-1]


def test_the_ring_and_its_legend_cannot_disagree_about_a_colour():
    """Both read `_tone_of` with the same index, so this holds by construction.

    Pinned anyway: they are two separate loops over the same list, and the
    legend is the accessible reading of an aria-hidden figure. A swatch that
    named a different slice than its arc would be worse than no swatch.
    """
    html = charts.donut_chart(_widest(), label="x")
    arcs = re.findall(r'ring-arc[^>]*--ring-tone:([^;"]+)', html)
    swatches = re.findall(r'ring-swatch" style="--ring-tone:([^;"]+)', html)
    assert arcs == swatches


def test_the_remainder_is_achromatic_where_every_named_hue_is_not():
    """The distinction a reader actually uses: grey against ten saturated hues.

    Measured rather than asserted, in both themes. `Other` mixes --ink-2 34%
    into the surface, which lands at chroma 0.008 light and 0.017 dark, while
    the least saturated named hue is 0.126 -- an order of magnitude apart. Its
    OKLab distance to the nearest named hue is 14.5 and 16.9, above the >=8
    the named hues are held to among themselves.
    """
    scopes = _theme_scopes()
    for name, body in (("light", scopes["light"]), ("dark", scopes["toggle-dark"])):
        hues = [
            re.search(rf"--fund-{n}:\s*(#[0-9a-f]{{6}})", body).group(1)
            for n in range(1, charts.FUND_SLOTS + 1)
        ]
        assert min(_chroma(h) for h in hues) > 0.10, name

        ink2 = re.search(r"--ink-2:\s*(#[0-9A-Fa-f]{6})", body).group(1)
        surface = re.search(r"--surface:\s*(#[0-9A-Fa-f]{6})", body).group(1)
        # color-mix(in oklab, var(--ink-2) 34%, var(--surface))
        mixed = tuple(
            0.34 * a + 0.66 * b for a, b in zip(_oklab(ink2), _oklab(surface))
        )
        import math

        assert math.hypot(mixed[1], mixed[2]) < 0.05, (
            f"{name}: the remainder is not achromatic, so it reads as an "
            "eleventh category"
        )


def test_folding_into_the_remainder_changes_no_weight():
    """Presentation only: top-n plus `Other` still totals the snapshot."""
    holdings = rows(
        0.20, 0.12, 0.10, 0.09, 0.08, 0.07, 0.06, 0.05, 0.04, 0.03, 0.02, 0.015, 0.01
    )
    allocation = etf.allocation_slices(holdings, limit=10)
    assert sum(s.weight for s in allocation.slices) == pytest.approx(
        etf.audit_weights(holdings).total
    )

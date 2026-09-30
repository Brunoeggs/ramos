"""The canonical time-provenance contract, and the surfaces that consume it.

Pure. No database.

These are behavioural tests, not source greps. Where a grep appears it is
because the property genuinely is a property of the source -- "no module
declares a second palette", "no screen writes its own window phrase" -- and in
each of those cases the executable source is parsed rather than string-matched,
for the reason `test_etf_contract.py` already records: a docstring mentioning
the thing being forbidden must not pass or fail the check.
"""

from __future__ import annotations

import ast
import pathlib
import re
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from ramos import palette, provenance
from ramos.api import charts
from ramos.api import design as d
from ramos.deliverables import format as fmt
from ramos.provenance import Basis, NotATimeBasis, TimeBasis


# ============================================================ the contract


def a_window(**kw):
    base = dict(
        start="2025-09-30",
        end="2026-09-30",
        observations=252,
        requested_key="1y",
        requested_label="1Y",
        requested_start="2025-09-30",
    )
    base.update(kw)
    return TimeBasis.window(**base)


def test_a_window_carries_what_was_asked_for_and_what_was_measured():
    """The distinction the PM asked for by name. One object holds both."""
    basis = a_window(start="2025-03-18", observations=389, requested_start="2021-09-30",
                     requested_key="5y", requested_label="5Y")
    assert basis.requested_label == "5Y"
    assert basis.requested_start == date(2021, 9, 30)
    assert basis.start == date(2025, 3, 18)
    assert basis.observations == 389
    assert basis.shortened, "a 5Y tab over eighteen months has to report itself"


def test_a_window_that_delivered_what_was_asked_is_not_reported_as_shortened():
    """A disclosure that fires every time teaches a reader to ignore it."""
    assert not a_window().shortened


def test_a_weekend_is_not_a_shortened_window():
    """A timeframe asking for a Saturday gets the Monday. Reporting that as a
    truncation is how a real truncation stops being noticed."""
    for slip in range(0, provenance.SHORTENING_TOLERANCE_DAYS + 1):
        basis = a_window(
            requested_start="2025-09-30",
            start=date(2025, 9, 30) + timedelta(days=slip),
        )
        assert not basis.shortened, slip
    beyond = a_window(
        requested_start="2025-09-30",
        start=date(2025, 9, 30)
        + timedelta(days=provenance.SHORTENING_TOLERANCE_DAYS + 1),
    )
    assert beyond.shortened


# ---------------------------------------------------------- the refusals
#
# Structural, in `__post_init__`, so a direct construction cannot bypass them --
# the gap `cockpit.Reading` had and closed.

def test_a_state_cannot_claim_it_was_measured_over_a_period():
    """THE REFUSAL THIS TYPE EXISTS FOR.

    A current portfolio weight is what the book IS, not what it DID. Giving it
    a date range says it was measured over one, which is the specific thing the
    brief forbids.
    """
    for field in ("start", "end", "requested_start"):
        with pytest.raises(NotATimeBasis):
            TimeBasis(
                kind=Basis.POINT_IN_TIME,
                as_of=date(2026, 9, 30),
                **{field: date(2025, 1, 1)},
            )
    with pytest.raises(NotATimeBasis):
        TimeBasis(
            kind=Basis.POINT_IN_TIME, as_of=date(2026, 9, 30), observations=252
        )


def test_a_measured_window_needs_sessions_and_both_ends():
    with pytest.raises(NotATimeBasis):
        TimeBasis(kind=Basis.WINDOW, start=date(2025, 1, 1), end=date(2026, 1, 1))
    with pytest.raises(NotATimeBasis):
        TimeBasis(kind=Basis.WINDOW, start=date(2025, 1, 1), observations=10)
    with pytest.raises(NotATimeBasis):
        TimeBasis(
            kind=Basis.WINDOW,
            start=date(2026, 1, 1),
            end=date(2025, 1, 1),
            observations=10,
        )


def test_a_scenario_must_carry_its_own_name():
    with pytest.raises(NotATimeBasis):
        TimeBasis(kind=Basis.SCENARIO, start=date(2007, 10, 9), end=date(2009, 3, 9))
    ok = TimeBasis.scenario(
        label="Global financial crisis", start="2007-10-09", end="2009-03-09"
    )
    assert ok.observations == 0, "a refused replay measured nothing, and may say so"


def test_since_inception_cannot_disagree_with_a_request_it_never_had():
    with pytest.raises(NotATimeBasis):
        TimeBasis(
            kind=Basis.SINCE_INCEPTION,
            start=date(2025, 1, 1),
            end=date(2026, 1, 1),
            observations=252,
            requested_start=date(2024, 1, 1),
        )


def test_an_observation_count_is_never_a_boolean():
    """`isinstance(True, int)` is the oldest silent accept in Python and would
    produce a window of one session from a flag."""
    with pytest.raises(NotATimeBasis):
        TimeBasis(
            kind=Basis.WINDOW,
            start=date(2025, 1, 1),
            end=date(2026, 1, 1),
            observations=True,
        )


# --------------------------------------------------------- the limiter


def test_the_limiting_security_is_named_only_when_it_is_provable():
    """`constraining` comes from the alignment, which knows exactly which
    securities set the floor. One is checkable; one of four is a guess."""
    assert a_window(constraining=("EGGQ",)).limiter == "EGGQ"
    assert a_window(constraining=("EGGQ", "EGGS")).limiter is None
    assert a_window().limiter is None


def test_the_explanation_names_the_limiter_and_nothing_else():
    basis = a_window(
        start="2025-03-18", observations=389, requested_start="2021-09-30",
        requested_key="5y", requested_label="5Y", constraining=("EGGQ",),
    )
    note = d.provenance_note(basis)
    assert "5Y" in note and "18 Mar 2025" in note
    assert "EGGQ" in note


def test_nothing_is_claimed_about_a_cause_the_engine_did_not_record():
    """No inference from listing dates, no "probably". An empty set says
    nothing, which is the honest answer and the one the brief requires."""
    basis = a_window(
        start="2025-03-18", observations=389, requested_start="2021-09-30",
        requested_key="5y", requested_label="5Y", constraining=(),
    )
    note = d.provenance_note(basis)
    assert "5Y" in note, "the shortening is still disclosed"
    # The mechanism may be stated -- the window IS the intersection, always --
    # but no SECURITY may be named, because none was recorded. Naming a
    # plausible one sends an operator to fix the wrong holding.
    for ticker in ("EGGQ", "EGGS", "EGGY", "CLIP", "NVDY"):
        assert ticker not in note


def test_a_window_that_delivered_says_nothing_at_all():
    assert d.provenance_note(a_window()) == ""
    assert d.provenance_note(None) == ""


# ------------------------------------------------------- round-tripping


@pytest.mark.parametrize(
    "basis",
    [
        a_window(constraining=("EGGQ",)),
        TimeBasis.point_in_time("2026-09-30"),
        TimeBasis.scenario(label="GFC", start="2007-10-09", end="2009-03-09"),
        TimeBasis.since_inception(
            start="2024-01-02", end="2026-09-30", observations=688
        ),
    ],
)
def test_a_basis_survives_a_payload(basis):
    """Payloads cross pipeline boundaries as JSON. A basis that could not come
    back would leave a screen re-deriving the window from whatever fields
    happened to survive, which is the divergence the module exists to end."""
    assert provenance.from_payload(basis.as_dict()) == basis


def test_a_malformed_payload_is_an_absence_rather_than_a_guess():
    for bad in ({}, None, {"kind": "window"}, {"kind": "nonsense"},
                {"kind": "point_in_time"}):
        assert provenance.from_payload(bad) is None


# ------------------------------------------------------- the adapters


def test_the_adapters_absorb_the_four_spellings_one_window_had():
    """Phase 2 says `start`, Phase 4 says `window_start`, Phase 3 says
    `effective_start`. One window, three names, and before this a screen
    quoting one could not be checked against a screen quoting another."""
    phase2 = provenance.from_analytics_window(
        {"start": "2025-09-30", "end": "2026-09-30", "observations": 252}
    )
    phase4 = provenance.from_risk_state(
        {"window_start": "2025-09-30", "window_end": "2026-09-30",
         "observations": 252}
    )
    phase3 = provenance.from_comparison_window(
        {"effective_start": "2025-09-30", "effective_end": "2026-09-30",
         "observations": 252}
    )
    assert phase2.same_span_as(phase4)
    assert phase2.same_span_as(phase3)


def test_an_unusable_block_produces_no_basis_rather_than_an_empty_one():
    """An absent window is an absence. A basis with no sessions would render a
    caption asserting a measurement that did not happen."""
    for block in (None, {}, {"start": "2025-01-01"},
                  {"start": "2025-01-01", "end": "2026-01-01", "observations": 0}):
        assert provenance.from_analytics_window(block) is None


# ============================================================ the phrase


def test_the_phrase_carries_the_label_the_span_and_the_count():
    phrase = fmt.window_phrase(
        label="1Y", start="2025-09-30", end="2026-09-30", observations=252
    )
    assert "1Y" in phrase
    assert "30 Sep 2025 to 30 Sep 2026" in phrase
    assert "252 sessions" in phrase


def test_a_state_gets_a_different_sentence_from_a_measurement():
    assert fmt.window_phrase(as_of="2026-09-30") == "As of 30 Sep 2026"


def test_one_session_is_not_sessions():
    assert "1 session" in fmt.window_phrase(
        start="2026-09-29", end="2026-09-30", observations=1
    )


def test_nothing_known_renders_no_caption_at_all():
    """A placeholder in a meta slot reads as a measured fact about an unknown
    window rather than as missing plumbing."""
    assert fmt.window_phrase() == ""
    assert d.provenance(None) == ""


def test_the_caption_marks_a_shortened_window_with_a_word_not_a_colour():
    markup = d.provenance(
        a_window(start="2025-03-18", observations=389,
                 requested_start="2021-09-30", requested_key="5y",
                 requested_label="5Y")
    )
    assert "shorter than requested" in markup, (
        "a reader who cannot distinguish the chip's tone still has to be told"
    )


def test_a_fallback_is_reported_differently_from_a_shortening():
    """A window that was narrowed and a window that was abandoned are different
    situations, and the tab a reader is looking at means different things."""
    fell = a_window(fell_back=True)
    assert "fell back" in d.provenance(fell)
    assert "whole shared history" in d.provenance_note(fell)


# ================================================== one phrase, one builder


def _screen_sources():
    root = pathlib.Path(charts.__file__).parent
    return sorted(root.glob("*.py"))


def test_no_screen_builds_a_second_copy_of_the_canonical_phrase():
    """THE ARCHITECTURAL GUARD, and it is deliberately narrow.

    A date range on a screen is not by itself a defect: a drawdown episode, an
    income window and a fund's report date are all genuinely their own ranges
    and have nothing to do with the analysis window. Failing those would make
    this test noise, and a noisy guard gets an exclusion list bolted on until
    it guards nothing.

    What must not exist twice is the CANONICAL PHRASE -- a range with a session
    count beside it -- because that is the sentence `format.window_phrase`
    owns, and a second implementation of it is how a caption and a figure come
    to round the same window differently. The signature hunted is therefore a
    date range and an observation count assembled in one expression.

    Read from the EXECUTABLE source with docstrings and comments stripped:
    several modules legitimately discuss the old spellings in prose, and a rule
    about what the code does must not be decidable by what the comments say.
    """
    offenders = []
    for path in _screen_sources():
        stripped = _strip_prose(path)
        for match in re.finditer(
            r"d\.day\([^)]{0,60}\)[^\"']{0,12}to[^\"']{0,40}"
            r"(sessions|observations)",
            stripped,
        ):
            offenders.append(f"{path.name}: {match.group(0)[:70]}")
    assert not offenders, (
        "a screen is assembling the canonical window phrase by hand instead of "
        "using `design.provenance`: " + "; ".join(offenders)
    )


@pytest.mark.parametrize(
    "module,function",
    [
        ("cockpit", "_scatter"),
        ("risk", "_headline"),
        ("analytics", "_headline"),
        ("alignment", "_bases"),
        ("stats", "_riskreward"),
    ],
)
def test_the_converted_surfaces_go_through_the_one_renderer(module, function):
    """Each naked figure band the audit found now states its own basis.

    Pinned by ENCLOSING FUNCTION rather than by line number: this codebase has
    already had a line-pinned guard break when an unrelated form was added ten
    lines above it, which teaches people to re-pin without reading.
    """
    import importlib

    screen = importlib.import_module(f"ramos.api.{module}")
    tree = ast.parse(pathlib.Path(screen.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == function:
            calls = {
                n.func.attr
                for n in ast.walk(node)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
            }
            names = {
                n.id for n in ast.walk(node) if isinstance(n, ast.Name)
            }
            assert "provenance" in calls or "_basis" in names or "_bases" in names, (
                f"{module}.{function} renders figures without stating a window"
            )
            return
    pytest.fail(f"{module}.{function} not found")


def _strip_prose(path: pathlib.Path) -> str:
    """The module's source with docstrings and comments removed.

    `ast.unparse` of the parsed tree drops comments outright; docstrings are
    removed explicitly. Written out rather than reached for with a regex
    because `test_etf_contract.py` already established that a rule about what
    the code DOES must not be decidable by what the comments SAY.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                             ast.Module)):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


# ============================================================ risk & reward


def _a_state(tickers, sessions=40, rate=0.01):
    """A calendar and one VARYING return column per security.

    Varying deliberately. A column with no variation at all is a security that
    never moved, and the scatter now refuses one rather than plotting it at the
    origin as the safest holding in the book -- so a constant fixture would
    exercise the refusal instead of the thing under test.
    """
    days = tuple(date(2026, 1, 5) + timedelta(days=i) for i in range(sessions))
    return SimpleNamespace(
        days=days,
        columns={
            t: tuple(rate * (1.0 if i % 2 else -0.5) for i in range(sessions))
            for t in tickers
        },
        conventions=SimpleNamespace(constraining=()),
    )


def test_risk_and_reward_reads_both_axes_from_one_window():
    """THE FINANCIAL DEFECT THIS PASS EXISTS TO FIX.

    The x axis was Phase 4's volatility over the assumption's lookback and the
    y axis Phase 2's own return over the whole stored history. Two periods,
    plotted against each other as though a reader could compare them.
    """
    from ramos.pipeline.cockpit import _risk_basis, _scatter

    state = _a_state(("AAA", "BBB", "CCC"))
    basis = _risk_basis(state, SimpleNamespace(key="", label="", lookback=None,
                                               is_default=True))
    points, excluded = _scatter(
        state,
        {"AAA": 0.2, "BBB": 0.3, "CCC": 0.4},
        {"AAA": 0.5, "BBB": 0.3, "CCC": 0.2},
        {},
        basis,
    )
    assert excluded == ()
    assert {p["observations"] for p in points} == {len(state.days)}
    assert all(p["observations"] == basis.observations for p in points)


def test_the_return_axis_is_the_compounded_column_the_covariance_came_from():
    """No second return engine: the canonical `compound`, over the very series
    Phase 4 estimated the volatility from."""
    from ramos.analytics.stats import compound
    from ramos.pipeline.cockpit import _risk_basis, _scatter

    state = _a_state(("AAA",), rate=0.02)
    basis = _risk_basis(state, SimpleNamespace(key="", label="", lookback=None,
                                               is_default=True))
    points, _ = _scatter(state, {"AAA": 0.3}, {"AAA": 1.0}, {}, basis)
    assert points[0]["reward"] == pytest.approx(compound(state.columns["AAA"]))


def test_a_holding_without_both_axes_is_named_and_never_zeroed():
    from ramos.pipeline.cockpit import _risk_basis, _scatter

    state = _a_state(("AAA",))
    basis = _risk_basis(state, SimpleNamespace(key="", label="", lookback=None,
                                               is_default=True))
    points, excluded = _scatter(
        state, {"AAA": 0.2}, {"AAA": 0.5, "GHOST": 0.5}, {}, basis
    )
    assert [p["ticker"] for p in points] == ["AAA"]
    assert excluded == ("GHOST",)


def test_the_scatter_axes_always_contain_the_data():
    """No clipping, no winsorizing. A holding that ran 900% is the one a reader
    most wants to see, and an axis that stopped short would hide it."""
    extremes = [
        [0.12, -0.06, 9.06],
        [-0.42, -0.11, -0.03],
        [0.001, 0.002, 0.0015],
        [-0.9, 0.0, 41.0],
    ]
    for rewards in extremes:
        rows = [
            {"ticker": f"T{i}", "risk": 0.1 + i * 0.05, "reward": r, "weight": 0.25}
            for i, r in enumerate(rewards)
        ]
        svg = charts.scatter_chart(
            rows, id="rr", x_label="x", y_label="y", tones={}
        )
        ys = [
            float(m)
            for m in re.findall(r'class="sc-dot"[^>]*cy="([-0-9.]+)"', svg)
        ]
        top = charts.SC_PAD_T
        bottom = charts.SCATTER_H - charts.SC_PAD_B
        assert ys, rewards
        assert all(top - 1 <= y <= bottom + 1 for y in ys), (rewards, ys)


def test_the_scatter_has_real_axes():
    rows = [
        {"ticker": "AAA", "risk": 0.18, "reward": 0.12, "weight": 0.6},
        {"ticker": "BBB", "risk": 0.42, "reward": -0.06, "weight": 0.4},
    ]
    svg = charts.scatter_chart(
        rows, id="rr", x_label="Annualized volatility",
        y_label="Cumulative total return", tones={},
    )
    assert "Annualized volatility" in svg and "Cumulative total return" in svg
    assert 'class="sc-zero"' in svg, "the zero-return reference has to be drawn"
    assert len(re.findall(r"sc-tick-x", svg)) >= 3
    assert len(re.findall(r"sc-tick-y", svg)) >= 3
    assert "preserveAspectRatio" not in svg, (
        "the old plot stretched to its container, which distorted every label"
    )


def test_a_bubble_radius_is_bounded_at_both_ends():
    """A floor so a 0.4% holding stays hoverable; a ceiling so a 40% holding
    does not cover the four behind it."""
    for weight in (0.0001, 0.02, 0.5, 1.0):
        r = charts._sc_radius(weight, 1.0)
        assert charts.SC_MIN_R <= r <= charts.SC_MAX_R, weight
    assert charts._sc_radius(None, 1.0) == charts.SC_MIN_R


def test_bubble_area_is_linear_in_the_weight():
    """Radius-proportional sizing reads a doubled holding as four times the
    position, because a reader compares the ink."""
    small = charts._sc_radius(0.25, 1.0) - charts.SC_MIN_R
    large = charts._sc_radius(1.0, 1.0) - charts.SC_MIN_R
    assert large == pytest.approx(2 * small)


def test_every_tooltip_string_is_formatted_before_it_reaches_the_browser():
    """No raw value crosses to JavaScript. `scatter.js` reads these attributes
    with `getAttribute` and writes them with `textContent`; a raw float here
    would be rounded by the browser differently from the table."""
    rows = [
        {"ticker": "AAA", "risk": 0.18, "reward": 0.1234, "weight": 0.6},
        {"ticker": "BBB", "risk": 0.42, "reward": -0.06, "weight": 0.4},
    ]
    svg = charts.scatter_chart(
        rows, id="rr", x_label="x", y_label="y",
        window_text="1Y", tones={},
    )
    assert 'data-return="+12.3%"' in svg
    assert 'data-window="1Y"' in svg
    assert "0.1234" not in svg


# ============================================================ the palette


def test_a_security_keeps_its_colour_when_the_book_changes_around_it():
    """Colour follows the entity, never its rank on this particular chart."""
    book = {"AAPL": 0.4, "NVDY": 0.25, "MSFT": 0.2, "XOM": 0.15}
    before = palette.security_tones(palette.rank(book))
    after = palette.security_tones(palette.rank({**book, "TINY": 0.001}))
    for ticker in book:
        assert before[ticker] == after[ticker], ticker


def test_colours_are_distinct_up_to_the_validated_palette():
    keys = tuple(f"S{i:02d}" for i in range(palette.SECURITY_SLOTS))
    tones = palette.security_tones(keys)
    assert len(set(tones.values())) == palette.SECURITY_SLOTS


def test_past_the_palette_hues_repeat_and_the_screen_is_told():
    """A ninth hue is never generated. Cycling is the honest answer for a
    surface that cannot fold, and `repeats` is what makes it disclosable."""
    count = palette.SECURITY_SLOTS + 3
    tones = palette.security_tones(tuple(f"S{i:02d}" for i in range(count)))
    assert len(set(tones.values())) == palette.SECURITY_SLOTS
    assert palette.repeats(count)
    assert not palette.repeats(palette.SECURITY_SLOTS)


def test_ranking_is_by_magnitude_so_a_hedge_is_not_given_the_tail():
    assert palette.rank({"LONG": 0.1, "SHORT": -0.9})[0] == "SHORT"


def test_ranking_never_depends_on_dictionary_order():
    a = palette.rank({"AAA": 0.5, "BBB": 0.5, "CCC": 0.5})
    b = palette.rank({"CCC": 0.5, "BBB": 0.5, "AAA": 0.5})
    assert a == b == ("AAA", "BBB", "CCC")


def test_the_fund_ring_is_unchanged_by_the_shared_resolver():
    """The colours the product owner already approved must not move."""
    for i in range(10):
        assert charts._ring_tone(i, 10, False) == f"var(--fund-{i + 1})"
    assert "color-mix" in charts._ring_tone(0, 10, True)
    assert "color-mix" in charts._ring_tone(10, 12, False)


def test_the_allocation_rings_are_unchanged_by_the_shared_resolver():
    from ramos.optimize import allocation

    assert allocation.SERIES_TONES == tuple(
        f"var(--series-{i + 1})" for i in range(8)
    )
    assert allocation.CASH_TONE == "var(--sunken)"


def test_no_module_declares_a_second_security_palette():
    """One resolver. A second list of hue tokens is how two screens come to
    disagree about what colour a holding is."""
    root = pathlib.Path(palette.__file__).parent
    offenders = []
    for path in root.rglob("*.py"):
        if path.name == "palette.py" or ".agents" in str(path):
            continue
        stripped = _strip_prose(path)
        if re.search(r"var\(--fund-\{", stripped) or re.search(
            r"['\"]var\(--fund-\d", stripped
        ):
            offenders.append(path.name)
    assert not offenders, f"a second fund palette is declared in {offenders}"


# ============================================================ table alignment


def _css(name: str) -> str:
    root = pathlib.Path(charts.__file__).parent / "static" / "css"
    return (root / name).read_text(encoding="utf-8")


def test_pm_figures_are_left_aligned_by_one_central_rule():
    css = _css("components.css")
    assert ".num { text-align: left;" in css
    assert "thead th.num { text-align: left; }" in css


def test_a_row_header_no_longer_falls_through_to_the_browser_default():
    """`<th scope="row">` had no alignment rule anywhere outside three local
    fixes, so every other table centred it -- the one place centring actually
    occurred in this application."""
    assert "tbody th { text-align: left; }" in _css("components.css")


def test_nothing_in_the_analytical_sheets_is_centred():
    for name in ("components.css", "screens.css", "base.css", "shell.css"):
        assert "text-align: center" not in _css(name), name


def test_the_advisor_sheet_keeps_its_spreadsheet_alignment():
    """A declared exception: that screen reproduces a workbook the firm already
    uses, and a spreadsheet right-aligns its figures."""
    css = _css("components.css")
    assert ".advisor-sheet .num," in css
    assert ".advisor-sheet thead th.num { text-align: right; }" in css


def test_figures_keep_their_lining_numerals():
    """Left alignment without tabular figures gives a ragged decimal column,
    which is the thing right alignment was there for."""
    assert "font-variant-numeric: tabular-nums" in _css("base.css")
    assert "font-variant-numeric: tabular-nums" in _css("components.css")

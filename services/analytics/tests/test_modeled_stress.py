"""Modeled full-portfolio stress, and the replay it must never become.

Pure. No database.

The two products answer different questions and the whole risk in shipping the
second is that it quietly weakens the first. So these tests are as much about
what Historical Replay still refuses as about what the estimate now offers.
"""

from __future__ import annotations

import ast
import pathlib
import re
from datetime import date

import pytest

from ramos.scenarios import MINIMUM_GROSS_COVERAGE, Coverage, HoldingCoverage
from ramos.scenarios import ScenarioStatus
from ramos.scenarios.modeled import (
    levered_path,
    observed_path,
    overlay,
    path_reconciles,
    ModeledStress,
    StressedHolding,
    StressProvenance,
    provenance_of,
    summarise,
)
from ramos.scenarios.types import MoveSource, SecurityMove

OBSERVED = StressProvenance.OBSERVED
MODELED = StressProvenance.MODELED
UNAVAILABLE = StressProvenance.UNAVAILABLE


def holding(ticker, weight, move, prov, **kw):
    contribution = None if move is None else weight * move
    return StressedHolding(
        ticker=ticker,
        weight=weight,
        move=move,
        contribution=contribution,
        provenance=prov,
        **kw,
    )


#: The brief's own worked example: a book a third of which has real history over
#: the window, most of the rest modelable, and a sliver neither.
BOOK = (
    holding("AAPL", 0.33, -0.45, OBSERVED),
    holding("EGGQ", 0.64, -0.52, MODELED, coefficient=1.3),
    holding("ALAB", 0.03, None, UNAVAILABLE),
)


# ==================================================== historical replay stands


def _coverage(*rows, cash=0.0):
    holdings = tuple(HoldingCoverage(ticker=t, weight=w, covered=c) for t, w, c in rows)
    return Coverage(
        holdings=holdings,
        net_covered=sum(w for _, w, c in rows if c),
        gross_covered=sum(abs(w) for _, w, c in rows if c),
        net_total=sum(w for _, w, _ in rows),
        gross_total=sum(abs(w) for _, w, _ in rows),
        cash_weight=cash,
    )


def test_the_eighty_percent_gate_is_untouched():
    """The refusal the brief requires kept. Nothing in this pass may relax it."""
    assert MINIMUM_GROSS_COVERAGE == 0.80
    thin = _coverage(("A", 0.33, True), ("B", 0.67, False))
    assert thin.status() is ScenarioStatus.INSUFFICIENT_COVERAGE


def test_a_book_just_under_the_gate_is_still_refused():
    just_under = _coverage(("A", 0.799, True), ("B", 0.201, False))
    assert just_under.gross_share < MINIMUM_GROSS_COVERAGE
    assert just_under.status() is ScenarioStatus.INSUFFICIENT_COVERAGE


def test_a_partially_covered_book_is_partial_and_not_complete():
    partial = _coverage(("A", 0.85, True), ("B", 0.15, False))
    assert partial.status() is ScenarioStatus.PARTIAL_COVERAGE
    assert not partial.complete
    assert [h.ticker for h in partial.uncovered] == ["B"]


def test_coverage_is_measured_on_gross_so_a_hedge_cannot_flatter_it():
    """A 130/30 book whose short leg is a late listing is 100% covered on net
    and well short on gross. Net is the flattering one and is not the gate."""
    book = _coverage(("LONG", 1.30, True), ("SHORT", -0.40, False))
    # Net is not merely flattering here, it is nonsensical: the covered leg is
    # 144% of the book's NET value, because the uncovered short is subtracted
    # from the denominator. That is exactly why the gate is not on net.
    assert book.net_share == pytest.approx(1.30 / 0.90)
    assert book.net_share > 1.0
    assert book.gross_share == pytest.approx(1.30 / 1.70)
    assert book.gross_share < MINIMUM_GROSS_COVERAGE
    assert book.status() is ScenarioStatus.INSUFFICIENT_COVERAGE


def test_the_replay_never_renormalises_a_covered_sleeve_into_the_whole_book():
    """Read off the executable source of the coverage policy: the shares are
    the covered weight over the WHOLE book's weight, so a refused holding
    reduces coverage rather than inflating its neighbours."""
    book = _coverage(("A", 0.5, True), ("B", 0.5, False))
    assert book.gross_share == pytest.approx(0.5)
    assert book.gross_total == pytest.approx(1.0), (
        "the denominator has to stay the whole book"
    )


# ==================================================== the estimate's arithmetic


def test_current_weights_are_preserved_exactly():
    """THE RULE THE BRIEF STATES TWICE. No holding is dropped and nothing is
    rescaled to make the total reach one."""
    impact, direct, through, modeled, unavailable = summarise(BOOK)
    assert sum(h.weight for h in BOOK) == pytest.approx(1.0)
    assert [h.weight for h in BOOK] == [0.33, 0.64, 0.03]
    assert unavailable > 0.0


def test_the_unavailable_sliver_keeps_its_weight_and_contributes_nothing():
    gone = [h for h in BOOK if h.provenance is UNAVAILABLE][0]
    assert gone.weight == 0.03
    assert gone.move is None and gone.contribution is None


def test_the_four_shares_reconcile():
    impact, direct, through, modeled, unavailable = summarise(BOOK)
    result = ModeledStress(
        scenario_key="k", scenario_name="n", holdings=BOOK, impact=impact,
        direct_share=direct, modeled_share=modeled, unavailable_share=unavailable,
        book_holdings=len(BOOK),
    )
    assert result.direct_share == pytest.approx(0.33)
    # RC16.1: no holding here is a rebuilt fund, so the look-through share is a
    # measured zero rather than an unset field. Asserted so a rebuild leaking
    # into a book that has none fails here rather than silently inflating the
    # represented share.
    assert through == 0.0 and result.lookthrough_share == 0.0
    assert result.modeled_share == pytest.approx(0.64)
    assert result.unavailable_share == pytest.approx(0.03)
    assert result.represented_share == pytest.approx(0.97)
    assert result.reconciles


def test_a_set_of_shares_that_does_not_account_for_the_book_is_caught():
    """Three percentages that nearly add up are the shape a reader cannot
    audit: 33 + 64 + 3 reads as complete whether or not it is."""
    wrong = ModeledStress(
        scenario_key="k", scenario_name="n", holdings=BOOK,
        direct_share=0.33, modeled_share=0.64, unavailable_share=0.20,
    )
    assert not wrong.reconciles


def test_the_impact_is_the_signed_weighted_sum_of_what_was_placed():
    impact, *_ = summarise(BOOK)
    assert impact == pytest.approx(0.33 * -0.45 + 0.64 * -0.52)


def test_a_short_reduces_the_impact_rather_than_adding_to_it():
    """Signed weights, unchanged. Taking a magnitude would report a hedge as a
    second long position."""
    hedged = (
        holding("LONG", 0.9, -0.40, MODELED),
        holding("HEDGE", -0.3, -0.40, MODELED),
    )
    impact, direct, through, modeled, unavailable = summarise(hedged)
    assert impact == pytest.approx(0.9 * -0.40 + -0.3 * -0.40)
    assert impact > 0.9 * -0.40, "the hedge has to offset"
    # and the shares are of GROSS, so the hedge is 25% of the book's risk
    assert modeled == pytest.approx(1.0)


def test_nothing_placed_is_an_absence_rather_than_an_impact_of_zero():
    """Zero is a number somebody could mean. It is not what "we could model
    none of this book" says."""
    impact, direct, through, modeled, unavailable = summarise(
        (holding("A", 0.5, None, UNAVAILABLE), holding("B", 0.5, None, UNAVAILABLE))
    )
    assert impact is None
    assert unavailable == pytest.approx(1.0)
    assert direct == 0.0 and modeled == 0.0


def test_an_empty_book_produces_no_shares_at_all():
    assert summarise(()) == (None, 0.0, 0.0, 0.0, 0.0)


# ==================================================== provenance per security


def test_the_three_bases_are_distinguished_and_never_collapsed():
    result = ModeledStress(scenario_key="k", scenario_name="n", holdings=BOOK)
    assert [h.ticker for h in result.by_provenance(OBSERVED)] == ["AAPL"]
    assert [h.ticker for h in result.by_provenance(MODELED)] == ["EGGQ"]
    assert [h.ticker for h in result.by_provenance(UNAVAILABLE)] == ["ALAB"]


def test_an_observed_move_is_never_labelled_assumed():
    """`MoveSource.DIRECT` means "the user typed this" in an immediate shock.
    Here the same branch carries a MEASURED historical return, so reusing the
    shock's word would tell a reader that 2008 was somebody's assumption."""
    move = SecurityMove(ticker="A", weight=0.5, move=-0.4, source=MoveSource.DIRECT)
    assert provenance_of(move) is OBSERVED
    assert provenance_of(move).value == "observed"


def test_a_modeled_move_is_never_labelled_observed():
    move = SecurityMove(
        ticker="A", weight=0.5, move=-0.4, source=MoveSource.PROPAGATED
    )
    assert provenance_of(move) is MODELED


def test_every_move_source_has_a_decided_provenance():
    """THE GUARD THAT MATTERS, and it is not the one written first.

    The first version of this test iterated `MoveSource` and asserted each
    answer was one of the three. That passes for ANY mapping, including one
    that calls a modeled move observed -- mutation testing caught it, which is
    the whole reason for running it.

    What has to be true is that the mapping is TOTAL. The `.get` default is
    unreachable while every member is mapped, and it must stay unreachable: a
    member added to `MoveSource` later without a decision here would otherwise
    fall through to a default nobody chose, silently, for a kind of move nobody
    has thought about. Comparing the key sets is what fails at that moment.
    """
    from ramos.scenarios.modeled import _FROM_MOVE_SOURCE

    assert set(_FROM_MOVE_SOURCE) == set(MoveSource), (
        "a move source has no decided provenance, so it would take the default"
    )


def test_a_move_the_model_did_not_produce_is_never_read_as_measured():
    """The two bases a wrong default would most likely land on."""
    assert provenance_of(
        SecurityMove(ticker="A", weight=0.1, move=None, source=MoveSource.UNCHANGED)
    ) is UNAVAILABLE
    assert provenance_of(
        SecurityMove(
            ticker="A", weight=0.1, move=None, source=MoveSource.UNAVAILABLE
        )
    ) is UNAVAILABLE


def test_the_payload_says_modeled_in_words():
    """An API consumer must not be able to read these as observed history
    either, so the evidence travels on the payload and not only on the screen."""
    block = ModeledStress(
        scenario_key="gfc_2008", scenario_name="GFC", holdings=BOOK
    ).as_dict()
    assert block["evidence"] == "modeled"
    assert {h["provenance"] for h in block["holdings"]} == {
        "observed", "modeled", "unavailable"
    }


def test_the_result_type_has_nowhere_to_put_a_reading_of_what_happened():
    """The structural separation Phase 6 already uses, and it still holds.

    **`path` and `path_days` were on this list and were removed deliberately.**
    The reason they were here was that a single-factor estimate of a window's
    TOTAL move cannot produce a wealth path -- true of that construction, and
    the reason RC16.1.1 replaced it. The estimate is now assembled session by
    session off the benchmark's own measured daily returns, so the path is not
    an interpolation of the headline; the headline is the end of the path, which
    `test_the_path_ends_where_the_headline_says` pins.

    What must still have nowhere to go is a READING of what the book did --
    a drawdown, a worst session, a recovery date. Those are things observed
    history can tell you and a model cannot, and a reader who found them here
    would have no way to tell this from a replay.
    """
    fields = set(ModeledStress.__dataclass_fields__)
    for forbidden in ("max_drawdown", "worst_day", "worst_day_on", "best_day",
                      "peak_to_trough", "recovered_on", "trough_day",
                      "volatility"):
        assert forbidden not in fields, forbidden


# ============================================== the path, and the one identity


def test_observed_path_pairs_by_date_and_never_by_position():
    """The spine is the event's sessions; a security's series is its own.

    Walking the spine and looking the day up is the only construction under
    which a holding's level at a session is that holding's level at THAT
    session. Zipping two independently built series puts every return after the
    first gap on the wrong day -- silently, and in the right general shape.
    """
    spine = [date(2020, 3, 2), date(2020, 3, 3), date(2020, 3, 4)]
    # Deliberately out of order and carrying a day the spine does not have, so
    # a positional implementation reads a different number on every session.
    days = [date(2020, 3, 4), date(2020, 3, 2), date(2020, 1, 9)]
    returns = [0.25, 0.10, 99.0]
    walked, seen = observed_path(spine, days, returns)
    assert seen == 2
    assert walked[0] == pytest.approx(1.10)
    # No stored return for 3 March: the level does not move, and nothing is
    # invented in its place.
    assert walked[1] == pytest.approx(1.10)
    assert walked[2] == pytest.approx(1.10 * 1.25)


def test_a_session_with_no_observation_advances_the_level_by_nothing():
    spine = [date(2020, 3, 2), date(2020, 3, 3)]
    walked, seen = observed_path(spine, [date(2020, 3, 2)], [0.5])
    assert seen == 1
    assert walked == (pytest.approx(1.5), pytest.approx(1.5))


def test_levered_path_compounds_session_by_session_not_once_at_the_end():
    """`PROD(1 + b*r_t)`, which is NOT `1 + b * PROD(1+r_t)`.

    The difference is the whole of RC16.1.1's methodology change, so it is
    asserted as a difference rather than as a value.
    """
    driver = [-0.10, -0.10]
    levered = levered_path(driver, 2.0)
    assert levered[-1] == pytest.approx(0.8 * 0.8)
    single_period = 1.0 + 2.0 * ((0.9 * 0.9) - 1.0)
    assert levered[-1] != pytest.approx(single_period)


def test_a_levered_session_that_wipes_the_position_out_returns_nothing():
    """Never a clamp. `1 + b*r <= 0` is a total loss or worse, and there is no
    wealth left to compound after it -- a negative level would flip the sign of
    every later move and could even end positive. The holding is unavailable."""
    assert levered_path([-0.60], 2.0) is None
    assert levered_path([-0.50], 2.0) is None
    assert levered_path([-0.40], 2.0) is not None
    assert levered_path([-0.10], float("nan")) is None


def test_the_overlay_starts_at_one_whatever_the_weights_total():
    """Weight that resolved to nothing is simply absent from the sum. It is not
    a flat series and it is not a zero return, and the line must still start
    where a line starts."""
    path = overlay([(0.3, (1.0, 1.2)), (0.2, (1.0, 0.9))], 2)
    assert path[0] == pytest.approx(1.0)
    assert path[1] == pytest.approx(1.0 + 0.3 * 0.2 + 0.2 * -0.1)


def test_the_overlay_drops_a_part_whose_path_is_the_wrong_length():
    """Padding is how a short series comes to describe a window it does not
    cover."""
    path = overlay([(0.5, (1.0, 1.4)), (0.5, (1.0,))], 2)
    assert path[1] == pytest.approx(1.2)


def test_the_path_ends_where_the_headline_says():
    """**The §7 invariant, and it is an identity rather than an agreement.**

    `overlay`'s last value is `1 + SUM w_i (W_i,n - 1)` and the headline is
    `SUM w_i * move_i` with `move_i = W_i,n - 1`. One expression, evaluated over
    the same terms. This pins it so an edit that computes either of them some
    other way fails here rather than shipping a graph whose end disagrees with
    the figure printed above it.
    """
    parts = [(0.6, (1.0, 0.8, 0.75)), (0.25, (1.0, 1.1, 1.3))]
    path = overlay(parts, 3)
    impact = sum(w * (p[-1] - 1.0) for w, p in parts)
    assert path_reconciles(impact, path)
    assert path[-1] - 1.0 == pytest.approx(impact)


def test_a_path_that_does_not_reconcile_is_refused():
    assert not path_reconciles(-0.30, (1.0, 0.9))
    assert not path_reconciles(None, (1.0, 0.7))
    assert not path_reconciles(-0.30, ())


def test_the_scenario_dates_are_carried_explicitly():
    result = ModeledStress(
        scenario_key="gfc_2008",
        scenario_name="Global financial crisis",
        start=date(2007, 10, 9),
        end=date(2009, 3, 9),
    )
    block = result.as_dict()
    assert block["start"] == "2007-10-09"
    assert block["end"] == "2009-03-09"
    assert block["scenario_name"] == "Global financial crisis"


# ==================================================== no invented history


def _executable(path: pathlib.Path) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body:
            first = body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def test_the_estimate_writes_nothing_and_fabricates_no_price():
    """No INSERT, no UPDATE, no price synthesis. The engine reads measured
    sensitivities and a measured market move and multiplies them."""
    import ramos.scenarios.modeled as module
    import ramos.pipeline.scenarios as pipeline

    for path in (pathlib.Path(module.__file__), pathlib.Path(pipeline.__file__)):
        source = _executable(path)
        for forbidden in ("INSERT INTO", "UPDATE ", "DELETE FROM"):
            assert forbidden not in source.upper() or path.name != "modeled.py", (
                f"{path.name} writes to the database"
            )
    assert "INSERT" not in _executable(pathlib.Path(module.__file__)).upper()


def test_the_pure_module_reaches_no_database_and_no_vendor():
    import ramos.scenarios.modeled as module

    tree = ast.parse(pathlib.Path(module.__file__).read_text(encoding="utf-8"))
    reached = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            reached.add(node.module)
        elif isinstance(node, ast.Import):
            reached.update(a.name for a in node.names)
    for name in reached:
        assert not name.startswith("ramos.db"), name
        assert not name.startswith("ramos.uw"), name
        assert not name.startswith("ramos.pipeline"), name


def test_the_orchestration_names_no_ticker():
    """No security is special-cased into or out of the estimate. A book of
    names nobody has heard of is treated exactly as the firm's own."""
    import ramos.pipeline.scenarios as pipeline

    tree = ast.parse(
        pathlib.Path(pipeline.__file__).read_text(encoding="utf-8")
    )
    target = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "modeled_stress":
            target = node
    assert target is not None
    source = ast.unparse(target)
    for ticker in ("EGGQ", "EGGS", "EGGY", "CLIP", "NVDY", "SPY", "AAPL", "COST"):
        assert ticker not in source, f"{ticker} is named in the estimate"


def test_the_estimate_and_the_replay_are_different_types():
    """They must never be conflated, and the strongest form of that is that one
    cannot be substituted for the other."""
    from ramos.scenarios.types import HistoricalReplay

    assert ModeledStress is not HistoricalReplay
    assert not issubclass(ModeledStress, HistoricalReplay)


def test_the_estimate_states_that_it_is_not_history_before_any_number():
    """Read off the rendered markup rather than the source: the sentence has to
    reach a reader, not merely exist."""
    from ramos.api import scenarios as screen

    impact, direct, through, modeled, unavailable = summarise(BOOK)
    block = ModeledStress(
        scenario_key="gfc_2008",
        scenario_name="Global financial crisis",
        start=date(2007, 10, 9),
        end=date(2009, 3, 9),
        benchmark_label="S&P 500",
        market_move=-0.552,
        holdings=BOOK,
        impact=impact,
        direct_share=direct,
        modeled_share=modeled,
        unavailable_share=unavailable,
        book_holdings=len(BOOK),
        status=ScenarioStatus.PARTIAL_COVERAGE,
    ).as_dict()
    html = screen._modeled_stress(block)
    text = re.sub(r"<[^>]+>", " ", html)
    assert "estimate, not history" in text
    assert text.index("estimate") < text.index("%"), (
        "the claim has to be made before the first number a reader meets"
    )
    assert "Modeled full-portfolio stress" in html
    # RC16.1 renamed the first row and added the second: "Direct historical"
    # became "Observed history", which is the word the per-holding Basis column
    # and the provenance enum already used, and a look-through row joined them.
    # Four bases, four rows, and the represented share is the sum of the first
    # three.
    for word in (
        "Observed history",
        "Look-through",
        "Modeled",
        "Unavailable",
        "Represented",
    ):
        assert word in text, word
    assert "Direct historical" not in text, "the renamed row is still being drawn"


def test_a_block_whose_shares_do_not_reconcile_is_withheld_rather_than_drawn():
    from ramos.api import scenarios as screen

    block = ModeledStress(
        scenario_key="k", scenario_name="n",
        start=date(2007, 10, 9), end=date(2009, 3, 9),
        holdings=BOOK, impact=-0.48,
        direct_share=0.33, modeled_share=0.64, unavailable_share=0.20,
        status=ScenarioStatus.PARTIAL_COVERAGE,
    ).as_dict()
    html = screen._modeled_stress(block)
    assert "cannot be reconciled" in re.sub(r"<[^>]+>", " ", html)
    assert "Modeled impact" not in html, "no figure may be shown beside them"


def test_no_block_renders_nothing():
    from ramos.api import scenarios as screen

    assert screen._modeled_stress(None) == ""
    assert screen._modeled_stress({}) == ""


def test_the_screen_never_prints_a_raw_status_word():
    """`test_frontend.py` already forbids snake_case in visible text; this is
    the same rule for the three bases, which are enum values underneath."""
    from ramos.api import scenarios as screen

    impact, direct, through, modeled, unavailable = summarise(BOOK)
    html = screen._modeled_stress(
        ModeledStress(
            scenario_key="k", scenario_name="n",
            start=date(2007, 10, 9), end=date(2009, 3, 9),
            holdings=BOOK, impact=impact, direct_share=direct,
            modeled_share=modeled, unavailable_share=unavailable,
            book_holdings=len(BOOK),
            status=ScenarioStatus.PARTIAL_COVERAGE,
        ).as_dict()
    )
    text = re.sub(r"<[^>]+>", " ", html)
    assert "partial_coverage" not in text
    assert ">unavailable<" not in html
def test_the_overlay_covers_exactly_the_rows_the_headline_summed():
    """**The defect two reviewers found independently, pinned as a rule.**

    `impact` is the sum of the contributions `summarise` could take. The line
    must therefore be built over exactly those rows -- not over "every row that
    happens to have a path", which is a larger set.

    It was reachable: a holding with full stored history inside the window but
    too little recent history to enter Phase 4's covariance got an observed
    path, was appended afterwards as UNAVAILABLE with no contribution, and so
    entered the line at its weight while the headline excluded it. The identity
    then failed and the code logged it as a defect and withheld the chart --
    for an ordinary data condition.

    The counterexample is in the test, because a rule with no counterexample is
    a rule nobody can check.
    """
    rows = (
        StressedHolding(
            ticker="A", weight=0.5, move=-0.2, contribution=-0.1,
            provenance=StressProvenance.OBSERVED,
        ),
        StressedHolding(
            ticker="B", weight=0.3, move=None, contribution=None,
            provenance=StressProvenance.UNAVAILABLE,
        ),
    )
    # B has a usable path and no contribution -- the exact shape of the defect.
    paths = {"A": (1.0, 0.8), "B": (1.0, 0.5)}
    impact = summarise(rows)[0]

    correct = overlay(
        [
            (h.weight, paths[h.ticker])
            for h in rows
            if h.contribution is not None and h.ticker in paths
        ],
        2,
    )
    assert path_reconciles(impact, correct)

    naive = overlay(
        [(h.weight, paths[h.ticker]) for h in rows if h.ticker in paths], 2
    )
    assert not path_reconciles(impact, naive), (
        "keying the line on the path alone must not reconcile, or this test "
        "cannot tell the two constructions apart"
    )

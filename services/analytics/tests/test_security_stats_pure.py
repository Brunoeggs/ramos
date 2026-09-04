"""Per-security readings survive a blocked portfolio: the pure half.

A portfolio-level refusal and a security-level absence are different statements,
and the export used to make only the first one. One holding whose adjustment basis
could not be decided made `analyze` refuse the book -- correctly, because a
portfolio measured without one of its holdings is a different portfolio -- and the
refusal then erased *every* per-security figure on the sheet: twelve holdings, six
columns, seventy-two cells reporting an absence Ramos did not have. CLIP's own
annual return is a function of CLIP's own price history, and COST being
unclassifiable says nothing about it.

Two things are tested here, both without a database.

**Who gets omitted, and when.** `_unusable` reads the payload Phase 2 already
returned. It must name the securities a refusal blamed, and must name nothing at
all for a refusal no subset of holdings could repair -- a book whose weights do
not total is not fixed by dropping a holding, and guessing at that repair is worse
than leaving the columns absent.

**What a reduced draft is.** `portfolio.subset.without` renormalizes, and the
reason that is safe is the reason the whole design holds: not one of the six
figures reads the weight vector. `test_export_security_stats.py` proves that
against the engines; this file pins the transform itself.
"""

from __future__ import annotations

import pytest

from ramos.analytics.types import AnalysisStatus
from ramos.pipeline import export as pipeline
from ramos.portfolio import subset
from ramos.portfolio.types import ConstructionMode, Holding, PortfolioDraft, Side
from ramos.portfolio.weights import weight_total


def _payload(status: str, *holdings: tuple[str, str | None]) -> dict:
    """The shape `pipeline.analytics.result_payload` produces for a refusal.

    Both halves, because the difference between them is what one of these tests
    is about. `holdings[].problem` is filled in for every holding that has one,
    *before* the engine decides which refusal to return; `diagnostics` is what the
    branch it took actually said. Only the second answers "is this security why
    the book was refused".
    """
    return {
        "status": status,
        "holdings": [
            {"ticker": t, "problem": p, "problem_note": p and f"{t}: {p}"}
            for t, p in holdings
        ],
        "diagnostics": [
            {
                "code": p,
                "severity": "critical",
                "message": f"{t}: {p}",
                "tickers": [t],
            }
            for t, p in holdings
            if p
        ],
    }


def _portfolio_level(status: str, code: str, *holdings: tuple[str, str | None]) -> dict:
    """A refusal whose diagnostic names no ticker, with holdings that still carry one.

    The exact shape of `engine.analyze`'s `weight_problem` branch: a share-quantity
    book with no day on which every holding can be valued returns `NO_HISTORY`
    with `Diagnostic(code, "critical", message)` and no tickers -- while a holding
    in the same book can be individually quarantined, because `wants_prices` fills
    `closes` from raw bars whatever the adjustment basis says.
    """
    payload = _payload(status, *holdings)
    payload["diagnostics"] = [
        {"code": code, "severity": "critical", "message": code, "tickers": []}
    ]
    return payload


# ==================================================== 1. which securities are omitted


def test_a_quarantined_basis_names_the_security_it_blocked_on():
    found = pipeline._unusable(
        _payload(
            AnalysisStatus.DATA_QUALITY_BLOCKED.value,
            ("AAA", None),
            ("BBB", "quarantined_basis"),
            ("CCC", None),
        )
    )
    assert found == frozenset({"BBB"})


def test_a_holding_with_no_history_is_omitted_too():
    """`no_history` is the other refusal a subset can answer.

    Five problem kinds reach this payload -- `unknown_ticker`, `no_history`,
    `unclassified_basis`, `unreadable_basis`, `quarantined_basis` -- and all of
    them mean the same thing at the security grain: Phase 2 has no return series
    for it, so it has no per-security figure and never gets one invented.
    """
    found = pipeline._unusable(
        _payload(
            AnalysisStatus.NO_HISTORY.value,
            ("AAA", None),
            ("BBB", "unknown_ticker"),
        )
    )
    assert found == frozenset({"BBB"})


def test_an_analysis_that_succeeded_omits_nothing():
    """The path every healthy model takes, and it must be byte-identical to before."""
    assert pipeline._unusable(
        _payload(AnalysisStatus.OK.value, ("AAA", None), ("BBB", None))
    ) == frozenset()


@pytest.mark.parametrize(
    "status",
    [
        AnalysisStatus.PORTFOLIO_INVALID.value,
        AnalysisStatus.INSUFFICIENT_HISTORY.value,
        AnalysisStatus.UNSUPPORTED_POLICY.value,
        AnalysisStatus.ENGINE_ERROR.value,
    ],
)
def test_a_refusal_no_subset_could_repair_omits_nothing(status):
    """Fail-closed, and this is the guard that keeps it honest.

    Weights that do not total, histories that do not overlap, a policy the engine
    does not implement, a crash. None of those is repaired by dropping a holding,
    and a reduced pass over such a book would produce numbers describing a
    portfolio nobody asked about. No named securities, no reduced pass, columns
    stay `#N/A` exactly as today.
    """
    assert pipeline._unusable(
        _payload(status, ("AAA", None), ("BBB", "quarantined_basis"))
    ) == frozenset()


def test_a_valuation_failure_omits_nothing_even_when_a_holding_is_quarantined():
    """The `NO_HISTORY` sub-case both reviews flagged, and the one that used to
    hold only by coincidence.

    `NO_HISTORY` is returned from two independent branches. One names securities.
    The other is a share-quantity book with no common valuation day -- a fact
    about the book, whose diagnostic carries no ticker on purpose. Reading
    `holdings[].problem` could not tell them apart, so a coincidentally
    quarantined holding in such a book would have been named as the blocker, sent
    through a reduced pass that fails again for the real reason, and printed in a
    client's workbook as the cause. Reading the diagnostics distinguishes them.
    """
    assert pipeline._unusable(
        _portfolio_level(
            AnalysisStatus.NO_HISTORY.value,
            "no_common_valuation_day",
            ("AAA", None),
            ("BBB", "quarantined_basis"),
        )
    ) == frozenset()


def test_a_diagnostic_that_is_not_about_one_security_omits_nothing():
    """Belt to the braces above: an unrecognised code names nobody, whatever
    tickers it happens to carry."""
    payload = _payload(AnalysisStatus.NO_HISTORY.value, ("AAA", None))
    payload["diagnostics"] = [
        {
            "code": "some_future_portfolio_level_code",
            "severity": "critical",
            "message": "x",
            "tickers": ["AAA", "BBB"],
        }
    ]
    assert pipeline._unusable(payload) == frozenset()


def test_every_security_problem_code_the_engine_raises_is_recognised():
    """`_SECURITY_CODES` against `SecurityInput`'s own vocabulary.

    The engine sets `problem` to one of five strings in
    `pipeline.analytics.build_security_inputs`, and adds `no_data` itself for a
    holding it was handed no input for. A sixth appearing there and not here would
    silently stop being recoverable -- the columns would go back to `#N/A` for
    every holding with nothing to say it had happened.
    """
    import inspect

    from ramos.pipeline import analytics as ap

    source = inspect.getsource(ap.build_security_inputs)
    found = {
        line.split('problem="', 1)[1].split('"', 1)[0]
        for line in source.splitlines()
        if 'problem="' in line
    }
    assert found, "no problem codes found in build_security_inputs"
    assert found <= pipeline._SECURITY_CODES, found - pipeline._SECURITY_CODES


def test_an_absent_payload_omits_nothing():
    assert pipeline._unusable(None) == frozenset()
    assert pipeline._unusable({}) == frozenset()
    assert pipeline._unusable(
        {"status": AnalysisStatus.NO_HISTORY.value}
    ) == frozenset()


def test_the_ticker_is_normalised_the_way_a_holding_normalises_its_own():
    """`Holding.__post_init__` upper-cases; a payload read back has no such guarantee."""
    found = pipeline._unusable(
        _payload(AnalysisStatus.DATA_QUALITY_BLOCKED.value, (" bbb ", "quarantined_basis"))
    )
    assert found == frozenset({"BBB"})


# ==================================================== 2. what a reduced draft is


def _model(*pairs: tuple[str, float]) -> PortfolioDraft:
    return PortfolioDraft(
        name="Subset",
        holdings=tuple(Holding(ticker=t, target_weight=w) for t, w in pairs),
    )


def test_an_empty_omit_returns_the_draft_itself():
    """Not a renormalized copy. Every existing caller passes `()`."""
    draft = _model(("AAA", 0.6), ("BBB", 0.4))
    assert subset.without(draft, ()) is draft
    assert subset.without(draft, ("ZZZ",)) is draft


def test_the_named_holding_goes_and_the_rest_still_total_one():
    draft = _model(("AAA", 0.5), ("BBB", 0.3), ("CCC", 0.2))
    reduced = subset.without(draft, {"BBB"})
    assert reduced.tickers == ("AAA", "CCC")
    assert weight_total(reduced.holdings) == pytest.approx(1.0, abs=1e-12)


def test_relative_sizing_is_preserved_rather_than_reallocated():
    """0.5 against 0.2 is 2.5:1 before and after. This is a rescale, not a trade."""
    reduced = subset.without(_model(("AAA", 0.5), ("BBB", 0.3), ("CCC", 0.2)), {"BBB"})
    weights = {h.ticker: h.target_weight for h in reduced.holdings}
    assert weights["AAA"] / weights["CCC"] == pytest.approx(2.5, rel=1e-12)


def test_a_share_quantity_book_is_not_rescaled():
    """Its weights come from quantities and prices, so `weights_unbalanced` does
    not apply -- and rescaling the quantities would change the very market values
    the workbook reports."""
    draft = PortfolioDraft(
        name="Positions",
        construction_mode=ConstructionMode.POSITION_ACTUAL,
        holdings=(
            Holding(ticker="AAA", quantity=100.0),
            Holding(ticker="BBB", quantity=50.0),
        ),
    )
    reduced = subset.without(draft, {"BBB"})
    assert reduced.tickers == ("AAA",)
    assert reduced.holdings[0].quantity == 100.0


def test_a_short_leg_keeps_its_side():
    draft = PortfolioDraft(
        name="Hedged",
        holdings=(
            Holding(ticker="AAA", target_weight=1.0),
            Holding(ticker="BBB", target_weight=0.2, side=Side.SHORT),
            Holding(ticker="CCC", target_weight=0.2),
        ),
    )
    reduced = subset.without(draft, {"CCC"})
    kept = {h.ticker: h for h in reduced.holdings}
    assert kept["BBB"].side is Side.SHORT
    assert weight_total(reduced.holdings) == pytest.approx(1.0, abs=1e-12)


def test_the_case_of_the_omitted_ticker_does_not_matter():
    reduced = subset.without(_model(("AAA", 0.6), ("BBB", 0.4)), {"bbb"})
    assert reduced.tickers == ("AAA",)


def test_omitting_everything_leaves_no_holdings_rather_than_raising():
    """`analyze` then refuses it for `no_holdings`, which is the right refusal.

    Nothing here decides whether a subset is worth analysing; that is the
    engine's, and it already has a rule for a book with nothing in it.
    """
    reduced = subset.without(_model(("AAA", 1.0)), {"AAA"})
    assert reduced.holdings == ()


def test_the_original_draft_is_untouched():
    draft = _model(("AAA", 0.5), ("BBB", 0.3), ("CCC", 0.2))
    subset.without(draft, {"BBB"})
    assert draft.tickers == ("AAA", "BBB", "CCC")
    assert [h.target_weight for h in draft.holdings] == [0.5, 0.3, 0.2]

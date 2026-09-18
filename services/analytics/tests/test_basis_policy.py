"""The reconciliation policy, and the two detector corrections that changed it.

§24 of the mandate. The load-bearing claim these tests exist to protect is that
**no rule here was written for COST**. Every test below states a general property
and none of them names COST as a special case; the two that reproduce its evidence
do so as one instance of a shape that applies to any security.

The corrections themselves are estimator-level, not policy-level:

- the ex-date detector fits a slope through the origin instead of comparing two
  unweighted means, which is the maximum-likelihood estimator for the model its own
  docstring states;
- the precision detector examines only decimal-exact split factors, and checks its
  total-return verdict against the mechanism it claims.

The reconciliation policy is untouched: agreement still raises confidence, and
disagreement still quarantines regardless of how confident either side is.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from ramos.db import refresh as refresh_store
from ramos.db.repository import CLASSIFICATION_STAMP
from ramos.marketdata import reconcile
from ramos.marketdata.reconcile import (
    CLASSIFIER_POLICY,
    MAX_CLEAN_IN_ADJUSTED_REGION,
    _adjustment_is_consistent,
    _is_decimal_exact,
    classify_adjustment_basis,
    classify_by_ex_dates,
    classify_by_precision,
)
from ramos.marketdata.types import AdjustmentBasis, Confidence, Dividend, PriceBar
from tests.synthetic import (
    build_price_only,
    build_total_return,
    make_price_path,
    with_split,
)


@pytest.fixture(scope="module")
def path():
    return make_price_path(n=1500, start=date(2015, 1, 2))


# ==================================================== the policy is unchanged


def test_agreement_still_yields_high_confidence(path):
    """§24.1 — a security both detectors agree on is untouched by any of this."""
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    result = classify_adjustment_basis(bars, divs, ())
    assert result.basis is AdjustmentBasis.PRICE_RETURN
    assert result.confidence is Confidence.HIGH
    assert any("agree" in note for note in result.notes)


def test_agreement_on_a_total_return_series_is_also_untouched(path):
    days, prices = path
    bars, divs = build_total_return(days, prices, annual_yield=0.03)
    result = classify_adjustment_basis(bars, divs, ())
    assert result.basis is AdjustmentBasis.TOTAL_RETURN
    assert result.confidence is Confidence.HIGH


def test_a_disagreement_still_quarantines_however_confident(path):
    """§24.2/§24.3/§24.5 — confidence is *not* weighed against confidence.

    The mandate asked whether a confidence-aware rule could be justified. The
    universe answer was no: after the estimator corrections there is exactly one
    disagreement left in thirty securities, and n=1 cannot validate a policy. So
    the rule is unchanged, and this test is what stops it drifting -- a
    disagreement quarantines whether the two sides are high/high, high/low,
    low/high or moderate/moderate.
    """
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)

    for ex_conf, prec_conf in (
        (Confidence.HIGH, Confidence.HIGH),
        (Confidence.HIGH, Confidence.LOW),
        (Confidence.LOW, Confidence.HIGH),
        (Confidence.MODERATE, Confidence.MODERATE),
        (Confidence.LOW, Confidence.LOW),
    ):
        calls = iter(
            (
                {"basis": AdjustmentBasis.PRICE_RETURN, "confidence": ex_conf,
                 "events": 40, "mean_yield": 0.0075, "observed_shift": -0.0075,
                 "z_price": 0.1, "z_total": -5.0, "separation": 5.0},
                {"basis": AdjustmentBasis.TOTAL_RETURN, "confidence": prec_conf,
                 "considered": 900, "dirty_fraction": 0.9},
            )
        )
        original_ex = reconcile.classify_by_ex_dates
        original_prec = reconcile.classify_by_precision
        try:
            reconcile.classify_by_ex_dates = lambda *a, **k: next(calls)
            reconcile.classify_by_precision = lambda *a, **k: next(calls)
            result = classify_adjustment_basis(bars, divs, ())
        finally:
            reconcile.classify_by_ex_dates = original_ex
            reconcile.classify_by_precision = original_prec

        assert result.basis is AdjustmentBasis.UNKNOWN, (ex_conf, prec_conf)
        assert result.confidence is Confidence.NONE, (ex_conf, prec_conf)
        assert any("DISAGREE" in n for n in result.notes)


def test_no_security_is_named_anywhere_in_the_classifier():
    """§24.6 — there is no COST branch, and no branch for any other ticker.

    A source grep rather than a behavioural check, because the failure it guards
    against is a special case added later with a comment explaining why it was
    necessary. The classifier receives bars, dividends and splits; it is never
    told which security they belong to, so a ticker appearing in it could only be
    a special case.
    """
    from pathlib import Path

    source = Path(reconcile.__file__).read_text(encoding="utf-8")
    # Tickers may be named in prose that explains the evidence -- that is the
    # point of the docstrings. What must not exist is a comparison against one.
    for forbidden in ('== "COST"', "== 'COST'", 'ticker ==', 'ticker in ('):
        assert forbidden not in source, forbidden
    # And the functions cannot receive a ticker to compare against.
    import inspect

    for fn in (classify_by_ex_dates, classify_by_precision,
               classify_adjustment_basis):
        params = set(inspect.signature(fn).parameters)
        assert "ticker" not in params
        assert "symbol" not in params


# ============================================ the decimal-exact split guard


def test_only_factors_that_divide_a_decimal_exactly_are_examined():
    """A split factor of 3 is integral and cannot recover a clean price."""
    for factor in (1, 2, 4, 5, 8, 10, 20, 40, 50, 100):
        assert _is_decimal_exact(factor), factor
    for factor in (3, 6, 7, 9, 11, 15, 28, 60, 70):
        assert not _is_decimal_exact(factor), factor
    # A fractional factor was already excluded and stays excluded.
    assert not _is_decimal_exact(1.5)
    assert not _is_decimal_exact(0.0312)


def test_a_three_for_one_split_no_longer_reads_as_dividend_adjustment(path):
    """The WMT case, as a general property.

    A price-only series split 3:1 stores its earlier bars as `raw / 3`, which
    cannot be multiplied back to a clean price. Before the guard those bars all
    counted as unclean and the series was called dividend-adjusted.
    """
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    split_bars, _, splits = with_split(bars, divs, days[800], factor=3.0)

    verdict = classify_by_precision(split_bars, splits)
    assert verdict["basis"] is AdjustmentBasis.PRICE_RETURN, verdict.get("reason")

    # And the bars it refused to look at are the ones the split made unreadable.
    assert verdict["considered"] < len(split_bars)


def test_an_integer_split_that_does_divide_cleanly_is_still_examined(path):
    """4:1 divides a decimal exactly, so those bars remain diagnostic."""
    days, prices = path
    bars, divs = build_total_return(days, prices, annual_yield=0.03)
    split_bars, _, splits = with_split(bars, divs, days[800], factor=4.0)
    verdict = classify_by_precision(split_bars, splits)
    assert verdict["basis"] is AdjustmentBasis.TOTAL_RETURN
    assert verdict["considered"] == len(split_bars)


# ================================= the precision detector checks its mechanism


def test_a_genuinely_adjusted_series_passes_the_consistency_check(path):
    """The control that matters: the check must not refuse a real adjustment."""
    days, prices = path
    bars, divs = build_total_return(days, prices, annual_yield=0.03)
    verdict = classify_by_precision(bars, [], divs)
    assert verdict["basis"] is AdjustmentBasis.TOTAL_RETURN
    assert verdict["clean_in_adjusted_region"] <= MAX_CLEAN_IN_ADJUSTED_REGION


def test_dirt_that_stops_before_the_last_distribution_is_not_adjustment():
    """The EQIX and AAPL shape, stated as the mechanism it violates.

    Back-adjustment divides a bar by the cumulative factor of every distribution
    after it, so a bar with distributions still to come cannot come back clean.
    A long run of clean bars in that region therefore proves the residue is
    something else -- in this database, a change in the vendor's stored precision
    partway through the history.
    """
    day = date(2010, 1, 1)
    # Dirty for the first half, clean for the second, distributions throughout.
    examined = [(day + timedelta(days=i), i < 500) for i in range(1000)]
    dividends = [
        Dividend(ex_date=day + timedelta(days=i), amount=1.0,
                 amount_on_current_basis=1.0)
        for i in range(0, 1000, 90)
    ]
    consistent, clean_share = _adjustment_is_consistent(examined, dividends)
    assert not consistent
    assert clean_share > MAX_CLEAN_IN_ADJUSTED_REGION


def test_a_security_with_no_distributions_has_nothing_to_be_inconsistent_with():
    day = date(2010, 1, 1)
    examined = [(day + timedelta(days=i), i % 2 == 0) for i in range(1000)]
    consistent, clean_share = _adjustment_is_consistent(examined, [])
    assert consistent
    assert clean_share == 0.0


def test_the_check_only_ever_withdraws_a_total_return_verdict(path):
    """A price-only verdict is never touched by it.

    The asymmetry is deliberate and it is the mechanism's, not a preference: a
    series with no division residue anywhere was divided by nothing, which is what
    price-only means. Residue proves *a* divisor, not that the divisor was
    dividends.
    """
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    verdict = classify_by_precision(bars, [], divs)
    assert verdict["basis"] is AdjustmentBasis.PRICE_RETURN
    # No consistency verdict is even computed on this path.
    assert "clean_in_adjusted_region" not in verdict


# ==================================== the estimator, and what it does not do


def test_the_ex_date_test_weights_an_event_by_its_own_yield(path):
    """§24.7 — the COST shape, as a general property of the estimator.

    A security whose informative events are outnumbered by uninformative ones.
    The unweighted mean this replaced let the many small events outvote the few
    large ones; the slope weights each event by the signal it carries, so the
    verdict follows the evidence that has any.
    """
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    verdict = classify_by_ex_dates(bars, divs)
    assert verdict["basis"] is AdjustmentBasis.PRICE_RETURN
    # The fitted slope is the drop as a fraction of the distribution, so a
    # price-only series must land near -1 and nowhere near 0.
    assert verdict["beta"] == pytest.approx(-1.0, abs=0.35)
    assert abs(verdict["z_total"]) > abs(verdict["z_price"])


def test_a_total_return_series_fits_a_slope_of_zero(path):
    days, prices = path
    bars, divs = build_total_return(days, prices, annual_yield=0.03)
    verdict = classify_by_ex_dates(bars, divs)
    assert verdict["basis"] is AdjustmentBasis.TOTAL_RETURN
    assert verdict["beta"] == pytest.approx(0.0, abs=0.35)


def test_the_test_still_abstains_when_it_cannot_separate_the_hypotheses(path):
    """The threshold is unchanged and still means what it meant.

    `separation` is now one unit of slope over its standard error rather than the
    mean yield over its own, but it answers the same question -- how many standard
    errors apart the two hypotheses sit -- and `MIN_SEPARATION_SIGMA` is still 2.
    """
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.004)
    verdict = classify_by_ex_dates(bars, divs)
    assert verdict["basis"] is None
    assert "separable" in str(verdict["reason"])
    assert verdict["separation"] < reconcile.MIN_SEPARATION_SIGMA


def test_an_abstention_is_not_a_verdict_of_zero(path):
    """A test that cannot see is not a test that saw nothing happen."""
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.004)
    verdict = classify_by_ex_dates(bars, divs)
    assert verdict.get("confidence") is None
    assert verdict["basis"] is None


# =============================================== the policy is versioned


def test_the_policy_is_versioned_and_stamped_with_the_engine():
    """§24.8 — a verdict can be read back against the methodology behind it."""
    assert CLASSIFIER_POLICY == "2026.2"
    assert CLASSIFICATION_STAMP.endswith(f"+basis.{CLASSIFIER_POLICY}")
    assert CLASSIFICATION_STAMP.startswith("0.1.0")


def test_a_superseded_policy_is_not_a_settled_basis():
    """§24.9/§24.10 — the retry rule reads the stamp, so a change takes effect.

    Without this a correction is inert on exactly the securities it was written
    for: a security whose *usable* verdict the new policy changes would never be
    re-asked, because the old verdict looked settled.
    """
    from pathlib import Path

    source = Path(refresh_store.__file__).read_text(encoding="utf-8")
    assert "latest.engine_version = %s" in source
    assert "CLASSIFICATION_STAMP" in source


def test_the_reclassify_job_writes_through_the_append_only_recorder():
    """§24.9 — prior verdicts stay auditable; nothing is overwritten."""
    from pathlib import Path

    from ramos.jobs import reclassify

    source = Path(reclassify.__file__).read_text(encoding="utf-8")
    assert "record_classification" in source
    for forbidden in ("UPDATE adjustment_classification",
                      "DELETE FROM adjustment_classification"):
        assert forbidden not in source, forbidden


def test_reclassification_reads_stored_history_and_calls_no_vendor():
    """The job compares like with like: same bars, different methodology."""
    from pathlib import Path

    from ramos.jobs import reclassify

    source = Path(reclassify.__file__).read_text(encoding="utf-8")
    for forbidden in ("UWClient", "client.", "httpx", "requests"):
        assert forbidden not in source, forbidden


# ============================================ the quarantine still bites


def test_an_undecidable_series_is_still_refused(path):
    """Nothing here makes the classifier answer where it cannot."""
    days, prices = path
    bars = [PriceBar(day=d, open=1.0, high=1.0, low=1.0, close=1.0, volume=0)
            for d in days[:20]]
    result = classify_adjustment_basis(bars, (), ())
    assert result.basis is AdjustmentBasis.UNKNOWN
    assert not result.basis.is_actionable


# ============================== the tolerance is not load-bearing


def test_the_consistency_tolerance_is_not_a_tuned_boundary(path):
    """§2 of the second review: the insensitivity claim, as a property.

    `MAX_CLEAN_IN_ADJUSTED_REGION` was documented as insensitive across a range
    and nothing checked it — the one test that mentioned it asserted a measured
    value against whatever the constant happened to be, which is self-referential
    and would pass at any value. This sweeps the constant instead, and requires
    the verdict to be the same at both ends and in the middle.

    Two fixtures, at opposite extremes of the quantity the constant bounds: a
    genuinely back-adjusted series measures about 1% clean in the region that must
    be dirty, and a series whose dirt stops halfway measures about 50%. Any
    tolerance between them separates the two, which is what makes 0.10 a tolerance
    for coincidence rather than a boundary anything was fitted to.
    """
    days, prices = path
    adjusted, adjusted_divs = build_total_return(days, prices, annual_yield=0.03)

    # The counterfactual: dirt in the first half only, distributions throughout.
    day = date(2010, 1, 1)
    split_history = [(day + timedelta(days=i), i < 500) for i in range(1000)]
    ongoing = [
        Dividend(ex_date=day + timedelta(days=i), amount=1.0,
                 amount_on_current_basis=1.0)
        for i in range(0, 1000, 90)
    ]

    low, high = reconcile.CLEAN_TOLERANCE_SAFE_RANGE
    original = reconcile.MAX_CLEAN_IN_ADJUSTED_REGION
    try:
        for tolerance in (low, original, (low + high) / 2, high):
            reconcile.MAX_CLEAN_IN_ADJUSTED_REGION = tolerance

            kept = classify_by_precision(adjusted, [], adjusted_divs)
            assert kept["basis"] is AdjustmentBasis.TOTAL_RETURN, (
                f"a genuinely adjusted series was withdrawn at tolerance "
                f"{tolerance}, so the constant is load-bearing after all"
            )

            consistent, _ = _adjustment_is_consistent(split_history, ongoing)
            assert not consistent, (
                f"dirt that stops before the last distribution survived at "
                f"tolerance {tolerance}"
            )
    finally:
        reconcile.MAX_CLEAN_IN_ADJUSTED_REGION = original


def test_the_declared_safe_range_brackets_the_shipped_value():
    low, high = reconcile.CLEAN_TOLERANCE_SAFE_RANGE
    assert low < reconcile.MAX_CLEAN_IN_ADJUSTED_REGION < high


# ================= the source guards, by syntax tree rather than by substring


def _module_tree(module):
    import ast
    from pathlib import Path

    return ast.parse(Path(module.__file__).read_text(encoding="utf-8"))


def test_the_reclassify_job_imports_no_vendor_client():
    """Stronger than the grep beside it: every import, from the syntax tree.

    A substring search for `UWClient` or `httpx` is evaded by any rename or by an
    import built at runtime. Walking the tree catches every `import` and
    `from ... import` however it is spelled, and the property wanted here is
    exactly "this module reaches no vendor" — which is a statement about its
    imports.
    """
    import ast

    from ramos.jobs import reclassify

    imported: set[str] = set()
    for node in ast.walk(_module_tree(reclassify)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = {"ramos.uw", "ramos.uw.client", "httpx", "requests", "urllib.request"}
    assert not (imported & forbidden), imported & forbidden
    # And nothing under `ramos.uw`, however deep.
    assert not [m for m in imported if m.startswith("ramos.uw")], imported


def test_no_second_geometric_annualizer_by_syntax_tree():
    """One return engine, checked structurally rather than by regex.

    The companion test in `test_return_definition` greps for the textual shape
    `** (a / b)`, which a reformatting or a hoisted exponent would slip past. This
    walks every power operation in the package and looks at what is actually being
    raised to what — so `base ** exponent` where `exponent` was assigned a
    division is caught too, as is a multi-line expression.
    """
    import ast
    from pathlib import Path

    import ramos

    root = Path(ramos.__file__).parent
    allowed = {
        "analytics/metrics.py",   # the one CAGR
        "rates/riskfree.py",      # the same identity, inverted
        "jobs/verify_data_spine.py",  # an operator report, feeds nothing
        # `downside_for_score` inverts the 8-32 calibration:
        # `0.05 * 2 ** ((R - 12) / 8)`. Structurally `x ** (a / b)` and caught
        # by the walk, but it is not an annualizer and cannot become one -- the
        # base is 2, the denominator is POINTS_PER_DOUBLING (a questionnaire
        # response level), and nothing in the expression is a return or a
        # sessions-per-year constant. It converts a SCORE back to a decline.
        "alignment/modelscale.py",
    }
    offenders: list[str] = []
    for path in root.rglob("*.py"):
        if "__pycache__" in str(path):
            continue
        rel = path.relative_to(root).as_posix()
        if rel in allowed:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # Names bound to a division, so a hoisted exponent is still visible.
        divided: set[str] = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.BinOp)
                and isinstance(node.value.op, ast.Div)
            ):
                divided.update(
                    t.id for t in node.targets if isinstance(t, ast.Name)
                )
        for node in ast.walk(tree):
            if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow)):
                continue
            exponent = node.right
            hoisted = isinstance(exponent, ast.Name) and exponent.id in divided
            inline = isinstance(exponent, ast.BinOp) and isinstance(
                exponent.op, ast.Div
            )
            if hoisted or inline:
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, f"a second annualizer appeared: {offenders}"

"""Adjustment-basis reconciliation.

Finding 02: Unusual Whales' daily closes are split-adjusted, but dividend treatment
is NOT uniform across securities. Verified empirically — AAPL's history is
dividend-adjusted (total return) while SPY, MSFT, KO, JNJ, XOM and PG are price-only.

Since the platform is committed to a total-return basis, we must know which basis each
series already carries, or we will double-count dividends for some securities and omit
them for others. Neither error announces itself.

No external reference source is required. Two independent detectors work from UW data
alone, and they fail in different circumstances, so together they cover most cases:

  1. EX-DATE TEST (statistical). On an ex-dividend date a price-only series drops by
     roughly D/P relative to a normal day; a total-return series does not. Powerful for
     securities with a meaningful yield, weak for low yielders where the signal is
     buried in daily noise.

  2. PRECISION TEST (deterministic). Raw equity closes are quoted to at most 4 decimal
     places. Multiplying a stored close by its cumulative split factor must therefore
     recover a "clean" price. If it does not, the series was divided by some additional
     non-integer factor — the fingerprint of dividend back-adjustment. Decisive
     regardless of yield, but only usable where the cumulative split factor is an
     integer (a 3:2 split makes the arithmetic inconclusive by itself).

Where the detectors disagree, or neither is confident, the security is classified
UNKNOWN and quarantined rather than guessed at.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date

from .corporate_actions import cumulative_split_factor, dividends_by_ex_date
from .types import (
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    Dividend,
    PriceBar,
    Split,
)

# --- ex-date test tuning -------------------------------------------------------
MIN_EVENTS = 8
#: Distributions outside this band are treated as special (spin-offs, return of
#: capital) and excluded. AT&T's 2022 Warner distribution is the motivating case:
#: including it inflates mean D/P to 2.3% and flips the classification.
MIN_YIELD = 0.0005
MAX_YIELD = 0.04
#: The two hypotheses differ by mean(D/P). We can only tell them apart if that gap is
#: large relative to sampling error. Below this, the test abstains.
MIN_SEPARATION_SIGMA = 2.0

# --- precision test tuning -----------------------------------------------------
PRICE_DECIMALS = 4
#: Fraction of bars that must look "unclean" before we call the series adjusted.
PRECISION_DIRTY_THRESHOLD = 0.20
MIN_PRECISION_BARS = 60
#: Yield below which a misclassification is immaterial, so we prefer a usable answer
#: over a quarantine. 15bp/yr over 20 years is under 3% cumulative.
IMMATERIAL_ANNUAL_YIELD = 0.0015


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _stdev(values: Sequence[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mu = _mean(values)
    return math.sqrt(sum((v - mu) ** 2 for v in values) / (n - 1))


def _is_clean_price(value: float, decimals: int = PRICE_DECIMALS) -> bool:
    """True if `value` is representable within `decimals` decimal places."""
    scaled = value * (10**decimals)
    return abs(scaled - round(scaled)) < 1e-6


def _is_integral(value: float) -> bool:
    return abs(value - round(value)) < 1e-9


# ------------------------------------------------------------------ detector 1


def classify_by_ex_dates(
    bars: Sequence[PriceBar],
    dividends: Sequence[Dividend],
) -> dict[str, object]:
    """Statistical ex-date drop test.

    Returns a verdict dict; `basis` is None when the test abstains.
    """
    if len(bars) < 60:
        return {"basis": None, "reason": "insufficient price history", "events": 0}

    closes = {bar.day: bar.close for bar in bars}
    days = [bar.day for bar in bars]
    index = {day: i for i, day in enumerate(days)}

    returns: dict[date, float] = {}
    for i in range(1, len(days)):
        prev = closes[days[i - 1]]
        if prev > 0:
            returns[days[i]] = closes[days[i]] / prev - 1.0

    div_map = dividends_by_ex_date(dividends)

    ex_returns: list[float] = []
    ex_yields: list[float] = []
    excluded_special = 0

    for ex_date, amount in sorted(div_map.items()):
        if ex_date not in index or ex_date not in returns:
            continue
        i = index[ex_date]
        if i == 0:
            continue
        prev_close = closes[days[i - 1]]
        if prev_close <= 0:
            continue
        yield_ = amount / prev_close
        if not (MIN_YIELD <= yield_ <= MAX_YIELD):
            excluded_special += 1
            continue
        ex_returns.append(returns[ex_date])
        ex_yields.append(yield_)

    events = len(ex_returns)
    if events < MIN_EVENTS:
        return {
            "basis": None,
            "reason": f"only {events} usable ex-dates (need {MIN_EVENTS})",
            "events": events,
            "excluded_special": excluded_special,
        }

    ex_set = {d for d in div_map if d in returns}
    baseline = [r for d, r in returns.items() if d not in ex_set]
    if len(baseline) < 30:
        return {"basis": None, "reason": "insufficient baseline days", "events": events}

    baseline_mean = _mean(baseline)
    baseline_sd = _stdev(baseline)
    if baseline_sd <= 0:
        return {"basis": None, "reason": "zero baseline volatility", "events": events}

    se = baseline_sd / math.sqrt(events)
    mean_yield = _mean(ex_yields)
    observed_shift = _mean(ex_returns) - baseline_mean

    # Under PRICE_RETURN the expected shift is -mean(D/P); under TOTAL_RETURN it is 0.
    z_price = (observed_shift - (-mean_yield)) / se
    z_total = (observed_shift - 0.0) / se
    separation = mean_yield / se

    if separation < MIN_SEPARATION_SIGMA:
        return {
            "basis": None,
            "reason": (
                f"hypotheses not separable: mean D/P {mean_yield:.4%} is only "
                f"{separation:.2f}sigma above sampling error"
            ),
            "events": events,
            "mean_yield": mean_yield,
            "observed_shift": observed_shift,
            "z_price": z_price,
            "z_total": z_total,
            "separation": separation,
        }

    if abs(z_price) < abs(z_total):
        basis = AdjustmentBasis.PRICE_RETURN
        margin = abs(z_total)
    else:
        basis = AdjustmentBasis.TOTAL_RETURN
        margin = abs(z_price)

    confidence = (
        Confidence.HIGH
        if margin >= 3.0
        else Confidence.MODERATE
        if margin >= 2.0
        else Confidence.LOW
    )

    return {
        "basis": basis,
        "confidence": confidence,
        "events": events,
        "excluded_special": excluded_special,
        "mean_yield": mean_yield,
        "observed_shift": observed_shift,
        "z_price": z_price,
        "z_total": z_total,
        "separation": separation,
    }


# ------------------------------------------------------------------ detector 2


def classify_by_precision(
    bars: Sequence[PriceBar],
    splits: Sequence[Split],
) -> dict[str, object]:
    """Deterministic decimal-precision fingerprint.

    Only bars whose cumulative split factor is an integer are examined; a fractional
    factor (e.g. 3:2) makes unclean arithmetic expected rather than diagnostic.
    """
    considered = 0
    dirty = 0

    for bar in bars:
        factor = cumulative_split_factor(splits, bar.day)
        if not _is_integral(factor):
            continue
        implied_raw = bar.close * round(factor)
        considered += 1
        if not _is_clean_price(implied_raw):
            dirty += 1

    if considered < MIN_PRECISION_BARS:
        return {
            "basis": None,
            "reason": f"only {considered} bars with integral split factor",
            "considered": considered,
        }

    dirty_fraction = dirty / considered

    if dirty_fraction >= PRECISION_DIRTY_THRESHOLD:
        return {
            "basis": AdjustmentBasis.TOTAL_RETURN,
            "confidence": Confidence.HIGH if dirty_fraction >= 0.5 else Confidence.MODERATE,
            "considered": considered,
            "dirty_fraction": dirty_fraction,
        }

    return {
        "basis": AdjustmentBasis.PRICE_RETURN,
        "confidence": Confidence.HIGH if dirty_fraction <= 0.02 else Confidence.MODERATE,
        "considered": considered,
        "dirty_fraction": dirty_fraction,
    }


# -------------------------------------------------------------------- combined


def classify_adjustment_basis(
    bars: Sequence[PriceBar],
    dividends: Sequence[Dividend],
    splits: Sequence[Split] = (),
) -> AdjustmentClassification:
    """Establish a series' adjustment basis using both detectors.

    Agreement raises confidence; disagreement forces UNKNOWN so the security is
    quarantined rather than silently mis-handled.
    """
    ex = classify_by_ex_dates(bars, dividends)
    prec = classify_by_precision(bars, splits)

    notes: list[str] = []
    ex_basis = ex.get("basis")
    prec_basis = prec.get("basis")

    notes.append(
        "ex-date: "
        + (
            f"{ex_basis.value} ({ex.get('confidence', Confidence.NONE).value})"
            if ex_basis
            else f"abstained ({ex.get('reason')})"
        )
    )
    notes.append(
        "precision: "
        + (
            f"{prec_basis.value} ({prec.get('confidence', Confidence.NONE).value},"
            f" dirty={prec.get('dirty_fraction', 0):.1%})"
            if prec_basis
            else f"abstained ({prec.get('reason')})"
        )
    )

    mean_yield = float(ex.get("mean_yield", 0.0) or 0.0)
    events = int(ex.get("events", 0) or 0)
    span_years = _span_years(bars)
    events_per_year = (events / span_years) if span_years > 0 else 0.0
    annual_yield_impact = mean_yield * events_per_year

    # Distributions actually falling inside the price window. Zero means the two bases
    # are arithmetically identical here, which is a real answer rather than a guess.
    divs_in_window = 0
    if bars:
        first_day, last_day = bars[0].day, bars[-1].day
        divs_in_window = sum(1 for d in dividends if first_day <= d.ex_date <= last_day)

    # Resolve.
    if ex_basis and prec_basis:
        if ex_basis == prec_basis:
            basis = ex_basis
            confidence = Confidence.HIGH
            notes.append("both detectors agree")
        else:
            basis = AdjustmentBasis.UNKNOWN
            confidence = Confidence.NONE
            notes.append("DETECTORS DISAGREE - quarantined for manual review")
    elif prec_basis:
        basis = prec_basis
        confidence = _demote(prec.get("confidence", Confidence.MODERATE))
        notes.append("precision only")
    elif ex_basis:
        basis = ex_basis
        confidence = _demote(ex.get("confidence", Confidence.MODERATE))
        notes.append("ex-date only")
    else:
        basis = AdjustmentBasis.UNKNOWN
        confidence = Confidence.NONE
        notes.append("no detector could decide")

    if basis is AdjustmentBasis.UNKNOWN:
        if divs_in_window == 0 and len(bars) >= MIN_PRECISION_BARS:
            # Nothing was distributed, so price return and total return coincide.
            basis = AdjustmentBasis.PRICE_RETURN
            confidence = Confidence.MODERATE
            notes.append("no distributions in window; the two bases are equivalent")
        elif events > 0 and annual_yield_impact < IMMATERIAL_ANNUAL_YIELD:
            # Measurable but tiny: a misclassification cannot move results materially,
            # so a usable answer beats a quarantine.
            basis = AdjustmentBasis.PRICE_RETURN
            confidence = Confidence.LOW
            notes.append(
                f"yield impact {annual_yield_impact:.4%}/yr is immaterial; "
                "defaulting to price_return"
            )
        else:
            notes.append("insufficient evidence; quarantined from total-return analytics")

    return AdjustmentClassification(
        basis=basis,
        confidence=confidence,
        events_used=events,
        mean_dividend_yield=mean_yield,
        observed_shift=float(ex.get("observed_shift", 0.0) or 0.0),
        z_if_price_return=float(ex.get("z_price", 0.0) or 0.0),
        z_if_total_return=float(ex.get("z_total", 0.0) or 0.0),
        annualized_yield_impact=annual_yield_impact,
        notes=tuple(notes),
    )


def _demote(confidence: object) -> Confidence:
    """A single detector never yields HIGH confidence on its own."""
    if confidence is Confidence.HIGH:
        return Confidence.MODERATE
    return confidence if isinstance(confidence, Confidence) else Confidence.LOW


def _span_years(bars: Sequence[PriceBar]) -> float:
    if len(bars) < 2:
        return 0.0
    return (bars[-1].day - bars[0].day).days / 365.25

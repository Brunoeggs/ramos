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

Both detectors state the same physical model -- a distribution moves a price-only
series and does not move an adjusted one -- and both were found to be testing it
with the wrong statistic. Policy `2026.2` corrects the arithmetic in each; the
reconciliation *policy* above is unchanged, and deliberately so. See
`CLASSIFIER_POLICY`.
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

#: The reconciliation methodology, versioned.
#:
#: Stamped onto every classification row alongside `ENGINE_VERSION`, so a verdict
#: can be read back against the policy that produced it and a re-classification
#: under a new policy is recorded as a new row rather than deduplicated away as a
#: repeat. Follows `QUESTIONNAIRE_VERSION`'s precedent: a version is a guard, not
#: a label. No stored row is ever rewritten, so `2026.1` verdicts stay auditable.
#:
#: 2026.1  the shipped Phase 0 methodology.
#: 2026.2  two detector corrections, no policy change:
#:         - the ex-date test estimates the drop by least squares through the
#:           origin rather than by an unweighted difference of means;
#:         - the precision test examines only decimal-exact split factors, and
#:           checks its total-return verdict against its own mechanism.
CLASSIFIER_POLICY = "2026.2"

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
#: How much of the region where back-adjustment MUST bite may come back clean
#: before the total-return verdict is withdrawn. See `_adjustment_is_consistent`.
#:
#: **A tolerance for coincidence, not a tuned boundary**, and the gap it sits in is
#: wide: a genuinely back-adjusted series measures 1.2% clean in that region and
#: the two securities this withdraws measure 40% and 60%. Any value between those
#: reaches the same verdict for all three, which `test_basis_policy` pins by
#: sweeping the constant over the synthetic fixtures rather than by asserting a
#: measurement against itself.
#:
#: Worth knowing before changing it: the outcome is insensitive only while no real
#: security's clean share lands inside the sweep range. None does today. One that
#: did would make this constant load-bearing, and the honest response then is to
#: look at that security rather than to move the number.
MAX_CLEAN_IN_ADJUSTED_REGION = 0.10
#: The range over which the verdict must not change, so the claim above is a
#: property the suite checks rather than a comment.
CLEAN_TOLERANCE_SAFE_RANGE = (0.02, 0.39)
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


def _is_decimal_exact(factor: float) -> bool:
    """True if dividing by `factor` terminates in base 10.

    **An integral split factor is not enough, and assuming it was cost this
    detector a verdict.** A close stored on a split-adjusted basis is the raw
    price divided by the cumulative factor and then rounded to the vendor's
    precision. Multiplying it back recovers a clean price only when that division
    was exact -- which needs the factor's prime factorisation to be 2s and 5s,
    the only primes of ten.

    WMT is the case that found it. Its 3:1 split in February 2024 means every
    earlier bar is stored as raw/3: 46.18 comes back as 15.393333, and 15.393333
    times 3 is 46.179999, which is not a clean price and never can be. That put
    57.75% of its bars in the "dirty" column on rounding residue alone, called a
    price-only series dividend-adjusted, and set the whole security against its
    other detector. Measured across this database, 4,327 of WMT's 4,954 bars sit
    in that era; the 627 bars after the split are 0.00% dirty.

    The module docstring already knew half of this -- it says a 3:2 split makes
    the arithmetic inconclusive -- but tested integrality, which 3:2 fails and 3:1
    passes. Both are inconclusive for the same reason, and only one was excluded.
    """
    n = round(factor)
    if n <= 0 or abs(factor - n) > 1e-9:
        return False
    for prime in (2, 5):
        while n % prime == 0:
            n //= prime
    return n == 1


# ------------------------------------------------------------------ detector 1


def classify_by_ex_dates(
    bars: Sequence[PriceBar],
    dividends: Sequence[Dividend],
) -> dict[str, object]:
    """Statistical ex-date drop test, by least squares through the origin.

    Returns a verdict dict; `basis` is None when the test abstains.

    **The model is the one in the module docstring, written down.** On an ex-date a
    price-only series falls by about D/P and an adjusted one does not, so over the
    events

        excess_return_i = beta * (D/P)_i + noise

    and the two hypotheses are two values of one slope: price-only is beta = -1,
    total-return is beta = 0. The estimator is `sum(x*y) / sum(x*x)`, which is
    least squares with no intercept -- the maximum-likelihood answer for that
    model, and the reason each event is weighted by its own yield.

    **It used to be an unweighted difference of means, and that was the defect.**
    Averaging the drop over all events and comparing it to the average yield is
    unbiased, but every event contributes the same variance while only the large
    ones carry any signal. A security paying a small regular dividend and an
    occasional large one therefore has its informative events outvoted by its
    uninformative ones.

    COST is the case that found it, and the arithmetic is stark. Its four
    distributions between 1% and 4% of price fall 2.775% against the 2.967%
    price-only prediction -- 0.27 standard errors from price-only and 3.93 from
    total-return, so the informative events reject total-return outright. Its 79
    regular dividends average 0.243% of price against 1.41% daily volatility and
    separate the hypotheses by 1.53 sigma, which is *below this detector's own
    2.0 threshold*: uninformative by its own standard. Pooled unweighted, those 79
    non-results diluted a 4.20-sigma signal to 2.41 sigma and carried the verdict
    to total-return at low confidence, against the other detector, and the
    security was quarantined for two years.

    Validated over every classified security in this database: 23 of 23 verdicts
    are identical, two abstentions become verdicts (EQIX, IWM), and one
    classification changes (COST). The fitted slopes are the reason to believe it
    -- every price-only series lands between -0.83 and -1.45, and every security
    the test abstains on has a standard error too wide to place.

    **The one assumption, stated.** The standard error uses the baseline (non-ex)
    day volatility, which assumes an ex-dividend day is no more volatile than an
    ordinary one for reasons unrelated to the distribution. If ex-dates cluster
    near earnings for some securities -- they can, since both follow a board
    meeting -- the true variance on those days is higher and the significance here
    is overstated. It is inherited from the estimator this replaced, which made the
    same assumption; the correction changes the weighting, not the variance model.
    Relaxing it needs a per-event variance estimate, which over eight to eighty
    events would cost more precision than it bought.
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

    mean_yield = _mean(ex_yields)
    observed_shift = _mean(ex_returns) - baseline_mean

    # Least squares through the origin: beta = sum(x*y) / sum(x*x), where x is the
    # event's own yield and y its excess return. Its standard error is the
    # baseline volatility over sqrt(sum(x*x)) -- so an event contributes precision
    # in proportion to its yield, which is exactly the weighting the unweighted
    # mean was missing.
    sum_xx = math.fsum(y * y for y in ex_yields)
    if sum_xx <= 0.0:
        return {"basis": None, "reason": "no yield to regress on", "events": events}
    beta = math.fsum(
        y * (r - baseline_mean) for y, r in zip(ex_yields, ex_returns, strict=True)
    ) / sum_xx
    se_beta = baseline_sd / math.sqrt(sum_xx)

    # PRICE_RETURN is beta = -1 and TOTAL_RETURN is beta = 0, so the distance
    # between the hypotheses is one unit of slope and the separation is how many
    # standard errors that unit spans. Same quantity the threshold always meant.
    z_price = (beta - (-1.0)) / se_beta
    z_total = (beta - 0.0) / se_beta
    separation = 1.0 / se_beta

    if separation < MIN_SEPARATION_SIGMA:
        return {
            "basis": None,
            "reason": (
                f"hypotheses not separable: the fitted drop {beta:.3f} of the "
                f"distribution carries a standard error of {se_beta:.3f}, so "
                f"price-only and total-return are only {separation:.2f}sigma apart"
            ),
            "events": events,
            "mean_yield": mean_yield,
            "observed_shift": observed_shift,
            "beta": beta,
            "beta_se": se_beta,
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
        "beta": beta,
        "beta_se": se_beta,
        "z_price": z_price,
        "z_total": z_total,
        "separation": separation,
    }


# ------------------------------------------------------------------ detector 2


def _adjustment_is_consistent(
    examined: Sequence[tuple[date, bool]],
    dividends: Sequence[Dividend],
) -> tuple[bool, float]:
    """Could dividend back-adjustment have produced this pattern of dirt?

    **An unclean price proves the series was divided by something non-decimal. It
    does not prove the divisor was a dividend factor.** This detector treated a
    necessary condition as a sufficient one, and the difference is measurable,
    because back-adjustment has a shape.

    Under it, a bar is divided by the cumulative factor of every distribution
    *after* it. That factor is above 1 for any bar preceding a distribution and
    reaches exactly 1 only past the final one. It is also a real number rather
    than a decimal-exact one, so multiplying back only the *split* factor recovers
    a clean four-decimal price with vanishing probability -- not zero, since a
    residual can land inside the 1e-6 tolerance by chance, which is why this is
    measured over a region rather than asserted of a single bar.

    Every dirty security in this database breaks that. In each one the dirt stops
    at a date years before the last distribution, and every bar after it comes
    back clean: AAPL 1,153 clean bars, EQIX 2,634, GOOG 1,574, VST 2,336, WMT
    1,163 -- each preceding dozens more distributions, each therefore requiring a
    divisor materially above 1. A thousand coincidences in a row is not a
    coincidence. What the detector is actually reading is a change
    in the vendor's stored precision partway through the history, six decimals
    before it and two after, which is a fact about a backfill rather than about
    dividends.

    So the total-return verdict is checked against its own mechanism, and
    withdrawn when the region that must be dirty is substantially clean. The
    price-only verdict needs no such check: a series with no division residue
    anywhere is consistent with price-only, and the ex-date detector can confirm
    it independently.

    Returns `(consistent, clean_share_of_region)`. A security with no
    distributions has no region, so nothing is withdrawn -- there is no dividend
    adjustment to be inconsistent with.
    """
    if not dividends:
        return True, 0.0
    last = max(d.ex_date for d in dividends)
    region = [flag for day, flag in examined if day < last]
    if len(region) < MIN_PRECISION_BARS:
        return True, 0.0
    clean_share = sum(1 for dirty in region if not dirty) / len(region)
    return clean_share <= MAX_CLEAN_IN_ADJUSTED_REGION, clean_share


def classify_by_precision(
    bars: Sequence[PriceBar],
    splits: Sequence[Split],
    dividends: Sequence[Dividend] = (),
) -> dict[str, object]:
    """Deterministic decimal-precision fingerprint.

    Only bars whose cumulative split factor is **decimal-exact** are examined: a
    factor the raw price cannot be divided by exactly -- 3:1 as much as 3:2 --
    makes unclean arithmetic expected rather than diagnostic. See
    `_is_decimal_exact`.

    `dividends` are needed only to check a total-return verdict against its own
    mechanism, and default to none so a caller that has none may omit them. See
    `_adjustment_is_consistent`.
    """
    considered = 0
    dirty = 0
    examined: list[tuple[date, bool]] = []

    for bar in bars:
        factor = cumulative_split_factor(splits, bar.day)
        if not _is_decimal_exact(factor):
            continue
        implied_raw = bar.close * round(factor)
        considered += 1
        unclean = not _is_clean_price(implied_raw)
        if unclean:
            dirty += 1
        examined.append((bar.day, unclean))

    if considered < MIN_PRECISION_BARS:
        return {
            "basis": None,
            "reason": f"only {considered} bars with a decimal-exact split factor",
            "considered": considered,
        }

    dirty_fraction = dirty / considered

    if dirty_fraction >= PRECISION_DIRTY_THRESHOLD:
        consistent, clean_share = _adjustment_is_consistent(examined, dividends)
        if not consistent:
            return {
                "basis": None,
                "reason": (
                    f"{dirty_fraction:.1%} of bars are unclean, but {clean_share:.0%} "
                    "of the bars that precede a distribution come back clean, which "
                    "dividend back-adjustment cannot produce -- so the residue is "
                    "not dividend adjustment and this detector cannot say what it is"
                ),
                "considered": considered,
                "dirty_fraction": dirty_fraction,
                "clean_in_adjusted_region": clean_share,
            }
        return {
            "basis": AdjustmentBasis.TOTAL_RETURN,
            "confidence": Confidence.HIGH if dirty_fraction >= 0.5 else Confidence.MODERATE,
            "considered": considered,
            "dirty_fraction": dirty_fraction,
            "clean_in_adjusted_region": clean_share,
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
    prec = classify_by_precision(bars, splits, dividends)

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

"""The one axis both sides of the alignment live on.

This module is the keystone of Phase 5, and the reason the gap between an investor
and a portfolio means anything at all.

The architecture specifies the portfolio score as *"a normalized 1–99 mapping of the
95% six-month probable range"*. That gives the portfolio side a concrete physical
quantity: **how far could this book fall over six months, at the 95% level.** The
temptation on the investor side is to score a questionnaire out of 100 by summing
answer points, note that both numbers now run 1–99, and subtract them.

That would be a coincidence dressed as a measurement. Two scores that happen to
share a numeric range are not comparable; §19 of the brief warns about exactly this.

So the investor side is anchored on **the same physical quantity**. One question asks
directly how large a six-month decline the investor could live with, and that answer
is mapped through *this same curve*. An investor who says "a 25% decline" scores what
a portfolio whose 95% six-month downside is 25% scores. The gap is then a difference
between two readings of one ruler, and `gap = 0` means something specific and true:
the portfolio's probable decline is the decline the investor said they could take.

The curve
---------------------------------------------------------------------------
Fixed, documented anchors — never percentiles of whatever is in the database today.
A score that moves because someone else saved a portfolio is not a score, and §15
forbids it. Each anchor is pinned to a book a reader can picture:

    six-month 95% downside      score     the kind of book that does this
        0%                        1       cash
        5%                       20       short-duration bonds
       14%                       40       a classic 60/40
       22%                       55       a broad equity index
       32%                       68       a growth-tilted equity book
       45%                       80       a single large-cap holding
       65%                       90       a single volatile holding
      100%                       99       three-times leveraged equity

Piecewise-linear between anchors, clamped at both ends. Monotone by construction, so
more downside is always a higher score and the mapping can never invert.

What this is not
---------------------------------------------------------------------------
Not calibrated against a population. There is no dataset of investors here, no
distribution to sit a score inside, and no claim that a 55 is one standard deviation
from anything. It is a **stated transformation of a stated quantity** — which is the
same standard the rest of this engine holds itself to: computed in-house with the
parameters displayed.

Not a probability. The six-month range is a Gaussian reading of one volatility; real
return distributions have fatter tails, which is precisely why the portfolio model
carries a drawdown adjustment on top rather than trusting the range alone.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

#: Bumped when a change alters a score. Stamped on every result so a stored figure
#: can always be traced to the curve that produced it.
SCALE_VERSION = "0.1.0"

#: The scale's ends. 1–99 rather than 0–100, per the architecture: the endpoints are
#: deliberately unreachable so nothing reads as "no risk at all" or "maximum
#: possible risk", neither of which a model like this can establish.
SCORE_MIN = 1
SCORE_MAX = 99

#: Six months of trading sessions, out of a year.
HORIZON_SESSIONS = 126
SESSIONS_PER_YEAR = 252

#: The two-sided 95% normal quantile. A probable *range* has two sides, so this is
#: the right constant for the range and the wrong one for a one-tailed tail measure
#: — see `ONE_TAIL_Z_95`, which exists because conflating the two made the tail
#: adjustment compare a 5th-percentile loss against a 2.5th-percentile benchmark and
#: conclude, wrongly, that a book with excess kurtosis of 10.7 had thin tails.
CONFIDENCE_Z = 1.959963984540054

#: The **one-tailed** 95% normal quantile, for comparing against a 95% VaR or CVaR.
ONE_TAIL_Z_95 = 1.6448536269514722

#: The Gaussian 95% expected shortfall, as a multiple of one standard deviation:
#: `φ(z) / α` with `z = ONE_TAIL_Z_95` and `α = 0.05`. Worth 2.063σ, and worth
#: stating as a constant because a reader should be able to check the tail ratio
#: without deriving the normal density.
GAUSSIAN_CVAR_95_MULTIPLE = 2.0627128052180404

#: `σ_6m = σ_annual × sqrt(126/252)`, then `× z`. Precomputed because it appears in
#: every direction of this module and a reader should be able to check it: 1.386.
HORIZON_FACTOR = CONFIDENCE_Z * math.sqrt(HORIZON_SESSIONS / SESSIONS_PER_YEAR)

#: `(six-month 95% downside as a positive fraction, score)`, ascending.
#:
#: Each anchor names a recognizable book rather than a statistical landmark, which
#: is what the architecture asked for — "anchor points chosen so the numbers are
#: stable and intuitive". The intervals are deliberately uneven: the interesting
#: resolution is between a 60/40 and a concentrated equity book, so the curve is
#: steepest there and flattens once a book is already extreme.
ANCHORS: tuple[tuple[float, float], ...] = (
    (0.00, 1.0),
    (0.05, 20.0),
    (0.14, 40.0),
    (0.22, 55.0),
    (0.32, 68.0),
    (0.45, 80.0),
    (0.65, 90.0),
    (1.00, 99.0),
)


def downside_from_volatility(annual_volatility: float) -> float:
    """The 95% six-month decline implied by an annualized volatility.

    Returned as a **positive fraction** — 0.285 means "could fall 28.5%". Signs are
    a recurring source of inversion bugs in this codebase, so the whole of Phase 5
    speaks of downside as a positive magnitude and never as a negative return.
    """
    if not math.isfinite(annual_volatility) or annual_volatility < 0.0:
        return 0.0
    return annual_volatility * HORIZON_FACTOR


def volatility_from_downside(downside: float) -> float:
    """The inverse: what annualized volatility would produce this decline.

    Used to express an investor's stated loss tolerance in the same units the risk
    engine reports, so the two can be shown side by side without a reader having to
    do the conversion in their head.
    """
    if not math.isfinite(downside) or downside <= 0.0:
        return 0.0
    return downside / HORIZON_FACTOR


def score_for_downside(downside: float) -> int:
    """Map a 95% six-month downside onto 1–99.

    Piecewise-linear between `ANCHORS`, clamped at both ends. An integer, because
    the model cannot support a decimal: reporting 63.4 would imply a resolution the
    anchors do not have.
    """
    if not math.isfinite(downside):
        return SCORE_MIN
    magnitude = abs(downside)

    if magnitude <= ANCHORS[0][0]:
        return SCORE_MIN
    if magnitude >= ANCHORS[-1][0]:
        return SCORE_MAX

    for (low_x, low_y), (high_x, high_y) in zip(ANCHORS, ANCHORS[1:]):
        if magnitude <= high_x:
            span = high_x - low_x
            # `span` is never zero: ANCHORS is strictly ascending in x, asserted by
            # test. Guarded anyway because a future edit to the table that broke
            # that would otherwise divide by zero here rather than failing loudly.
            if span <= 0.0:
                return int(round(low_y))
            fraction = (magnitude - low_x) / span
            return _clamp(int(round(low_y + fraction * (high_y - low_y))))
    return SCORE_MAX


def score_for_volatility(annual_volatility: float) -> int:
    """The composition of the two functions above, which is what callers want."""
    return score_for_downside(downside_from_volatility(annual_volatility))


def downside_for_score(score: float) -> float:
    """The inverse mapping, for describing what a score *means* in plain terms.

    A score is not useful to a reader on its own — "68" says nothing. Being able to
    say "68 means a decline of about 32% over six months at the 95% level" is what
    makes the number legible, so the inverse is a first-class part of the model
    rather than a debugging convenience.
    """
    value = _clamp_float(score)
    if value <= ANCHORS[0][1]:
        return ANCHORS[0][0]
    if value >= ANCHORS[-1][1]:
        return ANCHORS[-1][0]

    for (low_x, low_y), (high_x, high_y) in zip(ANCHORS, ANCHORS[1:]):
        if value <= high_y:
            span = high_y - low_y
            if span <= 0.0:
                return low_x
            fraction = (value - low_y) / span
            return low_x + fraction * (high_x - low_x)
    return ANCHORS[-1][0]


def _clamp(score: int) -> int:
    return max(SCORE_MIN, min(SCORE_MAX, score))


def _clamp_float(score: float) -> float:
    return max(float(SCORE_MIN), min(float(SCORE_MAX), float(score)))


@dataclass(frozen=True, slots=True)
class Band:
    """A named region of the scale, with the range it covers."""

    key: str
    label: str
    low: int
    high: int

    def contains(self, score: int) -> bool:
        return self.low <= score <= self.high


#: Bumped when a boundary moves. Separate from `SCALE_VERSION` because a band
#: rename must not silently reinterpret a stored score.
BAND_VERSION = "0.1.0"

#: Five bands over 1–99. Deliberately not Nitrogen's labels — those are a
#: competitor's product vocabulary — and deliberately plain: a band is a reading
#: aid, not a verdict, and words like "safe" or "dangerous" would make it one.
#:
#: The boundaries sit where the anchors already put natural breaks: 40 is the
#: classic balanced book, 55 a broad equity index, 68 a growth tilt, 80 a single
#: large-cap. So a band change means the book moved past a shape a reader can name.
BANDS: tuple[Band, ...] = (
    Band("low", "low", 1, 24),
    Band("moderate", "moderate", 25, 47),
    Band("elevated", "elevated", 48, 63),
    Band("high", "high", 64, 81),
    Band("very_high", "very high", 82, 99),
)


def band_for(score: int | None) -> Band | None:
    """The band a score falls in, or `None` when there is no score.

    `None` in and `None` out, deliberately: a missing score must not fall into the
    lowest band, which would report an unmeasured portfolio as a safe one.
    """
    if score is None:
        return None
    for band in BANDS:
        if band.contains(int(score)):
            return band
    return BANDS[-1] if score > BANDS[-1].high else BANDS[0]


def describe(score: int | None) -> str:
    """What a score means, in the units it was derived from.

    Deliberately says "about", and deliberately says what the figure is a reading
    *of*. A bare number invites a reader to treat it as a measurement of something
    absolute.
    """
    if score is None:
        return ""
    downside = downside_for_score(score)
    band = band_for(score)
    return (
        f"{score} on a 1–99 scale, which is {band.label if band else 'unbanded'} — "
        f"the kind of book that could fall about {downside * 100:.0f}% over six "
        "months in the worse one-in-twenty case."
    )

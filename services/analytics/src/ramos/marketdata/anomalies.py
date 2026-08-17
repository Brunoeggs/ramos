"""Detection and repair of provably bad price bars.

Discovered while verifying Phase 0 against live data: UW's NVDA history contains
artifacts that silently destroy analytics.

    2006-12-29  close=6.1683     <- ~10x too high; the split-adjusted price was ~0.60
    2007-01-03  close=0.5999     <- so the second bar "falls" 90%

    2014-09-01  +892%            <- a spike and its immediate reversal:
    2014-09-02  -90%                one bar roughly 10x too high

Consequences if left alone:
  * The bogus leading bar multiplies NVDA's whole cumulative return by ~0.097,
    turning a real ~36% CAGR into 20.7%.
  * The spike pair nearly cancels in cumulative return but utterly dominates
    volatility, VaR and drawdown, because two +/-90% days swamp 4,900 normal ones.

The general principle stays "flag, never silently smooth" — quietly erasing a real
crash would be worse than reporting it. So repair is limited to patterns that are
*provably* impossible as prices rather than merely large:

  1. SPIKE-REVERSAL: a large move immediately undone, where the price two bars later
     is back near where it started. Real prices do not round-trip 90% in two days.
  2. LEADING OUTLIER: the first bar disagrees with the robust level of the bars that
     follow, while those bars are internally consistent.

Genuine large moves - NVDA -31% (Jul 2008), +30% (Nov 2016), +24% (May 2023) - are
left untouched, because nothing reverses them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from statistics import median

from .types import PriceBar

#: A move must exceed this to be a repair candidate at all.
SPIKE_THRESHOLD = 0.50
#: How close the round-trip must return to the starting level to prove the spike false.
REVERSAL_TOLERANCE = 0.20
#: Deviation from the following bars' median that condemns a leading bar.
LEADING_OUTLIER_RATIO = 0.40
#: Bars used to establish the robust opening level.
LEADING_WINDOW = 15


@dataclass(frozen=True, slots=True)
class BarAnomaly:
    index: int
    day: date
    close: float
    kind: str
    detail: str


def find_spike_reversals(
    bars: Sequence[PriceBar],
    spike: float = SPIKE_THRESHOLD,
    tolerance: float = REVERSAL_TOLERANCE,
) -> list[BarAnomaly]:
    """Find single bars whose value is contradicted by an immediate reversal.

    Requires the move in and the move out to be large, opposite in sign, and to leave
    the price near its pre-spike level. All three conditions together make a genuine
    price move implausible.
    """
    out: list[BarAnomaly] = []
    for i in range(1, len(bars) - 1):
        prev_c, cur_c, next_c = bars[i - 1].close, bars[i].close, bars[i + 1].close
        if prev_c <= 0 or cur_c <= 0 or next_c <= 0:
            continue

        r_in = cur_c / prev_c - 1.0
        r_out = next_c / cur_c - 1.0
        if abs(r_in) < spike or abs(r_out) < spike:
            continue
        if (r_in > 0) == (r_out > 0):
            continue  # same direction: a real trend, not a spike

        round_trip = abs(next_c / prev_c - 1.0)
        if round_trip <= tolerance:
            out.append(
                BarAnomaly(
                    index=i,
                    day=bars[i].day,
                    close=cur_c,
                    kind="spike_reversal",
                    detail=(
                        f"{r_in:+.1%} then {r_out:+.1%}; round-trip {round_trip:+.1%} "
                        f"vs {prev_c:.4f}"
                    ),
                )
            )
    return out


def find_leading_outlier(
    bars: Sequence[PriceBar],
    ratio: float = LEADING_OUTLIER_RATIO,
    window: int = LEADING_WINDOW,
) -> list[BarAnomaly]:
    """Condemn the first bar when it disagrees with the level that follows.

    A spike-reversal cannot catch this: there is no preceding bar to reverse against.
    We compare the first close with the median of the next `window` closes and require
    those to be internally tight, so a genuinely volatile opening is not mistaken for
    a bad print.
    """
    if len(bars) < window + 2:
        return []

    following = [b.close for b in bars[1 : window + 1]]
    level = median(following)
    if level <= 0:
        return []

    first = bars[0].close
    deviation = abs(first / level - 1.0)
    if deviation <= ratio:
        return []

    # Only blame the first bar if the following window is itself coherent.
    spread = (max(following) - min(following)) / level
    if spread > ratio:
        return []

    return [
        BarAnomaly(
            index=0,
            day=bars[0].day,
            close=first,
            kind="leading_outlier",
            detail=(
                f"first close {first:.4f} deviates {deviation:.1%} from the "
                f"following {window}-bar median {level:.4f} (spread {spread:.1%})"
            ),
        )
    ]


def find_bad_bars(bars: Sequence[PriceBar]) -> list[BarAnomaly]:
    """All provably bad bars, ordered by index."""
    found = find_leading_outlier(bars) + find_spike_reversals(bars)
    return sorted(found, key=lambda a: a.index)


def repair_bars(bars: Sequence[PriceBar]) -> tuple[list[PriceBar], list[BarAnomaly]]:
    """Remove provably bad bars.

    Dropping rather than interpolating is deliberate: a removed bar leaves a one-day
    gap in the calendar, which alignment already handles, whereas an interpolated bar
    invents a price that never traded and understates realized volatility.
    """
    anomalies = find_bad_bars(bars)
    if not anomalies:
        return list(bars), []
    bad = {a.index for a in anomalies}
    return [bar for i, bar in enumerate(bars) if i not in bad], anomalies

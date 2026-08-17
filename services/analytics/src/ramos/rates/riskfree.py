"""Risk-free rate.

Sharpe, Sortino, Treynor and Jensen's alpha all need a risk-free rate. UW's
`/api/economy/treasury-yield` provides it (Advanced+ tier, verified working) but only
at MONTHLY granularity, whereas our returns are daily.

The convention — hold each month's observation constant across that month's trading
days — is a decision, not an accident, so it is named, recorded in the result
fingerprint, and documented here. The alternative (linear interpolation between
month-points) implies intra-month rate drift the data does not contain.

Rates arrive as annualized percentages (3.87 meaning 3.87%). Converting to a daily
figure uses geometric de-annualization, which compounds back to the quoted annual rate
exactly; the naive r/252 does not.
"""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from datetime import date

from ramos.marketdata.normalize import parse_day, parse_float


def parse_rate_series(payload: dict) -> list[tuple[date, float]]:
    """Parse `/api/economy/{indicator}` into ascending (date, annual_rate_fraction).

    The vendor returns percentages; we store fractions (3.87 -> 0.0387).
    """
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []

    out: list[tuple[date, float]] = []
    for row in rows:
        value = parse_float(row.get("value"))
        raw_date = row.get("date")
        if value is None or not raw_date:
            continue
        try:
            day = parse_day(raw_date)
        except ValueError:
            continue
        out.append((day, value / 100.0))
    return sorted(out, key=lambda kv: kv[0])


def annual_to_daily(annual_rate: float, trading_days_per_year: int = 252) -> float:
    """Geometric de-annualization: (1+r)^(1/252) - 1."""
    return (1.0 + annual_rate) ** (1.0 / trading_days_per_year) - 1.0


class RiskFreeCurve:
    """Step-function risk-free rate over time.

    Each monthly observation applies from its own date until the next observation.
    Dates before the first observation use the first value, and are flagged by
    `covers()` so the caller can disclose extrapolation rather than hide it.
    """

    def __init__(self, observations: Sequence[tuple[date, float]], tenor: str = "3month") -> None:
        self._obs = sorted(observations, key=lambda kv: kv[0])
        self._dates = [d for d, _ in self._obs]
        self._rates = [r for _, r in self._obs]
        self.tenor = tenor

    def __len__(self) -> int:
        return len(self._obs)

    @property
    def start(self) -> date | None:
        return self._dates[0] if self._dates else None

    @property
    def end(self) -> date | None:
        return self._dates[-1] if self._dates else None

    def covers(self, day: date) -> bool:
        """False when `day` falls outside the observed range (value is extrapolated)."""
        if not self._dates:
            return False
        return self._dates[0] <= day <= self._dates[-1]

    def annual_rate(self, day: date) -> float:
        """Annualized risk-free rate in effect on `day`."""
        if not self._obs:
            return 0.0
        i = bisect.bisect_right(self._dates, day) - 1
        if i < 0:
            return self._rates[0]
        return self._rates[i]

    def daily_rate(self, day: date, trading_days_per_year: int = 252) -> float:
        return annual_to_daily(self.annual_rate(day), trading_days_per_year)

    def daily_series(
        self, days: Sequence[date], trading_days_per_year: int = 252
    ) -> list[float]:
        """Per-day risk-free returns aligned to `days`."""
        return [self.daily_rate(d, trading_days_per_year) for d in days]

    def mean_annual_rate(self, days: Sequence[date]) -> float:
        """Average annualized rate across `days`. Used for reporting, not for excess
        returns — those are computed per-day so changing rate regimes are respected."""
        if not days:
            return 0.0
        return sum(self.annual_rate(d) for d in days) / len(days)

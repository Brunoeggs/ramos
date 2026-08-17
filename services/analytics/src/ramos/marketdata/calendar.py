"""Calendar alignment and the common history window.

Any multi-asset calculation — correlation, covariance, portfolio return, comparison —
requires every series on one calendar. Two rules matter:

  * The window floor is the LATEST start across constituents. A portfolio holding a
    2021 IPO cannot be analyzed over 10 years, and quietly truncating one series while
    another runs long produces a comparison of different eras.
  * Which holding constrains the window must be reportable, because that is the fact
    the user needs in order to change it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from .types import ReturnSeries


@dataclass(frozen=True, slots=True)
class AlignmentResult:
    """Aligned return matrix plus the provenance of the window."""

    days: tuple[date, ...]
    #: ticker -> returns aligned to `days`
    columns: dict[str, tuple[float, ...]]
    start: date | None
    end: date | None
    #: Ticker(s) whose history starts latest, i.e. the binding constraint. A tie is
    #: reported in full rather than resolved arbitrarily: telling the user "SPY limits
    #: your window" when six holdings share that start would be misleading.
    constraining_tickers: tuple[str, ...]
    #: Tickers dropped for having no overlap at all.
    dropped: tuple[str, ...]
    #: Per-ticker (start, end) before alignment, for the data-quality surface.
    coverage: dict[str, tuple[date, date]]

    @property
    def observations(self) -> int:
        return len(self.days)

    @property
    def constraining_ticker(self) -> str | None:
        """The single binding holding, or None when several tie."""
        return self.constraining_tickers[0] if len(self.constraining_tickers) == 1 else None

    def years(self, trading_days_per_year: int = 252) -> float:
        return self.observations / trading_days_per_year


def align_series(
    series: Sequence[ReturnSeries] | Mapping[str, ReturnSeries],
    *,
    start: date | None = None,
    end: date | None = None,
    require_full_overlap: bool = True,
) -> AlignmentResult:
    """Align return series onto a shared calendar.

    With `require_full_overlap` (the default) only dates present in every series are
    kept — the honest choice, since pairwise-complete data produces a covariance matrix
    whose entries are computed over different periods and which may not be positive
    semi-definite.
    """
    items: list[ReturnSeries] = (
        list(series.values()) if isinstance(series, Mapping) else list(series)
    )
    items = [s for s in items if len(s) > 0]
    if not items:
        return AlignmentResult((), {}, None, None, (), (), {})

    coverage = {s.ticker: (s.days[0], s.days[-1]) for s in items}

    index_maps = {s.ticker: {d: i for i, d in enumerate(s.days)} for s in items}

    if require_full_overlap:
        common: set[date] = set(items[0].days)
        for s in items[1:]:
            common &= set(s.days)
        dropped: tuple[str, ...] = ()
    else:
        common = set()
        for s in items:
            common |= set(s.days)
        dropped = ()

    if start is not None:
        common = {d for d in common if d >= start}
    if end is not None:
        common = {d for d in common if d <= end}

    days = tuple(sorted(common))
    if not days:
        return AlignmentResult(
            (), {}, None, None, (), tuple(s.ticker for s in items), coverage
        )

    columns: dict[str, tuple[float, ...]] = {}
    unusable: list[str] = []
    for s in items:
        idx = index_maps[s.ticker]
        try:
            columns[s.ticker] = tuple(s.returns[idx[d]] for d in days)
        except KeyError:
            unusable.append(s.ticker)

    if len(coverage) > 1:
        latest = max(start for start, _ in coverage.values())
        constraining = tuple(
            sorted(t for t, (s, _) in coverage.items() if s == latest)
        )
    else:
        constraining = ()

    return AlignmentResult(
        days=days,
        columns=columns,
        start=days[0],
        end=days[-1],
        constraining_tickers=constraining,
        dropped=tuple(unusable) + dropped,
        coverage=coverage,
    )


def window_floor(coverage: Mapping[str, tuple[date, date]]) -> date | None:
    """Earliest date at which every security has data."""
    if not coverage:
        return None
    return max(start for start, _ in coverage.values())

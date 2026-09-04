"""The timeframes a performance chart offers, and whether the data supports them.

Pure. Dates in, dates out, no I/O.

**Anchored on the data's last session, never on today.** A feed that is three days
behind would otherwise make "3M" ask for a window ending in the future, and the
answer would come back a few sessions short with nothing saying why. The anchor is
passed in by the caller, which is the only place that knows how far the stored
series actually reach.

**A window the data cannot cover is disclosed, not silently shortened.** That is
§13 of the brief and it is the whole reason `available()` exists: a model with two
years of shared history asked for 5Y must be told, because the alternative is a
chart labelled "5Y" showing two years, which is a wrong answer rather than a
partial one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

#: How far before the anchor a timeframe reaches, and how it is expressed.
#:
#: `months`, `years` and `ytd` rather than a day count, because a reader asking
#: for "1Y" means the same calendar date a year earlier, not 365 days -- and over
#: three or five years the difference from leap days is several sessions.
@dataclass(frozen=True, slots=True)
class Timeframe:
    key: str
    label: str
    #: Calendar months back from the anchor. `0` for `ytd` and `max`.
    months: int = 0
    #: `True` for year-to-date, which is not a fixed span.
    ytd: bool = False
    #: `True` for the whole shared history, which has no requested start at all.
    unbounded: bool = False

    def start(self, anchor: date) -> date | None:
        """The first day this timeframe asks for, or `None` for the whole history."""
        if self.unbounded:
            return None
        if self.ytd:
            return date(anchor.year, 1, 1)
        return _months_before(anchor, self.months)


#: The offered set, shortest first. `MAX` last because it is the fallback and the
#: default, and a reader scanning left to right meets the narrow windows first.
TIMEFRAMES: tuple[Timeframe, ...] = (
    Timeframe("3m", "3M", months=3),
    Timeframe("6m", "6M", months=6),
    Timeframe("ytd", "YTD", ytd=True),
    Timeframe("1y", "1Y", months=12),
    Timeframe("3y", "3Y", months=36),
    Timeframe("5y", "5Y", months=60),
    Timeframe("max", "MAX", unbounded=True),
)

DEFAULT = "max"


def _months_before(anchor: date, months: int) -> date:
    """`anchor` less `months` calendar months, clamped to a real day.

    31 January less one month is 31 December of the previous year going forward
    and has no counterpart going back to February, so the day is clamped to the
    target month's last. Without the clamp this raises on roughly one anchor date
    in twelve, and it would raise inside a screen render.
    """
    total = anchor.year * 12 + (anchor.month - 1) - months
    year, month = divmod(total, 12)
    month += 1
    day = min(anchor.day, _days_in(year, month))
    return date(year, month, day)


def _days_in(year: int, month: int) -> int:
    """Days in one month. December is the special case only because the next
    month is in the next year."""
    first = date(year, month, 1)
    following = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return (following - first).days


def timeframe(key: str) -> Timeframe:
    """One timeframe by key, falling back to the default.

    A fallback rather than a raise: the key arrives from a hand-editable query
    string, it cannot widen what a caller may see, and every other selector on
    these screens resolves the same way.
    """
    for item in TIMEFRAMES:
        if item.key == key:
            return item
    return next(t for t in TIMEFRAMES if t.key == DEFAULT)


@dataclass(frozen=True, slots=True)
class Offer:
    """One timeframe as a screen should present it."""

    key: str
    label: str
    #: `False` when the shared history begins after this window would start.
    available: bool
    #: A sentence for a disabled one. Empty when available.
    why: str = ""
    requested_start: date | None = None


def offers(*, anchor: date | None, earliest: date | None) -> tuple[Offer, ...]:
    """Every timeframe, and whether the stored history reaches back far enough.

    `earliest` is the first day every subject in the comparison shares. A
    timeframe asking for anything before it is offered as unavailable with the
    reason, rather than being hidden -- a reader who cannot find `5Y` cannot tell
    whether the product lacks it or their model does.

    With no anchor or no earliest day, everything but `MAX` is unavailable: there
    is no history to measure a window against, and offering `1Y` in that state
    would produce an empty chart.
    """
    out: list[Offer] = []
    for item in TIMEFRAMES:
        if item.unbounded:
            out.append(Offer(item.key, item.label, True))
            continue
        if anchor is None or earliest is None:
            out.append(
                Offer(
                    item.key,
                    item.label,
                    False,
                    "There is no shared history to measure a window against.",
                )
            )
            continue
        wanted = item.start(anchor)
        if wanted is not None and wanted < earliest:
            out.append(
                Offer(
                    item.key,
                    item.label,
                    False,
                    f"Shared history begins {earliest.isoformat()}, after this "
                    f"window would start ({wanted.isoformat()}).",
                    wanted,
                )
            )
            continue
        out.append(Offer(item.key, item.label, True, "", wanted))
    return tuple(out)


def shortened(
    *, requested: date | None, effective: date | None, tolerance_days: int = 7
) -> bool:
    """Did the window that was measured begin later than the one asked for?

    `tolerance_days` absorbs the ordinary case rather than reporting it: a
    timeframe asking for a Saturday gets the following Monday, and a window
    starting two sessions late over three years is not a shortening anybody needs
    told about. A week is wide enough to cover a holiday-adjacent weekend and
    narrow enough that a genuinely truncated window still reports.
    """
    if requested is None or effective is None:
        return False
    return (effective - requested).days > tolerance_days

"""How long a fall took to come back, and when that question has no answer.

"How long would this portfolio take to recover?" is the question the stress cards
exist to answer, and it is answerable for exactly one of Phase 6's three kinds of
scenario.

* A **historical replay** contains a measured wealth path. The trough and the
  first session back at the prior peak are both in it, so the answer is a
  subtraction over dates that are already there. Where the window ends before the
  level is regained, the honest answer is *not recovered within this window* —
  never an extrapolation, because the path stops and nothing in this system
  models what came next.
* An **immediate shock** is instantaneous. It has no path at all, so it contains
  no recovery, and inventing one would be inventing a return series. Phase 6
  makes this structural: `ImmediateShock` has no `path` field to read.
* A **risk stress** changes covariance, never return. It has no loss, so it has
  nothing to recover from.

So this module has four answers and one of them is a refusal. The refusal is a
value, not a `None`, because a card that silently omits the recovery line reads
as "recovery was quick" to anybody scanning.

No arithmetic here touches a price. Everything is date subtraction and counting
over `path_days`, which Phase 6 already produced.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Any, Mapping, Sequence

#: Mean length of a Gregorian month in days. Used only to phrase a measured span
#: in months for a reader; the stored figures stay in sessions and days.
DAYS_PER_MONTH = 30.436875


class RecoveryKind(str, Enum):
    """Which of the four answers this is."""

    #: The level was regained inside the window. Sessions and days are real.
    RECOVERED = "recovered"
    #: The window ended still below the peak. No extrapolation is offered.
    NOT_RECOVERED = "not_recovered"
    #: This kind of scenario cannot contain a recovery path.
    NOT_MODELED = "not_modeled"
    #: A replay that produced no path for this book, usually short history.
    NOT_MEASURABLE = "not_measurable"


@dataclass(frozen=True, slots=True)
class Recovery:
    """What a replay says about coming back, including when it says nothing."""

    kind: RecoveryKind
    #: The deepest point, as an ISO day. Absent when there is no path.
    trough_day: str = ""
    #: The first session back at or above the pre-fall peak.
    recovered_on: str = ""
    #: Trading sessions from the trough to that day, counted in `path_days`.
    sessions: int | None = None
    #: Calendar days over the same span.
    calendar_days: int | None = None
    #: The same span in months, for phrasing. Derived, and marked "about".
    months: float | None = None
    #: The fall being recovered from, as a negative fraction.
    depth: float | None = None
    #: The last day the path covers, when it ended still underwater.
    window_end: str = ""
    note: str = ""

    @property
    def answered(self) -> bool:
        return self.kind is RecoveryKind.RECOVERED


def _day(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _iso(value: Any) -> str:
    parsed = _day(value)
    return parsed.isoformat() if parsed is not None else ""


def not_modeled(kind: str) -> Recovery:
    """The refusal, worded for the scenario kind that earned it.

    Called for `immediate_shock` and `risk_stress`. The wording says which
    property of the scenario makes recovery unanswerable, so a reader is not left
    to guess that the feature is merely unfinished.
    """
    if kind == "risk_stress":
        why = (
            "A risk stress raises volatility and correlation. It states that this "
            "book could move more, and nothing about direction, so there is no "
            "loss here to recover from."
        )
    else:
        why = (
            "An immediate shock is instantaneous: it has a size and no duration. "
            "A one-off move contains no future return path, so no recovery time "
            "can be read from it and none is modelled."
        )
    return Recovery(kind=RecoveryKind.NOT_MODELED, note=why)


def from_replay(payload: Mapping[str, Any]) -> Recovery:
    """Derive recovery from one `HistoricalReplay` payload.

    Reads only `trough_day`, `recovered_on`, `path_days`, `max_drawdown` and
    `effective_end` — all already measured by Phase 6. Nothing is recomputed from
    prices, so this cannot disagree with the wealth path the card draws.
    """
    if payload.get("kind") != "historical_replay":
        return not_modeled(str(payload.get("kind") or ""))

    days: Sequence[Any] = payload.get("path_days") or ()
    depth = payload.get("max_drawdown")
    depth = float(depth) if isinstance(depth, (int, float)) else None
    trough = _day(payload.get("trough_day"))

    if not days or trough is None:
        return Recovery(
            kind=RecoveryKind.NOT_MEASURABLE,
            depth=depth,
            note=(
                "This window is not measurable for this book. At least one "
                "holding has no stored history over these dates, and a missing "
                "security is uncovered rather than flat."
            ),
        )

    recovered = _day(payload.get("recovered_on"))
    window_end = _iso(payload.get("effective_end")) or _iso(days[-1])

    if recovered is None:
        return Recovery(
            kind=RecoveryKind.NOT_RECOVERED,
            trough_day=trough.isoformat(),
            depth=depth,
            window_end=window_end,
            note=(
                "Still below the earlier peak on the last day of this window. "
                "How much longer it took is outside the window and is not "
                "estimated here."
            ),
        )

    parsed = [d for d in (_day(x) for x in days) if d is not None]
    sessions = sum(1 for d in parsed if trough < d <= recovered)
    calendar = (recovered - trough).days
    return Recovery(
        kind=RecoveryKind.RECOVERED,
        trough_day=trough.isoformat(),
        recovered_on=recovered.isoformat(),
        sessions=sessions,
        calendar_days=calendar,
        months=(calendar / DAYS_PER_MONTH) if calendar > 0 else 0.0,
        depth=depth,
        window_end=window_end,
        note=(
            "Measured from the replayed wealth path: the first session on which "
            "this book closed back at or above its pre-fall level."
        ),
    )


__all__ = ["DAYS_PER_MONTH", "Recovery", "RecoveryKind", "from_replay", "not_modeled"]

"""The one statement this application makes about WHEN a figure was measured.

A number on a screen is not a measurement until a reader can say what period it
covers. This module is where that period lives, and it is deliberately a
top-level module beside `config.py` rather than a member of any engine: every
engine, the pipeline and `api/` all need the same vocabulary, and
`ramos/__init__` imports only `ramos.config`, so importing this closes no cycle
anywhere.

**Why a type rather than a convention.** The window was already computed
correctly in four places before this existed -- `analytics.engine.Window`,
`AnalyticsConventions`, `RiskConventions` and `ComparisonConventions` each carry
a start, an end and an observation count. What they did not share was a
*spelling*, so a screen quoting one could not be checked against a screen quoting
another, and two of them (`window_start` against `effective_start`) meant subtly
different things under names that did not say so. One type, four adapters.

**The four kinds are not decoration.** They are the distinction the screens kept
getting wrong:

  - `WINDOW`          measured over a requested span -- a volatility, a beta
  - `SINCE_INCEPTION` measured over the whole shared history, nothing requested
  - `POINT_IN_TIME`   a state, not a measurement -- today's weights, a price
  - `SCENARIO`        a named historical event with dates of its own

Attaching a date range to a current portfolio weight says it was "measured over
1Y", which is false: a weight is what the book *is*, not what it *did*. So
`POINT_IN_TIME` has nowhere to put a span, and `__post_init__` refuses one --
the same structural refusal `cockpit.Reading` uses to stop a figure that cannot
name its source.

**Requested is not effective, and the difference is the whole point.** A reader
asking for 5Y over a book whose shared history begins eighteen months ago must
not be shown "5Y" over eighteen months of data. `requested_*` records what was
asked for, `start`/`end` record what was actually measured, and `shortened` is
the derived disagreement.

**`constraining` is evidence, never a guess.** `marketdata.calendar.align_series`
already computes which securities' own histories set the window floor, and that
is the only thing this module will ever say about *why* a window is short. Where
the engine does not know, nothing is claimed -- there is no inference here from
listing dates, no "probably EGGQ", and no sentence at all when the set is empty.

Nothing here formats. `deliverables.format.window_phrase` builds the sentence and
`api.design.provenance` builds the markup, for the reason `format.py`'s own
docstring gives: a figure on a screen and the same figure on a report must not be
rendered by two different pieces of code.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import Enum
from typing import Any

__all__ = [
    "SHORTENING_TOLERANCE_DAYS",
    "Basis",
    "NotATimeBasis",
    "TimeBasis",
    "from_analytics_window",
    "from_comparison_window",
    "from_payload",
    "from_risk_state",
]


#: How much later than the requested day a window may begin before it is
#: reported as shortened.
#:
#: Seven days, and the number is `comparison.timeframes.shortened`'s own -- it is
#: repeated here rather than imported because `comparison` imports `analytics`
#: and this module must stay importable from everywhere. A timeframe asking for a
#: Saturday gets the following Monday, and a holiday-adjacent weekend can cost
#: three sessions; reporting that as a truncated window would teach a reader to
#: ignore the disclosure that matters.
SHORTENING_TOLERANCE_DAYS = 7


class Basis(str, Enum):
    """What kind of claim about time a figure is making."""

    #: Measured over a span somebody asked for.
    WINDOW = "window"
    #: Measured over the whole shared history. Nothing was requested.
    SINCE_INCEPTION = "since_inception"
    #: A state as at one day. Not a measurement over anything.
    POINT_IN_TIME = "point_in_time"
    #: A named historical event, with dates the registry owns.
    SCENARIO = "scenario"


#: The kinds that cover a span of sessions. `POINT_IN_TIME` is the one that does
#: not, which is the distinction the whole module exists to keep.
_SPANS = (Basis.WINDOW, Basis.SINCE_INCEPTION, Basis.SCENARIO)


class NotATimeBasis(ValueError):
    """Raised rather than accepting a claim about time that cannot be true."""


def _day(value: Any) -> date | None:
    """A date from whatever a payload happens to be carrying.

    Payloads cross `as_dict()` boundaries as ISO strings and come back as
    strings; engines hold real `date`s. Accepting both here is what lets one
    adapter serve a live result and a stored payload without the caller
    remembering which it has.
    """
    if value is None or value == "":
        return None
    # `datetime` subclasses `date`, so an unnormalised one would pass the
    # isinstance check and then raise a bare TypeError the moment it was
    # compared with a real date -- inside `__post_init__`, which is inside a
    # render. Narrowed here so the type only ever holds calendar days.
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _count(value: Any) -> int:
    """An observation count, refusing a bool and anything unreadable.

    `isinstance(True, int)` is the oldest silent accept in Python and would make
    a window of `True` sessions. Anything that is not a whole number reads as
    nothing known rather than as a guess.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return 0
    return int(number) if number >= 0 else 0


@dataclass(frozen=True, slots=True)
class TimeBasis:
    """When a figure was measured, and what was asked for.

    Build with the classmethods; the bare constructor is validated too, because
    `cockpit.Reading` learned the hard way that refusals living only in the
    factory functions are a claim about two functions rather than about the type.
    """

    kind: Basis

    # -- spans (WINDOW, SINCE_INCEPTION, SCENARIO)
    #: The first and last session actually measured. Effective, never requested.
    start: date | None = None
    end: date | None = None
    #: Sessions in the measured span. Zero is legitimate only for a SCENARIO that
    #: was refused before it measured anything.
    observations: int = 0

    # -- what was asked for (WINDOW only)
    #: The selector's key, e.g. `1y`. Machine-facing.
    requested_key: str = ""
    #: The selector's own word, e.g. `1Y`. What the reader clicked.
    requested_label: str = ""
    #: The day the selector asked for. `None` when nothing narrower than the
    #: whole history was requested.
    requested_start: date | None = None
    #: True when the requested window could not be measured and the whole shared
    #: history was measured instead. Distinct from `shortened`, which is a window
    #: that was narrowed; this one is a window that was abandoned.
    fell_back: bool = False

    #: Securities whose own stored history sets the floor, from
    #: `marketdata.calendar.align_series`. Evidence for why the span is what it
    #: is. Empty means the engine does not know, and nothing is then claimed.
    constraining: tuple[str, ...] = ()

    # -- POINT_IN_TIME
    as_of: date | None = None

    # -- SCENARIO
    #: The event's name, from the registry. A scenario without one is refused.
    label: str = ""

    #: Which engine produced the figure, in words a reader can check.
    source: str = ""

    def __post_init__(self) -> None:
        kind = self.kind
        if not isinstance(kind, Basis):
            raise NotATimeBasis(f"{kind!r} is not a Basis")

        if isinstance(self.observations, bool) or not isinstance(
            self.observations, int
        ):
            raise NotATimeBasis("observations must be a whole number of sessions")
        if self.observations < 0:
            raise NotATimeBasis("a window cannot have fewer than no sessions")

        if kind in _SPANS:
            if self.start is None or self.end is None:
                raise NotATimeBasis(
                    f"{kind.value}: a measured span needs both a start and an end"
                )
            if self.end < self.start:
                raise NotATimeBasis(f"{kind.value}: {self.end} is before {self.start}")
            if self.as_of is not None:
                raise NotATimeBasis(
                    f"{kind.value}: a span's as-of is its end, not a second date"
                )
            if kind is not Basis.SCENARIO and self.observations <= 0:
                raise NotATimeBasis(
                    f"{kind.value}: a measured window needs at least one session"
                )
        else:
            # POINT_IN_TIME. The refusal that matters: a state has no span, and
            # letting one carry a date range is exactly how a current weight
            # comes to be labelled "over 1Y".
            if self.as_of is None:
                raise NotATimeBasis("point_in_time: needs the day it is true of")
            for name in ("start", "end", "requested_start"):
                if getattr(self, name) is not None:
                    raise NotATimeBasis(
                        "point_in_time: a state is not measured over a span, so "
                        f"it cannot carry {name}. A current weight is what the "
                        "book IS, not what it DID."
                    )
            if self.observations:
                raise NotATimeBasis("point_in_time: a state has no observation count")
            if self.constraining:
                raise NotATimeBasis("point_in_time: nothing constrains a state's date")

        if kind is Basis.SCENARIO and not self.label:
            raise NotATimeBasis("scenario: a named event must carry its name")

        if kind is Basis.SINCE_INCEPTION and self.requested_start is not None:
            raise NotATimeBasis(
                "since_inception: nothing was requested, so there is no "
                "requested start to disagree with"
            )

        if self.fell_back and kind not in (Basis.WINDOW, Basis.SINCE_INCEPTION):
            raise NotATimeBasis(f"{kind.value}: only a selected window can fall back")

    # ------------------------------------------------------------ derived

    @property
    def is_span(self) -> bool:
        return self.kind in _SPANS

    @property
    def shortened(self) -> bool:
        """Did the measured window begin materially later than the one asked for?

        The disclosure the PM asked for by name: a 5Y tab over eighteen months of
        data must not read as five years.
        """
        if self.requested_start is None or self.start is None:
            return False
        return (self.start - self.requested_start).days > SHORTENING_TOLERANCE_DAYS

    @property
    def limiter(self) -> str | None:
        """The one security that sets the floor, when exactly one does.

        `None` for none and `None` for several, on purpose: "history begins here
        because EGGQ does" is checkable, and naming one of four would be a guess
        wearing a fact's clothes. `constraining` carries the whole set for a
        caller that wants to list them.
        """
        return self.constraining[0] if len(self.constraining) == 1 else None

    def same_span_as(self, other: "TimeBasis") -> bool:
        """Were these two figures measured over the identical sessions?

        Exists for the Risk and Reward scatter, where comparing an X measured
        over one window against a Y measured over another is the defect the
        rebuild exists to fix. Compares the measured span only -- what was
        *requested* is a different question, and two figures may legitimately
        have been asked for differently and answered identically.
        """
        # Two states are NOT "the same span": neither has one. Without this
        # guard the comparison returned True for any two point-in-time bases,
        # because all three fields are absent on both -- so a check that two
        # figures shared a window passed vacuously for two figures that were
        # never measured over one.
        if not (self.is_span and other.is_span):
            return False
        return (
            self.start == other.start
            and self.end == other.end
            and self.observations == other.observations
        )

    def with_source(self, source: str) -> "TimeBasis":
        return replace(self, source=source)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "observations": self.observations,
            "requested_key": self.requested_key,
            "requested_label": self.requested_label,
            "requested_start": (
                self.requested_start.isoformat() if self.requested_start else None
            ),
            "fell_back": self.fell_back,
            "shortened": self.shortened,
            "constraining": list(self.constraining),
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "label": self.label,
            "source": self.source,
        }

    # -------------------------------------------------------- constructors

    @classmethod
    def window(
        cls,
        *,
        start: Any,
        end: Any,
        observations: Any,
        requested_key: str = "",
        requested_label: str = "",
        requested_start: Any = None,
        constraining: tuple[str, ...] = (),
        fell_back: bool = False,
        source: str = "",
    ) -> "TimeBasis":
        """A figure measured over a span somebody selected."""
        return cls(
            kind=Basis.WINDOW,
            start=_day(start),
            end=_day(end),
            observations=_count(observations),
            requested_key=requested_key,
            requested_label=requested_label,
            requested_start=_day(requested_start),
            constraining=tuple(constraining),
            fell_back=bool(fell_back),
            source=source,
        )

    @classmethod
    def since_inception(
        cls,
        *,
        start: Any,
        end: Any,
        observations: Any,
        constraining: tuple[str, ...] = (),
        requested_label: str = "",
        requested_key: str = "",
        source: str = "",
    ) -> "TimeBasis":
        """The whole shared history. Nothing narrower was asked for."""
        return cls(
            kind=Basis.SINCE_INCEPTION,
            start=_day(start),
            end=_day(end),
            observations=_count(observations),
            constraining=tuple(constraining),
            requested_label=requested_label,
            requested_key=requested_key,
            source=source,
        )

    @classmethod
    def point_in_time(cls, as_of: Any, *, source: str = "") -> "TimeBasis":
        """A state as at one day: a weight, a price, a holdings count."""
        day = _day(as_of)
        if day is None:
            raise NotATimeBasis("point_in_time: needs a readable date")
        return cls(kind=Basis.POINT_IN_TIME, as_of=day, source=source)

    @classmethod
    def scenario(
        cls,
        *,
        label: str,
        start: Any,
        end: Any,
        key: str = "",
        observations: Any = 0,
        source: str = "",
    ) -> "TimeBasis":
        """A named historical event. The dates belong to the registry."""
        return cls(
            kind=Basis.SCENARIO,
            label=label,
            start=_day(start),
            end=_day(end),
            observations=_count(observations),
            requested_key=key,
            source=source,
        )


def from_payload(block: "Mapping[str, Any] | None") -> "TimeBasis | None":
    """Rebuild a basis from its own `as_dict()`.

    The symmetric half of serialization, so a payload that crosses a pipeline
    boundary and comes back as JSON can still be rendered by the one renderer.
    Without it a screen reading a stored payload would have to re-derive the
    window from whatever fields happened to survive, which is the divergence
    this module exists to end.

    `None` for anything it cannot rebuild into a basis that satisfies the
    refusals -- a malformed block is an absence, not a window to guess at.
    """
    if not block:
        return None
    try:
        kind = Basis(str(block.get("kind") or ""))
    except ValueError:
        return None
    try:
        if kind is Basis.POINT_IN_TIME:
            day = _day(block.get("as_of"))
            if day is None:
                return None
            return TimeBasis(
                kind=kind, as_of=day, source=str(block.get("source") or "")
            )
        return TimeBasis(
            kind=kind,
            start=_day(block.get("start")),
            end=_day(block.get("end")),
            observations=_count(block.get("observations")),
            requested_key=str(block.get("requested_key") or ""),
            requested_label=str(block.get("requested_label") or ""),
            requested_start=_day(block.get("requested_start")),
            fell_back=bool(block.get("fell_back")),
            constraining=tuple(str(t) for t in (block.get("constraining") or ())),
            label=str(block.get("label") or ""),
            source=str(block.get("source") or ""),
        )
    except NotATimeBasis:
        return None


# ================================================================ adapters
#
# One per existing window carrier. They exist so that no caller has to remember
# that Phase 2 spells it `start` and Phase 4 spells it `window_start`, which is
# the divergence this module was written to end.


def from_analytics_window(
    block: Mapping[str, Any] | None,
    *,
    requested_key: str = "",
    requested_label: str = "",
    requested_start: Any = None,
    source: str = "Phase 2 analytics",
) -> TimeBasis | None:
    """From `AnalyticsResult.window.as_dict()` or the same block on a payload.

    `None` when the block cannot support a claim -- an absent window is an
    absence, and inventing a span for it is exactly what returning `None`
    avoids.
    """
    if not block:
        return None
    start, end = _day(block.get("start")), _day(block.get("end"))
    observations = _count(block.get("observations"))
    if start is None or end is None or observations <= 0:
        return None
    constraining = tuple(str(t) for t in (block.get("constraining") or ()))
    if requested_start is None and not requested_key:
        return TimeBasis.since_inception(
            start=start,
            end=end,
            observations=observations,
            constraining=constraining,
            requested_label=requested_label,
            source=source,
        )
    return TimeBasis.window(
        start=start,
        end=end,
        observations=observations,
        requested_key=requested_key,
        requested_label=requested_label,
        requested_start=requested_start,
        constraining=constraining,
        source=source,
    )


def from_risk_state(
    block: Mapping[str, Any] | None,
    *,
    requested_key: str = "",
    requested_label: str = "",
    requested_start: Any = None,
    source: str = "Phase 4 risk model",
) -> TimeBasis | None:
    """From `risk_payload(...)["state"]`, which spells it `window_start`.

    A risk lookback is a tail slice of the Phase 2 series rather than a date
    somebody chose, so `requested_start` is usually absent even when a
    non-default assumption is selected -- the assumption asked for a COUNT of
    sessions, and the count was honoured exactly. What the reader needs to see is
    which sessions those turned out to be, which is what `start` and `end` say.
    """
    if not block:
        return None
    start = _day(block.get("window_start") or block.get("start"))
    end = _day(block.get("window_end") or block.get("end"))
    observations = _count(block.get("observations"))
    if start is None or end is None or observations <= 0:
        return None
    constraining = tuple(str(t) for t in (block.get("constraining") or ()))
    if not requested_key:
        return TimeBasis.since_inception(
            start=start,
            end=end,
            observations=observations,
            constraining=constraining,
            requested_label=requested_label,
            source=source,
        )
    return TimeBasis.window(
        start=start,
        end=end,
        observations=observations,
        requested_key=requested_key,
        requested_label=requested_label,
        requested_start=requested_start,
        constraining=constraining,
        source=source,
    )


def from_comparison_window(
    block: Mapping[str, Any] | None,
    *,
    requested_key: str = "",
    requested_label: str = "",
    source: str = "Phase 3 comparison",
) -> TimeBasis | None:
    """From a comparison payload's window block.

    This is the one carrier that already distinguished requested from effective,
    so the adapter reads both rather than being told the requested day by its
    caller.
    """
    if not block:
        return None
    start = _day(block.get("effective_start"))
    end = _day(block.get("effective_end"))
    observations = _count(block.get("observations"))
    if start is None or end is None or observations <= 0:
        return None
    requested_start = _day(block.get("requested_start"))
    if requested_start is None and not requested_key:
        return TimeBasis.since_inception(
            start=start,
            end=end,
            observations=observations,
            requested_label=requested_label,
            source=source,
        )
    return TimeBasis.window(
        start=start,
        end=end,
        observations=observations,
        requested_key=requested_key,
        requested_label=requested_label,
        requested_start=requested_start,
        source=source,
    )

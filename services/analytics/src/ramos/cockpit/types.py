"""What a cockpit figure is allowed to be.

The cockpit exists to make a portfolio understandable in about ten seconds. That
is a presentation goal, and presentation goals are how fabricated numbers get
into financial software: a layout wants a figure in a slot, the data is missing,
and a zero is nearer to hand than an absence.

So this module computes nothing. It defines the one type every cockpit figure
must be, and that type cannot be constructed without saying where the number
came from:

* `Evidence` — observed, modeled, assumed or absent. Never blank.
* `source` — the engine or table the number was read from, in words.
* `window` and `as_of` — over what, and as of when.
* `coverage` — what share of the book the figure actually speaks for.
* `status` — and an unavailable reading carries no value at all, because
  `Reading.unavailable` has nowhere to put one.

`Reading.of` refuses NaN and infinity for the same reason `analytics.Metric.of`
does: Starlette encodes with `allow_nan=False`, so an escapee is a bare 500
rather than a wrong number on a screen. It also refuses a value with absent
evidence, and an unavailable status carrying a value — the two shapes a
fabricated figure actually takes.

Nothing here is a new measurement. Every `Reading` in the cockpit is a quotation
of a Phase 2-7 payload, and `source` names which one.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any


class Evidence(str, Enum):
    """What kind of claim a figure is. Phase 6's distinction, carried forward.

    The cockpit puts observed and modeled figures side by side — a realized
    drawdown next to a modeled volatility — which is exactly the arrangement in
    which the two get confused. Keeping the kind on the figure means the screen
    can mark it, and a reviewer can see it was decided rather than defaulted.
    """

    #: Measured from stored history. It happened.
    OBSERVED = "observed"
    #: A model's inference from observed data. It did not happen.
    MODELED = "modeled"
    #: A number somebody typed. Neither measured nor inferred.
    ASSUMED = "assumed"
    #: No figure. Carried so an absence can still say what it would have been.
    ABSENT = "absent"


class ReadingStatus(str, Enum):
    """Why a figure reads the way it does.

    `PARTIAL` and `UNAVAILABLE` are different states and the screen renders them
    differently: partial has a number that speaks for part of the book,
    unavailable has no number. `FAILED` is a third thing again — something
    raised — and reporting a crash as an absence tells a reader "there is nothing
    here" about a book where there is.
    """

    AVAILABLE = "available"
    PARTIAL = "partial"
    #: The data legitimately is not there.
    UNAVAILABLE = "unavailable"
    #: Not a meaningful question for this book: a fund fee on a book of shares.
    NOT_APPLICABLE = "not_applicable"
    #: An engine raised. Different from an absence, on purpose.
    FAILED = "failed"


#: Presentation hints. The stored number is always in natural units — 0.25, not
#: 25 — exactly as Phase 2 does it, so no consumer has to guess a scale.
UNITS = frozenset(
    {"fraction", "ratio", "count", "score", "days", "months", "years", "money", "text"}
)


class NotAReading(ValueError):
    """Raised rather than accepting a figure that cannot state its own basis."""


def _validate(
    *,
    key: str,
    value: float | str | None,
    unit: str,
    evidence: Evidence,
    status: ReadingStatus,
    source: str,
    coverage: float | None,
) -> None:
    """Every rule a `Reading` has to satisfy, in one place.

    Called from `__post_init__`, so it holds for a direct construction as well as
    for the two classmethods. The two shapes it exists to refuse are a value that
    cannot say where it came from, and a value sitting under a status that
    promises there is no value.
    """
    if unit not in UNITS:
        raise NotAReading(f"{key}: unknown unit {unit!r}")

    if coverage is not None:
        number = float(coverage)
        if not math.isfinite(number) or number < 0.0:
            raise NotAReading(f"{key}: coverage {coverage!r} is not a share")

    promises_value = status in (ReadingStatus.AVAILABLE, ReadingStatus.PARTIAL)

    if value is None:
        if promises_value:
            raise NotAReading(
                f"{key}: status {status.value} promises a value this has not got"
            )
        return

    if not promises_value:
        raise NotAReading(
            f"{key}: status {status.value} cannot carry a value. "
            "An absence and a wrong number are not interchangeable."
        )
    if evidence is Evidence.ABSENT:
        raise NotAReading(
            f"{key}: a figure with a value cannot be absent evidence. "
            "Use Reading.unavailable for an absence."
        )
    if not source:
        raise NotAReading(f"{key}: a figure must name its source")
    if isinstance(value, bool):
        raise NotAReading(f"{key}: a boolean is not a figure")
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise NotAReading(f"{key}: {value!r} is not a finite number")
    elif isinstance(value, str):
        if unit != "text":
            raise NotAReading(f"{key}: a string value needs unit='text'")
    else:
        raise NotAReading(f"{key}: {type(value).__name__} is not a figure")


@dataclass(frozen=True, slots=True)
class Reading:
    """One number on the cockpit, with everything needed to defend it.

    Build with `Reading.of` or `Reading.unavailable`. The constructor is not the
    intended entry point; the classmethods carry the refusals.
    """

    key: str
    label: str
    value: float | str | None = None
    unit: str = "fraction"
    evidence: Evidence = Evidence.ABSENT
    status: ReadingStatus = ReadingStatus.UNAVAILABLE
    #: Where the number came from, in words a reader can check. Not a variable
    #: name: "Phase 4 modeled volatility", not "decomposition.volatility".
    source: str = ""
    #: The measurement window, when the figure has one.
    window: str = ""
    as_of: str = ""
    #: Share of the book the figure speaks for. `None` when coverage is not a
    #: meaningful idea for this figure, which is not the same as full coverage.
    coverage: float | None = None
    #: How it was produced. One sentence, shown to the reader.
    method: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        """The refusals, enforced by the type rather than by convention.

        `Reading.of` and `Reading.unavailable` carried these checks, and a direct
        `Reading(...)` bypassed every one of them -- so the module's claim that a
        figure "cannot be constructed without saying where it came from" was a
        claim about two functions, not about the type. A review found the gap
        before a caller did. Validation only: a frozen dataclass can check in
        `__post_init__`, and nothing here needs to assign.
        """
        _validate(
            key=self.key,
            value=self.value,
            unit=self.unit,
            evidence=self.evidence,
            status=self.status,
            source=self.source,
            coverage=self.coverage,
        )

    @property
    def available(self) -> bool:
        return self.status in (ReadingStatus.AVAILABLE, ReadingStatus.PARTIAL)

    @classmethod
    def of(
        cls,
        key: str,
        label: str,
        value: float | str | None,
        *,
        evidence: Evidence,
        source: str,
        unit: str = "fraction",
        window: str = "",
        as_of: str = "",
        coverage: float | None = None,
        method: str = "",
        note: str = "",
        status: ReadingStatus | None = None,
    ) -> Reading:
        """A figure that has a value. Refuses the shapes a fake figure takes.

        `evidence` and `source` are keyword-only and have no defaults, so a
        figure cannot reach a screen without them. A caller that does not know
        where its number came from has nowhere to write that down.
        """
        if unit not in UNITS:
            raise NotAReading(f"{key}: unknown unit {unit!r}")
        if evidence is Evidence.ABSENT:
            raise NotAReading(
                f"{key}: a figure with a value cannot be absent evidence. "
                "Use Reading.unavailable for an absence."
            )
        if not source:
            raise NotAReading(f"{key}: a figure must name its source")

        if isinstance(value, bool):
            raise NotAReading(f"{key}: a boolean is not a figure")
        if isinstance(value, (int, float)):
            number = float(value)
            if not math.isfinite(number):
                raise NotAReading(f"{key}: {value!r} is not a finite number")
            value = number
        elif isinstance(value, str):
            if unit != "text":
                raise NotAReading(f"{key}: a string value needs unit='text'")
        elif value is None:
            raise NotAReading(
                f"{key}: no value. Use Reading.unavailable, which says why."
            )
        else:
            raise NotAReading(f"{key}: {type(value).__name__} is not a figure")

        if coverage is not None:
            coverage = float(coverage)
            if not math.isfinite(coverage) or coverage < 0.0:
                raise NotAReading(f"{key}: coverage {coverage!r} is not a share")

        resolved = status or (
            ReadingStatus.PARTIAL
            if coverage is not None and coverage < 0.999
            else ReadingStatus.AVAILABLE
        )
        if resolved not in (ReadingStatus.AVAILABLE, ReadingStatus.PARTIAL):
            raise NotAReading(
                f"{key}: status {resolved.value} cannot carry a value. "
                "An absence and a wrong number are not interchangeable."
            )
        return cls(
            key=key,
            label=label,
            value=value,
            unit=unit,
            evidence=evidence,
            status=resolved,
            source=source,
            window=window,
            as_of=as_of,
            coverage=coverage,
            method=method,
            note=note,
        )

    @classmethod
    def unavailable(
        cls,
        key: str,
        label: str,
        *,
        why: str,
        source: str = "",
        status: ReadingStatus = ReadingStatus.UNAVAILABLE,
        unit: str = "fraction",
        coverage: float | None = None,
    ) -> Reading:
        """An absence that says what is missing. Carries no value, by signature.

        `why` is required and is shown. A bare "not available" is the state this
        type exists to prevent: a reader cannot tell from it whether the data is
        missing, the book is unsuitable, or something broke.
        """
        if not why:
            raise NotAReading(f"{key}: an absence must say what is missing")
        if status in (ReadingStatus.AVAILABLE, ReadingStatus.PARTIAL):
            raise NotAReading(
                f"{key}: status {status.value} promises a value this has not got"
            )
        return cls(
            key=key,
            label=label,
            value=None,
            unit=unit,
            evidence=Evidence.ABSENT,
            status=status,
            source=source,
            coverage=coverage,
            note=why,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "value": self.value,
            "unit": self.unit,
            "evidence": self.evidence.value,
            "status": self.status.value,
            "source": self.source,
            "window": self.window,
            "as_of": self.as_of,
            "coverage": self.coverage,
            "method": self.method,
            "note": self.note,
        }


__all__ = ["Evidence", "NotAReading", "Reading", "ReadingStatus", "UNITS"]

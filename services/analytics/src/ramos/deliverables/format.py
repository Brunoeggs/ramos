"""Number and date formatting, owned by the domain layer rather than the screens.

Phase 7 is the first phase whose output exists in two places at once: a figure on
a screen and the same figure on a report that was composed months earlier. If the
two layers each own their own formatter, the two renderings of one stored number
eventually disagree in the last digit, and there is nothing on either page a
reader could use to work out which is right.

So the rules live here, `api.design` delegates to them, and one test pins the
agreement. The implementations are the ones `design.py` has used since Phase 0 —
this module is where they moved to, not a second opinion about them.
"""

from __future__ import annotations

import math
from datetime import date, datetime

#: The separator between the parts of one caption -- a window phrase, a
#: provenance line, a scrubber readout. Declared once because the screens had
#: three spellings of it and a caption assembled from two of them reads as two
#: captions.
SEPARATOR = " \u00b7 "

#: An em dash, the absence marker used everywhere a value could not be formed.
#: A blank cell reads as a zero that failed to render; a dash reads as a gap.
#: `api.design` re-exports this rather than declaring its own — the first draft of
#: this module chose an en dash and the two would have rendered differently on a
#: screen and on a report quoting the same snapshot, which is precisely the class
#: of divergence the module exists to prevent.
DASH = "—"

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
           "Nov", "Dec")


def number(value: object) -> float | None:
    """A real, finite float, or None.

    The guard every formatter below shares. NaN and infinity are what a division
    by zero looks like once it has stopped being an error, and every format spec
    renders them as literal text — `nan%`, `inf`. The engines refuse them at
    `Metric.of`; the formatter refuses them again rather than trusting the layer
    above, because it is the last place a bad number can be stopped before a
    reader quotes it.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


class NotANumber(ValueError):
    """A field that was filled in and is not a finite number."""


def require_number(value: object, *, field: str = "value") -> float:
    """Parse a user-supplied number, refusing anything that is not finite.

    **`float()` alone is not this.** It accepts `"nan"`, `"inf"` and `"Infinity"`
    without raising, and every downstream guard then fails to catch them: `nan <= 0`
    is False, `abs(nan) < tolerance` is False, and Postgres orders NaN *above* every
    number so a `CHECK (x > 0)` is satisfied by it. Three guards, one value, all
    bypassed.

    So parsing and finiteness are one step, and every route that accepts a number
    from a person goes through it. `number()` above is the same check for a value
    on its way *out*; this is the one on the way in.
    """
    parsed = number(value)
    if parsed is None:
        raise NotANumber(
            f"'{value}' is not a number that can be used as a {field}."
        )
    return parsed


def count(value: object) -> str:
    n = number(value)
    if n is None:
        return DASH
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError, OverflowError):
        return DASH


def pct(fraction: object, places: int = 2) -> str:
    n = number(fraction)
    if n is None:
        return DASH
    return f"{n * 100:.{places}f}%"


def signed_pct(fraction: object, places: int = 2) -> str:
    """A percentage that always carries its sign.

    For a difference rather than a level. `+0.42%` and `0.42%` are the same
    number and different statements, and in a proposal's difference column the
    sign is the whole content of the cell.
    """
    n = number(fraction)
    if n is None:
        return DASH
    return f"{n * 100:+.{places}f}%"


def ratio(value: object, places: int = 2) -> str:
    n = number(value)
    if n is None:
        return DASH
    return f"{n:.{places}f}"


def money(value: object) -> str:
    n = number(value)
    if n is None:
        return DASH
    return f"{n:,.2f}"


def signed_money(value: object) -> str:
    n = number(value)
    if n is None:
        return DASH
    return f"{n:+,.2f}"


def quantity(value: object) -> str:
    """A share count. Up to four decimals, trailing zeros dropped.

    Fractional shares are permitted by the schema, so a quantity cannot be an
    integer format. Trailing zeros are dropped because `120` and `120.0000` in
    the same column make the whole column look like a rounding artefact.
    """
    n = number(value)
    if n is None:
        return DASH
    text = f"{n:,.4f}".rstrip("0").rstrip(".")
    return text or "0"


def decimal(value: object, places: int = 2) -> str:
    """A plain decimal with thousands separators. For quantities with no unit
    of their own — a portfolio gamma, a contract count, a solver iteration."""
    n = number(value)
    if n is None:
        return DASH
    return f"{n:,.{places}f}"


def signed_decimal(value: object, places: int = 2) -> str:
    """The same, always carrying its sign.

    Greeks need this. A portfolio delta of +550 and one of -550 are opposite
    positions, and a bare "550" beside a red or green colour is the colour-only
    cue accessibility rules forbid — as well as being ambiguous in print.
    """
    n = number(value)
    if n is None:
        return DASH
    return f"{n:+,.{places}f}"


def points(value: object) -> str:
    """A position on the Phase 5 1-99 axis, unsigned."""
    n = number(value)
    if n is None:
        return DASH
    return f"{n:.0f}"


def signed_points(value: object) -> str:
    n = number(value)
    if n is None:
        return DASH
    return f"{n:+.0f}"


def iso_day(value: object) -> str:
    """A calendar day, ISO. These are data and they sit in sorted columns."""
    if value is None or value == "":
        return DASH
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def stamp(value: object) -> str:
    """A timestamp for a person: `18 Aug 2026, 08:17`."""
    if value is None or value == "":
        return DASH
    text = str(value)
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:16].replace("T", " ")
    return f"{when.day} {_MONTHS[when.month - 1]} {when.year}, {when:%H:%M}"


def instant(value: object) -> str:
    """A timestamp to the second, with its zone: `21 Aug 2026, 12:31:44 UTC`.

    `stamp` is the same instant for a screen — no seconds, no zone, because a
    reader scanning an activity feed needs neither. This one is for a file that
    leaves the building and has to say exactly when its market data was true.
    A naive value is reported without a zone rather than being assumed to be
    UTC: everything in this application stores `timestamptz`, so a naive one
    arriving here means something upstream dropped it, and inventing the zone
    would hide that.
    """
    if value is None or value == "":
        return DASH
    text = str(value)
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:19].replace("T", " ")
    zone = ""
    if when.tzinfo is not None:
        name = when.tzname()
        zone = f" {name}" if name else f" {when:%z}"
    return (
        f"{when.day} {_MONTHS[when.month - 1]} {when.year}, "
        f"{when:%H:%M:%S}{zone}"
    )


def long_day(value: object) -> str:
    """A calendar day for a person: `20 Aug 2026`.

    `iso_day` is the sortable form and belongs in a column. This is the form for
    a sentence, and it shares `stamp`'s month names so a workbook and a screen
    spell August the same way.
    """
    if value is None or value == "":
        return DASH
    if isinstance(value, datetime):
        value = value.date()
    if not isinstance(value, date):
        try:
            value = date.fromisoformat(str(value)[:10])
        except ValueError:
            return str(value)[:10]
    return f"{value.day} {_MONTHS[value.month - 1]} {value.year}"


def span_years(start: object, end: object) -> str:
    if not start or not end:
        return DASH
    try:
        a = start if isinstance(start, date) else date.fromisoformat(str(start)[:10])
        b = end if isinstance(end, date) else date.fromisoformat(str(end)[:10])
    except ValueError:
        return DASH
    return f"{(b - a).days / 365.25:.1f}y"


def window_phrase(
    *,
    label: str = "",
    start: object = None,
    end: object = None,
    observations: object = 0,
    as_of: object = None,
) -> str:
    """The one sentence this application uses to say when a figure was measured.

    `1Y to 30 Sep 2026` is not enough and `2025-09-30 to 2026-09-30` is not for a
    person, so the canonical form carries all three facts a reader needs and
    nothing else::

        1Y - 30 Sep 2025 to 30 Sep 2026 - 252 sessions

    For a state rather than a measurement it is `As of 30 Sep 2026`, which is a
    different sentence on purpose: a current weight was not measured over
    anything, and giving it a range is the specific error `ramos.provenance`
    refuses structurally.

    It lives here for the reason the module docstring gives. `api.design` renders
    the markup and `deliverables.report` renders the print view; if each built
    its own phrase, the screen and the report quoting one stored snapshot would
    eventually disagree about how to spell the window it was taken over.

    Every part is optional and an absent part is omitted rather than dashed --
    a phrase is a caption, and `1Y - ... to ... - ... sessions` full of em dashes
    reads as broken rather than as partial. With nothing known it returns the
    empty string, and a caller renders no caption at all.
    """
    if as_of is not None:
        day = long_day(as_of)
        return f"As of {day}" if day != DASH else ""

    parts: list[str] = []
    if label:
        parts.append(str(label))
    first, last = long_day(start), long_day(end)
    if first != DASH and last != DASH:
        parts.append(f"{first} to {last}")
    elif last != DASH:
        parts.append(f"to {last}")
    sessions = number(observations)
    if sessions is not None and sessions > 0:
        word = "session" if int(sessions) == 1 else "sessions"
        parts.append(f"{count(int(sessions))} {word}")
    return SEPARATOR.join(parts)


def requested_phrase(*, label: str, requested_start: object) -> str:
    """What the reader asked for, when it differs from what could be measured.

    Rendered beside `window_phrase`, never instead of it. The pair is the
    disclosure: a 5Y tab over eighteen months of history has to show both
    figures or it is simply mislabelled.
    """
    day = long_day(requested_start)
    if not label and day == DASH:
        return ""
    if day == DASH:
        return str(label)
    return f"{label} from {day}" if label else f"from {day}"


def tone_of(value: object, *, invert: bool = False) -> str:
    """`pos`, `neg` or `zero`, matching the screens' figure tones.

    `invert` for a quantity where up is bad — a drawdown, a tracking error, a
    gap above tolerance. Passed explicitly at every call site rather than guessed
    from the metric name.
    """
    n = number(value)
    if n is None or n == 0.0:
        return "zero"
    good = (n > 0.0) != invert
    return "pos" if good else "neg"

"""How the Models list is ordered on screen, and nothing else.

**This lives in `api/` deliberately, and that is the point rather than an
exception to the scope rule.** It is a presentation ordering: the firm's own
reading order for its own model names. Putting it in `portfolio/`,
`deliverables/` or any pure engine package would make it importable by the
engines, the exports, the Brinson partition and `pipeline.readonly` -- and the
one thing this feature must never do is globally reorder a collection that a
calculation, a version history, a workbook or a published API consumer reads.
A module an engine cannot reach is a stronger guarantee than a comment asking
it not to.

Three rules this module keeps:

**It reads names and never writes anything.** `sort_models` takes the rows the
display layer already fetched and returns a NEW list. It issues no query, takes
no connection, touches no timestamp, and sorts no caller's list in place.

**A name is matched by an anchored pattern or it is not matched at all.** There
is no substring test anywhere here, so `MODEL 1 BACKUP`, `MODEL 3 TEST` and
`INCOME SPECIAL` fall to UNRECOGNISED rather than being filed as production
models. That is also what lets `MODEL 6-ALT` be recognised without the plain
`MODEL n` pattern claiming it first: the plain pattern ends in `$`.

**Nothing is hardcoded to the fourteen models that exist today.** The ordering
is a function of the name, so `MODEL 6`, `INCOME 3` and `M6-ALT` take their
correct positions the first time they are read, with no code change and no
stored ranking.

This is not RC15's deleted `model_for_name`. That turned a name into a RISK
SCORE -- an assertion about a book nobody measured. This turns a name into a
position in a list. A wrong match here shows a row in the wrong place; every
figure on it is still that model's own, and nothing is persisted.
"""

from __future__ import annotations

import re
from enum import IntEnum, StrEnum
from typing import Any, Iterable, Mapping, Sequence

from ramos.api.design import esc


class ModelGroup(IntEnum):
    """The firm's reading order. The integer IS the sort position of the group."""

    STANDARD = 1
    INCOME = 2
    ALT_STANDARD = 3
    ALT_INCOME = 4
    UNRECOGNISED = 5


class SortMode(StrEnum):
    FIRM = "firm"
    RECENT = "recent"
    ALPHA = "alpha"


#: What a reader gets without asking. Firm Order, on every fresh page load, for
#: every user: the ordering is the firm's, not a per-person preference, and a
#: list whose order depends on who is looking is a list two people cannot
#: discuss.
DEFAULT_SORT = SortMode.FIRM

SORT_LABELS: dict[SortMode, str] = {
    SortMode.FIRM: "Firm order",
    SortMode.RECENT: "Recently edited",
    SortMode.ALPHA: "Alphabetical",
}

#: Hyphen-like characters a name may legitimately carry. A model typed with an
#: en dash is the same model; normalising them here is what stops `M1–ALT`
#: silently falling to UNRECOGNISED while looking identical on screen.
_HYPHENS = dict.fromkeys(map(ord, "‐‑‒–—―−"), "-")

#: A sequence is ASCII digits, and at most this many of them. Both halves are
#: load-bearing. `\d` in a Python `str` pattern matches every Unicode decimal
#: digit, so it would read `MODEL ١` as MODEL 1 -- a false match of exactly
#: the kind these anchored patterns exist to prevent. And `int()` refuses a run
#: of more than 4300 digits outright, which would turn a pathological name into
#: a 500 on the one screen that opens every model.
_SEQ = r"([0-9]{1,12})"

#: Every pattern is anchored at both ends and requires a digit run where a
#: sequence belongs. `\s*` is the whitespace tolerance; `str.split()` has
#: already collapsed runs and non-breaking spaces before these are applied.
_PATTERNS: tuple[tuple[ModelGroup, re.Pattern[str]], ...] = (
    # The ALT forms first, for readability only -- the `$` anchors are what make
    # the order immaterial. `MODEL n-ALT` is accepted as the same category and
    # sequence as `Mn-ALT`, which renames neither.
    (ModelGroup.ALT_INCOME, re.compile(rf"^INCOME\s*{_SEQ}\s*-\s*ALT$")),
    (ModelGroup.ALT_STANDARD, re.compile(rf"^M(?:ODEL)?\s*{_SEQ}\s*-\s*ALT$")),
    (ModelGroup.INCOME, re.compile(rf"^INCOME\s*{_SEQ}$")),
    (ModelGroup.STANDARD, re.compile(rf"^MODEL\s*{_SEQ}$")),
)

#: Alternating runs, so a chunk is either all ASCII digits or none of them.
#: Testing `part.isdigit()` instead would be a crash: it is True for `²`,
#: which `int()` then refuses.
_CHUNKS = re.compile(r"[0-9]+|[^0-9]+")

#: Digit runs longer than this are compared as text rather than as a number.
#: Nothing the firm names is a 13-digit sequence, and `int()` has a hard ceiling.
_MAX_SEQ_DIGITS = 12


def normalise(name: Any) -> str:
    """Upper-case, whitespace-collapsed, hyphen-normalised. Never raises.

    A missing name, a `None`, a number or anything else that is not a string
    becomes the empty string, which classifies as UNRECOGNISED and sorts last.
    A model with no readable name is still a row on the page: dropping it would
    hide a book from the only screen that opens it.
    """
    if not isinstance(name, str):
        return ""
    return " ".join(name.translate(_HYPHENS).split()).upper()


def classify(name: Any) -> tuple[ModelGroup, int]:
    """The group this name belongs to, and its sequence within that group.

    The sequence is `0` for an unrecognised name, which never competes with a
    recognised one because the group ordinal is compared first.
    """
    text = normalise(name)
    if text:
        for group, pattern in _PATTERNS:
            match = pattern.match(text)
            if match is not None:
                return group, int(match.group(1))
    return ModelGroup.UNRECOGNISED, 0


def _natural(text: str) -> tuple[tuple[int, int, str], ...]:
    """A key that orders `MODEL 2` before `MODEL 10`.

    Each chunk is a fixed-width triple so a digit run and a letter run stay
    comparable: plain string ordering puts `10` before `2`, which is the defect
    this exists to avoid, and a bare `(int | str)` tuple raises on the first
    name that mixes them.
    """
    return tuple(
        (0, int(part), "")
        if part[0] in "0123456789" and len(part) <= _MAX_SEQ_DIGITS
        else (1, 0, part)
        for part in _CHUNKS.findall(text)
    )


def _stable(row: Mapping[str, Any]) -> str:
    """The last tie-break: the model's own identifier.

    Two models can legitimately share a name, and a name can repeat after a
    rename. Without this the order of equal names would fall back to whatever
    the query happened to return, which is exactly the instability the firm
    asked to be rid of.
    """
    value = row.get("id")
    return "" if value is None else str(value)


def firm_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """Category, then sequence, then the name, then the identifier."""
    name = normalise(row.get("name"))
    group, sequence = classify(row.get("name"))
    return (int(group), sequence, _natural(name), _stable(row))


def alphabetical_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    return (_natural(normalise(row.get("name"))), _stable(row))


def parse_mode(value: Any) -> SortMode:
    """A query parameter into a mode. Anything unreadable is the default.

    A hand-edited or stale URL gets Firm Order rather than a refusal: the
    parameter chooses a reading order, so there is nothing a wrong value could
    corrupt and nothing to tell the reader about.
    """
    if isinstance(value, str):
        candidate = value.strip().lower()
        for mode in SortMode:
            if mode.value == candidate:
                return mode
    return DEFAULT_SORT


def sort_models(rows: Iterable[Mapping[str, Any]], mode: SortMode) -> list[Mapping[str, Any]]:
    """Order the rows for display. Returns a new list; mutates nothing.

    `RECENT` returns the rows in the order they arrived, which for both callers
    is `portfolio.updated_at DESC` decided in SQL. That is deliberate rather
    than lazy: re-sorting here on a parsed timestamp would be a second opinion
    about an ordering the query already states, and the two would disagree on
    ties. It is the ordering itself here, never an implicit tie-break -- Firm
    Order and Alphabetical both end in the model's own id and depend on the
    query's order for nothing.
    """
    items = list(rows)
    if mode is SortMode.RECENT:
        return items
    if mode is SortMode.ALPHA:
        return sorted(items, key=alphabetical_key)
    return sorted(items, key=firm_key)


def control(current: SortMode, extra: Sequence[tuple[str, str]] = ()) -> str:
    """The `Sort by` control: three links, in the shell's own segmented style.

    Links rather than a `<select>`, and a GET rather than a form post, because
    this screen works with scripting off and because reordering a list must not
    be expressible as a write. Nothing here can reach a handler that saves a
    model, creates a version or touches a weight.

    `aria-current="true"` rather than `aria-pressed`: these are the same kind of
    control as the Active/Drafts tabs -- they change what the list shows, not
    which page you are on -- and `"true"` is the value `.segmented` already
    styles, so no new active-state convention is introduced.

    `extra` is HTML-escaped and deliberately NOT URL-encoded, which is safe only
    because every caller passes values from a closed set it has already
    validated -- the lifecycle status and the literal `1`. A caller with a free
    value must encode it before it reaches here.
    """
    # `&amp;` rather than a bare `&`. `&status=` is an "ambiguous ampersand" and
    # a parse error in HTML5; browsers recover, which is why the older controls
    # on this screen have always got away with it. The browser decodes it back
    # to `&` before the request, so the URL is identical.
    suffix = "".join(f"&amp;{esc(k)}={esc(v)}" for k, v in extra if v != "")

    def item(mode: SortMode) -> str:
        on = ' aria-current="true"' if mode is current else ""
        return (
            f'<a class="seg-item" href="/models?sort={mode.value}{suffix}"{on}>'
            f"{esc(SORT_LABELS[mode])}</a>"
        )

    return (
        '<div class="sort-control">'
        '<span class="u-label" id="model-sort-h">Sort by</span>'
        '<nav class="segmented" aria-labelledby="model-sort-h">'
        + "".join(item(mode) for mode in SortMode)
        + "</nav></div>"
    )

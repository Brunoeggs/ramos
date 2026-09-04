"""Paste and CSV import.

Advisors arrive with holdings in a spreadsheet, an email or a PDF table, so the import
path has to tolerate whatever lands in the clipboard: commas, tabs, `$`, `%`, thousands
separators, a header row or none, and quantities or weights in either order of magnitude.

Two rules govern the design:

* **Never silently reinterpret a number.** Where the input is ambiguous the parser says
  so and lets the caller decide, rather than guessing and producing a portfolio that
  looks right and is wrong.
* **Report unreadable lines rather than dropping them.** A paste that quietly loses two
  of twenty rows is worse than one that fails loudly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from ramos.portfolio.types import ConstructionMode, Holding, Side

#: Tickers here are 1-10 characters, allowing the dot and dash forms in real use
#: (BRK.B, BF-B). Anchored so a stray sentence never parses as a symbol.
_TICKER = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,9}(?:[.\-][A-Za-z0-9]{1,4})?$")

#: Comma, tab, semicolon, pipe or runs of whitespace.
_DELIMITER = re.compile(r"[,;|\t]+|\s{1,}")

_HEADER_WORDS = {
    "ticker", "symbol", "security", "name", "weight", "target", "allocation",
    "percent", "pct", "shares", "quantity", "qty", "units", "value", "amount",
    "position", "holding", "asset",
}

_SHORT_WORDS = {"short", "sell", "s", "-"}

#: How many words may sit between the symbol and its number. A symbol followed by a
#: short company name ("AAPL Apple Inc 25%") is normal; anything longer is prose that
#: happens to start with a word shaped like a ticker, and English is full of those —
#: "this", "at", "all" all match the symbol pattern perfectly well.
MAX_LABEL_TOKENS = 3


class Unit(str, Enum):
    """What the number on a line was expressed in."""

    PERCENT = "percent"
    FRACTION = "fraction"
    SHARES = "shares"
    CURRENCY = "currency"
    #: A bare number with nothing to disambiguate it.
    UNSPECIFIED = "unspecified"


@dataclass(frozen=True, slots=True)
class ParsedRow:
    ticker: str
    value: float | None
    unit: Unit
    side: Side
    raw: str


@dataclass(frozen=True, slots=True)
class ParseResult:
    rows: tuple[ParsedRow, ...] = ()
    #: Lines that looked like data but could not be read, kept verbatim so the user can
    #: see exactly what was rejected.
    rejected: tuple[str, ...] = ()
    header_skipped: bool = False
    #: Set when bare numbers were read as fractions because they summed to 1.
    read_as_fractions: bool = False

    @property
    def tickers(self) -> tuple[str, ...]:
        return tuple(r.ticker for r in self.rows)


def parse_holdings(text: str, *, mode: ConstructionMode = ConstructionMode.WEIGHT_MODEL) -> ParseResult:
    """Read pasted text into rows.

    Handles `AAPL 25%`, `AAPL,25`, `AAPL\t0.25`, `AAPL $10,000`, `SHORT TSLA 5%` and
    the same with a header row on top.
    """
    lines = [ln.strip() for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    if not lines:
        return ParseResult()

    header_skipped = False
    if _looks_like_header(lines[0]):
        lines = lines[1:]
        header_skipped = True

    rows: list[ParsedRow] = []
    rejected: list[str] = []
    for line in lines:
        row = _parse_line(line)
        if row is None:
            rejected.append(line)
        else:
            rows.append(row)

    rows_tuple, as_fractions = _disambiguate(tuple(rows), mode)
    return ParseResult(
        rows=rows_tuple,
        rejected=tuple(rejected),
        header_skipped=header_skipped,
        read_as_fractions=as_fractions,
    )


def _looks_like_header(line: str) -> bool:
    """A header has no number and at least one recognisable column word."""
    tokens = [t.strip().lower() for t in _DELIMITER.split(line) if t.strip()]
    if not tokens:
        return False
    if any(_number(t) is not None for t in tokens):
        return False
    return any(t in _HEADER_WORDS for t in tokens)


def _parse_line(line: str) -> ParsedRow | None:
    tokens = [t.strip() for t in _DELIMITER.split(line) if t.strip()]
    if not tokens:
        return None

    side = Side.LONG
    if tokens[0].lower() in _SHORT_WORDS:
        side = Side.SHORT
        tokens = tokens[1:]
    if tokens and tokens[-1].lower() in _SHORT_WORDS:
        side = Side.SHORT
        tokens = tokens[:-1]

    # The symbol leads. Scanning the whole line for anything ticker-shaped was too
    # permissive: it plucked "THIS" out of a sentence and produced a holding.
    ticker = tokens[0]
    if not _TICKER.match(ticker) or _number(ticker) is not None:
        return None

    rest = tokens[1:]
    first_number_at = next(
        (i for i, t in enumerate(rest) if _number(t) is not None), None
    )
    if first_number_at is None:
        # A bare symbol is a legitimate row — size it later in the builder.
        if len(rest) > MAX_LABEL_TOKENS:
            return None
        value, unit = None, Unit.UNSPECIFIED
    else:
        if first_number_at > MAX_LABEL_TOKENS:
            return None
        value, unit = _first_number(rest)

    # A leading minus is how spreadsheets express a short.
    if value is not None and value < 0:
        side = Side.SHORT
        value = abs(value)

    return ParsedRow(ticker=ticker.upper(), value=value, unit=unit, side=side, raw=line)


def _first_number(tokens: list[str]) -> tuple[float | None, Unit]:
    for token in tokens:
        value = _number(token)
        if value is None:
            continue
        lowered = token.lower()
        if "%" in token:
            return value, Unit.PERCENT
        if "$" in token or "usd" in lowered:
            return value, Unit.CURRENCY
        if any(w in lowered for w in ("sh", "share", "unit")):
            return value, Unit.SHARES
        return value, Unit.UNSPECIFIED
    return None, Unit.UNSPECIFIED


def _number(token: str) -> float | None:
    """Parse a number out of a token, tolerating $, %, commas and parentheses.

    Accounting parentheses mean negative, which is how a short leg often arrives.
    """
    cleaned = token.strip()
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    cleaned = cleaned.strip("()")
    cleaned = re.sub(r"[,$%\s]", "", cleaned)
    cleaned = re.sub(r"(?i)(usd|shares?|units?|sh)$", "", cleaned)
    if not cleaned or cleaned in {"-", ".", "-."}:
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return -value if negative else value


def _disambiguate(
    rows: tuple[ParsedRow, ...], mode: ConstructionMode
) -> tuple[tuple[ParsedRow, ...], bool]:
    """Decide what bare numbers meant.

    In weight mode a bare column is nearly always percentages, because that is how
    allocations are written down. But a column of fractions is not rare either, and
    reading 0.25 as a quarter of one percent would quietly produce a portfolio 400 times
    too small. The totals separate the two cases decisively: a column of fractions sums
    to about 1, a column of percentages to about 100. Only when the sum actually looks
    like 1 do we switch, so the common case is never disturbed.
    """
    if mode is ConstructionMode.POSITION_ACTUAL:
        return (
            tuple(
                ParsedRow(r.ticker, r.value, Unit.SHARES if r.unit is Unit.UNSPECIFIED else r.unit, r.side, r.raw)
                for r in rows
            ),
            False,
        )

    bare = [r for r in rows if r.unit is Unit.UNSPECIFIED and r.value is not None]
    if not bare:
        return rows, False

    total = sum(r.value or 0.0 for r in bare)
    as_fraction = len(bare) > 1 and abs(total - 1.0) < 0.02 and total < 2.0
    unit = Unit.FRACTION if as_fraction else Unit.PERCENT

    return (
        tuple(
            ParsedRow(r.ticker, r.value, unit if r.unit is Unit.UNSPECIFIED else r.unit, r.side, r.raw)
            for r in rows
        ),
        as_fraction,
    )


def to_holdings(
    result: ParseResult, *, mode: ConstructionMode = ConstructionMode.WEIGHT_MODEL
) -> tuple[Holding, ...]:
    """Convert parsed rows into holdings, converting units to the internal fraction.

    Currency amounts become weights by proportion of the pasted total, which is what
    someone pasting a dollar column means: these are the sizes, work out the split.
    """
    if not result.rows:
        return ()

    currency_total = sum(
        abs(r.value or 0.0) for r in result.rows if r.unit is Unit.CURRENCY
    )

    holdings: list[Holding] = []
    for row in result.rows:
        weight: float | None = None
        quantity: float | None = None

        if row.value is not None:
            if row.unit is Unit.PERCENT:
                weight = row.value / 100.0
            elif row.unit is Unit.FRACTION:
                weight = row.value
            elif row.unit is Unit.CURRENCY and currency_total > 0:
                weight = abs(row.value) / currency_total
            elif row.unit is Unit.SHARES:
                quantity = abs(row.value)

        if mode is ConstructionMode.POSITION_ACTUAL and quantity is None and weight is None:
            quantity = abs(row.value) if row.value is not None else None

        holdings.append(
            Holding(
                ticker=row.ticker,
                target_weight=weight,
                quantity=quantity,
                side=row.side,
            )
        )
    return tuple(holdings)

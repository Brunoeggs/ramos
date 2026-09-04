"""The contextual metric a holdings row can show, and where each one comes from.

Section 4 of the brief asks for a holdings panel whose second column the reader
can change, and then constrains it: *do not manufacture metrics merely because
another product shows them.* Every column below is an existing Phase 2, 4 or 7
output, quoted. None is derived here.

The declaration is deliberately the whole thing. A column names its label, its
units, whether it is observed or modeled, and the engine that produced it — which
makes this file the data-lineage table for the holdings panel rather than a
comment about one. `pipeline.cockpit` resolves each key against the payload it
names; if a column were added here without a resolver, the panel would refuse it
rather than render a blank.

One metric the brief lists is deliberately not a column. "Risk/reward" per
holding would be a return divided by a volatility, and no engine produces that
ratio — so it appears instead as the risk-and-reward plot, which puts the two
existing numbers on two axes and invents nothing.
"""

from __future__ import annotations

from dataclasses import dataclass

from ramos.cockpit.types import Evidence


@dataclass(frozen=True, slots=True)
class HoldingColumn:
    """One selectable column on the holdings panel."""

    key: str
    #: The column header. The words the engine's own screen uses for the figure.
    label: str
    #: A short header where the full label will not fit. Never an abbreviation a
    #: reader has to decode.
    short: str
    unit: str
    evidence: Evidence
    #: The engine and figure, in words.
    source: str
    #: How to read it. Shown under the panel when this column is selected.
    method: str
    #: Whether a bigger number is the better one. `None` where the question does
    #: not apply: a weight is not good or bad, and neither is a volatility on its
    #: own. Used only to decide whether the screen may tone the value.
    higher_is_better: bool | None = None
    #: Signed figures need the sign kept and shown. A short's dividend is
    #: negative because a short pays it.
    signed: bool = False


COLUMNS: tuple[HoldingColumn, ...] = (
    HoldingColumn(
        key="weight",
        label="Weight",
        short="Weight",
        unit="fraction",
        evidence=Evidence.ASSUMED,
        source="the model's own specification",
        method=(
            "The target weight this version specifies, as a signed fraction of "
            "net asset value. A specification rather than a measurement, which is "
            "why it is the one column here that nothing computed."
        ),
        signed=True,
    ),
    HoldingColumn(
        key="own_return",
        label="Return over the window",
        short="Return",
        unit="fraction",
        evidence=Evidence.OBSERVED,
        source="Phase 2 per-security return over the shared window",
        method=(
            "The security's own cumulative total return over the whole shared "
            "window, not annualized and not the contribution it made to this "
            "book. Over a long window these run large: a twenty-year figure of "
            "600% is a sixfold rise."
        ),
        higher_is_better=True,
        signed=True,
    ),
    HoldingColumn(
        key="contribution",
        label="Contribution to return",
        short="Contribution",
        unit="fraction",
        evidence=Evidence.OBSERVED,
        source="Phase 2 Carino-linked return contribution",
        method=(
            "How much of this book's cumulative return came from this holding, "
            "linked so the parts sum to the whole. Depends on weight as well as "
            "performance, so a small holding that doubled contributes less than a "
            "large one that rose a tenth."
        ),
        higher_is_better=True,
        signed=True,
    ),
    HoldingColumn(
        key="volatility",
        label="Standalone volatility",
        short="Volatility",
        unit="fraction",
        evidence=Evidence.MODELED,
        source="Phase 4 standalone annualized volatility",
        method=(
            "This security's own annualized volatility over the assumption's "
            "window, on its own and ignoring how it moves with the rest of the "
            "book. A high figure here can still lower portfolio risk if it moves "
            "against everything else."
        ),
    ),
    HoldingColumn(
        key="risk_share",
        label="Share of portfolio risk",
        short="Risk share",
        unit="fraction",
        evidence=Evidence.MODELED,
        source="Phase 4 component contribution to risk (CCTR)",
        method=(
            "This holding's share of the book's modeled volatility, which is "
            "where correlation enters. The shares sum to 100%. A hedge's share is "
            "negative and a concentrated holding's can exceed its weight; both "
            "signs are kept."
        ),
        signed=True,
    ),
    HoldingColumn(
        key="effective",
        label="Effective weight, looking through funds",
        short="Effective",
        unit="fraction",
        evidence=Evidence.MODELED,
        source="Phase 4 ETF look-through",
        method=(
            "Direct weight plus the exposure held indirectly through the funds in "
            "this book, using each fund's disclosed holdings. A fund's "
            "undisclosed tail is carried as a residual rather than spread across "
            "what it does disclose."
        ),
        signed=True,
    ),
    HoldingColumn(
        key="dividend",
        label="Trailing dividend yield",
        short="Dividend",
        unit="fraction",
        evidence=Evidence.OBSERVED,
        source="Phase 7 trailing realized dividends over the last year",
        method=(
            "Dividends actually paid in the last twelve months, restated to "
            "today's share basis, over the latest stored close. A measurement of "
            "the past year and not a forecast: nothing here holds an indicated "
            "rate."
        ),
        higher_is_better=True,
    ),
    HoldingColumn(
        key="expense",
        label="Fund expense ratio",
        short="Expense",
        unit="fraction",
        evidence=Evidence.OBSERVED,
        source="the vendor's published fund expense ratio",
        method=(
            "The fund's own annual fee. A directly held share has no fund fee, so "
            "its cell is blank rather than zero, and a fund whose fee is not "
            "stored is also blank. The two are not the same and the panel says "
            "which is which."
        ),
        higher_is_better=False,
    ),
)

DEFAULT_KEY = "weight"


def column(key: str) -> HoldingColumn:
    """Resolve a column key, falling back to weight for anything unrecognized."""
    for item in COLUMNS:
        if item.key == key:
            return item
    return COLUMNS[0]


def keys() -> tuple[str, ...]:
    return tuple(item.key for item in COLUMNS)


__all__ = ["COLUMNS", "DEFAULT_KEY", "HoldingColumn", "column", "keys"]

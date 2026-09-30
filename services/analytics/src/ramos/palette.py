"""The one place a security is turned into a colour.

Top-level beside `config.py` and `provenance.py`, and for the same reason: the
fund ring is drawn in `api/charts.py`, the allocation rings in
`optimize/allocation.py`, the diversification diagram in `cockpit/chord.py` and
`api/stats.py`, and the risk-and-reward scatter in `api/cockpit.py`. Four
surfaces, one question -- *what colour is this holding?* -- and before this module
there were three different answers and one screen that had no answer at all and
drew everything in the same blue.

**Colour follows the entity, never its rank on this particular chart.** That rule
came from `optimize/allocation.py`, which had it right: if a slot were the
slice's position after sorting, then filtering a chart, adding a holding or
optimising into a new one would repaint every survivor, and a reader comparing
two rings side by side would be comparing colours that mean different things on
each. So the named set is decided once, from a stable ranking, and a security's
slot is its index in that set.

**Two validated palettes, deliberately not merged.**

  - `SECURITY_TONES` is the ten `--fund-*` hues. This is the bright categorical
    set, selected per theme rather than flipped, with the measured CVD floors
    recorded in `tokens.css`. It is what the fund composition ring already used
    and what anything identifying a *security* uses now.
  - `SERIES_TONES` is the eight `--series-*` hues the strategies allocation
    rings use. Left exactly as it was. Merging the two would have repainted a
    shipped, separately validated surface to save one tuple.

**Past the palette, hues repeat, and the screen says so.** This codebase's
standing rule is that a palette has as many colours as were validated for it and
a ninth hue is never generated -- `charts._ring_tone` folds its remainder into a
neutral rather than inventing one. A chord diagram cannot fold, because every
holding is its own arc, so the honest answer is to cycle the validated ten and
disclose it. `repeats()` is what lets a caller say so. Colour is secondary
encoding on every surface here: each arc, dot and slice is also a labelled row
carrying its own ticker, so two holdings sharing a hue costs a reader nothing
they cannot recover from the legend, whereas an unvalidated eleventh hue costs
a reader who cannot distinguish it from the third.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

__all__ = [
    "CASH_TONE",
    "NEUTRAL_TONE",
    "SECURITY_SLOTS",
    "SECURITY_TONES",
    "SERIES_SLOTS",
    "SERIES_TONES",
    "named_set",
    "rank",
    "repeats",
    "security_tone",
    "security_tones",
    "tone_for",
]


#: How many holdings get a colour of their own on an identity surface. Ten,
#: because that is what the `--fund-*` family validates for: adjacent-pair CVD
#: separation and the normal-vision floor both hold across the ten in light and
#: in dark, and the measured all-pairs floors are recorded beside the tokens.
SECURITY_SLOTS = 10

#: The identity slots, in order. Declared in `tokens.css` under all three theme
#: scopes; `test_fund_chart.py` slices the sheet into those scopes and checks
#: every one of these is present in each.
SECURITY_TONES: tuple[str, ...] = tuple(
    f"var(--fund-{i + 1})" for i in range(SECURITY_SLOTS)
)

#: The strategies allocation palette, unchanged and separate. See the module
#: docstring for why these are not merged with the ten above.
SERIES_SLOTS = 8
SERIES_TONES: tuple[str, ...] = tuple(
    f"var(--series-{i + 1})" for i in range(SERIES_SLOTS)
)

#: A folded remainder, or a holding past the end of a palette that folds. Not a
#: faint step of a hue: `Other` is a bag of holdings rather than the next one.
NEUTRAL_TONE = "color-mix(in oklab, var(--ink-2) 34%, var(--surface))"

#: Cash is not a security and does not take a categorical hue. It reads as the
#: absence of a holding, which is what a recessive neutral says.
CASH_TONE = "var(--sunken)"


def rank(weights: Mapping[str, float] | Iterable[tuple[str, float]]) -> tuple[str, ...]:
    """Securities ordered for colour assignment: heaviest first, ties on key.

    The ordering that makes a colour stable. Magnitude, so a short is ranked by
    how much of the book it is rather than by its sign -- a hedge is not the
    least important line in the portfolio, and ordering by signed weight would
    put it last and give it the palette's tail.

    Ties break on the key so the answer never depends on dictionary order, which
    is the same rule `named_set` already used.
    """
    rows = weights.items() if isinstance(weights, Mapping) else weights
    peak: dict[str, float] = {}
    for key, weight in rows:
        try:
            value = abs(float(weight))
        except (TypeError, ValueError):
            value = 0.0
        if value > peak.get(key, float("-inf")):
            peak[key] = value
    return tuple(sorted(peak, key=lambda k: (-peak[k], k)))


def named_set(
    *portfolios: Iterable[tuple[str, float]], limit: int = SERIES_SLOTS
) -> tuple[str, ...]:
    """Which securities get their own colour, decided once for every ring.

    Ranked by the LARGEST weight a holding carries in any of the portfolios, so
    a security the optimiser moved into is named even though the provided book
    barely holds it -- and is therefore named on both rings rather than folded
    on one and drawn on the other.

    Ties break on the key so the answer does not depend on dictionary order.

    Moved here from `optimize/allocation.py` unchanged, including the signed
    comparison: for the allocation rings a short is genuinely folded rather than
    named, which is a different and deliberate choice from `rank`'s.
    """
    peak: dict[str, float] = {}
    for rows in portfolios:
        for key, weight in rows:
            if weight > peak.get(key, float("-inf")):
                peak[key] = weight
    ranked = sorted(peak, key=lambda k: (-peak[k], k))
    return tuple(ranked[:limit])


def tone_for(
    key: str,
    named: Sequence[str],
    *,
    tones: Sequence[str] = SERIES_TONES,
    fallback: str = NEUTRAL_TONE,
) -> str:
    """The colour this security wears, wherever it appears in this report.

    `fallback` for anything outside the named set, because a surface that folds
    its remainder wants the neutral rather than a hue nobody validated.
    """
    try:
        return tones[named.index(key)]
    except (ValueError, IndexError):
        return fallback


def security_tone(index: int) -> str:
    """The identity hue for the n-th security, cycling the validated ten.

    Cycling rather than folding, because the surfaces that call this draw one
    mark per holding and have nothing to fold into. See the module docstring:
    every such surface also carries a labelled legend row per mark, so a repeat
    is recoverable and an invented hue would not be.
    """
    if index < 0:
        index = 0
    return SECURITY_TONES[index % SECURITY_SLOTS]


def security_tones(keys: Sequence[str]) -> dict[str, str]:
    """A stable ticker-to-colour map for one identity surface.

    `keys` is taken in the order given and the caller is expected to have ranked
    it with `rank`, so the two surfaces that draw the same book -- the chord
    diagram and the scatter -- agree without either knowing about the other.

    A key repeated in `keys` keeps its first slot rather than taking a second.
    """
    out: dict[str, str] = {}
    for key in keys:
        if key not in out:
            out[key] = security_tone(len(out))
    return out


def repeats(count: int) -> bool:
    """Does an identity surface with this many securities reuse a hue?

    For the disclosure. A screen that cycles silently has told a reader two
    holdings are related when they are only eleven apart.
    """
    return count > SECURITY_SLOTS

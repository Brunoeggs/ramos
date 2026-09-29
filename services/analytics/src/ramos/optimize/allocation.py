"""Two allocations, drawn so the same security is the same colour in both.

The Strategies report puts the provided portfolio beside the optimised one, and
the only reason those two rings can be read together is that a holding keeps its
colour across them. That sounds like a styling detail and is not: optimisation
*reorders* weights, so a palette assigned by slice position repaints every
holding the moment the answer differs from the question, and a reader comparing
the two rings would be comparing colours that mean different things on each side.

So colour follows the **entity**, never its rank. The named set is decided once,
from both portfolios at once, and a security's slot is its position in that set.
Nothing here reads a ticker: the slot is an index, the palette is eight CSS
custom properties, and a portfolio of securities nobody has heard of is coloured
exactly as well as a portfolio of familiar ones.

**Eight named slices, then `Other`.** The palette is eight validated hues and a
ninth is not a generated one -- past eight, a categorical palette stops being
distinguishable and the honest move is to fold. The fold is decided from the
larger of a holding's two weights, so a security that matters in *either*
portfolio is named in *both*, and neither ring folds something the other draws.

**A negative weight is not a sector of a circle.** A ring cannot represent a
short, and the three ways to make it look as though it can -- taking the
magnitude, hiding the row, or renormalising the positives -- each report a
portfolio nobody holds. `drawable` is False instead and the screen shows the
table, which can carry a minus sign.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: How many holdings get a colour of their own. Eight, because that is how many
#: the categorical palette validates for -- adjacent-pair CVD separation and the
#: normal-vision floor both hold across the eight in light and dark, and a ninth
#: hue would have to be invented rather than chosen.
SERIES_SLOTS = 8

#: The slot tokens, in order. Declared in `tokens.css` under all three theme
#: scopes; a slot referenced here and missing there fails
#: `test_both_themes_define_every_token`, which is the intended guard.
SERIES_TONES: tuple[str, ...] = tuple(f"var(--series-{i + 1})" for i in range(SERIES_SLOTS))

#: Cash is not a security and does not take a categorical hue. It reads as the
#: absence of a holding, which is what a recessive neutral says.
CASH_TONE = "var(--sunken)"
CASH_KEY = "~cash"
CASH_LABEL = "Cash"

#: Everything past the eighth, as one recessive slice -- the same treatment the
#: fund ring already gives its remainder, so the two screens agree about what a
#: folded slice looks like.
OTHER_TONE = "color-mix(in oklab, var(--ink-2) 34%, var(--surface))"
OTHER_KEY = "~other"
OTHER_LABEL = "Other"

#: Below this a weight is dust from the solver's own zeroing rather than a
#: position, and drawing it produces a slice too thin to see under a label that
#: says nothing. Matched to the optimizer's `MINIMUM_WEIGHT`.
MINIMUM_DRAWN = 5e-5


@dataclass(frozen=True, slots=True)
class Wedge:
    """One arc. Shaped to what `charts.donut_chart` reads, plus its own tone."""

    key: str
    label: str
    weight: float
    tone: str
    is_other: bool = False
    is_cash: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "weight": self.weight,
            "is_other": self.is_other,
            "is_cash": self.is_cash,
        }


@dataclass(frozen=True, slots=True)
class PortfolioAllocation:
    """One ring: its arcs, what it could not draw, and whether it should be drawn."""

    label: str
    slices: tuple[Wedge, ...] = ()
    denominator: float = 1.0
    #: Holdings carrying a negative weight, with the weight. Never drawn, never
    #: dropped -- the table shows them and the ring is withheld entirely.
    negative: tuple[tuple[str, float], ...] = ()
    #: Holdings at zero, counted rather than listed: a portfolio the optimiser
    #: emptied has a great many of them and naming each is noise.
    zeroed: int = 0

    @property
    def drawable(self) -> bool:
        """Whether a ring represents this portfolio honestly."""
        return bool(self.slices) and not self.negative

    @property
    def available(self) -> bool:
        return bool(self.slices)

    @property
    def drawn(self) -> float:
        return math.fsum(s.weight for s in self.slices)

    @property
    def shortfall(self) -> float:
        """What `donut_chart` leaves as bare track. Zero for a whole portfolio."""
        return max(0.0, self.denominator - self.drawn)

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "denominator": self.denominator,
            "drawable": self.drawable,
            "slices": [s.as_dict() for s in self.slices],
            "negative": [{"label": k, "weight": w} for k, w in self.negative],
            "zeroed": self.zeroed,
        }


def named_set(
    *portfolios: Iterable[tuple[str, float]], limit: int = SERIES_SLOTS
) -> tuple[str, ...]:
    """Which securities get their own colour, decided once for every ring.

    Ranked by the LARGEST weight a holding carries in any of the portfolios, so
    a security the optimiser moved into is named even though the provided book
    barely holds it -- and is therefore named on both rings rather than folded
    on one and drawn on the other.

    Ties break on the key so the answer does not depend on dictionary order.
    """
    peak: dict[str, float] = {}
    for rows in portfolios:
        for key, weight in rows:
            if weight > peak.get(key, float("-inf")):
                peak[key] = weight
    ranked = sorted(peak, key=lambda k: (-peak[k], k))
    return tuple(ranked[:limit])


def tone_for(key: str, named: Sequence[str]) -> str:
    """The colour this security wears, wherever it appears in this report."""
    try:
        return SERIES_TONES[named.index(key)]
    except (ValueError, IndexError):
        return OTHER_TONE


def allocate(
    label: str,
    rows: Sequence[tuple[str, str, float]],
    *,
    named: Sequence[str],
    cash_weight: float = 0.0,
) -> PortfolioAllocation:
    """One portfolio's ring. `rows` is `(key, display label, weight)`.

    Weights arrive at full precision and stay there: rounding happens when a
    figure is printed, never before a sweep is computed. A ring drawn from
    display percentages is a ring whose arcs do not add up to its own legend.
    """
    negative: list[tuple[str, float]] = []
    zeroed = 0
    drawn: list[Wedge] = []
    folded = 0.0

    for key, display, weight in rows:
        if not math.isfinite(weight):
            continue
        if weight < 0.0:
            negative.append((display, weight))
            continue
        if weight < MINIMUM_DRAWN:
            zeroed += 1
            continue
        if key in named:
            drawn.append(
                Wedge(key=key, label=display, weight=weight, tone=tone_for(key, named))
            )
        else:
            folded += weight

    # Largest first, so the ring reads outward from its biggest commitment and
    # the two rings open the same way.
    drawn.sort(key=lambda w: (-w.weight, w.label))

    if folded > MINIMUM_DRAWN:
        drawn.append(
            Wedge(
                key=OTHER_KEY,
                label=OTHER_LABEL,
                weight=folded,
                tone=OTHER_TONE,
                is_other=True,
            )
        )

    # Cash is its own slice, never absorbed. A book holding 12% cash and a book
    # fully invested are different portfolios, and a ring that renormalises the
    # securities to a whole shows them as the same one.
    if cash_weight > MINIMUM_DRAWN:
        drawn.append(
            Wedge(
                key=CASH_KEY,
                label=CASH_LABEL,
                weight=cash_weight,
                tone=CASH_TONE,
                is_cash=True,
            )
        )
    elif cash_weight < -MINIMUM_DRAWN:
        negative.append((CASH_LABEL, cash_weight))

    total = math.fsum(w.weight for w in drawn)
    return PortfolioAllocation(
        label=label,
        slices=tuple(drawn),
        # The ring is the portfolio, so it closes at one -- unless the weights
        # themselves exceed it, in which case the arcs are drawn against their
        # own total rather than shrunk below their stated share.
        denominator=max(1.0, total) if total > 0.0 else 1.0,
        negative=tuple(negative),
        zeroed=zeroed,
    )


def pair(
    provided: Sequence[tuple[str, str, float]],
    optimized: Sequence[tuple[str, str, float]] | None,
    *,
    provided_label: str,
    optimized_label: str,
    provided_cash: float = 0.0,
    optimized_cash: float = 0.0,
) -> tuple[PortfolioAllocation, PortfolioAllocation | None]:
    """Both rings, sharing one naming and therefore one colour assignment."""
    sets: list[Iterable[tuple[str, float]]] = [[(k, w) for k, _, w in provided]]
    if optimized is not None:
        sets.append([(k, w) for k, _, w in optimized])
    named = named_set(*sets)
    left = allocate(provided_label, provided, named=named, cash_weight=provided_cash)
    right = (
        allocate(optimized_label, optimized, named=named, cash_weight=optimized_cash)
        if optimized is not None
        else None
    )
    return left, right


def legend_rows(allocation: PortfolioAllocation) -> tuple[Mapping[str, Any], ...]:
    """The allocation as plain rows, for a table that needs no colour at all.

    The ring is never the only carrier: three of the eight slots sit below 3:1
    against the light surface, which is permitted precisely because every slice
    is also a labelled row with its own percentage. Remove this and the palette
    stops being compliant.
    """
    return tuple(
        {"key": s.key, "label": s.label, "weight": s.weight, "tone": s.tone}
        for s in allocation.slices
    )

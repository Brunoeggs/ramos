"""Geometry for the correlation ribbon diagram.

Pure and I/O-free. It turns an already-built correlation matrix and a weight
vector into arc and curve coordinates, and it decides nothing else: no
correlation is computed here, no pair is ranked here (`risk.pairs` does that), and
no colour is chosen here beyond a tone name the stylesheet resolves.

This lives in `ramos/cockpit/` rather than `ramos/api/` for the reason
`cockpit/scale.py` does: trigonometry is arithmetic, and `api/` is a presentation
layer that is not allowed any. It lives here rather than in `ramos/risk/` because
a circle radius is not a risk concept.

**What the picture encodes, and what it must not be read as saying.**

* A perimeter arc is one holding, and its *length is the holding's gross weight*.
  Gross, so a short leg occupies the room it actually takes up in the book. The
  perimeter therefore reads as the portfolio, and two arcs of equal length are two
  equal positions.
* An interior ribbon is one pair. Its *width is materiality* — `|rho| x` the two
  gross weights — and its *tone is the sign of the correlation*. Width was the
  hard choice: encoding `|rho|` alone draws a 0.99 correlation between two 0.4%
  holdings as the loudest thing on the screen, which is arithmetically true and
  practically a lie about where this book's risk comes from.
* Nothing here is causal. Two securities moving together is not one of them moving
  the other, and the screen says so in those words. A ribbon is a measured
  co-movement over one stated window.

**Two silent-failure guards.**

`correlation_matrix` gives a security that never moved a diagonal of zero rather
than one, so an unmeasurable holding's pairs all read `0.0`. Drawn without a
guard, a security that has not traded becomes the widest offsetting ribbon in the
book. `risk.pairs.measurable` is the single detector, used here too, and an
excluded holding is *reported* rather than dropped.

Ribbons are capped. Thirty holdings is 435 pairs and the picture becomes a solid
disc that answers nothing. `MAX_RIBBONS` keeps the most material and `Chord.hidden`
carries how many were left out, so the screen can say so instead of presenting a
truncated drawing as the whole of it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from ramos.risk import pairs as pairing
from ramos.risk.matrix import RiskMatrix

#: The square viewBox the diagram is drawn in. A round number so the coordinates
#: in the emitted markup are readable when somebody inspects the page.
SIZE = 320.0
CENTRE = SIZE / 2.0
#: Mid-line of the perimeter band. The band is drawn as a stroked arc rather than
#: an annulus path, so this is a radius and `BAND` is a stroke width.
RADIUS = 132.0
BAND = 13.0
#: Where a ribbon meets the perimeter: just inside the band, so a curve appears to
#: spring from under the arc rather than to cross it.
INNER = RADIUS - BAND / 2.0 - 2.0

#: Angular gap between two neighbouring arcs, in degrees. Without it, a book of
#: eight equal holdings draws one continuous ring and stops being eight things.
GAP_DEGREES = 2.2

#: How far a ribbon bows toward the centre. 0 is a straight chord, 1 passes
#: through the middle. 0.82 keeps the bundle open enough to follow one curve
#: across a crowded diagram — chosen by looking at it, which is the only way.
BOW = 0.82

#: The most ribbons drawn. Above this the picture stops being readable, and a
#: drawing that has quietly dropped four hundred pairs is worse than one that says
#: it kept the top forty-five.
MAX_RIBBONS = 45

#: The most arcs drawn on the perimeter.
#:
#: Ribbons were capped from the start and segments were not, which review caught
#: and which was worse than the omission looks. `gaps = GAP_DEGREES * len(keep)`,
#: so at 164 measurable holdings `span` reaches zero and beyond it goes negative:
#: every arc gets a negative width, `end` falls below `start`, the large-arc flag
#: is computed from a wrapped angle, and every ribbon anchors to a hub placed at
#: the wrong point. Nothing raises. The diagram simply stops representing the
#: portfolio, with no `why` and no `hidden` count to say so — the exact silent
#: failure the ribbon cap exists to avoid, on the axis nobody capped.
#:
#: Thirty is well under the arithmetic limit and is also about where a perimeter
#: of arcs stops being readable. Above it the largest thirty are drawn and the
#: rest are reported, in words, on the screen.
MAX_SEGMENTS = 30

#: Ribbon stroke width at zero and full materiality. The floor is not zero: a
#: hairline is a real pair, and a zero-width curve is an absent one.
MIN_WIDTH = 0.7
MAX_WIDTH = 7.0


@dataclass(frozen=True, slots=True)
class Segment:
    """One holding's arc on the perimeter."""

    ticker: str
    weight: float
    share: float
    start: float
    end: float
    path: str
    #: Where this holding's ribbons attach.
    hub_x: float
    hub_y: float
    #: `short` when the position is negative. The stylesheet draws it differently
    #: because a short is not a small long.
    tone: str

    @property
    def mid(self) -> float:
        return (self.start + self.end) / 2.0


@dataclass(frozen=True, slots=True)
class Ribbon:
    """One pair's curve."""

    a: str
    b: str
    correlation: float
    materiality: float
    width: float
    path: str
    #: `link` for positive correlation, `offset` for negative. Two names rather
    #: than a good/bad pair, because neither is a verdict.
    tone: str
    #: 0..1, for the stylesheet's opacity ramp. Separate from width so a wide
    #: faint ribbon and a narrow strong one are both expressible.
    strength: float


@dataclass(frozen=True, slots=True)
class Chord:
    """Everything the view needs, and an honest account of what is not drawn."""

    segments: tuple[Segment, ...] = ()
    ribbons: tuple[Ribbon, ...] = ()
    #: Measurable pairs that exist and were not drawn, because of `MAX_RIBBONS`.
    hidden: int = 0
    total_pairs: int = 0
    #: Measurable holdings not given an arc, because of `MAX_SEGMENTS`, and their
    #: combined gross weight. Reported so the screen can say what the perimeter
    #: leaves out rather than presenting a partial circle as the whole book.
    hidden_holdings: tuple[str, ...] = ()
    hidden_weight: float = 0.0
    #: Holdings excluded because their correlation row carries no information.
    unmeasurable: tuple[str, ...] = ()
    size: float = SIZE
    available: bool = False
    why: str = ""

    @property
    def drawn(self) -> int:
        return len(self.ribbons)


def _point(radius: float, degrees: float) -> tuple[float, float]:
    """Cartesian point on a circle, with 0 degrees at the top, going clockwise.

    Top-and-clockwise rather than the mathematical convention because the reading
    order of everything else on the screen is top-and-clockwise, and a diagram
    whose first holding starts at three o'clock going anticlockwise makes a reader
    hunt for where the list begins.
    """
    theta = math.radians(degrees - 90.0)
    return (
        CENTRE + radius * math.cos(theta),
        CENTRE + radius * math.sin(theta),
    )


def _arc(radius: float, start: float, end: float) -> str:
    x0, y0 = _point(radius, start)
    x1, y1 = _point(radius, end)
    large = 1 if (end - start) % 360.0 > 180.0 else 0
    return (
        f"M {x0:.2f} {y0:.2f} A {radius:.2f} {radius:.2f} 0 {large} 1 "
        f"{x1:.2f} {y1:.2f}"
    )


def _curve(ax: float, ay: float, bx: float, by: float) -> str:
    """A quadratic bow from one hub to another, pulled toward the centre."""
    cx = CENTRE + (((ax + bx) / 2.0) - CENTRE) * (1.0 - BOW)
    cy = CENTRE + (((ay + by) / 2.0) - CENTRE) * (1.0 - BOW)
    return f"M {ax:.2f} {ay:.2f} Q {cx:.2f} {cy:.2f} {bx:.2f} {by:.2f}"


def build(
    matrix: RiskMatrix | None,
    weights: dict[str, float],
    *,
    max_ribbons: int = MAX_RIBBONS,
    max_segments: int = MAX_SEGMENTS,
) -> Chord:
    """Lay out one diagram, or return an unavailable one carrying the reason.

    `weights` are signed NAV fractions, as everything else in this system speaks
    them. Arc length uses the absolute value; `Segment.tone` keeps the sign.
    """
    if matrix is None or not matrix.tickers:
        return Chord(
            why=(
                "This book has no correlation matrix, so there is nothing to "
                "draw. The risk screen states why."
            )
        )

    keep = pairing.measurable(matrix)
    skipped = pairing.unmeasurable(matrix)
    if len(keep) < 2:
        return Chord(
            unmeasurable=skipped,
            why=(
                "Fewer than two of this book's holdings have a measurable "
                "correlation over this window, so there is no relationship to "
                "draw."
            ),
        )

    gross = {t: abs(float(weights.get(t, 0.0))) for t in keep}
    total = sum(gross.values())
    if total <= 0.0:
        return Chord(
            unmeasurable=skipped,
            why=(
                "Every measurable holding in this book carries zero weight, so "
                "there is no perimeter to draw."
            ),
        )

    # The largest holdings get the arcs. Sorted by gross weight so the perimeter
    # shows the book's actual concentration, then re-sorted alphabetically so the
    # arcs go round in the same order as every ticker list on the screen.
    dropped: tuple[str, ...] = ()
    dropped_weight = 0.0
    if max_segments > 0 and len(keep) > max_segments:
        ranked_by_weight = sorted(keep, key=lambda t: (-gross[t], t))
        kept = set(ranked_by_weight[:max_segments])
        dropped = tuple(sorted(t for t in keep if t not in kept))
        dropped_weight = sum(gross[t] for t in dropped)
        keep = tuple(t for t in keep if t in kept)
        # The perimeter is now a proportion of what it draws, not of the book.
        # Recomputed rather than left as the old total, because arcs summing to
        # less than the circle would read as cash the book does not hold.
        total = sum(gross[t] for t in keep)
        if total <= 0.0:
            return Chord(
                unmeasurable=skipped,
                hidden_holdings=dropped,
                hidden_weight=dropped_weight,
                why=(
                    "The largest measurable holdings in this book all carry zero "
                    "weight, so there is no perimeter to draw."
                ),
            )

    # Arc length is gross weight; the gaps are taken out of the circle before the
    # weights are laid out, so the arcs are proportional to each other rather than
    # to a circle the gaps have already eaten into unevenly.
    gaps = GAP_DEGREES * len(keep)
    span = 360.0 - gaps
    segments: list[Segment] = []
    cursor = GAP_DEGREES / 2.0
    for ticker in keep:
        share = gross[ticker] / total
        width = span * share
        start, end = cursor, cursor + width
        hub_x, hub_y = _point(INNER, (start + end) / 2.0)
        segments.append(
            Segment(
                ticker=ticker,
                weight=float(weights.get(ticker, 0.0)),
                share=share,
                start=start,
                end=end,
                path=_arc(RADIUS, start, end),
                hub_x=hub_x,
                hub_y=hub_y,
                tone="short" if float(weights.get(ticker, 0.0)) < 0.0 else "long",
            )
        )
        cursor = end + GAP_DEGREES

    hub = {s.ticker: (s.hub_x, s.hub_y) for s in segments}
    # Only pairs between holdings that got an arc. Without this, `hidden` would
    # count pairs the existing hub guard silently skipped and the caption would
    # report a number that did not match the drawing.
    order = tuple(
        p
        for p in pairing.ranked(matrix, weights, by="material")
        if p.a in hub and p.b in hub
    )
    top = order[:max_ribbons] if max_ribbons > 0 else order
    peak = max((p.materiality for p in top), default=0.0)

    ribbons: list[Ribbon] = []
    for p in top:
        if p.a not in hub or p.b not in hub:
            continue
        ax, ay = hub[p.a]
        bx, by = hub[p.b]
        # Materiality is a product of two weights, so it is heavily skewed: a
        # linear width ramp draws every pair but the largest as a hairline. The
        # square root spreads the middle of the range where the reading happens.
        rel = math.sqrt(p.materiality / peak) if peak > 0.0 else 0.0
        ribbons.append(
            Ribbon(
                a=p.a,
                b=p.b,
                correlation=p.correlation,
                materiality=p.materiality,
                width=MIN_WIDTH + (MAX_WIDTH - MIN_WIDTH) * rel,
                path=_curve(ax, ay, bx, by),
                tone="offset" if p.correlation < 0.0 else "link",
                strength=min(1.0, abs(p.correlation)),
            )
        )

    # Widest last, so the strongest relationships are painted over the faint ones
    # rather than under them. SVG has no z-index; paint order is the whole of it.
    ribbons.sort(key=lambda r: r.width)

    return Chord(
        segments=tuple(segments),
        ribbons=tuple(ribbons),
        hidden=max(0, len(order) - len(ribbons)),
        total_pairs=len(order),
        unmeasurable=skipped,
        hidden_holdings=dropped,
        hidden_weight=dropped_weight,
        available=True,
    )

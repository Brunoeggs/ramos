"""Names and positions for the Phase 5 scale's anchors, so the axis can be drawn.

`alignment.scale.ANCHORS` carries `(downside, score)` pairs and no names. The
recognizable books they were chosen to represent are written in that module's
comment, and a labelled axis needs them as data.

They are keyed here on the anchor's own downside value. An anchor this map does
not recognize is drawn as an unlabelled tick rather than a guessed one, so adding
an anchor upstream cannot silently mislabel the axis. And the positions come from
`score_for_downside`, not from a copy of the curve, so the tick a reader sees at
40 is at 40 because the scoring function put it there.

The axis is linear in **score**, not in downside. The curve is deliberately
uneven in downside terms — steepest between a 60/40 and a concentrated equity
book — and a downside-linear axis would crowd every recognizable portfolio into
its left quarter.
"""

from __future__ import annotations

from dataclasses import dataclass

from ramos.alignment.scale import ANCHORS, score_for_downside

#: The recognizable book at each anchor, keyed on its six-month 95% downside.
ANCHOR_LABELS: dict[float, str] = {
    0.00: "Cash",
    0.05: "Short bonds",
    0.14: "60/40",
    0.22: "Broad equity",
    0.32: "Growth equity",
    0.45: "One large cap",
    0.65: "One volatile name",
    1.00: "3x leveraged",
}

#: The anchors whose labels are drawn on a compact axis. All eight ticks are
#: drawn; labelling all eight is unreadable under about 600 pixels, so four
#: carry text and the rest are ticks a reader can still see are there.
MAJOR: frozenset[float] = frozenset({0.00, 0.14, 0.22, 1.00})

SCORE_MIN = 1
SCORE_MAX = 99


@dataclass(frozen=True, slots=True)
class Anchor:
    """One tick on the risk axis."""

    downside: float
    score: int
    label: str
    major: bool

    @property
    def offset(self) -> float:
        """Where the tick sits, as a percentage of the axis width."""
        return position(self.score)


def position(score: float) -> float:
    """A score's position along the axis, as a percentage from the left.

    Clamped, so a score outside the scale cannot place a mark outside the track.
    """
    span = SCORE_MAX - SCORE_MIN
    clamped = max(float(SCORE_MIN), min(float(SCORE_MAX), float(score)))
    return (clamped - SCORE_MIN) / span * 100.0


def axis() -> tuple[Anchor, ...]:
    """The whole axis, ascending. Built from the scoring function every time."""
    return tuple(
        Anchor(
            downside=float(downside),
            score=score_for_downside(float(downside)),
            label=ANCHOR_LABELS.get(float(downside), ""),
            major=float(downside) in MAJOR,
        )
        for downside, _score in ANCHORS
    )


__all__ = ["ANCHOR_LABELS", "Anchor", "MAJOR", "SCORE_MAX", "SCORE_MIN", "axis", "position"]

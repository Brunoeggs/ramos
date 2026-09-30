"""Modeled full-portfolio stress: today's book against a historical environment.

Pure and I/O-free, like every other module in this package. Orchestration is
`pipeline.scenarios.modeled_stress`.

**This is not a historical replay and must never be shown as one.** A replay says
what a composition *did*, from observed prices, and refuses below
`MINIMUM_GROSS_COVERAGE` because a third of a book is not a stand-in for the
book. That refusal is correct, it is unchanged, and nothing here weakens it.

What it does not answer is the question a portfolio manager actually has about a
book holding securities that did not exist in 2008: *how might what I hold now
behave in an environment like that one?* That question has an answer, it is a
modeled one, and the two must be different products on the screen because they
are different claims.

    Historical Replay         observed prices, this composition, that window
    Modeled Stress            current weights, measured sensitivities, that
                              window's measured market move

**The methodology, exactly.**

  1. The scenario's market move is the BENCHMARK'S OWN OBSERVED total return
     over the window -- `replay_benchmark`, the same Phase 2 path every other
     benchmark figure goes through. It is measured, not assumed, and not taken
     from the registry's rationale text, which records a close-to-close index
     move and is a different quantity.
  2. A holding with real stored history over the window keeps it. Its move is
     its own compounded return over those sessions -- OBSERVED, and it enters
     the model unchanged.
  3. A holding without that history is estimated as `beta * market_move`, where
     beta is Phase 4's own regression of that security against the benchmark
     over its REAL post-inception history. A 2024 listing has three years of
     actual observations; that is what is used. No price is invented for 2008
     and no predecessor history is spliced.
  4. A holding whose beta cannot be estimated is UNAVAILABLE. Never zero -- zero
     asserts it is uncorrelated with the market, which is a strong claim and
     usually a false one.

**Current weights are preserved and nothing is renormalized.** The weight vector
is the one the book carries today, taken straight off the `RiskState`, and an
unavailable holding keeps its weight and contributes nothing. That is the whole
difference between this and the thing it must not become: dropping the
unavailable holdings and rescaling the rest to one would report a different
portfolio's modeled outcome under this portfolio's name, which is the failure
`Coverage` was built to make visible in the first place.

**So the impact is a partial sum, and it says so.** `represented_share` is how
much of the book the figure speaks for. A reader must be able to see that a
-31% impact covering 97% of gross exposure is a different statement from one
covering 64%.

The residual limitation, stated rather than buried: a single-factor beta model
holds idiosyncratic risk at zero, so this says what each holding does ON AVERAGE
for a market move of that size. A real outcome differs by exactly the
idiosyncratic part, which Phase 4 measures separately and which is larger in a
crisis than in the sample the beta was fitted on. This is a lens, not a forecast.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any

from ramos.scenarios.types import MoveSource, ScenarioStatus, SecurityMove

__all__ = [
    "RECONCILIATION_TOLERANCE",
    "ModeledStress",
    "StressProvenance",
    "StressedHolding",
    "provenance_of",
    "summarise",
]

#: How far the four exposure shares may drift from one before they are refused.
RECONCILIATION_TOLERANCE = 1e-9

#: How much of the scenario window a holding's own stored history must cover
#: before its return counts as OBSERVED rather than being estimated.
#:
#: **This exists because the obvious version of the observed pass was wrong, and
#: three reviewers found it independently.** `Coverage` marks a holding covered
#: if it has even one stored bar inside the window -- correct for its own
#: purpose, which is deciding whether a replay can speak for the book at all --
#: and the return pass then intersects the calendars of everything covered. So a
#: fund that listed two months before the window closed would drag every other
#: holding's "observed" return down to those two months, and the result was
#: summed beside modeled holdings carrying the benchmark's move over the WHOLE
#: window and labelled "real stored prices over this window".
#:
#: 0.95 rather than 1.0: a vendor gap of a few sessions in an eighteen-month
#: window does not stop a holding's return describing that window, and demanding
#: every session would push sound holdings onto the beta path for no gain.
OBSERVED_SESSION_FLOOR = 0.95


class StressProvenance(str, Enum):
    """Where one holding's stressed move came from.

    The brief's own three words, and they are deliberately NOT `MoveSource`'s.
    That enum's `DIRECT` means "the user specified this move" in an immediate
    shock, which is an ASSUMED claim; here the same branch carries a MEASURED
    one. Reusing the word would tell a reader the 2008 return of a holding that
    existed in 2008 was something somebody typed.
    """

    #: Real stored prices over the scenario window. It happened.
    OBSERVED = "observed"
    #: Estimated from this security's own measured sensitivity. It did not
    #: happen, and the screen has to say so.
    MODELED = "modeled"
    #: Neither available. Keeps its weight, contributes nothing, is named.
    UNAVAILABLE = "unavailable"


#: How `shock.propagate_market_beta`'s vocabulary maps onto this one.
#:
#: The arithmetic is reused and the words are not, for the reason on
#: `StressProvenance`. `UNCHANGED` cannot occur on this path -- nothing here
#: holds a security still -- and is mapped to UNAVAILABLE rather than being
#: allowed to fall through to a default, because a silent default is how an
#: unhandled source would come to read as a measured zero.
_FROM_MOVE_SOURCE = {
    MoveSource.DIRECT: StressProvenance.OBSERVED,
    MoveSource.PROPAGATED: StressProvenance.MODELED,
    MoveSource.UNAVAILABLE: StressProvenance.UNAVAILABLE,
    MoveSource.UNCHANGED: StressProvenance.UNAVAILABLE,
}


def provenance_of(move: SecurityMove) -> StressProvenance:
    """One propagated move's provenance, in this module's vocabulary."""
    return _FROM_MOVE_SOURCE.get(move.source, StressProvenance.UNAVAILABLE)


@dataclass(frozen=True, slots=True)
class StressedHolding:
    """One holding's modeled response, and the basis for claiming it."""

    ticker: str
    #: The weight the book carries TODAY. Never rescaled.
    weight: float
    move: float | None
    contribution: float | None
    provenance: StressProvenance
    #: The beta that produced a modeled move. `None` for an observed one, which
    #: needed no coefficient.
    coefficient: float | None = None
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight": self.weight,
            "move": self.move,
            "contribution": self.contribution,
            "provenance": self.provenance.value,
            "coefficient": self.coefficient,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class ModeledStress:
    """Today's portfolio against a historical environment. **Modeled.**

    Deliberately a different type from `HistoricalReplay`, with no `path`, no
    `max_drawdown` and no `worst_day`. Those are things observed history can
    tell you and a single-factor estimate of a window's total move cannot, so
    there is nowhere here to write one -- the same structural separation Phase 6
    already uses to stop a covariance stress acquiring a loss.
    """

    scenario_key: str
    scenario_name: str
    start: date | None = None
    end: date | None = None

    #: The benchmark whose measured move drives the model, and that move.
    benchmark_label: str = ""
    market_move: float | None = None

    holdings: tuple[StressedHolding, ...] = ()
    #: Sum of `weight * move` over observed and modeled holdings. A PARTIAL sum
    #: whenever anything is unavailable, which `represented_share` quantifies.
    impact: float | None = None

    #: How many holdings the BOOK has, counted independently of `holdings`.
    #:
    #: The reconciliation's second term, and the reason it is not decorative.
    #: `reconciles` compared three shares that are all computed from one tuple by
    #: dividing by that tuple's own total -- so they summed to one for ANY input,
    #: including a book half of whose holdings had been dropped before it got
    #: here. A guard that cannot fail is worse than no guard, because it reads as
    #: one. Counted from the portfolio draft, which is the authority on what the
    #: book contains.
    book_holdings: int = 0

    #: The window the OBSERVED returns actually cover, which is not always the
    #: scenario's own. Carried so the screen can say so rather than implying the
    #: two are the same.
    observed_start: date | None = None
    observed_end: date | None = None
    observed_sessions: int = 0

    #: Shares of GROSS exposure. Gross for the reason `Coverage` uses it: a
    #: long/short book can be fully covered on net while most of its risk is
    #: missing.
    direct_share: float = 0.0
    modeled_share: float = 0.0
    unavailable_share: float = 0.0
    cash_weight: float = 0.0

    status: ScenarioStatus = ScenarioStatus.INSUFFICIENT_HISTORY
    note: str = ""
    warnings: tuple[str, ...] = ()

    @property
    def represented_share(self) -> float:
        """How much of the book the impact figure actually speaks for."""
        return self.direct_share + self.modeled_share

    @property
    def reconciles(self) -> bool:
        """Do the three shares account for the whole book?

        The invariant the screen's percentages rest on, and it has TWO terms
        because the first one alone could not fail.

        The shares summing to one is necessary and says almost nothing: they are
        three slices of one tuple divided by that tuple's own total, so they sum
        to one whether or not the tuple is the whole book. The second term is
        what makes this a measurement -- the holdings accounted for here have to
        be as many as the book actually has, counted from the draft rather than
        from the same list being checked.
        """
        total = self.direct_share + self.modeled_share + self.unavailable_share
        if not self.holdings:
            return total == 0.0 and self.book_holdings == 0
        if abs(total - 1.0) > RECONCILIATION_TOLERANCE:
            return False
        # An independent count, or nothing to check against. Zero is treated as
        # "not supplied" rather than as "an empty book", because a caller that
        # forgot to set it must not thereby pass.
        return self.book_holdings > 0 and len(self.holdings) == self.book_holdings

    @property
    def available(self) -> bool:
        return self.status in (
            ScenarioStatus.AVAILABLE,
            ScenarioStatus.PARTIAL_COVERAGE,
        )

    def by_provenance(self, kind: StressProvenance) -> tuple[StressedHolding, ...]:
        return tuple(h for h in self.holdings if h.provenance is kind)

    def as_dict(self) -> dict[str, Any]:
        return {
            "scenario_key": self.scenario_key,
            "scenario_name": self.scenario_name,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "benchmark_label": self.benchmark_label,
            "market_move": self.market_move,
            "holdings": [h.as_dict() for h in self.holdings],
            "impact": self.impact,
            "book_holdings": self.book_holdings,
            "observed_start": (
                self.observed_start.isoformat() if self.observed_start else None
            ),
            "observed_end": (
                self.observed_end.isoformat() if self.observed_end else None
            ),
            "observed_sessions": self.observed_sessions,
            "direct_share": self.direct_share,
            "modeled_share": self.modeled_share,
            "unavailable_share": self.unavailable_share,
            "represented_share": self.represented_share,
            "cash_weight": self.cash_weight,
            "reconciles": self.reconciles,
            "status": self.status.value,
            "note": self.note,
            "warnings": list(self.warnings),
            #: Said in the payload as well as on the screen, so an API consumer
            #: cannot read these as observed history either.
            "evidence": "modeled",
        }


def summarise(
    holdings: tuple[StressedHolding, ...],
) -> tuple[float | None, float, float, float]:
    """`(impact, direct_share, modeled_share, unavailable_share)`.

    Shares are of GROSS exposure and are computed from the weights the book
    carries today. Nothing is renormalized: the denominator is the whole book's
    gross weight, so an unavailable holding reduces the represented share rather
    than quietly inflating everyone else's.

    `impact` is `None` when nothing could be placed at all, which is a different
    statement from an impact of zero and renders differently.
    """
    gross = math.fsum(abs(h.weight) for h in holdings)
    if gross <= 0.0:
        return None, 0.0, 0.0, 0.0

    def share(kind: StressProvenance) -> float:
        return (
            math.fsum(abs(h.weight) for h in holdings if h.provenance is kind) / gross
        )

    direct = share(StressProvenance.OBSERVED)
    modeled = share(StressProvenance.MODELED)
    unavailable = share(StressProvenance.UNAVAILABLE)

    placed = [h for h in holdings if h.contribution is not None]
    impact = math.fsum(h.contribution for h in placed) if placed else None
    return impact, direct, modeled, unavailable

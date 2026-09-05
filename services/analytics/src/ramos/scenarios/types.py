"""Scenario kinds, evidence, statuses, and the three result types.

**The distinction this module exists to enforce.** A scenario result is one of
three fundamentally different kinds of claim, and they must never blend:

- `HistoricalReplay` — *observed*. Actual returns, from the Phase 0 spine, run
  through the Phase 2 engine. "This composition would have fallen 44% between
  these dates" is a measurement, subject to the caveats about what the book
  actually held then.
- `ImmediateShock` — *assumed*, and possibly *modeled*. A user says NVDA falls
  20%; that leg is an assumption, exactly as supplied. Anything the model then
  says about AMD is a conditional estimate, and is labelled as one per security.
- `RiskStress` — *modeled*, and about **risk only**. Doubling volatility or
  collapsing diversification changes what the book could do, not what it did.

The separation is structural rather than a display convention. `RiskStress` has
no field in which a portfolio loss could be written, so the most tempting error in
this phase — turning a raised covariance into an invented negative return — is not
something a caller can express. Likewise `HistoricalReplay` has no propagation
block and `ImmediateShock` has no wealth path: an instantaneous shock has no
history to draw, and fabricating one would be a chart of nothing.

Every result carries an `evidence` stamp and its own methodology fingerprint, so
the payload says what kind of claim it is without the screen having to remember.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from types import MappingProxyType
from typing import Any

#: Bumped when the scenario registry's windows or membership change meaning.
REGISTRY_VERSION = "2026.1"
#: Bumped when the direct-shock or propagation arithmetic changes.
SHOCK_MODEL_VERSION = "2026.1"
#: Bumped when the volatility or correlation stress transformation changes.
STRESS_MODEL_VERSION = "2026.1"


class ScenarioKind(str, Enum):
    """What sort of question the scenario asks."""

    #: Actual measured history over a named window.
    HISTORICAL_REPLAY = "historical_replay"
    #: An instantaneous hypothetical price move, optionally propagated.
    IMMEDIATE_SHOCK = "immediate_shock"
    #: A change to the risk model's own assumptions.
    RISK_STRESS = "risk_stress"


class Evidence(str, Enum):
    """Where a number came from. The single most important label in Phase 6.

    Kept separate from `ScenarioKind` because one shock result carries moves of
    more than one evidence type: the leg the user specified is `ASSUMED`, and
    every leg the model inferred from it is `MODELED`. A screen that shows those
    identically has told the reader the model's guess is their input.
    """

    #: Measured from stored history.
    OBSERVED = "observed"
    #: Supplied by the user as a counterfactual. Exact, but not a prediction.
    ASSUMED = "assumed"
    #: Estimated by a model from an assumption.
    MODELED = "modeled"


class MoveSource(str, Enum):
    """Why one security moved, per security."""

    DIRECT = "direct"
    PROPAGATED = "propagated"
    UNCHANGED = "unchanged"
    UNAVAILABLE = "unavailable"


class PropagationModel(str, Enum):
    """Which documented model estimated the unspecified securities.

    A scenario names exactly one. They are alternative lenses on the same
    question and mixing them within one result would produce a set of moves with
    no single meaning — see §5 of the methodology.
    """

    #: Nothing propagates. Only the named securities move.
    NONE = "none"
    #: `E[r_U | r_S] = Sigma_US Sigma_SS^-1 r_S`, the multivariate conditional mean.
    CONDITIONAL_COVARIANCE = "conditional_covariance_v1"
    #: `r_i = beta_i * market`, from Phase 4's per-security regressions.
    MARKET_BETA = "market_beta_v1"


class ScenarioStatus(str, Enum):
    """Whether a scenario produced a usable answer, and if not why not."""

    AVAILABLE = "available"
    #: Some holdings lack history for the window; a covered-sleeve result is given.
    PARTIAL_COVERAGE = "partial_coverage"
    #: Too little of the book is covered for the result to mean anything.
    INSUFFICIENT_COVERAGE = "insufficient_coverage"
    #: No usable history at all over the requested window.
    INSUFFICIENT_HISTORY = "insufficient_history"
    #: The shocked set is collinear; the conditional system cannot be solved.
    ILL_CONDITIONED = "ill_conditioned"
    #: The stressed matrix is not a valid covariance/correlation matrix.
    INVALID_MATRIX = "invalid_matrix"
    #: The scenario definition itself is malformed (bad shock, unknown ticker).
    INVALID_SCENARIO = "invalid_scenario"
    #: A named security is not in this portfolio or has no risk model entry.
    MISSING_SECURITY = "missing_security"
    #: The question cannot be asked of this project's data at all.
    UNSUPPORTED = "unsupported"
    #: Something raised.
    ENGINE_ERROR = "engine_error"

    @property
    def usable(self) -> bool:
        """Whether a number may be read off this result."""
        return self in (ScenarioStatus.AVAILABLE, ScenarioStatus.PARTIAL_COVERAGE)


# ============================================================== coverage policy

#: Below this share of gross exposure a historical replay reports no figure.
#:
#: Set on gross rather than net, and set here rather than at a round 50%, for a
#: reason the adversarial tests make concrete: a 130/30 book whose short leg is a
#: 2021 listing has 100% *net* coverage and 77% gross. Net coverage of a long/short
#: book can be arbitrarily flattering — two uncovered legs that happen to offset
#: report as fully covered while most of the risk is missing.
#:
#: 0.80 is a judgement, and is stated as one. It is high enough that a result
#: labelled `partial_coverage` is still recognisably the same book, and low enough
#: that a single small late listing does not silence an otherwise sound replay.
MINIMUM_GROSS_COVERAGE = 0.80

#: Coverage at or above this counts as complete. Not 1.0 exactly: a holding can
#: miss a single session to a vendor gap without the replay ceasing to describe
#: the book.
COMPLETE_COVERAGE = 0.999


class ExclusionReason(str, Enum):
    """WHY a holding could not be replayed -- as a fact, not as a guess.

    The coverage DECISION has always been sound: a holding with no stored session
    inside the window cannot be replayed, whatever the cause. What was wrong was
    the screen's explanation of it. Every uncovered holding was rendered as
    "had not yet listed", a causal claim nothing had established, and it was
    demonstrably false for at least one real holding: T-Mobile carries
    `ipo_date` 2007-04-19 against a GFC window opening 2007-10-09, and its
    earliest stored bar is 2013-05-01. It existed; Ramos has no history for it.

    Those are different problems with different remedies -- one is a fact about
    the security, the other is a gap somebody could fill -- and reporting the
    second as the first tells an operator there is nothing to fix.

    A cause is only ever claimed from evidence this system holds. Where the
    security master says nothing, `UNDETERMINED` says so rather than picking the
    likeliest story.
    """

    #: The security did not exist at the window's start -- its own listing date
    #: says so. The one case where "had not yet listed" is a true sentence.
    NOT_YET_LISTED = "not_yet_listed"
    #: It had already stopped trading before the window opened.
    DELISTED = "delisted"
    #: It was listed in time, and the history Ramos holds STARTS after the
    #: window. A data gap, not a fact about the security.
    NO_STORED_HISTORY = "no_stored_history"
    #: It was listed in time, and the history Ramos holds ENDS before the window.
    #:
    #: Deliberately not folded into NO_STORED_HISTORY, which asserts "a gap in
    #: this system's data" -- true when history begins late, an overclaim when it
    #: stops early. A series that stops and a security that stopped trading look
    #: identical from here, and `delisting_date` is populated far less reliably
    #: than `ipo_date`, so this says what is known and no more.
    HISTORY_ENDS_BEFORE_WINDOW = "history_ends_before_window"
    #: No listing date on file, so no cause can be established. The holding is
    #: still excluded -- the decision does not depend on knowing why.
    UNDETERMINED = "undetermined"


@dataclass(frozen=True, slots=True)
class HoldingCoverage:
    """Whether one holding can be replayed over a window, and what it weighs."""

    ticker: str
    weight: float
    covered: bool
    first_session: date | None = None
    last_session: date | None = None
    sessions: int = 0
    reason: str = ""
    #: Set only when `covered` is false. Structured so the screen groups by cause
    #: instead of re-deriving one from prose.
    reason_code: ExclusionReason | None = None
    #: The listing date the cause was read from, when there was one.
    listed_on: date | None = None
    #: The earliest bar Ramos holds for this security, at any date. What makes
    #: "it existed and we have no history" checkable rather than asserted.
    first_stored: date | None = None
    #: The latest bar Ramos holds. Carried for the same reason as `first_stored`:
    #: a series that ENDS before the window is a different situation from one
    #: that begins after it, and without this the two were reported alike.
    last_stored: date | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight": self.weight,
            "covered": self.covered,
            "first_session": self.first_session.isoformat() if self.first_session else None,
            "last_session": self.last_session.isoformat() if self.last_session else None,
            "sessions": self.sessions,
            "reason": self.reason,
            "reason_code": self.reason_code.value if self.reason_code else None,
            "listed_on": self.listed_on.isoformat() if self.listed_on else None,
            "first_stored": self.first_stored.isoformat() if self.first_stored else None,
            "last_stored": self.last_stored.isoformat() if self.last_stored else None,
        }


@dataclass(frozen=True, slots=True)
class Coverage:
    """How much of a book a historical window can actually speak for.

    **Net and gross are both reported and neither is optional.** For a long-only
    book they agree and the distinction is noise. For a book with shorts they can
    differ by any amount, and the gross figure is the one that says how much of the
    *risk* is represented.
    """

    holdings: tuple[HoldingCoverage, ...] = ()
    net_covered: float = 0.0
    gross_covered: float = 0.0
    net_total: float = 0.0
    gross_total: float = 0.0
    cash_weight: float = 0.0

    @property
    def net_share(self) -> float:
        return self.net_covered / self.net_total if self.net_total else 0.0

    @property
    def gross_share(self) -> float:
        return self.gross_covered / self.gross_total if self.gross_total else 0.0

    @property
    def uncovered(self) -> tuple[HoldingCoverage, ...]:
        return tuple(h for h in self.holdings if not h.covered)

    @property
    def complete(self) -> bool:
        return self.gross_share >= COMPLETE_COVERAGE and not self.uncovered

    def status(self) -> ScenarioStatus:
        """The deterministic coverage policy, in one place."""
        if not self.holdings or self.gross_total <= 0.0:
            return ScenarioStatus.INSUFFICIENT_HISTORY
        if self.complete:
            return ScenarioStatus.AVAILABLE
        if self.gross_share < MINIMUM_GROSS_COVERAGE:
            return ScenarioStatus.INSUFFICIENT_COVERAGE
        return ScenarioStatus.PARTIAL_COVERAGE

    def as_dict(self) -> dict[str, Any]:
        return {
            "holdings": [h.as_dict() for h in self.holdings],
            "net_covered": self.net_covered,
            "gross_covered": self.gross_covered,
            "net_total": self.net_total,
            "gross_total": self.gross_total,
            "net_share": self.net_share,
            "gross_share": self.gross_share,
            "cash_weight": self.cash_weight,
            "complete": self.complete,
            "uncovered": [h.ticker for h in self.uncovered],
            "minimum_gross_coverage": MINIMUM_GROSS_COVERAGE,
        }


# ============================================================ scenario definition


@dataclass(frozen=True, slots=True)
class HistoricalWindow:
    """A named, versioned, documented historical event.

    The dates are the scenario's mathematical identity; the name is a label. Two
    registries that both say "COVID" but disagree by a fortnight are two different
    scenarios, and the fingerprint says so.
    """

    key: str
    name: str
    start: date
    end: date
    #: Why these two dates and not others. Rendered on the screen.
    rationale: str = ""
    description: str = ""
    #: Context the window does not itself contain, e.g. when the level was regained.
    recovery_note: str = ""
    #: Which group the screen files this under. `crisis` for the four canonical
    #: dislocations, `recent` for windows inside the last couple of years.
    #:
    #: It is a label and nothing else -- it does not enter the fingerprint, does
    #: not change the arithmetic, and does not affect coverage. It exists because
    #: a portfolio of recently-listed funds cannot be replayed over 2008 at all
    #: (measured: 28% and 36% gross coverage on this deployment's two models,
    #: against a 50% floor), so a screen that offers only crisis windows offers
    #: such a book nothing. Grouping them keeps the canonical four exactly as they
    #: are while making the recent ones findable rather than mixed in.
    category: str = "crisis"

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "rationale": self.rationale,
            "description": self.description,
            "recovery_note": self.recovery_note,
            "category": self.category,
        }


@dataclass(frozen=True, slots=True)
class SecurityShock:
    """One named security and the return assumed for it."""

    ticker: str
    #: A simple return: -0.20 is a 20% fall.
    move: float

    def as_dict(self) -> dict[str, Any]:
        return {"ticker": self.ticker, "move": self.move}


#: A shock below this is a price below zero, which is not a price.
MINIMUM_MOVE = -1.0
#: No ceiling is imposed. A short squeeze is a real event and +200% is a real
#: number; capping it at +100% would refuse the single case where the sign
#: handling most needs to be right. Only finiteness and the floor are enforced.


@dataclass(frozen=True, slots=True)
class StressAssumptions:
    """What a risk stress changes about the model. Never about returns.

    `volatility_multiplier` scales every security's volatility. Covariance
    therefore scales by its **square** when correlations are held — the factor-of-
    two-versus-four error this field exists to make impossible to commit silently.

    `correlation_convergence` is the fraction of the way from the measured
    correlation matrix toward a single-factor world in which everything moves
    together. 0 leaves the matrix untouched; 1 is total diversification collapse.
    """

    volatility_multiplier: float = 1.0
    correlation_convergence: float = 0.0

    @property
    def active(self) -> bool:
        return self.volatility_multiplier != 1.0 or self.correlation_convergence != 0.0

    @property
    def covariance_multiplier(self) -> float:
        """The square. Stated once, here, so no call site has to remember."""
        return self.volatility_multiplier * self.volatility_multiplier

    def valid(self) -> str:
        """Empty when usable, otherwise the reason it is not."""
        m, c = self.volatility_multiplier, self.correlation_convergence
        if not math.isfinite(m) or not math.isfinite(c):
            return "The stress parameters must be finite numbers."
        if m <= 0.0:
            return "A volatility multiplier has to be greater than zero."
        if not 0.0 <= c <= 1.0:
            return (
                "Correlation convergence runs from 0 (today's correlations) to 1 "
                "(everything moving together); it has no meaning outside that."
            )
        return ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "volatility_multiplier": self.volatility_multiplier,
            "correlation_convergence": self.correlation_convergence,
            "covariance_multiplier": self.covariance_multiplier,
            "active": self.active,
        }


@dataclass(frozen=True, slots=True)
class ScenarioDefinition:
    """One scenario, reusable across any number of portfolios.

    **Never mutated by running it.** Phase 3 established the pattern: a
    `BenchmarkDefinition` converts itself into a draft the engine can consume and
    is itself untouched, so the same definition can be handed to N subjects with no
    risk of one run contaminating another. A scenario does the same — every engine
    entry point takes the definition and a portfolio and returns a new result.
    """

    key: str
    name: str
    kind: ScenarioKind
    description: str = ""
    #: Historical replay only.
    window: HistoricalWindow | None = None
    #: Immediate shock only. Ordered by ticker on construction so that two
    #: definitions naming the same shocks in different orders are the same object
    #: and hash identically.
    shocks: tuple[SecurityShock, ...] = ()
    #: Immediate shock only: a market-wide move, propagated by per-security beta.
    market_move: float | None = None
    #: Immediate shock only: shock every security classified in this sector.
    sector: str | None = None
    sector_move: float | None = None
    propagation: PropagationModel = PropagationModel.NONE
    #: Risk stress only.
    stress: StressAssumptions = field(default_factory=StressAssumptions)
    #: Replay only: override the portfolio's own rebalance policy, when asked.
    rebalance_override: str | None = None
    version: str = REGISTRY_VERSION
    is_system: bool = False

    def __post_init__(self) -> None:
        # Ordering is normalized here, once, so that ordering can never reach the
        # arithmetic or the fingerprint. Two requests naming the same shocks in a
        # different order are the same scenario and must hash identically.
        object.__setattr__(
            self, "shocks", tuple(sorted(self.shocks, key=lambda s: s.ticker))
        )

    @property
    def evidence(self) -> Evidence:
        """The strongest claim this scenario's headline number can make."""
        if self.kind is ScenarioKind.HISTORICAL_REPLAY:
            return Evidence.OBSERVED
        if self.kind is ScenarioKind.RISK_STRESS:
            return Evidence.MODELED
        if self.propagation is not PropagationModel.NONE or self.market_move is not None:
            return Evidence.MODELED
        return Evidence.ASSUMED

    def validate(self) -> str:
        """Empty when the definition is coherent, otherwise why it is not."""
        if self.kind is ScenarioKind.HISTORICAL_REPLAY:
            if self.window is None:
                return "A historical replay needs a window."
            if self.window.start > self.window.end:
                return "The window's start falls after its end."
            if self.rebalance_override is not None:
                # Checked here rather than only where it is applied, so an unknown
                # policy is refused by name instead of surfacing much later as
                # "no return series could be built" — a true statement that sends a
                # reader looking at their history rather than at their request.
                from ramos.portfolio.types import RebalancePolicy

                try:
                    RebalancePolicy(self.rebalance_override)
                except ValueError:
                    return (
                        f"{self.rebalance_override!r} is not a rebalancing policy "
                        "this engine implements."
                    )
            return ""

        if self.kind is ScenarioKind.RISK_STRESS:
            if not self.stress.active:
                return (
                    "A risk stress that changes neither volatility nor correlation "
                    "would return the portfolio's own risk unchanged."
                )
            return self.stress.valid()

        seen: set[str] = set()
        for shock in self.shocks:
            if not math.isfinite(shock.move):
                return f"The move given for {shock.ticker} is not a finite number."
            if shock.move <= MINIMUM_MOVE:
                return (
                    f"A move of {shock.move:.0%} for {shock.ticker} would put its "
                    "price at or below zero, which is not a price."
                )
            if shock.ticker in seen:
                return f"{shock.ticker} is shocked twice in the same scenario."
            seen.add(shock.ticker)

        if self.market_move is not None:
            if not math.isfinite(self.market_move):
                return "The market move is not a finite number."
            if self.market_move <= MINIMUM_MOVE:
                return "A market move at or below -100% is not a price change."
        if self.sector_move is not None:
            if not math.isfinite(self.sector_move):
                return "The sector move is not a finite number."
            if self.sector_move <= MINIMUM_MOVE:
                return "A sector move at or below -100% is not a price change."
            if not self.sector:
                return "A sector move needs a sector to apply to."

        if self.market_move is not None and self.propagation is PropagationModel.CONDITIONAL_COVARIANCE:
            return (
                "A market shock and covariance propagation are two different ways of "
                "answering the same question, so a scenario picks one. Choose the "
                "market-beta model for a broad move, or name the securities directly "
                "and let the covariance propagate them."
            )
        if not self.shocks and self.market_move is None and self.sector_move is None:
            return "This scenario moves nothing."
        if self.stress.active:
            return self.stress.valid()
        return ""

    def fingerprint(self) -> dict[str, Any]:
        """Everything that changes the arithmetic. No prose, no display name.

        The name is deliberately absent: §4 of the brief is explicit that a
        scenario's name is not its mathematical identity, and two registries whose
        "COVID" windows differ by a fortnight must not share a fingerprint just
        because they share a label.
        """
        out: dict[str, Any] = {
            "kind": self.kind.value,
            "version": self.version,
            "shock_model_version": SHOCK_MODEL_VERSION,
        }
        if self.kind is ScenarioKind.HISTORICAL_REPLAY and self.window is not None:
            out["registry_version"] = REGISTRY_VERSION
            out["window"] = [self.window.start.isoformat(), self.window.end.isoformat()]
            out["rebalance_override"] = self.rebalance_override
            # The coverage threshold decides whether a figure exists at all, so
            # moving it changes results without changing any version string. A
            # constant that can turn a refusal into a number belongs in the hash.
            out["minimum_gross_coverage"] = MINIMUM_GROSS_COVERAGE
        if self.kind is ScenarioKind.IMMEDIATE_SHOCK:
            out["shocks"] = [[s.ticker, s.move] for s in self.shocks]
            out["market_move"] = self.market_move
            out["sector"] = self.sector
            out["sector_move"] = self.sector_move
            out["propagation"] = self.propagation.value
            if self.propagation is PropagationModel.CONDITIONAL_COVARIANCE:
                # Same reasoning: this threshold is the difference between a
                # refusal and an answer, and no version string covers it. Included
                # only where it applies, so a replay's hash does not move when a
                # shock threshold is tuned.
                from ramos.scenarios.shock import MAX_AMPLIFICATION

                out["max_amplification"] = MAX_AMPLIFICATION
        if self.stress.active:
            out["stress_model_version"] = STRESS_MODEL_VERSION
            out["stress"] = [
                self.stress.volatility_multiplier,
                self.stress.correlation_convergence,
            ]
        return out

    def config_hash(self) -> str:
        payload = json.dumps(self.fingerprint(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "kind": self.kind.value,
            "evidence": self.evidence.value,
            "description": self.description,
            "window": self.window.as_dict() if self.window else None,
            "shocks": [s.as_dict() for s in self.shocks],
            "market_move": self.market_move,
            "sector": self.sector,
            "sector_move": self.sector_move,
            "propagation": self.propagation.value,
            "stress": self.stress.as_dict(),
            "rebalance_override": self.rebalance_override,
            "version": self.version,
            "is_system": self.is_system,
            "config_hash": self.config_hash(),
        }


# ==================================================================== results


@dataclass(frozen=True, slots=True)
class SecurityMove:
    """What one security did, and — decisively — why it is claimed to have.

    `source` is what stops a model's inference being read as the user's
    assumption. A screen that renders `DIRECT` and `PROPAGATED` identically has
    told the reader that the model's estimate of AMD is something they typed.
    """

    ticker: str
    weight: float
    move: float | None
    source: MoveSource
    #: `weight * move` — this security's share of the portfolio's impact.
    contribution: float | None = None
    #: For propagated moves: the sensitivity that produced it.
    coefficient: float | None = None
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight": self.weight,
            "move": self.move,
            "source": self.source.value,
            "contribution": self.contribution,
            "coefficient": self.coefficient,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class Diagnostics:
    """What the propagation rested on. Never a manufactured probability.

    §23 is explicit that a confidence percentage this model cannot support must
    not be invented. These are the facts a reader needs to judge the estimate:
    how much history, how well conditioned the shocked set was, and how much of
    the answer is assumption rather than inference.
    """

    observations: int = 0
    window_start: date | None = None
    window_end: date | None = None
    condition_number: float | None = None
    shocked_count: int = 0
    propagated_count: int = 0
    unavailable: tuple[str, ...] = ()
    #: Share of the total impact that came from the directly assumed legs.
    direct_share: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "observations": self.observations,
            "window_start": self.window_start.isoformat() if self.window_start else None,
            "window_end": self.window_end.isoformat() if self.window_end else None,
            "condition_number": self.condition_number,
            "shocked_count": self.shocked_count,
            "propagated_count": self.propagated_count,
            "unavailable": list(self.unavailable),
            "direct_share": self.direct_share,
        }


@dataclass(frozen=True, slots=True)
class Finding:
    """One deterministic statement about what the scenario showed."""

    code: str
    text: str
    detail: str = ""
    magnitude: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "text": self.text,
            "detail": self.detail,
            "magnitude": self.magnitude,
        }


@dataclass(frozen=True, slots=True)
class HistoricalReplay:
    """What a composition would have done over a measured window. **Observed.**

    Carries a path and a coverage report, and carries no propagation and no
    stressed risk, because neither is a thing measured history can tell you.
    """

    scenario_key: str
    portfolio_id: str
    portfolio_name: str = ""
    portfolio_version_no: int | None = None
    portfolio_version_id: str | None = None

    requested_start: date | None = None
    requested_end: date | None = None
    effective_start: date | None = None
    effective_end: date | None = None
    sessions: int = 0
    #: Sessions the spine holds inside the requested window, less one. A return
    #: needs a previous close, so the window's first session seeds the series
    #: rather than contributing a return — the count a complete replay should
    #: reach is one fewer than the number of sessions, not the number itself.
    expected_sessions: int = 0

    coverage: Coverage = field(default_factory=Coverage)

    cumulative_return: float | None = None
    max_drawdown: float | None = None
    peak_to_trough: float | None = None
    trough_day: date | None = None
    recovered_on: date | None = None
    worst_day: float | None = None
    worst_day_on: date | None = None
    best_day: float | None = None
    best_day_on: date | None = None
    volatility: float | None = None

    #: The wealth path, indexed to 1.0 at the window's first session.
    path: tuple[float, ...] = ()
    path_days: tuple[date, ...] = ()
    #: Per-security contribution to the replayed return.
    contributions: tuple[SecurityMove, ...] = ()

    rebalance_policy: str = ""
    status: ScenarioStatus = ScenarioStatus.INSUFFICIENT_HISTORY
    findings: tuple[Finding, ...] = ()
    warnings: tuple[str, ...] = ()
    note: str = ""
    config_hash: str = ""
    data_fingerprint: str = ""

    @property
    def evidence(self) -> Evidence:
        return Evidence.OBSERVED

    @property
    def window_narrowed(self) -> bool:
        """Whether the replay covers less than the window could have supported.

        Measured against sessions, not against the requested dates. Comparing
        dates reported *every* replay as narrowed, because the first session in a
        window seeds the return series and produces no return of its own, so the
        effective start is always the session after the one requested. That is the
        arithmetic of a return series rather than a shortfall, and flagging it put
        a warning on results that had lost nothing.

        A genuine narrowing — a holding whose history begins inside the window, or
        a vendor gap — shows up as a session count below what the spine holds.
        """
        if not self.expected_sessions:
            return False
        return self.sessions < self.expected_sessions

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": ScenarioKind.HISTORICAL_REPLAY.value,
            "evidence": self.evidence.value,
            "scenario_key": self.scenario_key,
            "portfolio": {
                "id": self.portfolio_id,
                "name": self.portfolio_name,
                "version_no": self.portfolio_version_no,
                "version_id": self.portfolio_version_id,
            },
            "requested_start": self.requested_start.isoformat() if self.requested_start else None,
            "requested_end": self.requested_end.isoformat() if self.requested_end else None,
            "effective_start": self.effective_start.isoformat() if self.effective_start else None,
            "effective_end": self.effective_end.isoformat() if self.effective_end else None,
            "window_narrowed": self.window_narrowed,
            "sessions": self.sessions,
            "expected_sessions": self.expected_sessions,
            "coverage": self.coverage.as_dict(),
            "cumulative_return": self.cumulative_return,
            "max_drawdown": self.max_drawdown,
            "peak_to_trough": self.peak_to_trough,
            "trough_day": self.trough_day.isoformat() if self.trough_day else None,
            "recovered_on": self.recovered_on.isoformat() if self.recovered_on else None,
            "worst_day": self.worst_day,
            "worst_day_on": self.worst_day_on.isoformat() if self.worst_day_on else None,
            "best_day": self.best_day,
            "best_day_on": self.best_day_on.isoformat() if self.best_day_on else None,
            "volatility": self.volatility,
            "path": list(self.path),
            "path_days": [d.isoformat() for d in self.path_days],
            "contributions": [c.as_dict() for c in self.contributions],
            "rebalance_policy": self.rebalance_policy,
            "status": self.status.value,
            "findings": [f.as_dict() for f in self.findings],
            "warnings": list(self.warnings),
            "note": self.note,
            "config_hash": self.config_hash,
            "data_fingerprint": self.data_fingerprint,
        }


@dataclass(frozen=True, slots=True)
class ImmediateShock:
    """The instantaneous impact of assumed price moves. **Assumed, or modeled.**

    Carries no path: an instantaneous shock has no history, and drawing a line
    between today and it would be a chart of an interpolation nobody computed.
    """

    scenario_key: str
    portfolio_id: str
    portfolio_name: str = ""
    portfolio_version_no: int | None = None

    moves: tuple[SecurityMove, ...] = ()
    #: The portfolio's return under the scenario. Signed.
    impact: float | None = None
    #: The part of `impact` attributable to the directly assumed legs.
    direct_impact: float | None = None
    #: The part attributable to model-propagated legs.
    propagated_impact: float | None = None
    #: `impact - sum(contributions)`. Reported, never normalized away.
    residual: float | None = None
    reconciled: bool = False

    cash_weight: float = 0.0
    propagation: PropagationModel = PropagationModel.NONE
    diagnostics: Diagnostics = field(default_factory=Diagnostics)

    status: ScenarioStatus = ScenarioStatus.INVALID_SCENARIO
    findings: tuple[Finding, ...] = ()
    warnings: tuple[str, ...] = ()
    note: str = ""
    config_hash: str = ""

    @property
    def evidence(self) -> Evidence:
        return (
            Evidence.MODELED
            if self.propagation is not PropagationModel.NONE
            else Evidence.ASSUMED
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": ScenarioKind.IMMEDIATE_SHOCK.value,
            "evidence": self.evidence.value,
            "scenario_key": self.scenario_key,
            "portfolio": {
                "id": self.portfolio_id,
                "name": self.portfolio_name,
                "version_no": self.portfolio_version_no,
            },
            "moves": [m.as_dict() for m in self.moves],
            "impact": self.impact,
            "direct_impact": self.direct_impact,
            "propagated_impact": self.propagated_impact,
            "residual": self.residual,
            "reconciled": self.reconciled,
            "cash_weight": self.cash_weight,
            "propagation": self.propagation.value,
            "diagnostics": self.diagnostics.as_dict(),
            "status": self.status.value,
            "findings": [f.as_dict() for f in self.findings],
            "warnings": list(self.warnings),
            "note": self.note,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True, slots=True)
class RiskStress:
    """What stressed assumptions do to modeled **risk**. Never to return.

    There is deliberately no field here in which a portfolio loss could be
    written. Raising covariance says the book could move more; it says nothing
    whatever about which direction, and the most tempting error in this phase is
    to report the one as the other. A caller wanting a loss has to supply a return
    assumption, which is a different scenario kind with a different evidence stamp.
    """

    scenario_key: str
    portfolio_id: str
    portfolio_name: str = ""
    portfolio_version_no: int | None = None

    assumptions: StressAssumptions = field(default_factory=StressAssumptions)

    base_volatility: float | None = None
    stressed_volatility: float | None = None
    base_diversification: float | None = None
    stressed_diversification: float | None = None
    base_effective_dimensions: float | None = None
    stressed_effective_dimensions: float | None = None
    #: Per-security risk contribution before and after.
    contributions: tuple[dict[str, Any], ...] = ()

    base_matrix_status: str = ""
    stressed_matrix_status: str = ""
    stressed_condition_number: float | None = None

    status: ScenarioStatus = ScenarioStatus.INVALID_SCENARIO
    findings: tuple[Finding, ...] = ()
    warnings: tuple[str, ...] = ()
    note: str = ""
    config_hash: str = ""

    @property
    def evidence(self) -> Evidence:
        return Evidence.MODELED

    @property
    def volatility_change(self) -> float | None:
        if self.base_volatility is None or self.stressed_volatility is None:
            return None
        return self.stressed_volatility - self.base_volatility

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": ScenarioKind.RISK_STRESS.value,
            "evidence": self.evidence.value,
            "scenario_key": self.scenario_key,
            "portfolio": {
                "id": self.portfolio_id,
                "name": self.portfolio_name,
                "version_no": self.portfolio_version_no,
            },
            "assumptions": self.assumptions.as_dict(),
            "base_volatility": self.base_volatility,
            "stressed_volatility": self.stressed_volatility,
            "volatility_change": self.volatility_change,
            "base_diversification": self.base_diversification,
            "stressed_diversification": self.stressed_diversification,
            "base_effective_dimensions": self.base_effective_dimensions,
            "stressed_effective_dimensions": self.stressed_effective_dimensions,
            "contributions": [dict(c) for c in self.contributions],
            "base_matrix_status": self.base_matrix_status,
            "stressed_matrix_status": self.stressed_matrix_status,
            "stressed_condition_number": self.stressed_condition_number,
            "status": self.status.value,
            "findings": [f.as_dict() for f in self.findings],
            "warnings": list(self.warnings),
            "note": self.note,
            # There is no impact field, and its absence is the point.
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True, slots=True)
class ScenarioRun:
    """One scenario against one portfolio: whichever result types apply.

    A scenario may carry both a return assumption and a risk assumption, and when
    it does the two are reported side by side rather than folded together. There
    is no single headline number that could mean both "the book falls 9%" and "the
    book's volatility rises 11 points", and inventing one would require choosing
    which of the two claims to discard.
    """

    definition: ScenarioDefinition
    portfolio_id: str
    portfolio_name: str = ""
    portfolio_version_no: int | None = None
    replay: HistoricalReplay | None = None
    shock: ImmediateShock | None = None
    stress: RiskStress | None = None
    compute_ms: int = 0

    @property
    def status(self) -> ScenarioStatus:
        """The weakest status among the parts that were asked for."""
        parts = [p.status for p in (self.replay, self.shock, self.stress) if p is not None]
        if not parts:
            return ScenarioStatus.INVALID_SCENARIO
        for bad in (
            ScenarioStatus.ENGINE_ERROR,
            ScenarioStatus.INVALID_SCENARIO,
            ScenarioStatus.UNSUPPORTED,
            ScenarioStatus.MISSING_SECURITY,
            ScenarioStatus.INVALID_MATRIX,
            ScenarioStatus.ILL_CONDITIONED,
            ScenarioStatus.INSUFFICIENT_HISTORY,
            ScenarioStatus.INSUFFICIENT_COVERAGE,
            ScenarioStatus.PARTIAL_COVERAGE,
        ):
            if bad in parts:
                return bad
        return ScenarioStatus.AVAILABLE

    def as_dict(self) -> dict[str, Any]:
        return {
            "definition": self.definition.as_dict(),
            "portfolio": {
                "id": self.portfolio_id,
                "name": self.portfolio_name,
                "version_no": self.portfolio_version_no,
            },
            "status": self.status.value,
            "evidence": self.definition.evidence.value,
            "replay": self.replay.as_dict() if self.replay else None,
            "shock": self.shock.as_dict() if self.shock else None,
            "stress": self.stress.as_dict() if self.stress else None,
            "compute_ms": self.compute_ms,
        }


def sanitize(node: Any) -> Any:
    """Strip every non-finite float from a payload, recursively.

    Starlette encodes with `allow_nan=False`, so one escapee is a bare 500 rather
    than a wrong number. Phases 2, 4 and 5 each carry a sweep like this; Phase 6
    has more float paths than any of them.
    """
    if isinstance(node, dict):
        return {k: sanitize(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [sanitize(v) for v in node]
    if isinstance(node, float):
        return node if math.isfinite(node) else None
    return node

"""Benchmark definitions: the only place in this system that names a ticker.

Pure and I/O-free, like `marketdata`, `portfolio` and `analytics`. Persistence is
`db.benchmarks`, and the comparison engine consumes what is defined here.

**The rule this module exists to enforce** comes from the module contract in the
architecture: *benchmarks own benchmark definitions, and nothing else in the
system may hardcode SPY.* A benchmark is a first-class object with a stable
identity, not a ticker typed into a comparison box — because the moment a ticker
is typed into a box, two screens disagree about what "the market" means and
neither can be corrected in one place.

A benchmark is a weighted basket plus a rebalance policy. That is *exactly* what
a model portfolio is, so `as_draft()` converts one into a `PortfolioDraft` and the
comparison engine runs it through the same canonical return-series machinery a
portfolio uses. There is no second engine for benchmarks, which is what makes a
benchmark's drawdown methodology identical to a portfolio's rather than merely
similar to it.

Every benchmark here is an **ETF proxy**. Index symbols themselves are not
available from the vendor (SPX and VIX were both rejected — see the API findings),
so `is_proxy` defaults to true and `proxy_note` carries the disclosure. Tracking
error between the proxy and the index it stands for is real and is not measured
here; saying so is the honest alternative to implying it is zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from ramos.portfolio.types import (
    Holding,
    PortfolioDraft,
    RebalancePolicy,
    Severity,
    ValidationIssue,
)

#: How far a benchmark's component weights may sit from 1.0 and still be accepted.
#: Matches `portfolio.weights.WEIGHT_TOLERANCE`: one hundredth of a percentage
#: point, loose enough for three thirds typed as 33.33% and tight enough to catch
#: a genuinely missing percent.
WEIGHT_TOLERANCE = 1e-4


class BenchmarkKind(str, Enum):
    """Mirrors the `bm_kind` check constraint.

    `single` and `blend` differ in one way that matters: a single security has no
    weights to drift, so its rebalance policy is inert. A blend's policy changes
    its return path by percentage points over a decade, exactly as a portfolio's
    does.
    """

    #: One security at 100%. An index proxy, usually.
    SINGLE = "single"
    #: Several securities at declared weights, rebalanced on a policy.
    BLEND = "blend"
    #: Reserved by the schema. Treated as a blend until something needs otherwise.
    CUSTOM = "custom"


@dataclass(frozen=True, slots=True)
class BenchmarkComponent:
    """One constituent of a benchmark, as a fraction.

    Fractions, not percentages, matching `portfolio.types`: 0.6, never 60. The
    conversion is a presentation concern and happens at the edges.
    """

    ticker: str
    weight: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "ticker", self.ticker.strip().upper())


@dataclass(frozen=True, slots=True)
class BenchmarkDefinition:
    """A benchmark, with the identity that lets a stored result refer to it.

    `key` is a stable slug used in URLs, comparison payloads and tests, and it
    survives a database rebuild. `benchmark_id` is the row's uuid once persisted;
    it is `None` for a definition that has not been saved yet.
    """

    key: str
    name: str
    kind: BenchmarkKind = BenchmarkKind.SINGLE
    components: tuple[BenchmarkComponent, ...] = ()
    #: Inert for a single-security benchmark; material for a blend.
    rebalance_policy: RebalancePolicy = RebalancePolicy.QUARTERLY
    #: Every benchmark here stands in for an index it is not. See the module note.
    is_proxy: bool = True
    proxy_note: str = ""
    is_system: bool = False
    benchmark_id: str | None = None
    description: str = ""
    #: Why this definition cannot be used, when the stored row is not readable.
    #: Empty for every well-formed benchmark.
    problem: str = ""

    @property
    def tickers(self) -> tuple[str, ...]:
        return tuple(c.ticker for c in self.components)

    @property
    def weight_total(self) -> float:
        return sum(c.weight for c in self.components)

    @property
    def is_blend(self) -> bool:
        return self.kind is not BenchmarkKind.SINGLE and len(self.components) > 1

    def weights(self) -> dict[str, float]:
        """Ticker to weight, summing duplicates rather than losing one silently."""
        out: dict[str, float] = {}
        for component in self.components:
            out[component.ticker] = out.get(component.ticker, 0.0) + component.weight
        return out

    def validate(self) -> tuple[ValidationIssue, ...]:
        """Everything wrong with this definition, in the portfolio layer's vocabulary.

        Reusing `ValidationIssue` rather than inventing a benchmark-shaped one: the
        screen already knows how to render it, and a benchmark whose weights do not
        total 100% is wrong for the same reason a portfolio is.
        """
        issues: list[ValidationIssue] = []

        if not self.name.strip():
            issues.append(
                ValidationIssue(
                    "name_missing", Severity.ERROR, "A benchmark needs a name.", None, "name"
                )
            )
        if not self.components:
            issues.append(
                ValidationIssue(
                    "no_components",
                    Severity.ERROR,
                    "A benchmark needs at least one constituent.",
                    None,
                    "components",
                )
            )

        seen: set[str] = set()
        for component in self.components:
            if component.ticker in seen:
                issues.append(
                    ValidationIssue(
                        "duplicate_component",
                        Severity.ERROR,
                        f"{component.ticker} appears more than once.",
                        component.ticker,
                        "components",
                    )
                )
            seen.add(component.ticker)
            if component.weight <= 0:
                # Benchmarks are long-only by construction. A short leg in an index
                # proxy is not a benchmark, it is a strategy, and treating it as one
                # would put a negative denominator under every capture ratio.
                issues.append(
                    ValidationIssue(
                        "weight_not_positive",
                        Severity.ERROR,
                        f"{component.ticker} has a weight of "
                        f"{component.weight:.4f}; benchmark weights must be positive.",
                        component.ticker,
                        "weight",
                    )
                )

        if self.components and abs(self.weight_total - 1.0) > WEIGHT_TOLERANCE:
            issues.append(
                ValidationIssue(
                    "weights_unbalanced",
                    Severity.ERROR,
                    f"Constituent weights total {self.weight_total * 100:.2f}%, "
                    "not 100%.",
                    None,
                    "components",
                )
            )

        if self.kind is BenchmarkKind.SINGLE and len(self.components) > 1:
            issues.append(
                ValidationIssue(
                    "single_with_many",
                    Severity.ERROR,
                    "A single-security benchmark cannot have several constituents.",
                    None,
                    "kind",
                )
            )

        return tuple(issues)

    @property
    def is_valid(self) -> bool:
        return not any(i.severity is Severity.ERROR for i in self.validate())

    def as_draft(self) -> PortfolioDraft:
        """The benchmark as a model portfolio.

        This is the whole reason there is no second return engine. A blend is a
        weighted basket rebalanced on a policy, which is the definition of a
        weight-model portfolio, so it goes through `analytics.analyze` unchanged
        and comes back with a canonical series, the same drawdown methodology and
        the same convention stamp a portfolio gets. A benchmark's numbers are
        therefore comparable to a portfolio's by construction rather than by
        careful coincidence.
        """
        return PortfolioDraft(
            name=self.name,
            holdings=tuple(
                Holding(ticker=t, target_weight=w) for t, w in sorted(self.weights().items())
            ),
            rebalance_policy=self.rebalance_policy,
            description=self.description or None,
            cash=0.0,
        )


#: The benchmarks the system ships with.
#:
#: Named honestly. Index symbols are not available from the vendor, so each of
#: these is an ETF standing in for an index, and `proxy_note` says which. The two
#: blends are approximations assembled from the securities actually stored — there
#: is no bond fund in the basket, so there is deliberately no "60/40", because a
#: 60/40 that is secretly all equity is worse than no 60/40 at all.
SYSTEM_BENCHMARKS: tuple[BenchmarkDefinition, ...] = (
    BenchmarkDefinition(
        key="sp500",
        name="S&P 500",
        kind=BenchmarkKind.SINGLE,
        components=(BenchmarkComponent("SPY", 1.0),),
        is_proxy=True,
        proxy_note=(
            "SPY, the ETF, standing in for the S&P 500 index. The index itself is "
            "not available from this data source. The fund tracks it closely but "
            "not exactly: its expense ratio and cash drag are real and are not "
            "corrected for here."
        ),
        is_system=True,
        description="Large-cap US equity, the default reference for a US stock portfolio.",
    ),
    BenchmarkDefinition(
        key="nasdaq100",
        name="Nasdaq 100",
        kind=BenchmarkKind.SINGLE,
        components=(BenchmarkComponent("QQQ", 1.0),),
        is_proxy=True,
        proxy_note=(
            "QQQ, the ETF, standing in for the Nasdaq 100. Heavily weighted toward "
            "large technology companies, which is what makes it a useful reference "
            "for a growth-tilted book and a misleading one for a diversified book."
        ),
        is_system=True,
        description="The hundred largest non-financial companies on the Nasdaq.",
    ),
    BenchmarkDefinition(
        key="russell2000",
        name="Russell 2000",
        kind=BenchmarkKind.SINGLE,
        components=(BenchmarkComponent("IWM", 1.0),),
        is_proxy=True,
        proxy_note=(
            "IWM, the ETF, standing in for the Russell 2000 small-cap index."
        ),
        is_system=True,
        description="Small-cap US equity.",
    ),
    BenchmarkDefinition(
        key="us-market-blend",
        name="US equity, large and small",
        kind=BenchmarkKind.BLEND,
        components=(
            BenchmarkComponent("SPY", 0.80),
            BenchmarkComponent("IWM", 0.20),
        ),
        rebalance_policy=RebalancePolicy.QUARTERLY,
        is_proxy=True,
        proxy_note=(
            "An approximation of the total US market assembled from two ETFs at "
            "roughly their share of it. Not a total-market index fund, which is "
            "not among the stored securities. Rebalanced quarterly, and the policy "
            "changes the answer: held without rebalancing the large-cap leg would "
            "drift well past 80% over a decade."
        ),
        is_system=True,
        description="80% large cap, 20% small cap, rebalanced quarterly.",
    ),
    BenchmarkDefinition(
        key="growth-tilt-blend",
        name="Large cap with a growth tilt",
        kind=BenchmarkKind.BLEND,
        components=(
            BenchmarkComponent("SPY", 0.60),
            BenchmarkComponent("QQQ", 0.40),
        ),
        rebalance_policy=RebalancePolicy.QUARTERLY,
        is_proxy=True,
        proxy_note=(
            "Sixty percent broad large cap, forty percent Nasdaq 100. A reference "
            "for a book that deliberately overweights technology, so the comparison "
            "measures the tilt's execution rather than the tilt itself."
        ),
        is_system=True,
        description="60% S&P 500, 40% Nasdaq 100, rebalanced quarterly.",
    ),
)


def system_benchmark(key: str) -> BenchmarkDefinition | None:
    return next((b for b in SYSTEM_BENCHMARKS if b.key == key), None)


#: Every ticker any shipped benchmark needs. Used to check the data spine can
#: actually serve them before a screen offers them.
SYSTEM_TICKERS: frozenset[str] = frozenset(
    t for b in SYSTEM_BENCHMARKS for t in b.tickers
)


@dataclass(frozen=True, slots=True)
class BenchmarkAvailability:
    """Whether a benchmark can actually be analysed right now.

    A definition is a statement of intent; whether the data spine holds enough
    history for its constituents is a separate question, and the screen has to be
    able to answer it before offering the benchmark rather than after failing.
    """

    definition: BenchmarkDefinition
    available: bool
    missing: tuple[str, ...] = ()
    note: str = ""
    holdings: int = field(default=0)

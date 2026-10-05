"""Draft validation.

Pure: takes a draft plus what the engine knows about each ticker, and returns issues.
No database, no network. That keeps it callable from a keystroke handler as cheaply as
from a save endpoint.

The split between error and warning is the important design decision here. An error is
something that makes the portfolio arithmetically incoherent — weights that do not add
up, a line with no size, the same security twice. A warning is something true and worth
knowing that the user may nonetheless intend: a short common window, a security whose
adjustment basis we could not establish, a very small position. Warnings never block
saving, because a builder that refuses to save work in progress is a builder people
route around.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import date

from ramos.portfolio.cash import CASH_LABEL, is_valid_cash_weight
from ramos.portfolio.types import (
    ConstructionMode,
    PortfolioDraft,
    SecurityFacts,
    Severity,
    ValidationIssue,
    ValidationResult,
)
from ramos.portfolio.weights import WEIGHT_TOLERANCE, weight_total

#: Below this many calendar days of overlap, annualized risk statistics are not worth
#: reporting. Three years is the conventional floor for a stable beta or Sharpe.
MIN_HISTORY_DAYS = 3 * 365

#: A position this small cannot move a portfolio, and is usually a typo — 0.5% typed
#: where 5% was meant. Worth mentioning, never worth blocking.
TINY_WEIGHT = 0.002

#: Concentration worth flagging. Not a rule, a prompt to look.
CONCENTRATED_WEIGHT = 0.35


def validate(
    draft: PortfolioDraft,
    facts: Mapping[str, SecurityFacts] | None = None,
    *,
    min_history_days: int = MIN_HISTORY_DAYS,
) -> ValidationResult:
    """Check a draft and describe everything wrong or notable about it."""
    facts = {k.upper(): v for k, v in (facts or {}).items()}
    issues: list[ValidationIssue] = []

    issues.extend(_structural_issues(draft))
    issues.extend(_sizing_issues(draft))
    issues.extend(_security_issues(draft, facts))

    start, end = common_window(draft, facts)
    issues.extend(_window_issues(draft, facts, start, end, min_history_days))

    return ValidationResult(
        issues=tuple(issues),
        # Cash is part of the weight base, so the figure the meter and the JSON
        # `totals.weight` quote has to include it -- otherwise a valid 80/20 book
        # saves cleanly while the meter beside it reads "20 points under".
        weight_total=weight_total(draft.holdings) + (draft.cash_weight or 0.0),
        common_start=start,
        common_end=end,
    )


def _structural_issues(draft: PortfolioDraft) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []

    if not draft.name.strip():
        issues.append(
            ValidationIssue(
                code="name_missing",
                severity=Severity.ERROR,
                message="Give the portfolio a name.",
                field="name",
            )
        )

    if not draft.holdings:
        issues.append(
            ValidationIssue(
                code="no_holdings",
                severity=Severity.ERROR,
                message="Add at least one holding.",
                field="holdings",
            )
        )

    # Same ticker twice is ambiguous rather than additive: two rows of AAPL at 10% could
    # mean 20%, or one of them is a stale edit. Refuse instead of guessing.
    seen: dict[tuple[str, str], int] = {}
    for h in draft.holdings:
        key = (h.ticker, h.side.value)
        seen[key] = seen.get(key, 0) + 1
    for (ticker, side), count in seen.items():
        if count > 1:
            issues.append(
                ValidationIssue(
                    code="duplicate_ticker",
                    severity=Severity.ERROR,
                    message=f"{ticker} appears {count} times on the {side} side. Combine the rows.",
                    ticker=ticker,
                )
            )

    if draft.rebalance_policy.value == "threshold" and not draft.rebalance_threshold_bps:
        issues.append(
            ValidationIssue(
                code="threshold_missing",
                severity=Severity.ERROR,
                message="Threshold rebalancing needs a band, in basis points.",
                field="rebalance_threshold_bps",
            )
        )

    return issues


def _sizing_issues(draft: PortfolioDraft) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    is_model = draft.construction_mode is ConstructionMode.WEIGHT_MODEL

    for h in draft.holdings:
        if is_model:
            if h.target_weight is None:
                issues.append(
                    ValidationIssue(
                        code="weight_missing",
                        severity=Severity.ERROR,
                        message=f"{h.ticker} has no target weight.",
                        ticker=h.ticker,
                        field="target_weight",
                    )
                )
            elif h.target_weight <= 0:
                issues.append(
                    ValidationIssue(
                        code="weight_not_positive",
                        severity=Severity.ERROR,
                        message=(
                            f"{h.ticker} is sized at {h.target_weight:.2%}. "
                            "Use the short side rather than a negative weight."
                        ),
                        ticker=h.ticker,
                        field="target_weight",
                    )
                )
            elif h.target_weight < TINY_WEIGHT:
                issues.append(
                    ValidationIssue(
                        code="weight_tiny",
                        severity=Severity.WARNING,
                        message=(
                            f"{h.ticker} at {h.target_weight:.2%} is too small to affect "
                            "the portfolio."
                        ),
                        ticker=h.ticker,
                        field="target_weight",
                    )
                )
            elif h.target_weight > CONCENTRATED_WEIGHT:
                issues.append(
                    ValidationIssue(
                        code="weight_concentrated",
                        severity=Severity.WARNING,
                        message=f"{h.ticker} is {h.target_weight:.1%} of the portfolio.",
                        ticker=h.ticker,
                        field="target_weight",
                    )
                )
        elif h.quantity is None:
            issues.append(
                ValidationIssue(
                    code="quantity_missing",
                    severity=Severity.ERROR,
                    message=f"{h.ticker} has no share quantity.",
                    ticker=h.ticker,
                    field="quantity",
                )
            )
        elif h.quantity <= 0:
            issues.append(
                ValidationIssue(
                    code="quantity_not_positive",
                    severity=Severity.ERROR,
                    message=(
                        f"{h.ticker} has a quantity of {h.quantity:g}. "
                        "Use the short side rather than a negative quantity."
                    ),
                    ticker=h.ticker,
                    field="quantity",
                )
            )

    if draft.cash_weight is not None and draft.cash:
        # Two cash statements for one book. `save_version` stores the weight and
        # would silently drop the amount, so this is refused rather than resolved:
        # the comments in `save_version` and `build_view` both rely on it.
        issues.append(
            ValidationIssue(
                code="cash_stated_twice",
                severity=Severity.ERROR,
                message=(
                    f"This portfolio states {CASH_LABEL} as a weight and as an "
                    "amount. Keep one of them."
                ),
                field="cash",
            )
        )

    if draft.cash_weight is not None:
        if not is_model:
            issues.append(
                ValidationIssue(
                    code="cash_weight_not_a_weight_model",
                    severity=Severity.ERROR,
                    message=(
                        f"{CASH_LABEL} is stated as a weight. A share-quantity book "
                        "holds its cash as an amount instead."
                    ),
                    field="cash_weight",
                )
            )
        elif not math.isfinite(draft.cash_weight):
            issues.append(
                ValidationIssue(
                    code="cash_weight_unreadable",
                    severity=Severity.ERROR,
                    message=f"{CASH_LABEL} is not a number. Enter a percentage.",
                    field="cash_weight",
                )
            )
        elif not is_valid_cash_weight(draft.cash_weight):
            # Refused rather than clamped. A negative cash weight is borrowing, which
            # this release does not model, and one above 100% leaves the securities a
            # negative budget -- which would scale a long book into a short one.
            issues.append(
                ValidationIssue(
                    code="cash_weight_out_of_range",
                    severity=Severity.ERROR,
                    message=(
                        f"{CASH_LABEL} is {draft.cash_weight:.2%}. Cash is between "
                        "0% and 100% of the portfolio."
                    ),
                    field="cash_weight",
                )
            )

    if is_model and (draft.holdings or draft.cash_weight is not None):
        # Cash counts toward the total, so securities at 40% and 60% beside 20% cash
        # is a 120% book and is refused as one.
        total = weight_total(draft.holdings) + (draft.cash_weight or 0.0)
        if abs(total - 1.0) > WEIGHT_TOLERANCE:
            gap = (total - 1.0) * 100
            direction = "over" if gap > 0 else "under"
            issues.append(
                ValidationIssue(
                    code="weights_unbalanced",
                    severity=Severity.ERROR,
                    message=(
                        f"Weights total {total:.2%} — {abs(gap):.2f} points {direction}."
                    ),
                    field="target_weight",
                )
            )

    return issues


def _security_issues(
    draft: PortfolioDraft, facts: Mapping[str, SecurityFacts]
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    needs_price = draft.construction_mode is ConstructionMode.POSITION_ACTUAL

    for h in draft.holdings:
        fact = facts.get(h.ticker)

        if fact is None or not fact.known:
            issues.append(
                ValidationIssue(
                    code="unknown_ticker",
                    severity=Severity.ERROR,
                    message=f"{h.ticker} is not a security we hold data for.",
                    ticker=h.ticker,
                    field="ticker",
                )
            )
            continue

        if not fact.first_day:
            issues.append(
                ValidationIssue(
                    code="no_history",
                    severity=Severity.WARNING,
                    message=(
                        f"{h.ticker} has no stored price history yet, so it cannot be "
                        "analyzed. Ingest it first."
                    ),
                    ticker=h.ticker,
                )
            )

        # A quarantined basis is not a data gap, it is a correctness guard: we could not
        # establish whether the vendor's series already embeds dividends, so any total
        # return computed from it would be wrong in an unknown direction.
        if fact.adjustment_basis == "unknown":
            issues.append(
                ValidationIssue(
                    code="basis_unknown",
                    severity=Severity.WARNING,
                    message=(
                        f"{h.ticker}'s adjustment basis could not be established, so it "
                        "is excluded from total-return analytics."
                    ),
                    ticker=h.ticker,
                )
            )

        if needs_price and fact.price is None:
            issues.append(
                ValidationIssue(
                    code="no_price",
                    severity=Severity.ERROR,
                    message=f"{h.ticker} has no price, so the position cannot be valued.",
                    ticker=h.ticker,
                )
            )

    return issues


def common_window(
    draft: PortfolioDraft, facts: Mapping[str, SecurityFacts]
) -> tuple[date | None, date | None]:
    """The date range every holding can cover.

    Starts at the latest history floor and ends at the earliest last day. This is the
    only window over which the portfolio can be evaluated as a whole: a single 2021 IPO
    caps a portfolio of thirty-year names at four years of history, and reporting a
    twenty-year statistic for it would be fiction.
    """
    starts: list[date] = []
    ends: list[date] = []
    for h in draft.holdings:
        fact = facts.get(h.ticker)
        if fact is None or not fact.known:
            continue
        floor = fact.history_floor
        if floor:
            starts.append(floor)
        if fact.last_day:
            ends.append(fact.last_day)

    if not starts or not ends:
        return None, None

    start, end = max(starts), min(ends)
    return (start, end) if start <= end else (None, None)


def _window_issues(
    draft: PortfolioDraft,
    facts: Mapping[str, SecurityFacts],
    start: date | None,
    end: date | None,
    min_history_days: int,
) -> list[ValidationIssue]:
    if not draft.holdings or start is None or end is None:
        if draft.holdings and any(facts.get(h.ticker, SecurityFacts(h.ticker)).known for h in draft.holdings):
            return [
                ValidationIssue(
                    code="no_common_window",
                    severity=Severity.WARNING,
                    message=(
                        "These holdings share no overlapping history, so they cannot be "
                        "compared against each other."
                    ),
                )
            ]
        return []

    span = (end - start).days
    if span >= min_history_days:
        return []

    # Name the security responsible. "Only 2.1 years of history" is a fact; "because
    # RIVN listed in 2021" is something the user can act on.
    limiting = _limiting_ticker(draft, facts, start)
    because = f" — {limiting} starts at {start.isoformat()}" if limiting else ""
    return [
        ValidationIssue(
            code="short_common_window",
            severity=Severity.WARNING,
            message=(
                f"Only {span / 365:.1f} years of shared history{because}. "
                "Long-horizon statistics will be unreliable."
            ),
            ticker=limiting,
        )
    ]


def _limiting_ticker(
    draft: PortfolioDraft, facts: Mapping[str, SecurityFacts], start: date
) -> str | None:
    for h in draft.holdings:
        fact = facts.get(h.ticker)
        if fact and fact.history_floor == start:
            return h.ticker
    return None

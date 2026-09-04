"""The market assumptions this system can actually explain.

Section 5 of the brief asks for a market-assumptions selector and then sets the
condition that decides its whole shape: *only expose an assumption when the
system can explain exactly how it was produced.* Applied honestly, that rules out
most of what such a selector usually contains.

**There are no capital market assumptions here.** Nothing in this platform holds
a forward expected return, and Phase 8's optimizer already refuses to derive one
(max-Sharpe without supplied expected returns is a refusal, not a trailing CAGR).
An assumption set offering "long-term expected return: 7%" would be a number
nobody in this system produced.

What does exist is the **estimation window**, and it is a real assumption with
real consequences. Phase 4's `build_state(lookback=...)` is the one parameter the
risk engine exposes for it, it is stamped into `RiskState` with its own window
dates, observation count and `config_hash`, and it moves the answer materially:
on the reference book, modeled volatility runs 19.47% on the full stored history
and 11.44% on the trailing year, which is a Ramos Risk Score of 67 against 47.
That is the assumption a reader most needs to be able to change and see.

And one basis switch: Phase 5's `PortfolioRiskScore` already carries two probable
ranges, `historical` (sample covariance of stored closes) and `implied` (vendor
options volatilities). The implied one is frequently unavailable — combining
single-name implied volatilities needs a correlation matrix the vendor does not
publish — and when it is, this catalogue offers it and the screen says so. An
unavailable assumption is listed rather than hidden, because a reader who cannot
see that the option was considered assumes it was never possible.

**What an assumption governs, precisely.** It sets the covariance sample the risk
model is estimated on. It therefore moves modeled volatility, the probable range,
the risk score, and the concentration and leverage adjustments that read the risk
payload. It does *not* move Phase 2's realized figures, which keep their own
full-history window and are labelled with it on the screen; and it does not move
the tail adjustment, which is a dimensionless ratio measured on Phase 2's series
and is disclosed as such. Two labelled windows are honest. One unlabelled window
covering both would not be.

This module is pure. It names windows and describes them; the pipeline applies
them.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class AssumptionBasis(str, Enum):
    """Where the volatility in an assumption comes from."""

    #: Sample covariance of stored closes. The input is observed; the covariance
    #: matrix built from it is a model.
    REALIZED = "realized"
    #: Vendor options-implied volatilities. Forward-looking, and only ever
    #: available for the part of the book that has options data.
    IMPLIED = "implied"


@dataclass(frozen=True, slots=True)
class MarketAssumption:
    """One selectable assumption, with everything the screen has to disclose."""

    key: str
    label: str
    basis: AssumptionBasis
    #: Sessions of history the risk model is estimated on. `None` is every
    #: session the shared window holds. Ignored for an implied basis.
    lookback: int | None
    #: What this assumption is, in one line.
    summary: str
    #: How the number is produced. Shown to the reader.
    method: str
    #: Why somebody would choose it, including what it is bad at.
    rationale: str

    @property
    def is_default(self) -> bool:
        return self.key == DEFAULT_KEY


#: The full shared window: the assumption that adds nothing to Phase 4's default.
DEFAULT_KEY = "stored_history"

_REALIZED_METHOD = (
    "Sample covariance of daily total returns over the window, annualized once, "
    "then modeled volatility as the square root of w-transpose-Sigma-w at today's "
    "weights. The 95% six-month range is that volatility read through the shared "
    "1-99 scale. Nothing is shrunk, smoothed or repaired."
)

_IMPLIED_METHOD = (
    "Vendor options-implied volatility per security, as stored by the Phase 4 "
    "forward-risk reader. Combining them into a portfolio figure needs a "
    "correlation matrix the vendor does not publish, so this basis is available "
    "only when Phase 4 can supply one."
)


def assumptions_for(trading_days: int = 252) -> tuple[MarketAssumption, ...]:
    """The catalogue, with year labels derived from the trading-day convention.

    `trading_days` comes from `settings.conventions.trading_days_per_year` so a
    label can never drift from the session count it names.
    """
    five = trading_days * 5
    three = trading_days * 3
    one = trading_days

    return (
        MarketAssumption(
            key=DEFAULT_KEY,
            label="Full stored history",
            basis=AssumptionBasis.REALIZED,
            lookback=None,
            summary="Every session the shared window holds.",
            method=_REALIZED_METHOD,
            rationale=(
                "The longest sample available, so it includes 2008 and 2020 and "
                "is the least sensitive to where the window happens to start. It "
                "is also the slowest to notice that a book's character has "
                "changed."
            ),
        ),
        MarketAssumption(
            key="trailing_5y",
            label="Trailing 5 years",
            basis=AssumptionBasis.REALIZED,
            lookback=five,
            summary=f"The most recent {five} sessions.",
            method=_REALIZED_METHOD,
            rationale=(
                "Long enough to hold a correction and short enough to reflect the "
                "current holdings' recent behaviour. Contains no 2008."
            ),
        ),
        MarketAssumption(
            key="trailing_3y",
            label="Trailing 3 years",
            basis=AssumptionBasis.REALIZED,
            lookback=three,
            summary=f"The most recent {three} sessions.",
            method=_REALIZED_METHOD,
            rationale=(
                "Recent enough to describe today's market regime. Short samples "
                "estimate correlation poorly, and correlation is most of what a "
                "portfolio volatility depends on."
            ),
        ),
        MarketAssumption(
            key="trailing_1y",
            label="Trailing 1 year",
            basis=AssumptionBasis.REALIZED,
            lookback=one,
            summary=f"The most recent {one} sessions.",
            method=_REALIZED_METHOD,
            rationale=(
                "The most responsive and the least reliable. One calm year reads "
                "as a low-risk book, which is how a quiet market comes to look "
                "like a safe portfolio."
            ),
        ),
        MarketAssumption(
            key="implied",
            label="Options-implied",
            basis=AssumptionBasis.IMPLIED,
            lookback=None,
            summary="What the options market currently prices.",
            method=_IMPLIED_METHOD,
            rationale=(
                "Forward-looking rather than historical, and the only assumption "
                "here that is not a statement about the past. Available only for "
                "the part of a book that has stored options data."
            ),
        ),
    )


def assumption(key: str, *, trading_days: int = 252) -> MarketAssumption:
    """Resolve a key, falling back to the default rather than raising.

    An unknown key arrives from a hand-edited query string. Falling back to the
    full stored history is the conservative reading: it is Phase 4's own default,
    so an unrecognized assumption cannot quietly select a shorter, flattering
    window.
    """
    catalogue = assumptions_for(trading_days)
    for item in catalogue:
        if item.key == key:
            return item
    return catalogue[0]


__all__ = [
    "AssumptionBasis",
    "DEFAULT_KEY",
    "MarketAssumption",
    "assumption",
    "assumptions_for",
]

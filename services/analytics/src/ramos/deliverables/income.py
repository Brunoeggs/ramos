"""Trailing income and fund expense. Two estimates, never one number.

What exists in this database decides what this module may say, and the data
reality is narrow:

* **Dividends are real.** 729 rows across eight securities in `corporate_action`,
  with an `amount` and an `amount_on_current_basis` — the latter restated so a
  pre-split payment is comparable with a post-split share count. So a trailing
  realized income figure is a measurement.
* **Expense ratios are real, for funds the risk ingest has seen.**
  `security.expense_ratio` is written from the vendor's fund profile by
  `pipeline.riskdata.refresh_fund_holdings`, so a fund is covered once
  `ramos.jobs.ingest_risk` has run for it and not before. Where it is absent this
  module reports absent. It does not fall back to an average, a category default,
  or zero — a fund whose fee is unknown is not a fund with no fee, and a
  portfolio-level drag computed over the funds that happen to have data would
  understate the whole book while looking complete.
* **Forward income does not exist.** The vendor publishes a next-dividend date the
  ingest never fetches. So `IncomeBasis.FORWARD_INDICATED` is a name in the enum
  and nothing produces one. §37's prohibition on labelling trailing income as
  forecast is enforced by there being no forecast to mislabel.

One subtlety that is easy to get wrong and invisible afterwards. This platform
stores each security's closes on **whatever basis the vendor returned**, and
records which basis that is per security: of the ten securities here, AAPL's
closes already include its dividends and the rest do not. Phase 2 adds dividends
back only for the price-return ones. So a trailing income figure sits *outside*
the reported return for eight securities and *inside* it for one, and presenting
the two as additive would double-count exactly one holding. `IncomeLine` carries
the flag, `summary` counts the affected weight, and the screen says which is
which. Nothing is silently adjusted, because the adjustment would be a claim
about a return the reader is looking at on another page.

There is deliberately no total. Advisor fees, trading costs, spreads and tax are
not here, and a single "cost of ownership" figure would be read as though they
were — §38's warning, made structural by `IncomeCostSummary` having no such field.
"""

from __future__ import annotations

import math
from collections.abc import Mapping

from ramos.deliverables.types import (
    CostLine,
    IncomeBasis,
    IncomeCostSummary,
    IncomeLine,
    IncomeStatus,
)

#: Below this share of gross weight, an estimate is reported as unavailable
#: rather than partial. A yield computed over a fifth of a book is not a
#: portfolio yield in any sense a reader would assume, and calling it partial
#: invites it to be quoted anyway.
MINIMUM_COVERAGE = 0.50


def summary(
    *,
    weights: Mapping[str, float],
    prices: Mapping[str, float],
    trailing_dividends: Mapping[str, tuple[float, int]],
    expense_ratios: Mapping[str, float],
    total_return_tickers: frozenset[str] = frozenset(),
    fund_tickers: frozenset[str] = frozenset(),
    window_start: str = "",
    window_end: str = "",
    nav: float | None = None,
) -> IncomeCostSummary:
    """Assemble both estimates from data the caller has already read.

    `trailing_dividends` maps ticker to `(dividends per share, payment count)`
    over the trailing window, on the current share basis. `weights` are signed
    NAV fractions.

    Coverage is measured on **gross** weight, following the reasoning Phase 6
    settled: a long/short book can be fully covered on net while a large gross
    sleeve is missing, and net coverage would report that as complete.
    """
    gross = math.fsum(abs(w) for w in weights.values())

    income: list[IncomeLine] = []
    covered_income = 0.0
    notes: list[str] = []
    inside_return = 0.0

    for ticker in sorted(weights):
        w = float(weights[ticker])
        price = prices.get(ticker)
        priced = (
            price is not None
            and not isinstance(price, bool)
            and math.isfinite(float(price))
            and float(price) > 0.0
        )
        dps, payments = trailing_dividends.get(ticker, (None, 0))  # type: ignore[assignment]

        if dps is None or not priced:
            income.append(
                IncomeLine(
                    ticker=ticker,
                    weight=w,
                    price=float(price) if priced else None,
                    dividends_per_share=None,
                    yield_on_price=None,
                    weighted_yield=None,
                    payments=0,
                    covered=False,
                    note=(
                        "No stored close, so a yield cannot be formed."
                        if not priced
                        else "No dividend history stored for this security."
                    ),
                )
            )
            continue

        y = float(dps) / float(price)  # type: ignore[arg-type]
        if not math.isfinite(y):
            continue
        includes = ticker in total_return_tickers
        if includes:
            inside_return += abs(w)
        income.append(
            IncomeLine(
                ticker=ticker,
                weight=w,
                price=float(price),  # type: ignore[arg-type]
                dividends_per_share=float(dps),  # type: ignore[arg-type]
                yield_on_price=y,
                # Signed weight, deliberately. A short pays the dividend rather
                # than receiving it, so its income contribution is negative, and
                # taking the magnitude would credit a short seller with income
                # they owe.
                weighted_yield=w * y,
                payments=int(payments or 0),
                covered=True,
                return_includes_dividends=includes,
            )
        )
        covered_income += abs(w)

    costs: list[CostLine] = []
    covered_cost = 0.0
    for ticker in sorted(weights):
        w = float(weights[ticker])
        # Only a fund can have an expense ratio. A single stock with no ratio is
        # not missing data, so it is not counted against coverage either — a
        # portfolio of ten stocks and no funds has complete cost coverage and a
        # drag of zero, which is the true answer.
        if ticker not in fund_tickers:
            continue
        er = expense_ratios.get(ticker)
        ok = (
            er is not None
            and not isinstance(er, bool)
            and math.isfinite(float(er))
            and float(er) >= 0.0
        )
        costs.append(
            CostLine(
                ticker=ticker,
                weight=w,
                expense_ratio=float(er) if ok else None,  # type: ignore[arg-type]
                # A short fund refunds its fee rather than paying it, so the sign
                # rides through here as it does for income.
                weighted_expense=(w * float(er)) if ok else None,  # type: ignore[arg-type]
                covered=bool(ok),
                note="" if ok else "No expense ratio is stored for this fund.",
            )
        )
        if ok:
            covered_cost += abs(w)

    fund_gross = math.fsum(abs(float(weights[t])) for t in weights if t in fund_tickers)

    income_coverage = (covered_income / gross) if gross > 0.0 else 0.0
    cost_coverage = (covered_cost / fund_gross) if fund_gross > 0.0 else 1.0

    income_status = _status(income_coverage, any(l.covered for l in income))
    if fund_gross <= 0.0:
        # No funds at all: the drag is zero and that is a measurement, not a gap.
        cost_status = IncomeStatus.AVAILABLE
        notes.append("This book holds no funds, so there is no fund expense to carry.")
    else:
        cost_status = _status(cost_coverage, any(l.covered for l in costs))

    if cost_status is IncomeStatus.UNAVAILABLE and fund_gross > 0.0:
        notes.append(
            "No expense ratio is stored for any fund in this book, so the fund "
            "expense drag is not estimated. The vendor publishes the field and the "
            "risk ingest writes it, so this means the ingest has not yet run for "
            "these funds rather than that the data cannot be had."
        )
    if income_status is not IncomeStatus.UNAVAILABLE and inside_return > 0.0:
        notes.append(
            f"{inside_return * 100:.1f}% of the book by gross weight is held in "
            "securities whose stored closes already include their dividends, so "
            "for that part this income is already inside the reported total "
            "return rather than additional to it."
        )
    notes.append(
        "Trailing realized dividends over the window shown, on the current share "
        "basis. Not a forecast: nothing in this system holds a forward or "
        "indicated dividend rate."
    )
    notes.append(
        "Advisor fees, trading commissions, spreads and tax are not included, and "
        "no total is offered, because none of them is recorded anywhere here."
    )

    return IncomeCostSummary(
        income_status=income_status,
        cost_status=cost_status,
        basis=IncomeBasis.TRAILING_REALIZED,
        window_start=window_start,
        window_end=window_end,
        income=tuple(income),
        costs=tuple(costs),
        income_coverage=income_coverage,
        cost_coverage=cost_coverage,
        nav=nav,
        notes=tuple(notes),
    )


def _status(coverage: float, any_covered: bool) -> IncomeStatus:
    if not any_covered or coverage < MINIMUM_COVERAGE:
        return IncomeStatus.UNAVAILABLE
    if coverage < 0.999:
        return IncomeStatus.PARTIAL
    return IncomeStatus.AVAILABLE

"""Transition orchestration: resolve two pinned versions, price them, blot them.

The pure arithmetic is `ramos.deliverables.transition`. This module's whole job is
getting the two weight vectors into the **signed NAV-fraction** basis that module
requires, which is the step every phase of this project has got wrong at least
once:

* Phase 2 documented it (`series.py`): the return engine reads `1 − Σw` as cash,
  so a gross-normalised vector books a phantom cash residual the moment a short
  exists.
* Phase 6's review found it again in the coverage rescale, inventing 14.3% cash on
  a partially-covered long/short book.
* Phase 6's review found the *other* half of it in coverage itself, where share
  counts were being weighed as though they were values — 400 shares of a $70
  stock counting the same as 300 of a $400 one.

So there is one resolver here, `version_weights`, both sides go through it, and it
values quantities rather than counting them.

NAV is the other thing that has to be decided rather than assumed. A
`position_actual` version has a real one: signed quantities at the valuation
close, plus stored cash. A `weight_model` version has none — it is a
specification, not a holding — so a value has to be supplied, and the plan records
where it came from in `nav_source` rather than letting a default masquerade as a
measurement.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from ramos.db import deliverables as store
from ramos.db import portfolios as portfolio_store
from ramos.db import scenarios as scenario_store
from ramos.deliverables import income as income_engine
from ramos.deliverables import tax as tax_engine
from ramos.deliverables import transition as engine
from ramos.deliverables.types import (
    SharePolicy,
    TradeIntent,
    TransitionPlan,
    TransitionStatus,
    sanitize,
)
from ramos.portfolio.types import ConstructionMode

#: The portfolio value a weight-model transition is sized against when none is
#: supplied. A round number, stated on the screen and in `nav_source`, chosen so
#: the notional column reads as an illustration rather than as a balance. Turnover
#: and every weight are scale-free; only the currency columns depend on it.
DEFAULT_NAV = 1_000_000.0

#: The trailing window for the income estimate. One year, so a quarterly payer
#: contributes four payments and an annual payer one.
INCOME_WINDOW_DAYS = 365


class VersionNotFound(LookupError):
    pass


class NonPositiveValue(ValueError):
    """A quantity book whose holdings and cash do not add up to a positive value.

    Its own category rather than a generic error, because it must never be
    confused with a weight model's absent value. Review found the two collapsed:
    a margined book whose NAV came out at −10,000 fell through to the weight-model
    branch, was assigned an assumed 1,000,000, and produced −500% weights against
    it — reporting six million dollars of starting cash for a book worth minus ten
    thousand. A weight model has no value; this has a value and it is unusable.
    """


def version_weights(
    conn: Any, portfolio_id: str, version_no: int | None
) -> tuple[dict[str, float], dict[str, Any], float, dict[str, float]]:
    """Signed NAV-fraction weights for one pinned version, plus its record.

    Returns `(weights, record, nav, prices)`. For a quantity book the NAV is real
    — signed quantities at the latest close plus stored cash — and the weights are
    derived from it. For a weight book the weights are the stored specification
    and the NAV is 0.0, meaning "not derivable here"; the caller supplies one.

    Raises `NonPositiveValue` when a quantity book prices out at or below zero.
    """
    record = portfolio_store.get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        raise VersionNotFound(f"{portfolio_id} v{version_no}")

    draft = portfolio_store.as_draft(record)
    prices = scenario_store.latest_closes(conn, draft.tickers)
    cash_amount = float(draft.cash or 0.0)

    if draft.construction_mode is ConstructionMode.POSITION_ACTUAL:
        values: dict[str, float] = {}
        for holding in draft.holdings:
            # `or 0.0` on the size was the one place this function was less
            # careful than the line below it: an absent quantity became a
            # position worth nothing, silently dropped out of the NAV and out of
            # the trade set, and the cash still reconciled because both routes
            # agreed about a holding neither could see. An absent size is a
            # refusal, the same as an absent price would be if it decided one.
            if holding.signed_quantity is None:
                raise NonPositiveValue(
                    f"{holding.ticker} has no quantity recorded, so this version "
                    "cannot be valued. A position of unknown size is not a "
                    "position of no size."
                )
            quantity = float(holding.signed_quantity)
            price = prices.get(holding.ticker)
            # No price means no value, not a value of `quantity`. A share count
            # and a currency amount are different units, and adding them produces
            # a NAV that is wrong by whatever the missing price was.
            values[holding.ticker] = quantity * price if price else 0.0
        nav = math.fsum(values.values()) + cash_amount
        if not math.isfinite(nav) or nav <= 0.0:
            # `if nav` would have accepted a negative one and divided by it,
            # turning a 50,000 holding against a 60,000 margin debit into a
            # weight of −5.0. Every downstream number then describes a book that
            # does not exist.
            raise NonPositiveValue(
                f"This version's holdings and cash price out at {nav:,.2f}. A "
                "transition cannot be sized against a portfolio with no positive "
                "value."
            )
        weights = {t: v / nav for t, v in values.items()}
        return weights, record, nav, prices

    missing = [h.ticker for h in draft.holdings if h.signed_weight is None]
    if missing:
        raise NonPositiveValue(
            f"{', '.join(sorted(missing))} {'has' if len(missing) == 1 else 'have'} "
            "no target weight recorded, so this version does not specify a book. "
            "A weight of unknown size is not a weight of zero."
        )
    weights = {h.ticker: float(h.signed_weight) for h in draft.holdings}
    return weights, record, 0.0, prices


def build(
    conn: Any,
    *,
    source_portfolio_id: str,
    target_portfolio_id: str,
    source_version_no: int | None = None,
    target_version_no: int | None = None,
    nav: float | None = None,
    share_policy: SharePolicy = SharePolicy.FRACTIONAL,
    valuation_date: date | None = None,
) -> tuple[TransitionPlan, dict[str, Any]]:
    """Resolve both sides and produce the blotter, with income, cost and tax.

    Returns `(plan, extras)` where `extras` carries the income/cost summary and
    the tax estimate. They are separate from the plan because they are separate
    claims: the blotter is arithmetic on two specifications, while income is a
    measurement over a past window and tax is an estimate that this database
    cannot currently make at all.
    """
    try:
        src_w, src_rec, src_nav, src_prices = version_weights(
            conn, source_portfolio_id, source_version_no
        )
    except NonPositiveValue as exc:
        return _unusable(
            conn,
            source_portfolio_id,
            target_portfolio_id,
            source_version_no,
            target_version_no,
            str(exc),
            share_policy,
            valuation_date,
        )
    try:
        tgt_w, tgt_rec, _tgt_nav, tgt_prices = version_weights(
            conn, target_portfolio_id, target_version_no
        )
    except NonPositiveValue as exc:
        return _unusable(
            conn,
            source_portfolio_id,
            target_portfolio_id,
            source_version_no,
            target_version_no,
            str(exc),
            share_policy,
            valuation_date,
        )

    prices = {**tgt_prices, **src_prices}
    resolved_nav, nav_source = _resolve_nav(nav, src_nav, src_rec)
    as_of = valuation_date or _latest_session(conn) or date.today()

    plan = engine.plan(
        source_weights=src_w,
        target_weights=tgt_w,
        prices=prices,
        nav=resolved_nav,
        valuation_date=as_of.isoformat(),
        source_portfolio_id=str(source_portfolio_id),
        target_portfolio_id=str(target_portfolio_id),
        source_version_id=str(src_rec.get("version_id") or "") or None,
        source_version_no=src_rec.get("version_no"),
        target_version_id=str(tgt_rec.get("version_id") or "") or None,
        target_version_no=tgt_rec.get("version_no"),
        share_policy=share_policy,
        nav_source=nav_source,
    )

    extras = {
        "income_cost": sanitize(
            income_summary(conn, tgt_w, prices, nav=resolved_nav, as_of=as_of).as_dict()
        ),
        "tax": sanitize(
            tax_estimate(conn, plan, src_rec.get("version_id"), as_of=as_of).as_dict()
        ),
        "source_name": src_rec.get("name"),
        "target_name": tgt_rec.get("name"),
    }
    return plan, extras


def _unusable(
    conn: Any,
    source_portfolio_id: str,
    target_portfolio_id: str,
    source_version_no: int | None,
    target_version_no: int | None,
    note: str,
    share_policy: SharePolicy,
    valuation_date: date | None,
) -> tuple[TransitionPlan, dict[str, Any]]:
    """A refusal that names the real reason rather than an assumed value."""
    as_of = valuation_date or date.today()
    plan = TransitionPlan(
        status=TransitionStatus.INVALID_NAV,
        source_portfolio_id=str(source_portfolio_id),
        source_version_id=None,
        source_version_no=source_version_no,
        target_portfolio_id=str(target_portfolio_id),
        target_version_id=None,
        target_version_no=target_version_no,
        valuation_date=as_of.isoformat(),
        nav=0.0,
        nav_source="",
        share_policy=share_policy,
        note=note,
    )
    return plan, {"income_cost": None, "tax": None}


def _resolve_nav(
    supplied: float | None, derived: float, record: Mapping[str, Any]
) -> tuple[float, str]:
    if supplied is not None and supplied > 0:
        return float(supplied), "supplied for this transition"
    if derived > 0:
        return derived, "the source version's holdings at the latest close, plus cash"
    return (
        DEFAULT_NAV,
        f"an assumed {DEFAULT_NAV:,.0f}: this is a weight model, which specifies "
        "proportions and holds no value. Turnover and every weight are unaffected "
        "by the figure; only the currency columns scale with it.",
    )


def _latest_session(conn: Any) -> date | None:
    row = conn.execute(
        "SELECT max(day) FROM price_bar WHERE session = 'r'"
    ).fetchone()
    return row[0] if row and row[0] else None


# ============================================================ income and cost


def income_summary(
    conn: Any,
    weights: Mapping[str, float],
    prices: Mapping[str, float],
    *,
    nav: float | None,
    as_of: date,
):
    """Trailing income and fund expense for one weight vector."""
    tickers = sorted(weights)
    start = date.fromordinal(as_of.toordinal() - INCOME_WINDOW_DAYS)
    dividends = store.trailing_dividends(
        conn, tickers, start=start.isoformat(), end=as_of.isoformat()
    )
    facts = store.security_costs(conn, tickers)

    # A security the vendor flags as paying no dividend is a measured zero, not a
    # gap. Without this, a book holding one non-payer reported partial coverage
    # forever and its yield stayed flagged as incomplete, which reads as "we could
    # not find out" about a company that simply does not pay. Only an explicit
    # `False` counts: a `None` means the vendor did not say and stays an absence,
    # so the engine's own missing-is-not-zero rule is untouched.
    for ticker, fact in facts.items():
        if fact.get("has_dividend") is False and ticker not in dividends:
            dividends[ticker] = (0.0, 0)

    return income_engine.summary(
        weights=weights,
        prices=prices,
        trailing_dividends=dividends,
        expense_ratios={
            t: f["expense_ratio"] for t, f in facts.items()
            if f.get("expense_ratio") is not None
        },
        # Which securities' stored closes already contain their dividends. Getting
        # this from the reconciliation classifier rather than assuming a uniform
        # basis is the difference between income that adds to the reported return
        # and income that is already inside it.
        total_return_tickers=frozenset(
            t for t, f in facts.items() if f.get("price_basis") == "total_return"
        ),
        fund_tickers=frozenset(
            t for t, f in facts.items() if f.get("asset_type") in ("etf", "fund")
        ),
        window_start=start.isoformat(),
        window_end=as_of.isoformat(),
        nav=nav,
    )


# ============================================================ tax


#: Which trade intents realize a taxable gain. A cover is not a sale of a long
#: lot, and reading the sign alone cannot tell them apart — which is exactly why
#: `TradeIntent` exists rather than only `TradeAction`.
_TAXABLE = frozenset(
    {TradeIntent.TRIM_LONG, TradeIntent.CLOSE_LONG, TradeIntent.FLIP_TO_SHORT}
)

#: A reversal is two trades wearing one row: the long is sold, then a short is
#: opened. Only the first is a disposal of something owned. Passing the whole
#: quantity made the short leg fall through to "no lot covers these shares",
#: which is true but reads as a data gap — and forced every reversal to report
#: `PARTIAL`, telling the user more lot data would complete a figure that was
#: already complete. A short sale has no basis until it is covered; that is the
#: tax code, not a missing row.
_FLIPS = frozenset({TradeIntent.FLIP_TO_SHORT})


def tax_estimate(conn: Any, plan: TransitionPlan, version_id: Any, *, as_of: date):
    """Gain exposure from the plan's sells, against lots that actually exist.

    Returns `data_unavailable` for every portfolio in this database, because no
    position carries a cost basis and `tax_lot` is empty. The path is implemented
    and tested anyway: both columns are real, user-entered fields that have
    shipped since Phase 0, and an unavailable branch whose code has never run is
    a crash waiting for the first person to fill them in.
    """
    sales: list[tax_engine.Sale] = []
    for line in plan.lines:
        if line.intent not in _TAXABLE:
            continue
        if line.delta_quantity is None or line.price is None:
            continue
        sold = abs(line.delta_quantity)
        if line.intent in _FLIPS and line.start_quantity is not None:
            # Only the owned part is disposed of. The rest opens a short.
            sold = min(sold, abs(line.start_quantity))
        if sold <= 0.0:
            continue
        sales.append(
            tax_engine.Sale(ticker=line.ticker, quantity=sold, price=line.price)
        )

    lots: dict[str, list[tax_engine.Lot]] = {}
    if version_id:
        for ticker, rows in store.tax_lots(conn, str(version_id)).items():
            lots[ticker] = [
                tax_engine.Lot(
                    quantity=r["quantity"],
                    cost_basis_per_share=r["cost_basis_per_share"],
                    open_date=r["open_date"],
                    source=tax_engine.LotSource(r["source"]),
                    long_term_flag=r["long_term_flag"],
                )
                for r in rows
            ]
    return tax_engine.estimate(sales, lots, as_of=as_of)


# ============================================================ persistence


def save(
    conn: Any, plan: TransitionPlan, extras: Mapping[str, Any], *, user_id: str | None = None
) -> str:
    """Store a plan. Refused when either side is not a pinned version.

    §29: both sides must be immutable versions, so reading an old transition can
    never resolve "current" again. A plan whose source or target has no version id
    could not honour that, so it is not storable rather than storable-and-wrong.
    """
    if not plan.source_version_id or not plan.target_version_id:
        raise ValueError(
            "A transition can only be stored against two pinned versions."
        )
    payload = sanitize({**plan.as_dict(), **dict(extras)})
    return store.create_transition(
        conn,
        source_version_id=plan.source_version_id,
        target_version_id=plan.target_version_id,
        valuation_date=plan.valuation_date,
        nav=plan.nav,
        share_policy=plan.share_policy.value,
        status=plan.status.value,
        config_hash=config_hash(plan),
        result=payload,
        user_id=user_id,
    )


def config_hash(plan: TransitionPlan) -> str:
    from ramos.deliverables.types import _hash

    return _hash(
        {
            "transition_model_version": plan.model_version,
            "source_version_id": plan.source_version_id,
            "target_version_id": plan.target_version_id,
            "valuation_date": plan.valuation_date,
            "nav": plan.nav,
            "share_policy": plan.share_policy.value,
        }
    )


def payload(plan: TransitionPlan, extras: Mapping[str, Any] | None = None) -> dict[str, Any]:
    out = plan.as_dict()
    if extras:
        out.update(dict(extras))
    out["config_hash"] = config_hash(plan)
    return sanitize(out)


def versions(conn: Any, portfolio_id: str) -> Sequence[Mapping[str, Any]]:
    return portfolio_store.list_versions(conn, portfolio_id)


__all__ = [
    "DEFAULT_NAV",
    "TransitionStatus",
    "VersionNotFound",
    "build",
    "config_hash",
    "income_summary",
    "payload",
    "save",
    "tax_estimate",
    "version_weights",
    "versions",
]

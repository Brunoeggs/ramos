"""A fund constituent's stored metadata, and what reconciliation actually means.

THE PRODUCTION DEFECT. `load_fund_holdings` selected four columns --
`constituent_ticker, weight, sector_raw, c.asset_type` -- from a table that
stores thirteen, and built every constituent as
`kind=(asset_type or "stock")`. Most fund constituents are not top-level Ramos
securities and were never meant to be: a fund's USD balance and its written
options have no `security` row. So the fund's OWN published classification was
read out of the database and discarded one function later, and everything the
master could not resolve became a share.

And two independent reconciliation defects on top of it, both of which made
`LookThrough.available` false for funds whose data is sound:

- `expand` booked a fund's residual only `if residual_weight > 0.0`. A
  Bloomberg fund whose published weights total just over one has a NEGATIVE
  residual -- EGGQ's is -0.00108317 -- and the guard dropped it silently while
  still booking the contributions, so the table was out by exactly the
  overshoot against a 1e-9 tolerance.
- the residual was read from a column rounded independently of the rows it
  summarises. Both are `numeric(12,8)`, so `Σ weights + residual_weight` need
  not be exactly one -- enough to fail EGGY, whose weights sum to 0.99999998.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.risk.lookthrough import (
    KIND_CASH,
    KIND_DERIVATIVE,
    KIND_ETF,
    KIND_STOCK,
    KIND_UNKNOWN,
    Constituent,
    FundHoldings,
    classify_kind,
    expand,
)

TODAY = date(2026, 9, 21)


def _fund(ticker: str, constituents, *, residual: float | None = None) -> FundHoldings:
    """A fund holding exactly these constituents.

    `residual` defaults to the honest complement, which is what both writers
    store. A test that wants the summary to DISAGREE with the rows passes one.
    """
    total = sum(c.weight for c in constituents)
    return FundHoldings(
        ticker=ticker,
        as_of=TODAY,
        constituents=tuple(constituents),
        disclosed_weight=total,
        residual_weight=round(1.0 - total, 8) if residual is None else residual,
        disclosed_count=len(constituents),
        available=True,
    )


def _eggish(ticker: str, total: float, n: int = 4) -> FundHoldings:
    """A fund whose constituents sum to exactly `total`, as EGG* do."""
    per = round(total / n, 8)
    cs = [Constituent(ticker=f"{ticker}C{i}", weight=per) for i in range(n - 1)]
    cs.append(Constituent(ticker=f"{ticker}C{n - 1}", weight=round(total - per * (n - 1), 8)))
    return _fund(ticker, cs)


# ============================================================ the classifier


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"asset_class": "Equities", "security_type": "Common Stock"}, KIND_STOCK),
        ({"security_type": "ETF"}, KIND_ETF),
        ({"asset_class": "Govt", "security_type": "US GOVERNMENT"}, "bond"),
        ({"asset_class": "Cash"}, KIND_CASH),
        ({"security_type": "Currency"}, KIND_CASH),
        # The one signal that is not a word match: a ticker identical to its
        # own currency. A fact about the row, not a guess about the name.
        ({"ticker": "USD", "currency": "USD"}, KIND_CASH),
    ],
)
def test_the_classifier_reads_what_the_metadata_says(kwargs, expected):
    assert classify_kind(**kwargs) == expected


def test_a_derivative_is_a_derivative_even_when_its_metadata_also_says_equity():
    """ORDER MATTERS, and this is why it is documented rather than incidental.

    "Equity Option" contains both words. Checking equity first makes a written
    call an equity holding -- the exact failure this whole change exists to
    stop, arrived at a different way.
    """
    assert classify_kind(asset_class="Equities", security_type="Equity Option") == (
        KIND_DERIVATIVE
    )
    assert classify_kind(security_type2="Put Option") == KIND_DERIVATIVE


@pytest.mark.parametrize("kwargs", [{}, {"asset_class": "Zorble"}, {"ticker": "AAPL"}])
def test_metadata_that_names_nothing_yields_nothing(kwargs):
    """`""`, never a guess. The caller decides what an absence means, and for
    a Bloomberg row it means `unknown` rather than `stock`."""
    assert classify_kind(**kwargs) == ""


# ================================================ I.1-I.4: metadata survives


def test_a_bloomberg_equity_with_no_master_row_keeps_its_sector():
    """I.1. The whole point. No `security` row, so nothing to enrich from --
    and the fund's own GICS classification is the only one this name will
    ever have."""
    c = Constituent(
        ticker="ZZEQ", weight=0.5, gics_sector="Information Technology"
    )
    assert c.sector == "Information Technology"

    look = expand({"F": 1.0}, {"F": _fund("F", [c])}, fund_tickers=["F"])
    exposure = next(e for e in look.exposures if e.ticker == "ZZEQ")
    assert exposure.sector == "Information Technology"


def test_an_option_absent_from_the_master_is_not_a_stock():
    """I.2. It was, and it was counted as equity exposure."""
    c = Constituent(
        ticker="ZZ 260116C00100000", weight=-0.03,
        asset_class="Equities", security_type="Equity Option",
    )
    assert classify_kind(
        asset_class=c.asset_class, security_type=c.security_type
    ) == KIND_DERIVATIVE
    assert KIND_STOCK != KIND_DERIVATIVE


def test_cash_is_not_a_stock():
    """I.3. A fund's USD balance was an equity holding."""
    assert classify_kind(ticker="USD", currency="USD") == KIND_CASH
    assert classify_kind(asset_class="Cash", security_type="Currency") == KIND_CASH


def test_the_master_enriches_a_gap_and_never_overrides_a_real_classification():
    """I.4. Precedence, both directions.

    A blank master value must not displace a real Bloomberg one -- that is the
    direction that loses data and the direction that is easy to get wrong.
    """
    both = Constituent(
        ticker="ZZ", weight=0.1,
        gics_sector="Health Care", sector_canonical="Financials",
    )
    assert both.sector == "Health Care", "the master overrode Bloomberg"

    only_master = Constituent(ticker="ZZ", weight=0.1, sector_canonical="Financials")
    assert only_master.sector == "Financials", "the master failed to enrich a gap"

    blank_master = Constituent(
        ticker="ZZ", weight=0.1, gics_sector="Health Care", sector_canonical=""
    )
    assert blank_master.sector == "Health Care"


def test_the_vendor_sector_still_behaves_exactly_as_it_did():
    """A vendor row carries `sector_raw` and no GICS. Unchanged."""
    c = Constituent(ticker="ZZ", weight=0.1, sector_raw="Technology")
    assert c.sector == "Technology"


def test_the_two_taxonomies_are_never_mixed():
    """BICS sits beside GICS and is never a fallback for it.

    A column that sometimes holds one taxonomy and sometimes another is a
    column nobody can aggregate -- the same rule the client workbook applies.
    """
    c = Constituent(ticker="ZZ", weight=0.1, bics_sector="Technology")
    assert c.bics_sector == "Technology"
    assert c.sector == ""


# ====================================== I.5-I.7: what reconciliation means


def test_an_egg_like_fund_summing_just_under_one_reconciles():
    """I.5. EGGY: 0.99999998.

    Both the rows and the residual are `numeric(12,8)` and rounded
    independently, so their sum need not be exactly one. The drift is under
    1e-8 and the tolerance is 1e-9 -- enough to fail a fund whose data is
    entirely sound.
    """
    look = expand({"EGGY": 1.0}, {"EGGY": _eggish("EGGY", 0.99999998)},
                  fund_tickers=["EGGY"], today=TODAY)
    assert look.reconciled, look.warnings
    assert look.available


def test_an_egg_like_fund_summing_just_over_one_is_carried_not_renormalized():
    """I.6. EGGQ: 1.00108317, and the documented semantics for it.

    Bloomberg publishes a fund's whole book and its weights can total just
    over one. The vendor path scales such a fund back at ingest; the Bloomberg
    path deliberately does not, because these are published figures.

    So the overshoot is carried as a NEGATIVE residual. Nothing is scaled:
    every constituent weight is exactly what was published, the total still
    equals the portfolio, and the excess is named rather than absorbed.
    """
    look = expand({"EGGQ": 1.0}, {"EGGQ": _eggish("EGGQ", 1.00108317)},
                  fund_tickers=["EGGQ"], today=TODAY)
    assert look.reconciled, look.warnings
    assert look.residual_weight == pytest.approx(-0.00108317, abs=1e-12)

    # Not renormalized: the constituents still add to what was published.
    booked = sum(e.effective for e in look.exposures)
    assert booked == pytest.approx(1.00108317, abs=1e-9)

    # And it is disclosed rather than absorbed.
    assert any("more than 100%" in w for w in look.warnings)
    assert any("EGGQ" in w for w in look.warnings)


def test_one_over_disclosing_fund_no_longer_voids_the_whole_table():
    """The cost of the old behaviour, which is what was actually reported.

    `reconciled` is one flag for the whole look-through, so a single fund
    whose weights totalled 100.108% took every other fund's exposures down
    with it.
    """
    funds = {
        "EGGQ": _eggish("EGGQ", 1.00108317),
        "EGGS": _eggish("EGGS", 1.0),
        "EGGY": _eggish("EGGY", 0.99999998),
    }
    look = expand({"EGGQ": 0.34, "EGGS": 0.33, "EGGY": 0.33}, funds,
                  fund_tickers=list(funds), today=TODAY)
    assert look.reconciled, look.warnings
    assert look.available


def test_a_negative_option_weight_survives_expansion():
    """I.7. A short leg inside a fund is a short, and stays one.

    Taking an absolute value here would report a fund's hedge as a second long
    position -- the same rule Phase 4 applies to risk contributions.
    """
    fund = _fund("F", [
        Constituent(ticker="LONG", weight=1.04),
        Constituent(ticker="SHORTOPT", weight=-0.04,
                    asset_class="Equities", security_type="Equity Option"),
    ])
    look = expand({"F": 1.0}, {"F": fund}, fund_tickers=["F"], today=TODAY)
    short = next(e for e in look.exposures if e.ticker == "SHORTOPT")
    assert short.effective == pytest.approx(-0.04)
    assert look.reconciled

    # And the sign survives a short position IN the fund: two negatives.
    look = expand({"F": -1.0}, {"F": fund}, fund_tickers=["F"], today=TODAY)
    short = next(e for e in look.exposures if e.ticker == "SHORTOPT")
    assert short.effective == pytest.approx(0.04)


def test_a_fund_whose_summary_disagrees_with_its_rows_still_refuses():
    """THE CHECK THE FIX MUST NOT DELETE.

    Booking `1 − Σ` as the residual makes the expansion close by construction,
    so an arithmetic-only reconciliation test would be unfalsifiable -- which
    is worse than the tolerance being wrong. What stays falsifiable is the
    summary row disagreeing with the rows it summarises, and that is the real
    data defect: two records written from different data, with no way to tell
    here which is right.
    """
    broken = _fund(
        "BAD",
        [Constituent("AAA", 0.8), Constituent("BBB", 0.8)],
        residual=0.0,  # claims nothing undisclosed, while the rows total 1.6
    )
    look = expand({"BAD": 1.0}, {"BAD": broken}, today=TODAY)
    assert not look.reconciled
    assert not look.available
    assert any("do not add up to the same fund" in w for w in look.warnings)
    assert any("BAD" in w for w in look.warnings)


def test_the_slack_is_storage_precision_and_not_a_fudge():
    """It admits `numeric(12,8)` rounding and nothing wider.

    A basis point of disagreement is four orders of magnitude outside it.
    """
    fine = _eggish("F", 0.99999998)
    assert fine.summary_agrees

    coarse = _fund("G", [Constituent("A", 0.5), Constituent("B", 0.4999)],
                   residual=0.5)
    assert not coarse.summary_agrees


def test_a_truncated_vendor_fund_is_unchanged():
    """SPY's shape: 250 of 503 rows, weights totalling 0.91343445.

    The residual is real and positive, `unaccounted` equals the stored figure
    exactly, and nothing about this case moved.
    """
    fund = FundHoldings(
        ticker="SPY", as_of=TODAY,
        constituents=(Constituent("AAA", 0.91343445),),
        disclosed_weight=0.91343445, residual_weight=0.08656555,
        reported_count=503, disclosed_count=250, available=True,
    )
    assert fund.unaccounted == pytest.approx(0.08656555, abs=1e-12)
    assert fund.summary_agrees
    look = expand({"SPY": 1.0}, {"SPY": fund}, fund_tickers=["SPY"], today=TODAY)
    assert look.reconciled
    assert look.residual_weight == pytest.approx(0.08656555, abs=1e-9)
    assert look.exposures[0].effective == pytest.approx(0.91343445, abs=1e-9)


# ============================================ backwards compatibility


def test_every_new_field_is_optional():
    """The vendor ingest and every test written before this construct a
    `Constituent` with four arguments. All of them still work."""
    c = Constituent(ticker="ZZ", weight=0.5, name="N", sector_raw="Tech")
    assert c.kind == KIND_STOCK
    assert c.gics_sector == "" and c.country == "" and c.currency == ""
    assert c.sector == "Tech"
    assert Constituent("ZZ", 0.5).as_dict()["ticker"] == "ZZ"


def test_the_unknown_kind_is_not_the_stock_kind():
    """Stated because the whole repair rests on it."""
    assert KIND_UNKNOWN != KIND_STOCK
    assert KIND_UNKNOWN not in (KIND_STOCK, KIND_ETF, KIND_CASH, KIND_DERIVATIVE)

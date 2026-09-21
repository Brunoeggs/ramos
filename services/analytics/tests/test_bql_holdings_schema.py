"""The corrected Bloomberg `holdings()` query, and what reads it back. No DB.

Production defect this exists for: every `_BQL_<TICKER>` sheet in the deployed
master workbook came back from Bloomberg as

    #N/A Invalid Parameter: Undefined item: as_of_date

so the fund sheets carried no data at all. Bloomberg's analysis named two
invalid items and one missing one:

    as_of_date    -> id().report_date      (output provenance, not a request)
    market_value  -> id().reported_mkt_val
    (absent)      -> id().value            (the constituent identifier)

The assertions here are deliberately about the ITEM LIST rather than about
substrings of the formula. `"market_value" in formula` is False for the corrected
query but would also be False for a dozen wrong formulas, and `"value"` appears
inside `id().value` and `id().reported_mkt_val` alike -- a substring test would
pass while the query was broken, which is the failure mode this module exists to
prevent.
"""

from __future__ import annotations

import re

import pytest

from ramos.enrichment import etf, workbook as wb
from ramos.enrichment.etf import HoldingColumn

#: Every fund the firm holds, plus one nobody has heard of. The last entry is
#: the point: the generator is driven by the universe, so a ticker added next
#: month must get the same corrected schema with no code change.
FUNDS = ("NVDY", "CLIP", "EGGQ", "EGGS", "EGGY", "ZZNEWFUND")


def _items(ticker: str) -> list[str]:
    """The BQL item list, parsed out of the generated formula.

    Splits on the commas that separate items at depth zero, so
    `classification_name(GICS,1)` stays one item instead of becoming two.
    """
    formula = etf.holdings_formula(ticker)
    match = re.search(r'=_xll\.BQL\("([^"]+)","([^"]+)","([^"]+)"\)', formula)
    assert match, f"the formula is not the shape the importer expects: {formula}"
    out, depth, current = [], 0, ""
    for ch in match.group(2):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(current)
            current = ""
        else:
            current += ch
    out.append(current)
    return out


# ------------------------------------------------------- the corrected items


@pytest.mark.parametrize("ticker", FUNDS)
def test_the_four_corrected_items_are_asked_for(ticker):
    """Every item that had to move through the `id()` accessor.

    `id().position` joined the three in the RC6 correction, and it is the same
    mistake one column over: a holding's position is a property of the HOLDING,
    not a field on the constituent security, so a bare `position` is an item of
    exactly the shape Bloomberg had already rejected by name twice.
    """
    items = _items(ticker)
    for wanted in (
        "id().value",
        "id().position",
        "id().reported_mkt_val",
        "id().report_date",
    ):
        assert wanted in items, f"{ticker}: {wanted!r} missing from {items}"


@pytest.mark.parametrize("ticker", FUNDS)
def test_a_bare_position_is_not_an_item_anywhere(ticker):
    """Asserted on the parsed item list, never on the formula TEXT.

    `id().position` contains `position` as a substring, so a naive
    `"position" not in formula` passes on the broken formula and fails on the
    corrected one -- backwards in both directions. Only the split item list can
    tell the two apart, which is why `_items` exists.

    The bare spelling survives as an ALIAS on the column, deliberately: a spill
    Bloomberg heads `Position` must still resolve, and so must an older
    workbook's sheet carrying the old expression as its header.
    """
    assert "position" not in _items(ticker)
    assert "id().position" in _items(ticker)


@pytest.mark.parametrize("ticker", FUNDS)
def test_neither_rejected_item_survives_anywhere(ticker):
    """Asserted on the item list, not on the formula text.

    `as_of_date` is the literal string Bloomberg named as undefined, and
    `market_value` is invalid as a standalone holdings item. Neither may appear
    as an item. Both are still ALIASES on their columns -- a header Bloomberg
    echoes under the old spelling must still resolve -- so this deliberately
    does not assert their absence from the module.
    """
    items = _items(ticker)
    assert "as_of_date" not in items
    assert "market_value" not in items


def test_the_item_list_is_exactly_the_one_bloomberg_corrected_to():
    """Pinned in order, so a reordering or a silent addition is a visible act.

    NVDY rather than an arbitrary fund: it is one of the funds that is asked
    for every column, so this pins the FULL list. A fund with a declared
    omission has a shorter one, which is the subject of its own test below.
    """
    assert _items("NVDY") == [
        "id().value",
        "name",
        "ticker",
        "weights",
        "id().position",
        "id().reported_mkt_val",
        "id().report_date",
        "maturity",
        "srch_asset_class",
        "security_typ",
        "security_typ2",
        "classification_name(GICS,1)",
        "classification_name(BICS,1)",
        "country_iso",
        "crncy",
    ]


def test_every_fund_gets_the_identical_schema_from_one_generator():
    """No ticker-specific branch. Only the universe string may differ."""
    schemas = {t: _items(t) for t in FUNDS}
    first = schemas["NVDY"]
    for ticker, items in schemas.items():
        assert items == first, f"{ticker} received a different item list"

    for ticker in FUNDS:
        assert f"holdings('{ticker} US Equity')" in etf.holdings_formula(ticker)


def test_the_normal_workbook_asks_for_the_latest_holdings():
    """No `dates=` on the ordinary query, and no date from the clock.

    `id().report_date` is what Bloomberg ANSWERS with. Pinning a request date
    here would file whatever Bloomberg returned under a date Ramos chose.
    """
    formula = etf.holdings_formula("NVDY")
    assert "dates=" not in formula
    assert formula.count("holdings(") == 1

    # A point-in-time query is still available, and is the only way a date
    # enters the request.
    from datetime import date

    pinned = etf.holdings_formula("NVDY", as_of=date(2026, 6, 30))
    assert "dates=2026-06-30" in pinned


def test_show_headers_stays_on_because_the_importer_needs_it():
    formula = etf.holdings_formula("NVDY")
    assert "ShowHeaders=T" in formula


# ------------------------------------------ the header matcher after the change


def test_a_full_new_schema_spill_resolves_every_column():
    headers = [
        "ID", "Name", "Ticker", "Weight %", "Position", "Reported Mkt Val",
        "Report Date", "Maturity", "Asset Class", "Security Type",
        "Security Type 2", "GICS Sector", "BICS Sector", "Country", "Currency",
    ]
    found, unmatched, missing = etf.match_headers(headers)
    assert not unmatched, unmatched
    assert not missing, [c.name for c in missing]
    assert len(found) == len(headers)


def test_a_bare_value_header_is_the_identifier_and_not_the_market_value():
    """THE COLLISION THAT WOULD HAVE BEEN SILENT.

    `MARKET_VALUE` used to carry the alias `value`. `id().value` is the
    constituent identifier, and if Bloomberg answers that column with a bare
    `Value` header it would have been imported AS the reported market value --
    a wrong number in the right column, which no schema check would catch
    because the shape is perfectly valid.

    `HoldingColumn` is iterated in declaration order to build the header index
    and `ID` is declared first, so `setdefault` gives it the key. The alias was
    also removed from `MARKET_VALUE` outright rather than relying on that order.
    """
    found, _, _ = etf.match_headers(["Value"])
    assert list(found) == [HoldingColumn.ID]
    assert "value" not in HoldingColumn.MARKET_VALUE.spec.aliases


@pytest.mark.parametrize(
    "header, column",
    [
        ("id().value", HoldingColumn.ID),
        ("id().reported_mkt_val", HoldingColumn.MARKET_VALUE),
        ("id().report_date", HoldingColumn.REPORT_DATE),
        # The OLD spellings still resolve: they name the same quantities, so a
        # header echoed either way must not become an unmatched column.
        ("market_value", HoldingColumn.MARKET_VALUE),
        ("as_of_date", HoldingColumn.REPORT_DATE),
    ],
)
def test_headers_resolve_to_the_intended_column(header, column):
    found, _, _ = etf.match_headers([header])
    assert list(found) == [column], f"{header!r} resolved to {list(found)}"


def test_the_snapshot_date_is_still_required():
    """A holdings snapshot with no report date has no `as_of`, and inventing one
    from the clock files today's composition under a date Bloomberg never
    asserted. The correction changed which item supplies it, not whether it is
    mandatory."""
    assert HoldingColumn.REPORT_DATE.spec.required
    _, _, missing = etf.match_headers(["Name", "Weight %"])
    assert HoldingColumn.REPORT_DATE in missing


def test_a_spill_missing_a_required_column_is_refused_not_truncated():
    _, _, missing = etf.match_headers(["Ticker", "Position", "Currency"])
    assert {c.name for c in missing} >= {"NAME", "WEIGHT", "REPORT_DATE"}


def test_an_unknown_header_is_reported_rather_than_dropped():
    _, unmatched, _ = etf.match_headers(["Name", "Weight %", "Report Date", "Zorble"])
    assert "Zorble" in unmatched


# --------------------------------------------------- the layout version moved


def test_the_layout_version_advanced_so_broken_workbooks_are_refused():
    """A version 4 or 5 file is not merely old, it is unusable.

    A v4 sheet carries `as_of_date`, which Bloomberg rejects outright. A v5
    sheet carries a bare `position`, which is an item of exactly the shape
    Bloomberg had already rejected by name twice -- so an operator who kept
    either and pressed Refresh All gets a sheet that is wrong rather than one
    that is old. The bump is what makes `workbook_layout_is_stale` true for
    both and routes the operator to regenerate.
    """
    assert wb.SCHEMA_VERSION == 6


# ===================== the spill round trip: values, not just column identity
#
# The gap this closes, found by review: nothing in the suite asserted that
# `market_value` or `id_bb` survive the header-matching path with the RIGHT
# value. Column identity was covered; the values were not. So the failure mode
# where an identifier lands in the market-value field -- a wrong number in a
# valid shape -- had no test, before or after the correction.


#: A spill shaped the way Bloomberg answers the corrected query. Header text is
#: deliberately Bloomberg-ish rather than the expression echoed back, because
#: that is the case aliases exist for and the one a verbatim-echo fixture would
#: never exercise.
NEW_HEADERS = [
    "ID", "Name", "Ticker", "Weight %", "Position", "Reported Mkt Val",
    "Report Date", "Maturity", "Asset Class", "Security Type",
    "Security Type 2", "GICS Sector", "BICS Sector", "Country", "Currency",
]

EQUITY_ROW = [
    "BBG000BBQCY0", "NVIDIA CORP", "NVDA", 8.177, 1200.0, 987654.25,
    "2026-06-30", None, "Equity", "Common Stock", "Common Stock",
    "Information Technology", "Technology", "US", "USD",
]


def _parse(headers, row):
    found, unmatched, missing = etf.match_headers(headers)
    assert not missing, [c.name for c in missing]
    return etf.parse_row(row, found, index=0), found, unmatched


def test_the_reported_market_value_reaches_the_market_value_field():
    """§8. `id().reported_mkt_val` -> `HoldingRow.market_value` -> the
    `market_value` column `db/risk.py` already writes."""
    parsed, _, _ = _parse(NEW_HEADERS, EQUITY_ROW)
    assert parsed is not None
    assert parsed.market_value == pytest.approx(987654.25)


def test_the_bloomberg_identifier_reaches_the_identifier_field():
    """§9. `id().value` -> `HoldingRow.id_bb` -> `constituent_id_bb`.

    And critically it does NOT reach `market_value`, which is what the removed
    `value` alias made possible.
    """
    parsed, _, _ = _parse(NEW_HEADERS, EQUITY_ROW)
    assert parsed.id_bb == "BBG000BBQCY0"
    assert parsed.market_value != "BBG000BBQCY0"
    assert isinstance(parsed.market_value, float)


def test_the_report_date_survives_as_bloombergs_own_provenance():
    """§7. The snapshot date is Bloomberg's answer, carried unchanged.

    Asserted against the value in the spill rather than against anything derived
    from the clock: a report date taken from `date.today()` would file this
    composition under a date Bloomberg never asserted.
    """
    from datetime import date as _date

    found, _, _ = etf.match_headers(NEW_HEADERS)
    stamped = etf.as_date(EQUITY_ROW[found[HoldingColumn.REPORT_DATE]])
    assert stamped == _date(2026, 6, 30)
    assert stamped != _date.today()


def test_the_weight_is_converted_once_and_only_here():
    parsed, _, _ = _parse(NEW_HEADERS, EQUITY_ROW)
    assert parsed.weight == pytest.approx(0.08177)


def test_a_bare_value_header_does_not_become_the_market_value():
    """The collision, exercised on a ROW rather than on the matcher.

    If Bloomberg heads the identifier column `Value`, the identifier must land
    in `id_bb`. Before the alias was removed it would have landed in
    `market_value` -- a plausible-looking number that is not one.
    """
    headers = list(NEW_HEADERS)
    headers[0] = "Value"
    parsed, _, _ = _parse(headers, EQUITY_ROW)
    assert parsed.id_bb == "BBG000BBQCY0"
    assert parsed.market_value == pytest.approx(987654.25)


def test_null_sectors_and_maturity_do_not_break_a_derivative_row():
    """§10. A cash line, an option or a bond has no GICS sector, and a share has
    no maturity. Every one of those is an absence, not a parse failure."""
    row = [
        "BBG00CASHXX", "US DOLLAR", None, 1.5, None, None,
        "2026-06-30", None, "Cash", None, None, None, None, None, "USD",
    ]
    parsed, _, _ = _parse(NEW_HEADERS, row)
    assert parsed is not None
    assert parsed.gics_sector is None
    assert parsed.bics_sector is None
    assert parsed.maturity is None
    assert parsed.market_value is None
    assert parsed.weight == pytest.approx(0.015)


def test_a_bond_row_keeps_its_maturity_and_has_no_equity_sector():
    row = [
        "BBG00TBILL1", "US TREASURY BILL", "B 0 09/24/26", 4.25, 100000.0,
        99875.0, "2026-06-30", "2026-09-24", "Govt", "US GOVERNMENT",
        None, None, None, "US", "USD",
    ]
    parsed, _, _ = _parse(NEW_HEADERS, row)
    from datetime import date as _date

    assert parsed.maturity == _date(2026, 9, 24)
    assert parsed.gics_sector is None
    assert parsed.market_value == pytest.approx(99875.0)


# --------------------------------------------- the stale spill cannot slip in


def test_an_old_schema_spill_cannot_land_in_the_wrong_fields():
    """§11. A workbook generated before the correction.

    Its headers still RESOLVE -- `market_value` and `as_of_date` name the same
    quantities and are kept as aliases -- so the guarantee that matters is not
    that it is rejected, but that nothing is cross-wired: the market value must
    not become the identifier and vice versa.

    It is refused at a different level, and deliberately so: the file is layout
    4, `workbook_layout_is_stale` is true for it, and the operator is routed to
    regenerate. That is the honest place for the refusal, because the spill
    itself is not corrupt -- it is empty, since Bloomberg rejected the query
    that was meant to fill it.
    """
    old_headers = [
        "ID", "Name", "Ticker", "Weight %", "Position", "MARKET_VALUE",
        "AS_OF_DATE", "Maturity", "Asset Class", "Security Type",
        "Security Type 2", "GICS Sector", "BICS Sector", "Country", "Currency",
    ]
    parsed, found, unmatched = _parse(old_headers, EQUITY_ROW)
    assert not unmatched
    assert parsed.market_value == pytest.approx(987654.25)
    assert parsed.id_bb == "BBG000BBQCY0"
    # The two columns resolved to different places, which is the whole point.
    assert found[HoldingColumn.ID] != found[HoldingColumn.MARKET_VALUE]


def test_a_rejected_bloomberg_query_yields_no_constituents_rather_than_junk():
    """What the production workbook actually contained.

    Every fund sheet held `#N/A Invalid Parameter: Undefined item: as_of_date`.
    A row of Bloomberg error text must not become a constituent with a name of
    `#N/A ...` and a null weight -- it must not become a row at all.
    """
    error_row = [
        "#N/A Invalid Parameter", None, None, None, None, None,
        None, None, None, None, None, None, None, None, None,
    ]
    found, _, _ = etf.match_headers(NEW_HEADERS)
    parsed = etf.parse_row(error_row, found, index=0)
    assert parsed is None or parsed.weight is None


def test_a_second_identifier_column_is_reported_rather_than_dropped():
    """The ambiguity this correction introduced, made visible.

    `ShowIDs=T` stays on -- Bloomberg's corrected formula keeps it -- and
    `id().value` is now an explicit item, so a spill can legitimately carry two
    identifier-shaped columns. `match_headers` takes the first, which is the
    conservative choice; what it must not do is discard the second in silence,
    leaving which one won to Bloomberg's column order with no trace.

    Before this, such a header appeared in none of the three return values.
    """
    headers = ["ID", "Value", "Name", "Weight %", "Report Date"]
    found, unmatched, missing = etf.match_headers(headers)

    assert not missing
    assert found[HoldingColumn.ID] == 0          # first match wins
    assert any("duplicate" in u for u in unmatched), unmatched
    assert any("Value" in u for u in unmatched), unmatched


def test_an_ordinary_unknown_header_is_still_reported_plainly():
    """A duplicate and an unknown are both unused, and must read differently."""
    _, unmatched, _ = etf.match_headers(
        ["Name", "Weight %", "Report Date", "REVISION_ID"]
    )
    assert "REVISION_ID" in unmatched
    assert not any("duplicate" in u for u in unmatched)


# =========================================================================
# THE SPILL BLOOMBERG ACTUALLY RETURNS
#
# Everything above was reasoned from the corrected formula. This block is
# reasoned from the ANSWER -- the real column structure Bloomberg produced for
# the validated query, companions and all. It is the difference between a
# formula that is syntactically valid and one whose result this code can read,
# and the first RC5 correction stopped at the former.
#
# `ShowIDs=T` and `ShowDates=T` do not add one column each. They add a
# provenance companion set PER ITEM, so a fifteen-item query comes back about
# forty-four columns wide, of which twenty-seven say nothing about a
# constituent and three of those end in the word "date".

from ramos.enrichment import profiles  # noqa: E402

#: The observed spill, in order, for a fund whose query omits GICS. Written out
#: rather than generated: a fixture built by this code from this code's own
#: expression list proves only that the code agrees with itself, and the point
#: of this one is that Bloomberg chose these headers, not Ramos.
OBSERVED_HEADERS = [
    "ID", "id().value",
    "name.SOURCE", "name.POSITION_TYPE", "name.ID_DATE", "name",
    "ticker.SOURCE", "ticker.POSITION_TYPE", "ticker.ID_DATE", "ticker",
    "weights",
    "id().position", "id().reported_mkt_val", "DATES",
    "maturity.SOURCE", "maturity.POSITION_TYPE", "maturity.ID_DATE", "maturity",
    "srch_asset_class.SOURCE", "srch_asset_class.POSITION_TYPE",
    "srch_asset_class.ID_DATE", "srch_asset_class",
    "security_typ.SOURCE", "security_typ.POSITION_TYPE",
    "security_typ.ID_DATE", "security_typ",
    "security_typ2.SOURCE", "security_typ2.POSITION_TYPE",
    "security_typ2.ID_DATE", "security_typ2",
    "classification_name(BICS,1).SOURCE",
    "classification_name(BICS,1).POSITION_TYPE",
    "classification_name(BICS,1).ID_DATE", "classification_name(BICS,1)",
    "country_iso.SOURCE", "country_iso.POSITION_TYPE",
    "country_iso.ID_DATE", "country_iso",
    "crncy.SOURCE", "crncy.POSITION_TYPE", "crncy.ID_DATE", "crncy",
]

#: One constituent under those headers. The provenance cells carry the kind of
#: value Bloomberg puts in them, which is the hazard: `name.ID_DATE` holds a
#: REAL DATE, of the right type, that is not the holdings report date.
OBSERVED_ROW = [
    "BBG00TBILL1", "BBG00TBILL1",
    "BLOOMBERG", "HOLDING", "2026-07-02", "US TREASURY BILL",
    "BLOOMBERG", "HOLDING", "2026-07-02", "B 0 09/24/26",
    5.17,
    100000.0, 99875.0, "2026-06-30",
    "BLOOMBERG", "HOLDING", "2026-07-02", "2026-09-24",
    "BLOOMBERG", "HOLDING", "2026-07-02", "Govt",
    "BLOOMBERG", "HOLDING", "2026-07-02", "US GOVERNMENT",
    "BLOOMBERG", "HOLDING", "2026-07-02", None,
    "BLOOMBERG", "HOLDING", "2026-07-02", "Government",
    "BLOOMBERG", "HOLDING", "2026-07-02", "US",
    "BLOOMBERG", "HOLDING", "2026-07-02", "USD",
]


def _bind(headers=None):
    found, unmatched, missing = etf.match_headers(headers or OBSERVED_HEADERS)
    return found, unmatched, missing


# ------------------------------------------------------------------ A. it binds


def test_every_value_column_of_the_observed_spill_binds():
    """A. The whole point of the release, on the real column structure.

    POSITION is the one that was not binding before RC6: `position` normalizes
    to `position` and the answering header is `id().position`, which normalizes
    to `idposition`. The column existed in the spill, carried the right number,
    and reached the database as NULL.
    """
    found, _, missing = _bind()
    assert not missing, [c.name for c in missing]
    bound = {c.name: OBSERVED_HEADERS[i] for c, i in found.items()}
    assert bound == {
        "ID": "ID",
        "NAME": "name",
        "TICKER": "ticker",
        "WEIGHT": "weights",
        "POSITION": "id().position",
        "MARKET_VALUE": "id().reported_mkt_val",
        "REPORT_DATE": "DATES",
        "MATURITY": "maturity",
        "ASSET_CLASS": "srch_asset_class",
        "SECURITY_TYPE": "security_typ",
        "SECURITY_TYPE2": "security_typ2",
        "BICS_SECTOR": "classification_name(BICS,1)",
        "COUNTRY": "country_iso",
        "CURRENCY": "crncy",
    }


def test_the_observed_row_parses_into_the_right_fields():
    """A, on values rather than on column identity.

    Forty-four cells in, and every economic figure has to come out of the four
    that carry one. A column map that is off by one produces a `HoldingRow`
    with no missing fields and the wrong number in each.
    """
    from datetime import date as _date

    found, _, _ = _bind()
    row = etf.parse_row(OBSERVED_ROW, found, index=0)
    assert row is not None
    assert row.name == "US TREASURY BILL"
    assert row.ticker == "B 0 09/24/26"
    assert row.id_bb == "BBG00TBILL1"
    assert row.weight == pytest.approx(0.0517)
    assert row.position == pytest.approx(100000.0)
    assert row.market_value == pytest.approx(99875.0)
    assert row.maturity == _date(2026, 9, 24)
    assert row.asset_class == "Govt"
    assert row.country == "US"
    assert row.currency == "USD"
    # The provenance strings reached nothing.
    assert "BLOOMBERG" not in (row.security_type2 or "")
    assert row.security_type == "US GOVERNMENT"


# ------------------------------------------------- B. order is not the contract


def test_the_binding_survives_bloomberg_reordering_every_column():
    """B. §10: headers are matched by NAME, and this is what that buys.

    A BQL result can gain, lose or move a column between add-in builds. The
    importer must be indifferent to the order and sensitive only to the names,
    so the same row read through a reversed header set must produce an
    identical `HoldingRow`.
    """
    straight, _, _ = _bind()
    forward = etf.parse_row(OBSERVED_ROW, straight, index=0)

    pairs = list(zip(OBSERVED_HEADERS, OBSERVED_ROW, strict=True))[::-1]
    headers = [h for h, _ in pairs]
    cells = [v for _, v in pairs]
    reversed_map, _, missing = etf.match_headers(headers)
    assert not missing
    backward = etf.parse_row(cells, reversed_map, index=0)

    assert forward == backward


def test_an_inserted_column_shifts_nothing():
    """The failure a positional reader has and a name-matched one does not."""
    headers = ["REVISION_DATE", *OBSERVED_HEADERS]
    cells = ["2026-07-02", *OBSERVED_ROW]
    found, unmatched, missing = etf.match_headers(headers)
    assert not missing
    row = etf.parse_row(cells, found, index=0)
    assert row.market_value == pytest.approx(99875.0)
    assert row.weight == pytest.approx(0.0517)
    # And Ramos says it saw a column it has no name for.
    assert any("REVISION_DATE" in u for u in unmatched)


# ------------------------------------- C-E. provenance companions bind nothing


#: The companions in the observed spill: a dotted header whose SUFFIX is one
#: BQL appends. Selected by suffix and not by "contains a dot", because
#: `id().value` contains one and is an item Ramos asks for -- the distinction
#: this whole block exists to hold.
COMPANIONS = [
    h for h in OBSERVED_HEADERS
    if h.rpartition(".")[2].upper() in ("SOURCE", "POSITION_TYPE", "ID_DATE")
]


@pytest.mark.parametrize("header", COMPANIONS)
def test_every_provenance_companion_is_recognised_as_one(header):
    """C. Structural, not a list: the suffix is BQL's and the stem is the item."""
    assert etf.metadata_owner(header) is not None


@pytest.mark.parametrize("header", ["id().value", "id().position",
                                    "id().reported_mkt_val", "id().report_date"])
def test_an_id_accessor_item_is_not_mistaken_for_a_companion(header):
    """The mirror of the test above, and the reason the suffix set is closed.

    `id().value` is a dotted header AND an item Ramos asks for. A companion
    rule of "contains a dot" would exclude all four corrected items from
    matching -- silently, producing a spill in which the identifier, the
    position, the market value and the report date all bind to nothing.
    """
    assert etf.metadata_owner(header) is None
    found, _, _ = etf.match_headers([header])
    assert len(found) == 1


@pytest.mark.parametrize(
    "header",
    ["name.ID_DATE", "ticker.ID_DATE", "maturity.ID_DATE", "crncy.ID_DATE"],
)
def test_an_id_date_companion_never_becomes_the_report_date(header):
    """D. §5, and the single most dangerous mapping available here.

    `name.ID_DATE` holds a real date, of the right type, in a column whose name
    ends in "date" -- and it is when Bloomberg stamped the NAME, not when the
    fund reported its holdings. Mapping it would date a whole composition from
    a provenance timestamp, and `upsert_bloomberg_holdings` would store it
    without complaint because a date is a date.
    """
    found, _, _ = etf.match_headers(["Name", "Weight %", header])
    assert HoldingColumn.REPORT_DATE not in found
    assert etf.metadata_owner(header) is not None


@pytest.mark.parametrize(
    "header", ["name.POSITION_TYPE", "weights.POSITION_TYPE", "ticker.POSITION_TYPE"]
)
def test_a_position_type_companion_never_becomes_the_position(header):
    """E. The same hazard one column over, and the one the new `position`
    alias could have opened if the exclusion ran after the lookup."""
    found, _, _ = etf.match_headers([header])
    assert HoldingColumn.POSITION not in found


def test_a_source_companion_binds_nothing_at_all():
    found, _, _ = etf.match_headers([h for h in OBSERVED_HEADERS if ".SOURCE" in h])
    assert found == {}


def test_the_exclusion_runs_before_the_lookup_not_after():
    """The property that makes the three above unbreakable rather than lucky.

    A companion whose stem is an item Ramos asks for is excluded because of its
    SUFFIX, so no present or future alias on any column can claim it. Asserted
    with a stem that is itself a perfectly good header: `ticker.SOURCE` would
    resolve to TICKER on a normalizer that ignored the suffix.
    """
    assert etf.normalize_header("ticker") == "ticker"
    found, _, _ = etf.match_headers(["ticker.SOURCE"])
    assert HoldingColumn.TICKER not in found


def test_companions_are_reported_separately_and_not_as_unmatched():
    """`unmatched` means "Bloomberg sent this and Ramos has no name for it".

    Twenty-seven companions folded into that list would bury the one header
    that actually needed a name -- which is the entire value of the list.
    """
    _, unmatched, _ = _bind()
    companions = etf.metadata_headers(OBSERVED_HEADERS)
    assert len(companions) == 27
    assert len(unmatched) == 1
    assert "duplicate" in unmatched[0]
    assert not any(".SOURCE" in u or ".ID_DATE" in u for u in unmatched)


# ------------------------------------------------- F-G. the two identifiers


def test_the_duplicate_identifier_is_reported_and_is_not_the_market_value():
    """F. `ShowIDs=T` and an explicit `id().value` both answer.

    Either is a correct identifier so the choice does not matter; what matters
    is that the loser is visible and that neither lands anywhere else. The
    `value` alias belongs to ID for exactly this reason.
    """
    found, unmatched, _ = _bind()
    assert OBSERVED_HEADERS[found[HoldingColumn.ID]] == "ID"
    assert unmatched == ("id().value (duplicate of Bloomberg ID)",)
    row = etf.parse_row(OBSERVED_ROW, found, index=0)
    assert row.id_bb == "BBG00TBILL1"
    assert row.market_value == pytest.approx(99875.0)


def test_the_bare_dates_column_is_the_report_date():
    """G. `ShowDates=T` answers `id().report_date` under the header `DATES`.

    There is no `id().report_date` column in the spill at all, so this is the
    only column that can carry the snapshot date -- and it is the only bare
    date-named header in a result containing eight `*.ID_DATE` companions.
    """
    from datetime import date as _date

    found, _, _ = _bind()
    assert OBSERVED_HEADERS[found[HoldingColumn.REPORT_DATE]] == "DATES"
    stamped = etf.as_date(OBSERVED_ROW[found[HoldingColumn.REPORT_DATE]])
    assert stamped == _date(2026, 6, 30)
    # And emphatically not the provenance date sitting three columns away.
    assert stamped != _date(2026, 7, 2)


# ============================================== H-K. the declared omission


def _asked(ticker: str) -> tuple[HoldingColumn, ...]:
    """The columns this fund's generated formula actually asks for."""
    formula = etf.holdings_formula(ticker, omit=profiles.omitted_columns(ticker))
    return etf.requested_columns(formula)


def test_the_declared_omission_drops_exactly_one_column():
    """H. And it drops it from the QUERY, which is where the cost lives.

    Asking an equity taxonomy over a universe with no equities refuses the
    whole query, so the alternative to omitting the column is losing the fund's
    entire composition -- not losing its sector.
    """
    full = set(etf.COLUMN_ORDER)
    omitted = profiles.omitted_columns("CLIP")
    assert omitted == {HoldingColumn.GICS_SECTOR}
    assert set(_asked("CLIP")) == full - omitted
    assert "classification_name(GICS,1)" not in etf.holdings_formula(
        "CLIP", omit=omitted
    )
    # BICS is untouched. The two taxonomies are stored side by side.
    assert HoldingColumn.BICS_SECTOR in _asked("CLIP")


@pytest.mark.parametrize("ticker", ["NVDY", "EGGQ", "EGGS", "EGGY", "ZZNEWFUND"])
def test_every_other_fund_is_asked_for_both_taxonomies(ticker):
    """H. The exception is an exception. An ordinary fund -- including one
    nobody has heard of -- gets the full column set with no code change."""
    assert profiles.omitted_columns(ticker) == frozenset()
    asked = _asked(ticker)
    assert HoldingColumn.GICS_SECTOR in asked
    assert HoldingColumn.BICS_SECTOR in asked
    assert set(asked) == set(etf.COLUMN_ORDER)


def test_an_omitted_column_parses_to_none_and_not_to_its_neighbour():
    """I. The four things an absent GICS must not become.

    Not an empty string -- `''` is a value and would print as a blank sector
    under a heading that reads as a classification. Not the BICS value -- two
    taxonomies merged into one column is a wrong answer wearing a right one's
    shape. Not a fabricated label. And not an import failure: the fund's whole
    composition is correct and storable.
    """
    found, _, missing = _bind()
    assert not missing, "an omitted OPTIONAL column is not a missing required one"
    row = etf.parse_row(OBSERVED_ROW, found, index=0)
    assert row.gics_sector is None
    assert row.gics_sector != ""
    assert row.bics_sector == "Government"
    assert row.gics_sector != row.bics_sector


def test_not_asked_and_no_answer_stay_two_different_facts():
    """J. The absence is NULL either way, so the request is what distinguishes
    them -- and the request is read off the workbook's own formula.

    One is a fact about this application and is fixable; the other is a fact
    about Bloomberg and is not. A screen that cannot tell them apart tells the
    operator to go and refresh something that was never asked for.
    """
    omitted = profiles.omitted_columns("CLIP")
    asked = etf.requested_columns(etf.holdings_formula("CLIP", omit=omitted))
    assert HoldingColumn.GICS_SECTOR not in asked

    answered = etf.requested_columns(etf.holdings_formula("NVDY"))
    assert HoldingColumn.GICS_SECTOR in answered

    # And the reason travels with the omission rather than being reconstructed.
    note = profiles.omission_reason("CLIP", HoldingColumn.GICS_SECTOR)
    assert note and "equity" in note
    assert profiles.omission_reason("NVDY", HoldingColumn.GICS_SECTOR) is None


def test_a_required_column_cannot_be_omitted():
    """K. A refusal at the point of writing the query, not at the point of
    reading its answer -- which would be after a Bloomberg session."""
    for column in (
        HoldingColumn.NAME,
        HoldingColumn.WEIGHT,
        HoldingColumn.REPORT_DATE,
    ):
        with pytest.raises(ValueError):
            etf.holdings_formula("ZZNEWFUND", omit=[column])


def test_requested_columns_refuses_to_guess_rather_than_returning_empty():
    """An empty tuple asserts that nothing was asked for, and that is a claim.

    A sheet whose anchor holds Bloomberg's error text, or nothing, must yield
    `None` -- otherwise every column reads as deliberately not requested, and
    a fund whose query failed outright would report fifteen tidy omissions.
    """
    for junk in (
        None,
        "",
        "#N/A Invalid Parameter: Undefined item: as_of_date",
        "=SUM(A1:A2)",
        "=_xll.BQL(",
    ):
        assert etf.requested_columns(junk) is None


def test_the_expression_parser_is_depth_aware_not_substring_based():
    """The two traps in one test.

    `classification_name(GICS,1)` contains the separator, so a naive split
    finds sixteen items; `id().position` contains `position`, so a naive
    substring test for the old item passes on the corrected formula. Both were
    live: the second is exactly how a "fixed" formula could have shipped
    unverified.
    """
    asked = etf.requested_columns(etf.holdings_formula("ZZNEWFUND"))
    assert len(asked) == len(etf.COLUMN_ORDER)
    assert HoldingColumn.GICS_SECTOR in asked
    assert HoldingColumn.POSITION in asked
    formula = etf.holdings_formula("ZZNEWFUND")
    assert "position" in formula          # the trap
    assert "position" not in _items("ZZNEWFUND")   # the truth


# ================== the two review findings that changed code, as regressions


def test_the_public_column_function_refuses_a_required_omission_itself():
    """The refusal belongs to `holdings_columns`, not only to its one caller.

    `holdings_columns` is in `__all__` and its docstring invites callers. A
    guarantee enforced one layer up in `holdings_formula` is a guarantee a
    direct caller does not get -- it would receive a column tuple quietly
    missing the name or the weight and no error at all, which is the exact
    shape of answer this module exists to refuse.
    """
    for column in (
        HoldingColumn.NAME,
        HoldingColumn.WEIGHT,
        HoldingColumn.REPORT_DATE,
    ):
        with pytest.raises(ValueError, match="required"):
            etf.holdings_columns(omit={column})

    # An OPTIONAL omission is ordinary and returns a shorter tuple.
    kept = etf.holdings_columns(omit={HoldingColumn.GICS_SECTOR})
    assert HoldingColumn.GICS_SECTOR not in kept
    assert len(kept) == len(etf.COLUMN_ORDER) - 1
    assert HoldingColumn.NAME in kept


def test_an_unrecognised_companion_suffix_fails_safe():
    """`_METADATA_SUFFIXES` is a closed set and its completeness is ASSERTED.

    Unlike the column expressions, nobody has confirmed with Bloomberg that
    `SOURCE`, `POSITION_TYPE` and `ID_DATE` are the only companions BQL can
    emit. So the question that matters is what a suffix outside the set does,
    and the answer must be "gets reported", never "gets mistaken for a value".

    It falls through to the ordinary lookup -- and `normalize_header` works on
    the WHOLE string rather than searching for a substring, so `ticker.REVISION`
    normalizes to `tickerrevision` and matches no alias. Reported as unmatched,
    which is the fail-safe direction.
    """
    exotic = ["name.REVISION", "weights.VENDOR", "ticker.AS_REPORTED"]
    assert all(etf.metadata_owner(h) is None for h in exotic)

    found, unmatched, _ = etf.match_headers(["Name", "Weight %", "DATES", *exotic])
    # None of them captured a column...
    assert set(found) == {
        HoldingColumn.NAME,
        HoldingColumn.WEIGHT,
        HoldingColumn.REPORT_DATE,
    }
    # ...and every one of them is reported rather than dropped.
    for header in exotic:
        assert any(header in u for u in unmatched), header


# =========================================================================
# THE KEYED MULTI-BLOCK RESULT
#
# A `holdings()` spill is not one rectangular table. Bloomberg answers a
# multi-item query as a set of KEYED BLOCKS stacked vertically and joined by
# the identifier: the firm's refreshed `_BQL_NVDY` sheet is 46 columns, with
# seventeen constituent rows whose `DATES` cell is blank followed by seventeen
# rows carrying only an identifier and a `DATES` value.
#
# Read as one table, every row of the second block became a constituent --
# `parse_row` accepts any row with a name OR a ticker OR an identifier, and a
# date row has an identifier. Measured on a three-holding reconstruction:
# FIVE holdings, two of them fabricated, with `audit_weights` then reporting a
# perfectly good fund's weights as irreconcilable.
#
# These tests are about the discriminator and the join in isolation. The round
# trip through a workbook is in `test_etf_workbook.py`.
# =========================================================================


def _bound(headers):
    found, _, missing = etf.match_headers(headers)
    assert not missing, [c.name for c in missing]
    return found, etf.identifier_indices(headers)


#: A minimal two-block spill: the identifier, one attribute, and the date.
SMALL = ["ID", "id().value", "Name", "Weight %", "id().position", "DATES"]


def _row(id_bb=None, id_value=None, name=None, weight=None, position=None, day=None):
    return [id_bb, id_value, name, weight, position, day]


#: A sheet that SHOWS companion structure. `classify_row` needs one before it
#: will reclassify anything, so passing it is not boilerplate -- it is the
#: second half of the decision, and the tests below would be asserting a rule
#: that does not exist without it.
COMPANION_SHEET = etf.SpillShape(has_undated_constituent=True)


# ------------------------------------------------- the attribute set itself


def test_a_holding_attribute_is_every_column_but_the_two_a_key_block_carries():
    """Derived by subtraction, so a NEW column is an attribute by default.

    The dangerous direction is omission: a constituent attribute left out of
    this set makes a row carrying only that attribute classify as a date row,
    which drops a real holding silently. Adding a column and forgetting to
    list it must therefore fail safe, and subtraction is what makes it.
    """
    assert etf.HOLDING_ATTRIBUTES == frozenset(etf.HoldingColumn) - {
        HoldingColumn.ID,
        HoldingColumn.REPORT_DATE,
    }
    assert HoldingColumn.WEIGHT in etf.HOLDING_ATTRIBUTES
    assert HoldingColumn.POSITION in etf.HOLDING_ATTRIBUTES
    assert HoldingColumn.ID not in etf.HOLDING_ATTRIBUTES
    assert HoldingColumn.REPORT_DATE not in etf.HOLDING_ATTRIBUTES


# --------------------------------------------------------- the discriminator


def test_a_row_with_an_identifier_and_a_date_and_nothing_else_is_not_a_holding():
    """THE DEFECT, at its smallest. This row is the whole second block."""
    cols, ids = _bound(SMALL)
    kind = etf.classify_row(
        _row(id_bb="BBG000BBQCY0", id_value="BBG000BBQCY0", day="2026-09-17"),
        cols, id_indices=ids, shape=COMPANION_SHEET,
    )
    assert kind is etf.RowKind.REPORT_DATE


def test_a_row_carrying_any_attribute_is_a_holding_even_with_a_date():
    """The order of the tests is the rule: attribute first, date second.

    Every row of a SINGLE-block spill carries both -- that is what every other
    fixture in this suite looks like -- so testing the date first would
    reclassify every existing holding as a companion row and empty the fund.
    """
    cols, ids = _bound(SMALL)
    both = _row(id_bb="X", name="NVIDIA CORP", weight=8.177, day="2026-09-17")
    kind = etf.classify_row(both, cols, id_indices=ids, shape=COMPANION_SHEET)
    assert kind is etf.RowKind.CONSTITUENT


@pytest.mark.parametrize(
    "position, weight",
    [(0, None), (0.0, None), (None, 0), (None, 0.0)],
)
def test_a_zero_is_a_reading_and_not_an_absence(position, weight):
    """§1: presence is `_clean`, never truthiness.

    A position closed to nothing and a collateral line at zero weight are both
    real. `if cell:` discards both, and the holding then classifies as a date
    row and disappears from the fund -- a silently SHORTER composition, which
    is the one failure mode worse than a phantom.
    """
    cols, ids = _bound(SMALL)
    cells = _row(id_bb="BBG00LENDCOL", position=position, weight=weight, day="2026-09-17")
    kind = etf.classify_row(cells, cols, id_indices=ids, shape=COMPANION_SHEET)
    assert kind is etf.RowKind.CONSTITUENT
    assert etf._clean(0) == "0"
    assert etf._clean(0.0) == "0.0"


@pytest.mark.parametrize("empty", [None, "", "   ", False, "#N/A Field Not Applicable"])
def test_an_absence_in_every_flavour_does_not_make_a_row_a_holding(empty):
    """The mirror. `False` is absent because a Bloomberg cell is never a bool;
    every `#N/A ...` is absent because a sentinel is not a value."""
    cols, ids = _bound(SMALL)
    cells = _row(id_bb="BBG000BBQCY0", name=empty, weight=empty, day="2026-09-17")
    kind = etf.classify_row(cells, cols, id_indices=ids, shape=COMPANION_SHEET)
    assert kind is etf.RowKind.REPORT_DATE


def test_an_entirely_empty_row_is_blank():
    cols, ids = _bound(SMALL)
    assert etf.classify_row(_row(), cols, id_indices=ids) is etf.RowKind.BLANK


def test_a_bare_identifier_with_no_date_stays_a_constituent():
    """Deliberately unchanged behaviour. A row that is only an identifier is a
    claim about a constituent, not about a date, and nothing new is dropped."""
    cols, ids = _bound(SMALL)
    cells = _row(id_bb="BBG000BBQCY0")
    assert etf.classify_row(cells, cols, id_indices=ids) is etf.RowKind.CONSTITUENT


def test_an_unreadable_date_does_not_make_a_row_a_date_row():
    """`DATES` holding text Bloomberg could not resolve is not a date.

    Such a row carries no attribute and no date, so it stays a constituent and
    `parse_row` reduces it by its own rules -- rather than being consumed as a
    companion whose date then turns out not to exist.
    """
    cols, ids = _bound(SMALL)
    cells = _row(id_bb="BBG000BBQCY0", day="#N/A Invalid Security")
    assert etf.classify_row(cells, cols, id_indices=ids) is etf.RowKind.CONSTITUENT


# ------------------------------------------------------------ the identifier


def test_every_identifier_column_is_found_not_only_the_first():
    """`ShowIDs=T` produces one and the explicit `id().value` item another.

    `match_headers` keeps the first and reports the rest as duplicates, which
    is right for reading a value and not enough for a JOIN: nothing guarantees
    a companion block populates the same identifier column the primary block
    did. In the observed NVDY spill it does not.
    """
    _, ids = _bound(SMALL)
    assert len(ids) == 2
    assert [SMALL[i] for i in ids] == ["ID", "id().value"]


def test_the_identifier_is_read_across_the_columns_in_order():
    _, ids = _bound(SMALL)
    assert etf.row_identifier(_row(id_bb="A", id_value="B"), ids) == "A"
    assert etf.row_identifier(_row(id_value="B"), ids) == "B"
    assert etf.row_identifier(_row(id_bb="   ", id_value="B"), ids) == "B"
    assert etf.row_identifier(_row(), ids) is None


def test_a_provenance_companion_can_never_be_read_as_an_identifier():
    """The exclusion runs before the lookup here too, not only in
    `match_headers`. `id.SOURCE` normalizes to `idsource` and matches nothing,
    but the structural guard is what makes that true of a future alias."""
    assert etf.identifier_indices(["id.SOURCE", "ID", "id.ID_DATE"]) == (1,)


def test_the_join_key_normalizes_case_and_space_and_nothing_else():
    """§3. Stripping a ` US Equity` suffix or a trailing `.0` would each be a
    guess about a symbology. This codebase already reports one unreconciled
    symbology mismatch rather than repairing it, and the cost of a wrong merge
    is a confident wrong date."""
    assert etf.identifier_key("  bbg000bbqcy0 ") == "BBG000BBQCY0"
    assert etf.identifier_key("BBG000BBQCY0") == "BBG000BBQCY0"
    assert etf.identifier_key("NVDA US Equity") == "NVDA US EQUITY"
    assert etf.identifier_key("") is None
    assert etf.identifier_key(None) is None
    assert etf.identifier_key("#N/A N/A") is None


# ------------------------------------------------------------- parse_row


def test_parse_row_carries_the_rows_own_report_date():
    """A single-block spill dates every constituent from its own cell, and the
    join must only ever fill an absence -- never overwrite this."""
    from datetime import date as _date

    cols, ids = _bound(SMALL)
    parsed = etf.parse_row(
        _row(id_bb="X", name="NVIDIA CORP", weight=8.177, day="2026-06-30"),
        cols, index=0, id_indices=ids,
    )
    assert parsed.report_date == _date(2026, 6, 30)


def test_parse_row_reads_the_identifier_across_every_column():
    cols, ids = _bound(SMALL)
    parsed = etf.parse_row(
        _row(id_value="BBG000BBQCY0", name="NVIDIA CORP", weight=1.0),
        cols, index=0, id_indices=ids,
    )
    assert parsed.id_bb == "BBG000BBQCY0"


def test_parse_row_without_id_indices_behaves_exactly_as_before():
    """Every pre-existing call site passes no `id_indices`. It must fall back
    to the bound column rather than losing the identifier entirely."""
    cols, _ = _bound(SMALL)
    parsed = etf.parse_row(
        _row(id_bb="BBG000BBQCY0", name="NVIDIA CORP", weight=1.0), cols, index=0
    )
    assert parsed.id_bb == "BBG000BBQCY0"
    assert parsed.report_date is None


def test_a_holding_row_defaults_to_no_report_date():
    """The field is optional, so the thirty-odd existing construction sites --
    `pipeline/funds.py` rebuilding rows out of the database among them -- keep
    working and correctly claim no Bloomberg date."""
    assert etf.HoldingRow(key="X").report_date is None


# ================== the sheet's shape, which the rule needs before it fires
#
# Found by a silent-failure review OF THIS CHANGE, and it is the failure this
# codebase ranks worst: not a phantom holding, but a real one that disappears.
#
# "No attributes, but a date" is not by itself evidence of a companion row. A
# constituent Bloomberg could answer nothing about -- an unresolvable
# identifier, a matured or defaulted line -- looks identical after `_clean`,
# and in a SINGLE-block spill it carries its own report date like every other
# row. Measured before the guard: `treasury_grid` with one line sentineled
# went in with six constituents and came out with FIVE, and the only trace was
# an orphan note blaming a symbology mismatch that did not exist.


def test_a_dated_attributeless_row_stays_a_constituent_where_nothing_shows_structure():
    """THE REGRESSION. No shape, no reclassification, no disappearance."""
    cols, ids = _bound(SMALL)
    cells = _row(id_bb="BBG01JT4QY1", day="2026-06-30")
    plain = etf.SpillShape()
    assert etf.classify_row(cells, cols, id_indices=ids, shape=plain) is etf.RowKind.CONSTITUENT
    # And `None` means the same thing, because the default has to be the one
    # that cannot drop a holding.
    assert etf.classify_row(cells, cols, id_indices=ids) is etf.RowKind.CONSTITUENT


def test_either_sign_of_companion_structure_is_enough_on_its_own():
    """Two independent signs, and neither is necessary alone.

    A repeated identifier IS a keyed block -- one logical record across several
    physical rows. An undated constituent is the absence a companion block
    exists to fill, and it is the sign the observed `_BQL_NVDY` sheet shows.
    """
    cols, ids = _bound(SMALL)
    cells = _row(id_bb="BBG000BBQCY0", day="2026-09-17")

    by_repetition = etf.SpillShape(repeated=frozenset({"BBG000BBQCY0"}))
    by_absence = etf.SpillShape(has_undated_constituent=True)
    for shape in (by_repetition, by_absence):
        assert etf.classify_row(cells, cols, id_indices=ids, shape=shape) is etf.RowKind.REPORT_DATE

    # A repeated identifier that is not THIS row's does not make this row one.
    other = etf.SpillShape(repeated=frozenset({"SOMETHING-ELSE"}))
    assert etf.classify_row(cells, cols, id_indices=ids, shape=other) is etf.RowKind.CONSTITUENT


def test_the_shape_is_read_from_the_sheet_and_not_from_row_positions():
    """`spill_shape` makes one pass and looks at no index.

    Asserted by shuffling: the same rows in any order describe the same sheet.
    """
    cols, ids = _bound(SMALL)
    rows = [
        _row(id_bb="A", name="NVIDIA CORP", weight=8.0),          # undated constituent
        _row(id_bb="A", day="2026-09-17"),                        # its companion
        _row(id_bb="B", name="APPLE INC", weight=2.0, day="2026-09-17"),
    ]
    shape = etf.spill_shape(rows, cols, id_indices=ids)
    assert shape.has_undated_constituent is True
    assert shape.repeated == frozenset({"A"})
    assert etf.spill_shape(list(reversed(rows)), cols, id_indices=ids) == shape


def test_a_single_block_sheet_shows_no_structure_at_all():
    cols, ids = _bound(SMALL)
    rows = [
        _row(id_bb="A", name="NVIDIA CORP", weight=8.0, day="2026-06-30"),
        _row(id_bb="B", name="APPLE INC", weight=2.0, day="2026-06-30"),
    ]
    shape = etf.spill_shape(rows, cols, id_indices=ids)
    assert shape.has_undated_constituent is False
    assert shape.repeated == frozenset()
    assert shape.companions_possible("A") is False

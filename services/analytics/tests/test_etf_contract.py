"""The Bloomberg ETF contract, on its own. No database, no openpyxl, no network.

`enrichment/etf.py` is where every ETF decision is declared -- what is asked
for, what a percent means, what a constituent is, and which securities get
asked about at all -- so it is where those decisions can be tested without a
workbook or a workspace in the way.

The three that matter most, and why each is a test rather than a comment:

- **The unit conversions.** Bloomberg publishes percent and Ramos stores
  fractions, so every expense ratio and every weight crosses a factor of a
  hundred exactly once. A second crossing is invisible in the output -- 93%
  and 0.93% are both numbers -- and it would reach every figure that touches
  the fund.
- **The candidate rule.** §4 requires that no code change is needed when an
  ordinary new ETF joins a model, and §5 forbids solving the EGG classification
  by naming EGG. Both are properties of one function, and both are asserted.
- **The exposure buckets.** A Treasury bill has no equity sector. A taxonomy
  that only names sectors reports a T-bill fund as entirely unclassified, which
  is what the vendor path did.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.enrichment import etf
from ramos.enrichment.etf import Exposure, FundField, HoldingColumn, HoldingRow
from ramos.marketdata import sources


# --------------------------------------------------------------------- units


@pytest.mark.parametrize(
    "published, expected",
    [
        (0.93, 0.0093),   # EGGQ, as the product owner supplied it
        (0.92, 0.0092),   # EGGY
        (0.07, 0.0007),   # CLIP
        ("0.93", 0.0093),  # Bloomberg returns numbers as text often enough
        (0.0, 0.0),
    ],
)
def test_a_published_expense_ratio_becomes_a_fraction_exactly_once(published, expected):
    assert etf.expense_ratio_fraction(published) == pytest.approx(expected)


def test_an_absent_expense_ratio_is_absent_and_not_zero():
    """A fee of zero and no fee at all are different claims about a fund."""
    for absent in (None, "", "   ", "#N/A N/A", "#N/A Field Not Applicable"):
        assert etf.expense_ratio_fraction(absent) is None


@pytest.mark.parametrize("value", [93.0, 100.0, 4.0, -1.0])
def test_an_expense_ratio_that_cannot_be_one_is_refused_not_stored(value):
    """THE HUNDREDFOLD ERROR, refused where it enters rather than downstream.

    `0.93` read as a fraction is a 93% annual fee. It is arithmetically a
    number, it would pass every NaN and infinity guard in the application, and
    it would swamp every net-of-fee figure the fund appears in -- quietly,
    because nothing downstream knows what a plausible fee looks like.
    """
    with pytest.raises(etf.UnitError):
        etf.expense_ratio_fraction(value)


def test_a_published_weight_becomes_a_fraction_exactly_once():
    assert etf.weight_fraction(8.177) == pytest.approx(0.08177)
    assert etf.weight_fraction("8.177") == pytest.approx(0.08177)
    assert etf.weight_fraction(-5.17) == pytest.approx(-0.0517)


def test_a_negative_weight_is_a_real_weight():
    """CLIP publishes one. A floor at zero would silently drop a fund's cash
    line and leave the remaining weights adding to more than the fund."""
    assert etf.weight_fraction(-5.17) < 0


def test_a_weight_that_is_already_a_fraction_is_refused():
    """A weight of 817.7 -- a fraction fed in where a percent was meant -- is
    outside any fund and is refused rather than stored as 8.177x."""
    with pytest.raises(etf.UnitError):
        etf.weight_fraction(817.7)


def test_the_source_vocabulary_has_one_spelling():
    """Three modules name these strings and a fourth closes them with a CHECK.

    `marketdata.sources` is the definition; `etf` re-exports it and
    `enrichment.types.Source` carries it for the advisor store. If these ever
    disagree, a row written by one path becomes invisible to a query written by
    another, and nothing raises.
    """
    from ramos.enrichment.types import Source

    assert etf.BLOOMBERG == sources.BLOOMBERG
    assert Source.BLOOMBERG.value == sources.BLOOMBERG
    assert Source.VENDOR.value == sources.VENDOR
    assert sources.SOURCES == {sources.VENDOR, sources.BLOOMBERG}


# ---------------------------------------------------------------- formulas


def test_the_holdings_formula_names_one_fund_and_asks_for_headers():
    formula = etf.holdings_formula("EGGQ")
    assert formula.startswith("=_xll.BQL(")
    assert "holdings('EGGQ US Equity')" in formula
    # Without headers the importer has nothing to locate columns by, and
    # position is not an acceptable substitute -- see the module docstring.
    assert "ShowHeaders=T" in formula
    assert "ShowIDs=T" in formula


def test_a_historical_holdings_formula_pins_the_report_date():
    formula = etf.holdings_formula("EGGQ", as_of=date(2025, 6, 30))
    assert "holdings('EGGQ US Equity',dates=2025-06-30)" in formula


def test_every_requested_column_appears_in_the_formula_once():
    """Compared against the parsed expression list, not by substring count.

    `name` is a substring of `classification_name(GICS,1)`, so counting
    occurrences finds three and proves nothing about either.
    """
    formula = etf.holdings_formula("X")
    body = formula.split('","')[1]
    asked = body.split(",")
    # Rejoin the two expressions that legitimately contain a comma.
    asked = _regroup(asked)
    for column in etf.COLUMN_ORDER:
        if column in etf._OPTION_SOURCED:
            continue
        assert asked.count(column.spec.expression) == 1, column
    assert len(asked) == len(etf.COLUMN_ORDER) - len(etf._OPTION_SOURCED)


def _regroup(parts: list[str]) -> list[str]:
    """`classification_name(GICS` + `1)` back into one expression."""
    out: list[str] = []
    for part in parts:
        if out and out[-1].count("(") > out[-1].count(")"):
            out[-1] = f"{out[-1]},{part}"
        else:
            out.append(part)
    return out


def test_the_formula_carries_no_double_quote_that_would_close_its_argument():
    """An expression containing `"` would terminate the Excel string early and
    produce a formula Excel refuses to parse, on a workbook nobody can refresh."""
    formula = etf.holdings_formula("EGGQ", as_of=date(2025, 3, 31))
    inner = formula[len("=_xll.BQL(") : -1]
    # Three quoted arguments, so exactly six quote characters.
    assert inner.count('"') == 6


def test_the_classification_formulas_are_not_wrapped_in_iferror():
    """The sentinel IS the signal for these four.

    `#N/A Field Not Applicable` on `FUND_TYP` is Bloomberg saying "this is not
    a fund". Wrapped in `IFERROR` it becomes an empty string, which is what a
    cell that was never calculated also looks like -- and the importer would
    lose the difference between "asked, not a fund" and "never asked".
    """
    for field in (
        FundField.FUND_TYPE,
        FundField.SECURITY_TYPE,
        FundField.SECURITY_TYPE2,
        FundField.MARKET_SECTOR,
    ):
        assert "IFERROR" not in etf.master_formula(field, "B3")


def test_the_expense_ratio_formula_uses_the_confirmed_mnemonic():
    assert FundField.EXPENSE_RATIO.spec.mnemonic == "FUND_EXPENSE_RATIO"
    assert 'FUND_EXPENSE_RATIO' in etf.master_formula(FundField.EXPENSE_RATIO, "B7")


def test_the_expense_ratio_formula_does_not_divide_by_a_hundred_in_excel():
    """The conversion belongs in one place and it is `expense_ratio_fraction`.

    Two of the Universe formulas do divide in Excel (`RT080/100`, `DV178/100`),
    which is why this is worth pinning: doing it here as well would halve
    nothing and square the error -- 0.93 would arrive as 0.0093 and be divided
    again to 0.000093, a fee two orders of magnitude too small and entirely
    plausible-looking.
    """
    assert not etf.master_formula(FundField.EXPENSE_RATIO, "B3").endswith("/100")


def test_a_helper_sheet_name_is_derived_from_the_ticker_and_fits_excel():
    assert etf.helper_sheet_name("EGGQ") == "_BQL_EGGQ"
    assert etf.helper_sheet_name("BRK.B") == "_BQL_BRK.B"
    long = etf.helper_sheet_name("A" * 50)
    assert len(long) <= 31
    # Excel forbids these outright; a name carrying one makes `save` raise.
    assert not set(etf.helper_sheet_name("A/B:C*D?E[F]")) & set(r":\/?*[]")


# --------------------------------------------------------- classification


def test_bloomberg_fund_type_settles_a_fund():
    assert etf.asset_type_for(fund_type="ETF") == "etf"
    assert etf.asset_type_for(fund_type="Open-End Fund") == "fund"


def test_fund_type_is_consulted_before_security_type():
    """A US-listed ETF answers `MARKET_SECTOR_DES = Equity`, and its
    `SECURITY_TYP2` varies by build. Reading either first classifies every ETF
    in the workbook as a share."""
    assert (
        etf.asset_type_for(fund_type="ETF", security_type2="Common Stock",
                           security_type="Equity")
        == "etf"
    )


def test_an_ordinary_share_stays_a_share():
    assert (
        etf.asset_type_for(
            fund_type="#N/A Field Not Applicable", security_type2="Common Stock"
        )
        == "equity"
    )


def test_bloomberg_saying_nothing_changes_nothing():
    """`None` is not 'other'. Conflating them is the shape of the defect this
    whole function replaces: an absence turned into an assertion."""
    assert etf.asset_type_for() is None
    assert etf.asset_type_for(fund_type="", security_type2="") is None
    assert etf.asset_type_for(fund_type="#N/A N/A") is None
    assert etf.asset_type_for(security_type2="Something Ramos Has Never Seen") is None


# ------------------------------------------------------------- candidates


#: Every ticker this assignment is about. A hard-coded set anywhere in the ETF
#: path would be the easy way to fix EGG and the one thing that guarantees the
#: next ordinary fund needs a code change.
FORBIDDEN_TICKERS = ("EGGQ", "EGGY", "EGGS", "CLIP", "NVDY", "SPY", "QQQ", "IWM")


def _code_only(module) -> str:
    """A module's executable source, with docstrings and comments removed.

    Prose is not the thing under test. `enrichment/etf.py` explains the
    classification defect and cannot do that without naming the funds it
    happened to, and a test that forbade the explanation would be a test
    against documentation. What must contain no ticker is the part that RUNS --
    every identifier, every literal, every branch.

    `ast` drops comments on the way in; the docstring of each module, class and
    function is removed explicitly. What is left and unparsed still contains
    every string literal used as a value, which is where a hard-coded set would
    actually live.
    """
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(module))
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = node.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def test_the_candidate_rule_names_no_ticker():
    """§5 and §32-H, as a property of the source rather than of a review."""
    source = _code_only(etf)
    for ticker in FORBIDDEN_TICKERS:
        assert ticker not in source, f"{ticker} is named in enrichment/etf.py code"


def test_no_module_in_the_etf_path_branches_on_a_ticker():
    """The same property, across every module that decides what gets asked for
    or what gets stored. One of them naming a fund would make the whole design
    a four-ticker special case wearing a general interface."""
    from ramos.db import funds as funds_store
    from ramos.pipeline import enrichment as pipeline

    for module in (etf, funds_store, pipeline):
        source = _code_only(module)
        for ticker in FORBIDDEN_TICKERS:
            assert ticker not in source, f"{ticker} is named in {module.__name__} code"


# ------------------------------- the one module that IS allowed to name a fund


def _without_the_table(module, *names: str) -> str:
    """A module's executable source with the named top-level assignments gone.

    The exception table is the declared, reviewable part. Everything else is
    the mechanism, and the mechanism is what must generalise -- so the test
    excises the table and then applies the ordinary no-ticker rule to what is
    left. A ticker surviving that is a ticker in a BRANCH.
    """
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(module))
    tree.body = [
        node
        for node in tree.body
        if not (
            isinstance(node, (ast.Assign, ast.AnnAssign))
            and set(names)
            & {
                t.id
                for t in (
                    node.targets
                    if isinstance(node, ast.Assign)
                    else [node.target]
                )
                if isinstance(t, ast.Name)
            }
        )
    ]
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = node.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def test_the_omission_mechanism_names_no_fund():
    """§5, held at the only place this codebase relaxes it.

    `enrichment/profiles.py` exists because one Bloomberg item is not
    answerable for one fund's universe, and that fact has to be written down
    somewhere. What must not happen is it leaking into logic: a `if ticker ==`
    in `omitted_columns`, a second table keyed on something ticker-shaped, a
    special case in the notes. Remove `OMISSIONS` and the module must be as
    ticker-free as `etf.py` itself.
    """
    from ramos.enrichment import profiles

    # Both names: the frozen public view AND the backing dict it wraps. The
    # first version excised only `OMISSIONS`, so renaming the backing dict to
    # `_OMISSIONS` while adding the freeze would have left every ticker in the
    # scanned source -- which is to say the test would have failed loudly, and
    # it did. A test that can be satisfied by renaming a variable is not a test.
    source = _without_the_table(profiles, "OMISSIONS", "_OMISSIONS")
    for ticker in FORBIDDEN_TICKERS:
        assert ticker not in source, f"{ticker} is named outside the table"


def test_the_omission_table_is_the_only_relaxation_and_it_is_small():
    """A table nobody bounds is a list of special cases with extra steps.

    Bounded here rather than in the module, because the bound is a property of
    the DESIGN -- "this is an exception, not a configuration surface" -- and a
    module that enforced its own size limit would just be asking to have it
    raised.
    """
    from ramos.enrichment import profiles

    assert len(profiles.OMISSIONS) <= 3, profiles.OMISSIONS
    for ticker, entries in profiles.OMISSIONS.items():
        assert ticker == ticker.strip().upper(), ticker
        assert entries, f"{ticker} is in the table and omits nothing"
        for column, why in entries.items():
            # A required column cannot be omitted anywhere, and the table is
            # the one place that could try.
            assert not column.spec.required, f"{ticker}: {column.value} is required"
            # Every entry carries its own reason, because the reason is what
            # the workbook and the import log print to explain a blank cell.
            assert isinstance(why, str) and len(why) > 40, (ticker, column)


def test_the_omission_table_cannot_be_rewritten_at_runtime():
    """A module constant in `__all__` is writable by everything that imports it.

    The contract test above scans SOURCE for tickers, so it can only see a
    table that is written down. It cannot see one edited at runtime -- and the
    edit that does real damage is the easy one: adding a REQUIRED column to a
    fund's set makes `holdings_formula` raise inside `_write_helper_sheets`'
    per-fund loop, which aborts the entire master-workbook build for EVERY
    fund, from a line nowhere near this module.

    Frozen at BOTH levels, because a `MappingProxyType` around the outer dict
    leaves every inner one writable -- the same mistake `@dataclass(frozen=True)`
    makes about a payload, which is why `AnalysisSnapshot` wraps recursively.
    """
    from ramos.enrichment import profiles
    from ramos.enrichment.etf import HoldingColumn

    with pytest.raises((TypeError, AttributeError)):
        profiles.OMISSIONS["ZZNEWFUND"] = {}
    with pytest.raises((TypeError, AttributeError)):
        profiles.OMISSIONS.pop("CLIP")
    for entries in profiles.OMISSIONS.values():
        with pytest.raises((TypeError, AttributeError)):
            entries[HoldingColumn.NAME] = "injected"

    # And the accessor hands out no writable reference of its own.
    handed = profiles.omitted_columns("CLIP")
    assert isinstance(handed, frozenset)


def test_the_workbook_consults_the_table_rather_than_reimplementing_it():
    """One decision point. Two would be two things to keep in step."""
    from ramos.enrichment import workbook

    source = _code_only(workbook)
    for ticker in FORBIDDEN_TICKERS:
        assert ticker not in source, f"{ticker} is named in workbook.py code"
    assert "profiles.omitted_columns" in source


def test_the_multi_block_audit_is_read_by_the_importer():
    """A per-holding fact nobody prints is one that was never true.

    `HoldingsSheet` gained four fields for the keyed multi-block result:
    which constituents Bloomberg gave no report date for, which identifiers it
    dated more than once, which dates matched no constituent, and how many rows
    were a companion block. None of it can be stored -- `etf_holding` has one
    `as_of` and no per-constituent date column -- so the import log is the only
    place it can surface, and a field computed on every sheet read with no
    reader is exactly the pattern this codebase keeps catching in itself.

    Asserted against the EXECUTABLE source with docstrings and comments
    stripped, so a comment promising to report them does not pass.
    """
    from ramos.pipeline import enrichment as pipeline

    source = _code_only(pipeline)
    for field in (
        "undated_constituents",
        "conflicting_date_ids",
        "orphan_date_ids",
    ):
        assert f"sheet.{field}" in source, f"nothing reads HoldingsSheet.{field}"


def test_the_row_discriminator_names_no_fund_either():
    """The classifier is new executable code in `etf.py`, so it is in scope of
    the same rule: a spill shape must never be decided by which fund it is."""
    source = _code_only(etf)
    for ticker in FORBIDDEN_TICKERS:
        assert ticker not in source, f"{ticker} is named in enrichment/etf.py code"
    # And it decides on columns, not on row positions.
    assert "HOLDING_ATTRIBUTES" in source


def test_an_unclassified_security_is_a_candidate():
    """The state the silent-equity-default repair leaves EGG in, and the state
    any future security the vendor declines to type will be in."""
    assert etf.is_fund_candidate("other")


def test_an_ordinary_new_etf_is_a_candidate_with_no_code_change():
    assert etf.is_fund_candidate("etf")
    assert etf.is_fund_candidate("fund")


def test_a_share_is_not_a_candidate():
    assert not etf.is_fund_candidate("equity")
    assert not etf.is_fund_candidate(None)
    assert not etf.is_fund_candidate("")


# ----------------------------------------------------------- header matching


def test_headers_are_located_by_name_not_by_position():
    """The defect this exists for: Bloomberg adding or reordering a column.

    The same headers in a different order must produce the same mapping. An
    importer reading the fourth column as the weight would store a market value
    as a weight the day Bloomberg prepended a column -- silently, because a
    number is a number.
    """
    forward = ["ID", "NAME", "WEIGHTS", "AS_OF_DATE", "MARKET_VALUE"]
    shuffled = ["MARKET_VALUE", "AS_OF_DATE", "WEIGHTS", "NAME", "ID"]
    a, _, _ = etf.match_headers(forward)
    b, _, _ = etf.match_headers(shuffled)
    assert a.keys() == b.keys()
    assert forward[a[HoldingColumn.WEIGHT]] == "WEIGHTS"
    assert shuffled[b[HoldingColumn.WEIGHT]] == "WEIGHTS"


def test_header_matching_ignores_case_and_punctuation():
    found, _, _ = etf.match_headers(
        ["name", "Weights", "Classification Name (BICS, 1)", "as of date"]
    )
    assert HoldingColumn.NAME in found
    assert HoldingColumn.WEIGHT in found
    assert HoldingColumn.BICS_SECTOR in found
    assert HoldingColumn.REPORT_DATE in found


def test_a_header_ramos_has_no_name_for_is_reported_never_guessed():
    _, unmatched, _ = etf.match_headers(["NAME", "WEIGHTS", "AS_OF_DATE", "REVISION_ID"])
    assert unmatched == ("REVISION_ID",)


def test_a_missing_required_column_is_named():
    _, _, missing = etf.match_headers(["NAME", "MARKET_VALUE"])
    assert HoldingColumn.WEIGHT in missing
    assert HoldingColumn.REPORT_DATE in missing
    assert HoldingColumn.NAME not in missing


def test_a_duplicated_header_takes_the_first():
    found, _, _ = etf.match_headers(["ID", "NAME", "WEIGHTS", "AS_OF_DATE", "ID"])
    assert found[HoldingColumn.ID] == 0


# -------------------------------------------------------------- exposure


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"asset_class": "Governments"}, Exposure.GOVERNMENT),
        ({"asset_class": "Equities"}, Exposure.EQUITY),
        ({"asset_class": "Corporates"}, Exposure.CORPORATE),
        ({"asset_class": "Funds"}, Exposure.FUND),
        ({"security_type": "US GOVERNMENT"}, Exposure.GOVERNMENT),
        ({"security_type": "OPT"}, Exposure.DERIVATIVE),
        ({"security_type": "FUT"}, Exposure.DERIVATIVE),
        ({"security_type": "SPOT"}, Exposure.CASH),
        ({"security_type2": "Common Stock"}, Exposure.EQUITY),
        ({"security_type": "ETP"}, Exposure.FUND),
        ({"name": "CASH"}, Exposure.CASH),
        ({"name": "OTHER PAYABLE & RECEIVABLES"}, Exposure.OTHER),
        ({"name": "SECURITIES LENDING COLLATERAL"}, Exposure.OTHER),
    ],
)
def test_a_constituent_lands_in_the_bucket_its_own_kind_names(kwargs, expected):
    assert etf.bucket_for(**kwargs) is expected


def test_a_treasury_bill_is_not_an_unclassified_equity():
    """§13, and the whole reason exposure is not a sector list.

    A government bond carries no GICS sector. Under a sector-only taxonomy
    every constituent of a T-bill fund reads as Unclassified, and the fund
    reports 100% of itself as data Ramos does not have -- which is false and
    reads as a coverage failure.
    """
    assert (
        etf.bucket_for(asset_class="Governments", security_type="US GOVERNMENT")
        is Exposure.GOVERNMENT
    )


def test_the_asset_class_outranks_the_sector():
    """A government bond that arrived with a sector string attached must not be
    filed as equity because of it."""
    assert (
        etf.bucket_for(asset_class="Governments", security_type2="Common Stock")
        is Exposure.GOVERNMENT
    )


def test_an_unrecognised_constituent_is_unclassified_and_says_so():
    assert etf.bucket_for(name="SOMETHING NEW") is Exposure.UNCLASSIFIED


def _row(key: str, weight: float | None, **kw) -> HoldingRow:
    return HoldingRow(key=key, weight=weight, **kw)


def test_unclassified_weight_is_never_dropped():
    """§17. A bucket that disappears makes the table add up to whatever
    happened to be classifiable, under a heading that reads as the whole fund."""
    totals = dict(
        etf.exposure_totals(
            [
                _row("A", 0.6, asset_class="Equities"),
                _row("B", 0.4, name="MYSTERY"),
            ]
        )
    )
    assert totals[Exposure.EQUITY] == pytest.approx(0.6)
    assert totals[Exposure.UNCLASSIFIED] == pytest.approx(0.4)


def test_unclassified_sorts_last_however_large_it_is():
    order = [b for b, _ in etf.exposure_totals(
        [_row("A", 0.9, name="MYSTERY"), _row("B", 0.1, asset_class="Equities")]
    )]
    assert order[-1] is Exposure.UNCLASSIFIED


# ------------------------------------------------------- weights and audit


def test_top_holdings_come_from_the_complete_snapshot_by_weight():
    rows = [_row("A", 0.1), _row("B", 0.5), _row("C", 0.3)]
    assert [r.key for r in etf.top_holdings(rows, 2)] == ["B", "C"]


def test_a_large_short_is_not_a_top_holding():
    """Sorting by magnitude would put a fund's biggest hedge at the top of a
    table headed 'Top Holdings'."""
    rows = [_row("LONG", 0.4), _row("SHORT", -0.9), _row("MID", 0.3)]
    assert [r.key for r in etf.top_holdings(rows, 2)] == ["LONG", "MID"]


def test_a_constituent_with_no_weight_sorts_last_rather_than_vanishing():
    rows = [_row("SIZED", 0.2), _row("UNSIZED", None)]
    assert [r.key for r in etf.top_holdings(rows, 5)] == ["SIZED", "UNSIZED"]


def test_a_balanced_snapshot_reports_no_problems():
    audit = etf.audit_weights([_row("A", 0.6), _row("B", 0.4)])
    assert audit.balanced
    assert audit.problems == ()


def test_a_treasury_fund_with_negative_cash_is_still_balanced():
    """CLIP's real shape. A validator demanding exactly 100% with no negatives
    would refuse a fund that is correctly reported."""
    audit = etf.audit_weights(
        [_row("BILL", 1.0517), _row("CASH", -0.0517)]
    )
    assert audit.balanced
    assert audit.negative == 1


def test_a_snapshot_that_does_not_add_up_is_reported_not_repaired():
    audit = etf.audit_weights([_row("A", 0.4), _row("B", 0.2)])
    assert not audit.balanced
    assert any("not within" in p for p in audit.problems)
    # And nothing was scaled on the way through.
    assert audit.total == pytest.approx(0.6)


def test_duplicate_constituents_are_named():
    audit = etf.audit_weights([_row("A", 0.5), _row("A", 0.5)])
    assert audit.duplicates == ("A",)


def test_a_constituent_with_no_weight_is_counted_not_read_as_zero():
    audit = etf.audit_weights([_row("A", 1.0), _row("B", None)])
    assert audit.missing_weight == 1
    assert audit.total == pytest.approx(1.0)
    assert any("no weight" in p for p in audit.problems)


# ------------------------------------------------------------ holding keys


def test_a_constituent_is_keyed_by_its_ticker_when_it_has_one():
    assert etf.holding_key(ticker="aapl", id_bb="BBG1", name="APPLE") == "AAPL"


def test_a_treasury_bill_is_keyed_by_its_bloomberg_id():
    """`etf_holding.constituent_ticker` is NOT NULL and part of the primary
    key, so a constituent with no quote-symbology ticker still needs one."""
    assert etf.holding_key(id_bb="BBG01JT4QY1", name="B 0 07/02/26") == "BBG01JT4QY1"


def test_a_cash_line_is_keyed_by_its_name():
    assert etf.holding_key(name="CASH") == "~CASH"


def test_a_nameless_row_falls_back_to_its_position_and_says_so():
    """The `~ROW` prefix marks a key that will move if Bloomberg reorders --
    which shows up as a deletion and an insertion in one snapshot rather than
    as silent corruption of another."""
    assert etf.holding_key(index=4) == "~ROW4"


# ------------------------------------------------------------------ dates


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("2026-06-30", date(2026, 6, 30)),
        ("6/30/2026", date(2026, 6, 30)),
        ("20260630", date(2026, 6, 30)),
        (date(2026, 6, 30), date(2026, 6, 30)),
        (46203, date(2026, 6, 30)),
    ],
)
def test_a_bloomberg_date_is_read_in_every_shape_it_arrives_in(raw, expected):
    """`DVD_PAY_DT` taught this codebase that Bloomberg returns dates as TEXT
    often enough that a reader assuming a serial imports nothing, ever."""
    assert etf.as_date(raw) == expected


def test_something_that_is_not_a_date_is_an_absence_not_a_guess():
    for raw in (None, "", "#N/A N/A", "not a date", 0, 999999):
        assert etf.as_date(raw) is None


def test_parse_row_converts_the_weight_and_nothing_else_does():
    columns, _, _ = etf.match_headers(["NAME", "WEIGHTS", "AS_OF_DATE"])
    row = etf.parse_row(["APPLE INC", 8.177, "2026-06-30"], columns)
    assert row is not None
    assert row.weight == pytest.approx(0.08177)


def test_parse_row_keeps_an_implausible_weight_out_rather_than_refusing_the_fund():
    """One bad constituent must not cost a fund its whole composition, and an
    absent weight is measurably different from an invented one."""
    columns, _, _ = etf.match_headers(["NAME", "WEIGHTS", "AS_OF_DATE"])
    row = etf.parse_row(["ODD", 99999.0, "2026-06-30"], columns)
    assert row is not None and row.weight is None


def test_a_blank_spill_row_is_skipped():
    columns, _, _ = etf.match_headers(["NAME", "WEIGHTS", "AS_OF_DATE"])
    assert etf.parse_row([None, None, None], columns) is None


def test_every_multi_block_audit_field_has_a_reader():
    """The full set, not the three that were wired first.

    `date_rows`, `unkeyed_date_rows` and `unreadable_rows` count rows that can
    appear in NO other field -- a companion Ramos could not key, a row that
    carried a value and named nothing. A counter nobody prints is worse than
    no counter: it gives the impression the thing is tracked.
    """
    from ramos.pipeline import enrichment as pipeline

    source = _code_only(pipeline)
    for field in (
        "undated_constituents",
        "conflicting_date_ids",
        "orphan_date_ids",
        "date_rows",
        "unkeyed_date_rows",
        "unreadable_rows",
    ):
        assert f"sheet.{field}" in source, f"nothing reads HoldingsSheet.{field}"

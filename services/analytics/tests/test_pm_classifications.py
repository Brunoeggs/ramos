"""The firm's own classification of five funds, on every surface that shows one.

Pure. No database, no network, no fixtures of the firm's real models -- every
subject here is built in the test, and the two ordinary-security controls
(`AAPL`, `ZZZQ`) exist so "the override is narrow" is asserted rather than
assumed.

The property under test is not "these strings appear somewhere". It is that
**one lookup answers for every surface**: the portfolio manager's Holdings tab,
the Analytics screen, the advisor's model sheet, the fund drill-down, the
securities screens and the client Excel workbook all resolve the same word for
the same ticker, because they all call the same function. A second copy in the
advisor path is exactly the defect this file is here to prevent, so the last
test reads the executable source of every rendering module and requires the
five strings to appear in none of them.
"""

from __future__ import annotations

import ast
from datetime import date
import inspect
import re
from types import SimpleNamespace

import pytest

from ramos.advisor import modelsheet
from ramos.api import advisor as advisor_ui
from ramos.api import analytics as analytics_ui
from ramos.api import design as d
from ramos.api import funds as funds_ui
from ramos.api import views as views_ui
from ramos.api import workspace
from ramos.deliverables import classification


#: The five, as the product owner supplied them. Written out here INDEPENDENTLY
#: of the module, so an edit to the table has to be made in both places
#: deliberately -- the same standard `test_advisor_model_sheet.py` applies to
#: the twenty-one column headings.
EXPECTED = {
    "EGGY": "High Yield Fund",
    "EGGQ": "High Growth Equity",
    "EGGS": "Moderate Growth Fund",
    "NVDY": "NVDA Option Income ETF",
    "CLIP": "Ultra-Short Treasury ETF",
}

#: An ordinary operating company with a real vendor sector.
CONTROL_EQUITY = ("AAPL", "Information Technology")
#: An ORDINARY security the vendor genuinely failed to classify and the firm
#: has no name for. It must keep reading as the marked gap it is.
CONTROL_GAP = "ZZZQ"


# ------------------------------------------------------- 1-5, the five values


@pytest.mark.parametrize("ticker,expected", sorted(EXPECTED.items()))
def test_each_fund_resolves_to_the_word_the_product_owner_supplied(ticker, expected):
    assert classification.classification_for(ticker) == expected


def test_the_table_holds_exactly_these_five_and_nothing_else():
    assert dict(classification.CLASSIFICATIONS) == EXPECTED


def test_the_surface_is_exactly_the_two_rules_and_their_vocabulary():
    """`resolve()` stays deleted; `bucket_for` is not it wearing a new name.

    The wrapper removed one commit ago answered `None` for an absence, which
    is right for a CELL and unusable for a KEY, and it had no callers. This
    one answers a bucket name, can never be `None`, and has three -- the
    builder's bars, the Analytics bars and the Brinson partition. The test
    that asserted the earlier removal is kept as this, rather than deleted,
    so the distinction is recorded where somebody would look for it.
    """
    assert not hasattr(classification, "resolve")
    assert set(classification.__all__) == {
        "CLASSIFICATIONS", "UNCLASSIFIED_SECTOR",
        "bucket_for", "classification_for", "has_vendor_sector",
    }
    # Never None, for any input, including the ones a cell renders as a gap.
    for args in (("XYZ", None), ("XYZ", ""), ("XYZ", "Unclassified"), (None, None)):
        assert classification.bucket_for(*args) == "Unclassified"
    assert set(inspect.signature(classification.bucket_for).parameters) == {
        "ticker", "sector"
    }


def test_the_bucket_rule_has_real_call_sites():
    """The defect `resolve()` was removed for: machinery nothing calls. Each
    aggregate resolves through THIS function rather than repeating the rule."""
    import pathlib

    from ramos.analytics import engine as analytics_engine
    from ramos.portfolio import view as portfolio_view

    for module in (analytics_engine, portfolio_view):
        text = pathlib.Path(module.__file__).read_text(encoding="utf-8")
        assert "classification.bucket_for(" in text, module.__name__


def test_the_table_cannot_be_rewritten_at_runtime():
    """A module-level dict exported by name is writable by anything that
    imports it, for the life of the process -- and a classification a request
    could edit is one a request could edit for every other reader of that
    worker. `enrichment/profiles.py` froze its own table on the same grounds."""
    with pytest.raises(TypeError):
        classification.CLASSIFICATIONS["AAPL"] = "Something Else"  # type: ignore[index]
    with pytest.raises((TypeError, AttributeError)):
        classification.CLASSIFICATIONS.pop("CLIP")  # type: ignore[union-attr]
    assert classification.classification_for("CLIP") == EXPECTED["CLIP"]


def test_a_ticker_is_read_case_and_whitespace_insensitively():
    """It arrives from a stored column, a URL path segment and a form field."""
    for written in ("eggq", " EGGQ ", "EggQ"):
        assert classification.classification_for(written) == "High Growth Equity"


# --------------------------------------------------- 6, global by ticker only


def test_the_lookup_takes_a_ticker_and_has_nowhere_to_put_a_model():
    """GLOBAL BY SECURITY, asserted on the SIGNATURE rather than on behaviour.

    A test that passed two model ids and compared the answers would pass on an
    implementation that read the model from a ContextVar. A function with no
    parameter for it cannot vary by one.
    """
    taken = set(inspect.signature(classification.classification_for).parameters)
    assert taken == {"ticker"}


def test_the_same_fund_reads_the_same_in_every_model():
    """The property the signature above makes unreachable, checked anyway --
    through the renderers, which DO take a model id."""
    for ticker, expected in EXPECTED.items():
        rendered = {
            funds_ui.classification_cell(
                ticker, role=None, sector="Unclassified",
                model_id=model, asset_type="etf",
            )
            for model in ("model-one", "model-one", "model-two", "model-three")
        }
        # Three models, three hrefs -- so compare the WORD, not the markup.
        assert {expected} == {_word(html) for html in rendered}


# ----------------------------------------------- 7-9, every rendering surface


_TAG = re.compile(r"<[^>]*>")
_SR_PREFIX = re.compile(r"Fund detail for [^:]+: ")


def _word(html: str) -> str:
    """The VISIBLE text of a classification cell.

    Markup out, and the visually-hidden link prefix out with it -- that span
    exists so a screen reader's links list can tell five identically-labelled
    links apart, and it is not what a sighted reader sees. Leaving it in would
    make every assertion below pass on a cell whose visible word was wrong.
    """
    return _SR_PREFIX.sub("", _TAG.sub("", html)).strip()


def _advisor_cell(
    ticker: str, sector: str | None, *, model_id: str = "m1", kind: str = "etf"
) -> str:
    fund = kind == "etf"
    row = modelsheet.Row(
        ticker=ticker, sector=sector, is_fund=fund, linkable=fund,
        asset_type=kind,
    )
    return advisor_ui._sector(row, model_id)


def _holdings_tab_cell(ticker: str, sector: str | None, kind: str = "etf") -> str:
    """The portfolio manager's Holdings tab -- the screen people open first.

    Also the screen an ADMIN and an OWNER see: role decides what a caller may
    do, never what a security is called, and there is no third renderer for
    either of them. `test_firm_roles.py` owns the permission side.

    The third argument is RC16 Part 2.6.1's structural fund set, and it has no
    default on purpose: a renderer that could forget it would silently stop
    offering the drill-down for a fund no vendor typed, which is the exact
    defect that release fixed. Empty here, because this module is about the
    WORD a cell shows and never about whether it links --
    `test_advisor_fund_drilldown.py` owns that half.
    """
    facts = SimpleNamespace(
        known=True, ticker=ticker, sector=sector, asset_type=kind
    )
    token = workspace.enter(
        workspace.Workspace(model_id="m1", name="Generic", section="holdings")
    )
    try:
        return views_ui._classification(
            facts, frozenset({ticker.upper()}), frozenset()
        )
    finally:
        workspace.leave(token)


def _analytics_cell(
    ticker: str, sector: str | None, role: str | None = None, kind: str = "etf"
) -> str:
    holding = SimpleNamespace(ticker=ticker, sector=sector, asset_type=kind)
    return analytics_ui._classification(
        holding, {ticker: role} if role else None, "m1"
    )


SURFACES = {
    "advisor model sheet": _advisor_cell,
    "portfolio manager holdings tab": _holdings_tab_cell,
    "analytics screen": _analytics_cell,
    "plain sector cell": lambda t, s, kind="etf": d.sector_cell(s, t),
}


@pytest.mark.parametrize("surface", sorted(SURFACES))
@pytest.mark.parametrize("ticker,expected", sorted(EXPECTED.items()))
def test_every_surface_shows_the_firms_own_word(surface, ticker, expected):
    assert _word(SURFACES[surface](ticker, "Unclassified")) == expected


@pytest.mark.parametrize("surface", sorted(SURFACES))
@pytest.mark.parametrize("ticker", sorted(EXPECTED))
def test_none_of_the_five_renders_unclassified_anywhere(surface, ticker):
    """THE ACCEPTANCE CRITERION, stated as the absence it is about."""
    html = SURFACES[surface](ticker, "Unclassified")
    assert "nclassified" not in html


def test_the_five_read_identically_across_every_surface_at_once():
    """Advisor against portfolio manager against analytics, side by side.

    Rendered separately and compared as a SET: four surfaces producing four
    words for one fund is the inconsistency this pass exists to remove, and it
    is invisible to any test that checks one screen at a time.
    """
    for ticker, expected in EXPECTED.items():
        words = {
            name: _word(fn(ticker, "Unclassified"))
            for name, fn in SURFACES.items()
        }
        assert set(words.values()) == {expected}, words


def test_the_stored_tenant_role_no_longer_outranks_the_firms_own_word():
    """`security_portfolio_role` is tenant-scoped and set by an operator job,
    so a workspace with an older run carried an older word. It stays the
    FALLBACK, and a security the table says nothing about still shows it."""
    assert _word(_analytics_cell("EGGQ", "Unclassified", role="High Growth")) == (
        "High Growth Equity"
    )
    assert _word(_analytics_cell("VTI", "Unclassified", role="Core Equity")) == (
        "Core Equity"
    )


def test_the_fund_page_subtitle_agrees_with_the_row_that_linked_to_it():
    """A reader who follows a row reading `High Yield Fund` must not land on a
    page calling the same fund something else."""
    subtitle = funds_ui._subtitle(
        {"ticker": "EGGY", "portfolio_role": "High Yield"}
    )
    assert "High Yield Fund" in subtitle
    assert ">High Yield<" not in subtitle


# ---------------------------------------- 10-11, the override stays narrow


def test_an_ordinary_equity_keeps_its_vendor_sector():
    ticker, sector = CONTROL_EQUITY
    for name, fn in SURFACES.items():
        assert _word(fn(ticker, sector, kind="equity")) == sector, name
    assert classification.classification_for(ticker) is None


def test_a_genuinely_unclassified_security_stays_unclassified():
    """An ORDINARY security the vendor failed to classify. Deliberately not a
    fund: a confirmed fund with no vendor sector has read `Fund` and linked
    since RC15, which is correct and is asserted separately below."""
    for name, fn in SURFACES.items():
        html = fn(CONTROL_GAP, "Unclassified", kind="equity")
        assert "unclassified" in html, name
    assert classification.classification_for(CONTROL_GAP) is None
    assert not classification.has_vendor_sector("Unclassified")
    assert not classification.has_vendor_sector(None)


#: EVERY `sector_cell` call site in the package, by the function it lives in
#: and the number of arguments it passes. One argument means no ticker, which
#: means the row is a SECTOR SUMMED OVER SEVERAL HOLDINGS; two means a single
#: security. Both halves are load-bearing and both are failures:
#: a per-security cell that stopped passing a ticker goes back to printing
#: `Unclassified` for a fund the firm has named, and an aggregate that STARTED
#: passing one would put a product label where a sector belongs -- under a
#: heading a reader aggregates, which is the corruption this whole design is
#: arranged to make unreachable.
#:
#: Anchored on the ENCLOSING FUNCTION rather than a line number, because a
#: line-numbered pin in this codebase already broke once when an unrelated
#: form was added ten lines above it, which teaches people to re-pin without
#: reading.
SECTOR_CELL_CALL_SITES = {
    # aggregates -- one argument, no ticker available and none wanted
    ("ramos.api.comparison", "_attribution_panel", 1),   # Brinson sector effects
    ("ramos.api.analytics", "_exposure", 1),             # sector exposure bars
    ("ramos.api.views", "_sector_label", 1),             # breakdown bars
    # per-security rows -- two arguments
    ("ramos.api.comparison", "_overlap_panel", 2),
    ("ramos.api.analytics", "_contribution", 2),
    ("ramos.api.views", "_classification", 2),
    ("ramos.api.views", "_preview_table", 2),
    ("ramos.api.app", "_securities_table", 2),
    ("ramos.api.app", "security_detail", 2),
    ("ramos.api.stats", "_intersection_rows", 2),
    ("ramos.api.stats", "_holdings", 2),
    ("ramos.api.discovery", "_results", 2),
    ("ramos.api.advisor", "_sector", 2),
}


def test_every_sector_cell_call_site_is_on_the_correct_side_of_the_line():
    """THE GUARD THE FIRST VERSION OF THIS TEST ONLY CLAIMED TO BE.

    It asserted `sector_cell`'s SIGNATURE and called it twice directly -- true,
    and narrower than its own docstring, because it never looked at the
    shipped call sites at all. A ticker threaded into the Brinson table would
    have passed it.
    """
    from ramos.api import app as app_ui
    from ramos.api import comparison as comparison_ui
    from ramos.api import discovery as discovery_ui
    from ramos.api import stats as stats_ui

    found = set()
    for module in (
        advisor_ui, analytics_ui, app_ui, comparison_ui, discovery_ui,
        stats_ui, views_ui,
    ):
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "sector_cell"
                ):
                    found.add((module.__name__, node.name, len(call.args)))
    assert found == SECTOR_CELL_CALL_SITES


def test_the_cell_renderer_still_cannot_invent_a_ticker():
    """SUPERSEDES `test_a_sector_aggregate_is_never_given_a_product_label`.

    That test asserted the firm's labels reach no aggregate. The product owner
    has since required the opposite and for a reason that survives scrutiny: a
    fund the firm has named must not be shown to a client as `Unclassified`
    merely because a vendor taxonomy has no sector for it, and a breakdown is
    the surface where that is most visible.

    What did NOT change is the mechanism. An aggregate still hands
    `sector_cell` a bucket NAME and no ticker, because by the time a bar is
    drawn the bucket has already been resolved -- per holding, before the sum,
    by `classification.bucket_for`. A renderer that resolved a second time
    would be a second definition of the same rule, and a renderer that could
    resolve from a bucket name could not tell a fund's label from a sector.
    """
    assert (
        set(inspect.signature(d.sector_cell).parameters) == {"sector", "ticker"}
    )
    assert inspect.signature(d.sector_cell).parameters["ticker"].default is None
    # A sector NAME that happens to equal a ticker is still a sector row.
    assert d.sector_cell("Health Care") == "Health Care"
    assert "nclassified" in d.sector_cell("Unclassified")


def test_the_other_sector_renderer_cannot_be_called_without_a_ticker():
    """`sector_word` is this module's SECOND sector primitive and was the
    ticker-blind one -- a per-security caller reaching for it would have
    printed the vendor word for a fund the firm has named, past every test
    here, because none of them would have been looking at it. The parameter
    has no default, so omitting it is a TypeError rather than a wrong cell."""
    taken = inspect.signature(d.sector_word).parameters
    assert set(taken) == {"sector", "ticker"}
    assert taken["ticker"].default is inspect.Parameter.empty
    with pytest.raises(TypeError):
        d.sector_word("Health Care")  # type: ignore[call-arg]


def test_no_product_label_enters_the_sector_taxonomy():
    """Nothing here may become a value `marketdata.sectors` would recognise --
    that is what would make it reach exposure analytics."""
    from ramos.marketdata import sectors

    known = {s.value for s in sectors.Sector}
    assert not (set(EXPECTED.values()) & known)
    for label in EXPECTED.values():
        assert sectors.normalize_sector(label) is sectors.Sector.UNCLASSIFIED
        assert not sectors.is_mapped(label)


# --------------------------------- 12, fund-composition navigation preserved


@pytest.mark.parametrize("ticker", sorted(EXPECTED))
def test_the_way_into_a_funds_composition_still_works(ticker):
    """CHANGING THE LABEL MUST NOT REMOVE THE DESTINATION. The link is what
    `classification_cell`'s role branch has always drawn, and the visually
    hidden prefix is what keeps it from being one of five identically-named
    links in a screen reader's list."""
    html = funds_ui.classification_cell(
        ticker, role=None, sector="Unclassified",
        model_id="m1", asset_type="etf",
    )
    assert f'href="/models/m1/funds/{ticker}"' in html
    assert f"Fund detail for {ticker}: " in html
    assert _word(html) == EXPECTED[ticker]
    # And through the advisor's own renderer, which is the surface the product
    # owner asked about by name.
    assert f'href="/models/m1/funds/{ticker}"' in _advisor_cell(ticker, "Unclassified")


def test_a_fund_with_no_resolvable_destination_is_plain_text_not_a_dead_link():
    html = funds_ui.classification_cell(
        "EGGS", role=None, sector="Unclassified",
        model_id=None, asset_type="etf",
    )
    assert "href" not in html
    assert _word(html) == "Moderate Growth Fund"


def test_an_unlabelled_confirmed_fund_still_reaches_its_composition():
    """The RC15 behaviour, unchanged: a fund the table says nothing about says
    `Fund` and links."""
    html = funds_ui.classification_cell(
        "SPY", role=None, sector="Unclassified", model_id="m1", asset_type="etf"
    )
    assert 'href="/models/m1/funds/SPY"' in html
    assert _word(html) == "Fund"


def test_a_classified_fund_held_inside_another_fund_reads_the_same():
    """A fund can be a CONSTITUENT of another fund, and that cell is a
    per-security classification like any other. It was the one display path
    review found unwired."""
    cell = funds_ui._constituent_sector(
        {"ticker": "CLIP", "gics_sector": None, "bics_sector": "Government"}
    )
    assert _word(cell) == "Ultra-Short Treasury ETF"
    assert "Government" not in cell


def test_an_ordinary_constituent_keeps_the_taxonomy_that_answered():
    """And the labelling below it is untouched: Bloomberg's GICS wins where it
    exists, BICS is named when it answers, and neither is an explicit gap."""
    assert funds_ui._constituent_sector(
        {"ticker": "AAPL", "gics_sector": "Information Technology",
         "bics_sector": "Technology"}
    ) == "Information Technology"
    bics = funds_ui._constituent_sector(
        {"ticker": "T 0 1/2 08/26", "gics_sector": None,
         "bics_sector": "Government"}
    )
    assert "Government" in bics and "BICS" in bics
    gap = funds_ui._constituent_sector(
        {"ticker": "ZZZQ", "gics_sector": None, "bics_sector": None}
    )
    assert "unclassified" in gap


# ------------------------------------------- the client Excel workbook / export


def test_the_workbook_column_quotes_the_same_word_as_the_screen():
    """Column E is `_SECTOR_SCHEME` -- Ramos's canonical sector, not GICS, and
    the reason recorded there is that it is what Ramos shows on every other
    screen. This keeps that sentence true."""
    import ast as _ast
    import pathlib

    from ramos.pipeline import export as export_pipeline

    source = pathlib.Path(export_pipeline.__file__).read_text(encoding="utf-8")
    assert "classification.classification_for(ticker)" in source
    _ast.parse(source)


# ------------------------------------------------- 13-14, nothing else moved


def test_the_fund_donut_palette_is_untouched():
    """RC16's corrective pass. Ten declared hues in all three scopes, and the
    neutral `Other`."""
    import pathlib

    from ramos.api import charts

    assert charts.FUND_SLOTS == 10
    assert charts._ring_tone(0, 10, False) == "var(--fund-1)"
    assert charts._ring_tone(9, 10, False) == "var(--fund-10)"
    assert "--fund-" not in charts._ring_tone(0, 10, True)
    css = pathlib.Path(charts.__file__).parent.joinpath(
        "static", "css", "tokens.css"
    ).read_text(encoding="utf-8")
    for slot in range(1, 11):
        assert css.count(f"--fund-{slot}:") == 3, slot


def test_distribution_reconciliation_is_untouched():
    """Commit 9657324's precedence, re-asserted from outside its own module."""
    from ramos.enrichment import distribution as dist
    from ramos.pipeline.export import reconciled_yield

    taken = set(inspect.signature(dist.resolve).parameters)
    assert taken == {"payments", "legacy_has_dividend", "frequency", "asset_type"}

    payer = dist.resolve(payments=4, legacy_has_dividend=False, frequency=None)
    assert payer.status is dist.DistributionStatus.PAYER
    assert reconciled_yield(0.0321, payer, 4) == pytest.approx(0.0321)

    unknown = dist.resolve(payments=0, legacy_has_dividend=None, frequency=None)
    assert unknown.status is dist.DistributionStatus.UNKNOWN
    assert reconciled_yield(None, unknown, 0) is None


# ------------------------------------------------------ ONE canonical source


def _code_only(module) -> str:
    """A module's executable source, with docstrings and comments removed.

    Borrowed from `test_etf_contract.py`, and for the same reason: prose is not
    the thing under test. A renderer is allowed to EXPLAIN that the firm names
    its funds; what it must not contain is the names.
    """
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


def test_the_mapping_is_centralised_and_not_retyped_in_any_renderer():
    """THE TEST THE PRODUCT OWNER ASKED FOR BY NAME.

    Five strings in one module. A renderer that carried its own copy would
    satisfy every test above -- each surface would show the right word -- and
    would drift the first time one of the five was renamed, which is precisely
    how the advisor and the portfolio manager came to disagree before.
    """
    from ramos.api import app as app_ui
    from ramos.api import comparison as comparison_ui
    from ramos.api import discovery as discovery_ui
    from ramos.api import stats as stats_ui
    from ramos.pipeline import export as export_pipeline

    modules = (
        advisor_ui, analytics_ui, app_ui, comparison_ui, d, discovery_ui,
        funds_ui, stats_ui, views_ui, modelsheet, export_pipeline,
    )
    for module in modules:
        source = _code_only(module)
        for ticker, label in EXPECTED.items():
            assert label not in source, f"{label!r} is retyped in {module.__name__}"
            assert ticker not in source, f"{ticker} is named in {module.__name__}"


def test_the_five_labels_live_in_exactly_one_module_in_the_package():
    """The sweep above names the renderers it knows about. This one sweeps the
    whole package, so a surface added later cannot quietly acquire a copy."""
    import pathlib

    import ramos

    root = pathlib.Path(ramos.__file__).parent
    owner = (root / "deliverables" / "classification.py").resolve()
    offenders: dict[str, list[str]] = {}
    for path in root.rglob("*.py"):
        if path.resolve() == owner:
            continue
        text = path.read_text(encoding="utf-8")
        hits = [label for label in EXPECTED.values() if label in text]
        if hits:
            offenders[str(path.relative_to(root))] = hits
    assert offenders == {}, offenders


# ============================================================ THE AGGREGATES
#
# The rule: resolve each holding's bucket BEFORE grouping. Relabelling a
# finished `Unclassified` bucket would move a genuinely unclassified
# security's weight under a fund's name, and leaving it alone shows a named
# fund as a gap. Only resolving first is correct, and the fixture below is
# what tells the three apart.


#: The product owner's own counterexample, and the one that proves the
#: implementation resolves before aggregation rather than renaming afterwards.
#: A test that grouped first and relabelled would report 15% under one name;
#: one that did nothing would report 15% under the other.
COUNTEREXAMPLE = (
    # ticker, vendor sector, weight
    ("NVDY", None, 0.12),
    ("XYZ", None, 0.03),
    ("AAPL", "Information Technology", 0.85),
)

EXPECTED_BUCKETS = {
    "NVDA Option Income ETF": 0.12,
    "Unclassified": 0.03,
    "Information Technology": 0.85,
}


def _view(rows=COUNTEREXAMPLE):
    """The smallest thing `portfolio.view.exposure_by` reads."""
    return SimpleNamespace(
        holdings=tuple(
            SimpleNamespace(
                ticker=t,
                weight=w,
                facts=SimpleNamespace(sector=sec, asset_type="etf"),
            )
            for t, sec, w in rows
        )
    )


def _engine_exposure(rows=COUNTEREXAMPLE):
    from ramos.analytics import engine as analytics_engine

    weights = {t: w for t, _, w in rows}
    return analytics_engine._exposure(_view(rows), weights)["sector"]


AGGREGATES = {
    "builder sector bars": lambda rows: _exposure_by(rows),
    "analytics sector bars": _engine_exposure,
}


def _exposure_by(rows):
    from ramos.portfolio.view import exposure_by

    return exposure_by(_view(rows), "sector")


@pytest.mark.parametrize("aggregate", sorted(AGGREGATES))
def test_the_counterexample_distinguishes_all_three(aggregate):
    """THE PRODUCT OWNER'S OWN CASE, on every aggregate that has one.

    12% named, 3% genuinely unclassified, 85% ordinary equity -- three rows,
    not two. `15%` under either name is the failure this exists to catch.
    """
    assert AGGREGATES[aggregate](COUNTEREXAMPLE) == pytest.approx(
        EXPECTED_BUCKETS
    )


@pytest.mark.parametrize("aggregate", sorted(AGGREGATES))
@pytest.mark.parametrize("ticker,expected", sorted(EXPECTED.items()))
def test_every_pm_fund_gets_its_own_bucket(aggregate, ticker, expected):
    """All five, each beside a genuine gap so the split is what is measured."""
    rows = ((ticker, None, 0.4), ("XYZ", None, 0.1), ("AAPL", "Energy", 0.5))
    buckets = AGGREGATES[aggregate](rows)
    assert buckets[expected] == pytest.approx(0.4)
    assert buckets["Unclassified"] == pytest.approx(0.1)
    assert buckets["Energy"] == pytest.approx(0.5)
    assert expected not in ("Unclassified", "Energy")


@pytest.mark.parametrize("aggregate", sorted(AGGREGATES))
@pytest.mark.parametrize("ticker,expected", sorted(EXPECTED.items()))
def test_the_firms_word_outranks_a_vendor_sector_that_does_exist(
    aggregate, ticker, expected
):
    """THE PRECEDENCE, where it is actually observable.

    Every other fixture here gives the five a NULL vendor sector, because
    that is their real state -- and that made the ordering untestable: with
    nothing on the other side, `firm or vendor` and `vendor or firm` return
    the same answer. Mutation testing is what surfaced that; inverting the
    two inside `bucket_for` passed the whole file.

    Not hypothetical, either. A vendor that does classify an option-income
    ETF would put one of these five under an equity sector, and the product
    owner's rule is explicit that the firm's own word comes first.
    """
    rows = ((ticker, "Financials", 0.4), ("AAPL", "Financials", 0.6))
    buckets = AGGREGATES[aggregate](rows)
    assert buckets[expected] == pytest.approx(0.4)
    assert buckets["Financials"] == pytest.approx(0.6)


def test_the_bucket_rule_itself_puts_the_firm_first():
    """The same ordering one layer down, on values rather than through a sum."""
    for ticker, expected in EXPECTED.items():
        assert classification.bucket_for(ticker, "Financials") == expected
        assert classification.bucket_for(ticker, None) == expected
    assert classification.bucket_for("AAPL", "Financials") == "Financials"


@pytest.mark.parametrize("aggregate", sorted(AGGREGATES))
def test_no_weight_moves_and_nothing_is_double_counted(aggregate):
    """A classification decides a KEY. It touches no arithmetic.

    Both halves matter: the total has to be preserved (nothing dropped) and
    the bucket count has to be preserved (nothing counted twice). A naive
    'add the fund to its own bucket and leave it in Unclassified too' passes
    a total check on neither.
    """
    rows = COUNTEREXAMPLE
    buckets = AGGREGATES[aggregate](rows)
    assert sum(buckets.values()) == pytest.approx(sum(w for _, _, w in rows))
    assert len(buckets) == 3
    assert all(v > 0 for v in buckets.values())


@pytest.mark.parametrize("aggregate", sorted(AGGREGATES))
def test_a_book_with_no_pm_fund_groups_exactly_as_it_always_did(aggregate):
    """The regression guard. For every OTHER portfolio in the system, the
    resolved grouping must be the vendor-keyed grouping, key for key."""
    rows = (
        ("AAPL", "Information Technology", 0.5),
        ("MSFT", "Information Technology", 0.2),
        ("XOM", "Energy", 0.2),
        ("XYZ", None, 0.1),
    )
    assert AGGREGATES[aggregate](rows) == pytest.approx(
        {"Information Technology": 0.7, "Energy": 0.2, "Unclassified": 0.1}
    )


@pytest.mark.parametrize("aggregate", sorted(AGGREGATES))
def test_a_short_still_reduces_its_bucket(aggregate):
    """Signed weights, unchanged. Taking a magnitude here would report a hedge
    as a second long position -- the rule `exposure_by` has carried since
    Phase 1, and a new grouping key must not quietly revisit it."""
    rows = (("NVDY", None, -0.10), ("AAPL", "Energy", 0.60))
    buckets = AGGREGATES[aggregate](rows)
    assert buckets["NVDA Option Income ETF"] == pytest.approx(-0.10)


def test_asset_type_is_not_given_a_product_label():
    """`asset_type` answers what an instrument IS, which no product label
    speaks to. Only the sector dimension resolves."""
    from ramos.analytics import engine as analytics_engine
    from ramos.portfolio.view import exposure_by

    by_type = exposure_by(_view(), "asset_type")
    assert set(by_type) == {"etf"}
    engine_types = analytics_engine._exposure(
        _view(), {t: w for t, _, w in COUNTEREXAMPLE}
    )["asset_type"]
    assert set(engine_types) == {"etf"}


# ------------------------------------------------------- Brinson attribution


def _subject(*rows):
    return SimpleNamespace(
        result=SimpleNamespace(
            holdings=tuple(
                SimpleNamespace(ticker=t, sector=sec, target_weight=w)
                for t, sec, w in rows
            )
        )
    )


def test_brinson_partitions_a_named_fund_away_from_the_genuine_gap():
    """The map `brinson_fachler` partitions by, resolved at the ONE place it
    can be: a finished `SectorEffect` cannot be split afterwards."""
    from ramos.comparison.engine import _sector_map

    mapping = _sector_map([_subject(*COUNTEREXAMPLE)])
    assert mapping["NVDY"] == "NVDA Option Income ETF"
    assert mapping["AAPL"] == "Information Technology"
    # Absent, NOT the sentinel: `attribution.py` supplies its own UNCLASSIFIED,
    # and writing it here would be a second spelling of that decision in the
    # module that does not own it.
    assert "XYZ" not in mapping


def test_brinson_keeps_one_key_per_ticker_across_both_sides():
    """The invariant `_sector_map` exists for. A ticker held by a portfolio
    and by a benchmark must land in the same bucket on both, or the allocation
    effect measures a disagreement about taxonomy rather than about weight."""
    from ramos.comparison.engine import _sector_map

    portfolio = _subject(("NVDY", None, 0.2), ("AAPL", "Information Technology", 0.8))
    benchmark = _subject(("NVDY", "Financials", 0.01), ("AAPL", "Information Technology", 0.99))
    mapping = _sector_map([portfolio, benchmark])
    assert mapping["NVDY"] == "NVDA Option Income ETF"
    assert len([k for k in mapping if k == "NVDY"]) == 1


def test_the_brinson_identity_survives_the_refined_partition():
    """THE FINANCIAL CLAIM, measured rather than argued.

    Brinson-Fachler reconciles for ANY partition whose bucket weights total
    one on each side. Splitting `Unclassified` into a named fund and a real
    gap is a refinement of the partition, so `sum(effects) == R_p - R_b` must
    hold exactly as it did before -- and every weight and every return must be
    untouched.
    """
    from ramos.comparison import attribution as attr

    days = [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)]
    returns = {
        "NVDY": [0.01, -0.02, 0.03],
        "XYZ": [0.00, 0.01, -0.01],
        "AAPL": [0.02, 0.01, 0.00],
    }
    weights = {"NVDY": 0.12, "XYZ": 0.03, "AAPL": 0.85}
    bench_weights = {"AAPL": 1.0}

    def series(w):
        return _series(days, returns, w)

    vendor = {"AAPL": "Information Technology"}
    resolved = {"AAPL": "Information Technology", "NVDY": "NVDA Option Income ETF"}

    out = {}
    for name, mapping in (("vendor", vendor), ("resolved", resolved)):
        result = attr.brinson_fachler(series(weights), series(bench_weights), mapping)
        out[name] = result
        active = result.active_return
        total = sum(e.total for e in result.effects) + result.unattributed
        assert total == pytest.approx(active, abs=1e-12), name

    # The partition refined; the active return it decomposes did not move.
    assert out["vendor"].active_return == pytest.approx(
        out["resolved"].active_return, abs=1e-15
    )
    names = {e.sector for e in out["resolved"].effects}
    assert "NVDA Option Income ETF" in names
    assert "NVDA Option Income ETF" not in {e.sector for e in out["vendor"].effects}


def _series(days, returns, weights):
    """A `PortfolioSeries` carrying exactly what `sector_panel` reads.

    Weights are held constant across the window, so every per-day figure is
    the same arithmetic on both sides and the only thing the two runs below
    differ by is the PARTITION.
    """
    from ramos.analytics.types import PortfolioSeries

    tickers = tuple(weights)
    n = len(days)
    port = tuple(
        sum(weights[t] * returns[t][i] for t in tickers) for i in range(n)
    )
    return PortfolioSeries(
        days=tuple(days),
        returns=port,
        tickers=tickers,
        weights={t: tuple(weights[t] for _ in range(n)) for t in tickers},
        contributions={
            t: tuple(weights[t] * returns[t][i] for i in range(n)) for t in tickers
        },
        asset_returns={t: tuple(returns[t][:n]) for t in tickers},
        cash_weights=tuple(0.0 for _ in range(n)),
        target_weights=dict(weights),
    )


def test_the_partition_change_is_observable_end_to_end_against_an_index_benchmark():
    """THE CASE THE FIRST VERSION OF THIS FILE NEVER REACHED.

    `test_the_brinson_identity_survives_the_refined_partition` asserts the
    reconciliation, which holds for ANY partition -- so it would have passed on
    a wrong one, and it built its mapping by hand. Review said so and was
    right. This goes through `_sector_map` itself, against a benchmark held as
    ONE ETF line, which is what a benchmark actually is: `as_draft()` builds a
    portfolio of one holding, a fund has no issuer sector, so the WHOLE
    benchmark sits in `Unclassified`.

    That is the case where the numbers move, and it is asserted in both
    directions: the totals are preserved exactly, and the allocation/selection
    split is required to DIFFER -- because a test that permitted them to be
    equal would pass on an implementation that changed nothing.
    """
    from ramos.comparison import attribution as attr
    from ramos.comparison.engine import _sector_map

    days = [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)]
    rets = {
        "NVDY": [0.01, -0.02, 0.03],
        "AAPL": [0.02, 0.01, 0.00],
        "SPY": [0.015, 0.005, 0.01],
    }
    book = _series(days, rets, {"NVDY": 0.12, "AAPL": 0.88})
    bench = _series(days, rets, {"SPY": 1.0})

    # What `_sector_map` builds from the real holdings, resolved.
    resolved = _sector_map([
        _subject(("NVDY", None, 0.12), ("AAPL", "Information Technology", 0.88)),
        _subject(("SPY", None, 1.0)),
    ])
    assert resolved == {"NVDY": "NVDA Option Income ETF",
                        "AAPL": "Information Technology"}
    # The benchmark's own line is absent, so it lands in `Unclassified` -- the
    # pre-existing degeneracy this change reduces rather than creates.
    assert "SPY" not in resolved

    vendor = {"AAPL": "Information Technology"}
    before = attr.brinson_fachler(book, bench, vendor)
    after = attr.brinson_fachler(book, bench, resolved)

    def effect(result, name):
        return next((e for e in result.effects if e.sector == name), None)

    # 1. Every total is preserved, exactly.
    assert after.active_return == pytest.approx(before.active_return, abs=1e-15)
    for result in (before, after):
        assert sum(e.total for e in result.effects) + result.unattributed == (
            pytest.approx(result.active_return, abs=1e-12)
        )

    # 2. The fund's own contribution is the same number under a different name.
    commingled = effect(before, "Unclassified")
    named = effect(after, "NVDA Option Income ETF")
    assert named is not None
    assert named.total == pytest.approx(commingled.total, abs=1e-12)
    assert named.subject_weight == pytest.approx(0.12)

    # 3. And the SPLIT genuinely moves: selection/interaction against the
    #    benchmark's own return become off-benchmark allocation.
    assert commingled.selection != pytest.approx(0.0, abs=1e-9)
    assert named.selection == pytest.approx(0.0, abs=1e-12)
    assert named.interaction == pytest.approx(0.0, abs=1e-12)
    assert named.allocation == pytest.approx(commingled.total, abs=1e-12)

    # 4. The benchmark keeps its own bucket; nothing was taken from it.
    still = effect(after, "Unclassified")
    assert still is not None
    assert still.benchmark_weight == pytest.approx(1.0)
    assert still.subject_weight == pytest.approx(0.0)

    # 5. An untouched bucket is untouched.
    assert effect(after, "Information Technology").total == pytest.approx(
        effect(before, "Information Technology").total, abs=1e-15
    )


def test_the_classification_module_stays_importable_from_a_pure_engine():
    """THE FRAGILITY REVIEW NAMED, pinned rather than left to a comment.

    Three engine packages import `deliverables.classification`, which is a
    first: no engine imported `deliverables` before. It is safe only because
    that package's `__init__` reaches `deliverables.types` and nothing else,
    and this module reaches `marketdata.sectors` and nothing else. The day
    `deliverables/__init__.py` or `types.py` imports an engine, that becomes a
    cycle -- and the failure would be an ImportError at startup, which is loud,
    but it would arrive as a mystery. This says what it is.
    """
    import ast
    import pathlib

    import ramos

    root = pathlib.Path(ramos.__file__).parent
    engines = ("analytics", "portfolio", "comparison", "risk", "alignment",
               "scenarios", "cockpit", "marketdata", "optimize")
    for name in ("deliverables/__init__.py", "deliverables/types.py",
                 "deliverables/classification.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        reached = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                reached.add(node.module)
            elif isinstance(node, ast.Import):
                reached.update(a.name for a in node.names)
        for module in reached:
            parts = module.split(".")
            if len(parts) >= 2 and parts[0] == "ramos" and parts[1] in engines:
                # `classification` is allowed exactly one: the taxonomy it
                # derives the `Unclassified` sentinel from.
                assert name.endswith("classification.py") and module == (
                    "ramos.marketdata.sectors"
                ), f"{name} imports {module}, which closes a cycle on an engine"


def test_a_stored_snapshot_is_quoted_as_taken_and_never_relabelled_on_read():
    """THE ONE PLACE A PM FUND CAN STILL READ `Unclassified`, and the decision.

    `exposure` is persisted into `AnalysisSnapshot`, so a report built BEFORE
    this change carries the buckets that were true then and reprints them
    unchanged today. Review raised it; it is accepted rather than repaired,
    and this test is what stops somebody repairing it later without reading
    why.

    A read-time relabel is not a smaller fix, it is a WRONG one. The stored
    bucket is a single `Unclassified` number that may hold a named fund AND a
    genuine gap, and renaming it files the gap under the fund's name --
    precisely the failure the whole resolve-before-group design exists to
    avoid, reintroduced at the one layer that can no longer tell them apart.
    Phase 7's guarantee is that a figure quoted in March still reads the same
    in September; rewriting it to today's taxonomy would break that to fix a
    label.

    So: new snapshots carry resolved buckets, old ones carry what was true
    when they were taken, and the renderer is a quotation either way.
    """
    import inspect

    from ramos.deliverables import report as report_mod

    source = inspect.getsource(report_mod)
    assert "classification" not in source, (
        "the report renderer must quote the stored bucket, not re-resolve it"
    )

    # And it is a quotation: a stored payload round-trips its own keys.
    blocks = report_mod._analytics_blocks(
        {"exposure": {"sector": {"Unclassified": 0.15, "Energy": 0.85}}}
    ) if hasattr(report_mod, "_analytics_blocks") else None
    if blocks is not None:
        table = next(b for b in blocks if getattr(b, "heading", "") == "By sector")
        assert {row[0] for row in table.cells} == {"Unclassified", "Energy"}

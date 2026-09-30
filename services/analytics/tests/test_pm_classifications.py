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


def test_no_unused_resolver_survives_beside_the_lookup():
    """A `resolve()` wrapper was written, found DEAD by two reviewers and
    removed. Its three would-be callers do not share a second step -- one has
    to know whether the override fired, one falls through to a stored tenant
    role this module cannot see, and one must keep passing the literal
    `Unclassified` into the workbook. A fourth definition none of them could
    use is worse than the duplication it was added to correct, which is the
    standard `master_readable` was removed under."""
    assert not hasattr(classification, "resolve")
    assert set(classification.__all__) == {
        "CLASSIFICATIONS", "UNCLASSIFIED_SECTOR",
        "classification_for", "has_vendor_sector",
    }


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
    """
    facts = SimpleNamespace(
        known=True, ticker=ticker, sector=sector, asset_type=kind
    )
    token = workspace.enter(
        workspace.Workspace(model_id="m1", name="Generic", section="holdings")
    )
    try:
        return views_ui._classification(facts, frozenset({ticker.upper()}))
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


def test_a_sector_aggregate_is_never_given_a_product_label():
    """`High Growth Equity` is not an industry, and a column that sometimes
    holds one and sometimes the other is how a marketing decision comes to be
    aggregated as a sector. `sector_cell` cannot invent a ticker."""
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

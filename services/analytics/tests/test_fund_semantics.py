"""A fund-detail destination is a fact about the SECURITY. No DB, no network.

THE PRODUCTION DEFECT THIS EXISTS FOR. NVDY is `asset_type = 'etf'`,
`issue_type = 'ETF'`, carries a valid Bloomberg composition snapshot, and
`fund_detail()` served it. The Analytics holdings table still rendered it as
flat, unclickable `Unclassified` text, so nobody could reach the fund-detail
page from the one table that names the fund.

The cause was a conflation. `classification_cell` gated the link on `role` --
the firm's own optional product label -- so a confirmed ETF nobody had
labelled fell through to its vendor sector. And a fund's vendor sector is
`Unclassified` almost by definition: that taxonomy classifies issuers and a
fund has no issuer to classify. So the gate excluded exactly the securities it
should have admitted.

Three things are separated here, and the tests are organised by that split:

- `asset_type` decides whether a DESTINATION exists;
- `portfolio_role` is the firm's optional LABEL;
- `sector` is vendor classification, and the FALLBACK display.
"""

from __future__ import annotations

import ast
import inspect
import re

import pytest

from ramos.analytics.engine import AnalyticsResult, HoldingAnalytics
from ramos.analytics.types import AnalysisStatus, AnalyticsConventions
from ramos.api import analytics as analytics_screen
from ramos.api import views as views_screen
from ramos.api import design as d
from ramos.api.funds import classification_cell, href
from ramos.enrichment import etf

MODEL = "11111111-2222-3333-4444-555555555555"


def _cell(**kw) -> str:
    base = dict(
        ticker="ZZFUND", role=None, sector="Unclassified",
        model_id=MODEL, asset_type="etf",
    )
    base.update(kw)
    ticker = base.pop("ticker")
    return classification_cell(ticker, **base)


def _links_to(markup: str, ticker: str, model_id: str = MODEL) -> bool:
    return f'href="{href(model_id, ticker)}"' in markup


def _same_shape(a: str, b: str) -> bool:
    """Two renderings of the same cell, ignoring `absent()`'s per-call id.

    `absent` mints `absent-1`, `absent-2`, ... so that `aria-describedby` can
    point at a unique node. Two correct renderings are therefore never string
    -equal, and asserting equality would be asserting the counter.
    """
    strip = lambda t: re.sub(r"absent-\d+", "absent-N", t)  # noqa: E731
    return strip(a) == strip(b)


# ===================================================== the semantic distinction


def test_confirmed_is_strictly_narrower_than_candidate():
    """`'other'` is the whole difference, and it is deliberate.

    A candidate is a security whose composition is worth ASKING Bloomberg
    about, and `'other'` qualifies precisely because nothing has typed it. A
    confirmed fund is one something authoritative HAS typed. Treating the first
    as the second asserts what the classification declines to say.
    """
    for kind in ("etf", "fund"):
        assert etf.is_fund_candidate(kind)
        assert etf.is_confirmed_fund(kind)

    assert etf.is_fund_candidate("other")
    assert not etf.is_confirmed_fund("other")

    for kind in ("equity", "bond", "", None, "   "):
        assert not etf.is_fund_candidate(kind)
        assert not etf.is_confirmed_fund(kind)


def test_the_two_sets_cannot_drift_apart():
    """Derived by union, not written out twice.

    Two hand-maintained lists of one vocabulary is how `esv_field` came to
    disagree with `se_field` about four column names, every one of them
    silently rejected at write time.
    """
    assert etf.FUND_CANDIDATE_TYPES == etf.CONFIRMED_FUND_TYPES | {
        etf.UNTYPED_ASSET_TYPE
    }
    assert etf.UNTYPED_ASSET_TYPE not in etf.CONFIRMED_FUND_TYPES


@pytest.mark.parametrize("spelling", ["ETF", " etf ", "Etf", "FUND", "Fund "])
def test_the_predicate_is_indifferent_to_case_and_space(spelling):
    assert etf.is_confirmed_fund(spelling)


def test_the_untyped_word_has_one_spelling_across_the_two_modules():
    """`pipeline.onboard` writes it at ingest; `enrichment.etf` reads it here.

    Not imported across that edge -- `enrichment` must not depend on
    `pipeline` -- so the literal is shared and this is what stops it drifting.
    """
    from ramos.pipeline import onboard

    assert onboard.UNKNOWN_ASSET_TYPE == etf.UNTYPED_ASSET_TYPE


def test_the_pipeline_asks_the_helper_rather_than_spelling_it_out():
    """`pipeline/funds.py` carried `is_fund_candidate(x) and x != "other"`.

    That was the correct rule in the wrong place: one consumer knowing the
    distinction is one consumer's worth of it, and the presentation layer went
    without. Asserted on the executable source so a comment cannot satisfy it.
    """
    from ramos.pipeline import funds as pipeline_funds

    source = ast.unparse(ast.parse(inspect.getsource(pipeline_funds)))
    assert "is_confirmed_fund" in source
    assert "!= 'other'" not in source and '!= "other"' not in source


# ============================================ the cell: destination vs label


def test_a_confirmed_etf_with_no_role_still_links_into_the_fund():
    """THE REGRESSION. NVDY's exact production shape.

    `asset_type='etf'`, no product label, `Unclassified` sector, a real model.
    Before this it rendered as plain text and the fund-detail page it already
    served was unreachable from the table.
    """
    cell = _cell(ticker="ZZFUND", role=None, sector="Unclassified", asset_type="etf")
    assert _links_to(cell, "ZZFUND"), cell
    # SUPERSEDED: this used to require the visible word to stay
    # `unclassified`. A fund has no issuer, so that word was accurate about
    # `sector_canonical` and useless as a destination -- the reader saw a dead
    # word where Ramos holds the whole Bloomberg composition. The cell now
    # says what the security IS.
    assert ">Fund</a>" in cell, cell
    assert "unclassified" not in cell.lower()


def test_a_confirmed_fund_with_no_role_links_too():
    cell = _cell(ticker="ZZOEIC", asset_type="fund")
    assert _links_to(cell, "ZZOEIC"), cell


def test_a_role_still_wins_and_is_not_merged_with_the_sector():
    """Existing behaviour, preserved. A product label REPLACES the sector.

    'High Growth' is not a sector, and a column holding either under one
    heading is how a marketing decision comes to be aggregated as an industry.
    """
    cell = _cell(role="High Growth", sector="Unclassified")
    assert _links_to(cell, "ZZFUND")
    assert "High Growth" in cell
    assert "unclassified" not in cell.lower()
    assert 'class="tag role"' in cell


def test_a_confirmed_fund_that_does_have_a_sector_shows_it_and_links():
    cell = _cell(ticker="ZZSECT", sector="Financials", asset_type="etf")
    assert _links_to(cell, "ZZSECT")
    assert "Financials" in cell


def test_an_ordinary_equity_gets_its_sector_and_no_destination():
    cell = _cell(ticker="ZZEQ", sector="Technology", asset_type="equity")
    assert not _links_to(cell, "ZZEQ"), cell
    assert _same_shape(cell, d.sector_cell("Technology"))


def test_an_unclassified_equity_is_still_a_marked_gap_and_not_a_link():
    """The one that would break if the fix keyed on the SECTOR instead.

    An equity the vendor failed to classify looks identical to a fund in this
    column. Only `asset_type` tells them apart, which is why that is what the
    cell now reads.
    """
    cell = _cell(ticker="ZZEQ", sector="Unclassified", asset_type="equity")
    assert not _links_to(cell, "ZZEQ"), cell
    assert _same_shape(cell, d.sector_cell("Unclassified"))


def test_an_untyped_security_does_not_become_a_confirmed_fund_link():
    """`is_fund_candidate('other')` is True and must not be enough.

    `'other'` is the state the silent-equity-default repair leaves a security
    in. Offering a fund-detail link on it would turn "nothing has typed this"
    into "this is a fund", which is the assertion the classification refuses.
    """
    cell = _cell(ticker="ZZOTHER", asset_type="other")
    assert not _links_to(cell, "ZZOTHER"), cell
    assert _same_shape(cell, d.sector_cell("Unclassified"))


def test_no_model_means_no_destination_rather_than_a_broken_one():
    """The route is `/models/{id}/funds/{ticker}` and the model is what
    authorizes it. With no model there is nothing to link to, and a href
    nobody can follow is worse than plain text."""
    cell = _cell(model_id=None, asset_type="etf")
    assert "href" not in cell, cell
    assert _same_shape(cell, d.sector_cell("Unclassified"))


def test_no_model_with_a_role_still_shows_the_role_unlinked():
    cell = _cell(role="High Growth", model_id=None)
    assert "href" not in cell
    assert "High Growth" in cell


def test_an_absent_asset_type_is_not_a_fund():
    cell = _cell(ticker="ZZNONE", asset_type=None)
    assert not _links_to(cell, "ZZNONE"), cell


# ============================================================== accessibility


def test_the_fund_link_is_an_ordinary_anchor_with_a_real_href():
    """Keyboard reachable because it is a link, not a scripted span.

    Every control on this application works with scripting off; a `<div>` with
    a click handler would be neither focusable nor followable.
    """
    cell = _cell(ticker="ZZFUND")
    assert cell.startswith("<a href=")
    assert "onclick" not in cell and "role=" not in cell


def test_the_link_is_named_by_its_destination_and_not_by_the_word_unclassified():
    """Otherwise every fund in the table is a link called "unclassified".

    A screen-reader user tabbing the holdings column would hear the same word
    for every row and learn nothing about where any of them go. The visible
    text is unchanged; a visually-hidden prefix carries the name.
    """
    cell = _cell(ticker="ZZFUND")
    assert '<span class="u-sr">Fund detail for ZZFUND: </span>' in cell
    # Accessible name = hidden prefix + visible word, in document order. The
    # visible word is now `Fund` rather than `unclassified`; the prefix is
    # what stops every fund in the column sharing one accessible name, and
    # that is unchanged.
    text = re.sub(r"<[^>]+>", "", cell)
    assert text == "Fund detail for ZZFUND: Fund"


def test_the_gap_explanation_does_not_leak_into_the_links_name():
    """`sector_cell` wraps an absent sector in `absent()`, whose hidden
    sentence would otherwise be read as part of the link's own name -- making
    it "unclassified: No canonical sector for this security...".

    `sector_word` is the same word without the gap machinery, which is why the
    link uses it and the non-link path still uses `sector_cell`.
    """
    cell = _cell(ticker="ZZFUND")
    assert "No canonical sector" not in cell
    assert "aria-describedby" not in cell
    # The non-link path is untouched and still explains itself.
    assert "No canonical sector" in d.sector_cell("Unclassified")


def test_the_visible_word_is_still_the_truth():
    """A destination was added. No classification was changed.

    `sector_word` now REQUIRES a ticker, with no default. It is the sector
    primitive for a word inside a link, and it was the one that did not
    consult the firm's own classification -- so a future per-security caller
    reaching for it would have printed the vendor word for a fund the firm has
    named. A parameter that cannot be omitted is what stops that; the subject
    here is a ticker `deliverables/classification.py` says nothing about, so
    every assertion below means exactly what it meant before.
    """
    assert d.sector_word("Unclassified", "ZZFUND") == "unclassified"
    assert d.sector_word(None, "ZZFUND") == "unclassified"
    assert d.sector_word("Financials", "ZZFUND") == "Financials"
    assert d.has_sector("Financials") and not d.has_sector("Unclassified")


def test_a_hostile_ticker_cannot_break_out_of_the_href_or_the_label():
    cell = _cell(ticker='a"><script>alert(1)</script>', asset_type="etf")
    # The ticker is upper-cased before escaping, so match case-insensitively.
    assert "<script>" not in cell.lower()
    assert "&lt;script&gt;" in cell.lower()
    assert "&quot;" in cell, "an unescaped quote would break out of the href"


# ================================= the screen actually passes `asset_type`


def _result(*holdings: HoldingAnalytics) -> AnalyticsResult:
    return AnalyticsResult(
        status=AnalysisStatus.OK,
        message="",
        conventions=AnalyticsConventions(),
        holdings=tuple(holdings),
    )


def _holding(ticker: str, asset_type: str | None, sector: str) -> HoldingAnalytics:
    return HoldingAnalytics(
        ticker=ticker, name=f"{ticker} NAME", sector=sector,
        asset_type=asset_type, target_weight=0.5,
    )


def test_the_holdings_table_propagates_asset_type_into_the_cell():
    """The other half of the defect: `_holdings` HAD `h.asset_type` and did
    not pass it. Everything above would have been correct and unreachable."""
    table = analytics_screen._holdings(
        _result(
            _holding("ZZFUND", "etf", "Unclassified"),
            _holding("ZZEQ", "equity", "Technology"),
            _holding("ZZOTHER", "other", "Unclassified"),
        ),
        roles={},
        model_id=MODEL,
    )
    assert _links_to(table, "ZZFUND"), table
    assert not _links_to(table, "ZZEQ")
    assert not _links_to(table, "ZZOTHER")


def test_the_table_links_the_fund_even_with_no_roles_at_all():
    """`roles` is empty for a workspace that has labelled nothing, which is
    the common case and was the case on the reported model."""
    table = analytics_screen._holdings(
        _result(_holding("ZZFUND", "etf", "Unclassified")),
        roles=None,
        model_id=MODEL,
    )
    assert _links_to(table, "ZZFUND"), table


def test_a_table_rendered_without_a_model_has_no_fund_links():
    table = analytics_screen._holdings(
        _result(_holding("ZZFUND", "etf", "Unclassified")), roles={}, model_id=""
    )
    assert "/funds/" not in table, table


def test_both_render_paths_go_through_the_one_holdings_function():
    """The blocked-analysis path and the ordinary one.

    A screen that built its table twice would fix one and not the other, and
    the blocked path is exactly where a reader most wants to open the fund
    that blocked it. Asserted on the executable source, docstrings stripped.
    """
    tree = ast.parse(inspect.getsource(analytics_screen))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
    source = ast.unparse(tree)
    # `_holdings(result, roles=roles` is the CALL; the definition reads
    # `_holdings(result: AnalyticsResult` and must not be counted as one.
    calls = source.count("_holdings(result, roles=roles")
    assert calls == 2, f"expected two render paths, found {calls}"
    # And exactly one place builds a classification cell.
    assert source.count("classification_cell(") == 1


def test_the_role_link_is_named_by_its_destination_too():
    """Consistency, from the a11y review.

    The role link's accessible name used to be the bare label, so every
    "High Growth" holding was a link called "High Growth" -- indistinguishable
    in a screen reader's links list, where the table row that rescues it in
    browse order is not available. It now carries the same hidden prefix the
    unlabelled branch uses.

    The VISIBLE text is unchanged, so the role still replaces the sector and
    the two are still never merged.
    """
    cell = _cell(ticker="ZZFUND", role="High Growth")
    assert '<span class="u-sr">Fund detail for ZZFUND: </span>' in cell
    text = re.sub(r"<[^>]+>", "", cell)
    assert text == "Fund detail for ZZFUND: High Growth"
    # Visible text -- what a sighted reader sees -- is still just the label.
    visible = re.sub(r'<span class="u-sr">.*?</span>', "", cell)
    assert re.sub(r"<[^>]+>", "", visible) == "High Growth"
    assert 'class="tag role"' in cell


def test_a_non_string_asset_type_does_not_take_out_the_table():
    """`(x or "").strip()` raises `AttributeError` on a bool.

    Unreachable from the ingest, which writes one of four words. It matters
    because this predicate is now read while rendering a holdings table, where
    a type error costs the whole screen rather than one cell.
    """
    for odd in (True, False, 0, 1, 3.5, object()):
        assert etf.is_confirmed_fund(odd) is False
        assert etf.is_fund_candidate(odd) is False
    # And the cell renders as it does for any non-fund, rather than raising.
    assert _same_shape(_cell(asset_type=True), d.sector_cell("Unclassified"))


# ============================ the two the silent-failure review found


def test_a_ticker_is_encoded_as_the_single_path_segment_it_is():
    """`esc()` is HTML escaping and does not make a URL safe.

    A `/` splits the segment and the single-segment route stops matching; a
    `?` truncates it into a query string; a `#` never reaches the server at
    all, so the browser goes to `/models/{id}/funds/<prefix>` -- a different
    fund, or none, reached silently. Pre-existing on the role link; this
    change is what made it reachable for every confirmed fund automatically.
    """
    assert href("M", "NVDY") == "/models/M/funds/NVDY"
    for hostile in ("B 0 09/24/26", "a#b", "a?b", "a/b"):
        out = href("M", hostile)
        # Exactly one segment after `/funds/`, whatever the ticker contained.
        parts = out.split("/")
        assert parts[:4] == ["", "models", "M", "funds"], out
        assert len(parts) == 5, out
        assert "#" not in out and "?" not in out
        # And it decodes back to the ticker the route will be given.
        from urllib.parse import unquote

        assert unquote(parts[4]) == hostile.upper()


def test_a_historical_version_offers_no_fund_link():
    """THE STALE-VERSION 404, from the silent-failure review.

    This screen renders any saved version, but `pipeline.funds._holds`
    authorizes the drill-down against the CURRENT version only. A holding
    version 3 had and version 4 dropped would render as an ordinary link and
    answer a bare JSON 404 -- no rail, no heading, and deliberately identical
    to "not yours".

    `_holdings` takes the model id to link with, so the gate is the caller
    passing `""` when the table is not showing the current version. Asserted
    here at the seam `_holdings` actually exposes.
    """
    holdings = _result(_holding("ZZFUND", "etf", "Unclassified"))
    current = analytics_screen._holdings(holdings, roles={}, model_id=MODEL)
    historical = analytics_screen._holdings(holdings, roles={}, model_id="")
    assert _links_to(current, "ZZFUND")
    assert "/funds/" not in historical, historical


def test_the_render_path_computes_that_gate_from_the_current_version():
    """And the gate is computed, not assumed.

    Asserted on the executable source: `_render` must compare the version it
    is displaying against the portfolio's current one and pass the result to
    BOTH `_holdings` calls, rather than passing `chosen` unconditionally.
    """
    source = ast.unparse(ast.parse(inspect.getsource(analytics_screen)))
    assert "version_no" in source and "linkable" in source

    # THE CONTRACT, NOT ONE SPELLING OF IT.
    #
    # This read `source.count("_holdings(result, roles=roles, model_id=linkable)")
    # == 2` and broke the moment RC16 Part 2.6.1 gave the call a `fund_identities`
    # keyword -- while the rule it exists to protect was untouched. A literal pin
    # over source cannot tell "the gate stopped being computed" from "the call
    # gained an argument", and only the first is a defect.
    #
    # Parsed now: an added argument is tolerated, a changed GATE is not.
    calls = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(analytics_screen)))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_holdings"
    ]
    assert len(calls) == 2, f"expected two _holdings calls, found {len(calls)}"
    for call in calls:
        gate = next(
            (kw.value for kw in call.keywords if kw.arg == "model_id"), None
        )
        assert gate is not None, "a _holdings call passes no model_id at all"
        assert isinstance(gate, ast.Name), ast.unparse(call)
        assert gate.id == "linkable", (
            f"_holdings is passed model_id={gate.id}, not the computed gate. "
            "Passing `chosen` would render a fund link on a historical "
            "version, whose drill-down answers 404."
        )


# ========== RC16 2.6.1 correction: evidence is not identity
#
# Part 2.6.1 made drill-down eligibility structural -- vendor-confirmed fund OR
# a stored composition -- and that rule is right. What it did not do is bound
# the second half, and the pre-implementation review found where that bites.
#
# `_fund_candidates` asks Bloomberg for holdings on every `'other'` security,
# precisely because nothing has typed it. If Bloomberg answers with holdings,
# a summary row is written. If Bloomberg also says the security is a SHARE,
# `apply_classification` moves it to `'equity'` -- and the summary row stays,
# because nothing in this system ever deletes one. The module's own comment
# calls that convergence by design.
#
# So the designed lifecycle leaves a security the vendor has AFFIRMATIVELY
# typed as not-a-fund, carrying stored composition, which 2.6.1 reads as a
# fund: a drill-down, and the word "Fund" where it has no vendor sector.
# Evidence overruling an explicit answer is the one direction this must not
# fail in.


def test_an_affirmative_vendor_type_outranks_stored_composition():
    """A SHARE IS NOT A FUND BECAUSE A SNAPSHOT SURVIVED.

    `asset_type='equity'` is the vendor having answered. Stored composition is
    evidence about a question it was asked before that answer existed.
    """
    assert not etf.is_fund_candidate("equity")

    # THE EXECUTABLE SOURCE, with docstrings stripped. The first version of
    # this assertion searched the raw source for "asset_type" and passed on
    # the DOCSTRING, which already discusses it at length -- a guard that was
    # green before the defect it names was fixed.
    from ramos.db import funds as funds_store

    tree = ast.parse(inspect.getsource(funds_store.tickers_with_composition))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            node.value = ast.Constant(value="")
    executable = ast.unparse(tree)
    assert "asset_type" in executable, (
        "stored composition is accepted for any security, so a share the "
        "vendor affirmatively typed keeps the fund drill-down its old "
        "snapshot bought it"
    )
    # A DRIFT PIN, NOT THE PROOF. This only asks whether the predicate
    # mentions the column; `asset_type IS NOT NULL` would satisfy it. The
    # behaviour is pinned against the database in
    # `test_composition_evidence.py`, which seeds an equity carrying a
    # leftover snapshot and requires it to be excluded.


def test_composition_alone_does_not_render_the_word_fund():
    """CONCEPT 2 IS NOT CONCEPT 3.

    Being able to open a composition is a fact about what Ramos HOLDS. Being
    a fund is a fact about what the security IS. The cell may offer the first
    without asserting the second -- so an untyped security with a stored
    composition links, and the word it links under names the destination
    rather than a taxonomy.
    """
    cell = classification_cell(
        "ZZUNTYPED",
        role=None,
        sector="Unclassified",
        model_id=MODEL,
        asset_type="other",
        is_fund=True,
    )
    assert "<a " in cell, "composition evidence must still open the drill-down"
    assert ">Fund<" not in cell, (
        "the word 'Fund' asserts vendor-confirmed identity that a stored "
        "composition does not establish"
    )


def test_a_vendor_confirmed_fund_still_says_fund():
    """And the correction must not cost the case that IS entitled to it."""
    cell = classification_cell(
        "ZZETF",
        role=None,
        sector="Unclassified",
        model_id=MODEL,
        asset_type="etf",
        is_fund=False,
    )
    assert "<a " in cell
    assert ">Fund<" in cell


def test_an_empty_snapshot_is_not_composition_evidence():
    """A summary row with no constituents is a record that a query ran, not a
    composition. Offering a drill-down on it promises something to open."""
    from ramos.db import funds as funds_store

    source = inspect.getsource(funds_store.tickers_with_composition)
    assert "disclosed_count" in source
    # Same shape, same caveat: `>= 0` would satisfy this. The behavioural
    # proof is `test_composition_evidence.py`, which seeds a zero-constituent
    # snapshot and requires it not to count as evidence.


def test_every_render_in_the_chain_threads_the_structural_fund_set():
    """THE HOLE A REQUIRED LEAF ARGUMENT LEAVES OPEN.

    `views._classification` takes `fund_identities` with no default, so a
    renderer that forgets it is a `TypeError`. That protects ONE leaf. Every
    function above it in the chain -- `_holdings_editor`, `analytics._holdings`,
    `analytics._render` -- defaults it to an empty set, which is the right
    default for a caller that genuinely has none and a silent "every fund no
    vendor typed loses its link" for a caller that forgot.

    So the threading is asserted structurally instead: each of those calls must
    pass `fund_identities`. Found by the pre-implementation review of the 2.6.1
    correction, after a signature change broke seven tests and nothing caught
    the class of defect underneath it.
    """
    for module, callee in (
        (views_screen, "_holdings_editor"),
        (analytics_screen, "_holdings"),
        (analytics_screen, "_render"),
    ):
        tree = ast.parse(inspect.getsource(module))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == callee
        ]
        assert calls, f"no call to {callee} found in {module.__name__}"
        for call in calls:
            passed = {kw.arg for kw in call.keywords}
            assert "fund_identities" in passed, (
                f"{module.__name__} calls {callee} without fund_identities; "
                "every fund no vendor typed would silently lose its link"
            )

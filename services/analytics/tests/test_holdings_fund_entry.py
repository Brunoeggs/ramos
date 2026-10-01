"""The Holdings tab's Sector column, and the way into a fund's composition.

**The production defect this pins.** After RC10 the Bloomberg composition was
persisted correctly -- EGGQ 37 rows with 21 GICS and 35 BICS, CLIP 25 rows with
0 GICS and 23 BICS -- and the main Holdings page still showed `Unclassified`
for all four ETFs, with no way to click through. Nothing was wrong with the
parser or the table: `api/views.py` rendered the column with `d.sector_cell`
directly and never `classification_cell`, so the Holdings tab had no fund
awareness at all. `api/analytics.py` had been routed through it since RC7; the
screen people open first had not.

A fund's `security.sector_canonical` is `Unclassified` almost by definition --
the vendor taxonomy classifies issuers and a fund has none -- so treating that
word as the whole answer hid the one thing Ramos does know about EGGQ.

Nothing here writes a sector onto a fund. `sector_canonical` stays
`Unclassified`; what changes is that the cell stops pretending that is all
there is.
"""

from __future__ import annotations

import re

import pytest

from ramos.api import funds as funds_ui
from ramos.api.funds import _constituent_sector

MODEL = "11111111-2222-3333-4444-555555555555"


def _cell(**kw) -> str:
    base = dict(ticker="ZZX", role=None, sector=None, model_id=MODEL, asset_type=None)
    base.update(kw)
    return funds_ui.classification_cell(base.pop("ticker"), **base)


def _text(markup: str) -> str:
    return re.sub(r"<[^>]+>", "", markup)


# ------------------------------------------------- A: stocks are unchanged


def test_an_ordinary_equity_still_renders_its_own_sector():
    cell = _cell(ticker="ZZEQ", sector="Information Technology", asset_type="equity")
    assert "Information Technology" in cell
    assert "<a " not in cell, "an ordinary stock has no fund composition to open"


def test_an_ordinary_equity_with_no_sector_is_still_a_marked_gap_not_a_link():
    """H. Being unclassified must not, by itself, make anything clickable."""
    cell = _cell(ticker="ZZEQ", sector="Unclassified", asset_type="equity")
    assert "<a " not in cell, cell
    assert "unclassified" in cell.lower()


def test_an_untyped_security_does_not_become_clickable():
    """`other` means nothing authoritative has typed it. Offering a fund link
    on that basis asserts what the classification declines to say."""
    assert "<a " not in _cell(ticker="ZZUNK", sector="Unclassified", asset_type="other")


# -------------------------------------- B and C: the ETF is the way through


@pytest.mark.parametrize("asset_type", ["etf", "fund"])
def test_a_confirmed_fund_with_an_unclassified_sector_is_clickable(asset_type):
    """B. EGGQ's exact production shape: asset_type etf, sector Unclassified,
    composition persisted. It must not be a dead cell."""
    cell = _cell(ticker="EGGQ", sector="Unclassified", asset_type=asset_type)
    assert "<a " in cell, cell
    assert f"/models/{MODEL}/funds/EGGQ" in cell


def test_the_cell_says_what_the_security_is_rather_than_unclassified():
    """A confirmed fund with no vendor sector names what it IS, not the gap.

    THE SUBJECT IS A FUND THE FIRM HAS NO NAME FOR, and it used to be one it
    does. `deliverables/classification.py` resolves the firm's own word ahead
    of the vendor sector, so a fund in that table correctly reads that word
    rather than `Fund` -- which made this test's FIXTURE, not its contract,
    the thing that had changed. `test_pm_classifications.py` owns the
    labelled case; this module owns the unlabelled default, and its subject is
    now one the table says nothing about so the two cannot be confused.
    """
    cell = _cell(ticker="ZZFUND", sector="Unclassified", asset_type="etf")
    assert ">Fund</a>" in cell
    assert "unclassified" not in cell.lower()


def test_the_link_resolves_to_the_fund_detail_route():
    """C. The href is the route `api/funds.py` actually serves."""
    cell = _cell(ticker="CLIP", sector="Unclassified", asset_type="etf")
    assert f'href="/models/{MODEL}/funds/CLIP"' in cell


def test_the_link_is_named_by_its_destination():
    """Same subject and the same reason as above: the unlabelled default."""
    cell = _cell(ticker="ZZFUND", sector="Unclassified", asset_type="etf")
    assert _text(cell) == "Fund detail for ZZFUND: Fund"


def test_a_fund_that_does_carry_a_vendor_sector_still_shows_it():
    """The word is only replaced where there is nothing to replace."""
    cell = _cell(ticker="ZZSECT", sector="Financials", asset_type="etf")
    assert "Financials" in cell and "<a " in cell


def test_without_a_model_there_is_no_destination_and_so_no_link():
    """The builder also renders outside a workspace -- the legacy portfolio
    path, and a brand-new draft. A href nobody can follow is worse than
    plain text."""
    cell = _cell(ticker="EGGQ", sector="Unclassified", asset_type="etf", model_id=None)
    assert "<a " not in cell


# --------------------- D, E, F: the constituent classification on the detail


def test_a_constituent_with_gics_shows_gics():
    """D. EGGQ/STX: gics Information Technology, bics Technology."""
    cell = _constituent_sector(
        {"gics_sector": "Information Technology", "bics_sector": "Technology"}
    )
    assert _text(cell) == "Information Technology"


def test_a_treasury_constituent_falls_back_to_bics_and_says_so():
    """E. CLIP: Bloomberg publishes NO GICS for a Treasury bill -- it has no
    equity sector -- and answers `Government` on BICS for 23 of 25 rows.
    Reporting those as unclassified would call a correct import a failure."""
    cell = _constituent_sector({"gics_sector": None, "bics_sector": "Government"})
    assert "Government" in cell
    assert "BICS" in cell, "the reader must be able to tell which taxonomy answered"


def test_a_constituent_classified_by_neither_says_so_explicitly():
    """F. It must not vanish: a constituent nobody classified is a real state."""
    cell = _constituent_sector({"gics_sector": None, "bics_sector": None})
    assert "unclassified" in cell.lower()


def test_blank_strings_count_as_absent_not_as_a_classification():
    """Bloomberg's empties arrive as `""` as often as `None`."""
    cell = _constituent_sector({"gics_sector": "  ", "bics_sector": ""})
    assert "unclassified" in cell.lower()


def test_gics_wins_even_when_bics_disagrees():
    """One taxonomy per cell, never merged. GICS is the primary and the one
    the client workbook's own column uses."""
    cell = _constituent_sector(
        {"gics_sector": "Utilities", "bics_sector": "Industrials"}
    )
    assert "Utilities" in _text(cell)
    assert "Industrials" not in cell


# ------------------------------------------------- G: RC9 identity preserved


def test_the_detail_payload_keeps_rows_sharing_a_display_ticker_distinct():
    """G. Migration 017's whole point. Two economically distinct lines under
    one ticker must remain two rows here, each with its own classification."""
    from ramos.enrichment import etf

    rows = [
        etf.HoldingRow(key="BE US EQUITY|A", ticker="BE US EQUITY", name="BLOOM",
                       weight=0.09, gics_sector="Industrials"),
        etf.HoldingRow(key="BE US EQUITY|B", ticker="BE US EQUITY", name="BLOOM CALL",
                       weight=-0.01, gics_sector="Industrials"),
    ]
    top = etf.top_holdings(rows, 10)
    assert len(top) == 2
    assert len({r.key for r in top}) == 2


# ============== the gate: clickable IFF the drill-down can actually resolve it

from types import SimpleNamespace  # noqa: E402

from ramos.api import views as views_ui  # noqa: E402


def _facts(ticker="EGGQ", asset_type="etf", sector="Unclassified", known=True):
    return SimpleNamespace(
        ticker=ticker, known=known, sector=sector, asset_type=asset_type
    )


class _Workspace:
    model_id = MODEL


def _views_cell(facts, linkable, composition=frozenset()):
    """`views._classification`, with the structural fund set it now takes.

    RC16 Part 2.6.1 gave the Holdings tab a third input: which of the tickers
    on screen Ramos holds a COMPOSITION for. It has no default on purpose --
    a renderer that forgot it would silently stop offering the drill-down for
    a fund no vendor typed, which is the exact defect 2.6.1 fixed -- and this
    module called the helper directly, so all seven of its cases broke on the
    signature while the product behaviour was untouched.

    Empty by default, because every case below is about the OTHER half of the
    rule: a vendor-confirmed type, or the absence of one. The composition half
    has its own cases at the end of this file.
    """
    return views_ui._classification(facts, linkable, composition)


@pytest.fixture
def in_workspace(monkeypatch):
    """Render as if the reader is inside a model's Holdings tab."""
    monkeypatch.setattr(views_ui.workspace, "active", lambda: _Workspace())


def test_a_saved_etf_is_clickable(in_workspace):
    """1. EGGQ after the Bloomberg import: a persisted position on the
    current version, so the drill-down resolves and the cell offers it."""
    cell = _views_cell(_facts("EGGQ"), frozenset({"EGGQ"}))
    assert f"/models/{MODEL}/funds/EGGQ" in cell


def test_a_typed_but_unsaved_etf_is_not_clickable(in_workspace):
    """2. THE FIX. A ticker typed into the builder resolves to a real
    security -- `facts.known` is true and `asset_type` is `etf` -- but it is
    not yet a position, so `pipeline.funds._holds` refuses it and the
    fund-detail route answers 404.

    A cell that knowingly links to a 404 is worse than plain text: the reader
    cannot tell a missing destination from a broken one.
    """
    cell = _views_cell(_facts("ZZFUND"), frozenset())
    assert "<a " not in cell, cell
    assert "/funds/" not in cell
    # It still says what it can: the security's own sector cell. The subject
    # is a fund the firm has no name for, so that cell is the marked gap --
    # see the note on `test_the_cell_says_what_the_security_is_...` above.
    assert "unclassified" in cell.lower()


def test_a_fund_held_only_by_an_older_version_is_not_clickable(in_workspace):
    """`_holds` authorizes against the CURRENT version, so a fund dropped in a
    later version has no destination either. The set is built from the same
    join, so the two cannot disagree."""
    cell = _views_cell(_facts("OLDETF"), frozenset({"EGGQ"}))
    assert "<a " not in cell


def test_an_ordinary_stock_is_unchanged_whether_or_not_it_is_persisted(
    in_workspace,
):
    """3. The stock path never depended on this and must not start."""
    for linkable in (frozenset(), frozenset({"ZZEQ"})):
        cell = _views_cell(
            _facts("ZZEQ", asset_type="equity", sector="Information Technology"),
            linkable,
        )
        assert "Information Technology" in cell
        assert "<a " not in cell


def test_an_unknown_ticker_is_a_dash_and_never_a_link(in_workspace):
    """4. Not clickable, and not a sector claim either."""
    cell = _views_cell(_facts("ZZNEW", known=False), frozenset({"ZZNEW"}))
    assert cell == views_ui.d.DASH


def test_an_unconfirmed_security_stays_unclickable_even_when_persisted(
    in_workspace,
):
    """4. Being persisted is necessary, not sufficient.

    `other` means nothing authoritative has typed it. Since RC16 Part 2.6.1
    that is no longer the whole rule -- a stored composition is the other half
    -- so this case is specifically the one with NEITHER: untyped AND no
    composition. The sibling below covers untyped WITH one, which does link,
    and the two together are what make this assertion about the absence of
    evidence rather than about the absence of a vendor type.
    """
    cell = _views_cell(_facts("ZZUNK", asset_type="other"), frozenset({"ZZUNK"}))
    assert "<a " not in cell


def test_outside_a_workspace_nothing_is_clickable(monkeypatch):
    """The legacy portfolio path and a brand-new draft have no model in scope,
    so there is no destination to offer."""
    monkeypatch.setattr(views_ui.workspace, "active", lambda: None)
    cell = _views_cell(_facts("EGGQ"), frozenset({"EGGQ"}))
    assert "<a " not in cell


def test_a_new_draft_resolves_no_linkable_tickers():
    """No portfolio, no query, no link."""
    assert views_ui._linkable_tickers(None) == frozenset()


# ========== the OTHER half of the rule, which this module never covered
#
# Every case above supplies an empty composition set, so all seven pass with
# the structural half of RC16 Part 2.6.1 deleted. That is how a module can be
# green about a rule it does not exercise, and it is why these exist.


def test_a_fund_no_vendor_typed_opens_on_stored_composition(in_workspace):
    """THE DEFECT 2.6.1 FIXED, pinned at the seam it was fixed in.

    The firm's own funds carry `asset_type='other'` -- nothing authoritative
    ever typed them -- so the vendor test alone answered no for exactly the
    securities a reader most needs to open. A stored composition is the other
    half, and it is evidence about the SECURITY rather than a name somebody
    gave it.
    """
    cell = _views_cell(
        _facts("ZZEGG", asset_type="other"),
        frozenset({"ZZEGG"}),
        composition=frozenset({"ZZEGG"}),
    )
    assert f"/models/{MODEL}/funds/ZZEGG" in cell


def test_composition_evidence_still_needs_a_reachable_destination(in_workspace):
    """CLICKABLE IFF RESOLVABLE, unchanged. Holding a composition says what a
    security IS; it says nothing about whether THIS model holds it, and the
    drill-down authorizes on the current version's positions."""
    cell = _views_cell(
        _facts("ZZEGG", asset_type="other"),
        frozenset(),
        composition=frozenset({"ZZEGG"}),
    )
    assert "<a " not in cell


def test_composition_evidence_does_not_make_an_unknown_ticker_a_fund(
    in_workspace,
):
    """`known` is false, so there is no security to be a fund. The dash wins
    before any eligibility question is asked."""
    cell = _views_cell(
        _facts("ZZNEW", asset_type="other", known=False),
        frozenset({"ZZNEW"}),
        composition=frozenset({"ZZNEW"}),
    )
    assert cell == views_ui.d.DASH

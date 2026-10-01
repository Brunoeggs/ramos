"""The advisor's way into a fund, and the rule that decides it exists.

RC16 Part 2.6.1. The reported defect: in the portfolio manager's tables EGGY
and EGGQ were links into their composition, and on the advisor's model sheet
the same two rows were flat text. Same workspace, same model, same securities.

The cause was two eligibility tests for one question.
`api/views.py::_classification` and `api/analytics.py::_classification` passed
a model id for any held security, so `classification_cell` reached its *role*
branch -- which asked only whether a model id had been supplied -- and linked.
`api/advisor.py::_sector` passed a model id only for
`etf.is_confirmed_fund`, i.e. `asset_type IN ('etf','fund')`. The firm's own
EGG* funds carry `asset_type='other'` and `issue_type IS NULL`: nothing
authoritative ever typed them. So the manager's surfaces linked them on the
strength of a PM DISPLAY LABEL and the advisor's refused them on the strength
of a missing vendor type, and neither surface was asking whether Ramos
actually holds a composition to open.

So these tests assert the rule rather than the symptom. Eligibility is the
union of two facts that are both about the SECURITY -- a vendor typed it as a
fund, or Ramos has stored a composition for it -- and a label is neither.

The pure half runs anywhere. The surface half drives the real advisor page
through the real route for a real VIEWER, because
`is_fund_candidate("EGGY") is True` would prove nothing about what the table
renders.
"""

from __future__ import annotations

import os
import re
from datetime import date, timedelta

import psycopg
import pytest

from ramos.api import funds as funds_ui
from ramos.deliverables import classification

pytestmark = []

needs_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

MODEL = "11111111-1111-1111-1111-111111111111"

#: The two tickers the defect was reported against, and the shape that caused
#: it: a firm display label, and no vendor type behind it.
REPORTED = ("EGGY", "EGGQ")


def _cell(**kw):
    """`classification_cell` with the arguments a holdings table supplies."""
    base = {"role": None, "sector": "Unclassified", "model_id": MODEL,
            "asset_type": None, "is_fund": False}
    base.update(kw)
    ticker = base.pop("ticker")
    return funds_ui.classification_cell(ticker, **base)


def _links(html: str) -> bool:
    return "<a " in html and "/funds/" in html


# ============================================================ the rule itself


def test_a_display_label_alone_never_opens_a_drilldown():
    """THE REGRESSION, STATED AS A RULE.

    A security the firm has NAMED, with no vendor type and no stored
    composition, is not drillable -- however confident the name sounds. This
    is the branch that used to link, and linking on it is what made the two
    surfaces disagree: `classification_for` names five securities
    unconditionally, so the label was always present and the structural
    question was never asked.
    """
    html = _cell(ticker="EGGS", asset_type="other", is_fund=False)
    assert classification.classification_for("EGGS"), "fixture assumes a label"
    assert not _links(html), html
    # The label is still SHOWN. It is the firm's answer to "what is this",
    # which is true whether or not a composition is stored.
    assert "Moderate Growth Fund" in html


def test_structural_evidence_opens_it_with_no_vendor_type_at_all():
    """The EGGY case. `asset_type='other'` and a stored composition."""
    html = _cell(ticker="EGGY", asset_type="other", is_fund=True)
    assert _links(html), html
    assert f"/models/{MODEL}/funds/EGGY" in html


def test_a_vendor_typed_fund_still_opens_with_no_stored_composition():
    """UNCHANGED BEHAVIOUR, and the reason the rule is a union rather than a
    replacement. CLIP is `asset_type='etf'` with no Bloomberg composition
    stored; it has always been drillable and still is. Narrowing eligibility
    to "a composition exists" would have fixed EGGY by breaking CLIP."""
    html = _cell(ticker="CLIP", asset_type="etf", is_fund=False)
    assert _links(html), html


def test_an_ordinary_equity_is_never_offered_as_a_fund():
    """Neither fact holds, so no link -- which is what stops the fix from
    making every row in the table clickable."""
    html = _cell(ticker="AAPL", asset_type="equity",
                 sector="Information Technology", is_fund=False)
    assert not _links(html)
    assert "Information Technology" in html


def test_no_destination_means_no_link_whatever_the_evidence():
    """CLICKABLE IFF RESOLVABLE. `model_id` is `None` outside a model -- the
    legacy builder path, a brand-new draft -- and a href nobody can follow is
    worse than plain text."""
    assert not _links(_cell(ticker="EGGY", model_id=None, asset_type="other",
                            is_fund=True))
    assert not _links(_cell(ticker="SPY", model_id=None, asset_type="etf"))


@pytest.mark.parametrize("ticker", REPORTED)
def test_the_two_surfaces_now_agree_given_one_set_of_facts(ticker):
    """The defect was a DISAGREEMENT, so this compares the two call shapes.

    The manager's tables pass the firm's label; the advisor's sheet passes
    `role=None` because its column is headed GICS Sector. That difference is
    deliberate and must not change whether a link exists.
    """
    pm = _cell(ticker=ticker, role="Some Stored Role", asset_type="other",
               is_fund=True)
    advisor = _cell(ticker=ticker, role=None, asset_type="other", is_fund=True)
    assert _links(pm) and _links(advisor)
    assert f"/funds/{ticker}" in pm and f"/funds/{ticker}" in advisor

    # And they still agree when the evidence is absent.
    pm_none = _cell(ticker=ticker, role="Some Stored Role", asset_type="other")
    advisor_none = _cell(ticker=ticker, role=None, asset_type="other")
    assert not _links(pm_none) and not _links(advisor_none)


def test_the_reported_tickers_are_exactly_the_shape_that_broke():
    """Ties the synthetic cases above to the real defect.

    EGGY and EGGQ carry a firm label and are NOT vendor-typed funds, which is
    precisely the combination that took the old role branch on one surface and
    the old `is_confirmed_fund` branch on the other.
    """
    from ramos.enrichment import etf

    # Stated once, outside the loop, because it does not depend on the ticker.
    # Inside one it was a constant assertion wearing a per-ticker costume.
    assert not etf.is_confirmed_fund("other")
    for ticker in REPORTED:
        assert classification.classification_for(ticker), ticker
        # With a label but no evidence: no link. With evidence: a link.
        assert not _links(_cell(ticker=ticker, asset_type="other"))
        assert _links(_cell(ticker=ticker, asset_type="other", is_fund=True))


def test_the_pm_approved_labels_are_untouched():
    """Requirement 9. The fix changes what makes a cell a LINK and nothing
    about what it SAYS."""
    assert classification.classification_for("EGGY") == "High Yield Fund"
    assert classification.classification_for("EGGQ") == "High Growth Equity"
    assert classification.classification_for("EGGS") == "Moderate Growth Fund"
    assert classification.classification_for("NVDY") == "NVDA Option Income ETF"
    assert classification.classification_for("CLIP") == "Ultra-Short Treasury ETF"


def test_eligibility_reads_no_sector_and_no_label_text():
    """The DESIGN REQUIREMENT, asserted on behaviour rather than on source.

    Whatever the sector string says -- including the literal words a reader
    might expect a naive implementation to match on -- it must not move the
    link either way.
    """
    for sector in ("Unclassified", "ETF", "Fund", "Exchange Traded Fund", None,
                   "High Yield Fund"):
        with_evidence = _cell(ticker="ZZSEC", sector=sector, asset_type="other",
                              is_fund=True)
        without = _cell(ticker="ZZSEC", sector=sector, asset_type="other")
        assert _links(with_evidence), sector
        assert not _links(without), sector


def test_a_chip_that_is_a_link_is_distinguishable_from_one_that_is_not():
    """The accessibility consequence of making eligibility structural.

    The same product label is now a link on one row and plain text on the
    next, in one column. `.tag` sets its own `color`, which beats the element
    rule on `a`, so before this release the only difference between the two
    was the inherited hairline underline at 30% opacity -- not a sufficient
    cue, and the reason WCAG 1.4.1 is about more than colour.

    A source pin rather than a rendering check, stated as one: nothing here
    executes CSS. It guards the rule against deletion, which is the failure
    that would silently return the column to one indistinguishable from the
    other.
    """
    import pathlib

    import ramos

    css = (
        pathlib.Path(ramos.__file__).parent
        / "api" / "static" / "css" / "components.css"
    ).read_text(encoding="utf-8")
    assert "a.tag {" in css
    block = css.split("a.tag {", 1)[1].split("}", 1)[0]
    assert "text-decoration-color: currentColor" in block
    assert "text-decoration-thickness" in block


def test_the_predicate_reads_only_stored_composition():
    """`tickers_with_composition` must not drift into the Bloomberg workbook,
    the parser, or the enrichment store. Requirement 10, as a source pin: the
    fix is a read of what is already in Postgres."""
    import inspect

    from ramos.db import funds as funds_store
    from ramos.pipeline import funds as funds_pipeline

    for fn in (funds_store.tickers_with_composition,
               funds_pipeline.fund_identities_for):
        src = inspect.getsource(fn)
        body = "\n".join(
            line for line in src.splitlines()
            if not line.strip().startswith("#")
        )
        for forbidden in ("workbook", "openpyxl", "security_enrichment",
                          "master_bloomberg", "import_workbook"):
            assert forbidden not in body.lower(), (fn.__name__, forbidden)
    # And it reads the summary table, which is what "has a composition" means.
    assert "etf_holding_summary" in inspect.getsource(
        funds_store.tickers_with_composition
    )


# ====================================================== the real advisor surface


TENANT_PREFIX = "AdvFund"
SYN_FUND = "ZZAFD"      # untyped, WITH a stored composition -- the EGGY shape
SYN_BARE = "ZZAFB"      # untyped, NO composition -- must not fabricate
SYN_SHARE = "ZZAFS"     # an ordinary equity
SYNTHETIC = (SYN_FUND, SYN_BARE, SYN_SHARE)
SEED_AS_OF = date(2019, 1, 2)


def _bars(n: int = 80) -> list:
    from ramos.marketdata.types import PriceBar

    out, day = [], date(2024, 1, 2)
    while len(out) < n:
        if day.weekday() < 5:
            out.append(PriceBar(day=day, open=100.0, high=101.0, low=99.0,
                                close=100.0, volume=1000))
        day += timedelta(days=1)
    return out


def _composition(conn, security_id) -> None:
    from ramos.db import risk as risk_store
    from ramos.enrichment import etf

    risk_store.upsert_bloomberg_holdings(
        conn, security_id, as_of=SEED_AS_OF,
        rows=[
            etf.HoldingRow(key="BBGA", name="A CONSTITUENT", weight=0.6,
                           gics_sector="Information Technology"),
            etf.HoldingRow(key="BBGB", name="ANOTHER CONSTITUENT", weight=0.4,
                           gics_sector="Financials"),
        ],
        disclosed_weight=1.0, request_id="rc1626-test",
    )


def _drop_seeded(conn, tickers) -> None:
    """Remove ONLY the snapshot this module seeded.

    Keyed on the seeded `as_of`, because EGGY and EGGQ are real securities in
    the development database and every other report date they carry belongs to
    somebody else. Run on the way in as well as on the way out, so a crashed
    run self-heals rather than leaving a real fund drillable.
    """
    ids = [
        str(r[0]) for r in conn.execute(
            "SELECT id FROM security WHERE ticker = ANY(%s)", (list(tickers),)
        ).fetchall()
    ]
    if not ids:
        return
    for table in ("etf_holding", "etf_holding_summary"):
        conn.execute(
            f"DELETE FROM {table} "
            f"WHERE etf_security_id = ANY(%s::uuid[]) AND as_of = %s",
            (ids, SEED_AS_OF),
        )


@pytest.fixture(scope="module")
def firm():
    """One workspace, an advisor and a manager, and two models.

    The first holds the two securities the defect was reported against. The
    second holds synthetic ones covering the cases EGGY cannot: a fund with no
    composition at all, and an ordinary share.
    """
    from ramos.db import portfolios as portfolio_store
    from ramos.db.engine import session, tenant_scope, unscoped_session
    from ramos.db.repository import upsert_price_bars, upsert_security
    from ramos.platform.types import Role
    from ramos.portfolio.types import (
        ConstructionMode,
        Holding,
        PortfolioDraft,
        Side,
    )
    from tests import cleanup
    from tests.authenticated import ensure_account, unique_tenant

    with unscoped_session() as conn:
        _drop_seeded(conn, list(REPORTED) + list(SYNTHETIC))

    with unscoped_session() as conn:
        syn = {
            SYN_FUND: upsert_security(conn, ticker=SYN_FUND,
                                      name="AN UNTYPED FUND", asset_type="other"),
            SYN_BARE: upsert_security(conn, ticker=SYN_BARE,
                                      name="A BARE FUND", asset_type="other"),
            SYN_SHARE: upsert_security(conn, ticker=SYN_SHARE, name="A SHARE",
                                       asset_type="equity",
                                       issue_type="Common Stock"),
        }
        for sid in syn.values():
            upsert_price_bars(conn, str(sid), _bars())
        _composition(conn, syn[SYN_FUND])
        # The reported pair: give them the one thing dev lacks and production
        # has -- a stored composition. Nothing else about them is touched.
        real = {
            r[0]: r[1] for r in conn.execute(
                "SELECT ticker, id FROM security WHERE ticker = ANY(%s)",
                (list(REPORTED),)
            ).fetchall()
        }
        for ticker in REPORTED:
            assert ticker in real, f"{ticker} must exist in this database"
            _composition(conn, real[ticker])

    slug = unique_tenant(TENANT_PREFIX)
    owner_email = f"owner-{slug}@ramos.test"
    owner_id, tenant_id = ensure_account(
        owner_email, role=Role.OWNER, tenant_slug=slug, tenant_name="AdvFund"
    )
    advisor_email = f"advisor-{slug}@ramos.test"
    ensure_account(advisor_email, role=Role.VIEWER, tenant_slug=slug)
    pm_email = f"pm-{slug}@ramos.test"
    ensure_account(pm_email, role=Role.MEMBER, tenant_slug=slug)

    def draft(name, tickers):
        return PortfolioDraft(
            name=name,
            construction_mode=ConstructionMode.WEIGHT_MODEL,
            holdings=tuple(
                Holding(ticker=t, target_weight=round(1.0 / len(tickers), 4),
                        side=Side.LONG)
                for t in tickers
            ),
        )

    with tenant_scope(tenant_id), session() as conn:
        reported_model = str(portfolio_store.create_portfolio(
            conn, owner_id, draft("ZZAdvFundReported", list(REPORTED) + ["SPY"])
        ))
        synthetic_model = str(portfolio_store.create_portfolio(
            conn, owner_id, draft("ZZAdvFundSynthetic", list(SYNTHETIC))
        ))

    other_slug = unique_tenant(TENANT_PREFIX + "Other")
    other_email = f"owner-{other_slug}@ramos.test"
    other_owner, other_tenant = ensure_account(
        other_email, role=Role.OWNER, tenant_slug=other_slug, tenant_name="Other"
    )
    with tenant_scope(other_tenant), session() as conn:
        foreign_model = str(portfolio_store.create_portfolio(
            conn, other_owner, draft("ZZAdvFundForeign", list(REPORTED))
        ))

    class Firm:
        slug_ = slug
        advisor = advisor_email
        pm = pm_email
        owner = owner_email
        reported = reported_model
        synthetic = synthetic_model
        foreign = foreign_model

    yield Firm()

    with unscoped_session() as conn:
        _drop_seeded(conn, list(REPORTED) + list(SYNTHETIC))
    cleanup.purge(list(SYNTHETIC), name_prefix="ZZAdvFund")


@pytest.fixture
def advisor(firm):
    from tests.authenticated import signed_in

    with signed_in(firm.advisor, tenant_slug=firm.slug_) as c:
        yield c


def _fund_links(html: str, model: str) -> set[str]:
    """Every fund-detail href the page actually renders, as tickers."""
    return set(
        re.findall(rf'href="/models/{re.escape(model)}/funds/([A-Z0-9.]+)"', html)
    )


def _row(html: str, ticker: str) -> str:
    """The one `<tr>` that carries this ticker, or "".

    Every negative assertion in this module is anchored to a row rather than
    to the page, because `TICKER not in page` is satisfied by a page that
    failed to render the row at all -- and `TICKER in page` is satisfied by a
    match in a title, a data attribute or another table entirely. An absence
    test that cannot tell those apart proves nothing, which is the trap this
    file is otherwise full of opportunities for.
    """
    for chunk in re.findall(r"<tr\b.*?</tr>", html, re.DOTALL):
        if re.search(rf'class="tick">{re.escape(ticker)}<', chunk) or re.search(
            rf">{re.escape(ticker)}<", chunk
        ):
            return chunk
    return ""


# ------------------------------------------------- 1 & 2: the reported defect


@needs_db
@pytest.mark.parametrize("ticker", REPORTED)
def test_the_advisor_sheet_renders_the_fund_link(advisor, firm, ticker):
    """REQUIREMENTS 1 AND 2, on the real page.

    Not a helper: this is `GET /models/{id}` rendered for a VIEWER, which is
    the surface the defect was reported against.
    """
    page = advisor.get(f"/models/{firm.reported}")
    assert page.status_code == 200
    assert ticker in page.text, "the row must be on the sheet at all"
    assert ticker in _fund_links(page.text, firm.reported), (
        f"{ticker} is rendered but offers no fund drill-down"
    )


@needs_db
def test_the_advisor_sheet_is_still_the_advisor_sheet(advisor, firm):
    """The fix must not have turned the read-only sheet into the cockpit."""
    page = advisor.get(f"/models/{firm.reported}").text
    assert "Investment Amount" in page or "Advisor Fee" in page
    assert "<input" in page  # the two scenario inputs
    # and no analytical rail
    assert "/benchmarks" not in page


# ------------------------------------------------------- 3: the destination


@needs_db
@pytest.mark.parametrize("ticker", REPORTED)
def test_following_the_advisor_link_returns_the_composition(advisor, firm, ticker):
    """REQUIREMENT 3. The link a VIEWER is offered actually resolves for them,
    and shows the constituents rather than a refusal."""
    page = advisor.get(f"/models/{firm.reported}/funds/{ticker}")
    assert page.status_code == 200
    assert "A CONSTITUENT" in page.text
    body = advisor.get(f"/api/portfolios/{firm.reported}/funds/{ticker}")
    assert body.status_code == 200
    payload = body.json()
    assert payload["ticker"] == ticker
    assert payload["holdings_count"] == 2
    assert {h["key"] for h in payload["top_holdings"]} == {"BBGA", "BBGB"}


# -------------------------------------------- 4: the manager is unchanged


@needs_db
@pytest.mark.parametrize("ticker", REPORTED)
def test_the_manager_still_has_the_same_link(firm, ticker):
    """REQUIREMENT 4. The Holdings tab is the manager's own table and the
    surface that was already working; it must still work, and must point at
    the same place the advisor's does."""
    from tests.authenticated import signed_in

    with signed_in(firm.pm, tenant_slug=firm.slug_) as pm:
        page = pm.get(f"/models/{firm.reported}/holdings")
        assert page.status_code == 200
        assert ticker in _fund_links(page.text, firm.reported), (
            f"the manager lost the {ticker} drill-down"
        )


@needs_db
@pytest.mark.parametrize("ticker", REPORTED)
def test_both_roles_reach_one_destination(advisor, firm, ticker):
    """The defect was a disagreement between two surfaces, so the regression
    test is that they agree -- same href, same payload."""
    from tests.authenticated import signed_in

    seen = advisor.get(f"/models/{firm.reported}").text
    with signed_in(firm.pm, tenant_slug=firm.slug_) as pm:
        managed = pm.get(f"/models/{firm.reported}/holdings").text
    href = f"/models/{firm.reported}/funds/{ticker}"
    assert href in seen and href in managed


# ------------------------------------- 5 & 6: what must NOT become clickable


@needs_db
def test_an_ordinary_share_is_not_offered_as_a_fund(advisor, firm):
    """REQUIREMENT 5, on the real page, anchored to the share's own row."""
    page = advisor.get(f"/models/{firm.synthetic}")
    assert page.status_code == 200
    row = _row(page.text, SYN_SHARE)
    assert row, "the share must have a row at all, or this proves nothing"
    assert "/funds/" not in row
    assert SYN_SHARE not in _fund_links(page.text, firm.synthetic)


@needs_db
def test_a_fund_with_no_stored_composition_is_not_offered(advisor, firm):
    """REQUIREMENT 6, first half. Untyped and with nothing stored: there is
    nothing to open, so nothing is offered."""
    page = advisor.get(f"/models/{firm.synthetic}")
    row = _row(page.text, SYN_BARE)
    assert row, "the fund must have a row at all, or this proves nothing"
    assert "/funds/" not in row
    assert SYN_BARE not in _fund_links(page.text, firm.synthetic)


@needs_db
def test_a_fund_with_no_composition_fabricates_nothing(advisor, firm):
    """REQUIREMENT 6, second half. Reached directly, the drill-down answers
    honestly rather than inventing constituents."""
    body = advisor.get(f"/api/portfolios/{firm.synthetic}/funds/{SYN_BARE}")
    assert body.status_code == 200
    payload = body.json()
    assert payload["holdings_count"] == 0
    assert payload["top_holdings"] == []
    assert payload["holdings_as_of"] is None


@needs_db
def test_the_untyped_fund_with_evidence_is_offered(advisor, firm):
    """The positive synthetic case, so the two negatives above are not passing
    because the page renders no links at all."""
    page = advisor.get(f"/models/{firm.synthetic}")
    assert SYN_FUND in _fund_links(page.text, firm.synthetic)


# ------------------------------------------- 7 & 8: the authorization floor


@needs_db
def test_the_drilldown_writes_nothing(advisor, firm):
    """REQUIREMENT 7, first half: a VIEWER following this path mutates no row.

    Counted scoped, because `portfolio` carries FORCE row-level security and
    an unscoped count of such a table is not a measurement.
    """
    from ramos.db import platform as pstore
    from ramos.db.engine import session, tenant_scope, unscoped_session

    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, firm.slug_)

    watched = ("portfolio", "portfolio_version", "position",
               "security_portfolio_role", "etf_holding", "etf_holding_summary",
               "security_fund_profile", "security")

    def counts():
        out = {}
        with tenant_scope(tenant.id), session() as conn:
            for table in watched:
                out[table] = conn.execute(
                    f"SELECT count(*) FROM {table}"
                ).fetchone()[0]
        return out

    before = counts()
    for ticker in REPORTED:
        assert advisor.get(f"/models/{firm.reported}/funds/{ticker}").status_code == 200
        assert advisor.get(
            f"/api/portfolios/{firm.reported}/funds/{ticker}"
        ).status_code == 200
    advisor.get(f"/models/{firm.reported}")
    assert counts() == before


@needs_db
def test_a_viewer_still_cannot_write_through_this_surface(advisor, firm):
    """REQUIREMENT 7, second half. The fix added no route and no permission,
    so every mutation is still refused before a handler runs."""
    from tests.authenticated import csrf

    advisor.headers["x-csrf-token"] = csrf(advisor)
    for path in (f"/portfolios/{firm.reported}",
                 f"/models/{firm.reported}/refresh"):
        r = advisor.post(path, data={}, follow_redirects=False)
        assert r.status_code in (401, 403, 404), (path, r.status_code)


@needs_db
@pytest.mark.parametrize("ticker", REPORTED)
def test_a_viewer_cannot_reach_another_workspace_s_fund(advisor, firm, ticker):
    """REQUIREMENT 8. The foreign model really holds this fund, so the 404 is
    the tenant boundary rather than a missing holding."""
    assert advisor.get(
        f"/models/{firm.foreign}/funds/{ticker}"
    ).status_code == 404
    assert advisor.get(
        f"/api/portfolios/{firm.foreign}/funds/{ticker}"
    ).status_code == 404


@needs_db
def test_a_fund_the_model_does_not_hold_is_refused(advisor, firm):
    """Knowing a ticker still grants nothing: the anchor is the portfolio."""
    assert advisor.get(
        f"/models/{firm.synthetic}/funds/EGGY"
    ).status_code == 404


# --------------------------------------------- 9: the label on the real page


@needs_db
def test_the_advisor_sheet_shows_the_firm_s_word_for_the_fund(advisor, firm):
    """The link was restored without changing what the cell SAYS."""
    page = advisor.get(f"/models/{firm.reported}").text
    assert "High Yield Fund" in page
    assert "High Growth Equity" in page


# ------------------------------------------- when the new read goes wrong


class _BadExecute:
    """A connection whose next query fails, wrapping a real one.

    `transaction()` is delegated untouched, so whatever savepoint the code
    under test opens is a REAL savepoint on a REAL connection. Only `execute`
    is swapped, for a statement Postgres genuinely refuses -- which is what
    puts the transaction in the aborted state. A stub that merely raised a
    Python exception would prove nothing about Postgres.
    """

    def __init__(self, real):
        self._real = real

    def transaction(self):
        return self._real.transaction()

    def execute(self, *_args, **_kwargs):
        return self._real.execute("SELECT 1 / 0")


@needs_db
def test_a_failed_composition_read_leaves_the_transaction_usable():
    """THE SAVEPOINT, proven on a real connection.

    Three reviewers found this independently. The read runs on a connection
    the caller is already using -- the builder renders from inside
    `save_portfolio`'s open transaction -- so without a savepoint one failed
    statement aborts that transaction, every later statement raises, and each
    is caught by somebody else's handler and logged as something unrelated.
    """
    from ramos.db import funds as funds_store
    from ramos.db.engine import session

    with session() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
        # `psycopg.Error`, not a blind `Exception`: the point is that
        # POSTGRES refused the statement, which is what aborts a
        # transaction. A Python-level error would prove nothing.
        with pytest.raises(psycopg.Error):
            funds_store.tickers_with_composition(
                _BadExecute(conn), ["SPY"], ["etf", "fund", "other"]
            )
        # THE ASSERTION. Without `with conn.transaction():` in the store this
        # raises InFailedSqlTransaction.
        assert conn.execute("SELECT 1").fetchone()[0] == 1


@needs_db
def test_the_pipeline_swallows_that_failure_and_keeps_the_connection():
    """`fund_identities_for` fails closed -- an empty set, not an exception --
    and the caller can still read."""
    from ramos.db.engine import session
    from ramos.pipeline import funds as funds_pipeline

    with session() as conn:
        assert funds_pipeline.fund_identities_for(
            _BadExecute(conn), ["SPY"]
        ) == frozenset()
        assert conn.execute("SELECT 1").fetchone()[0] == 1


@needs_db
def test_a_composition_failure_does_not_cost_the_vendor_typed_links(
    advisor, firm, monkeypatch
):
    """The union has TWO failure domains, and this is the second one.

    While both halves sat in one `try`, a failure resolving compositions
    discarded the vendor-typed set with it -- so a fault about EGGY took SPY
    and CLIP down too. SPY is on the reported model precisely so this can be
    asserted.
    """
    from ramos.pipeline import advisor as advisor_pipeline

    def boom(*_a, **_k):
        raise RuntimeError("compositions unavailable")

    monkeypatch.setattr(
        advisor_pipeline.funds_pipeline, "fund_identities_for", boom
    )
    page = advisor.get(f"/models/{firm.reported}")
    assert page.status_code == 200, "a failed read must not 500 the sheet"
    links = _fund_links(page.text, firm.reported)
    assert "SPY" in links, "a vendor-typed fund lost its link to an unrelated fault"
    # And the funds that DEPENDED on the failed read degrade to plain text
    # rather than to a broken link or a missing row.
    for ticker in REPORTED:
        assert _row(page.text, ticker), f"{ticker} lost its row entirely"
        assert ticker not in links

"""One fund, as a screen or an API response needs it.

Orchestration only: it reads `db/funds.py` and `db/risk.py` and computes nothing
that `enrichment/etf.py` does not already define. There is no second exposure
taxonomy here and no second weight convention.

---------------------------------------------------------------------------
AUTHORIZATION IS THE PORTFOLIO, NOT THE TICKER
---------------------------------------------------------------------------

`fund_detail` takes a portfolio id and refuses a ticker that portfolio does not
hold. That is not defensive tidiness -- it is the whole access-control design,
and the alternative was explicitly ruled out.

A `GET /api/securities/{ticker}/fund-detail` would be simpler and would let any
signed-in caller enumerate the composition of any fund whose ticker they could
guess, including funds held only by models their role does not reach. Row-level
security would not stop them: `etf_holding` and `security_fund_profile` are
SHARED reference data with no tenant column, exactly like `price_bar`, because
a fund's inception date is not any workspace's property.

So the portfolio is the anchor. It carries `FORCE` row-level security, so a
portfolio in another workspace does not exist to this connection; the route
that calls this is classified `PORTFOLIO_READ` in `platform.routes.ACCESS`; and
the holding check means knowing a ticker grants nothing. Three layers, and the
first two were already there.

A refusal is a 404 either way -- "not yours", "does not exist" and "that model
does not hold that fund" are one answer, or the application is an oracle for
which funds exist elsewhere.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from ramos.db import funds as funds_store
from ramos.db import risk as risk_store
from ramos.enrichment import etf

log = logging.getLogger(__name__)

#: How many constituents a detail payload carries by default.
#:
#: A presentation limit, and only that. The database keeps the COMPLETE
#: snapshot and `top_holdings` ranks over all of it, so the ten that come back
#: are the ten largest in the fund rather than the ten that happened to be
#: stored first -- which is what §16 requires and what asking Bloomberg for a
#: top-ten field instead would have given.
TOP_HOLDINGS = 10


def _holds(conn: Any, portfolio_id: str, ticker: str) -> bool:
    """Whether this portfolio's current version holds this ticker.

    The same definition of "held" as `db.enrichment.active_universe` and
    `db.refresh.securities_for`: a `position` row on the current version. A
    fourth definition would let a security be enrichable, refreshable and
    undrillable at the same time.
    """
    row = conn.execute(
        """
        SELECT 1
        FROM portfolio p
        JOIN portfolio_version pv ON pv.portfolio_id = p.id AND pv.is_current
        JOIN position po ON po.portfolio_version_id = pv.id
        JOIN security s  ON s.id = po.security_id
        WHERE p.id = %s AND s.ticker = %s
        LIMIT 1
        """,
        (portfolio_id, ticker.upper()),
    ).fetchone()
    return row is not None


def fund_detail(
    conn: Any,
    portfolio_id: str,
    ticker: str,
    *,
    as_of: date | None = None,
    limit: int = TOP_HOLDINGS,
) -> dict[str, Any] | None:
    """Everything the drill-down shows about one fund, or `None`.

    `None` for a portfolio this caller cannot see, a portfolio that does not
    hold this ticker, and a ticker that names no security. One answer for all
    three, deliberately -- see the module docstring.

    "Cannot see" now includes an advisor reaching a draft or an archived model.
    The gate is here rather than in the two routes above it, because this
    function is the single chokepoint both the HTML drill-down and the JSON
    sibling pass through, and a rule written twice is a rule that drifts.

    A fund with no stored composition still returns a payload. "Ramos has no
    holdings for this fund" is an answer the screen has to be able to give, and
    returning `None` for it would render identically to a refusal.
    """
    from ramos.pipeline import advisor as _advisor

    if not _advisor.advisor_may_open(conn, portfolio_id):
        return None

    ticker = (ticker or "").strip().upper()
    if not ticker or not _holds(conn, portfolio_id, ticker):
        return None

    security = conn.execute(
        """
        SELECT id, ticker, name, asset_type, issue_type, expense_ratio,
               sector_canonical
        FROM security WHERE ticker = %s
        """,
        (ticker,),
    ).fetchone()
    if security is None:
        return None

    profile = funds_store.fund_profiles(conn, [ticker]).get(ticker, {})
    role = funds_store.portfolio_roles(conn, [ticker]).get(ticker)
    snapshot = risk_store.preferred_snapshot(conn, ticker, as_of=as_of)
    history = risk_store.holdings_snapshots(conn, [ticker]).get(ticker, [])

    payload: dict[str, Any] = {
        "ticker": ticker,
        "name": profile.get("bloomberg_name") or security[2],
        "asset_type": security[3],
        "issue_type": security[4],
        # NOT a pure extraction of the expression this replaced, and the
        # difference is a correction. `is_fund_candidate(x) and x != "other"`
        # compared the RAW value against the literal while the candidate test
        # normalised, so `'OTHER'` and `' other '` reported `is_fund=True` --
        # a security nothing has typed, described to the screen as a confirmed
        # fund. Unreachable from the ingest, which writes one lowercase word,
        # and wrong in the direction that invents a claim.
        "is_fund": etf.is_confirmed_fund(security[3]),
        "sector_canonical": security[6],
        "portfolio_role": None if role is None else role["role"],
        "portfolio_role_note": None if role is None else role.get("note"),
        "expense_ratio": float(security[5]) if security[5] is not None else None,
        "expense_ratio_source": profile.get("expense_ratio_source"),
        "expense_ratio_field": profile.get("expense_ratio_field"),
        "expense_ratio_imported_at": profile.get("expense_ratio_at"),
        "profile": {
            key: profile.get(key)
            for key in funds_store.PROFILE_COLUMNS
            if profile.get(key) is not None
        },
        "profile_source": profile.get("source"),
        "profile_imported_at": profile.get("imported_at"),
        "holdings_as_of": None,
        "holdings_source": None,
        "holdings_imported_at": None,
        "holdings_count": 0,
        "top_holdings": [],
        "allocation": etf.allocation_slices([], limit=limit),
        "exposures": [],
        "coverage": None,
        "residual_weight": None,
        "unclassified_weight": 0.0,
        "available_as_of": [
            {"as_of": h["as_of"], "source": h["source"], "count": h["count"]}
            for h in history
        ],
        "note": None,
    }

    if snapshot is None:
        payload["note"] = (
            "Ramos holds no composition for this fund. It is included in the "
            "master Bloomberg workbook; the next refresh and import will fill it."
        )
        return payload

    rows = [
        etf.HoldingRow(
            # The row's IDENTITY, so `audit_weights`' duplicate check answers
            # "are two rows the same row" rather than "do two rows share a
            # ticker". Since migration 017 a ticker repeats legitimately -- a
            # fund holds a USD cash balance, a USD margin line and a USD
            # receivable -- and keying the check on it would report a healthy
            # fund as having duplicate constituents.
            key=str(c.get("uid") or c["key"]),
            name=c["name"],
            # Display is unchanged and still comes from the ticker.
            ticker=c["key"] if c.get("name") != c["key"] else None,
            id_bb=c.get("id_bb"),
            weight=c["weight"],
            position=c.get("position"),
            market_value=c.get("market_value"),
            maturity=c.get("maturity"),
            asset_class=c.get("asset_class"),
            security_type=c.get("security_type"),
            security_type2=c.get("security_type2"),
            gics_sector=c.get("gics_sector"),
            bics_sector=c.get("bics_sector"),
            country=c.get("country"),
            currency=c.get("currency"),
        )
        for c in snapshot["constituents"]
    ]

    audit = etf.audit_weights(rows)
    exposures = etf.exposure_totals(rows)
    unclassified = next(
        (w for bucket, w in exposures if bucket is etf.Exposure.UNCLASSIFIED), 0.0
    )

    payload |= {
        "holdings_as_of": snapshot["as_of"],
        "holdings_source": snapshot["source"],
        "holdings_imported_at": snapshot["imported_at"],
        "holdings_count": len(rows),
        "top_holdings": [
            {
                "key": r.key,
                "name": r.name,
                "ticker": r.ticker,
                "id_bb": r.id_bb,
                "weight": r.weight,
                "maturity": r.maturity,
                "exposure": r.exposure.value,
                "gics_sector": r.gics_sector,
                # BICS travels BESIDE gics, never merged into it. The detail
                # screen falls back to it for a constituent Bloomberg gives no
                # GICS -- a Treasury bill has no equity sector and BICS says
                # `Government` -- and a reader must be able to tell which
                # taxonomy answered.
                "bics_sector": r.bics_sector,
                "country": r.country,
            }
            for r in etf.top_holdings(rows, limit)
        ],
        # THE CHART'S OWN DATA, BUILT FROM THE ROWS ABOVE IT. Not a second
        # read, not a second snapshot, not a second ranking -- the same
        # `rows` list, ranked by the same `top_holdings` call the table's own
        # entry uses, with the remainder taken from the same `audit_weights`
        # total that `coverage` is. A chart and a table that disagree about a
        # composition is the failure this placement makes unreachable: there
        # is one list and it is here.
        "allocation": etf.allocation_slices(rows, limit=limit),
        "exposures": [
            {"bucket": bucket.value, "weight": weight} for bucket, weight in exposures
        ],
        # What the snapshot actually accounts for. Reported rather than scaled:
        # renormalising to 100% asserts that whatever is missing resembles what
        # is present, which is the claim `residual_weight` exists to avoid.
        "coverage": audit.total,
        "residual_weight": snapshot["residual_weight"],
        "unclassified_weight": unclassified,
        "weight_problems": list(audit.problems),
    }
    return payload


def fund_roles_for(conn: Any, tickers: list[str]) -> dict[str, str]:
    """Each named security's product label, for a holdings table.

    One query for the whole table. A per-row lookup would be twenty-four round
    trips to render one screen, and the screen already has the ticker list.
    """
    return {
        ticker: record["role"]
        for ticker, record in funds_store.portfolio_roles(conn, tickers).items()
    }


def fund_identities_for(conn: Any, tickers: list[str]) -> frozenset[str]:
    """Which of these securities may offer the fund-composition drill-down.

    **THE ONE STRUCTURAL FUND TEST EVERY HOLDINGS TABLE ASKS**, and the
    reason it exists is that there were two and they disagreed. The portfolio
    manager's surfaces reached `classification_cell` with a model id for any
    held security, so a security carrying one of the firm's product labels
    linked on the strength of THAT LABEL; the advisor's sheet reached it only
    for `etf.is_confirmed_fund`, which is `asset_type IN ('etf','fund')`. For
    the firm's own EGG* funds -- `asset_type='other'`, nothing authoritative
    having typed them -- the first said yes and the second said no, so one
    role could open a composition the other could not see a way into.

    A display label is not evidence of anything structural. The words in
    `deliverables.classification` are the firm's own marketing names, they
    are editable, and gating navigation on one means a security becomes
    drillable the moment somebody names it. (Those five strings live in that
    module and nowhere else -- `test_pm_classifications` sweeps the package
    for a second copy -- so this paragraph deliberately quotes none of them.)
    So eligibility is the union of two facts that are BOTH about the security:

    - a vendor typed it as a fund (`etf.is_confirmed_fund`), which is what
      SPY, NVDY and CLIP have and what has always been enough; or
    - Ramos has stored a composition for it, which is what the EGG* funds
      have and is the only evidence available for a security no vendor typed.

    Either is sufficient and neither is a label. **The second is BOUNDED, and
    the bound is not a detail:** stored composition counts only for a security
    whose own `asset_type` is still a fund candidate, and only for a snapshot
    that has constituents in it. A security the vendor has affirmatively typed
    as something else keeps its old snapshot -- nothing here ever deletes one
    -- and must not keep the fund identity with it. Evidence may settle a
    question nobody answered; it may not overrule an answer. An ordinary equity has
    neither, which is what stops every holding becoming a link.

    One query for the whole table, like `fund_roles_for` beside it. The
    `asset_type` half needs no query at all -- every caller is already
    holding that value for other columns -- so this reads only the half that
    cannot be answered from what is in hand.

    **THIS AUTHORIZES NOTHING.** It decides whether a link is drawn.
    `fund_detail` re-checks the portfolio, the current version and the
    holding server-side for every request, so a caller who forges the URL
    gets the same 404 they always did.
    """
    try:
        # The candidate vocabulary is passed DOWN, not read up: `db/` is a
        # store and which asset types may be a fund is policy. One
        # definition either way -- `etf.FUND_CANDIDATE_TYPES` -- and the
        # store never reaches into the Bloomberg domain to find it.
        return funds_store.tickers_with_composition(
            conn, tickers, sorted(etf.FUND_CANDIDATE_TYPES)
        )
    except Exception:  # noqa: BLE001 - links, never the table
        # A plain ticker is a correct ticker, so this fails closed.
        #
        # WHAT IT COSTS, STATED ACCURATELY. A reader loses the drill-down on
        # funds no vendor typed, and sees them as flat text with no marker --
        # so on this path a FAILURE and an ABSENCE look the same to them,
        # which is a real limitation and is recorded rather than glossed. A
        # confirmed fund keeps its link, because that half of the rule is
        # answered from `asset_type` without reaching the database at all.
        #
        # What it does NOT cost, and the first draft of this comment was
        # wrong about: anything else on the connection. The read runs inside
        # a savepoint (`tickers_with_composition`), so a failure here is
        # rolled back locally and the caller's transaction is still usable.
        # Without that, swallowing the error left every later statement on
        # that connection raising, and the advisor sheet lost all of its
        # links, its freshness chip and more besides -- each failure caught
        # somewhere else and logged as something unrelated.
        log.exception("funds: could not resolve stored compositions")
        return frozenset()

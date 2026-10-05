"""Persistence for portfolios.

Separate from `repository.py`, which serves the data spine and is written around
idempotent re-ingestion. Portfolios are user-authored, so the rules are different: edits
are deliberate, history matters, and a save must never half-apply.

Two decisions worth stating, because both are easy to get wrong and expensive to fix
once data exists:

**Versions are immutable; the portfolio row is a pointer.** Editing holdings writes a
new `portfolio_version` and moves the `is_current` flag. Nothing rewrites a version in
place. That is what makes "duplicate to test an alternative" and "compare against what
this was last quarter" possible at all, and the partial unique index
`portfolio_one_current_idx` enforces that exactly one version is current.

**Positions are replaced wholesale, inside the same transaction as the new version.**
Diffing rows would be more elegant and would leave the table inconsistent the moment any
single statement failed.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from typing import Any
from uuid import UUID

from ramos.portfolio.cash import CashUnit
from ramos.portfolio.types import (
    ConstructionMode,
    Holding,
    PortfolioDraft,
    PortfolioStatus,
    RebalancePolicy,
    SecurityFacts,
    Side,
)

log = logging.getLogger(__name__)

#: The account every pre-Phase-8 row was created under. It survives as a fallback
#: for work that legitimately runs outside a request — an ingest job, a migration,
#: a CLI — and as the owner of the data those phases produced.
DEFAULT_USER_EMAIL = "local@ramos.dev"
DEFAULT_USER_NAME = "Local"


def current_user_id(conn: Any) -> UUID:
    """Who is acting: the signed-in user, or the local account outside a request.

    This replaced `ensure_default_user`, which returned one hard-coded account to
    every caller because until Phase 8 there was only one. Twenty-four call sites
    asked that function "who is this", and rewiring the answer here rewires all of
    them at once — which is the only way a change of that shape can be made
    without one site being missed.

    **This is provenance, not authorization.** The value is written into
    `user_id` columns so a record says who made it. What a caller may *do* is
    decided by `platform.policy`, and which rows they can see is decided by the
    tenant scope on the connection. Neither consults this.

    Outside a request there is no principal, and the local account is returned —
    a job has to attribute its work to somebody, and inventing a NULL owner would
    break the foreign keys that have held since Phase 0.
    """
    from ramos.platform.context import current_principal

    who = current_principal()
    if who is not None:
        return UUID(str(who.user_id))
    return ensure_local_account(conn)


def ensure_local_account(conn: Any) -> UUID:
    """Get or create the account jobs and migrations attribute their work to."""
    row = conn.execute(
        """
        INSERT INTO app_user (email, name) VALUES (%s, %s)
        ON CONFLICT (email) DO UPDATE SET name = COALESCE(app_user.name, EXCLUDED.name)
        RETURNING id
        """,
        (DEFAULT_USER_EMAIL, DEFAULT_USER_NAME),
    ).fetchone()
    return row[0]


# --------------------------------------------------------------------- reads


def security_facts(conn: Any, tickers: Iterable[str]) -> dict[str, SecurityFacts]:
    """Look up everything validation and valuation need, in one query.

    This is the only bridge between the database and the pure portfolio layer. Doing it
    here — rather than letting validation reach for a connection — is what keeps
    `portfolio.validation` callable from a keystroke handler, a test or an agent.

    Tickers absent from the result are absent from the database, which the caller
    reports as an unknown symbol rather than a missing price.
    """
    wanted = sorted({t.strip().upper() for t in tickers if t and t.strip()})
    if not wanted:
        return {}

    rows = conn.execute(
        """
        SELECT s.ticker, s.id, s.name, s.sector_canonical, s.asset_type,
               s.ipo_date,
               b.close, b.day,
               agg.first_day, agg.last_day,
               c.basis
        FROM security s
        LEFT JOIN LATERAL (
            SELECT min(day) AS first_day, max(day) AS last_day
            FROM price_bar WHERE security_id = s.id AND session = 'r'
        ) agg ON true
        LEFT JOIN LATERAL (
            SELECT close, day FROM price_bar
            WHERE security_id = s.id AND session = 'r'
            ORDER BY day DESC LIMIT 1
        ) b ON true
        LEFT JOIN LATERAL (
            SELECT basis FROM adjustment_classification
            WHERE security_id = s.id
            ORDER BY computed_at DESC LIMIT 1
        ) c ON true
        WHERE s.ticker = ANY(%s)
        """,
        (wanted,),
    ).fetchall()

    return {
        r[0]: SecurityFacts(
            ticker=r[0],
            known=True,
            security_id=str(r[1]),
            name=r[2],
            sector=r[3],
            asset_type=r[4],
            ipo_date=r[5],
            price=float(r[6]) if r[6] is not None else None,
            price_day=r[7],
            first_day=r[8],
            last_day=r[9],
            adjustment_basis=r[10],
        )
        for r in rows
    }


def search_securities(conn: Any, query: str, *, limit: int = 12) -> list[dict[str, Any]]:
    """Ticker autocomplete.

    Ranks exact symbol first, then symbol prefix, then name match, because someone
    typing "AA" wants AA before AAAU and both before "Alcoa Corporation" matched on its
    name. Only securities with stored bars are offered: suggesting a symbol the builder
    would then reject as unanalyzable is a worse experience than not offering it.
    """
    text = (query or "").strip()
    if not text:
        return []
    upper = text.upper()

    rows = conn.execute(
        """
        SELECT s.ticker, s.name, s.sector_canonical, s.asset_type, agg.bars
        FROM security s
        JOIN LATERAL (
            SELECT count(*) AS bars FROM price_bar
            WHERE security_id = s.id AND session = 'r'
        ) agg ON agg.bars > 0
        WHERE s.ticker = %(exact)s
           OR s.ticker LIKE %(prefix)s
           OR s.name ILIKE %(contains)s
        ORDER BY (s.ticker = %(exact)s) DESC,
                 (s.ticker LIKE %(prefix)s) DESC,
                 s.ticker
        LIMIT %(limit)s
        """,
        {
            "exact": upper,
            "prefix": f"{upper}%",
            "contains": f"%{text}%",
            "limit": limit,
        },
    ).fetchall()

    return [
        {
            "ticker": r[0],
            "name": r[1],
            "sector": r[2],
            "asset_type": r[3],
            "bars": r[4],
        }
        for r in rows
    ]


def list_portfolios(
    conn: Any,
    user_id: UUID | None = None,
    *,
    include_archived: bool = False,
    status: str | None = None,
) -> list[dict]:
    """Portfolio summaries for a list screen: name, size, version, last edit.

    **Scoped to the workspace, not to one person.** Before Phase 8 this filtered on
    `user_id`, which was the only ownership there was. A portfolio now belongs to a
    tenant, and every member of that tenant is meant to see it — filtering by the
    signed-in user would hide a colleague's book from an admin looking at their own
    workspace, which is not a security boundary but a missing feature dressed as
    one. The tenant filter is applied by the row-level policy on `portfolio`, so
    it is on this query whether or not this query remembers it.

    `user_id` is kept, optional, for the one case that still wants it: showing a
    single person's own work. Passing `None` — what every screen does — means
    "everything in this workspace".

    `status` filters the Phase 9 lifecycle axis: `'active'`, `'draft'`, or `None`
    for both. It is deliberately separate from `include_archived`, which filters
    the retirement axis. A caller asking for drafts is not thereby asking for
    retired drafts.
    """
    rows = conn.execute(
        """
        SELECT p.id, p.name, p.description, p.construction_mode, p.rebalance_policy,
               p.basis, p.is_archived, p.updated_at, p.tags,
               v.version_no, v.id,
               (SELECT count(*) FROM position WHERE portfolio_version_id = v.id),
               (SELECT count(*) FROM portfolio_version WHERE portfolio_id = p.id),
               p.status, p.created_at
        FROM portfolio p
        LEFT JOIN portfolio_version v ON v.portfolio_id = p.id AND v.is_current
        WHERE (%s::uuid IS NULL OR p.user_id = %s::uuid)
          AND (%s OR NOT p.is_archived)
          AND (%s::text IS NULL OR p.status = %s::text)
        ORDER BY p.updated_at DESC
        """,
        (user_id, user_id, include_archived, status, status),
    ).fetchall()

    return [
        {
            "id": str(r[0]),
            "name": r[1],
            "description": r[2],
            "construction_mode": r[3],
            "rebalance_policy": r[4],
            "basis": r[5],
            "is_archived": r[6],
            "updated_at": r[7].isoformat() if r[7] else None,
            "tags": list(r[8] or []),
            "version_no": r[9],
            "version_id": str(r[10]) if r[10] else None,
            "holdings": r[11] or 0,
            "versions": r[12] or 0,
            "status": r[13],
            "created_at": r[14].isoformat() if r[14] else None,
        }
        for r in rows
    ]


def get_portfolio(conn: Any, portfolio_id: UUID | str, *, version_no: int | None = None) -> dict | None:
    """One portfolio with the holdings of its current (or a named) version."""
    row = conn.execute(
        """
        SELECT p.id, p.name, p.description, p.construction_mode, p.rebalance_policy,
               p.rebalance_threshold_bps, p.base_currency, p.basis, p.tags,
               p.is_archived, p.created_at, p.updated_at, p.user_id, p.status,
               p.risk_score_min, p.risk_score_max
        FROM portfolio p WHERE p.id = %s
        """,
        (portfolio_id,),
    ).fetchone()
    if row is None:
        return None

    if version_no is None:
        version = conn.execute(
            """
            SELECT id, version_no, label, note, created_at
            FROM portfolio_version WHERE portfolio_id = %s AND is_current
            """,
            (portfolio_id,),
        ).fetchone()
    else:
        version = conn.execute(
            """
            SELECT id, version_no, label, note, created_at
            FROM portfolio_version WHERE portfolio_id = %s AND version_no = %s
            """,
            (portfolio_id, version_no),
        ).fetchone()
    if version is None:
        return None

    positions = conn.execute(
        """
        SELECT s.ticker, po.target_weight, po.quantity, po.cost_basis_per_share,
               po.entry_date, po.side, po.asset_class_override, po.notes
        FROM position po
        JOIN security s ON s.id = po.security_id
        WHERE po.portfolio_version_id = %s
        ORDER BY po.target_weight DESC NULLS LAST, s.ticker
        """,
        (version[0],),
    ).fetchall()

    cash = conn.execute(
        "SELECT amount, amount_unit FROM cash_position "
        "WHERE portfolio_version_id = %s AND currency = %s",
        (version[0], row[6]),
    ).fetchone()

    return {
        "id": str(row[0]),
        "user_id": row[12],
        "name": row[1],
        "description": row[2],
        "construction_mode": row[3],
        "rebalance_policy": row[4],
        "rebalance_threshold_bps": row[5],
        "base_currency": row[6],
        "basis": row[7],
        "tags": list(row[8] or []),
        "is_archived": row[9],
        "status": row[13],
        # The PM's own risk classification. Read here so the builder can show
        # a model's current range in the form that edits it -- a two-field
        # input that opens blank on a classified model invites somebody to
        # save it away by not retyping it.
        "risk_score_min": None if row[14] is None else int(row[14]),
        "risk_score_max": None if row[15] is None else int(row[15]),
        "created_at": row[10].isoformat() if row[10] else None,
        "updated_at": row[11].isoformat() if row[11] else None,
        "version_id": str(version[0]),
        "version_no": version[1],
        "version_label": version[2],
        "version_note": version[3],
        "cash": float(cash[0]) if cash else 0.0,
        "cash_unit": (cash[1] if cash else None),
        "holdings": [
            {
                "ticker": p[0],
                "target_weight": float(p[1]) if p[1] is not None else None,
                "quantity": float(p[2]) if p[2] is not None else None,
                "cost_basis_per_share": float(p[3]) if p[3] is not None else None,
                "entry_date": p[4].isoformat() if p[4] else None,
                "side": p[5],
                "asset_class_override": p[6],
                "notes": p[7],
            }
            for p in positions
        ],
    }


def list_versions(conn: Any, portfolio_id: UUID | str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT v.version_no, v.label, v.note, v.created_at, v.is_current,
               (SELECT count(*) FROM position WHERE portfolio_version_id = v.id)
        FROM portfolio_version v
        WHERE v.portfolio_id = %s
        ORDER BY v.version_no DESC
        """,
        (portfolio_id,),
    ).fetchall()
    return [
        {
            "version_no": r[0],
            "label": r[1],
            "note": r[2],
            "created_at": r[3].isoformat() if r[3] else None,
            "is_current": r[4],
            "holdings": r[5],
        }
        for r in rows
    ]


def as_draft(record: dict) -> PortfolioDraft:
    """Rehydrate a stored portfolio into the pure draft type.

    The API and UI validate what was loaded using exactly the same code path that
    validates what is being typed, so a portfolio cannot be valid on save and invalid on
    reload.
    """
    stored_cash = float(record.get("cash", 0.0) or 0.0)
    raw_unit = record.get("cash_unit")
    # Read verbatim, never inferred. A row with no unit predates migration 019 and
    # is a currency amount by construction -- `save_version` was the only writer
    # and it only ever wrote `draft.cash`. An unrecognised unit is treated the same
    # way rather than guessed at, because the CHECK constraint makes one impossible
    # and a silent re-reading of a client's cash is the failure this column exists
    # to prevent.
    stored_unit = CashUnit.WEIGHT if raw_unit == CashUnit.WEIGHT.value else CashUnit.CURRENCY

    return PortfolioDraft(
        name=record["name"],
        description=record.get("description"),
        construction_mode=ConstructionMode(record["construction_mode"]),
        rebalance_policy=RebalancePolicy(record["rebalance_policy"]),
        rebalance_threshold_bps=record.get("rebalance_threshold_bps"),
        base_currency=record.get("base_currency", "USD"),
        cash=0.0 if stored_unit is CashUnit.WEIGHT else stored_cash,
        cash_weight=stored_cash if stored_unit is CashUnit.WEIGHT else None,
        tags=tuple(record.get("tags") or ()),
        holdings=tuple(
            Holding(
                ticker=h["ticker"],
                target_weight=h.get("target_weight"),
                quantity=h.get("quantity"),
                cost_basis_per_share=h.get("cost_basis_per_share"),
                side=Side(h.get("side", "long")),
                asset_class_override=h.get("asset_class_override"),
                notes=h.get("notes"),
            )
            for h in record.get("holdings", [])
        ),
    )


# -------------------------------------------------------------------- writes


class UnknownTickerError(ValueError):
    """Raised when a save names a security that is not in the database.

    A hard failure on purpose. Auto-creating a stub row would let a typo become a
    permanent security with no price history, which then quietly poisons every
    portfolio it is added to.
    """

    def __init__(self, tickers: Sequence[str]) -> None:
        self.tickers = tuple(tickers)
        super().__init__(f"unknown securities: {', '.join(self.tickers)}")


def _check_status(status: str) -> None:
    """One gate, so the two writers cannot disagree about what a status is.

    The CHECK constraint would refuse a bad value anyway, but a `ValueError` names
    the problem where the caller can see it rather than surfacing as a database
    error two layers up.
    """
    if status not in {s.value for s in PortfolioStatus}:
        raise ValueError(f"unknown portfolio status {status!r}")


def create_portfolio(
    conn: Any,
    user_id: UUID,
    draft: PortfolioDraft,
    *,
    status: str = PortfolioStatus.ACTIVE.value,
    risk_score_min: int | None = None,
    risk_score_max: int | None = None,
) -> UUID:
    """Create a portfolio and its first version.

    Resolves the securities before writing anything. `save_version` would catch an
    unknown ticker anyway, but by then the portfolio row exists, and a caller that
    handles the exception without rolling back is left with a portfolio that has no
    version — a shape nothing else in the code expects. Failing before the first insert
    makes that unreachable rather than merely unlikely.

    `status` is the Phase 9 lifecycle axis and defaults to `'active'`, which is what
    every caller written before Phase 9 means. The browser builder passes `'draft'`
    explicitly: a model somebody is still typing into is not yet in use. The JSON
    API keeps the default, because `POST /api/portfolios` is a published contract
    whose callers never asked for a lifecycle and must not acquire one silently.

    `risk_score_min`/`risk_score_max` are the PM's own risk classification and
    default to `None` for the same reason `status` defaults to `'active'`: the
    browser builder asks for them and passes them, and `POST /api/portfolios`
    -- a published contract whose callers have never heard of this axis --
    keeps the default and creates an unclassified model. Unclassified is a
    real, renderable state, so that costs the JSON caller nothing and invents
    nothing on their behalf. Validated by
    `alignment.modelscale.parse_risk_range` before it reaches here; the
    `pf_risk_range` CHECK is the backstop.
    """
    _check_status(status)
    _resolve_security_ids(conn, draft.tickers)
    row = conn.execute(
        """
        INSERT INTO portfolio (
            user_id, name, description, construction_mode,
            rebalance_policy, rebalance_threshold_bps, base_currency, tags, status,
            risk_score_min, risk_score_max
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
        """,
        (
            user_id,
            draft.name.strip(),
            draft.description,
            draft.construction_mode.value,
            draft.rebalance_policy.value,
            draft.rebalance_threshold_bps,
            draft.base_currency,
            list(draft.tags),
            status,
            risk_score_min,
            risk_score_max,
        ),
    ).fetchone()
    portfolio_id = row[0]
    save_version(conn, portfolio_id, draft, user_id=user_id, label="initial")
    return portfolio_id


def update_portfolio_meta(conn: Any, portfolio_id: UUID | str, draft: PortfolioDraft) -> None:
    """Update the fields that live on the portfolio rather than on a version."""
    conn.execute(
        """
        UPDATE portfolio SET
            name = %s, description = %s, construction_mode = %s,
            rebalance_policy = %s, rebalance_threshold_bps = %s,
            base_currency = %s, tags = %s, updated_at = now()
        WHERE id = %s
        """,
        (
            draft.name.strip(),
            draft.description,
            draft.construction_mode.value,
            draft.rebalance_policy.value,
            draft.rebalance_threshold_bps,
            draft.base_currency,
            list(draft.tags),
            portfolio_id,
        ),
    )


def save_version(
    conn: Any,
    portfolio_id: UUID | str,
    draft: PortfolioDraft,
    *,
    user_id: UUID | None = None,
    label: str | None = None,
    note: str | None = None,
) -> UUID:
    """Write the holdings as a new current version.

    Never mutates an existing version. The previous one stays exactly as it was, which
    is what makes the version history trustworthy enough to compare against.
    """
    ids = _resolve_security_ids(conn, draft.tickers)

    next_no = conn.execute(
        "SELECT coalesce(max(version_no), 0) + 1 FROM portfolio_version WHERE portfolio_id = %s",
        (portfolio_id,),
    ).fetchone()[0]

    # Clear the flag before inserting the new current row: the partial unique index
    # permits only one, so the order matters.
    conn.execute(
        "UPDATE portfolio_version SET is_current = false WHERE portfolio_id = %s AND is_current",
        (portfolio_id,),
    )

    version_id = conn.execute(
        """
        INSERT INTO portfolio_version (portfolio_id, version_no, label, note, created_by, is_current)
        VALUES (%s,%s,%s,%s,%s,true)
        RETURNING id
        """,
        (portfolio_id, next_no, label, note, user_id),
    ).fetchone()[0]

    for h in draft.holdings:
        conn.execute(
            """
            INSERT INTO position (
                portfolio_version_id, security_id, target_weight, quantity,
                cost_basis_per_share, entry_date, side, asset_class_override, notes
            )
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                version_id,
                ids[h.ticker],
                h.target_weight,
                h.quantity,
                h.cost_basis_per_share,
                h.entry_date,
                h.side.value,
                h.asset_class_override,
                h.notes,
            ),
        )

    # Exactly one of the two cash statements is written, with the unit it is in.
    # Validation refuses a draft that carries both, so there is no arrangement in
    # which a weight and an amount could be stored for one version.
    if draft.cash_weight is not None:
        cash_amount, cash_unit = draft.cash_weight, CashUnit.WEIGHT
    else:
        cash_amount, cash_unit = draft.cash, CashUnit.CURRENCY

    if cash_amount or cash_unit is CashUnit.WEIGHT:
        conn.execute(
            """
            INSERT INTO cash_position (portfolio_version_id, currency, amount, amount_unit)
            VALUES (%s,%s,%s,%s)
            ON CONFLICT (portfolio_version_id, currency) DO UPDATE
                SET amount = EXCLUDED.amount, amount_unit = EXCLUDED.amount_unit
            """,
            (version_id, draft.base_currency, cash_amount, cash_unit.value),
        )

    conn.execute("UPDATE portfolio SET updated_at = now() WHERE id = %s", (portfolio_id,))
    return version_id


def duplicate_portfolio(
    conn: Any, portfolio_id: UUID | str, *, new_name: str | None = None
) -> UUID | None:
    """Copy a portfolio and its current holdings into a new portfolio.

    The point of the feature is testing an alternative, so the copy starts from the
    current version only and gets a fresh version history. Carrying the original's
    versions across would make the copy's history a lie about edits that never happened
    to it.
    """
    record = get_portfolio(conn, portfolio_id)
    if record is None:
        return None

    draft = as_draft(record)
    name = (new_name or f"{record['name']} (copy)").strip()
    copy = PortfolioDraft(
        name=name,
        description=draft.description,
        construction_mode=draft.construction_mode,
        rebalance_policy=draft.rebalance_policy,
        rebalance_threshold_bps=draft.rebalance_threshold_bps,
        base_currency=draft.base_currency,
        cash=draft.cash,
        # Copied explicitly, because `as_draft` zeroes `cash` for a weight-unit row:
        # without this a duplicated 20%-cash model came back with no cash at all and
        # an 80% weight total, which looks like a book somebody typed wrong.
        cash_weight=draft.cash_weight,
        tags=draft.tags,
        holdings=draft.holdings,
    )
    return create_portfolio(conn, record["user_id"], copy)


def restore_version(conn: Any, portfolio_id: UUID | str, version_no: int) -> UUID | None:
    """Bring an old version's holdings back as a new current version.

    Deliberately additive rather than moving the `is_current` pointer backwards: the
    edits made since stay in the history, and the restore is itself a recorded event.
    """
    record = get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        return None
    return save_version(
        conn,
        portfolio_id,
        as_draft(record),
        label=f"restored v{version_no}",
        note=f"Holdings restored from version {version_no}.",
    )


def set_status(conn: Any, portfolio_id: UUID | str, status: str) -> None:
    """Move a model between Draft and Active.

    The one write on the Phase 9 lifecycle axis. It touches `portfolio.status` and
    nothing else — no version is written, no `is_current` flag moves, and no stored
    analytical result is invalidated, because status is not an input to any of them.

    The value is checked here rather than trusted from a form. The CHECK constraint
    would refuse a bad one anyway, but a `ValueError` names the problem where the
    caller can see it instead of surfacing as a database error two layers up.
    """
    _check_status(status)
    conn.execute(
        "UPDATE portfolio SET status = %s, updated_at = now() WHERE id = %s",
        (status, portfolio_id),
    )


def set_archived(conn: Any, portfolio_id: UUID | str, archived: bool) -> None:
    conn.execute(
        "UPDATE portfolio SET is_archived = %s, updated_at = now() WHERE id = %s",
        (archived, portfolio_id),
    )


#: What a hard delete takes with it, read off the live foreign keys rather than
#: from the migrations -- which disagree with each other on two of these, and the
#: catalogue is what Postgres will actually do.
#:
#: Each entry is (label, table, column), and the split is the thing worth
#: knowing: the analytical record is destroyed and the client deliverables are
#: kept, detached. A reader who assumes "delete removes everything" is wrong in
#: one direction and a reader who assumes "delete is safe" is wrong in the other.
DELETE_CASCADES: tuple[tuple[str, str, str], ...] = (
    ("versions", "portfolio_version", "portfolio_id"),
    ("analysis snapshots", "analysis_run", "portfolio_id"),
    ("monitor evaluations", "monitor_evaluation", "portfolio_id"),
    ("option positions", "option_position", "portfolio_id"),
    ("refresh runs", "data_refresh", "portfolio_id"),
    ("activity entries", "activity_event", "portfolio_id"),
)

#: Rows a delete keeps and detaches: their `portfolio_id` becomes `NULL`.
#:
#: `report` is the one that matters. Phase 7's guarantee is that a figure quoted
#: in March still reads the same in September, and it survives here -- the stored
#: results are self-contained, so the numbers in an old report do not move when
#: the model behind it goes. What is lost is the *link*: the report no longer
#: knows which model it describes.
DELETE_DETACHES: tuple[tuple[str, str, str], ...] = (
    ("reports", "report", "portfolio_id"),
    ("goal projections", "goal_plan", "portfolio_id"),
)


def deletion_impact(conn: Any, portfolio_id: UUID | str) -> dict[str, Any]:
    """What deleting this model would destroy, and what it would only detach.

    Counted rather than described, because the counts are what make the decision:
    "this will delete 124 snapshots" is a different sentence from "this will
    delete some analysis", and a confirmation that does not name a number is one
    people learn to click through.

    A table this database does not have counts as zero rather than raising. The
    schema has grown by migration across nine phases and a deployment mid-upgrade
    is a real state; a confirmation screen that 500s is worse than one whose count
    is short, and the delete itself is the database's own cascade either way.
    """
    destroyed: list[tuple[str, int]] = []
    detached: list[tuple[str, int]] = []
    for group, out in ((DELETE_CASCADES, destroyed), (DELETE_DETACHES, detached)):
        for label, table, column in group:
            try:
                with conn.transaction():
                    row = conn.execute(
                        f"SELECT count(*) FROM {table} WHERE {column} = %s",
                        (portfolio_id,),
                    ).fetchone()
            except Exception:  # noqa: BLE001 - a missing table is not a failure
                continue
            count = int(row[0]) if row else 0
            if count:
                out.append((label, count))
    return {"destroyed": tuple(destroyed), "detached": tuple(detached)}


def delete_portfolio(conn: Any, portfolio_id: UUID | str) -> None:
    """Hard delete, and it takes more than this used to say.

    The old docstring read "Versions, positions and cash cascade", which is true
    and is a third of the story. `DELETE_CASCADES` and `DELETE_DETACHES` above
    are the full list, read off the live foreign keys: the analytical record goes
    -- versions, positions, transactions, analysis snapshots, monitor
    evaluations, option positions, refresh runs, activity -- and the client
    deliverables stay, detached, because `report` and `goal_plan` are `ON DELETE
    SET NULL`.

    Irreversible. There is no soft-delete column, no recycle bin and no backup in
    this application, which is why `is_archived` exists and why the screen offers
    it first.
    """
    conn.execute("DELETE FROM portfolio WHERE id = %s", (portfolio_id,))


def _resolve_security_ids(conn: Any, tickers: Sequence[str]) -> dict[str, UUID]:
    wanted = sorted({t.upper() for t in tickers})
    if not wanted:
        return {}
    rows = conn.execute(
        "SELECT ticker, id FROM security WHERE ticker = ANY(%s)", (wanted,)
    ).fetchall()
    found = {r[0]: r[1] for r in rows}
    missing = [t for t in wanted if t not in found]
    if missing:
        raise UnknownTickerError(missing)
    return found


def names_for(conn: Any, portfolio_ids: Sequence[str]) -> dict[str, str]:
    """`{portfolio_id: name}` for several portfolios, in one query.

    The Models page needs every row's name to resolve its strategic model, and
    one query per row is the N+1 this exists to avoid. Tenant scope comes from
    row-level security on `portfolio`, so an id belonging to another workspace
    is simply absent from the result rather than raising -- which is the same
    thing "no such portfolio" already means everywhere else in this module.
    """
    wanted = [str(p) for p in portfolio_ids if p]
    if not wanted:
        return {}
    rows = conn.execute(
        "SELECT id, name FROM portfolio WHERE id = ANY(%s::uuid[])", (wanted,)
    ).fetchall()
    return {str(r[0]): str(r[1]) for r in rows}


def risk_ranges_for(
    conn: Any, portfolio_ids: Sequence[str]
) -> dict[str, tuple[int | None, int | None]]:
    """`{portfolio_id: (min, max)}` for several models, in one query.

    The PM-entered risk classification, batched for the Models list exactly as
    `names_for` batches names -- one query for the page rather than the N+1 a
    per-row read would be.

    **Integers out, not a `RiskRange`.** This module speaks SQL and
    `alignment.modelscale` decides what a pair of integers means; importing the
    domain type here would put the axis's own vocabulary behind a database
    call and give `db/` an opinion about a scale. `pipeline.modelrisk` does
    that conversion, once.

    An id absent from the result is a portfolio this connection cannot see --
    row-level security on `portfolio` again -- which is the same thing "no such
    portfolio" means everywhere else in this module. A row present with
    `(None, None)` is a real, different answer: the model exists and nobody has
    classified it.
    """
    wanted = [str(p) for p in portfolio_ids if p]
    if not wanted:
        return {}
    rows = conn.execute(
        """
        SELECT id, risk_score_min, risk_score_max
        FROM portfolio WHERE id = ANY(%s::uuid[])
        """,
        (wanted,),
    ).fetchall()
    return {
        str(r[0]): (
            None if r[1] is None else int(r[1]),
            None if r[2] is None else int(r[2]),
        )
        for r in rows
    }


def set_risk_range(
    conn: Any,
    portfolio_id: UUID | str,
    low: int | None,
    high: int | None,
) -> None:
    """Write a model's PM-entered risk classification, or clear it.

    Portfolio-level and version-free, for the reasons migration 018 sets out:
    no version is created, `is_current` does not move, and no stored
    analytical result is invalidated, because the range is not an input to any
    of them. It is the same shape of write `set_status` is.

    `None, None` clears the classification back to "nobody has decided". Both
    or neither -- a half-set pair is refused by `pf_risk_range` in the
    database, so a caller that passes one bound gets an integrity error rather
    than a row nothing can render.

    **Validation is NOT here.** `alignment.modelscale.parse_risk_range` owns it
    and the handler calls it before this, so a refusal reaches the PM as a
    sentence on the form rather than as a constraint violation. The CHECK is
    the backstop for a path that forgets, not the first line of defence.
    """
    conn.execute(
        """
        UPDATE portfolio SET risk_score_min = %s, risk_score_max = %s,
               updated_at = now()
        WHERE id = %s
        """,
        (low, high, portfolio_id),
    )


def current_position_tickers(conn: Any, portfolio_id: Any) -> set[str]:
    """Tickers held by a portfolio's CURRENT version, upper-cased.

    **The same join `pipeline.funds._holds` authorizes with**, batched. That is
    the point of it: the Holdings tab offers a fund-detail link, and the
    drill-down refuses anything this set does not contain. Deriving the offer
    from a different definition of "held" is how a screen comes to promise a
    destination that answers 404 -- a ticker typed into the builder and not yet
    saved resolves to a real security and is not a position.

    The CURRENT version specifically, not the one being viewed. A fund that was
    in version 3 and is not in version 5 cannot be drilled into either, and
    `_holds` is what decides that.

    Tenant scope comes from row-level security on `portfolio`, so a portfolio
    in another workspace yields the empty set rather than raising -- the same
    thing "no such portfolio" means everywhere else in this module.
    """
    if not portfolio_id:
        return set()
    rows = conn.execute(
        """
        SELECT s.ticker
        FROM portfolio p
        JOIN portfolio_version pv ON pv.portfolio_id = p.id AND pv.is_current
        JOIN position po ON po.portfolio_version_id = pv.id
        JOIN security s ON s.id = po.security_id
        WHERE p.id = %s
        """,
        (str(portfolio_id),),
    ).fetchall()
    return {str(r[0]).upper() for r in rows}

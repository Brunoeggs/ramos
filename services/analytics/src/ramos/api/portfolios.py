"""Portfolio HTTP API.

The contract. Everything the builder screen can do is expressed here first, so a web
app, a script or an agent has the same capabilities as the bundled UI rather than the
UI being privileged.

No arithmetic lives in this module: it parses requests, calls `ramos.portfolio` and
`ramos.pipeline`, and serializes. If a number is being computed here, it is in the wrong
place.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from ramos.comparison import SubjectKind, SubjectRef
from ramos.db import benchmarks as benchmark_store
from ramos.db import portfolios as store
from ramos.db.portfolios import UnknownTickerError
from ramos.pipeline import enrichment as enrichment_pipeline
from ramos.pipeline.analytics import analyze_version, result_payload
from ramos.pipeline.funds import fund_detail as fund_payload
from ramos.pipeline.modelrisk import displayed_for_portfolio as model_risk_for
from ramos.pipeline.comparison import (
    SubjectNotFound,
    compare_subjects,
    comparison_payload,
)
from ramos.pipeline.onboard import onboard_missing
from ramos.pipeline import advisor
from ramos.pipeline.portfolio import resolve_draft, view_payload
from ramos.portfolio import (
    ConstructionMode,
    Holding,
    PortfolioDraft,
    RebalancePolicy,
    Side,
    equal_weights,
    normalize_weights,
    parse_holdings,
    to_holdings,
)

router = APIRouter(prefix="/api", tags=["portfolios"])


def _conn():
    from ramos.db.engine import session

    return session()


# ------------------------------------------------------------------- schemas


#: Every request model here is strict about fields it does not declare, and
#: bounded on every field that is a list or free text.
#:
#: `extra="forbid"` first. Pydantic's default is to *drop* an undeclared field
#: silently, so a client that posts `{"name": ..., "tenant_id": ...}` gets a 200
#: and no indication that half of what it sent was ignored. Nothing here trusts a
#: wildcard dict today, so this is not closing a live mass-assignment hole — it
#: makes a probe for one an error instead of a success, and it turns a caller's
#: typo into a message rather than a mystery.
#:
#: The bounds matter more, and they matter *here* specifically. This host is one
#: computer with no worker queue: a single request is served by the process that
#: also serves everything else. The refresh and export paths already know this —
#: `MAX_SECURITIES`, `MAX_UNION_SECURITIES`, `MAX_MODELS`, two cooldowns and an
#: advisory lock. The JSON write path never got the same treatment, so a book of
#: fifty thousand synthetic holdings was an accepted request that then went into a
#: covariance matrix. The numbers below are far above anything a real portfolio
#: reaches — the export template itself reserves nineteen rows — and far below
#: anything that costs the host its afternoon.
_STRICT = ConfigDict(extra="forbid")

#: Long enough for a ticker in any convention this system sees, including the
#: dotted dual-class forms (`BRK.B`) and the caret indices.
MAX_TICKER = 24
#: A name is a label on a screen, not a document.
MAX_NAME = 200
MAX_DESCRIPTION = 4_000
MAX_NOTE = 2_000
#: Comfortably past a real book. The largest fund in the reference data publishes
#: 250 constituents; a directly-held model is an order of magnitude smaller.
MAX_HOLDINGS = 500
MAX_TAGS = 50
#: The pasted-holdings box. Five hundred lines of `TICKER, WEIGHT` fits in far
#: less than this; a megabyte of it is not a portfolio.
MAX_IMPORT_CHARS = 200_000
#: Subjects on one comparison. Each one is a full Phase 2 analysis before the
#: alignment layer intersects them, so this parameter multiplies the cost of the
#: request rather than adding to it. The Stats screen offers a handful.
MAX_SUBJECTS = 12
#: Legs in a marginal what-if. The re-weight itself is ~0.06 ms, but each leg is a
#: row in the reasoning a reader has to follow; a thousand is not a what-if.
MAX_WHATIF_LEGS = 100
#: Securities named in one custom shock. Beyond a real book's holdings plus the
#: constituents it reaches through, this is no longer a scenario.
MAX_SHOCKS = 500


class HoldingIn(BaseModel):
    """Weights arrive as fractions, matching the engine. See `portfolio.types`."""

    model_config = _STRICT

    ticker: str = Field(min_length=1, max_length=MAX_TICKER)
    target_weight: float | None = Field(default=None, ge=-1e6, le=1e6)
    quantity: float | None = None
    cost_basis_per_share: float | None = None
    side: Side = Side.LONG
    notes: str | None = Field(default=None, max_length=MAX_NOTE)


class PortfolioIn(BaseModel):
    model_config = _STRICT

    name: str = Field(min_length=1, max_length=MAX_NAME)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION)
    construction_mode: ConstructionMode = ConstructionMode.WEIGHT_MODEL
    rebalance_policy: RebalancePolicy = RebalancePolicy.QUARTERLY
    rebalance_threshold_bps: int | None = Field(default=None, ge=0, le=10_000)
    base_currency: str = Field(default="USD", min_length=3, max_length=3)
    cash: float = 0.0
    #: Explicit USD cash as a fraction of the book. Not a holding and not a
    #: ticker: `CASH` in `holdings` is Pathward Financial, resolved as the
    #: ordinary security it is.
    cash_weight: float | None = None
    tags: list[str] = Field(default_factory=list, max_length=MAX_TAGS)
    holdings: list[HoldingIn] = Field(default_factory=list, max_length=MAX_HOLDINGS)

    def to_draft(self) -> PortfolioDraft:
        return PortfolioDraft(
            name=self.name,
            description=self.description,
            construction_mode=self.construction_mode,
            rebalance_policy=self.rebalance_policy,
            rebalance_threshold_bps=self.rebalance_threshold_bps,
            base_currency=self.base_currency,
            cash=self.cash,
            cash_weight=self.cash_weight,
            tags=tuple(self.tags),
            holdings=tuple(
                Holding(
                    ticker=h.ticker,
                    target_weight=h.target_weight,
                    quantity=h.quantity,
                    cost_basis_per_share=h.cost_basis_per_share,
                    side=h.side,
                    notes=h.notes,
                )
                for h in self.holdings
            ),
        )


class ImportIn(BaseModel):
    model_config = _STRICT

    text: str = Field(max_length=MAX_IMPORT_CHARS)
    construction_mode: ConstructionMode = ConstructionMode.WEIGHT_MODEL
    normalize: bool = False


class OnboardIn(BaseModel):
    model_config = _STRICT

    tickers: list[str] = Field(default_factory=list, max_length=25)
    timeframe: str = Field(default="20Y", max_length=8)


class DuplicateIn(BaseModel):
    model_config = _STRICT

    name: str | None = Field(default=None, max_length=MAX_NAME)


class VersionIn(BaseModel):
    model_config = _STRICT

    label: str | None = Field(default=None, max_length=MAX_NAME)
    note: str | None = Field(default=None, max_length=MAX_NOTE)


# --------------------------------------------------------------------- reads


@router.get("/securities/search")
def search(q: str = Query(..., min_length=1), limit: int = Query(12, ge=1, le=50)) -> list[dict]:
    """Ticker autocomplete for the builder."""
    with _conn() as conn:
        return store.search_securities(conn, q, limit=limit)


@router.get("/portfolios")
def list_all(include_archived: bool = False) -> list[dict]:
    with _conn() as conn:
        user_id = store.current_user_id(conn)
        # An advisor gets the same set the model-sheet landing page offers:
        # active and not archived. `?include_archived=true` names a set that
        # was never read for them, rather than being honoured and then hidden.
        if advisor.viewer_is_advisor():
            return advisor.active_models(conn)
        return store.list_portfolios(conn, include_archived=include_archived)


@router.get("/portfolios/{portfolio_id}")
def get_one(portfolio_id: str, version: int | None = None) -> dict[str, Any]:
    """A portfolio resolved against current market data.

    Returns weights, exposures, the common history window and validation in one payload,
    because a holdings table needs all four to render a single row correctly.
    """
    with _conn() as conn:
        if not advisor.advisor_may_open(conn, portfolio_id):
            # The same 404 a missing model gets. "Not yours", "does not exist"
            # and "not active" are one answer, or the API is an oracle for
            # which drafts a workspace holds.
            raise HTTPException(404, "no such portfolio")
        record = store.get_portfolio(conn, portfolio_id, version_no=version)
        if record is None:
            raise HTTPException(404, "no such portfolio")
        view = resolve_draft(conn, store.as_draft(record))
        payload = view_payload(view)
        payload |= {
            "id": record["id"],
            "version_no": record["version_no"],
            "version_label": record["version_label"],
            "is_archived": record["is_archived"],
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
        }
        return payload


@router.get("/portfolios/{portfolio_id}/analytics")
def analytics(
    portfolio_id: str,
    version: int | None = None,
    start: date | None = None,
    end: date | None = None,
    series: bool = True,
) -> dict[str, Any]:
    """Every Phase 2 figure for one portfolio version, with its conventions.

    One request, one canonical return series, every metric family off it. The
    screen at `/analytics` renders this exact payload, so a number on the page
    cannot disagree with the same number on the wire.

    A portfolio that cannot be analysed answers **200 with a status**, not a 4xx:
    "these holdings do not overlap" is a result about the portfolio, not a
    malformed request. Only a portfolio that does not exist is a 404.
    """
    with _conn() as conn:
        result = analyze_version(
            conn,
            portfolio_id,
            version_no=version,
            start=start,
            end=end,
            window_spec="custom" if (start or end) else "max",
        )
        if result is None:
            raise HTTPException(404, "no such portfolio")
        return result_payload(result, include_series=series)


@router.get("/portfolios/{portfolio_id}/model-risk")
def model_risk(portfolio_id: str, version: int | None = None) -> dict[str, Any]:
    """The model's PM-assigned Risk Score Range on the 0-32 axis.

    **THE PAYLOAD CHANGED IN RC15 AND `risk_score` IS GONE FROM IT.** It
    carried a single float because the figure was the midpoint of whichever
    questionnaire band the portfolio's NAME resolved to. There is no such
    number now: a portfolio manager assigns a range, and `risk_score_min` /
    `risk_score_max` are what this returns. A consumer still reading
    `risk_score` gets a `KeyError` rather than a plausible wrong figure, which
    is the correct way for this contract to break -- silently substituting the
    minimum, or a midpoint, would let a caller go on displaying a number
    nobody assigned.

    This is a browser-session JSON route. It is not on `/api/v1`, it is not an
    MCP tool, and `pipeline.readonly` does not reach it, so nothing outside
    this application is holding the old shape.

    `band` is absent for a related reason: a PM range need not sit inside one
    questionnaire band -- 15 to 18 spans Model 2 and Model 3 -- so naming one
    would be inferring a strategic model from a range entered for its own sake.

    A model that exists but carries no range answers 200 with an explicit
    unavailable status, not 404. 404 is reserved for "no such portfolio", so
    that a mistyped id and an unclassified model stay distinguishable.
    """
    with _conn() as conn:
        # The DISPLAYED score: the strategic model's own band. `version` is
        # accepted and not passed on -- it selected a portfolio version for a
        # measurement this figure no longer performs, and dropping the query
        # parameter would break existing callers for no gain.
        result = model_risk_for(conn, portfolio_id)
        if result is None:
            raise HTTPException(404, "no such portfolio")
        return result.as_dict()


@router.get("/portfolios/{portfolio_id}/funds/{ticker}")
def fund_detail(
    portfolio_id: str, ticker: str, as_of: date | None = None, limit: int = 10
) -> dict[str, Any]:
    """One fund a model holds: its composition, its exposures and its fee.

    SCOPED BY THE PORTFOLIO, and the path says so. A
    `/securities/{ticker}/fund-detail` would be simpler and would let any
    signed-in caller read the composition of any fund whose ticker they could
    guess, including funds held only by models their role does not reach --
    and row-level security would not stop them, because `etf_holding` and
    `security_fund_profile` are shared reference data with no tenant column.

    So the portfolio carries the authorization it already has: `FORCE` RLS
    makes another workspace's model not exist, `platform.routes.ACCESS`
    classifies this route `PORTFOLIO_READ`, and `pipeline.funds` refuses a
    ticker the model does not hold. Knowing a ticker grants nothing.

    A 404 covers all three refusals. "Not yours", "does not exist" and "that
    model does not hold that fund" are one answer, or the application is an
    oracle for which funds exist elsewhere.
    """
    with _conn() as conn:
        payload = fund_payload(conn, portfolio_id, ticker, as_of=as_of, limit=limit)
        if payload is None:
            raise HTTPException(404, "Not found.")
        return payload


@router.get("/benchmarks")
def benchmarks() -> list[dict[str, Any]]:
    """The benchmark registry, with whether each can actually be measured.

    A definition is a statement of intent; whether the data spine holds history
    for its constituents is a separate question, and a caller needs to be able to
    ask it before offering the benchmark rather than after failing.
    """
    with _conn() as conn:
        # Seeded by `ramos.jobs.seed`; a tenant-scoped request may not write a
        # system row, which is the point of the policy rather than a limitation.
        registry = benchmark_store.list_benchmarks(conn)
        return [
            {
                "key": a.definition.key,
                "name": a.definition.name,
                "kind": a.definition.kind.value,
                "description": a.definition.description,
                "is_proxy": a.definition.is_proxy,
                "proxy_note": a.definition.proxy_note,
                "is_system": a.definition.is_system,
                "rebalance_policy": a.definition.rebalance_policy.value,
                "components": [
                    {"ticker": c.ticker, "weight": c.weight}
                    for c in a.definition.components
                ],
                "available": a.available,
                "missing": list(a.missing),
                "note": a.note,
            }
            for a in benchmark_store.availability(conn, registry)
        ]


@router.get("/comparison")
def comparison(
    portfolio: list[str] = Query(default_factory=list, max_length=MAX_SUBJECTS),
    benchmark: list[str] = Query(default_factory=list, max_length=MAX_SUBJECTS),
    against: str | None = None,
    start: date | None = None,
    end: date | None = None,
    series: bool = True,
) -> dict[str, Any]:
    """Compare N subjects on one aligned window.

    Subjects are named by repeating the parameters: `?portfolio=<id>&portfolio=<id>
    &benchmark=sp500`. `against` picks which of them every relative metric is
    measured from; it defaults to the first benchmark named.

    A comparison that cannot be made answers **200 with a status** — "these
    subjects share no trading day" is a result about the subjects, not a malformed
    request. Only a subject that does not exist is a 404.
    """
    refs = [SubjectRef(SubjectKind.PORTFOLIO, p) for p in portfolio]
    refs += [SubjectRef(SubjectKind.BENCHMARK, b) for b in benchmark]
    if len(refs) < 2:
        raise HTTPException(
            422, "a comparison needs at least two subjects; name them with "
            "?portfolio=<id> and ?benchmark=<key>"
        )

    with _conn() as conn:
        try:
            result = compare_subjects(
                conn,
                refs,
                benchmark_key=against or (benchmark[0] if benchmark else None),
                start=start,
                end=end,
                window_spec="custom" if (start or end) else "max",
            )
        except SubjectNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        return comparison_payload(result, include_series=series)


@router.get("/portfolios/{portfolio_id}/risk")
def portfolio_risk(
    portfolio_id: str,
    version: int | None = None,
    lookback: int | None = None,
    cells: bool = True,
) -> dict[str, Any]:
    """One portfolio version's complete risk decomposition.

    The same payload the Risk screen renders, so the two cannot disagree about a
    figure. `cells=false` drops the covariance and correlation grids, which are
    the bulk of the response for a large book and are only wanted by the matrix
    view.
    """
    from ramos.pipeline.risk import PortfolioNotFound, build_state, risk_payload

    with _conn() as conn:
        try:
            bundle = build_state(conn, portfolio_id, lookback=lookback, version_no=version)
        except PortfolioNotFound as exc:
            raise HTTPException(404, "no such portfolio") from exc
        return risk_payload(conn, bundle, cells=cells)


@router.get("/portfolios/{portfolio_id}/risk/what-if")
def portfolio_what_if(
    portfolio_id: str,
    ticker: list[str] = Query(default_factory=list, max_length=MAX_WHATIF_LEGS),
    delta: list[float] = Query(default_factory=list, max_length=MAX_WHATIF_LEGS),
    funding: str = "cash",
    source: str | None = None,
    version: int | None = None,
) -> dict[str, Any]:
    """Measure a proposed weight change without saving anything.

    Pure analysis: no version is created, no portfolio is edited, and the base
    risk state is not mutated. `ticker` and `delta` are parallel lists so several
    positions can move together.
    """
    from ramos.pipeline.risk import PortfolioNotFound, build_state
    from ramos.risk.whatif import Funding, WeightChange, what_if

    if len(ticker) != len(delta):
        raise HTTPException(
            422, "ticker and delta must be given the same number of times"
        )
    try:
        policy = Funding(funding)
    except ValueError as exc:
        raise HTTPException(
            422, f"unknown funding policy {funding!r}; use cash, pro_rata or source"
        ) from exc

    with _conn() as conn:
        try:
            bundle = build_state(conn, portfolio_id, version_no=version)
        except PortfolioNotFound as exc:
            raise HTTPException(404, "no such portfolio") from exc

        changes = [WeightChange(t, dv) for t, dv in zip(ticker, delta)]
        return what_if(bundle.state, changes, funding=policy, source=source).as_dict()


@router.get("/alignment")
def alignment(
    portfolio: str,
    version: int | None = None,
    response: str | None = None,
    risk: bool = False,
) -> dict[str, Any]:
    """One investor, one portfolio version, and the gap between them.

    The same payload the Alignment screen renders. `response` pins the assessment to
    a specific stored response set rather than the latest, which is what makes a
    historical assessment reproducible after the investor changes their answers.
    """
    from ramos.pipeline.alignment import (
        ResponseNotFound,
        VersionRaced,
        alignment_payload,
        build_alignment,
    )
    from ramos.pipeline.risk import PortfolioNotFound

    with _conn() as conn:
        try:
            bundle = build_alignment(
                conn, portfolio, version_no=version, response_id=response
            )
        except PortfolioNotFound as exc:
            raise HTTPException(404, "no such portfolio") from exc
        except ResponseNotFound as exc:
            # A 404 for the response, not an assessment reporting "questionnaire not
            # finished". A caller that named a response set and got back the empty
            # answer set could not tell a mistyped id from an investor who never
            # answered, which defeats the pinning this parameter exists for.
            raise HTTPException(404, f"no stored answers with id {response}") from exc
        except VersionRaced as exc:
            raise HTTPException(409, str(exc)) from exc
        return alignment_payload(bundle, include_risk=risk)


@router.get("/questionnaire")
def questionnaire() -> dict[str, Any]:
    """The questionnaire as data: versioned questions, options and their limits."""
    from ramos.alignment import definition

    return definition()


@router.get("/investor/tolerance")
def investor_tolerance(response: str | None = None) -> dict[str, Any]:
    """The investor's tolerance score on its own, without a portfolio.

    Separate from the alignment route because the investor is a separate concept:
    a tolerance score exists whether or not there is a portfolio to compare it to,
    and collapsing the two would make one unobtainable without the other.
    """
    from ramos.db import portfolios as store_
    from ramos.pipeline.alignment import ResponseNotFound, load_tolerance

    with _conn() as conn:
        user_id = store_.current_user_id(conn)
        try:
            tolerance, response_id, saved_at = load_tolerance(
                conn, subject_id=user_id, response_id=response
            )
        except ResponseNotFound as exc:
            raise HTTPException(404, f"no stored answers with id {response}") from exc
        return {
            **tolerance.as_dict(),
            "response_id": response_id,
            "response_saved_at": saved_at,
        }


@router.post("/investor/questionnaire")
def submit_questionnaire(body: dict[str, str]) -> dict[str, Any]:
    """Store a set of answers and return what they score.

    Answers are `{question_id: option_id}`. An unrecognised question or option is
    reported in `issues` rather than dropped, and an unanswered question stays
    unanswered — it never becomes a cautious default nobody chose.
    """
    from ramos.db import portfolios as store_
    from ramos.pipeline.alignment import EmptyQuestionnaire, save_questionnaire

    with _conn() as conn:
        user_id = store_.current_user_id(conn)
        try:
            response_id, tolerance = save_questionnaire(conn, body, subject_id=user_id)
        except EmptyQuestionnaire as exc:
            # Refused rather than stored. Writes here are append-only and reads take
            # the latest row, so an empty set would silently become the investor's
            # authoritative answers and take a completed profile back to unanswered.
            raise HTTPException(400, str(exc)) from exc
        return {"response_id": response_id, **tolerance.as_dict()}


@router.get("/portfolios/{portfolio_id}/versions")
def versions(portfolio_id: str) -> list[dict]:
    with _conn() as conn:
        if not advisor.advisor_may_open(conn, portfolio_id):
            raise HTTPException(404, "no such portfolio")
        if store.get_portfolio(conn, portfolio_id) is None:
            raise HTTPException(404, "no such portfolio")
        return store.list_versions(conn, portfolio_id)


# -------------------------------------------------------------------- writes


@router.post("/portfolios/validate")
def validate_draft(body: PortfolioIn) -> dict[str, Any]:
    """Check a draft without saving it.

    The builder calls this as the user types, which is why validation is pure and cheap:
    no writes, no version, no side effects.
    """
    with _conn() as conn:
        return view_payload(resolve_draft(conn, body.to_draft()))


@router.post("/portfolios", status_code=201)
def create(body: PortfolioIn, background: BackgroundTasks) -> dict[str, Any]:
    draft = body.to_draft()
    with _conn() as conn:
        user_id = store.current_user_id(conn)
        view = resolve_draft(conn, draft)
        _reject_if_invalid(view)
        try:
            portfolio_id = store.create_portfolio(conn, user_id, draft)
        except UnknownTickerError as exc:
            raise HTTPException(422, str(exc)) from exc
        enrichment_pipeline.schedule_sync(background)
        return {"id": str(portfolio_id), "version_no": 1}


@router.put("/portfolios/{portfolio_id}")
def update(
    portfolio_id: str,
    body: PortfolioIn,
    background: BackgroundTasks,
    label: str | None = None,
) -> dict[str, Any]:
    """Save an edit as a new version.

    PUT rather than PATCH because a version is a whole snapshot of the holdings; there is
    no coherent partial update of a weight vector that has to total 100%.
    """
    draft = body.to_draft()
    with _conn() as conn:
        if store.get_portfolio(conn, portfolio_id) is None:
            raise HTTPException(404, "no such portfolio")
        view = resolve_draft(conn, draft)
        _reject_if_invalid(view)
        store.update_portfolio_meta(conn, portfolio_id, draft)
        try:
            store.save_version(conn, portfolio_id, draft, label=label)
        except UnknownTickerError as exc:
            raise HTTPException(422, str(exc)) from exc
        record = store.get_portfolio(conn, portfolio_id)
        enrichment_pipeline.schedule_sync(background)
        return {"id": portfolio_id, "version_no": record["version_no"]}


@router.post("/portfolios/{portfolio_id}/duplicate", status_code=201)
def duplicate(
    portfolio_id: str,
    background: BackgroundTasks,
    body: DuplicateIn | None = None,
) -> dict[str, Any]:
    with _conn() as conn:
        new_id = store.duplicate_portfolio(
            conn, portfolio_id, new_name=(body.name if body else None)
        )
        if new_id is None:
            raise HTTPException(404, "no such portfolio")
        enrichment_pipeline.schedule_sync(background)
        return {"id": str(new_id)}


@router.post("/portfolios/{portfolio_id}/versions/{version_no}/restore")
def restore(
    portfolio_id: str, version_no: int, background: BackgroundTasks
) -> dict[str, Any]:
    with _conn() as conn:
        version_id = store.restore_version(conn, portfolio_id, version_no)
        if version_id is None:
            raise HTTPException(404, f"no version {version_no} on {portfolio_id}")
        record = store.get_portfolio(conn, portfolio_id)
        enrichment_pipeline.schedule_sync(background)
        return {"id": portfolio_id, "version_no": record["version_no"]}


@router.post("/portfolios/{portfolio_id}/archive")
def archive(
    portfolio_id: str, background: BackgroundTasks, archived: bool = True
) -> dict[str, Any]:
    with _conn() as conn:
        if store.get_portfolio(conn, portfolio_id) is None:
            raise HTTPException(404, "no such portfolio")
        store.set_archived(conn, portfolio_id, archived)
        enrichment_pipeline.schedule_sync(background)
        return {"id": portfolio_id, "is_archived": archived}


@router.delete("/portfolios/{portfolio_id}", status_code=204)
def delete(portfolio_id: str, background: BackgroundTasks) -> None:
    with _conn() as conn:
        if store.get_portfolio(conn, portfolio_id) is None:
            raise HTTPException(404, "no such portfolio")
        store.delete_portfolio(conn, portfolio_id)
    # A hard delete cascades to `position`, which is what the enrichment
    # universe is computed from. Without this, deleting the last active model
    # holding a ticker leaves that security reported as active and awaiting a
    # refresh until some unrelated edit happens to sync.
    enrichment_pipeline.schedule_sync(background)


# ------------------------------------------------------------------- helpers


@router.post("/holdings/import")
def import_holdings(body: ImportIn) -> dict[str, Any]:
    """Turn pasted text or CSV into holdings, resolved against the database.

    Returns what was read, what was rejected and how bare numbers were interpreted, so
    the builder can show the user the reading before it is accepted rather than after.
    """
    parsed = parse_holdings(body.text, mode=body.construction_mode)
    holdings = to_holdings(parsed, mode=body.construction_mode)
    if body.normalize and body.construction_mode is ConstructionMode.WEIGHT_MODEL:
        holdings = normalize_weights(holdings)

    draft = PortfolioDraft(
        name="Imported", construction_mode=body.construction_mode, holdings=holdings
    )
    with _conn() as conn:
        view = resolve_draft(conn, draft)

    payload = view_payload(view)
    payload["import"] = {
        "read": len(parsed.rows),
        "rejected": list(parsed.rejected),
        "header_skipped": parsed.header_skipped,
        "read_as_fractions": parsed.read_as_fractions,
    }
    return payload


@router.post("/securities/onboard")
def onboard(body: OnboardIn) -> dict[str, Any]:
    """Fetch and persist securities the spine does not have yet.

    The builder is meant to be usable with whatever tickers someone has in mind, but
    unknown symbols are refused on save rather than stubbed, so there has to be a way to
    turn "we do not have this" into "we do". This is it, and it is deliberately explicit:
    it goes over the network, classifies the adjustment basis and repairs bad bars, which
    is not something that should happen invisibly behind a keystroke.

    Already-stored tickers are skipped rather than re-fetched. Each result reports its own
    outcome, so one bad symbol in a batch does not lose the rest.

    Capped at 25 per call. This is several seconds of vendor traffic per symbol; a
    full-universe sweep is a job, not a request.
    """
    wanted = [t.strip().upper() for t in body.tickers if t and t.strip()]
    if not wanted:
        raise HTTPException(422, "no tickers given")

    with _conn() as conn:
        results = onboard_missing(conn, wanted, timeframe=body.timeframe)
        facts = store.security_facts(conn, wanted)

    added = [r for r in results if r.ok]
    return {
        "requested": wanted,
        "onboarded": [r.as_dict() for r in added],
        "failed": [r.as_dict() for r in results if not r.ok],
        "skipped": [t for t in wanted if not any(r.ticker == t for r in results)],
        "still_unknown": [t for t in wanted if t not in facts],
    }


@router.post("/holdings/normalize")
def normalize(body: PortfolioIn) -> dict[str, Any]:
    """Rescale weights to total 100%, preserving relative sizing."""
    draft = body.to_draft()
    # `security_budget` is `1 - cash`, the same figure the builder passes. Both
    # entry points go through the one primitive, so normalising cannot mean one
    # thing on a screen and another over HTTP -- and explicit cash is preserved
    # rather than being handed a share of the book it was never meant to take.
    draft = draft.with_holdings(
        normalize_weights(draft.holdings, budget=draft.security_budget)
    )
    with _conn() as conn:
        return view_payload(resolve_draft(conn, draft))


@router.post("/holdings/equal-weight")
def equal_weight(body: PortfolioIn) -> dict[str, Any]:
    draft = body.to_draft()
    draft = draft.with_holdings(
        equal_weights(draft.holdings, budget=draft.security_budget)
    )
    with _conn() as conn:
        return view_payload(resolve_draft(conn, draft))


def _reject_if_invalid(view) -> None:
    """Refuse a save that would store an incoherent portfolio.

    Errors only. Warnings — a short common window, a quarantined basis — describe real
    portfolios someone may deliberately want, and blocking on them would make the tool
    argue with its user.
    """
    if view.validation.is_valid:
        return
    raise HTTPException(
        422,
        {
            "message": "Portfolio is not valid",
            "issues": [
                {"code": i.code, "message": i.message, "ticker": i.ticker}
                for i in view.validation.errors
            ],
        },
    )


# ================================================================== scenarios


@router.get("/scenarios")
def scenario_catalogue() -> dict[str, Any]:
    """Every scenario that can be run, and the events this history cannot replay.

    The unavailable list is part of the answer rather than an omission: a caller
    that only sees what is offered cannot tell a deliberate exclusion from a gap
    nobody noticed.
    """
    from ramos.pipeline.scenarios import catalogue

    with _conn() as conn:
        return catalogue(conn)


@router.get("/portfolios/{portfolio_id}/scenarios/{scenario_key}")
def run_historical_scenario(
    portfolio_id: str,
    scenario_key: str,
    version: int | None = None,
) -> dict[str, Any]:
    """Replay one shipped historical window against one portfolio version."""
    from ramos.pipeline.risk import PortfolioNotFound
    from ramos.pipeline.scenarios import run_safely, scenario_payload
    from ramos.scenarios import registry

    definition = registry.scenario(scenario_key)
    if definition is None:
        raise HTTPException(404, "no such scenario")

    with _conn() as conn:
        try:
            return scenario_payload(
                run_safely(conn, definition, portfolio_id, version_no=version)
            )
        except PortfolioNotFound as exc:
            raise HTTPException(404, "no such portfolio") from exc


class ShockIn(BaseModel):
    """A custom scenario. Every field optional; at least one has to move something."""

    model_config = _STRICT

    #: `{"NVDA": -0.20}` — simple returns, not percentages.
    #:
    #: Bounded because covariance propagation solves `Σ_US Σ_SS⁻¹ s` jointly over
    #: the shocked set: the elimination is cubic in the number of securities named,
    #: so this field sets the exponent on the request's cost rather than its size.
    shocks: dict[str, float] = Field(default_factory=dict, max_length=MAX_SHOCKS)
    #: Propagate to the securities not named: "none" or "covariance".
    propagate: str = "none"
    #: A broad market move, carried by per-security beta. Excludes covariance
    #: propagation, which answers a different question.
    market: float | None = None
    sector: str | None = Field(default=None, max_length=MAX_NAME)
    sector_move: float | None = None
    volatility_multiplier: float = 1.0
    correlation_convergence: float = 0.0


@router.post("/portfolios/{portfolio_id}/scenarios/custom")
def run_custom_scenario(
    portfolio_id: str, body: ShockIn, version: int | None = None
) -> dict[str, Any]:
    """Run a custom shock, a risk stress, or both against one portfolio version.

    A scenario that cannot be computed answers 200 with a status, following the
    convention the analytics and risk routes already set: "this book has too little
    history" is a fact about the portfolio, not a malformed request. A scenario
    definition that is itself incoherent — a move below -100%, a market shock asked
    to propagate through the covariance — is a 422, because that is a fact about
    the request.
    """
    from ramos.pipeline.risk import PortfolioNotFound
    from ramos.pipeline.scenarios import run_safely, scenario_payload
    from ramos.scenarios.types import (
        PropagationModel,
        ScenarioDefinition,
        ScenarioKind,
        SecurityShock,
        StressAssumptions,
    )

    propagation = {
        "none": PropagationModel.NONE,
        "covariance": PropagationModel.CONDITIONAL_COVARIANCE,
        "market_beta": PropagationModel.MARKET_BETA,
    }.get(body.propagate)
    if propagation is None:
        raise HTTPException(
            422,
            f"{body.propagate!r} is not a propagation model; expected one of "
            "none, covariance, market_beta",
        )

    # A market move is itself a propagation model, so it cannot be combined with
    # another one. This used to silently substitute `market_beta` for whatever the
    # caller asked for, which meant a request for covariance propagation was
    # answered with beta propagation and stamped as beta — correct in the stamp,
    # but nobody was told their question had been changed.
    if body.market is not None and propagation is not PropagationModel.MARKET_BETA:
        raise HTTPException(
            422,
            "A market move is carried by per-security beta, so it cannot also be "
            "propagated through the covariance: the two are different models and a "
            "set of moves half from each has no single meaning. Send "
            'propagate="market_beta" with a market move, or name securities '
            'individually and use propagate="covariance".',
        )

    stress = StressAssumptions(
        volatility_multiplier=body.volatility_multiplier,
        correlation_convergence=body.correlation_convergence,
    )
    moves = tuple(
        SecurityShock(ticker.strip().upper(), move)
        for ticker, move in sorted(body.shocks.items())
    )
    kind = (
        ScenarioKind.RISK_STRESS
        if not moves and body.market is None and body.sector_move is None
        else ScenarioKind.IMMEDIATE_SHOCK
    )
    definition = ScenarioDefinition(
        key="custom",
        name="Custom scenario",
        kind=kind,
        shocks=moves,
        market_move=body.market,
        sector=body.sector,
        sector_move=body.sector_move,
        propagation=propagation,
        stress=stress,
    )
    problem = definition.validate()
    if problem:
        raise HTTPException(422, problem)

    with _conn() as conn:
        try:
            return scenario_payload(
                run_safely(conn, definition, portfolio_id, version_no=version)
            )
        except PortfolioNotFound as exc:
            raise HTTPException(404, "no such portfolio") from exc


@router.get("/scenarios/{scenario_key}/compare")
def compare_scenario(
    scenario_key: str,
    portfolio: list[str] = Query(default_factory=list, max_length=MAX_SUBJECTS),
) -> dict[str, Any]:
    """**One** scenario, several portfolios.

    Repeated `?portfolio=` parameters, the shape `/api/comparison` already uses.
    The definition is built once and handed to each run untouched, so the results
    are answers to the same question rather than to several that resemble it — and
    the payload carries a comparability block naming any material difference in how
    much history stands behind each number.
    """
    from ramos.pipeline.scenarios import comparison_payload, run_many
    from ramos.scenarios import registry

    definition = registry.scenario(scenario_key)
    if definition is None:
        raise HTTPException(404, "no such scenario")
    if not portfolio:
        raise HTTPException(422, "name at least one portfolio to compare")

    with _conn() as conn:
        runs = run_many(conn, definition, portfolio)
        if not runs:
            raise HTTPException(404, "none of those portfolios exists")
        return comparison_payload(definition, runs)


# ==================================================== deliverables (Phase 7)
#
# The same capability the screens have, in JSON. Nothing here computes: each
# route calls the pipeline the corresponding screen calls, and serializes what
# comes back. A route that produced a figure the screen did not would be a
# second implementation of the phase.


@router.post("/portfolios/{portfolio_id}/snapshots", status_code=201)
def create_snapshot(
    portfolio_id: str,
    scope: str = "portfolio_analysis",
    version: int | None = None,
    benchmark: str = "sp500",
) -> dict[str, Any]:
    """Run the engines this scope needs, freeze the result, store it.

    The only route in Phase 7 that computes anything. Everything else reads what
    this produced, which is what makes a stored deliverable stable.
    """
    from ramos.deliverables.types import SnapshotScope
    from ramos.pipeline import deliverables as pipeline

    try:
        wanted = SnapshotScope(scope)
    except ValueError:
        raise HTTPException(422, f"unknown snapshot scope {scope!r}") from None

    with _conn() as conn:
        try:
            snapshot = pipeline.create_snapshot(
                conn,
                portfolio_id,
                scope=wanted,
                version_no=version,
                benchmark_key=benchmark,
            )
        except pipeline.PortfolioNotFound:
            raise HTTPException(404, "no such portfolio") from None
        return pipeline.snapshot_payload(snapshot, sections=False)


@router.get("/snapshots")
def list_snapshots(
    portfolio: str = "", scope: str = "", limit: int = 50
) -> list[dict[str, Any]]:
    from ramos.db import deliverables as deliverable_store

    with _conn() as conn:
        return deliverable_store.list_snapshots(
            conn,
            portfolio_id=portfolio or None,
            scope=scope or None,
            limit=max(1, min(limit, 200)),
        )


@router.get("/snapshots/{snapshot_id}")
def read_snapshot(snapshot_id: str, sections: bool = True) -> dict[str, Any]:
    """Read a stored snapshot. **Never recomputes.**

    One SELECT and a `from_dict`. Changing the portfolio, the price series or a
    model afterwards cannot move a single figure this returns, which is the
    invariant every Phase 7 deliverable rests on.
    """
    from ramos.db import deliverables as deliverable_store
    from ramos.pipeline import deliverables as pipeline

    with _conn() as conn:
        snapshot = deliverable_store.load_snapshot(conn, snapshot_id)
        if snapshot is None:
            raise HTTPException(404, "no such snapshot")
        return pipeline.snapshot_payload(snapshot, sections=sections)


@router.get("/snapshots/{snapshot_id}/metrics")
def snapshot_metrics(snapshot_id: str) -> dict[str, Any]:
    """Every monitorable figure this snapshot can answer for, available or not."""
    from ramos.db import deliverables as deliverable_store
    from ramos.deliverables import snapshot as snap

    with _conn() as conn:
        snapshot = deliverable_store.load_snapshot(conn, snapshot_id)
        if snapshot is None:
            raise HTTPException(404, "no such snapshot")
        return {
            "snapshot_id": snapshot_id,
            "scope": snapshot.scope.value,
            "readings": [r.as_dict() for r in snap.readings(snapshot)],
        }


@router.get("/portfolios/{portfolio_id}/drift")
def portfolio_drift(portfolio_id: str, version: int | None = None) -> dict[str, Any]:
    """Signed per-holding drift and the aggregate.

    Reads the same `target_weight` and `final_weight` the Analytics screen shows,
    so this drift and that column cannot disagree.
    """
    from ramos.deliverables import drift as drift_engine

    with _conn() as conn:
        result = analyze_version(conn, portfolio_id, version_no=version)
        if result is None:
            raise HTTPException(404, "no such portfolio")
        payload = result_payload(result, include_series=False)
        holdings = payload.get("holdings") or []
        return {
            "portfolio_id": portfolio_id,
            "status": payload.get("status"),
            "drift": drift_engine.from_holdings(holdings).as_dict(),
            "exposure": drift_engine.exposures(holdings),
        }


@router.get("/reports")
def list_reports(portfolio: str = "", limit: int = 50) -> list[dict[str, Any]]:
    from ramos.db import deliverables as deliverable_store

    with _conn() as conn:
        return deliverable_store.list_reports(
            conn, portfolio_id=portfolio or None, limit=max(1, min(limit, 200))
        )


@router.get("/reports/{report_id}")
def read_report(report_id: str) -> dict[str, Any]:
    from ramos.pipeline import deliverables as pipeline

    with _conn() as conn:
        found = pipeline.read_report(conn, report_id)
        if found is None:
            raise HTTPException(404, "no such report")
        row, model = found
        return {**model.as_dict(), "retention": row["retention"]}


@router.post("/reports", status_code=201)
def generate_report(
    snapshot: str,
    kind: str = "portfolio_analysis",
    retention: str = "preserved",
    title: str = "",
) -> dict[str, Any]:
    from ramos.deliverables.types import ReportKind, ReportRetention
    from ramos.pipeline import deliverables as pipeline

    try:
        report_kind = ReportKind(kind)
        keep = ReportRetention(retention)
    except ValueError:
        raise HTTPException(422, "unknown report kind or retention") from None

    with _conn() as conn:
        try:
            report_id, model = pipeline.generate_report(
                conn, snapshot, report_kind, title=title, retention=keep
            )
        except LookupError:
            raise HTTPException(404, "no such snapshot") from None
        return {"report_id": report_id, **model.as_dict()}


def _advisor_may_filter_by(conn: Any, portfolio: str) -> None:
    """Refuse an advisor naming a model they may not see.

    These three routes take a portfolio id as a *filter*, which makes them a
    read of that model by another name: `?portfolio=<draftId>` returns that
    draft's rules, alerts and activity. The same 404 the detail route gives.

    An unfiltered call is NOT gated here and is a known, narrower residue: the
    workspace-wide board and activity list can still carry rows belonging to a
    draft. Closing that needs a status filter inside `pipeline.monitoring` and
    `db.deliverables`, which is past this pass's scope and is reported rather
    than half-done.
    """
    if portfolio and not advisor.advisor_may_open(conn, portfolio):
        raise HTTPException(404, "no such portfolio")


@router.get("/monitoring")
def monitoring_board(portfolio: str = "") -> dict[str, Any]:
    from ramos.pipeline import monitoring as pipeline

    with _conn() as conn:
        _advisor_may_filter_by(conn, portfolio)
        return pipeline.board(conn, portfolio_id=portfolio or None)


@router.post("/portfolios/{portfolio_id}/monitoring/evaluate")
def evaluate_rules(portfolio_id: str) -> dict[str, Any]:
    """Ask every active rule on this portfolio, once, against one snapshot.

    There is no scheduler in this application, so this is how an evaluation
    happens. Phase 7 deliberately does not add one: a "last evaluated" column
    that filled itself would imply a service nobody is running.
    """
    from ramos.pipeline import monitoring as pipeline

    with _conn() as conn:
        return pipeline.evaluate_portfolio(conn, portfolio_id)


@router.get("/alerts")
def list_alerts(portfolio: str = "", limit: int = 50) -> list[dict[str, Any]]:
    from ramos.db import deliverables as deliverable_store

    with _conn() as conn:
        _advisor_may_filter_by(conn, portfolio)
        # Unfiltered, this answers for the whole workspace. Same restriction the
        # monitoring board applies, at the one place this route returns from.
        return advisor.restrict_rows(
            conn,
            deliverable_store.list_alerts(
                conn,
                portfolio_id=portfolio or None,
                limit=max(1, min(limit, 200)),
                visible_ids=advisor.visible_ids(conn),
            ),
        )


@router.get("/activity")
def list_activity(portfolio: str = "", limit: int = 100) -> list[dict[str, Any]]:
    from ramos.db import deliverables as deliverable_store

    with _conn() as conn:
        _advisor_may_filter_by(conn, portfolio)
        return [
            e.as_dict()
            for e in advisor.restrict_rows(
                conn,
                deliverable_store.list_activity(
                    conn,
                    portfolio_id=portfolio or None,
                    limit=max(1, min(limit, 500)),
                    visible_ids=advisor.visible_ids(conn),
                ),
            )
        ]


@router.get("/transition")
def transition_plan(
    source: str,
    target: str = "",
    source_version: int | None = None,
    target_version: int | None = None,
    nav: float | None = None,
    policy: str = "fractional",
) -> dict[str, Any]:
    from ramos.deliverables.types import SharePolicy
    from ramos.pipeline import transition as pipeline

    try:
        share_policy = SharePolicy(policy)
    except ValueError:
        raise HTTPException(422, f"unknown share policy {policy!r}") from None

    with _conn() as conn:
        try:
            plan, extras = pipeline.build(
                conn,
                source_portfolio_id=source,
                target_portfolio_id=target or source,
                source_version_no=source_version,
                target_version_no=target_version,
                nav=nav,
                share_policy=share_policy,
            )
        except pipeline.VersionNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        return pipeline.payload(plan, extras)


@router.post("/projection")
def project_goal(
    starting_wealth: float,
    goal_amount: float,
    horizon_years: float,
    expected_return: float,
    expected_volatility: float,
    annual_contribution: float = 0.0,
    contribution_growth: float = 0.0,
    annual_withdrawal: float = 0.0,
    inflation: float = 0.0,
    seed: int = 20260819,
    simulations: int = 2000,
) -> dict[str, Any]:
    """A stochastic goal projection from stated assumptions.

    Every rate is a **fraction**, not a percent: `expected_return=0.07`. The
    screen converts, because it asks for a percent on a label that says so; this
    route takes the model's own unit so a caller cannot be a hundred times out
    without noticing.
    """
    from ramos.deliverables.types import GoalInputs
    from ramos.pipeline import projection as pipeline

    inputs = GoalInputs(
        starting_wealth=starting_wealth,
        goal_amount=goal_amount,
        horizon_years=horizon_years,
        expected_return=expected_return,
        expected_volatility=expected_volatility,
        annual_contribution=annual_contribution,
        contribution_growth=contribution_growth,
        annual_withdrawal=annual_withdrawal,
        inflation=inflation,
    )
    result = pipeline.run(inputs, seed=seed, simulations=simulations)
    if result.status.value != "available":
        raise HTTPException(422, "; ".join(result.problems) or "incomplete assumptions")
    return pipeline.payload(result)

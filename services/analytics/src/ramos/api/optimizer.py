"""The Strategies screen: propose an allocation, and adopt one deliberately.

Presentation only. Every number on this page comes from `optimize.engine`, and
every one of them is shown next to the portfolio's current figure, because a
proposal that does not say what it is changing *from* is not a proposal.

The screen's job is mostly to prevent a misreading. An optimizer output looks
authoritative — a table of weights to four decimal places, produced by something
called an optimizer — and the three things this page works hardest to say are that
minimum variance is not "best", that a maximum-Sharpe result describes the
assumptions somebody typed rather than the market, and that adopting a proposal
creates a version to look at rather than an instruction to trade.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ramos.api import design as d
from ramos.api import workspace
from ramos.api.design import esc, icon
from ramos.api.security import request_id_of, require_principal
from ramos.deliverables.format import NotANumber, require_number
from ramos.db import portfolios as portfolio_store
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.optimize.types import (
    Constraints,
    Objective,
    OptimizationProposal,
    OptimizationStatus,
)
from ramos.pipeline import optimize as pipeline
from ramos.deliverables.types import ActivityKind
from ramos.pipeline.deliverables import log as log_activity

log = logging.getLogger(__name__)
router = APIRouter(tags=["strategies"])
#: The rail row this screen marks. Phase 9 moved every model-scoped screen
#: under Models, so the row it lights is Models rather than a row of its own —
#: the screen's own position is carried by the workspace navigation and the
#: breadcrumb, which name the model as well as the section.
SECTION = "models"


def _is_database_failure(exc: Exception) -> bool:
    return isinstance(exc, DatabaseNotConfigured) or type(exc).__name__ in {
        "OperationalError",
        "InterfaceError",
    }


# ------------------------------------------------------------------- the screen


@router.get("/strategies", response_class=HTMLResponse)
def strategies_screen(
    request: Request,
    portfolio: str = "",
    objective: str = "min_variance",
    max_weight: str = "35",
    min_weight: str = "0",
    cash_floor: str = "0",
    long_only: str = "1",
    locked: str = "",
    rf: str = "",
    error: str = "",
    done: str = "",
) -> Response:
    require_principal(request)
    try:
        with session() as conn:
            portfolios = portfolio_store.list_portfolios(conn)
            if not portfolios:
                return HTMLResponse(_empty())
            chosen = portfolio or str(portfolios[0]["id"])
            record = portfolio_store.get_portfolio(conn, chosen)
            if record is None:
                return HTMLResponse(_empty(unknown=True), status_code=404)

            wanted = pipeline.parse_objective(objective)
            if wanted is None:
                proposal = pipeline.unsupported(objective)
                tickers: tuple[str, ...] = ()
            else:
                rules = _constraints(
                    max_weight, min_weight, cash_floor, long_only, locked
                )
                expected = None
                missing: list[str] = []
                tickers = tuple(
                    h["ticker"] for h in (record.get("holdings") or [])
                )
                if wanted.needs_expected_returns:
                    values = dict(request.query_params)
                    expected, missing = pipeline.expected_from_form(values, tickers)

                if wanted.needs_expected_returns and expected is None and missing:
                    proposal = None  # the form asks first; nothing is guessed
                else:
                    proposal = pipeline.propose(
                        conn,
                        chosen,
                        wanted,
                        constraints=rules,
                        expected=expected,
                        risk_free_rate=_number(rf),
                    )
    except _Unreadable as exc:
        return RedirectResponse(
            workspace.after_post(
                quote(portfolio), "/strategies", "/strategies",
                f"error={quote(str(exc))}",
            ),
            status_code=303,
        )
    except pipeline.PortfolioNotFound:
        return HTMLResponse(_empty(unknown=True), status_code=404)
    except Exception as exc:  # noqa: BLE001
        if _is_database_failure(exc):
            return HTMLResponse(
                d.database_down(
                    str(exc).split("\n")[0][:160],
                    title="Strategies",
                    section_key=SECTION,
                )
            )
        rid = request_id_of(request)
        log.exception("optimisation failed [%s]", rid)
        return HTMLResponse(
            d.page(
                d.callout(
                    "<b>Not optimised.</b> Something failed while running the "
                    f"optimiser. That is a fault to look into, not a statement "
                    f"about this portfolio. Reference <code>{esc(rid)}</code>.",
                    tone="crit",
                    icon_name="alert",
                    alert=True,
                ),
                title="Strategies · Ramos",
                section=SECTION,
            ),
            status_code=500,
        )

    body = d.page_head(
        "Strategies",
        sub=(
            "An optimiser proposes an allocation from the same covariance the Risk "
            "screen shows. What it produces is a proposal: nothing here changes a "
            "portfolio until you say so, and nothing here places a trade."
        ),
    )
    if error:
        body += d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
    if done:
        body += d.callout(esc(done), icon_name="check")

    body += d.section(
        _form(portfolios, chosen, objective, max_weight, min_weight, cash_floor,
              long_only, locked, rf, tickers, dict(request.query_params)),
        heading="What to optimise",
    )

    if proposal is None:
        body += d.callout(
            "<b>Not optimised.</b> Maximum Sharpe needs an expected return for "
            "every holding, and this system has none to offer you — a return this "
            "portfolio delivered in the past is what happened, not what will. "
            "Fill the assumptions above and they will be stamped on the result.",
            tone="warn",
            icon_name="alert",
            alert=True,
        )
    elif not proposal.is_ok:
        body += d.callout(
            f"<b>{esc(proposal.status.label)}.</b> {esc(proposal.message)}",
            tone="warn" if proposal.status is not OptimizationStatus.SOLVER_FAILED else "crit",
            icon_name="alert",
            alert=True,
        )
    else:
        body += _result(request, proposal, chosen)

    return HTMLResponse(
        d.page(
            body,
            title="Strategies · Ramos",
            section=SECTION,
            # Both of these were wrong and both were copied from the options
            # screen. `crumb="Strategies"` was a bare string where every other
            # caller passes `d.crumbs(...)`, so it put a word in the topbar with no
            # `<nav>`, no `aria-label` and nowhere to go back to; left empty, the
            # shell supplies the real trail for the open model. `scripts=` loaded
            # `app.js` a second time on top of the copy `page()` already emits, so
            # every listener ran twice and one click toggled a menu open and shut.
        )
    )


class _Unreadable(ValueError):
    """A field that was filled in and could not be read."""


def _number(raw: str) -> float | None:
    """A percentage as a fraction, `None` when blank, an error when unreadable.

    Blank and mistyped are different. Folding them together silently replaced a
    user's "5%" with a rate derived from the stored curve — the system quietly
    substituting its own assumption for theirs, which is the same failure the
    expected-return fields go to some trouble to avoid.

    `nan` and `inf` are unreadable too, and `float()` accepts both.
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return require_number(text, field="rate") / 100.0
    except NotANumber:
        raise _Unreadable(
            f"'{text}' is not a rate. Enter a number of percent, like 4.25."
        ) from None


def _constraints(
    max_weight: str, min_weight: str, cash_floor: str, long_only: str, locked: str
) -> Constraints:
    def pct(raw: str, default: float) -> float:
        try:
            return max(0.0, min(1.0, float(raw) / 100.0))
        except (ValueError, TypeError):
            return default

    return Constraints(
        long_only=long_only == "1",
        min_weight=pct(min_weight, 0.0),
        max_weight=pct(max_weight, 1.0) or 1.0,
        cash_floor=pct(cash_floor, 0.0),
        locked=tuple(t for t in locked.split(",") if t.strip()),
    )


def _empty(*, unknown: bool = False) -> str:
    body = d.page_head("Strategies", sub="An optimiser needs a portfolio to work on.")
    body += d.callout(
        "That portfolio is not available." if unknown else
        "No portfolios yet. Build one first and the optimiser has something to "
        "propose against.",
        icon_name="info",
    )
    return d.page(body, title="Strategies · Ramos", section=SECTION)


def _form(
    portfolios: list[dict],
    chosen: str,
    objective: str,
    max_weight: str,
    min_weight: str,
    cash_floor: str,
    long_only: str,
    locked: str,
    rf: str,
    tickers: tuple[str, ...],
    values: dict,
) -> str:
    options = "".join(
        f'<option value="{esc(str(p["id"]))}"'
        f'{" selected" if str(p["id"]) == chosen else ""}>{esc(p["name"])}</option>'
        for p in portfolios
    )
    objectives = "".join(
        f"""
      <label class="radio-card">
        <input type="radio" name="objective" value="{o.value}"
               {"checked" if o.value == objective else ""}>
        <span><b>{esc(o.label)}</b><br>
        <span class="hint">{esc(o.describes)}</span></span>
      </label>"""
        for o in Objective
    )

    assumptions = ""
    if objective == Objective.MAX_SHARPE.value and tickers:
        fields = "".join(
            f"""
        <div class="field">
          <label for="er-{esc(t)}">{esc(t)}</label>
          <input type="number" step="any" id="er-{esc(t)}" name="er_{esc(t)}"
                 value="{esc(str(values.get(f"er_{t}", "")))}"
                 placeholder="e.g. 7" aria-describedby="er-h">
        </div>"""
            for t in tickers
        )
        assumptions = f"""
  <fieldset class="field">
    <legend>Expected annual return, per holding (%)</legend>
    <div class="field-row wrap">{fields}</div>
    <span class="hint" id="er-h">
      Your assumptions, not measurements. Nothing here fills one in for you — a
      blank is refused rather than read as zero, because a zero expected return is
      a strong opinion about a holding.
    </span>
  </fieldset>
  <div class="field">
    <label for="opt-rf">Risk-free rate (%)</label>
    <input type="number" step="any" id="opt-rf" name="rf" value="{esc(rf)}"
           aria-describedby="opt-rf-h">
    <span class="hint" id="opt-rf-h">
      Blank uses the stored Treasury curve over the same window as the risk model.
    </span>
  </div>"""

    # Phase 9: the model is fixed inside a workspace, and the form posts back to
    # the model's own route so submitting it does not walk out of the workspace.
    action = d.workspace_action("/strategies", "/strategies")
    portfolio_field = d.workspace_field() or (
        '<div class="field">'
        '<label for="opt-portfolio">Portfolio</label>'
        f'<select id="opt-portfolio" name="portfolio">{options}</select>'
        "</div>"
    )

    return f"""
<form method="get" action="{action}" class="stack">
  <div class="field-row">
    {portfolio_field}
  </div>
  <fieldset class="field">
    <legend>Objective</legend>
    <div class="radio-row">{objectives}</div>
  </fieldset>
  <fieldset class="field">
    <legend>Constraints</legend>
    <div class="field-row">
      <div class="field">
        <label for="opt-max">Maximum per holding (%)</label>
        <input type="number" step="any" min="0" max="100" id="opt-max"
               name="max_weight" value="{esc(max_weight)}">
      </div>
      <div class="field">
        <label for="opt-min">Minimum per holding (%)</label>
        <input type="number" step="any" min="0" max="100" id="opt-min"
               name="min_weight" value="{esc(min_weight)}">
      </div>
      <div class="field">
        <label for="opt-cash">Cash floor (%)</label>
        <input type="number" step="any" min="0" max="100" id="opt-cash"
               name="cash_floor" value="{esc(cash_floor)}">
      </div>
    </div>
    <label class="check">
      <input type="checkbox" name="long_only" value="1"
             {"checked" if long_only == "1" else ""}>
      <span>Long only</span>
    </label>
    <div class="field">
      <label for="opt-locked">Locked holdings</label>
      <input type="text" id="opt-locked" name="locked" value="{esc(locked)}"
             placeholder="AAPL, SPY" aria-describedby="opt-locked-h">
      <span class="hint" id="opt-locked-h">
        Comma-separated. A locked holding keeps exactly the weight it has now.
      </span>
    </div>
  </fieldset>
  {assumptions}
  <button class="btn primary" type="submit">{icon("target")} Optimise</button>
</form>
"""


def _result(request: Request, p: OptimizationProposal, portfolio_id: str) -> str:
    """The proposal, always beside what it would replace."""
    head = (
        '<tr><th>Holding</th><th class="num">Now</th><th class="num">Proposed</th>'
        '<th class="num">Change</th><th class="num">Risk share</th></tr>'
    )
    rows = "".join(
        "<tr>"
        f'<td>{esc(a.ticker)}'
        + (' <span class="chip bare">locked</span>' if a.locked else "")
        + "</td>"
        f'<td class="num">{d.pct(a.current_weight)}</td>'
        f'<td class="num"><b>{d.pct(a.proposed_weight)}</b></td>'
        f'<td class="num {"u-pos" if a.change > 0 else "u-neg" if a.change < 0 else ""}">'
        f"{d.signed_pct(a.change)}</td>"
        f'<td class="num">{d.pct(a.risk_share) if a.risk_share is not None else d.DASH}</td>'
        "</tr>"
        for a in p.allocations
    )
    table = d.table(
        head,
        rows,
        caption=f"{p.objective.label} proposal against the current allocation",
        sortable=True,
    )

    before_after = _comparison(p)
    stamp = _stamp(p)
    findings = "".join(
        d.callout(esc(f["text"]), icon_name="info") for f in p.findings
    )
    warnings = "".join(
        d.callout(esc(w), tone="warn", icon_name="alert") for w in p.warnings
    )

    body = d.section(before_after, heading="Before and after")
    body += d.section(
        table,
        heading="Proposed allocation",
        actions=_adopt_form(p, portfolio_id),
        note=(
            "Adopting this creates a new version of the portfolio, exactly as the "
            "builder would. The version you are looking at now is not changed, "
            "replaced or archived, and no trade is placed anywhere."
        ),
    )
    if findings or warnings:
        body += d.section(warnings + findings, heading="What to notice")
    body += d.section(stamp, heading="Assumptions this rests on")
    return body


def _comparison(p: OptimizationProposal) -> str:
    def row(label: str, before, after, fmt, *, better_low: bool = True) -> str:
        if before is None or after is None:
            return (
                f'<tr><th>{esc(label)}</th><td class="num">{d.DASH}</td>'
                f'<td class="num">{d.DASH}</td><td class="num">{d.DASH}</td></tr>'
            )
        delta = after - before
        improved = (delta < 0) if better_low else (delta > 0)
        tone = "u-pos" if improved else "u-neg" if delta else ""
        return (
            f'<tr><th>{esc(label)}</th>'
            f'<td class="num">{fmt(before)}</td>'
            f'<td class="num"><b>{fmt(after)}</b></td>'
            f'<td class="num {tone}">{fmt(delta) if delta else d.DASH}</td></tr>'
        )

    rows = row("Modeled volatility", p.current_volatility, p.proposed_volatility, d.pct)
    if p.current_expected_return is not None:
        rows += row(
            "Expected return (your assumption)",
            p.current_expected_return,
            p.proposed_expected_return,
            d.pct,
            better_low=False,
        )
        rows += row(
            "Sharpe ratio",
            p.current_sharpe,
            p.proposed_sharpe,
            lambda v: d.ratio(v),
            better_low=False,
        )

    table = d.table(
        '<tr><th>Measure</th><th class="num">Now</th><th class="num">Proposed</th>'
        '<th class="num">Change</th></tr>',
        rows,
        caption="Current portfolio against the proposal",
    )
    return table + d.callout(
        "<b>Modeled, not realized.</b> These are the volatilities the covariance "
        "implies at these fixed weights — not what either portfolio did or will do. "
        "The proposal has no track record, because it has never been held.",
        icon_name="info",
    )


def _stamp(p: OptimizationProposal) -> str:
    constraints = ", ".join(p.constraints.active) or "none"
    rows = [
        ("Objective", esc(p.objective.label)),
        ("Constraints applied", esc(constraints)),
        ("Turnover to reach it", d.pct(p.turnover) if p.turnover is not None else d.DASH),
        ("Gross exposure", d.pct(p.gross_exposure) if p.gross_exposure is not None else d.DASH),
        ("Risk window", f"{esc(p.window_start)} to {esc(p.window_end)}"),
        ("Observations", d.count(p.observations)),
        ("Risk model", f"<code>{esc(p.risk_config_hash[:16])}</code>"),
        ("Optimiser config", f"<code>{esc(p.config_hash[:16])}</code>"),
        ("Solver", f"{d.count(p.iterations)} iterations, {d.count(p.compute_ms)} ms"),
    ]
    if p.return_source is not None:
        rows.insert(2, ("Expected returns", esc(p.return_source.label)))
        rows.insert(
            3,
            (
                "Risk-free rate",
                d.pct(p.risk_free_rate) if p.risk_free_rate is not None else d.DASH,
            ),
        )
    body = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    note = ""
    if p.return_source is not None:
        note = d.callout(esc(p.return_source.caveat), tone="warn", icon_name="alert")
    return d.table("", body, kv=True, caption="What this proposal assumes") + note


def _adopt_form(p: OptimizationProposal, portfolio_id: str) -> str:
    weights = ",".join(f"{a.ticker}:{a.proposed_weight:.10f}" for a in p.allocations)
    return f"""
<form method="post" action="/strategies/adopt" class="inline-form">
  <input type="hidden" name="portfolio" value="{esc(portfolio_id)}">
  <input type="hidden" name="objective" value="{esc(p.objective.value)}">
  <input type="hidden" name="weights" value="{esc(weights)}">
  <input type="hidden" name="config_hash" value="{esc(p.config_hash)}">
  <input type="hidden" name="risk_hash" value="{esc(p.risk_config_hash)}">
  <button class="btn primary" type="submit">Adopt as a new version</button>
</form>
"""


# ------------------------------------------------------------------- adopting


@router.post("/strategies/adopt")
def adopt(
    request: Request,
    portfolio: str = Form(""),
    objective: str = Form(""),
    weights: str = Form(""),
    config_hash: str = Form(""),
    risk_hash: str = Form(""),
) -> Response:
    """Create a new version from a proposal. The only path from here into a book.

    The weights are re-read from the form rather than recomputed, and then
    *validated against a fresh optimisation* is deliberately **not** what happens:
    re-running would produce a different proposal if the data moved between the
    page load and the click, and adopting something the user never saw is worse
    than adopting something slightly stale. What they looked at is what they get,
    and the version note records the config hash it came from so the two can be
    told apart later.
    """
    who = require_principal(request)
    wanted = pipeline.parse_objective(objective)
    parsed: dict[str, float] = {}
    for pair in weights.split(","):
        ticker, _, raw = pair.partition(":")
        if not ticker.strip():
            continue
        try:
            # `require_number`, not `float`: `float("nan")` does not raise, and a
            # NaN weight survives every downstream guard to reach a saved version.
            parsed[ticker.strip()] = require_number(raw, field="weight")
        except NotANumber:
            return _back(portfolio, "That proposal could not be read.", ok=False)

    if not parsed or wanted is None:
        return _back(portfolio, "That proposal could not be read.", ok=False)

    from ramos.optimize.types import Allocation, OptimizationProposal as Proposal

    proposal = Proposal(
        objective=wanted,
        status=OptimizationStatus.OK,
        allocations=tuple(
            Allocation(ticker=t, current_weight=0.0, proposed_weight=w)
            for t, w in parsed.items()
        ),
        portfolio_id=portfolio,
        config_hash=config_hash,
        # Carried through the form so the saved version's note can name the risk
        # model the proposal was built against, not only the optimiser settings.
        risk_config_hash=risk_hash,
    )

    try:
        with session() as conn:
            version_id, version_no = pipeline.adopt(
                conn, proposal, user_id=who.user_id
            )
            log_activity(
                conn,
                ActivityKind.PROPOSAL_ADOPTED,
                f"Adopted a {wanted.label.lower()} proposal as version {version_no}",
                portfolio_id=portfolio,
                ref_type="optimizer",
                ref_id=config_hash,
                detail={
                    "objective": wanted.value,
                    "optimizer_config_hash": config_hash,
                    "version_no": version_no,
                    "version_id": version_id,
                },
            )
    except pipeline.PortfolioNotFound:
        return _back(portfolio, "That portfolio is not available.", ok=False)
    except pipeline.NotAdoptable as exc:
        # The same standard the builder holds a typed portfolio to, and the same
        # issue codes, so the message names what is actually wrong.
        return _back(portfolio, str(exc), ok=False)
    except ValueError as exc:
        return _back(portfolio, str(exc), ok=False)
    except DatabaseNotConfigured:
        return _back(portfolio, "The database is unreachable.", ok=False)
    except Exception:  # noqa: BLE001
        rid = request_id_of(request)
        log.exception("adopting a proposal failed [%s]", rid)
        return _back(portfolio, f"Could not save that version. Reference {rid}.", ok=False)

    return _back(
        portfolio,
        f"Saved as version {version_no}. The version it came from is untouched.",
    )


def _back(portfolio: str, message: str, *, ok: bool = True) -> RedirectResponse:
    key = "done" if ok else "error"
    return RedirectResponse(
        workspace.after_post(
            portfolio, "/strategies", "/strategies",
            f"{key}={quote(message)}",
        ),
        status_code=303,
    )


# --------------------------------------------------------------------- JSON


@router.get("/api/portfolios/{portfolio_id}/optimize")
def optimize_json(
    request: Request,
    portfolio_id: str,
    objective: str = "min_variance",
    max_weight: float = 1.0,
    min_weight: float = 0.0,
    cash_floor: float = 0.0,
    long_only: bool = True,
) -> Any:
    """The same proposal the screen renders, as JSON.

    Internal, not the public API: this is the shape the Strategies screen needs
    and it changes when that screen does. `/api/v1` has no optimizer route,
    deliberately — a proposal is a thing to look at and decide about, not a thing
    to fetch in a loop.
    """
    require_principal(request)
    wanted = pipeline.parse_objective(objective)
    if wanted is None:
        raise HTTPException(422, f"no objective {objective}")
    rules = Constraints(
        long_only=long_only,
        min_weight=max(0.0, min_weight),
        max_weight=max_weight or 1.0,
        cash_floor=max(0.0, cash_floor),
    )
    try:
        with session() as conn:
            return pipeline.propose(
                conn, portfolio_id, wanted, constraints=rules
            ).as_dict()
    except pipeline.PortfolioNotFound as exc:
        raise HTTPException(404, "no such portfolio") from exc

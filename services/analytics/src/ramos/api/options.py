"""The Options screen: contracts held, their Greeks, and what the risk model misses.

Presentation only. Two things this page works hardest to communicate, because both
are ways a reader could take the wrong number away:

**The unit of every total.** A portfolio vega of −215 means −215 currency units per
*one percentage point* of implied volatility, not per whole unit. The vendor quotes
it that way, and every total on this page states its unit next to the figure rather
than in a footnote.

**What the Risk screen's volatility does not include.** Phase 4's model is linear
in the underlying and has no volatility factor, so it describes a share exactly and
an option only for small moves. Saying so on the page is the whole of §61, and it
sits beside the numbers rather than at the bottom.
"""

from __future__ import annotations

import logging
from urllib.parse import quote as urlquote

from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ramos.api import design as d
from ramos.api import workspace
from ramos.api.design import esc, icon
from ramos.api.security import request_id_of, require_principal
from ramos.deliverables.format import NotANumber, require_number
from ramos.db import options as store
from ramos.db import portfolios as portfolio_store
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.options.aggregate import RISK_LIMITATION
from ramos.pipeline import options as pipeline

log = logging.getLogger(__name__)
router = APIRouter(tags=["options"])
#: The rail row this screen marks. Phase 9 moved every model-scoped screen
#: under Models, so the row it lights is Models rather than a row of its own —
#: the screen's own position is carried by the workspace navigation and the
#: breadcrumb, which name the model as well as the section.
SECTION = "models"


@router.get("/options", response_class=HTMLResponse)
def options_screen(
    request: Request, portfolio: str = "", error: str = "", done: str = ""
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
            body_payload = pipeline.payload(conn, chosen)
            rows = store.position_rows(conn, chosen)
    except DatabaseNotConfigured as exc:
        return HTMLResponse(
            d.database_down(
                str(exc).split("\n")[0][:160],
                title="Options",
                section_key=SECTION,
            )
        )
    except Exception:  # noqa: BLE001
        rid = request_id_of(request)
        log.exception("options screen failed [%s]", rid)
        return HTMLResponse(
            d.page(
                d.callout(
                    "<b>Not shown.</b> Something failed assembling this book's "
                    f"option exposure. Reference <code>{esc(rid)}</code>.",
                    tone="crit",
                    icon_name="alert",
                    alert=True,
                ),
                title="Options · Ramos",
                section=SECTION,
            ),
            status_code=500,
        )

    body = d.page_head(
        "Options",
        sub=(
            "Contracts held, valued and aggregated. Every figure is signed: a "
            "written option has negative delta and positive theta, which is what "
            "writing one is for."
        ),
    )
    if error:
        body += d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
    if done:
        body += d.callout(esc(done), icon_name="check")

    # The heading goes with the control. `d.section` emits its `<h2>` whether or
    # not the body is empty, so inside a workspace — where `_picker` correctly
    # returns nothing — this left a section titled "Portfolio" with nothing under
    # it, advertising a control that had been deliberately removed.
    picker = _picker(portfolios, chosen)
    if picker:
        body += d.section(picker, heading="Portfolio")

    if not body_payload["positions"]:
        body += d.callout(
            "No option positions in this portfolio. Add a contract below by its "
            "OCC symbol — the identifier the exchanges use, like "
            "<code>SPY261218C00800000</code>.",
            icon_name="info",
        )
    else:
        body += d.section(_totals(body_payload), heading="Portfolio Greeks")
        body += d.section(_positions(body_payload, rows, chosen), heading="Contracts")
        if body_payload["excluded"]:
            body += d.section(_excluded(body_payload), heading="Not included in the totals")
        if body_payload["findings"]:
            body += d.section(
                "".join(
                    d.callout(esc(f["text"]), icon_name="info")
                    for f in body_payload["findings"]
                ),
                heading="What to notice",
            )

    body += d.section(
        d.callout(esc(RISK_LIMITATION), tone="warn", icon_name="alert"),
        heading="What the risk model does not cover",
    )
    body += d.section(_add_form(chosen), heading="Add a contract")

    return HTMLResponse(
        d.page(
            body,
            title="Options · Ramos",
            section=SECTION,
            # `crumb="Options"` used to be passed here. It was a bare string where
            # every other caller passes `d.crumbs(...)`, so it rendered a word in
            # the topbar with none of the breadcrumb's markup — no `<nav>`, no
            # `aria-label`, no trail, nothing to go back to. Left empty, the shell
            # supplies the real one for the open model.
            #
            # `scripts=("js/app.js",)` was also passed, which loaded the
            # application script a second time: `page()` already emits it. Every
            # listener it installs was installed twice, so one click toggled a menu
            # open and shut. Both were pre-existing and neither was visible until
            # the breadcrumb became a tested invariant.
        )
    )


def _empty(*, unknown: bool = False) -> str:
    body = d.page_head("Options", sub="Option positions belong to a portfolio.")
    body += d.callout(
        "That portfolio is not available."
        if unknown
        else "No portfolios yet. Build one first.",
        icon_name="info",
    )
    return d.page(body, title="Options · Ramos", section=SECTION)


def _picker(portfolios: list[dict], chosen: str) -> str:
    # Phase 9: inside a model workspace the model is already named, in the rail
    # and in the breadcrumb. A second selector here is how two parts of one page
    # come to disagree about which model is on screen. On the legacy route, where
    # nothing has been chosen, it still renders.
    if workspace.active() is not None:
        return ""
    options = "".join(
        f'<option value="{esc(str(p["id"]))}"'
        f'{" selected" if str(p["id"]) == chosen else ""}>{esc(p["name"])}</option>'
        for p in portfolios
    )
    return f"""
<form method="get" action="/options" class="inline-form">
  <label class="sr-only" for="opt-pf">Portfolio</label>
  <select id="opt-pf" name="portfolio">{options}</select>
  <button class="btn" type="submit">Show</button>
</form>
"""


def _totals(payload: dict) -> str:
    """Each total beside its coverage and its unit."""
    rows = ""
    for total in payload["totals"]:
        value = (
            f'<b>{d.decimal(total["value"], 4)}</b>'
            if total["value"] is not None
            else f'<span class="muted">{d.DASH} unavailable</span>'
        )
        coverage = (
            '<span class="chip bare">complete</span>'
            if total["complete"]
            else f'<span class="chip warn">{total["covered"]} of {total["total"]}</span>'
        )
        rows += (
            f'<tr><th>{esc(total["name"].capitalize())}</th>'
            f'<td class="num">{value}</td>'
            f'<td>{coverage}</td>'
            f'<td><span class="hint">{esc(total["unit"])}</span></td></tr>'
        )

    table = d.table(
        '<tr><th>Greek</th><th class="num">Total</th><th>Coverage</th><th>Unit</th></tr>',
        rows,
        caption="Aggregated option Greeks, with the coverage behind each",
    )

    return table + d.callout(
        "<b>Vega is per percentage point.</b> A vega of −215 means the book loses "
        "about 215 currency units if implied volatility rises by one point — from "
        "12% to 13% — not by a whole unit. Delta and gamma are per $1 of "
        "underlying; theta is per calendar day.",
        icon_name="info",
    )


def _positions(payload: dict, rows: list[dict], portfolio_id: str) -> str:
    by_symbol = {r["symbol"]: r for r in rows}
    head = (
        '<tr><th>Contract</th><th class="num">Contracts</th><th class="num">Mark</th>'
        '<th class="num">Market value</th><th class="num">Delta</th>'
        '<th class="num">Gamma</th><th class="num">Vega</th><th class="num">Theta</th>'
        "<th>Status</th><th>Remove</th></tr>"
    )
    body = ""
    for position in payload["positions"]:
        contract = position["contract"]
        greeks = position["position_greeks"]
        stored = by_symbol.get(contract["symbol"])
        short = position["short"]
        body += (
            "<tr>"
            f'<td><code>{esc(contract["symbol"])}</code><br>'
            f'<span class="muted">{esc(contract["underlying"])} '
            f'{esc(contract["expiry"])} {contract["strike"]:g} '
            f'{esc(contract["right"].capitalize())}'
            f' &middot; &times;{contract["multiplier"]:g}</span></td>'
            f'<td class="num {"u-neg" if short else ""}">'
            f'{d.decimal(position["contracts"], 0)}'
            + (' <span class="chip neg">written</span>' if short else "")
            + "</td>"
            f'<td class="num">{d.money(position["mark"])}</td>'
            f'<td class="num">{d.money(position["market_value"])}</td>'
            f'<td class="num">{_g(greeks["delta"])}</td>'
            f'<td class="num">{_g(greeks["gamma"])}</td>'
            f'<td class="num">{_g(greeks["vega"])}</td>'
            f'<td class="num">{_g(greeks["theta"])}</td>'
            f'<td>{_status(position)}</td>'
            f'<td>{_remove_form(portfolio_id, stored["id"]) if stored else ""}</td>'
            "</tr>"
        )
    return d.table(
        head,
        body,
        caption="Option contracts held, with position-level Greeks",
        sortable=True,
    )


def _g(value) -> str:
    """A position-level Greek, or an explicit absence — never a zero."""
    if value is None:
        return f'<span class="muted" title="Not published">{d.DASH}</span>'
    return d.signed_decimal(value, 2)


def _status(position: dict) -> str:
    status = position["status"]
    if status == "ok":
        return '<span class="chip bare"><span class="dot"></span>Priced</span>'
    tone = "neg" if status in ("no_quote", "expired", "unknown_contract") else "warn"
    return (
        f'<span class="chip {tone}"><span class="dot bad"></span>'
        f'{esc(position["status_label"])}</span>'
    )


def _excluded(payload: dict) -> str:
    rows = "".join(
        f'<tr><td><code>{esc(e["symbol"])}</code></td><td>{esc(e["reason"])}</td></tr>'
        for e in payload["excluded"]
    )
    return d.table(
        "<tr><th>Contract</th><th>Why</th></tr>",
        rows,
        caption="Contracts excluded from the totals, and the reason for each",
    ) + d.callout(
        "These contribute nothing to the totals above — which is a different "
        "statement from contributing zero. Each total says how many positions it "
        "covers so that the difference is visible.",
        icon_name="info",
    )


def _remove_form(portfolio_id: str, position_id: str) -> str:
    return f"""
<form method="post" action="/options/remove" class="inline-form">
  <input type="hidden" name="portfolio" value="{esc(portfolio_id)}">
  <input type="hidden" name="position" value="{esc(position_id)}">
  <button class="btn ghost" type="submit">Remove</button>
</form>
"""


def _add_form(portfolio_id: str) -> str:
    return f"""
<form method="post" action="/options/add" class="stack">
  <input type="hidden" name="portfolio" value="{esc(portfolio_id)}">
  <div class="field-row">
    <div class="field">
      <label for="oc-symbol">OCC symbol</label>
      <input type="text" id="oc-symbol" name="symbol" required
             placeholder="SPY261218C00800000" autocomplete="off"
             aria-describedby="oc-symbol-h">
      <span class="hint" id="oc-symbol-h">
        Root, expiry as YYMMDD, C or P, then the strike in thousandths.
        A symbol that is not in that form is refused rather than guessed at.
      </span>
    </div>
    <div class="field">
      <label for="oc-count">Contracts</label>
      <input type="number" step="any" id="oc-count" name="contracts" required
             placeholder="-3" aria-describedby="oc-count-h">
      <span class="hint" id="oc-count-h">
        Negative for a written position. The sign carries all the way through.
      </span>
    </div>
  </div>
  <button class="btn primary" type="submit">{icon("plus")} Add contract</button>
</form>
"""


@router.post("/options/add")
def add_contract(
    request: Request,
    portfolio: str = Form(""),
    symbol: str = Form(""),
    contracts: str = Form(""),
) -> Response:
    require_principal(request)
    try:
        # Not `float()`: it accepts "nan" and "inf", and the database's own
        # `contracts <> 0` check accepts them too, because Postgres orders NaN
        # above every number.
        count = require_number(contracts, field="number of contracts")
    except NotANumber:
        return _back(portfolio, "That is not a number of contracts.", ok=False)
    if count == 0:
        return _back(
            portfolio,
            "A holding of zero contracts is not a holding. Remove it instead.",
            ok=False,
        )
    try:
        with session() as conn:
            if portfolio_store.get_portfolio(conn, portfolio) is None:
                return _back(portfolio, "That portfolio is not available.", ok=False)
            stored = store.add_position(
                conn, portfolio_id=portfolio, symbol=symbol.strip(), contracts=count
            )
    except DatabaseNotConfigured:
        return _back(portfolio, "The database is unreachable.", ok=False)

    if stored is None:
        return _back(
            portfolio,
            f"'{symbol.strip()}' is not an OCC option symbol. It should look like "
            "SPY261218C00800000 — root, YYMMDD, C or P, then eight digits of strike.",
            ok=False,
        )
    return _back(
        portfolio,
        "Contract added. Refresh quotes to price it — until then it shows as "
        "unpriced rather than as worthless.",
    )


@router.post("/options/remove")
def remove_contract(
    request: Request, portfolio: str = Form(""), position: str = Form("")
) -> Response:
    require_principal(request)
    try:
        with session() as conn:
            removed = store.remove_position(
                conn, portfolio_id=portfolio, position_id=position
            )
    except DatabaseNotConfigured:
        return _back(portfolio, "The database is unreachable.", ok=False)
    return _back(
        portfolio, "Contract removed." if removed else "Not found.", ok=removed
    )


@router.post("/options/refresh")
def refresh_quotes(request: Request, portfolio: str = Form("")) -> Response:
    """Fetch current quotes and Greeks for every contract this workspace holds."""
    require_principal(request)
    try:
        with session() as conn:
            result = pipeline.refresh(conn)
    except DatabaseNotConfigured:
        return _back(portfolio, "The database is unreachable.", ok=False)
    except Exception:  # noqa: BLE001
        rid = request_id_of(request)
        log.exception("option refresh failed [%s]", rid)
        return _back(portfolio, f"The refresh failed. Reference {rid}.", ok=False)

    message = f"{result.quoted} contract(s) repriced."
    if result.not_found:
        message += (
            f" {len(result.not_found)} not found in the provider's active list, so "
            "they stay unpriced rather than being valued at zero."
        )
    if result.errors:
        message += f" Errors: {', '.join(result.errors)}."
    return _back(portfolio, message, ok=result.ok)


def _back(portfolio: str, message: str, *, ok: bool = True) -> RedirectResponse:
    key = "done" if ok else "error"
    return RedirectResponse(
        # The id is passed raw. Four of the six `after_post` call sites already
        # did, Starlette quotes every redirect target on the way out, and having
        # two spellings of the same argument in one codebase is how the next
        # reader concludes one of them must be wrong.
        workspace.after_post(
            portfolio, "/options", "/options", f"{key}={urlquote(message)}"
        ),
        status_code=303,
    )


# --------------------------------------------------------------------- JSON


@router.get("/api/portfolios/{portfolio_id}/options")
def options_json(request: Request, portfolio_id: str) -> Any:
    """One book's option exposure, as JSON. The same payload the screen renders."""
    require_principal(request)
    try:
        with session() as conn:
            if portfolio_store.get_portfolio(conn, portfolio_id) is None:
                raise HTTPException(404, "no such portfolio")
            return pipeline.payload(conn, portfolio_id)
    except DatabaseNotConfigured as exc:
        raise HTTPException(503, "the database is unreachable") from exc

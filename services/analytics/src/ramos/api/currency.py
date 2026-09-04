"""Currency settings: a portfolio's base currency, and the exchange rates.

Small on purpose. The currency *machinery* is real — `ramos/fx/` converts prices
before returns are computed, so an FX move is inside every observation the risk
model sees — but this deployment has **no automatic rate source**. The vendor this
system uses publishes no FX series: `/api/forex/*` returns 404 and the economy
endpoint's indicator list contains no currency pair. That was verified against the
live API rather than assumed.

So rates are entered, and this screen is where. That is an honest answer to §63:
the conversion is arithmetic that works when rates exist, not a three-letter label
attached to unconverted values, and a portfolio whose holdings trade in a currency
with no stored rate reports its returns as unavailable for those days rather than
silently treating the rate as 1.0.
"""

from __future__ import annotations

import logging
from datetime import date
from urllib.parse import quote as urlquote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from ramos.api import design as d
from ramos.api.design import esc, icon
from ramos.api.security import request_id_of, require_principal
from ramos.deliverables.format import NotANumber, require_number
from ramos.db import fx as store
from ramos.db import portfolios as portfolio_store
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.fx.convert import FX_MISSING_NOTE, FX_RISK_NOTE
from ramos.fx.types import DEFAULT_CURRENCY, QUOTE_CONVENTION

log = logging.getLogger(__name__)
router = APIRouter(tags=["currency"])


@router.get("/api/fx")
def fx_rates(request: Request) -> Response:
    """Stored rate series, and which currencies the data actually involves."""
    require_principal(request)
    try:
        with session() as conn:
            pairs = store.available_pairs(conn)
            in_use = store.currencies_in_use(conn)
    except DatabaseNotConfigured as exc:
        return JSONResponse({"detail": str(exc)}, status_code=503)

    return JSONResponse(
        {
            "quote_convention": QUOTE_CONVENTION,
            "default_currency": DEFAULT_CURRENCY,
            "pairs": [
                {
                    **p,
                    "first": p["first"].isoformat() if p["first"] else None,
                    "last": p["last"].isoformat() if p["last"] else None,
                }
                for p in pairs
            ],
            "in_use": in_use,
            "automatic_source": None,
            "missing_policy": FX_MISSING_NOTE,
            "risk_note": FX_RISK_NOTE,
            "note": (
                "This deployment's market-data provider publishes no exchange "
                "rates — verified against the live API, not assumed. Rates are "
                "entered under Settings and none is invented."
            ),
        }
    )


def _back(message: str, *, ok: bool = True) -> RedirectResponse:
    key = "done" if ok else "error"
    return RedirectResponse(f"/settings?{key}={urlquote(message)}", status_code=303)


@router.post("/settings/currency")
def set_base_currency(
    request: Request, portfolio: str = Form(""), currency: str = Form("")
) -> Response:
    """Set one portfolio's reporting currency."""
    require_principal(request)
    try:
        with session() as conn:
            changed = store.set_base_currency(conn, portfolio, currency)
    except store.UnknownCurrency as exc:
        return _back(str(exc), ok=False)
    except DatabaseNotConfigured:
        return _back("The database is unreachable.", ok=False)

    if not changed:
        return _back("That portfolio is not available.", ok=False)
    return _back(
        f"Base currency set to {currency.strip().upper()}. Holdings that trade in "
        "another currency need a stored rate for every day, or those days report "
        "as uncovered rather than being converted at 1.0."
    )


@router.post("/settings/fx")
def add_rate(
    request: Request,
    base: str = Form(""),
    quote: str = Form(""),
    day: str = Form(""),
    rate: str = Form(""),
) -> Response:
    """Record one exchange rate, in the canonical direction."""
    require_principal(request)
    try:
        when = date.fromisoformat(day.strip())
    except ValueError:
        return _back("That is not a date in YYYY-MM-DD form.", ok=False)
    try:
        # Not `float()`: NaN passes it, passes `rate <= 0` in Python, and passes
        # `CHECK (rate > 0)` in Postgres.
        value = require_number(rate, field="rate")
    except NotANumber:
        return _back("That is not a rate.", ok=False)

    try:
        with session() as conn:
            store.record_rate(
                conn, base=base, quote=quote, day=when, rate=value, source="manual"
            )
    except store.UnknownCurrency as exc:
        return _back(str(exc), ok=False)
    except DatabaseNotConfigured:
        return _back("The database is unreachable.", ok=False)

    return _back(
        f"Recorded: one {base.strip().upper()} buys {value:g} "
        f"{quote.strip().upper()} on {when.isoformat()}."
    )


def settings_panel(request: Request) -> str:
    """The currency block for the Settings screen.

    Rendered there rather than on a screen of its own: this is configuration, and
    a whole navigation entry for two forms would overstate it.
    """
    try:
        with session() as conn:
            pairs = store.available_pairs(conn)
            in_use = store.currencies_in_use(conn)
            portfolios = portfolio_store.list_portfolios(conn)
    except Exception:  # noqa: BLE001 - the panel is one section of a larger page
        log.exception("currency panel failed [%s]", request_id_of(request))
        return d.callout(
            "Currency settings are unavailable right now.", tone="warn", icon_name="alert"
        )

    bases = set(in_use["portfolio_base"]) | set(in_use["security"])
    single = bases <= {DEFAULT_CURRENCY}

    state = d.callout(
        (
            f"<b>Everything here is {esc(DEFAULT_CURRENCY)}.</b> Every portfolio "
            "reports in it and every holding trades in it, so no conversion "
            "happens and no rate is needed. The figures on every screen are the "
            "same numbers they were before currency support existed."
        )
        if single
        else (
            "<b>More than one currency is in use.</b> Holdings that trade in a "
            "currency other than their portfolio's base need a stored rate for "
            "every day in the window. Days without one are reported as uncovered."
        ),
        icon_name="info" if single else "alert",
        tone="" if single else "warn",
    )

    rows = "".join(
        f"<tr><td><code>{esc(p['base'])}/{esc(p['quote'])}</code></td>"
        f'<td class="num">{d.count(p["observations"])}</td>'
        f'<td class="mono">{d.day(p["first"])}</td>'
        f'<td class="mono">{d.day(p["last"])}</td>'
        f"<td>{esc(p['source'])}</td></tr>"
        for p in pairs
    )
    table = (
        d.table(
            '<tr><th>Pair</th><th class="num">Observations</th><th>From</th>'
            "<th>To</th><th>Source</th></tr>",
            rows,
            caption="Stored exchange-rate series",
        )
        if pairs
        else d.callout(
            "No exchange rates stored. This deployment's market-data provider "
            "publishes none — its forex endpoints answer 404, verified against the "
            "live API — so rates are entered here or not at all. Nothing is "
            "assumed in their absence.",
            icon_name="info",
        )
    )

    options = "".join(
        f'<option value="{esc(str(p["id"]))}">{esc(p["name"])}</option>'
        for p in portfolios
    )

    return f"""
{state}
{table}
<p class="hint"><b>Direction.</b> {esc(QUOTE_CONVENTION)} There is one row per
pair — the inverse is computed, never stored, so the two can never disagree.</p>
<div class="field-row">
  <form method="post" action="/settings/fx" class="stack">
    <fieldset class="field">
      <legend>Record a rate</legend>
      <div class="field-row">
        <div class="field">
          <label for="fx-base">Base</label>
          <input type="text" id="fx-base" name="base" maxlength="3" placeholder="EUR"
                 pattern="[A-Za-z]{{3}}" required>
        </div>
        <div class="field">
          <label for="fx-quote">Quote</label>
          <input type="text" id="fx-quote" name="quote" maxlength="3" placeholder="USD"
                 pattern="[A-Za-z]{{3}}" required>
        </div>
        <div class="field">
          <label for="fx-day">Day</label>
          <input type="date" id="fx-day" name="day" required>
        </div>
        <div class="field">
          <label for="fx-rate">Rate</label>
          <input type="number" step="any" id="fx-rate" name="rate" required
                 aria-describedby="fx-rate-h">
          <span class="hint" id="fx-rate-h">Quote units per one base unit.</span>
        </div>
      </div>
    </fieldset>
    <button class="btn" type="submit">{icon("plus")} Record</button>
  </form>
  <form method="post" action="/settings/currency" class="stack">
    <fieldset class="field">
      <legend>Portfolio base currency</legend>
      <div class="field-row">
        <div class="field">
          <label for="bc-portfolio">Portfolio</label>
          <select id="bc-portfolio" name="portfolio">{options}</select>
        </div>
        <div class="field">
          <label for="bc-currency">Currency</label>
          <input type="text" id="bc-currency" name="currency" maxlength="3"
                 value="{esc(DEFAULT_CURRENCY)}" pattern="[A-Za-z]{{3}}" required>
        </div>
      </div>
    </fieldset>
    <button class="btn" type="submit">Set</button>
  </form>
</div>
<p class="hint">{esc(FX_RISK_NOTE)}</p>
"""

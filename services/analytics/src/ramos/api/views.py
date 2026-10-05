"""Server-rendered portfolio screens.

Thin. Every screen reads a draft out of the form, hands it to `ramos.portfolio`
and renders what comes back — no weight arithmetic, no validation logic and no
market-data access lives here. That is the rule the brief set out, and it is what
lets the same behaviour be driven from the JSON API, a future web app or an
agent.

**Percent lives only in this file.** Inputs are typed and read in percent because
that is how allocations are written; the conversion happens at the boundary and
everything inward of it is a fraction. See `portfolio.types` for why.

The builder works with JavaScript switched off: every action is a submit button
and the server re-renders. `static/js/builder.js` keeps the weight total live
while typing and grows the table as you fill the last row — both enhancements,
because a builder that only tells you the total after a round trip makes you
count in your head.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ramos.alignment import modelscale
from ramos.api import design as d
from ramos.api import funds as funds_ui
from ramos.api import workspace
from ramos.pipeline import enrichment as enrichment_pipeline
from ramos.pipeline import funds as funds_pipeline
from ramos.api.design import esc, icon
from ramos.db import portfolios as store
from ramos.db.portfolios import UnknownTickerError
from ramos.pipeline.onboard import onboard_missing
from ramos.pipeline.portfolio import resolve_draft
from ramos.portfolio.cash import CASH_LABEL
from ramos.portfolio import (
    ConstructionMode,
    concentration,
    Holding,
    PortfolioDraft,
    PortfolioView,
    RebalancePolicy,
    Side,
    equal_weights,
    exposure_by,
    normalize_weights,
    parse_holdings,
    to_holdings,
)

log = logging.getLogger(__name__)

router = APIRouter(tags=["screens"])

#: Blank rows offered on a new portfolio. Enough to feel like a table rather than
#: a single lonely input, few enough not to look like a form to fill in
#: completely.
STARTER_ROWS = 4

#: The builder's scripts. Named here rather than inlined so the browser caches
#: them and a designer can open them as files.
BUILDER_SCRIPTS = ("js/builder.js",)


def _conn():
    from ramos.db.engine import session

    return session()


def _health() -> str:
    """The database chip in the top bar.

    Cheap: these screens are already inside a transaction by the time they
    render, so a screen that got this far has a working connection by
    construction.
    """
    return d.health_chip(True)


# ------------------------------------------------------------------ form <-> draft


def _risk_from_form(form: Any) -> tuple[str, str]:
    """The two Risk Score Range fields, raw and untouched.

    STRINGS, NOT NUMBERS, and that is the point. A refused entry has to be
    rendered back into the form exactly as the portfolio manager typed it --
    parsing here and re-rendering the parsed value would quietly correct `8.5`
    to `8` in the box while the message said it was rejected, and clearing the
    box on a refusal is how somebody saves a model with no classification
    while believing they set one.

    `alignment.modelscale.parse_risk_range` does the deciding, once, at save.
    """
    return (
        str(form.get("risk_score_min") or "").strip(),
        str(form.get("risk_score_max") or "").strip(),
    )


def _risk_bounds(
    raw_min: str, raw_max: str
) -> tuple[int | None, int | None, str]:
    """`(min, max, error)` for a save. Both blank is a valid, unclassified model.

    Three outcomes and the caller can tell them apart: a range to store, no
    range at all, and a refusal with a sentence for the form. The refusal is
    returned rather than raised because every caller is a form handler whose
    job is to re-render with a message -- an exception here would have to be
    caught in each of them and turned back into this.

    ONE BOUND BLANK IS A REFUSAL, not an unclassified model. Somebody who
    typed a minimum and tabbed away meant to classify this model, and silently
    storing nothing would lose that with no sign it had happened.
    """
    if not raw_min and not raw_max:
        return None, None, ""
    try:
        parsed = modelscale.parse_risk_range(raw_min or None, raw_max or None)
    except modelscale.RiskRangeError as exc:
        return None, None, f"Risk Score Range: {exc}"
    return parsed.low, parsed.high, ""


def _draft_from_form(form: Any) -> PortfolioDraft:
    """Read a submitted builder form back into a draft.

    Tolerates half-finished input on purpose: a row with a ticker and no weight,
    or a weight and no ticker, must survive the round trip so the user's typing
    is not thrown away by clicking "add row".
    """
    mode = ConstructionMode(form.get("construction_mode") or "weight_model")

    tickers = form.getlist("ticker")
    weights = form.getlist("weight")
    quantities = form.getlist("quantity")
    sides = form.getlist("side")

    holdings: list[Holding] = []
    for i, raw_ticker in enumerate(tickers):
        ticker = (raw_ticker or "").strip().upper()
        weight = _percent_to_fraction(_at(weights, i))
        quantity = _float_or_none(_at(quantities, i))
        if not ticker and weight is None and quantity is None:
            continue  # an untouched blank row
        holdings.append(
            Holding(
                ticker=ticker or "?",
                target_weight=weight,
                quantity=quantity,
                side=Side(_at(sides, i) or "long"),
            )
        )

    # Cash is its own field and never joins the parallel row arrays, so a user who
    # types the ticker CASH gets Pathward Financial like any other security.
    # A present-but-empty box is a cash row the user is still filling in, so it
    # stays 0.0 rather than vanishing on the next click.
    cash_weight = None
    if "cash_weight" in form:
        raw_cash = (form.get("cash_weight") or "").strip()
        cash_weight = _percent_to_fraction(raw_cash)
        if cash_weight is None:
            # A blank box is a cash row still being filled in, and stays 0.0. Text
            # that is not a number is a typo, and must not become a confident 0%:
            # on a book whose securities already total 100% that would validate,
            # save, and take the typo with it. NaN is unrepresentable as a weight,
            # so validation refuses it by name rather than rounding it away.
            cash_weight = 0.0 if not raw_cash else float("nan")

    threshold = _int_or_none(form.get("rebalance_threshold_bps"))
    return PortfolioDraft(
        name=(form.get("name") or "").strip(),
        description=(form.get("description") or "").strip() or None,
        construction_mode=mode,
        rebalance_policy=RebalancePolicy(form.get("rebalance_policy") or "quarterly"),
        rebalance_threshold_bps=threshold,
        cash=_float_or_none(form.get("cash")) or 0.0,
        cash_weight=cash_weight,
        holdings=tuple(holdings),
    )


def _at(values: list[str], i: int) -> str | None:
    return values[i] if i < len(values) else None


def _percent_to_fraction(raw: str | None) -> float | None:
    value = _float_or_none(raw)
    return None if value is None else value / 100.0


def _float_or_none(raw: str | None) -> float | None:
    text = (raw or "").strip().replace(",", "").replace("%", "").replace("$", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _int_or_none(raw: str | None) -> int | None:
    value = _float_or_none(raw)
    return None if value is None else int(value)


def _weight_field(fraction: float | None) -> str:
    """A weight as the user should see it in an input: percent, no trailing zeros.

    `0.25` renders as `25`, not `25.0000`. A field that rewrites what was typed
    into a longer equivalent every round trip reads as the form fighting the
    user.
    """
    if fraction is None:
        return ""
    text = f"{fraction * 100:.4f}".rstrip("0").rstrip(".")
    return text or "0"


#: Percent and money formatting are the design layer's job, so the screens use
#: the shared formatters rather than keeping private copies that drift.
_pct = d.pct
_money = d.money


# ------------------------------------------------------------------- fragments


def _weight_meter(view: PortfolioView) -> str:
    """The number that decides whether the portfolio can be saved.

    Stated as text first, with the bar as support. A bar alone cannot distinguish
    99.4% from 100%, and that is exactly the difference that matters here.
    """
    if view.draft.construction_mode is ConstructionMode.POSITION_ACTUAL:
        positions = len(view.holdings)
        return (
            '<div class="meter">'
            f'<span class="meter-v">{_money(view.total_value)}</span>'
            f'<span class="meter-note">market value across {positions} '
            f'position{"s" if positions != 1 else ""}</span>'
            "</div>"
        )

    total = view.validation.weight_total
    balanced = abs(total - 1.0) <= 1e-4
    fill = max(0.0, min(1.0, abs(total)))

    # An untouched form is neither balanced nor wrong. Rendering "0.00%" in red
    # with "100.00 points under" before a character has been typed tells someone
    # their blank form is broken, which trains them to ignore the one number on
    # this screen that decides whether the portfolio can be saved.
    untouched = not view.holdings and not view.draft.name.strip()
    if untouched:
        state, note = "", "no holdings yet"
    elif balanced:
        state, note = "ok", "balanced"
    else:
        gap = (total - 1.0) * 100
        state = "off"
        note = f"{abs(gap):.2f} points {'over' if gap > 0 else 'under'}"

    # `data-untouched` tells the enhancement script not to overwrite the neutral
    # state on load. Without it, builder.js recomputes on first paint, finds a
    # total of zero and paints the blank form red — the very thing the server just
    # decided not to do.
    flag = " data-untouched" if untouched else ""
    return (
        f'<div class="{("meter " + state).strip()}" id="meter"{flag}>'
        f'<span class="meter-v" id="meter-value">{_pct(total)}</span>'
        f'<span class="meter-track"><span class="meter-fill" id="meter-fill" '
        f'style="--fill:{fill:.4f}"></span></span>'
        f'<span class="meter-note" id="meter-note">{esc(note)}</span>'
        "</div>"
    )


def _issue_list(view: PortfolioView) -> str:
    """Validation output, or nothing at all on an untouched form.

    A new portfolio is empty and therefore invalid, but telling someone their
    blank form is wrong before they have typed a character trains them to ignore
    the panel that will later carry something worth reading.
    """
    if not view.draft.name.strip() and not view.holdings:
        return ""

    issues = view.validation.issues
    if not issues:
        return ""
    items = "".join(
        f'<li><span class="lvl lvl-{i.severity.value}">{i.severity.value}</span>'
        f"<span>{esc(i.message)}</span></li>"
        for i in issues
    )
    return f'<ul class="issues">{items}</ul>'


def _unknown_tickers(view: PortfolioView) -> list[str]:
    return [
        i.ticker for i in view.validation.errors
        if i.code == "unknown_ticker" and i.ticker
    ]


def _onboard_prompt(view: PortfolioView) -> str:
    """Offer to fetch the securities the draft names but the spine lacks.

    Placed next to the error rather than on a settings page: "we do not have this
    ticker" is only useful beside the means of getting it. Still a deliberate
    click — onboarding goes over the network and classifies an adjustment basis,
    which should not happen invisibly while someone is typing. It takes seconds,
    so the button says so and reports its own progress.
    """
    missing = _unknown_tickers(view)
    if not missing:
        return ""
    listed = ", ".join(missing[:8])
    more = f" and {len(missing) - 8} more" if len(missing) > 8 else ""
    noun = "security" if len(missing) == 1 else "securities"
    return d.callout(
        f"<b>{len(missing)} {noun} not in the data spine:</b> "
        f'<span class="mono">{esc(listed)}</span>{more}. Fetching pulls about twenty '
        "years of history, classifies the adjustment basis and repairs bad bars, so it "
        "takes a few seconds each."
        '<div class="actions" style="margin-top:var(--s-3)">'
        '<button type="submit" class="btn" name="action" value="onboard" '
        'data-pending-label="Fetching…" data-idle-label="Fetch these securities">'
        f'{icon("refresh")}<span class="btn-label">Fetch these securities</span>'
        "</button></div>",
        tone="warn",
        icon_name="alert",
    )


def _classification(
    facts: Any, linkable: frozenset[str], fund_identities: frozenset[str]
) -> str:
    """The Sector cell, and for a fund the way into its composition.

    **This column used to call `d.sector_cell` directly**, so a fund rendered
    as the marked gap `unclassified` -- correct about `sector_canonical`, and a
    dead end. A fund has no issuer, so the vendor taxonomy has no sector for
    it; the thing Ramos actually knows about EGGQ is its Bloomberg composition,
    and the fund-detail screen that shows it was unreachable from the table
    that named it. `api/analytics.py` had been routed through
    `classification_cell` for exactly this reason since RC7; the Holdings tab
    was not, and it is the screen people open first.

    The model comes from the ambient workspace rather than a parameter: this
    builder also renders outside one -- the legacy `/portfolios/{id}` path and
    a brand-new draft -- and there the destination does not exist, so the cell
    correctly stays plain text. A href nobody can follow is worse than none.

    No role lookup here, deliberately. The Analytics screen passes the firm's
    product labels because it already holds them; adding a per-render query to
    an editable form-grid would buy a word and cost a round trip on every
    keystroke-driven re-render.
    """
    if not facts.known:
        return d.DASH
    # CLICKABLE IFF RESOLVABLE. A confirmed fund is not enough: the drill-down
    # authorizes on a persisted position of the CURRENT version, so a ticker
    # typed into the builder and not yet saved -- or one held by an older
    # version -- would answer 404. `linkable` is that same set, so the offer
    # and the refusal cannot disagree. Offering navigation the destination
    # will not honour is worse than plain text.
    ws = workspace.active() if facts.ticker.upper() in linkable else None
    try:
        return funds_ui.classification_cell(
            facts.ticker,
            role=None,
            sector=facts.sector,
            model_id=ws.model_id if ws is not None else None,
            asset_type=facts.asset_type,
            # A STORED COMPOSITION IS THE OTHER HALF OF BEING A FUND.
            # `asset_type` answers for SPY and CLIP and does not answer at
            # all for the firm's own EGG* products, which no vendor typed.
            # Before this was passed they linked here only because
            # `classification_cell` let a product LABEL stand in for the
            # structural test -- which is exactly why they linked on this
            # screen and not on the advisor's. Same evidence on both now.
            is_fund=facts.ticker.upper() in fund_identities,
        )
    except Exception:  # noqa: BLE001
        # ONE CELL, NEVER THE TABLE. `enrichment/etf.py::_asset_kind` already
        # makes this point about itself: a type error raised while rendering a
        # holdings table takes out the whole screen rather than one cell, and
        # the Holdings tab is the only route into a model. The line this
        # replaced could not raise; this one reaches four functions, so the
        # margin that made it safe has to be restored explicitly rather than
        # inferred from today's type contracts.
        log.exception("holdings: classification cell failed for %s", facts.ticker)
        return d.sector_cell(facts.sector, facts.ticker)


def _holdings_editor(
    view: PortfolioView,
    *,
    extra_rows: int = 0,
    linkable: frozenset[str] = frozenset(),
    fund_identities: frozenset[str] = frozenset(),
) -> str:
    """The holdings table, which is also the form.

    Editable cells and resolved facts in one grid rather than a form beside a
    preview: the price and the sector are what tell you whether the weight you
    just typed is the weight you meant, and they are useless one panel away from
    it.
    """
    mode = view.draft.construction_mode
    is_model = mode is ConstructionMode.WEIGHT_MODEL

    rows = []
    cash_row = _cash_row(view) if view.draft.cash_weight is not None else ""
    for i, h in enumerate(view.holdings):
        facts = h.facts
        issues = view.validation.for_ticker(h.ticker)
        invalid = ' aria-invalid="true"' if any(x.severity.value == "error" for x in issues) else ""
        title = " ".join(x.message for x in issues)
        title_attr = f' title="{esc(title)}"' if title else ""

        weight_value = _weight_field(h.holding.target_weight)
        quantity_value = "" if h.quantity is None else f"{h.quantity:g}"
        ticker_value = esc(h.ticker) if h.ticker != "?" else ""

        if is_model:
            size_cell = (
                '<input class="num-in" type="text" inputmode="decimal" name="weight"'
                f' value="{weight_value}" aria-label="weight for {ticker_value}" data-weight>'
                f'<input type="hidden" name="quantity" value="{quantity_value}">'
            )
        else:
            # The unused measure still posts, so switching sizing mode does not
            # silently discard the weights the user already typed.
            size_cell = (
                '<input class="num-in" type="text" inputmode="decimal" name="quantity"'
                f' value="{quantity_value}" aria-label="quantity for {ticker_value}">'
                f'<input type="hidden" name="weight" value="{weight_value}">'
            )

        rows.append(
            "<tr>"
            '<td class="tick"><input class="mono-in" type="text" name="ticker"'
            f' value="{ticker_value}" list="tickers" aria-label="ticker"'
            f' autocapitalize="characters" spellcheck="false"{invalid}{title_attr}></td>'
            f'<td class="name" data-resolved>{esc(facts.name or d.DASH)}</td>'
            f"<td data-resolved>"
            f"{_classification(facts, linkable, fund_identities)}</td>"
            f'<td><select name="side" aria-label="side for {ticker_value}">'
            f'<option value="long"{"" if h.is_short else " selected"}>long</option>'
            f'<option value="short"{" selected" if h.is_short else ""}>short</option>'
            "</select></td>"
            f'<td class="num">{size_cell}</td>'
            f'<td class="num mono" data-resolved>{_money(facts.price)}</td>'
            f'<td class="num mono" data-resolved>{_pct(h.weight)}</td>'
            f'<td><button type="submit" name="action" value="remove:{i}"'
            f' class="linkish" aria-label="remove {ticker_value}">Remove</button></td>'
            "</tr>"
        )

    for _ in range(extra_rows):
        rows.append(
            "<tr>"
            '<td class="tick"><input class="mono-in" type="text" name="ticker" '
            'list="tickers" aria-label="ticker" autocapitalize="characters" '
            'spellcheck="false" placeholder="Add"></td>'
            f'<td class="name" data-resolved>{d.DASH}</td>'
            f'<td data-resolved>{d.DASH}</td>'
            '<td><select name="side"><option value="long">long</option>'
            '<option value="short">short</option></select></td>'
            f'<td class="num"><input class="num-in" type="text" inputmode="decimal" '
            f'name="{"weight" if is_model else "quantity"}" aria-label="size" '
            f'{"data-weight" if is_model else ""}>'
            f'<input type="hidden" name="{"quantity" if is_model else "weight"}" value=""></td>'
            f'<td class="num mono" data-resolved>{d.DASH}</td>'
            f'<td class="num mono" data-resolved>{d.DASH}</td><td></td>'
            "</tr>"
        )

    size_header = "Weight %" if is_model else "Quantity"
    return (
        '<div class="table-wrap tall"><table data-holdings>'
        "<thead><tr>"
        "<th>Ticker</th><th>Name</th><th>Sector</th><th>Side</th>"
        f'<th class="num">{size_header}</th><th class="num">Price</th>'
        '<th class="num">Weight</th><th><span class="u-sr">Actions</span></th>'
        "</tr></thead>"
        f"<tbody>{''.join(rows)}{cash_row}</tbody></table></div>"
    )


def _cash_row(view: PortfolioView) -> str:
    """The explicit USD cash row.

    Built from `draft.cash_weight` rather than from `view.holdings`, because cash is
    not a holding -- which is what keeps it out of security resolution, the vendor
    refresh, the covariance matrix, the scenario coverage test and the Strategies
    universe without any of those modules knowing it exists.

    It posts one field, `cash_weight`, and joins none of the parallel row arrays, so
    a manager who types the ticker CASH gets Pathward Financial and not this row.
    """
    issues = [
        i
        for i in view.validation.issues
        if i.field == "cash_weight" and i.severity.value == "error"
    ]
    invalid = ' aria-invalid="true"' if issues else ""
    title = " ".join(i.message for i in issues)
    title_attr = f' title="{esc(title)}"' if title else ""
    weight_value = _weight_field(view.draft.cash_weight)

    return (
        '<tr class="cash-row">'
        f'<td class="tick"><span class="tag">{esc(CASH_LABEL)}</span></td>'
        f'<td class="name" data-resolved>{esc(CASH_LABEL)}</td>'
        '<td data-resolved><span class="tag">Cash</span></td>'
        f'<td>{d.absent("Cash is always held long.")}</td>'
        '<td class="num"><input class="num-in" type="text" inputmode="decimal"'
        f' name="cash_weight" value="{weight_value}"'
        f' aria-label="weight for {esc(CASH_LABEL)}" data-weight{invalid}{title_attr}></td>'
        f'<td class="num mono" data-resolved>{d.absent("Cash has no market price.")}</td>'
        f'<td class="num mono" data-resolved>{_pct(view.cash_weight)}</td>'
        '<td><button type="submit" name="action" value="remove_cash"'
        f' class="linkish" aria-label="remove {esc(CASH_LABEL)}">Remove</button></td>'
        "</tr>"
    )


def _sector_label(name: str) -> str:
    """Mark an unmapped sector as the data gap it is.

    Half a portfolio sitting in "Unclassified" is not a sector call, it is the
    vendor taxonomy failing on ETFs. Rendering it like a real sector would let a
    gap read as a finding. Same treatment the data-spine screen gives it, so the
    two agree.
    """
    if name == "Unclassified":
        return f'<span class="bar-k">{d.sector_cell(name)}</span>'
    return f'<span class="bar-k" title="{esc(name)}">{esc(name)}</span>'


def _summary_panel(view: PortfolioView) -> str:
    """Diversification and window facts.

    Every number here is arithmetic over the holdings — nothing is a return or a
    risk statistic, because those are Phase 2 and approximating them would be
    worse than their absence.

    `effective holdings` is 1/HHI over gross weights: "this behaves like N
    equally weighted positions". An advisor can say that out loud, unlike the
    index itself. Gross rather than net, so a long/short book cannot report
    itself perfectly diversified through cancellation.
    """
    if not view.holdings:
        return ""

    c = concentration(view)
    val = view.validation
    window = d.DASH
    if val.common_start and val.common_end:
        window = (
            f"{d.day(val.common_start)} to {d.day(val.common_end)} "
            f"({d.years(val.common_start, val.common_end)})"
        )

    stats = [
        ("gross", _pct(view.gross_exposure, 1)),
        ("net", _pct(view.net_exposure, 1)),
        ("long / short", f"{view.long_count} / {view.short_count}"),
        ("effective holdings", f"{c['effective_holdings']:.1f}"),
        ("top 5", _pct(c["top_5"], 1)),
        ("shared history", window),
    ]
    cells = "".join(
        f'<div class="stat"><span class="stat-k">{esc(k)}</span>'
        f'<span class="stat-v">{esc(v)}</span></div>'
        for k, v in stats
    )
    return d.section(
        f'<div class="panel"><div class="panel-body"><div class="stat-row">{cells}</div></div></div>',
        heading="Composition",
        meta="no return or risk statistics until phase 2",
        note="Shared history is the window every holding can cover: it starts at the "
             "latest of each holding's IPO and first stored bar. A single recent listing "
             "caps what the whole portfolio can honestly be measured over.",
    )


def _exposure_panel(view: PortfolioView) -> str:
    sectors = exposure_by(view, "sector")
    if not sectors or all(abs(v) < 1e-9 for v in sectors.values()):
        return ""
    peak = max(abs(v) for v in sectors.values()) or 1.0
    rows = "".join(
        '<div class="bar-row">'
        f"{_sector_label(name)}"
        f'<span class="bar-track"><span class="bar-fill{" negative" if weight < 0 else ""}" '
        f'style="width:{abs(weight) / peak * 100:.1f}%"></span></span>'
        f'<span class="bar-v">{_pct(weight, 1)}</span>'
        "</div>"
        for name, weight in sectors.items()
    )
    return d.section(
        f'<div class="panel"><div class="panel-body"><div class="bars">{rows}</div></div></div>',
        heading="Sector exposure",
        meta=f"{len(sectors)} sectors",
        note="Bars are scaled to the largest exposure, not to 100%, so the shape of a "
             "concentrated book is legible. A short position runs red because it reduces "
             "its sector's exposure.",
    )


def _datalist() -> str:
    """Autocomplete source for the ticker inputs.

    A native `<datalist>` rather than a scripted combobox: it is
    keyboard-accessible and works with scripting off, which the rest of this
    screen does too. Only securities with stored bars are offered — suggesting a
    symbol the builder would then reject is worse than not suggesting it. The
    list is capped because a datalist is sent inline, and the full directory
    would dwarf the page it is attached to.
    """
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT s.ticker, s.name FROM security s
            WHERE EXISTS (
                SELECT 1 FROM price_bar b WHERE b.security_id = s.id AND b.session = 'r'
            )
            ORDER BY s.ticker LIMIT 500
            """
        ).fetchall()
    options = "".join(
        f'<option value="{esc(r[0])}">{esc(r[1] or "")}</option>' for r in rows
    )
    return f'<datalist id="tickers">{options}</datalist>'


# ----------------------------------------------------------------- list screen


@router.get("/portfolios")
def portfolios_index(archived: bool = False) -> RedirectResponse:
    """The old portfolio list. Superseded by `/models`, and kept as a redirect.

    Phase 9 replaced this screen rather than restyling it. It was a seven-column
    sortable table built for comparing portfolios against each other — sizing,
    rebalance, holdings, version, last saved — and that is not the question this
    screen is opened to answer. What a reader does here is find one model and open
    it, so the Models landing page is a list of rows, each naming a model and
    saying enough to recognise it, and the comparison this table offered lives on
    where comparison belongs: inside a model, in Benchmarks and Transition.

    Nothing was lost with it. The archived filter it carried is the archived filter
    on `/models`; the "New portfolio" and "Import" actions are the "New model"
    action and the Platform hub's Import row.

    The route stays because bookmarks and report links point at it, and because a
    dead internal link is worse than a hop.
    """
    target = "/models?status=active&archived=1" if archived else "/models"
    return RedirectResponse(target, status_code=303)


# -------------------------------------------------------------- builder screen


def _linkable_tickers(portfolio_id: Any, conn: Any = None) -> frozenset[str]:
    """Which tickers on this screen may offer a fund-detail link.

    Empty for a brand-new draft, which has no portfolio and therefore no
    destination. Empty too if the read fails: the builder must render, and the
    honest degradation is plain text rather than a link nobody can follow.
    """
    if portfolio_id is None:
        return frozenset()
    try:
        # REUSE the caller's connection where there is one. `save_portfolio`
        # renders this builder from inside its own open transaction, and
        # opening a second connection there put two live psycopg connections on
        # one request. Harmless today -- there is no pool and the inner read
        # takes no locks -- but it is exactly the shape the deployment notes
        # warn about for the day a transaction-pooling proxy appears, and the
        # connection was already in scope.
        if conn is not None:
            return frozenset(store.current_position_tickers(conn, portfolio_id))
        with _conn() as fresh:
            return frozenset(store.current_position_tickers(fresh, portfolio_id))
    except Exception:  # noqa: BLE001
        log.exception("holdings: could not resolve linkable tickers for %s",
                      portfolio_id)
        return frozenset()


def _fund_identities(view: PortfolioView, conn: Any = None) -> frozenset[str]:
    """Which tickers on this screen Ramos holds a composition for.

    Empty on any failure, for the reason `_linkable_tickers` is: the
    builder must render, and plain text is the honest degradation. A
    confirmed fund keeps its link regardless -- `classification_cell`
    still asks `is_confirmed_fund` -- so failing here costs the link only
    for funds no vendor typed, which is the narrowest loss available.

    REUSES THE CALLER'S CONNECTION where there is one, exactly as
    `_linkable_tickers` does and for the same reason: `save_portfolio`
    renders this builder from inside its own open transaction.
    """
    tickers = [
        h.ticker
        for h in getattr(view, "holdings", ()) or ()
        if getattr(h, "ticker", None)
    ]
    if not tickers:
        return frozenset()
    try:
        if conn is not None:
            return funds_pipeline.fund_identities_for(conn, tickers)
        with _conn() as fresh:
            return funds_pipeline.fund_identities_for(fresh, tickers)
    except Exception:  # noqa: BLE001
        log.exception("holdings: could not resolve fund identities")
        return frozenset()


def _render_builder(
    view: PortfolioView,
    *,
    portfolio_id: UUID | str | None,
    version_no: int | None = None,
    versions: list[dict] | None = None,
    extra_rows: int = 1,
    flash: str = "",
    conn: Any = None,
    risk_min: str = "",
    risk_max: str = "",
) -> str:
    draft = view.draft
    is_new = portfolio_id is None
    # Resolved ONCE per render, not per row. One indexed query; the alternative
    # is a lookup per holding on a screen that re-renders on every save.
    linkable = _linkable_tickers(portfolio_id, conn)
    # Resolved ONCE per render too, and only for the tickers already on
    # screen. This is the half of 'is this a fund' that `asset_type`
    # cannot answer -- a stored composition -- and without it a security
    # no vendor typed would lose the link it has today.
    fund_identities = _fund_identities(view, conn)
    action = f"/portfolios/{portfolio_id}" if portfolio_id else "/portfolios/new"
    name = draft.name or "New portfolio"

    version_bits = ""
    if versions:
        items = "".join(
            "<tr>"
            f'<td class="mono">v{v["version_no"]}</td>'
            f'<td class="name">{esc(v["label"] or d.DASH)}</td>'
            f'<td class="num">{d.count(v["holdings"])}</td>'
            f'<td class="mono">{d.when(v["created_at"])}</td>'
            + (
                '<td><span class="chip pos">current</span></td><td></td>'
                if v["is_current"]
                else "<td></td><td>"
                f'<form method="post" action="/portfolios/{portfolio_id}/restore/{v["version_no"]}">'
                '<button type="submit" class="linkish">Restore</button></form></td>'
            )
            + "</tr>"
            for v in versions
        )
        version_bits = d.section(
            d.table(
                '<tr><th>Version</th><th>Label</th><th class="num">Holdings</th>'
                "<th>Created</th><th>State</th><th></th></tr>",
                items,
            ),
            heading="Versions",
            meta=f"{len(versions)} saved",
            note="Restoring brings an old version's holdings back as a new version. "
                 "Nothing in the history is overwritten.",
        )

    is_model = draft.construction_mode is ConstructionMode.WEIGHT_MODEL
    flash_html = d.callout(esc(flash), icon_name="info") if flash else ""

    # The dollar field is a share-quantity book's way of stating cash. A weight model
    # has no net asset value to express dollars against, and offering both is how one
    # book comes to carry two cash figures -- which validation refuses anyway.
    if is_model:
        # The visible field is a share-quantity book's way of stating cash. But a
        # weight model may already HOLD a currency amount -- every pre-019 row is
        # one, by the migration's own backfill -- and `_draft_from_form` rebuilds
        # the draft from what was posted. Suppressing the input without this hidden
        # one would have let the next save silently erase a stored balance that no
        # screen had shown the user.
        cash_amount_field = (
            f'<input type="hidden" name="cash" value="{draft.cash or ""}">'
        )
    else:
        cash_amount_field = (
            '<fieldset><label for="f-cash">Cash</label>'
            '<input id="f-cash" class="num-in" type="text" inputmode="decimal" name="cash"'
            f' value="{draft.cash or ""}"></fieldset>'
        )

    # `disabled` is the constraint and survives scripting being off; a disabled button
    # takes no focus, so its reason rides a described node rather than a `title` no
    # keyboard or touch user can reach -- the fix `d.absent` already made elsewhere.
    has_cash = draft.cash_weight is not None
    add_cash_button = ""
    if is_model:
        cash_note = (
            f"This portfolio already has a {CASH_LABEL} row."
            if has_cash
            else f"{CASH_LABEL} is weighted like any other holding and is never "
                 "sent to a market-data provider."
        )
        add_cash_button = (
            f'<span class="u-sr" id="add-cash-note">{esc(cash_note)}</span>'
            '<button type="submit" class="btn" name="action" value="add_cash"'
            ' aria-describedby="add-cash-note"'
            + (" disabled" if has_cash else "")
            + f' title="{esc(cash_note)}">'
            + icon("plus")
            + "<span>Add cash</span></button>"
        )

    body = f"""
{d.page_head(
    name,
    qualifier=f"v{version_no}" if version_no else ("draft" if is_new else ""),
    sub=esc(draft.description or ""),
    strip=d.state_strip([
        ("sizing", esc(d.mode_label(draft.construction_mode))),
        ("rebalance", esc(d.policy_label(draft.rebalance_policy))),
        ("holdings", str(len(view.holdings))),
    ]),
    actions=(
        f'<a class="btn" href="/models">{icon("layers")}<span>All models</span></a>'
    ),
)}
{flash_html}
<form method="post" action="{action}">
{d.section(
    f'''<div class="panel"><div class="panel-body">
  <div class="field-row">
    <fieldset><label for="f-name">Name</label>
      <input id="f-name" type="text" name="name" value="{esc(draft.name)}" required></fieldset>
    <fieldset><label for="f-desc">Description</label>
      <input id="f-desc" type="text" name="description"
             value="{esc(draft.description or "")}"></fieldset>
    <fieldset><label for="f-mode">Sizing</label>
      <select id="f-mode" name="construction_mode">
        <option value="weight_model"{" selected" if is_model else ""}>Target weights</option>
        <option value="position_actual"{"" if is_model else " selected"}>Share quantities</option>
      </select></fieldset>
    <fieldset><label for="f-reb">Rebalance</label>
      <select id="f-reb" name="rebalance_policy">
        {"".join(
            f'<option value="{p.value}"{" selected" if draft.rebalance_policy is p else ""}>'
            f'{esc(d.policy_label(p))}</option>' for p in RebalancePolicy
        )}
      </select></fieldset>
    <fieldset><label for="f-bps">Drift threshold (bps)</label>
      <input id="f-bps" class="num-in" type="text" inputmode="numeric"
             name="rebalance_threshold_bps"
             value="{draft.rebalance_threshold_bps or ""}"></fieldset>
    {cash_amount_field}
  </div>
  <div class="field-row" role="group" aria-labelledby="f-risk-legend">
    <p id="f-risk-legend" class="field-legend">Risk Score Range</p>
    <fieldset><label for="f-risk-min">Minimum</label>
      <input id="f-risk-min" class="num-in" type="number" inputmode="numeric"
             name="risk_score_min" min="{modelscale.RANGE_MIN}"
             max="{modelscale.RANGE_MAX}" step="1"
             value="{esc(risk_min)}"></fieldset>
    <fieldset><label for="f-risk-max">Maximum</label>
      <input id="f-risk-max" class="num-in" type="number" inputmode="numeric"
             name="risk_score_max" min="{modelscale.RANGE_MIN}"
             max="{modelscale.RANGE_MAX}" step="1"
             value="{esc(risk_max)}"></fieldset>
  </div>
</div></div>''',
    heading="Definition",
    note="Rebalancing is not cosmetic: holding weights constant versus letting them "
         "drift changes long-horizon results by percentage points, so a model "
         "has no return series until this is set. The Risk Score Range is your "
         f"own classification of this model on the {modelscale.RANGE_MIN}"
         f"-{modelscale.RANGE_MAX} questionnaire axis: Ramos never infers it "
         "from the name, the holdings or any measured figure. Leave both blank "
         "to leave the model unclassified.",
)}

<section class="section">
  <div class="section-head"><h2>Holdings</h2>
    <span class="meta">{len(view.holdings)} holdings &middot;
      gross {_pct(view.gross_exposure, 1)}</span></div>
  {_weight_meter(view)}
  <div style="margin:var(--s-3) 0">{_holdings_editor(view, extra_rows=extra_rows, linkable=linkable, fund_identities=fund_identities)}</div>
  <div class="actions">
    <button type="submit" class="btn" name="action" value="add">
      {icon("plus")}<span>Add row</span></button>
    {add_cash_button}
    {'<button type="submit" class="btn" name="action" value="normalize">Normalise to 100%</button>'
     if is_model else ""}
    {'<button type="submit" class="btn" name="action" value="equalize">Equal weight</button>'
     if is_model else ""}
    <span class="spacer"></span>
    <button type="submit" class="btn primary" name="action" value="save"
            data-pending-label="Saving…"
            data-idle-label="{"Create model" if is_new else "Save new version"}">
      {icon("check")}<span class="btn-label">
      {"Create model" if is_new else "Save new version"}</span></button>
  </div>
  {_issue_list(view)}
  {_onboard_prompt(view)}
</section>
</form>

{_summary_panel(view)}
{_exposure_panel(view)}
{version_bits}
{_datalist()}
"""
    # Inside a model workspace the shell supplies `Models / <name> / Holdings`.
    # This is the fallback for the one route that has no workspace: `/models/new`,
    # where there is no model yet to be inside of.
    crumb = d.workspace_crumb() or d.crumbs([("Models", "/models")], name)
    return d.page(
        body,
        title=f"{name} / {d.APP_NAME}",
        section="models",
        crumb=crumb,
        health=_health(),
        scripts=BUILDER_SCRIPTS,
    )


@router.get("/import", response_class=HTMLResponse)
def import_screen() -> str:
    """The import screen.

    Had only a POST handler, so the link to it from the portfolio list answered
    405 — a route reachable by the UI and by nothing else. Phase 9 moved the link
    onto the Platform hub; the route is unchanged.
    """
    return _render_import(text="", flash="")


@router.get("/portfolios/new", response_class=HTMLResponse)
def new_portfolio(add: str = "") -> str:
    """A blank builder, optionally pre-seeded with one ticker.

    `?add=AAPL` is what the top-bar security lookup navigates to, so finding a
    security and starting a portfolio from it is one action rather than two.
    """
    seed = (add or "").strip().upper()
    # Validated rather than trusted: this value arrives in a URL, and a ticker is
    # letters, digits and dots. A rejected seed opens an ordinary blank builder
    # rather than an error, because the user's intent was "start a portfolio".
    plausible = bool(seed) and len(seed) <= 12 and all(c.isalnum() or c == "." for c in seed)
    holdings = (Holding(ticker=seed),) if plausible else ()
    draft = PortfolioDraft(name="", holdings=holdings)
    with _conn() as conn:
        view = resolve_draft(conn, draft)
    # A brand-new portfolio has no holdings and therefore an unhelpful "add at
    # least one holding" error before the user has typed anything. Blank rows are
    # the invitation.
    return _render_builder(view, portfolio_id=None, extra_rows=STARTER_ROWS)


@router.post("/portfolios/new")
async def create_portfolio(request: Request, background: BackgroundTasks):
    form = await request.form()
    draft = _draft_from_form(form)
    raw_min, raw_max = _risk_from_form(form)
    action = form.get("action") or "save"
    draft, extra = _apply_action(draft, action)

    flash = ""
    with _conn() as conn:
        if action == "onboard":
            flash = _run_onboarding(conn, draft)

        if action == "save":
            view = resolve_draft(conn, draft)
            risk_min, risk_max, risk_error = _risk_bounds(raw_min, raw_max)
            if risk_error:
                # Refused BEFORE anything is written. A range the axis does not
                # contain must not reach the database and be stopped by
                # `pf_risk_range`, which would surface as an integrity error
                # rather than as a sentence beside the field.
                return HTMLResponse(
                    _render_builder(
                        view,
                        portfolio_id=None,
                        extra_rows=1,
                        flash=risk_error,
                        risk_min=raw_min,
                        risk_max=raw_max,
                    )
                )
            if view.validation.is_valid:
                try:
                    user_id = store.current_user_id(conn)
                    # Phase 9: a model built by hand starts as a draft. The person
                    # is still shaping it — nothing in this flow says it is in use,
                    # and asking them to say so is one click on the Overview. The
                    # JSON API deliberately keeps the 'active' default: it is a
                    # published contract whose callers never asked for a lifecycle.
                    new_id = store.create_portfolio(
                        conn,
                        user_id,
                        draft,
                        status="draft",
                        risk_score_min=risk_min,
                        risk_score_max=risk_max,
                    )
                except UnknownTickerError as exc:
                    return HTMLResponse(
                        _render_builder(
                            resolve_draft(conn, draft),
                            portfolio_id=None,
                            extra_rows=1,
                            flash=str(exc),
                            risk_min=raw_min,
                            risk_max=raw_max,
                        )
                    )
                # The Overview rather than the builder it was just typed into:
                # the model is a draft, and that screen is where it says so and
                # where activating it lives.
                enrichment_pipeline.schedule_sync(background)
                return RedirectResponse(f"/models/{new_id}", status_code=303)
        view = resolve_draft(conn, draft)
    return HTMLResponse(
        _render_builder(
            view,
            portfolio_id=None,
            extra_rows=extra,
            flash=flash,
            risk_min=raw_min,
            risk_max=raw_max,
        )
    )


@router.get("/portfolios/{portfolio_id}")
def edit_portfolio_legacy(
    portfolio_id: UUID, version: int | None = None
) -> RedirectResponse:
    """The builder's old URL, redirected to the same screen inside the workspace.

    `edit_portfolio` below is unchanged and is what `/models/{id}/holdings` calls.
    Splitting the route from the renderer is the whole of the change: the builder
    reached this way now arrives with the model's own navigation beside it instead
    of with the root navigation of the entire platform.
    """
    # §19: knowing the id is not access, and that has to hold at the OLD url too.
    # A blind redirect would answer 303 for a portfolio in another tenant and 303
    # for one that never existed — harmless in itself, since the target then 404s,
    # but it moves the refusal one hop away from the route the caller asked for and
    # a test rightly pins it here. Resolving first keeps the observable answer for
    # an unreadable id exactly what it was before Phase 9: 404, at this path.
    with _conn() as conn:
        if store.get_portfolio(conn, portfolio_id) is None:
            raise HTTPException(404, "no such portfolio")
    target = f"/models/{portfolio_id}/holdings"
    if version is not None:
        target = f"{target}?version={version}"
    return RedirectResponse(target, status_code=303)


def edit_portfolio(portfolio_id: UUID, version: int | None = None) -> str:
    with _conn() as conn:
        record = store.get_portfolio(conn, portfolio_id, version_no=version)
        if record is None:
            raise HTTPException(404, "no such portfolio")
        view = resolve_draft(conn, store.as_draft(record))
        versions = store.list_versions(conn, portfolio_id)
    # Prefilled, because a two-field input that opens blank on a model somebody
    # already classified invites them to save the classification away by not
    # retyping it. `""` for an unclassified model, which is the same thing the
    # boxes show for a new one.
    stored_min = record.get("risk_score_min")
    stored_max = record.get("risk_score_max")
    return _render_builder(
        view,
        portfolio_id=portfolio_id,
        version_no=record["version_no"],
        versions=versions,
        extra_rows=1,
        risk_min="" if stored_min is None else str(stored_min),
        risk_max="" if stored_max is None else str(stored_max),
    )


@router.post("/portfolios/{portfolio_id}")
async def save_portfolio(
    portfolio_id: UUID, request: Request, background: BackgroundTasks
):
    form = await request.form()
    draft = _draft_from_form(form)
    raw_min, raw_max = _risk_from_form(form)
    action = form.get("action") or "save"
    draft, extra = _apply_action(draft, action)

    flash = ""
    with _conn() as conn:
        if store.get_portfolio(conn, portfolio_id) is None:
            raise HTTPException(404, "no such portfolio")

        if action == "onboard":
            flash = _run_onboarding(conn, draft)

        if action == "save":
            view = resolve_draft(conn, draft)
            risk_min, risk_max, risk_error = _risk_bounds(raw_min, raw_max)
            if risk_error:
                # Refused before the version is written, so a bad range cannot
                # cost the holdings edit somebody made in the same submission.
                versions = store.list_versions(conn, portfolio_id)
                return HTMLResponse(
                    _render_builder(
                        view,
                        portfolio_id=portfolio_id,
                        versions=versions,
                        flash=risk_error,
                        conn=conn,
                        risk_min=raw_min,
                        risk_max=raw_max,
                    )
                )
            if view.validation.is_valid:
                try:
                    store.update_portfolio_meta(conn, portfolio_id, draft)
                    # Portfolio-level and version-free, exactly like
                    # `update_portfolio_meta` beside it: no version is created
                    # for a classification change and none is needed. See
                    # migration 018 for why this is not on the version.
                    store.set_risk_range(conn, portfolio_id, risk_min, risk_max)
                    store.save_version(conn, portfolio_id, draft)
                except UnknownTickerError as exc:
                    versions = store.list_versions(conn, portfolio_id)
                    return HTMLResponse(
                        _render_builder(
                            view,
                            portfolio_id=portfolio_id,
                            versions=versions,
                            flash=str(exc),
                            # This branch renders from INSIDE the open
                            # transaction above; handing the connection over
                            # keeps it to one per request.
                            conn=conn,
                            risk_min=raw_min,
                            risk_max=raw_max,
                        )
                    )
                enrichment_pipeline.schedule_sync(background)
                return RedirectResponse(f"/models/{portfolio_id}/holdings", status_code=303)

        view = resolve_draft(conn, draft)
        versions = store.list_versions(conn, portfolio_id)

    return HTMLResponse(
        _render_builder(
            view,
            portfolio_id=portfolio_id,
            versions=versions,
            extra_rows=extra,
            flash=flash,
            risk_min=raw_min,
            risk_max=raw_max,
        )
    )


@router.post("/portfolios/{portfolio_id}/restore/{version_no}")
def restore(portfolio_id: UUID, version_no: int, background: BackgroundTasks):
    with _conn() as conn:
        if store.restore_version(conn, portfolio_id, version_no) is None:
            raise HTTPException(404, "no such version")
    enrichment_pipeline.schedule_sync(background)
    return RedirectResponse(f"/models/{portfolio_id}/holdings", status_code=303)


def _run_onboarding(conn, draft: PortfolioDraft) -> str:
    """Fetch the draft's unknown securities and describe what happened.

    Returns a flash message. Reports per-ticker outcomes rather than a single
    success/failure, because one typo among eight symbols should not read as a
    total failure — and the seven that worked are genuinely persisted.
    """
    view = resolve_draft(conn, draft)
    missing = _unknown_tickers(view)
    if not missing:
        return "Nothing to fetch — every holding is already in the data spine."

    results = onboard_missing(conn, missing)
    added = [r for r in results if r.ok]
    failed = [r for r in results if not r.ok]

    parts = []
    if added:
        parts.append(
            "Added " + ", ".join(f"{r.ticker} ({r.bars:,} bars)" for r in added) + "."
        )
    for r in added:
        for note in r.notes:
            parts.append(f"{r.ticker}: {note}")
    if failed:
        parts.append(
            "Could not fetch " + ", ".join(f"{r.ticker} — {r.error}" for r in failed) + "."
        )
    return " ".join(parts) or "Nothing was fetched."


def _apply_action(draft: PortfolioDraft, action: str) -> tuple[PortfolioDraft, int]:
    """Apply a builder button to the draft. Returns the draft and how many blank
    rows the next render should offer."""
    if action == "add":
        return draft, 1
    if action == "add_cash":
        # A book holds at most one cash statement, and `cash_weight` is one field,
        # so a second press cannot create a second one. Opens at 0% for the manager
        # to type into rather than guessing an amount on their behalf.
        if draft.cash_weight is not None:
            return draft, 0
        return replace(draft, cash_weight=0.0), 0
    if action == "remove_cash":
        return replace(draft, cash_weight=None), 0
    if action in ("normalize", "equalize"):
        # Both size the securities against the budget cash leaves them, through the
        # one shared primitive the JSON API also calls. Cash itself is untouched: it
        # is a decision the manager made, not a weight to be redistributed.
        budget = draft.security_budget
        sized = (
            normalize_weights(draft.holdings, budget=budget)
            if action == "normalize"
            else equal_weights(draft.holdings, budget=budget)
        )
        return draft.with_holdings(sized), 1
    if action.startswith("remove:"):
        try:
            index = int(action.split(":", 1)[1])
        except ValueError:
            return draft, 1
        holdings = tuple(h for i, h in enumerate(draft.holdings) if i != index)
        return draft.with_holdings(holdings), 1
    return draft, 1


# -------------------------------------------------------------- import screen


def _render_import(*, text: str, flash: str, preview: PortfolioView | None = None) -> str:
    preview_html = ""
    if preview is not None:
        preview_html = d.section(
            f"{_weight_meter(preview)}"
            f'<div style="margin-top:var(--s-3)">{_preview_table(preview)}</div>'
            f"{_issue_list(preview)}"
            '<form method="post" action="/import/accept">'
            f'<input type="hidden" name="text" value="{esc(text)}">'
            '<div class="actions" style="margin-top:var(--s-4)">'
            '<input type="text" name="name" placeholder="Portfolio name" required '
            'aria-label="Portfolio name" style="max-width:280px">'
            '<button type="submit" class="btn primary" data-pending-label="Creating…" '
            'data-idle-label="Create from this list">'
            f'{icon("check")}<span class="btn-label">Create from this list</span></button>'
            "</div></form>",
            heading="Preview",
            meta=f"{len(preview.holdings)} rows read",
            note="Nothing is saved until you name it and confirm.",
        )

    body = f"""
{d.page_head(
    "Import holdings",
    sub="Paste a list. Nothing is stored until you have seen how it was read.",
    actions=f'<a class="btn" href="/models">{icon("layers")}<span>All models</span></a>',
)}
{d.callout(esc(flash), tone="warn", icon_name="alert") if flash else ""}
<form method="post" action="/import">
{d.section(
    f'''<div class="panel"><div class="panel-body">
  <label for="f-text">One holding per line. Ticker first, then a weight, a share count
    or a dollar amount.</label>
  <textarea id="f-text" name="text"
            placeholder="AAPL 25%&#10;MSFT 25%&#10;SPY 50%">{esc(text)}</textarea>
  <div class="actions" style="margin-top:var(--s-3)">
    <button type="submit" class="btn primary" data-pending-label="Reading…"
            data-idle-label="Read list">{icon("inbox")}
      <span class="btn-label">Read list</span></button>
    <label class="check"><input type="checkbox" name="normalize" value="1">
      <span>Scale to 100%</span></label>
  </div>
</div></div>''',
    heading="Paste a list",
    note="Commas, tabs and a header row are all fine. Dollar amounts become weights in "
         "proportion. A column of bare numbers is read as percentages unless it sums to "
         "1, in which case it is read as fractions — the reading is shown below before "
         "anything is saved.",
)}
</form>
{preview_html}
"""
    return d.page(
        body,
        title=f"Import holdings / {d.APP_NAME}",
        section="platform",
        crumb=d.crumbs([("Platform", "/platform")], "Import"),
        health=_health(),
        scripts=BUILDER_SCRIPTS,
    )


#: The one thing the preview must say per row: whether the spine can analyse it.
#: A symbol nobody has ingested is not an error in the pasted list — it is work
#: the builder can do — so it is marked rather than rejected.
_NOT_STORED = '<span class="tag unknown">not stored</span>'


def _preview_table(view: PortfolioView) -> str:
    rows = "".join(
        "<tr>"
        f'<td class="tick">{esc(h.ticker)}</td>'
        f'<td class="name">{esc(h.facts.name or d.DASH)}</td>'
        f'<td>{d.sector_cell(h.facts.sector, h.ticker) if h.facts.known else d.DASH}</td>'
        f'<td class="mono">{esc(h.holding.side.value)}</td>'
        f'<td class="num mono">{_pct(h.weight)}</td>'
        f'<td>{"" if h.facts.known else _NOT_STORED}</td>'
        "</tr>"
        for h in view.holdings
    )
    return d.table(
        '<tr><th>Ticker</th><th>Name</th><th>Sector</th><th>Side</th>'
        '<th class="num">Weight</th><th>State</th></tr>',
        rows,
    )


@router.post("/import")
async def preview_import(request: Request):
    form = await request.form()
    text = form.get("text") or ""
    parsed = parse_holdings(text)
    holdings = to_holdings(parsed)
    if form.get("normalize"):
        holdings = normalize_weights(holdings)

    notes = []
    if parsed.header_skipped:
        notes.append("A header row was skipped.")
    if parsed.read_as_fractions:
        notes.append("Bare numbers summed to 1, so they were read as fractions.")
    if parsed.rejected:
        notes.append(
            f"{len(parsed.rejected)} line(s) could not be read: "
            + "; ".join(parsed.rejected[:3])
        )

    draft = PortfolioDraft(name="Imported", holdings=holdings)
    with _conn() as conn:
        view = resolve_draft(conn, draft)
    return HTMLResponse(
        _render_import(text=text, flash=" ".join(notes), preview=view)
    )


@router.post("/import/accept")
async def accept_import(request: Request, background: BackgroundTasks):
    form = await request.form()
    text = form.get("text") or ""
    name = (form.get("name") or "").strip() or "Imported portfolio"
    holdings = to_holdings(parse_holdings(text))
    draft = PortfolioDraft(name=name, holdings=holdings)

    with _conn() as conn:
        view = resolve_draft(conn, draft)
        if not view.validation.is_valid:
            messages = "; ".join(i.message for i in view.validation.errors)
            return HTMLResponse(_render_import(text=text, flash=messages, preview=view))
        user_id = store.current_user_id(conn)
        try:
            new_id = store.create_portfolio(conn, user_id, draft)
        except UnknownTickerError as exc:
            return HTMLResponse(_render_import(text=text, flash=str(exc), preview=view))
    enrichment_pipeline.schedule_sync(background)
    return RedirectResponse(f"/models/{new_id}/holdings", status_code=303)

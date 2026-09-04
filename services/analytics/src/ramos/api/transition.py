"""The Transition screen: what trades move one version into another.

A blotter, not an order ticket. §57 asks that these rows not be made to look
executable, and the resolution is in the wording rather than only in the styling:
the heading says what the trades *would* be, the quantity column carries an
explicit action beside it rather than a signed number, and the screen states that
nothing here can be sent anywhere. There is no confirm button, because there is
nothing to confirm.

The two tabs separate two kinds of claim. **Blotter** is arithmetic on two
specifications at one valuation — exact, and true by construction. **Cost and
income** is a measurement over a past window and an estimate that this database
cannot currently make at all. Putting the tax status on the same table as the
trades would let an unavailable estimate read as a zero cost.
"""

from __future__ import annotations

from urllib.parse import quote

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ramos.api import design as d
from ramos.api import workspace
from ramos.api.design import esc
from ramos.db import deliverables as store
from ramos.db import portfolios as portfolio_store
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.deliverables import format as fmt
from ramos.deliverables.types import SharePolicy, TradeAction, TransitionPlan
from ramos.pipeline import transition as pipeline

router = APIRouter()

#: The rail row this screen marks. Phase 9 moved every model-scoped screen
#: under Models, so the row it lights is Models rather than a row of its own —
#: the screen's own position is carried by the workspace navigation and the
#: breadcrumb, which name the model as well as the section.
SECTION = "models"

TABS = (("blotter", "Blotter"), ("cost", "Cost and income"))


@router.get("/transition", response_class=HTMLResponse)
def transition_screen(
    source: str = "",
    target: str = "",
    sv: str = "",
    tv: str = "",
    nav: str = "",
    policy: str = SharePolicy.FRACTIONAL.value,
    tab: str = "blotter",
    error: str = "",
    saved: str = "",
) -> str:
    try:
        with session() as conn:
            user_id = portfolio_store.current_user_id(conn)
            portfolios = portfolio_store.list_portfolios(conn)
            if not portfolios:
                return _no_portfolios()

            src_id = _chosen(portfolios, source)
            tgt_id = _chosen(portfolios, target or source)
            src_versions = portfolio_store.list_versions(conn, src_id)
            tgt_versions = portfolio_store.list_versions(conn, tgt_id)

            share_policy = _policy(policy)
            plan, extras = pipeline.build(
                conn,
                source_portfolio_id=src_id,
                target_portfolio_id=tgt_id,
                source_version_no=_int(sv),
                target_version_no=_int(tv),
                nav=_float(nav),
                share_policy=share_policy,
            )
    except pipeline.VersionNotFound:
        return _error_page("That version could not be found.")
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Transition", section_key=SECTION)

    active = tab if tab in dict(TABS) else "blotter"
    body = d.page_head(
        "Transition",
        sub=(
            "What trades would move one saved version into another, valued at one "
            "price snapshot. Nothing here is an order and nothing can be executed "
            "from this screen."
        ),
        strip=d.state_strip(
            [
                ("valued", esc(plan.valuation_date)),
                ("policy", esc(share_policy.value)),
                ("trades", d.count(len(plan.lines))),
            ]
        ),
    )
    if error:
        body += d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
    if saved:
        body += d.callout(
            "Blotter saved against both versions and this valuation. It is on the "
            '<a href="/activity?kind=TRANSITION">activity record</a>.',
            icon_name="check",
        )

    body += d.section(
        _form(portfolios, src_id, tgt_id, src_versions, tgt_versions, sv, tv,
              nav, share_policy),
        heading="Which two versions",
    )

    body += _tabs(active, src_id, tgt_id, sv, tv, nav, share_policy)

    if not plan.status.usable:
        body += d.callout(
            f"<b>No blotter.</b> {esc(plan.note)}", tone="warn", icon_name="alert"
        )
        return d.page(body, title="Transition · Ramos", section=SECTION)

    for warning in plan.warnings:
        body += d.callout(esc(warning), tone="warn", icon_name="info")

    if active == "blotter":
        body += d.section(
            _blotter(plan),
            heading="Trades",
            actions=_save_form(src_id, tgt_id, sv, tv, nav, share_policy)
            if plan.lines
            else "",
            note=(
                "Saving keeps this blotter against the two versions and the "
                "valuation it was built from, so it still says the same thing "
                "after either portfolio is edited. It sends nothing anywhere."
            ),
        )
        body += d.section(_reconciliation(plan), heading="Cash and turnover")
    else:
        body += d.section(
            _income(extras.get("income_cost") or {}), heading="Income and fund expense"
        )
        body += d.section(_tax(extras.get("tax") or {}), heading="Tax transition cost")

    return d.page(body, title="Transition · Ramos", section=SECTION)


# ============================================================ pieces


def _tabs(active: str, src: str, tgt: str, sv: str, tv: str, nav: str,
          policy: SharePolicy) -> str:
    query = (
        f"source={esc(src)}&amp;target={esc(tgt)}&amp;sv={esc(sv)}&amp;tv={esc(tv)}"
        f"&amp;nav={esc(nav)}&amp;policy={esc(policy.value)}"
    )
    # `.segmented`/`.seg-item` rather than a new tab class: Phase 6 already
    # established this control and a second one styled almost the same way is how
    # a design system stops being one.
    return (
        '<nav class="segmented" aria-label="Transition views">'
        + "".join(
            f'<a class="seg-item{" on" if key == active else ""}" '
            f'href="{d.workspace_action("/transition", "/transition")}'
            f'?{query}&amp;tab={esc(key)}"'
            + (' aria-current="page"' if key == active else "")
            + f">{esc(label)}</a>"
            for key, label in TABS
        )
        + "</nav>"
    )


def _save_form(
    src: str, tgt: str, sv: str, tv: str, nav: str, policy: SharePolicy
) -> str:
    """The button that reaches `/transition/save`.

    The route existed and did real work — pinning both versions, writing a
    transition record and an activity event — and nothing on the screen pointed
    at it, so with or without scripting there was no way for a person to save a
    blotter. Review found it unreachable.
    """
    fields = "".join(
        f'<input type="hidden" name="{name}" value="{esc(value)}">'
        for name, value in (
            ("source", src), ("target", tgt), ("sv", sv), ("tv", tv),
            ("nav", nav), ("policy", policy.value),
        )
    )
    return (
        '<form method="post" action="/transition/save" class="inline-form">'
        f"{fields}"
        '<button class="btn" type="submit">Save this blotter</button></form>'
    )


def _form(
    portfolios: list[dict],
    src: str,
    tgt: str,
    src_versions: list[dict],
    tgt_versions: list[dict],
    sv: str,
    tv: str,
    nav: str,
    policy: SharePolicy,
) -> str:
    def picker(name: str, chosen: str, label: str, ident: str) -> str:
        options = "".join(
            f'<option value="{esc(str(p["id"]))}"'
            + (" selected" if str(p["id"]) == chosen else "")
            + f">{esc(p['name'])}</option>"
            for p in portfolios
        )
        return (
            f'<div class="field"><label for="{ident}">{esc(label)}</label>'
            f'<select id="{ident}" name="{name}">{options}</select></div>'
        )

    def versions(name: str, rows: list[dict], chosen: str, label: str, ident: str) -> str:
        options = '<option value="">current</option>' + "".join(
            f'<option value="{v["version_no"]}"'
            + (" selected" if str(v["version_no"]) == chosen else "")
            + f'>v{v["version_no"]}'
            + (f' · {esc(str(v.get("label") or ""))}' if v.get("label") else "")
            + "</option>"
            for v in rows
        )
        return (
            f'<div class="field"><label for="{ident}">{esc(label)}</label>'
            f'<select id="{ident}" name="{name}">{options}</select></div>'
        )

    policies = "".join(
        f'<option value="{esc(p.value)}"'
        + (" selected" if p is policy else "")
        + ">"
        + ("Fractional shares" if p is SharePolicy.FRACTIONAL else "Whole shares")
        + "</option>"
        for p in SharePolicy
    )
    # Phase 9: the source is the open model — that is the side the reader arrived
    # from. The target stays a choice, because a transition is inherently about two
    # models and there is no honest way to guess the second one. This is the only
    # screen whose portfolio control survives inside a workspace, and it survives
    # only by half.
    source_field = d.workspace_field("source", label="From") or picker(
        "source", src, "From", "ts"
    )
    action = d.workspace_action("/transition", "/transition")
    return (
        f'<form class="transition-form" method="get" action="{action}">'
        + source_field
        + versions("sv", src_versions, sv, "Version", "tsv")
        + picker("target", tgt, "To", "tt")
        + versions("tv", tgt_versions, tv, "Version", "ttv")
        + '<div class="field"><label for="tn">Portfolio value</label>'
        f'<input type="number" id="tn" name="nav" step="any" min="0" '
        f'value="{esc(nav)}" placeholder="assumed" aria-describedby="tn-h">'
        '<span class="hint" id="tn-h">A weight model holds proportions, not a '
        'value. Turnover and weights do not depend on this; the currency columns '
        'scale with it.</span></div>'
        f'<div class="field"><label for="tp">Shares</label>'
        f'<select id="tp" name="policy">{policies}</select></div>'
        '<div class="field actions">'
        '<button class="btn primary" type="submit">Show trades</button></div>'
        "</form>"
    )


def _blotter(plan: TransitionPlan) -> str:
    if not plan.lines:
        return d.empty(
            "No trades",
            f"<p>{esc(plan.note)}</p>",
        )
    head = (
        '<tr><th>Holding</th><th>Action</th><th class="num">Quantity</th>'
        '<th class="num">Price</th><th class="num">Notional</th>'
        '<th class="num">Cash effect</th><th class="num">From</th>'
        '<th class="num">To</th></tr>'
    )
    rows = []
    for line in plan.lines:
        tone = "u-neg" if line.action is TradeAction.BUY else "u-pos"
        rows.append(
            "<tr>"
            f'<td class="tick">{esc(line.ticker)}</td>'
            f'<td><span class="chip {"warn" if line.action is TradeAction.BUY else "quiet"}">'
            f"{esc(line.intent.label)}</span></td>"
            f'<td class="num">{esc(fmt.quantity(line.delta_quantity))}</td>'
            f'<td class="num">{esc(fmt.money(line.price))}</td>'
            f'<td class="num">{esc(fmt.money(abs(line.delta_notional)))}</td>'
            f'<td class="num {tone}">{esc(fmt.signed_money(line.cash_impact))}</td>'
            f'<td class="num">{esc(fmt.pct(line.start_weight))}</td>'
            f'<td class="num">{esc(fmt.pct(line.target_weight))}</td>'
            "</tr>"
        )
        if line.note or line.residual_weight:
            detail = line.note
            if line.residual_weight:
                detail = (
                    f"{detail} Rounding left "
                    f"{fmt.signed_pct(line.residual_weight, 4)} of this position "
                    "unplaced."
                ).strip()
            rows.append(
                f'<tr class="sub"><td colspan="8" class="note">{esc(detail)}</td></tr>'
            )
    return d.table(
        head,
        "".join(rows),
        caption=(
            "Trades that would move the source version into the target version, "
            "sells before buys"
        ),
    )


def _reconciliation(plan: TransitionPlan) -> str:
    cash = plan.cash
    if cash is None:
        return ""
    rows = (
        ("Starting cash", fmt.money(cash.starting_cash), ""),
        ("Proceeds from sells", fmt.money(cash.sell_proceeds), ""),
        ("Cost of buys", fmt.money(cash.buy_cost), ""),
        ("Ending cash", fmt.money(cash.ending_cash), ""),
        ("Target version's cash", fmt.money(cash.target_cash), ""),
        (
            "Difference",
            fmt.signed_money(cash.target_residual),
            "Zero under fractional shares. Under whole shares this is the cash "
            "rounding left behind, and it is real."
            if not cash.exact_target
            else "",
        ),
        (
            "Accounting identity",
            f"{cash.identity_residual:.2e}",
            "Starting plus proceeds minus cost, against ending. Must be zero on "
            "every book under every policy: anything else means the blotter is "
            "inventing money.",
        ),
        (
            "Reconciles",
            "yes" if cash.reconciled else "no",
            "",
        ),
        ("One-way turnover", fmt.pct(plan.turnover),
         "Half the traded notional over portfolio value."),
        ("Traded notional", fmt.money(plan.traded_notional), ""),
        ("Bought", fmt.money(plan.buy_notional), ""),
        ("Sold", fmt.money(plan.sell_notional), ""),
        ("Portfolio value used", fmt.money(plan.nav), plan.nav_source),
    )
    body = "".join(
        f"<tr><th>{esc(label)}</th><td class=\"num\">{esc(value)}</td>"
        f'<td class="note">{esc(note)}</td></tr>'
        for label, value, note in rows
    )
    return d.table(
        "", body, kv=True,
        caption="Cash reconciliation and turnover for this transition",
    )


def _income(summary: dict[str, Any]) -> str:
    if not summary:
        return d.empty("No estimate", "<p>Nothing to estimate.</p>")

    head = (
        '<tr><th>Item</th><th class="num">Value</th><th>What it is</th></tr>'
    )
    income_available = summary.get("income_status") != "unavailable"
    cost_available = summary.get("cost_status") != "unavailable"
    rows = (
        (
            "Trailing portfolio yield",
            fmt.pct(summary.get("portfolio_yield")) if income_available else "not available",
            f"Dividends actually paid between {summary.get('window_start')} and "
            f"{summary.get('window_end')}, over the price at the valuation. Not a "
            "forecast.",
        ),
        (
            "Estimated annual income",
            fmt.money(summary.get("income_amount")) if income_available else fmt.DASH,
            "The yield at the portfolio value on the Blotter tab.",
        ),
        (
            "Income coverage",
            fmt.pct(summary.get("income_coverage")),
            "Share of gross weight with stored dividend history.",
        ),
        (
            "Fund expense drag",
            fmt.pct(summary.get("expense_drag"), 3) if cost_available else "not available",
            "Each fund's published expense ratio times its weight. Not the "
            "portfolio's total fee load — advisor fees, commissions, spreads and "
            "tax are not recorded anywhere in this system.",
        ),
        (
            "Estimated annual expense",
            fmt.money(summary.get("expense_amount")) if cost_available else fmt.DASH,
            "",
        ),
        (
            "Expense coverage",
            fmt.pct(summary.get("cost_coverage")),
            "Share of fund weight with a stored expense ratio.",
        ),
    )
    body = "".join(
        f"<tr><th>{esc(label)}</th><td class=\"num\">{esc(value)}</td>"
        f'<td class="note">{esc(note)}</td></tr>'
        for label, value, note in rows
    )
    notes = "".join(
        f'<li>{esc(str(n))}</li>' for n in (summary.get("notes") or [])
    )
    detail = ""
    lines = summary.get("income") or []
    if lines:
        detail = d.table(
            '<tr><th>Holding</th><th class="num">Weight</th>'
            '<th class="num">Per share</th><th class="num">Yield</th>'
            '<th class="num">Payments</th><th>Note</th></tr>',
            "".join(
                "<tr>"
                f'<td class="tick">{esc(l["ticker"])}</td>'
                f'<td class="num">{esc(fmt.pct(l["weight"]))}</td>'
                f'<td class="num">{esc(fmt.money(l["dividends_per_share"]))}</td>'
                f'<td class="num">{esc(fmt.pct(l["yield_on_price"]))}</td>'
                f'<td class="num">{d.count(l["payments"])}</td>'
                f'<td class="note">'
                + esc(
                    l.get("note")
                    or (
                        "Already inside the reported total return for this security."
                        if l.get("return_includes_dividends")
                        else ""
                    )
                )
                + "</td></tr>"
                for l in lines
            ),
            caption="Trailing dividends per holding",
        )
    return (
        d.table(head, body, caption="Portfolio income and fund expense")
        + (f'<ul class="doc-list">{notes}</ul>' if notes else "")
        + detail
    )


def _tax(estimate: dict[str, Any]) -> str:
    status = estimate.get("status")
    if status in ("available", "partial"):
        rows = (
            ("Short-term gain", fmt.money(estimate.get("short_term_gain"))),
            ("Long-term gain", fmt.money(estimate.get("long_term_gain"))),
            ("Realized loss", fmt.money(estimate.get("realized_loss"))),
            ("Net gain", fmt.signed_money(estimate.get("net_gain"))),
            ("Coverage", fmt.pct(estimate.get("coverage"))),
        )
        body = "".join(
            f'<tr><th>{esc(label)}</th><td class="num">{esc(value)}</td></tr>'
            for label, value in rows
        )
        return (
            d.table("", body, kv=True, caption="Taxable gain realized by this transition")
            + d.callout(
                "<b>No tax figure is produced.</b> "
                + esc(str(estimate.get("tax_amount_note") or "")),
                icon_name="info",
            )
            + (
                d.callout(esc(str(estimate.get("reason"))), tone="warn",
                          icon_name="alert")
                if estimate.get("reason")
                else ""
            )
        )

    missing = [
        k.replace("_", " ")
        for k, ok in (estimate.get("requirements") or {}).items()
        if not ok
    ]
    return d.empty(
        "Tax transition cost is not available",
        f"<p>{esc(str(estimate.get('reason') or ''))}</p>"
        + (
            "<p>What would be needed: "
            + esc(", ".join(missing))
            + ".</p>"
            if missing
            else ""
        )
        + "<p>Cost basis and acquisition date are fields on a position and can be "
        "entered. Nothing here will infer them from price history.</p>",
        actions='<a class="btn" href="/models">Open models</a>',
    )


# ============================================================ save


@router.post("/transition/save")
async def save(request: Request) -> RedirectResponse:
    form = await request.form()
    src = str(form.get("source") or "")
    tgt = str(form.get("target") or "")
    query = f"source={src}&target={tgt}"

    # Phase 9: the blotter belongs to its source model, so a save returns to that
    # model's Transition rather than to the standalone screen. `query` already
    # carries the target and both versions; only the source moves into the path.
    def back(extra: str) -> RedirectResponse:
        return RedirectResponse(
            workspace.after_post(src, "/transition", "/transition", f"{query}&{extra}"),
            status_code=303,
        )

    try:
        with session() as conn:
            user_id = str(portfolio_store.current_user_id(conn))
            plan, extras = pipeline.build(
                conn,
                source_portfolio_id=src,
                target_portfolio_id=tgt,
                source_version_no=_int(str(form.get("sv") or "")),
                target_version_no=_int(str(form.get("tv") or "")),
                nav=_float(str(form.get("nav") or "")),
                share_policy=_policy(str(form.get("policy") or "")),
            )
            transition_id = pipeline.save(conn, plan, extras, user_id=user_id)
            from ramos.deliverables.types import ActivityKind
            from ramos.pipeline import deliverables as core

            core.log(
                conn,
                ActivityKind.TRANSITION_CREATED,
                (
                    f"{extras.get('source_name') or 'source'} "
                    f"v{plan.source_version_no} to "
                    f"{extras.get('target_name') or 'target'} "
                    f"v{plan.target_version_no}: {len(plan.lines)} trades"
                ),
                portfolio_id=plan.source_portfolio_id,
                portfolio_name=str(extras.get("source_name") or ""),
                ref_type="transition",
                ref_id=transition_id,
                detail={
                    "turnover": plan.turnover,
                    "nav": plan.nav,
                    "share_policy": plan.share_policy.value,
                    "reconciled": bool(plan.cash and plan.cash.reconciled),
                },
            )
    except (ValueError, pipeline.VersionNotFound) as exc:
        # `quote` rather than a space-for-plus swap: an error message containing
        # `&`, `=` or `#` otherwise splits the query string and invents parameters
        # the destination never sent. Not an injection — the receiving screen `esc()`s
        # what it renders — but a message is data, and this is the one place in the
        # module that was building a URL by hand rather than encoding one.
        return back(f"error={quote(str(exc))}")
    except DatabaseNotConfigured:
        return back("error=The+database+is+unreachable")
    return back(f"saved={transition_id}")


# ============================================================ helpers


def _chosen(portfolios: list[dict], requested: str) -> str:
    if requested and any(str(p["id"]) == requested for p in portfolios):
        return requested
    return str(portfolios[0]["id"])


def _policy(value: str) -> SharePolicy:
    try:
        return SharePolicy(value)
    except ValueError:
        return SharePolicy.FRACTIONAL


def _int(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value: str) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out > 0 else None


def _no_portfolios() -> str:
    return d.page(
        d.page_head("Transition")
        + d.empty(
            "No portfolios yet",
            "<p>A transition moves one saved version into another, so there have "
            "to be versions.</p>",
            actions='<a class="btn primary" href="/models/new">New model</a>',
        ),
        title="Transition · Ramos",
        section=SECTION,
    )


def _error_page(message: str) -> str:
    return d.page(
        d.page_head("Transition")
        + d.callout(esc(message), tone="crit", icon_name="alert", alert=True),
        title="Transition · Ramos",
        section=SECTION,
    )

"""The Monitoring screen: standing rules, what they last said, what fired.

Three tables and one form, and the separation between them is the point. A rule
is a standing question; an evaluation is one asking of it; an alert is something
that happened. §15 asks for them to be different objects, and a screen that showed
them as one list would make the distinction invisible again at the last step.

Two honesty requirements shape what is on the page:

**Nothing runs on its own.** This application has no scheduler — no cron, no
background task, no job runner — and Phase 7 does not add one. So "last evaluated"
is a column with an explicit *Evaluate now* button beside it, and the screen says
in words that evaluation happens when it is asked for. A "last evaluated" column
with no such statement reads as though something were watching.

**`unevaluated` and `quiet` are different words.** One means nobody has asked; the
other means the answer was no. A monitoring screen that had never run must not
look like one where nothing is wrong.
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
from ramos.pipeline import advisor as advisor_pipeline
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.deliverables import format as fmt
from ramos.deliverables.types import (
    MonitorMetric,
    Operator,
    TriggerMode,
)
from ramos.pipeline import monitoring as pipeline

router = APIRouter()

#: The rail row this screen marks. Phase 9 moved every model-scoped screen
#: under Models, so the row it lights is Models rather than a row of its own —
#: the screen's own position is carried by the workspace navigation and the
#: breadcrumb, which name the model as well as the section.
SECTION = "models"


@router.get("/monitoring", response_class=HTMLResponse)
def monitoring_screen(portfolio: str = "", error: str = "", ran: str = "") -> str:
    try:
        with session() as conn:
            user_id = portfolio_store.current_user_id(conn)
            # An advisor is told about active models only -- otherwise the
            # filter chips disclose every draft name in the workspace, and
            # `?portfolio=<draftId>` reads that draft's rules and alerts.
            portfolios = advisor_pipeline.visible_models(conn)
            chosen = _chosen(portfolios, portfolio)
            if chosen and not advisor_pipeline.advisor_may_open(conn, chosen):
                chosen = ""
            board = pipeline.board(conn, portfolio_id=chosen or None)
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Monitoring", section_key=SECTION)

    rules = board["rules"]
    alerts = board["alerts"]
    breached = sum(1 for r in rules if r["state"] == "breached")

    body = d.page_head(
        "Monitoring",
        sub=(
            "A rule is a standing question about a portfolio. Asking it takes a "
            "snapshot, compares one figure, and records the answer — whether or "
            "not anything changed."
        ),
        strip=d.state_strip(
            [
                ("rules", d.count(len(rules))),
                ("breached", d.count(breached)),
                ("alerts", d.count(len(alerts))),
            ]
        ),
        actions=_selector(portfolios, chosen),
    )

    if not portfolios:
        return d.page(
            body
            + d.empty(
                "No portfolios yet",
                "<p>A rule watches a portfolio, so there has to be one to watch.</p>",
                actions='<a class="btn primary" href="/models/new">New model</a>',
            ),
            title="Monitoring · Ramos",
            section=SECTION,
        )

    if error:
        body += d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
    if ran:
        body += d.callout(
            f"Evaluated {esc(ran)}. Every rule was recorded, including the ones "
            "that decided nothing.",
            icon_name="check",
        )

    body += d.callout(
        "<b>Nothing here runs on a schedule.</b> This application has no job "
        "runner, so a rule is evaluated when you ask for it and at no other time. "
        "A rule that has never been evaluated says so rather than reading as quiet.",
        icon_name="info",
    )

    body += d.section(
        _rules_table(rules, chosen),
        heading="Rules",
        actions=(
            f'<form method="post" action="/monitoring/evaluate" class="inline-form">'
            f'<input type="hidden" name="portfolio" value="{esc(chosen)}">'
            f'<button class="btn primary" type="submit">Evaluate now</button></form>'
        ),
        note=(
            "One snapshot answers every rule on a portfolio, so the cost of a "
            "twelfth rule is a comparison rather than another analysis."
        ),
    )
    body += d.section(_alerts_table(alerts), heading="Alerts")
    body += d.section(
        _rule_form(portfolios, chosen),
        heading="Add a rule",
        note=(
            "Thresholds are typed in the metric's own unit: a percentage for a "
            "weight or a volatility, points for a Phase 5 score. The clearing "
            "level is optional and creates a band — a value inside it changes "
            "nothing, which is what stops a rule flapping."
        ),
    )
    return d.page(body, title="Monitoring · Ramos", section=SECTION)


def _chosen(portfolios: list[dict], requested: str) -> str:
    if not portfolios:
        return ""
    if requested and any(str(p["id"]) == requested for p in portfolios):
        return requested
    return str(portfolios[0]["id"])


def _selector(portfolios: list[dict], chosen: str) -> str:
    # Phase 9: inside a model workspace the model is already named, in the rail
    # and in the breadcrumb. A second selector here is how two parts of one page
    # come to disagree about which model is on screen. On the legacy route, where
    # nothing has been chosen, it still renders.
    if workspace.active() is not None:
        return ""
    links = "".join(
        f'<a class="btn sm{" primary" if str(p["id"]) == chosen else ""}" '
        f'href="/monitoring?portfolio={esc(str(p["id"]))}"'
        + (' aria-current="page"' if str(p["id"]) == chosen else "")
        + f">{esc(p['name'])}</a>"
        for p in portfolios
    )
    # A named region, matching the pattern the Transition tabs established, so a
    # reader can jump to the selector rather than tabbing through it.
    return f'<nav aria-label="Portfolio">{links}</nav>'


_STATE_TONE = {
    "breached": "neg",
    "holding": "warn",
    "quiet": "pos",
    "unevaluated": "quiet",
    "unavailable": "warn",
    "paused": "quiet",
}

_STATE_TEXT = {
    "breached": "breached",
    "holding": "in the band",
    "quiet": "within",
    "unevaluated": "never evaluated",
    "unavailable": "metric unavailable",
    "paused": "paused",
}


def _rules_table(rules: list[dict], portfolio: str) -> str:
    if not rules:
        return d.empty(
            "No rules yet",
            "<p>Add one below. Until then nothing is being watched, which is a "
            "different thing from everything being fine.</p>",
        )
    head = (
        '<tr><th>Rule</th><th>Metric</th><th>Condition</th><th class="num">Latest</th>'
        '<th>State</th><th>Last evaluated</th><th class="num">Version</th>'
        "<th></th></tr>"
    )
    rows = []
    for r in rules:
        last = r["last_evaluation"] or {}
        state = r["state"]
        value = last.get("value")
        unit = r["unit"]
        rows.append(
            "<tr>"
            f'<td>{esc(r["name"] or r["metric_label"])}</td>'
            f'<td>{esc(r["metric_label"])}</td>'
            f'<td class="mono">{esc(_condition_text(r))}</td>'
            f'<td class="num">{esc(_unit(value, unit))}</td>'
            f'<td><span class="chip {_STATE_TONE.get(state, "quiet")}">'
            f'{esc(_STATE_TEXT.get(state, state))}</span></td>'
            f'<td>{d.when(last.get("evaluated_at"))}</td>'
            f'<td class="num">{d.count(last.get("portfolio_version_no"))}</td>'
            f'<td class="num">{_toggle(r, portfolio)}</td>'
            "</tr>"
        )
        if last.get("note"):
            rows.append(
                f'<tr class="sub"><td colspan="8" class="note">'
                f'{esc(last["note"])}</td></tr>'
            )
    return d.table(
        head,
        "".join(rows),
        caption="Monitoring rules and the result of their last evaluation",
    )


def _condition_text(rule: dict[str, Any]) -> str:
    unit = rule["unit"]
    text = f"{rule['operator']} {_unit(rule['threshold'], unit)}"
    if rule.get("clear_threshold") is not None:
        text += f", clears {_unit(rule['clear_threshold'], unit)}"
    if rule.get("trigger_mode") == TriggerMode.LEVEL.value:
        text += ", repeating"
    return text


def _unit(value: Any, unit: str) -> str:
    if value is None:
        return fmt.DASH
    if unit == "fraction":
        return fmt.pct(value)
    if unit == "points":
        return fmt.signed_points(value)
    return fmt.ratio(value)


def _toggle(rule: dict[str, Any], portfolio: str) -> str:
    verb = "Pause" if rule["enabled"] else "Resume"
    # Named, because a screen reader browsing by button hears "Pause, Pause,
    # Pause" down a table of rules otherwise. The visible label stays short.
    what = rule["name"] or rule["metric_label"]
    return (
        '<form method="post" action="/monitoring/toggle" class="inline-form">'
        f'<input type="hidden" name="rule" value="{esc(rule["rule_key"])}">'
        f'<input type="hidden" name="portfolio" value="{esc(portfolio)}">'
        f'<input type="hidden" name="enabled" value="{"0" if rule["enabled"] else "1"}">'
        f'<button class="btn sm" type="submit" '
        f'aria-label="{esc(verb)} {esc(what)}">{verb}</button></form>'
    )


def _alerts_table(alerts: list[dict]) -> str:
    if not alerts:
        return d.empty(
            "No alerts",
            "<p>An alert is written when a rule crosses its threshold, and again "
            "when it comes back. Nothing has crossed.</p>",
        )
    head = (
        '<tr><th>When</th><th>Event</th><th>What it said</th>'
        '<th class="num">Value</th><th class="num">Threshold</th>'
        '<th class="num">Rule</th></tr>'
    )
    body = "".join(
        "<tr>"
        f'<td>{d.when(a["created_at"])}</td>'
        f'<td><span class="chip {"neg" if a["transition"] == "opened" else "pos" if a["transition"] == "cleared" else "warn"}">'
        f'{esc(d.humanize(a["transition"]))}</span></td>'
        f'<td class="wrap">{esc(a["message"])}</td>'
        f'<td class="num">{esc(_unit(a["value"], _metric_unit(a["metric"])))}</td>'
        f'<td class="num">{esc(_unit(a["threshold"], _metric_unit(a["metric"])))}</td>'
        f'<td class="num">v{d.count(a["rule_version"])}</td>'
        "</tr>"
        for a in alerts
    )
    return d.table(
        head,
        body,
        caption=(
            "Alert events, each recording the threshold and rule version it fired "
            "against"
        ),
    )


def _metric_unit(value: str) -> str:
    try:
        return MonitorMetric(value).unit
    except ValueError:
        return "ratio"


def _rule_form(portfolios: list[dict], chosen: str) -> str:
    metrics = "".join(
        f'<option value="{esc(m.value)}">{esc(m.label)}'
        f' ({"%" if m.unit == "fraction" else "points" if m.unit == "points" else "ratio"})'
        "</option>"
        for m in MonitorMetric
    )
    portfolio_options = "".join(
        f'<option value="{esc(str(p["id"]))}"'
        + (" selected" if str(p["id"]) == chosen else "")
        + f">{esc(p['name'])}</option>"
        for p in portfolios
    )
    operators = "".join(
        f'<option value="{esc(o.value)}">{esc(o.value)}</option>' for o in Operator
    )
    modes = "".join(
        f'<option value="{esc(t.value)}">'
        + ("once per crossing" if t is TriggerMode.EDGE else "every evaluation")
        + "</option>"
        for t in TriggerMode
    )
    return (
        '<form class="rule-form" method="post" action="/monitoring/rules">'
        # Phase 9: inside a workspace a new rule belongs to the open model. A
        # select here let somebody create a rule against a different model from
        # inside this one's screen, and the board they were looking at would then
        # not show the rule they just made.
        + (d.workspace_field() or (
            '<div class="field"><label for="mp">Portfolio</label>'
            f'<select id="mp" name="portfolio">{portfolio_options}</select></div>'
        ))
        + '<div class="field"><label for="mn">Name</label>'
        '<input type="text" id="mn" name="name" maxlength="60" '
        'placeholder="optional"></div>'
        '<div class="field"><label for="mm">Metric</label>'
        f'<select id="mm" name="metric">{metrics}</select></div>'
        '<div class="field"><label for="mo">Fires when</label>'
        f'<select id="mo" name="operator">{operators}</select></div>'
        '<div class="field"><label for="mt">Threshold</label>'
        '<input type="number" id="mt" name="threshold" step="any" required '
        'aria-describedby="mt-h">'
        '<span class="hint" id="mt-h">In the metric\'s own unit: 25 for 25%, '
        '15 for 15 points.</span></div>'
        '<div class="field"><label for="mc">Clears at</label>'
        '<input type="number" id="mc" name="clear" step="any" '
        'placeholder="optional" aria-describedby="mc-h">'
        '<span class="hint" id="mc-h">Must sit on the quiet side of the '
        'threshold.</span></div>'
        '<div class="field"><label for="mr">Repeats</label>'
        f'<select id="mr" name="trigger">{modes}</select></div>'
        '<div class="field actions">'
        '<button class="btn primary" type="submit">Add rule</button></div>'
        "</form>"
    )


# ============================================================ writes


@router.post("/monitoring/rules")
async def create_rule(request: Request) -> RedirectResponse:
    form = await request.form()
    portfolio = str(form.get("portfolio") or "")

    def back(message: str = "") -> RedirectResponse:
        # `quote` rather than a space-for-plus swap: an error message containing
        # `&`, `=` or `#` otherwise splits the query string and invents parameters
        # the destination never sent. Not an injection — the receiving screen `esc()`s
        # what it renders — but a message is data, and this is the one place in the
        # module that was building a URL by hand rather than encoding one.
        query = f"error={quote(message)}" if message else ""
        return RedirectResponse(
            workspace.after_post(
                portfolio, "/monitoring", "/monitoring", query
            ),
            status_code=303,
        )

    try:
        metric = MonitorMetric(str(form.get("metric") or ""))
        operator = Operator(str(form.get("operator") or ""))
        trigger = TriggerMode(str(form.get("trigger") or TriggerMode.EDGE.value))
    except ValueError:
        return back("That metric or operator is not one this system tracks")

    threshold = _scaled(form.get("threshold"), metric)
    if threshold is None:
        return back("The threshold must be a number")
    clear = _scaled(form.get("clear"), metric) if str(form.get("clear") or "") else None

    try:
        with session() as conn:
            user_id = str(portfolio_store.current_user_id(conn))
            pipeline.create_rule(
                conn,
                portfolio_id=portfolio,
                metric=metric,
                operator=operator,
                threshold=threshold,
                clear_threshold=clear,
                trigger_mode=trigger,
                name=str(form.get("name") or "")[:60],
                user_id=user_id,
            )
    except ValueError as exc:
        return back(str(exc))
    except DatabaseNotConfigured:
        return back("The database is unreachable")
    return back()


def _scaled(raw: Any, metric: MonitorMetric) -> float | None:
    """Read a threshold in the unit the form asks for, into the unit the data uses.

    A person types 25 for a volatility ceiling because the screen shows 20.55%.
    The stored metric is 0.2055. Doing the division here, once, beside the label
    that promised it, is the only place it can be done without a rule meaning
    something different from what its author read on the form.
    """
    try:
        value = float(str(raw))
    except (TypeError, ValueError):
        return None
    if metric.unit == "fraction":
        return value / 100.0
    return value


@router.post("/monitoring/toggle")
async def toggle(request: Request) -> RedirectResponse:
    """Pause or resume a rule, and say so when it did not happen.

    Both failure paths used to redirect to a page identical to a successful one:
    a database blip was caught and discarded, and an unknown rule key returned
    False that nobody read. The user clicked Pause, the page reloaded, and the
    rule still said Pause — indistinguishable from a slow render.
    """
    form = await request.form()
    portfolio = str(form.get("portfolio") or "")
    rule_key = str(form.get("rule") or "")
    enabled = str(form.get("enabled") or "1") == "1"

    def back(message: str = "") -> RedirectResponse:
        # `quote` rather than a space-for-plus swap: an error message containing
        # `&`, `=` or `#` otherwise splits the query string and invents parameters
        # the destination never sent. Not an injection — the receiving screen `esc()`s
        # what it renders — but a message is data, and this is the one place in the
        # module that was building a URL by hand rather than encoding one.
        query = f"error={quote(message)}" if message else ""
        return RedirectResponse(
            workspace.after_post(
                portfolio, "/monitoring", "/monitoring", query
            ),
            status_code=303,
        )

    try:
        with session() as conn:
            changed = pipeline.set_enabled(conn, rule_key, enabled)
    except DatabaseNotConfigured:
        return back("The database is unreachable, so nothing was changed")
    if not changed:
        return back(
            "That rule was not found, or was already in that state. Nothing changed"
        )
    return back()


@router.post("/monitoring/evaluate")
async def evaluate(request: Request) -> RedirectResponse:
    form = await request.form()
    portfolio = str(form.get("portfolio") or "")
    try:
        with session() as conn:
            result = pipeline.evaluate_portfolio(conn, portfolio)
            count = result.get("rules_evaluated", 0)
    except DatabaseNotConfigured:
        return RedirectResponse(
            workspace.after_post(
                portfolio, "/monitoring", "/monitoring",
                "error=The+database+is+unreachable",
            ),
            status_code=303,
        )
    label = f"{count}+rule{'' if count == 1 else 's'}"
    return RedirectResponse(
        workspace.after_post(portfolio, "/monitoring", "/monitoring", f"ran={label}"),
        status_code=303,
    )

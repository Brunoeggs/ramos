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
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ramos.api import design as d
from ramos.api import (
    assets_ui,
    charts,
    frontier_ui,
    history_ui,
    strategies_ui,
    workspace,
)
from ramos.api.design import esc, icon
from ramos.api.security import request_id_of, require_principal
from ramos.db import portfolios as portfolio_store
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.deliverables.format import NotANumber, require_number
from ramos.deliverables.types import ActivityKind
from ramos.optimize import assets as assets_engine
from ramos.optimize import history as history_engine
from ramos.optimize.request import REQUIRED_PARAMETERS, OptimizationRequest
from ramos.optimize.types import (
    PARAM_CVAR_CONFIDENCE,
    PARAM_MAX_CVAR,
    PARAM_MAX_TRACKING_ERROR,
    PARAM_MAX_VOLATILITY,
    PARAM_MIN_RETURN,
    PARAM_OMEGA_THRESHOLD,
    Constraints,
    Objective,
    OptimizationProposal,
    OptimizationStatus,
)
from ramos.pipeline import optimize as pipeline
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
    min_return: str = "",
    max_volatility: str = "",
    cvar_confidence: str = "95",
    # RC16 Part 4. Each one must ALSO be declared on `api.models.ws_strategies`
    # -- the workspace route the form actually posts to. A field declared here
    # and not there is dropped by Starlette and silently replaced by the
    # default below, which is how `cvar_confidence` came to be pinned at 95%
    # for every in-app CVaR run in Part 3.
    max_cvar: str = "",
    max_tracking_error: str = "",
    omega_threshold: str = "",
    # RC16 Part 5. Which Portfolio Growth view to draw. A query parameter
    # rather than a toggle, so the view works with scripting off and a
    # particular picture is a link somebody can send.
    scale: str = "normal",
    # RC16 Part 6. Which of the Strategies views to draw. A query parameter on
    # the EXISTING route rather than a route of its own, and that is an
    # authorization decision rather than a convenience: `/models/{id}/strategies`
    # is already classified `OPTIMIZER_RUN` in `platform.routes.ACCESS`, so the
    # Frontier laboratory inherits exactly that permission and there is no new
    # path for a classification to be forgotten on. An unclassified route is
    # refused at runtime; one that nobody adds is not a route at all.
    view: str = "overview",
    # RC16 Part 7. Which page of Monthly Returns. Declared HERE and on
    # `api.models.ws_strategies`, or Starlette drops it and the delegate's own
    # default silently wins -- the documented `cvar_confidence` trap.
    page: str = "1",
    # RC16 Part 8. Which calendar year the Annual Asset Returns bars show.
    # Declared HERE and on `api.models.ws_strategies`, or Starlette drops it
    # and this signature's default silently wins -- the documented
    # `cvar_confidence` trap, which this parameter is the fifth to avoid.
    year: str = "",
    error: str = "",
    done: str = "",
) -> Response:
    require_principal(request)

    # Anything unrecognised is the overview, not an error: a view name is not
    # something a reader types, so a bad one means a stale link. `proposal` is
    # the name this tab shipped under in Part 6 and is kept as an alias, so
    # links already sent still land where they did.
    wanted_view = str(view).lower()
    if wanted_view == "proposal":
        wanted_view = "overview"
    view = wanted_view if wanted_view in VIEWS else "overview"

    # Parsed BEFORE the session, and a bad field is answered inline rather than
    # by a redirect. The redirect this replaces carried only the error back, so
    # every other choice on the form -- the objective included -- reverted to
    # its default: the reader was shown "that is not a rate" above a complete
    # minimum-variance result they had not asked for. A refusal must not arrive
    # beside an answer, and what somebody typed must survive being told it was
    # wrong.
    wanted = pipeline.parse_objective(objective)
    # One dict, built once, read by the parser and handed back to the form so
    # what somebody typed survives being told it was wrong.
    supplied = {
        "min_return": min_return,
        "max_volatility": max_volatility,
        "cvar_confidence": cvar_confidence,
        "max_cvar": max_cvar,
        "max_tracking_error": max_tracking_error,
        "omega_threshold": omega_threshold,
    }
    unreadable = ""
    parameters: dict[str, float] = {}
    rate: float | None = None
    rules: Constraints | None = None
    if wanted is not None:
        try:
            rules = _constraints(
                max_weight, min_weight, cash_floor, long_only, locked
            )
            parameters = _parameters(wanted, supplied)
            rate = _number(rf)
        except _Unreadable as exc:
            unreadable = str(exc)

    outcome = None
    proposal = None
    prepared = None
    try:
        with session() as conn:
            portfolios = portfolio_store.list_portfolios(conn)
            if not portfolios:
                return HTMLResponse(_empty())
            chosen = portfolio or str(portfolios[0]["id"])
            record = portfolio_store.get_portfolio(conn, chosen)
            if record is None:
                return HTMLResponse(_empty(unknown=True), status_code=404)

            if wanted is None:
                proposal = pipeline.unsupported(objective)
            elif unreadable:
                proposal = None
            else:
                # RC16 Part 2: the visible path runs inside a frozen analysis
                # context. Everything the screen goes on to draw -- the two
                # rings, every row of the performance table -- is measured
                # against the same one, which is what stops half the page
                # describing a different window from the other half.
                # **READ HERE, SOLVE BELOW.** `prepare` is the only half
                # of a run that touches the connection; the arithmetic that
                # follows is tens of seconds on a hundred-point frontier, and
                # holding a tenant-scoped transaction open across it pins one
                # of two worker connections for the whole of it. Nothing on
                # the context lazy-loads -- this application has no ORM -- so
                # the solve is as correct outside the session as in it.
                prepared = pipeline.prepare(
                    conn,
                    chosen,
                    OptimizationRequest(
                        objective=wanted,
                        portfolio_id=chosen,
                        constraints=rules,
                        risk_free_rate=rate,
                        parameters=parameters,
                    ),
                    # The stored fund fees, and only for the one view with a
                    # column for them. Read here because this is the half
                    # that holds the connection; the Assets table is built
                    # after it closes and cannot reach for a row.
                    with_reference=view == "assets",
                )
        # The session is closed. The expensive part runs out here.
        #
        # **Each view pays for what it draws and nothing else.** The
        # hundred-point laboratory belongs to Frontier, the twenty-one point
        # curve to Overview, and Performance and Risk read the historical
        # series and need no frontier at all -- so they build none rather than
        # solving one to throw it away.
        surfaces = ""
        if prepared is not None:
            outcome = pipeline.complete(
                prepared,
                with_lab=view == "frontier",
                with_frontier=view in ("overview", "frontier"),
            )
            proposal = outcome.proposal
            if view == "assets":
                # **Not gated on `proposal.is_ok`.** Assets describes the
                # book the reader holds: its securities, their history, its
                # own decomposition. An objective that refused says nothing
                # about any of that, and blanking six sections because a
                # dropdown could not be satisfied would be the Frontier tab's
                # defect repeated. The Optimized column simply is not there.
                surfaces = _assets(request, outcome, year)
            elif proposal.is_ok and view in ("performance", "risk"):
                # Built inside the `try`: a fault here is a fault on this
                # screen, and deserves the same reference id as any other
                # rather than a bare 500 with nothing to look it up by.
                surfaces = _history(request, outcome, view, page)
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
    if unreadable:
        body += d.callout(esc(unreadable), tone="crit", icon_name="alert", alert=True)
    if error:
        body += d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
    if done:
        body += d.callout(esc(done), icon_name="check")

    # The secondary navigation. Links, so both views work with scripting off
    # and a particular one is a URL somebody can send -- and so that moving
    # between them preserves the objective, every constraint and every method
    # parameter rather than silently resetting them, which is the defect
    # `api/stats.py::_href` records one screen over.
    body += d.segmented(
        [
            (_view_href(request, key), label, view == key)
            for key, label in VIEWS.items()
        ],
        label="Strategies view",
    )

    body += d.section(
        _form(portfolios, chosen, objective, max_weight, min_weight, cash_floor,
              long_only, locked, min_return, max_volatility, cvar_confidence,
              max_cvar, max_tracking_error, omega_threshold, view=view),
        heading="Portfolio Optimization",
    )

    # A refusal shows the refusal and NOTHING else. Leaving the previous run's
    # rings and table on screen under an error would be an answer to a question
    # the reader has just been told has none.
    if proposal is None:
        # A field could not be read, so nothing was optimised. The form above
        # still carries what was typed; there is deliberately no result here.
        pass
    elif not proposal.is_ok:
        body += d.callout(
            f"<b>{esc(proposal.status.label)}.</b> {esc(proposal.message)}",
            tone="warn" if proposal.status is not OptimizationStatus.SOLVER_FAILED else "crit",
            icon_name="alert",
            alert=True,
        )
        # The objective refused, so there is no Optimized marker -- but the
        # efficient frontier does not depend on the objective, and the reader
        # came to this tab to see it. The refusal above says what is missing.
        if view == "frontier" and outcome is not None:
            body += _laboratory(outcome)
        elif view == "assets" and outcome is not None:
            # Same reasoning as the frontier above: the securities in this
            # book and what they did are not the objective's to refuse.
            body += surfaces
    elif outcome is not None:
        if view == "frontier":
            body += _laboratory(outcome)
        elif view == "assets":
            body += surfaces
        elif view in ("performance", "risk"):
            body += surfaces
        else:
            body += _answer(request, outcome, chosen)

    titles = {
        "overview": "Strategies",
        "frontier": "Strategies: Frontier",
        "performance": "Strategies: Performance",
        "risk": "Strategies: Risk",
        "assets": "Strategies: Assets",
    }
    return HTMLResponse(
        d.page(
            body,
            # A full page load announces the title, so four views sharing one
            # was four destinations a screen reader could not tell apart.
            title=f"{titles.get(view, 'Strategies')} · Ramos",
            section=SECTION,
            # `js/strategies.js` only, never `js/app.js`: `page()` already emits
            # that one, and naming it here is what loaded it twice -- see below.
            # `js/chart.js` too, since Part 7 draws a `line_chart` on the
            # Risk view and Part 5 draws one on Overview. `d.page` merges no
            # scripts in, so a screen that emits the `data-lc` contract and
            # does not name this file gets a chart whose crosshair, tooltip,
            # scrubber and legend are all inert -- while the SVG still draws,
            # so nothing looks broken. CLAUDE.md records the Stats screen
            # shipping exactly that.
            scripts=("js/strategies.js", "js/chart.js"),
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


#: Every method parameter, by the form field that carries it. **ONE table.**
#:
#: The form reads it to render, `_parameters` reads it to parse, and
#: `_form` derives each panel's owners from `REQUIRED_PARAMETERS`. Before Part
#: 4 the mapping was implicit in three hand-written panels and a hand-written
#: `fields` dict, which is two places to add a parameter and two places for
#: one of them to be forgotten -- and the forgotten one is silent, because an
#: unparsed field is simply absent and the objective is refused for want of a
#: parameter the reader can see they typed.
FORM_FIELD: Mapping[str, str] = {
    PARAM_MIN_RETURN: "min_return",
    PARAM_MAX_VOLATILITY: "max_volatility",
    PARAM_CVAR_CONFIDENCE: "cvar_confidence",
    PARAM_MAX_CVAR: "max_cvar",
    PARAM_MAX_TRACKING_ERROR: "max_tracking_error",
    PARAM_OMEGA_THRESHOLD: "omega_threshold",
}

#: Which objectives each FIELD serves, derived rather than written out.
#:
#: Four objectives share the minimum-expected-return box and three share the
#: CVaR confidence box. Rendering one panel per OBJECTIVE would emit four
#: inputs all named `min_return`, and a browser submits every one of them --
#: `hidden` hides a field, it does not stop it being sent. Starlette keeps the
#: last, so the value a reader could see and edit would lose to a stale one
#: from a panel they could not. One panel per field removes the duplicate
#: names entirely rather than arbitrating between them.
FIELD_OWNERS: Mapping[str, tuple[str, ...]] = {
    name: tuple(
        sorted(
            o.value
            for o in Objective
            if param in REQUIRED_PARAMETERS.get(o, ())
        )
    )
    for param, name in FORM_FIELD.items()
}


def _parameters(
    objective: Objective,
    supplied: Mapping[str, str],
) -> dict[str, float]:
    """The one parameter the chosen objective is defined by, as a fraction.

    **Only the selected objective's own field is read.** Switching the chooser
    leaves the other field in the query string, and sending both would have the
    domain refuse a parameter the reader never meant to supply.

    Blank is left OUT rather than defaulted. A minimum expected return of zero
    is a real constraint somebody might want; it is not the same statement as
    not having said, and the refusal for the second one names what is missing.

    `_number` is reused rather than reimplemented, so every one of these fields
    reads a percentage exactly as every other rate on this screen does -- and
    an unreadable one raises `_Unreadable` here instead of arriving at the
    solver as a NaN.

    **Every parameter is a percentage on the screen and a fraction in the
    domain**, including the two Part 4 ceilings and the Omega threshold. A
    confidence level, a daily CVaR cap, an annual tracking-error cap and a
    minimum acceptable return are all read through the same `_number`, and
    each one's domain band refuses the un-divided form -- which is what makes a
    mis-typed `95` a named refusal rather than a strange answer.
    """
    out: dict[str, float] = {}
    for required in REQUIRED_PARAMETERS.get(objective, ()):
        value = _number(supplied.get(FORM_FIELD[required], ""))
        if value is not None:
            out[required] = value
    return out


def _constraints(
    max_weight: str, min_weight: str, cash_floor: str, long_only: str, locked: str
) -> Constraints:
    """The portfolio limits, or a refusal naming the field that could not be read.

    **This used to swallow a bad value and substitute a default**, and it was the
    same defect the parameter fields were fixed for one function away. A manager
    typing `10%` into "Maximum per holding" -- the percent sign is in the label,
    so typing it again is an ordinary thing to do -- hit `float("10%")`, got a
    `ValueError`, and `max_weight` became 1.0: NO CAP AT ALL. What rendered was a
    complete, confident optimisation with a fresh ring, a fresh weights table and
    a fresh performance summary, built against a concentration limit the reader
    believed they had set. Nothing on the page said otherwise, because from the
    optimiser's point of view nothing had gone wrong.

    A percentage outside 0 to 100 is refused for the same reason rather than
    clamped: silently reading 150 as "no limit" answers a question nobody asked.
    """

    def pct(raw: str, field: str, default: float) -> float:
        text = (raw or "").strip()
        if not text:
            return default
        try:
            value = require_number(text, field=field)
        except NotANumber:
            raise _Unreadable(
                f"'{text}' is not a percentage for {field}. Enter a number "
                "between 0 and 100, like 35."
            ) from None
        if not 0.0 <= value <= 100.0:
            raise _Unreadable(
                f"{field} must be between 0 and 100 percent; {text} is outside it."
            )
        return value / 100.0

    return Constraints(
        long_only=long_only == "1",
        min_weight=pct(min_weight, "the minimum per holding", 0.0),
        max_weight=pct(max_weight, "the maximum per holding", 1.0) or 1.0,
        cash_floor=pct(cash_floor, "the cash floor", 0.0),
        locked=tuple(t.strip().upper() for t in locked.split(",") if t.strip()),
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
    min_return: str,
    max_volatility: str,
    cvar_confidence: str = "95",
    max_cvar: str = "",
    max_tracking_error: str = "",
    omega_threshold: str = "",
    view: str = "overview",
) -> str:
    options = "".join(
        f'<option value="{esc(str(p["id"]))}"'
        f'{" selected" if str(p["id"]) == chosen else ""}>{esc(p["name"])}</option>'
        for p in portfolios
    )
    # **ONE CONTROL, NOT FIFTEEN.** This was fifteen `radio-card` labels, each
    # carrying its objective's full description, so the setup form opened with
    # the entire catalog and its methodology essay expanded -- about two screens
    # of text above the constraints, every time, whatever the reader had already
    # chosen. A `<select>` closes to the one line that answers "what am I
    # optimising?" and opens to the catalog when that is the question.
    #
    # **The catalog, the values and the backend identifiers are untouched.**
    # `Objective` still has fifteen members, the submitted field is still
    # `objective`, and each option's value is still `o.value` -- so
    # `pipeline.parse_objective` receives exactly what it received before and
    # every solve, refusal, reading and `config_hash` is unchanged.
    #
    # Grouped by `o.family` rather than by a prefix on the label, because that
    # is where the grouping is a contract: `_FAMILY` is a table and
    # `test_optimize_part4` asserts its four counts, while a label prefix is one
    # relabel from regrouping the menu silently.
    families: dict[str, list[Objective]] = {}
    for o in Objective:
        families.setdefault(o.family, []).append(o)
    objectives = "".join(
        f'<optgroup label="{esc(family)}">'
        + "".join(
            f'<option value="{o.value}" data-objective="{o.value}"'
            + (" selected" if o.value == objective else "")
            + f">{esc(o.menu)}</option>"
            for o in members
        )
        + "</optgroup>"
        for family, members in families.items()
    )
    # The chosen method's own sentence, below the control rather than beside
    # fifteen of them. Server-rendered, so it is right with scripting off; the
    # script swaps it as the selection changes.
    descriptions = "".join(
        f'<span class="hint method-describes" data-for="{o.value}"'
        + ("" if o.value == objective else " hidden")
        + f">{esc(o.describes)}</span>"
        for o in Objective
    )

    # **And all fifteen, in one closed disclosure.**
    #
    # The cards this replaced showed every method's description at once, so a
    # reader could compare them before choosing. Swapping one description in is
    # better for the common case and strictly worse for the first one: without
    # scripting nothing swaps at all, and the only way to learn what another
    # method does would have been to submit and run an analysis that reads the
    # whole window. The disclosure is server-rendered and native, so it works
    # with scripting off, and it is closed so it costs the common case nothing.
    catalogue = d.disclosure(
        "What each method does",
        "<dl class=\"method-list\">"
        + "".join(
            f"<dt>{esc(o.menu)}</dt><dd>{esc(o.describes)}</dd>"
            for o in Objective
        )
        + "</dl>",
    )

    # ONE PANEL PER FIELD, not per objective, and the difference is a defect
    # rather than a tidy-up. Four of the fifteen objectives are defined by a
    # minimum expected return and three by a CVaR confidence level; a panel per
    # objective would emit four inputs all named `min_return`. A browser
    # submits every one of them -- `hidden` hides a control, it does not stop
    # it being sent -- and Starlette keeps the LAST, so the box a reader can
    # see and edit would silently lose to a stale value in a panel they
    # cannot. One panel per field has no duplicate names to arbitrate between.
    #
    # `data-when` is therefore a SPACE-SEPARATED TOKEN LIST of the objectives
    # a field serves, derived from `REQUIRED_PARAMETERS` rather than written
    # out, so an objective that gains a parameter gains its control with no
    # edit here.
    #
    # And an inactive panel is `disabled` as well as `hidden`. Disabled is the
    # only attribute that keeps a control out of the submission; without it the
    # server's whitelist is the sole thing standing between a hidden box and a
    # constraint the reader never set, and a whitelist is one forgotten entry
    # from being no protection at all.
    #
    # With scripting off the page is still correct: the server renders the
    # panel for the objective currently chosen and disables the rest, so
    # choosing another and submitting reveals its field on the next render.
    def panel(param: str, body: str) -> str:
        owners = FIELD_OWNERS[FORM_FIELD[param]]
        on = objective in owners
        state = "" if on else " hidden"
        return (
            f'<div class="method-panel" data-when="{esc(" ".join(owners))}"'
            f'{state}>{body if on else body.replace("<input ", "<input disabled ")}'
            "</div>"
        )

    def field(
        param: str,
        ident: str,
        label: str,
        hint: str,
        value: str,
        extra: str = "",
    ) -> str:
        name = FORM_FIELD[param]
        return panel(
            param,
            f"""
      <div class="field">
        <label for="{ident}">{esc(label)}</label>
        <input type="number" step="any" id="{ident}" name="{name}"{extra}
               value="{esc(value)}" aria-describedby="{ident}-h">
        <span class="hint" id="{ident}-h">{esc(hint)}</span>
      </div>""",
        )

    assumptions = (
        field(
            PARAM_MIN_RETURN,
            "opt-target",
            "Minimum Expected Return (% a year)",
            "The least this portfolio may be expected to return. No allocation "
            "that reaches it means a refusal, not a lowered target.",
            min_return,
            ' placeholder="8.00"',
        )
        + field(
            PARAM_MAX_VOLATILITY,
            "opt-cap",
            "Maximum Volatility (% a year)",
            "The most volatility this portfolio may carry. No allocation within "
            "it means a refusal, not a raised ceiling.",
            max_volatility,
            ' min="0" placeholder="12.00"',
        )
        + field(
            PARAM_CVAR_CONFIDENCE,
            "opt-conf",
            "Confidence Level (%)",
            "How far into the losing tail to look. At 95% the figure is the "
            "average of the worst one day in twenty. A higher level is a "
            "smaller tail, and too small a tail is refused rather than "
            "averaged.",
            cvar_confidence,
            ' min="50" max="99.99" placeholder="95"',
        )
        + field(
            PARAM_MAX_CVAR,
            "opt-maxcvar",
            "Maximum Daily CVaR (%)",
            "The deepest average loss on the worst days this portfolio may "
            "carry. A DAILY figure, like the CVaR on the Risk screen -- an "
            "expected shortfall does not scale by the square root of time, so "
            "there is nothing honest to annualize it with.",
            max_cvar,
            ' min="0" max="100" placeholder="2.00"',
        )
        + field(
            PARAM_MAX_TRACKING_ERROR,
            "opt-maxte",
            "Maximum Tracking Error (% a year)",
            "How far this portfolio may wander from the benchmark, as an "
            "ANNUAL figure, which is how a tracking error is normally quoted. "
            "It bounds the size of the difference and says nothing about its "
            "direction.",
            max_tracking_error,
            ' min="0" placeholder="4.00"',
        )
        + field(
            PARAM_OMEGA_THRESHOLD,
            "opt-omega",
            "Minimum Acceptable Return (% a year)",
            "The annual return you are indifferent to. Gains above it are "
            "counted against shortfalls below it. May be negative, and is "
            "converted to a daily figure exactly the way the risk-free curve "
            "is.",
            omega_threshold,
            ' placeholder="4.00"',
        )
    )

    # Phase 9: the model is fixed inside a workspace, and the form posts back to
    # the model's own route so submitting it does not walk out of the workspace.
    action = d.workspace_action("/strategies", "/strategies")
    portfolio_field = d.workspace_field() or (
        '<div class="field">'
        '<label for="opt-portfolio">Portfolio</label>'
        f'<select id="opt-portfolio" name="portfolio">{options}</select>'
        "</div>"
    )

    # The hidden `view` field below carries which tab the reader is on
    # through the submit. Without it, changing the objective from the Frontier
    # tab would answer on the Proposal tab -- the selection honoured and the
    # page silently somewhere else. A Python comment rather than an HTML one,
    # because implementation commentary has no business in a served document.
    return f"""
<form method="get" action="{action}" class="stack" data-strategies
      data-pending-message="Optimising. This reads the whole analysis window.">
  <input type="hidden" name="view" value="{esc(view)}">
  <div class="field-row">
    {portfolio_field}
  </div>
  <div class="field-row">
    <div class="field">
      <label for="opt-objective">Objective</label>
      <select id="opt-objective" name="objective" data-objective-select
              aria-describedby="opt-objective-h">
        {objectives}
      </select>
      <span class="hint" id="opt-objective-h">{descriptions}</span>
      {catalogue}
    </div>
  </div>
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
  <button class="btn primary" type="submit" data-pending-label="Optimising…">
    {icon("target")}<span class="btn-label">Optimise</span>
  </button>
  <p class="hint" data-pending-status role="status"></p>
</form>
"""


#: The Strategies secondary navigation, in the roadmap's order.
VIEWS: Mapping[str, str] = {
    "overview": "Overview",
    "frontier": "Frontier",
    "performance": "Performance",
    "risk": "Risk",
    "assets": "Assets",
}


def _history(request: Request, run: Any, view: str, page: str) -> str:
    """The Part-7 Performance and Risk surfaces, from one historical reading.

    **One `PortfolioHistory` per request, whichever surface is drawn.** The
    annual table, the monthly table, the drawdown chart, both episode tables
    and the stress periods all read it, so none can describe a different
    window from the one beside it.
    """
    history = history_engine.build(run)
    if not history.available:
        return d.section(
            d.callout(f"<p>{esc(history.message)}</p>", icon_name="info"),
            heading="Performance" if view == "performance" else "Risk",
            meta="Not available for this analysis",
        )
    # **THE CAVEATS TRAVEL WITH THE FIGURES.**
    #
    # These two surfaces are the most backtest-looking thing in the product:
    # a table of what the Optimized weights "would have returned" each year,
    # and its drawdowns through the COVID crash. Those weights were chosen by
    # reading this very window, which is what `IN_SAMPLE_NOTE` says in as many
    # words -- and it, along with every context diagnostic (short history, an
    # unstable covariance, a basis not pinned to the cutoff), was rendered
    # only on Overview. A reader who optimised and clicked straight to Risk
    # saw the evidence and none of the warnings.
    comparison = getattr(run, "comparison", None)
    caveats = ""
    if comparison is not None:
        caveats = (
            f'<p class="hint">{esc(comparison.note)}</p>'
            if comparison.note
            else ""
        ) + strategies_ui.caveats(
            comparison, run.proposal.warnings, proposal=run.proposal
        )

    if view == "risk":
        return history_ui.risk(history, caveats)
    try:
        wanted = int(page)
    except (TypeError, ValueError):
        # A page number is not something a reader types; a bad one means a
        # stale link, so it lands on the first page rather than refusing.
        wanted = 1
    return history_ui.performance(
        history, wanted, lambda n: _page_href(request, n), caveats
    )


def _page_href(request: Request, page: int) -> str:
    """The current URL with the monthly page swapped, and nothing else.

    Every other choice survives -- the objective, the constraints, the view --
    because turning a page must not quietly re-answer a different question.
    """
    params = {
        k: v
        for k, v in request.query_params.items()
        if k not in {"page", "error", "done"}
    }
    params["page"] = str(page)
    return f"{request.url.path}?{urlencode(params)}"


def _assets(request: Request, run: Any, year: str) -> str:
    """The Part-8 Assets surface, from ONE asset-analytics result.

    **One `AssetAnalytics` per request, and all six sections read it.** The
    asset table, the trailing returns, the correlation grid, both
    decompositions and the annual chart therefore cannot describe different
    windows, universes or covariances from one another.

    What that does NOT mean, and the first version of this docstring claimed
    it did: a year chip is an ordinary GET, so the request that serves it runs
    `prepare` and `complete` -- the database read and the solve -- exactly as
    every other link on this screen does. Within one request nothing is
    computed twice; across two requests everything is. Saying otherwise would
    have told the next reader that a cheap path exists here when it does not,
    and would have made the real consequence invisible: because `as_of` is
    None, a vendor refresh between two clicks can move the window under a
    reader who believes they only changed the year.
    """
    result = assets_engine.build(run)
    comparison = getattr(run, "comparison", None)
    # **The context's own diagnostics are rendered whether or not an objective
    # succeeded.** This surface is deliberately shown on a refusal -- the
    # securities in this book and what they did are not the objective's to
    # withhold -- and a refusal carries no comparison, so building the caveats
    # only from one meant the single case where figures appear without a
    # proposal was the case where thin history, an unstable covariance and
    # `basis_not_pinned_to_cutoff` stopped being disclosed.
    caveats = ""
    if comparison is not None:
        caveats = (
            f'<p class="hint">{esc(comparison.note)}</p>' if comparison.note else ""
        ) + strategies_ui.caveats(
            comparison, run.proposal.warnings, proposal=run.proposal
        )
    else:
        # Through the same renderer as every other tab. This built its own
        # callout, so the one surface that shows figures without a proposal was
        # also the one whose caveats did not look like anybody else's.
        caveats = strategies_ui.caveats(
            None, diagnostics=tuple(getattr(run.context, "warnings", ()) or ())
        )
    # The selector offers three years and nothing else, so a default from
    # outside them would open on a chip the control does not show.
    wanted = year or result.default_year
    return assets_ui.assets(
        result, wanted, lambda label: _year_href(request, label), caveats
    )


def _year_href(request: Request, year: str) -> str:
    """The current URL with the annual-returns year swapped, and nothing else.

    A real link, so the selector works with scripting off. Every other choice
    survives -- the objective, the constraints, the view -- because changing
    which year a bar chart shows must not quietly re-answer a different
    question. Nothing is written and nothing is adopted; it is a GET.

    **The fragment is load-bearing, and it names the SECTION.** The selector
    is the last of six sections, so without it a keyboard or screen-reader
    reader who picks a year lands back at the top of the document, in front of
    the rail, the Strategies tabs and the optimisation form, and has to travel
    the whole page again to see what they changed. It pointed at the chart
    figure first, which is below the chips and -- when the chosen year has no
    data -- is not rendered at all, so the fragment dangled in exactly the case
    the three required years make reachable.
    """
    params = {
        k: v
        for k, v in request.query_params.items()
        if k not in {"year", "error", "done"}
    }
    params["year"] = year
    return f"{request.url.path}?{urlencode(params)}#{assets_ui.ANNUAL_ANCHOR}"


def _view_href(request: Request, view: str) -> str:
    """The current URL with the Strategies view swapped, and nothing else.

    Every other choice on the page is preserved. Moving to the Frontier tab
    must not reset the objective, the weight caps or the method parameter --
    the whole point of the tab is to look at the same analysis another way.
    """
    # `error` and `done` go with it. They describe something that happened on
    # the view being left -- a refused field, an adopted proposal -- and
    # carrying them across re-shows a banner about an action the reader has
    # already moved on from. `_growth_href` has the same shape and the same
    # argument applies to it.
    # `page` goes too: a monthly page number means nothing on Risk, and
    # carrying it would drop a reader on page four of a table they have not
    # opened when they come back to Performance. `year` is the same argument
    # one tab over -- it names a bar chart only Assets draws.
    drop = {"view", "page", "year", "error", "done"}
    params = {k: v for k, v in request.query_params.items() if k not in drop}
    params["view"] = view
    return f"{request.url.path}?{urlencode(params)}"


def _laboratory(run: Any) -> str:
    """The five Part-6 sections, in the order the roadmap names them.

    Assets, correlations, the frontier, the transition map, the hundred
    portfolios. **Every one reads the same `FrontierLab`**, which was built
    from the same context as the proposal above it and carries the same
    `context_hash`, so no section on this page can be describing a different
    window, a different covariance or a different set of constraints from the
    section beside it.
    """
    lab = getattr(run, "lab", None)
    if lab is None:
        # Reachable only if the view was rendered without the laboratory being
        # asked for. A sentence rather than an empty page, for the reason
        # `design.absent` exists: a reader who finds nothing cannot tell
        # whether they missed it or the product lacks it.
        return d.section(
            d.callout(
                "<p>The frontier laboratory was not built for this run.</p>",
                icon_name="info",
            ),
            heading="Efficient Frontier",
            meta="Not available",
        )
    if not lab.ok:
        # **ONE refusal, not five empty sections.** The five surfaces describe
        # one analysis; if that analysis has no frontier, five headings each
        # reporting their own absence would read as five separate faults.
        return d.section(
            # The engine's sentence already opens with what went wrong
            # ("This frontier could not be built: ..."), so a heading-shaped
            # preamble in front of it said the same thing twice.
            d.callout(
                f"<p>{esc(lab.message)}</p>",
                icon_name="info",
            ),
            heading="Efficient Frontier Laboratory",
            meta="Not available for this analysis",
        )

    window = ""
    comparison = getattr(run, "comparison", None)
    if comparison is not None and comparison.observations:
        window = f"{d.count(comparison.observations)} sessions"

    body = d.section(
        frontier_ui.assets_table(lab),
        heading="Efficient Frontier Assets",
        meta=f"{d.count(len(lab.assets))} eligible securities",
    )
    body += d.section(
        frontier_ui.correlations(lab),
        heading="Asset Correlations",
        meta="From the same covariance the frontier was swept over",
    )
    body += d.section(
        frontier_ui.frontier_figure(lab, window_text=window),
        heading="Efficient Frontier",
        meta=f"{lab.solved} solved portfolios, lowest risk to highest return",
    )
    body += d.section(
        frontier_ui.transition_map(lab),
        heading="Transition Map",
        meta="Lower risk on the left, higher risk on the right",
    )

    # **The count in the heading is a guarantee now, not a hope.**
    #
    # `frontier.build` refuses a curve it could not complete, so reaching here
    # means every one of the requested portfolios was solved. The partial
    # state this used to describe -- a warning above a table of ninety-seven
    # real rows and three refusals -- no longer exists: a frontier is all of
    # its points or it is an explicit unavailable state, and the reader is
    # never asked to read a curve with holes in it.
    body += d.section(
        frontier_ui.portfolios_table(lab),
        heading=frontier_ui.TABLE_HEADING,
        meta=f"{lab.solved} solved portfolios, each with its weights",
    )
    body += d.section(
        frontier_ui.provenance(lab),
        heading="What This Frontier Assumes",
        meta="The one analysis every section above was read from",
    )
    return body


def _growth_href(request: Request, scale: str) -> str:
    """The current URL with the growth scale swapped.

    Every other choice on the page is preserved, which is the point: changing
    the picture must not silently reset the objective, the constraints or the
    method parameter. The same defect `api/stats.py::_href` records one screen
    over, where a benchmark control dropped three of the six parameters it
    shared a page with.
    """
    params = {k: v for k, v in request.query_params.items() if k != "scale"}
    params["scale"] = scale
    return f"{request.url.path}?{urlencode(params)}"


def _answer(request: Request, run: Any, portfolio_id: str) -> str:
    """One successful optimisation, in the order a reader needs it.

    Allocation first, because the question is what would change; the table of
    weights beneath it, because a ring is not a reading; then the performance
    summary with its own caveat; then what was assumed, then the one control
    that can act on any of it.
    """
    p = run.proposal
    comparison = run.comparison
    window = ""
    if comparison.analysis_start and comparison.analysis_end:
        window = (
            f"{d.day(comparison.analysis_start)} to "
            f"{d.day(comparison.analysis_end)}, "
            f"{d.count(comparison.observations)} sessions"
        )

    body = d.section(
        strategies_ui.allocations(run.provided_ring, run.optimized_ring),
        heading="Allocation",
        meta="The portfolio as it stands, and as this objective would have it",
    )
    body += d.section(
        strategies_ui.weights_table(
            run.holdings,
            label=p.objective.label,
            provided_cash=run.provided_cash,
            optimized_cash=run.optimized_cash,
        ),
        heading="Holdings",
        meta="Every weight in both portfolios, and what would move",
    )
    body += d.section(
        strategies_ui.performance_summary(comparison)
        + f'<p class="hint">{esc(comparison.note)}</p>',
        heading="Performance Summary",
        meta=window,
    )

    # ------------------------------------------- RC16 Part 5: the report
    #
    # Growth, then the years, then the trailing windows -- widest view to
    # narrowest, which is the order a reader works in and the order the
    # roadmap names. Every section reads the SAME `OptimizationComparison`
    # the summary above it did, so no figure here can describe a different
    # window from the one in the table.
    scale = (request.query_params.get("scale") or "normal").lower()
    if scale not in {k for k, _ in strategies_ui.GROWTH_SCALES}:
        scale = "normal"
    body += d.section(
        strategies_ui.growth_scales(scale, lambda k: _growth_href(request, k))
        + strategies_ui.growth_chart(comparison, scale=scale),
        heading="Portfolio Growth",
        meta="Both portfolios from one starting balance, over the same window",
    )
    body += d.section(
        strategies_ui.annual_returns(comparison),
        heading="Annual Returns",
        meta="Calendar years, with partial years marked",
    )
    body += d.section(
        strategies_ui.trailing_returns(comparison),
        heading="Trailing Returns",
        meta="Cumulative over each window",
    )
    # WHAT THE OBJECTIVE ITSELF SCORED, when it has a reading of its own.
    # Placed above the performance table rather than inside it, because the
    # two are measured differently: this is at constant weights rebalanced
    # every session, and the table below runs the same weights under the
    # portfolio's own rebalance policy. `basis` carries the unit so a daily
    # tail loss is never read beside an annual volatility.
    if p.objective_reading is not None:
        body += d.section(
            _reading(p.objective_reading, p.objective.label),
            heading=p.objective_reading.label,
            meta="What this objective measured, for both portfolios",
        )

    body += strategies_ui.caveats(comparison, p.warnings, proposal=p)
    body += _frontier(run)
    body += _stamp(p)
    body += _adopt_form(p, portfolio_id)
    return body


def _reading(reading: Any, objective_label: str) -> str:
    """The objective's own figure for both portfolios, side by side.

    `Provided Portfolio` and the objective's own name, never "before" and
    "after": nothing has been adopted, and a pair of words implying a sequence
    would say otherwise on a screen whose whole contract is that running an
    optimisation changes nothing.
    """
    # **A RATIO IS NOT A RATE, and printing one as a percentage is off by a
    # factor of a hundred while looking entirely plausible.** This read every
    # non-daily basis as "Annualized figure" and rendered every value through
    # `d.pct`, which was right while the only readings were a CVaR, a tracking
    # error and a growth rate. RC16 Part 4 added three DIMENSIONLESS ones --
    # Omega, Sortino and the information ratio -- and an Omega of 1.34 showed
    # as "134.00%" under a caption asserting it was an annual rate.
    #
    # `ObjectiveReading.basis` already carried the distinction; only this
    # renderer was not reading it.
    unit = {
        "daily": "Daily figure",
        "ratio": "Dimensionless ratio",
        "over the window": "Over the whole window",
    }.get(reading.basis, "Annualized figure")
    ratio = reading.basis == "ratio"

    def wrap(value: float | None) -> str:
        """One cell, which is either a figure or a MARKED absence.

        Never a zero. A tracking error of zero is a real and meaningful
        answer -- it is what a perfect replica scores -- so the value an
        absence takes must not be a value a portfolio can have.
        """
        if value is None:
            return f'<td>{d.absent("Not available for this portfolio")}</td>'
        shown = d.ratio(value) if ratio else d.pct(value)
        return f'<td class="num">{shown}</td>'

    return (
        '<table class="grid"><caption class="u-sr">'
        + esc(reading.label)
        + " for both portfolios</caption><thead><tr><th>Portfolio</th>"
        + f"<th>{esc(reading.label)}</th></tr></thead><tbody>"
        + '<tr><th scope="row">Provided Portfolio</th>'
        + wrap(reading.provided)
        + "</tr>"
        + f'<tr><th scope="row">{esc(objective_label)}</th>'
        + wrap(reading.proposed)
        + "</tr></tbody></table>"
        + f'<p class="hint">{esc(unit)}. {esc(reading.note)}</p>'
    )


def _frontier(run: Any) -> str:
    """The efficient frontier, when one was built for this run.

    A refusal renders as a sentence rather than as nothing: a reader who finds
    no chart cannot tell whether they missed it, the product lacks it, or this
    portfolio has none -- the same rule `design.absent` exists for one layer
    down.
    """
    curve = getattr(run, "frontier", None)
    if curve is None:
        return ""
    if not curve.ok:
        return d.section(
            # `tone=`, not `kind=`. `design.callout` has no `kind`
            # parameter and never has, so this raised `TypeError` on every
            # frontier refusal -- a 500 on a page whose proposal was fine, in
            # the one branch that exists to explain why there is no curve. And
            # the message is escaped: `callout`'s body is raw HTML, and
            # `esc` is manual in this application.
            d.callout(esc(curve.message), icon_name="info"),
            heading="Efficient Frontier",
            meta="Not available for this analysis",
        )
    window = ""
    comparison = getattr(run, "comparison", None)
    if comparison is not None and comparison.observations:
        window = f"{d.count(comparison.observations)} sessions"
    chart = charts.frontier_chart(
        [point.as_dict() for point in curve.points],
        [marker.as_dict() for marker in curve.markers],
        id="opt-frontier",
        caption="Efficient frontier",
        window_text=window,
    )
    if not chart:
        # NEVER SILENT. The curve could not be drawn -- too few solved points
        # to make a line -- and a section that simply disappears leaves a
        # reader unable to tell whether they missed it, the product lacks it,
        # or this book has none.
        return d.section(
            d.callout(
                "This frontier could not be drawn: the portfolios on it "
                "span too little risk and return to make a readable chart.",
                kind="info",
                icon_name="info",
            ),
            heading="Efficient Frontier",
            meta="Not available for this analysis",
        )
    meta = f"{len(curve.drawn)} portfolios, lowest risk to highest return"
    note = (
        "Every portfolio on this curve satisfies the same constraints as the "
        "proposal, measured over the same window, against the same expected "
        "returns and the same covariance."
    )
    # No partial-curve note any more. `frontier.build` refuses a curve it
    # could not complete, so a curve that renders at all is every one of its
    # points -- there is no subset to disclose.
    return d.section(
        chart + f'<p class="hint">{esc(note)}</p>',
        heading="Efficient Frontier",
        meta=meta,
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

    from ramos.optimize.types import Allocation
    from ramos.optimize.types import OptimizationProposal as Proposal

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
    min_return: float | None = None,
    max_volatility: float | None = None,
    # RC16 Part 4. **This list went stale once already and the failure was
    # total**: `cvar_confidence` was never added when Part 3 shipped, so every
    # CVaR request over JSON was refused for want of a parameter the caller had
    # no way to send. Adding an objective here means adding its parameters too,
    # or the objective exists on one surface and not the other.
    cvar_confidence: float | None = None,
    max_cvar: float | None = None,
    max_tracking_error: float | None = None,
    omega_threshold: float | None = None,
) -> Any:
    """The same proposal the screen renders, as JSON.

    Internal, not the public API: this is the shape the Strategies screen needs
    and it changes when that screen does. `/api/v1` has no optimizer route,
    deliberately — a proposal is a thing to look at and decide about, not a thing
    to fetch in a loop.

    **It runs the same context-backed path the screen does**, and RC16 Part 2
    moved it. Left on the direct call it would have drifted the moment that pass
    widened the objective set: `propose` takes no `parameters`, so minimum
    volatility and maximum return could never have succeeded here for any input,
    and maximum Sharpe would have refused for want of an expected-return vector
    the screen estimates. Two surfaces, one portfolio, one objective, different
    answers — with the JSON one always being "no".

    Fractions here, not percents. This is a machine interface and every other
    rate it carries is decimal; the percent-to-fraction conversion belongs to the
    form, which is where somebody types a percent sign.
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
    supplied = {
        PARAM_MIN_RETURN: min_return,
        PARAM_MAX_VOLATILITY: max_volatility,
        PARAM_CVAR_CONFIDENCE: cvar_confidence,
        PARAM_MAX_CVAR: max_cvar,
        PARAM_MAX_TRACKING_ERROR: max_tracking_error,
        PARAM_OMEGA_THRESHOLD: omega_threshold,
    }
    parameters = {
        name: float(supplied[name])
        for name in REQUIRED_PARAMETERS.get(wanted, ())
        if supplied.get(name) is not None
    }
    try:
        with session() as conn:
            prepared = pipeline.prepare(
                conn,
                portfolio_id,
                OptimizationRequest(
                    objective=wanted,
                    portfolio_id=portfolio_id,
                    constraints=rules,
                    parameters=parameters,
                ),
            )
        # Outside the session, for the same reason as the screen above: this
        # path builds a twenty-one point frontier of its own, and a published
        # contract is the last place to hold a connection across arithmetic.
        # `with_frontier=False`: this contract returns the proposal and has
        # never carried a curve, so building one here is paid for and thrown
        # away on every call.
        return pipeline.complete(
            prepared, with_frontier=False
        ).proposal.as_dict()
    except pipeline.PortfolioNotFound as exc:
        raise HTTPException(404, "no such portfolio") from exc

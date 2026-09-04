"""The Projection screen: a modeled distribution, labelled as one throughout.

Everything on this screen is a simulation of assumptions somebody typed. Nothing
on it happened. §46 asks that a stochastic projection never be presented the way
historical analytics or a scenario replay is, and three things enforce that here:

* **The form comes first, and it is empty.** There is no projection until someone
  states a starting value, a goal, a horizon, an expected return and a volatility.
  Nothing is prefilled from the portfolio, the questionnaire or the price history
  — §41 and §42 forbid all three, and a greyed-out default would be read as a
  recommendation.
* **The fan is drawn as a band, not a line.** A median line with no spread reads
  as a forecast; the shaded band between the fifth and ninety-fifth percentiles
  reads as what it is. The median is drawn inside it, dashed.
* **Every figure is worded as a percentile.** "Median modeled outcome", never
  "you will have". The probability is stated as a share of simulated paths, with
  the path count beside it, so the number is visibly an output of a model rather
  than a property of the future.

The seed is on the page. A report may quote this, so the same inputs and the same
seed have to give the same answer, and the way to prove that is to show the seed.


Two naming decisions, recorded because they are the kind that get undone.

**Not "Predictions".** These outputs are percentiles of a simulated distribution.
A prediction is a claim about what will happen and this screen makes none; the
plural "Projections" is what the reader is looking at — a set of bands, not one
path.

**Not the Scenarios screen, and the two must not converge.** A scenario asks what
a stated event would do to this book: its figures are *observed* (a measured
historical window) or *assumed* (a shock somebody typed). A projection asks what
range of futures an explicit stochastic model produces: every figure is *modeled*
and none of it happened. Phase 6 enforces that separation structurally in its own
result types, and the two screens stay separate for the same reason.
"""

from __future__ import annotations

import logging
import math

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from ramos.api import design as d
from ramos.api.design import esc
from ramos.db import portfolios as portfolio_store
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.deliverables import format as fmt
from ramos.deliverables import projection as engine
from ramos.deliverables.types import GoalInputs, GoalProjection, GoalStatus

log = logging.getLogger(__name__)

router = APIRouter()

#: The rail row this screen marks. Phase 9 moved every model-scoped screen
#: under Models, so the row it lights is Models rather than a row of its own —
#: the screen's own position is carried by the workspace navigation and the
#: breadcrumb, which name the model as well as the section.
SECTION = "models"

#: The chart box, in user units. Matched to the other screens' chart proportions.
_W, _H = 720.0, 260.0


@router.get("/projection", response_class=HTMLResponse)
def projection_screen(
    portfolio: str = "",
    wealth: str = "",
    goal: str = "",
    years: str = "",
    ret: str = "",
    vol: str = "",
    contribution: str = "",
    growth: str = "",
    withdrawal: str = "",
    inflation: str = "",
    seed: str = "",
    label: str = "",
) -> str:
    try:
        with session() as conn:
            user_id = portfolio_store.current_user_id(conn)
            portfolios = portfolio_store.list_portfolios(conn)
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Projection", section_key=SECTION)

    raw = {
        "starting_wealth": wealth,
        "goal_amount": goal,
        "horizon_years": years,
        "expected_return": ret,
        "expected_volatility": vol,
        "annual_contribution": contribution,
        "contribution_growth": growth,
        "annual_withdrawal": withdrawal,
        "inflation": inflation,
    }
    supplied = any(v.strip() for v in raw.values())
    #: The five without which there is no model. Checked for *presence*, not just
    #: for being parseable: `_float("")` returns 0.0, so a URL that omitted the
    #: return and volatility fields produced a silent zero-growth, zero-risk
    #: projection that rendered as a complete answer. Review found it, and it is
    #: exactly the defaulting the screen promises does not happen.
    missing = [
        (ident, label)
        for key, ident, label in REQUIRED
        if not raw[key].strip()
    ]
    chosen_seed = _int(seed, engine.DEFAULT_SEED)

    body = d.page_head(
        "Projections",
        qualifier="modeled",
        sub=(
            "A simulated distribution of outcomes from assumptions you state. "
            "Nothing here is a measurement, a forecast, or advice — no path shown "
            "below has happened. This is not the Scenarios screen: a scenario asks "
            "what a stated event would have done to this book, and every figure "
            "there is measured or assumed. Here nothing has happened at all."
        ),
        strip=d.state_strip(
            [
                ("model", "log-normal"),
                ("paths", d.count(engine.DEFAULT_SIMULATIONS)),
                ("seed", str(chosen_seed)),
            ]
        ),
    )

    body += d.callout(
        "<b>Every input is yours.</b> Nothing on this screen is taken from the "
        "portfolio's history, the risk model or the questionnaire. A realized "
        "return is what happened and is not an expectation; the alignment score "
        "measures a six-month decline and is not a volatility. Neither is used "
        "here, and there are no defaults to accept by accident.",
        icon_name="info",
    )

    problems = {ident: label for ident, label in missing} if supplied else {}

    if problems:
        body += d.callout(
            "<b>Not projected.</b> Still needed: "
            + esc(", ".join(label for _, label in missing))
            + ". Nothing is assumed on your behalf — a blank expected return is "
            "not a zero one, and a projection built on one would look like an "
            "answer.",
            tone="warn",
            icon_name="alert",
            alert=True,
        )

    body += d.section(
        _form(portfolios, portfolio, raw, chosen_seed, label, problems),
        heading="Assumptions",
    )

    if problems:
        return d.page(body, title="Projections · Ramos", section=SECTION)

    if not supplied:
        body += d.empty(
            "No projection yet",
            "<p>Fill in a starting value, a goal, a horizon, an expected return "
            "and a volatility. Until then there is nothing to model — this system "
            "has never been told what the money is for, and will not guess.</p>",
        )
        return d.page(body, title="Projections · Ramos", section=SECTION)

    inputs = GoalInputs.from_dict(
        {
            **{k: _float(v) for k, v in raw.items()},
            "expected_return": _pct(ret),
            "expected_volatility": _pct(vol),
            "contribution_growth": _pct(growth),
            "inflation": _pct(inflation),
            "label": label,
            "portfolio_id": portfolio or None,
        }
    )
    try:
        result = engine.project(inputs, seed=chosen_seed)
    except Exception:  # noqa: BLE001 - the one screen that runs a model live
        # Every other engine call in this phase is wrapped: a snapshot section
        # becomes ERROR, a scenario becomes a failed run. This one ran a
        # simulation straight into a GET handler with nothing around it, so an
        # input that got past validation would have produced a bare 500 rather
        # than the refusal the rest of the screen is built around.
        log.exception("projection failed")
        body += d.callout(
            "<b>Not projected.</b> Something failed while running the model. "
            "That is a fault to be looked into, not a statement about these "
            "assumptions.",
            tone="crit",
            icon_name="alert",
            alert=True,
        )
        return d.page(body, title="Projections · Ramos", section=SECTION)

    if result.status is not GoalStatus.AVAILABLE:
        body += d.callout(
            "<b>Not projected.</b> "
            + esc("; ".join(result.problems) or "The assumptions are incomplete."),
            tone="warn",
            icon_name="alert",
            alert=True,
        )
        return d.page(body, title="Projections · Ramos", section=SECTION)

    body += d.section(_headline(result), heading="Modeled outcome")
    body += d.section(_chart(result), heading="Range of modeled outcomes")
    body += d.section(_detail(result), heading="Distribution")
    body += d.section(_limits(result), heading="What this model does not do")
    return d.page(body, title="Projections · Ramos", section=SECTION)


# ============================================================ pieces


#: `(query key, field id, human name)` for the five inputs without which there
#: is no model. One tuple so the banner, the field flags and the `required`
#: attribute cannot disagree about which fields those are.
REQUIRED = (
    ("starting_wealth", "gw", "starting value"),
    ("goal_amount", "gg", "goal"),
    ("horizon_years", "gy", "horizon"),
    ("expected_return", "gr", "expected return"),
    ("expected_volatility", "gv", "expected volatility"),
)


def _form(
    portfolios: list[dict],
    portfolio: str,
    raw: dict[str, str],
    seed: int,
    label: str,
    problems: dict[str, str] | None = None,
) -> str:
    options = '<option value="">not attached to a portfolio</option>' + "".join(
        f'<option value="{esc(str(p["id"]))}"'
        + (" selected" if str(p["id"]) == portfolio else "")
        + f">{esc(p['name'])}</option>"
        for p in portfolios
    )

    wrong = problems or {}

    def field(name: str, ident: str, text: str, value: str, hint: str,
              step: str = "any", required: bool = False) -> str:
        """One labelled control, carrying its own error when it has one.

        The banner above already names which fields are missing. Naming them
        there and nowhere else leaves a reader who tabs straight to the control
        with the label and a static hint and no indication that this is the field
        being complained about — the gap Phase 6 closed on the Scenarios screen
        and this one had not carried over. `aria-invalid` marks it, and
        `aria-describedby` picks up the message as well as the hint.
        """
        bad = ident in wrong
        flag = ' aria-invalid="true"' if bad else ""
        described = f"{ident}-h" + (f" {ident}-e" if bad else "")
        note = (
            f'<span class="field-error" id="{ident}-e">Needed: the '
            f"{esc(wrong[ident])}.</span>"
            if bad
            else ""
        )
        return (
            f'<div class="field"><label for="{ident}">{esc(text)}</label>'
            f'<input type="number" id="{ident}" name="{name}" step="{step}" '
            f'value="{esc(value)}"{" required" if required else ""}{flag} '
            f'aria-describedby="{described}">'
            f'<span class="hint" id="{ident}-h">{esc(hint)}</span>{note}</div>'
        )

    # Phase 9: inside a workspace the form posts back to the model's own route and
    # the portfolio is stated rather than chosen. Outside one, both are as they were.
    action = d.workspace_action("/projection", "/projection")
    portfolio_field = d.workspace_field() or (
        '<div class="field"><label for="gp">Portfolio</label>'
        f'<select id="gp" name="portfolio">{options}</select></div>'
    )

    return (
        f'<form class="goal-form" method="get" action="{action}">'
        + portfolio_field
        + f'<div class="field"><label for="gl">Label</label>'
        f'<input type="text" id="gl" name="label" maxlength="60" '
        f'value="{esc(label)}" placeholder="optional"></div>'
        + field("wealth", "gw", "Starting value", raw["starting_wealth"],
                "What is invested today.", required=True)
        + field("goal", "gg", "Goal", raw["goal_amount"],
                "In today's money. Inflation is applied to it, not to the wealth.",
                required=True)
        + field("years", "gy", "Horizon (years)", raw["horizon_years"],
                "How long until the money is needed.", required=True)
        + field("ret", "gr", "Expected return (% a year)", raw["expected_return"],
                "Your assumption. Not this portfolio's past return.", required=True)
        + field("vol", "gv", "Expected volatility (% a year)",
                raw["expected_volatility"],
                "Your assumption. Not the risk model's number.", required=True)
        + field("contribution", "gc", "Contribution (a year)",
                raw["annual_contribution"], "Paid in monthly, evenly.")
        + field("growth", "gcg", "Contribution growth (% a year)",
                raw["contribution_growth"], "Applied at each anniversary.")
        + field("withdrawal", "gwd", "Withdrawal (a year)",
                raw["annual_withdrawal"], "Taken monthly, evenly.")
        + field("inflation", "gi", "Inflation (% a year)", raw["inflation"],
                "Raises the goal, so it stays the same in today's money.")
        + field("seed", "gs", "Seed", str(seed),
                "The same seed and the same assumptions give the same answer.",
                step="1")
        + '<div class="field actions">'
        '<button class="btn primary" type="submit">Project</button></div>'
        "</form>"
    )


def _headline(result: GoalProjection) -> str:
    probability = result.probability_of_goal or 0.0
    tone = "pos" if probability >= 0.75 else "warn" if probability >= 0.5 else "neg"
    cells = [
        d.figure(
            "Paths reaching the goal",
            f'<span class="{"u-" + tone}">{fmt.pct(probability, 1)}</span>',
            lead=True,
            sub=f"{d.count(result.simulations)} modeled paths, seed {result.seed}",
        ),
        d.figure(
            "Median modeled outcome",
            fmt.money(result.median_ending_wealth),
            sub="Half the paths end above this and half below.",
        ),
        d.figure(
            "Goal at the horizon",
            fmt.money(result.real_goal_amount),
            sub=(
                f"{fmt.money(result.inputs.goal_amount)} in today's money"
                if result.inputs.inflation
                else "as stated"
            ),
        ),
    ]
    if result.shortfall_paths:
        cells.append(
            d.figure(
                "Median shortfall when missed",
                fmt.money(result.median_shortfall),
                sub=f"across {d.count(result.shortfall_paths)} paths that fall short",
            )
        )
    if result.depleted_paths:
        cells.append(
            d.figure(
                "Paths that run out",
                d.count(result.depleted_paths),
                tone="neg",
                sub="A median line cannot show this.",
            )
        )
    return d.figures(cells)


def _chart(result: GoalProjection) -> str:
    """A percentile band with a dashed median and the goal marked.

    A band rather than a line, deliberately. A single median curve drawn on a
    chart is read as a prediction however it is labelled; a shaded spread from the
    fifth to the ninety-fifth percentile is read as a range, which is what it is.
    """
    bands = result.bands
    if not bands:
        return ""

    highs = [b.p95 for b in bands]
    lows = [b.p5 for b in bands]
    top = max(highs + [result.real_goal_amount or 0.0, result.inputs.starting_wealth])
    bottom = min(lows + [0.0])
    span = top - bottom or 1.0
    years = bands[-1].year or 1.0

    def x(year: float) -> float:
        return (year / years) * _W

    def y(value: float) -> float:
        return _H - ((value - bottom) / span) * _H

    def path(values: list[float], reverse: bool = False) -> str:
        pairs = list(zip([b.year for b in bands], values))
        if reverse:
            pairs = list(reversed(pairs))
        return " ".join(f"{x(yr):.2f},{y(v):.2f}" for yr, v in pairs)

    outer = f"{path([b.p5 for b in bands])} {path([b.p95 for b in bands], True)}"
    inner = f"{path([b.p25 for b in bands])} {path([b.p75 for b in bands], True)}"
    median = " ".join(f"{x(b.year):.2f},{y(b.p50):.2f}" for b in bands)
    goal_y = y(result.real_goal_amount or 0.0)

    # A short name and a long description, rather than a sixty-word sentence as
    # the accessible *name* — which most screen readers read in full every time
    # the graphic is reached. The detail lives in `<desc>` and in the percentile
    # table below, which carries every number this chart draws.
    return (
        '<figure class="chart projection-chart">'
        f'<svg viewBox="0 0 {_W:.0f} {_H:.0f}" preserveAspectRatio="none" '
        'role="img" aria-label="Modeled wealth over time, as percentile bands" '
        'aria-describedby="proj-desc">'
        f'<desc id="proj-desc">Modeled wealth over {years:.0f} years. The outer '
        f"band spans the fifth to ninety-fifth percentile of "
        f"{result.simulations:,} simulated paths, the inner band the twenty-fifth "
        f"to seventy-fifth, and the dashed line the median, which ends at "
        f"{result.median_ending_wealth:,.0f} against a goal of "
        f"{result.real_goal_amount:,.0f}. Every figure this chart draws is in the "
        f"percentile table below.</desc>"
        f'<polygon class="band outer" points="{outer}"></polygon>'
        f'<polygon class="band inner" points="{inner}"></polygon>'
        f'<polyline class="median" points="{median}"></polyline>'
        f'<line class="goal" x1="0" y1="{goal_y:.2f}" x2="{_W:.0f}" '
        f'y2="{goal_y:.2f}"></line>'
        "</svg>"
        '<figcaption class="note">Outer band: 5th to 95th percentile. Inner band: '
        "25th to 75th. Dashed line: the median path. The horizontal rule is the "
        "goal at the horizon. Every one of these is a percentile of a simulation, "
        "not an observation.</figcaption>"
        "</figure>"
    )


def _detail(result: GoalProjection) -> str:
    order = ("p5", "p10", "p25", "p50", "p75", "p90", "p95")
    head = '<tr><th>Percentile</th><th class="num">Ending value</th></tr>'
    body = "".join(
        f'<tr><th>{esc(k[1:])}th</th><td class="num">'
        f'{esc(fmt.money(result.percentiles.get(k)))}</td></tr>'
        for k in order
        if k in result.percentiles
    )
    return d.table(
        head,
        body,
        caption="Percentiles of modeled ending wealth",
    )


def _limits(result: GoalProjection) -> str:
    items = "".join(f"<li>{esc(n)}</li>" for n in result.notes)
    rows = (
        ("Process", "Log-normal, independent steps, monthly"),
        ("Paths", d.count(result.simulations)),
        ("Seed", str(result.seed)),
        ("Model", result.model_version),
        ("Fingerprint", result.config_hash()),
    )
    return (
        f'<ul class="doc-list">{items}</ul>'
        + d.table(
            "",
            "".join(
                f'<tr><th>{esc(k)}</th><td class="mono">{esc(str(v))}</td></tr>'
                for k, v in rows
            ),
            kv=True,
            caption="How this projection was produced",
        )
    )


# ============================================================ helpers


def _float(value: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0


def _pct(value: str) -> float:
    """A percentage typed on the form, as the fraction the model consumes.

    The form asks for 7 and the model wants 0.07. Converted once, here, beside
    the label that says "% a year", so a projection cannot mean something a
    hundred times different from what its author read.
    """
    return _float(value) / 100.0


def _int(value: str, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback

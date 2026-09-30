"""The Alignment screen: the investor, the portfolio, and the gap.

Presentation only. Every number arrives from `pipeline.alignment.alignment_payload`,
which is the same payload `/api/alignment` serves, so the screen and the API cannot
disagree.

**Three things, kept apart.** §32 asks that the investor, the portfolio and the gap
remain distinct, and the layout enforces it: three score cards side by side, then the
gap with its own panel, then the drivers of each side in separate sections. A single
combined gauge would collapse exactly the distinction the phase exists to draw — and
would let a reader believe the two scores are one measurement.

**Colour is never the only channel.** Every score prints its number, its band as a
word, and what it means in percentage points of six-month decline. The gap track is an
accelerant for finding the distance quickly; the distance is also stated in text
immediately beneath it.

**Nothing here recommends a trade.** The screen says what the mismatch is and which
dimensions drive it. It does not say what to buy, what to sell, or what the weights
should be, because the model has no view on the investor's alternatives and an
instruction it emitted would be confidently uninformed.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ramos import provenance
from ramos.api import design as d
from ramos.deliverables import format as fmt
from ramos.api import workspace
from ramos.api.design import esc

log = logging.getLogger(__name__)

router = APIRouter(tags=["screens"])

#: The rail row this screen marks. Phase 9 moved every model-scoped screen
#: under Models, so the row it lights is Models rather than a row of its own —
#: the screen's own position is carried by the workspace navigation and the
#: breadcrumb, which name the model as well as the section.
SECTION = "models"

#: Machine statuses as sentences. A screen that prints `insufficient_information`
#: has leaked storage detail into prose.
_STATUS_LABEL = {
    "complete": "complete",
    "inconsistent": "answers disagree",
    "incomplete": "not finished",
    "insufficient_information": "not answered",
    "invalid_response": "could not be read",
    "superseded_questionnaire": "answered under an earlier questionnaire",
    "scoring_error": "could not be scored",
    "available": "available",
    "risk_unavailable": "no risk model",
    "volatility_unavailable": "no modeled volatility",
    "incomplete_questionnaire": "questionnaire not finished",
    "alignment_unavailable": "nothing to compare",
    "unavailable": "not available",
    "not_applicable": "not applicable",
}

#: Confidence as a chip. A closed set, coerced before it reaches a class name —
#: the pattern `design.conf_cell` uses, and the one `frontend-map.md` §7a calls for.
_CONFIDENCE_TONE = {
    "high": ("pos", "high confidence"),
    "usable_with_caveats": ("warn", "usable with caveats"),
    "provisional": ("warn", "provisional"),
    "unavailable": ("quiet", "not available"),
}


def _conn():
    from ramos.db.engine import session

    return session()


def _label(status: str | None) -> str:
    return _STATUS_LABEL.get(status or "", "not available")


def _confidence_chip(confidence: str | None) -> str:
    tone, text = _CONFIDENCE_TONE.get(confidence or "", ("quiet", "not available"))
    return f'<span class="chip {tone}">{esc(text)}</span>'


# ============================================================ the three scores


def _scorecard(
    kind: str,
    score: int | None,
    band_label: str | None,
    description: str,
    status: str | None,
    subs: list[tuple[str, str]],
) -> str:
    """One score, its band, what it means, and the figures behind it."""
    if score is None:
        value = f'<span class="sc-v">{d.DASH}</span>'
        band = f'<span class="chip quiet">{esc(_label(status))}</span>'
    else:
        value = f'<span class="sc-v">{score}</span>'
        band = f'<span class="sc-band">{esc(band_label or "")}</span>'

    sub = (
        '<div class="sc-sub">'
        + "".join(f"<span>{esc(k)} {esc(v)}</span>" for k, v in subs)
        + "</div>"
        if subs
        else ""
    )
    return d.panel(
        f'<span class="sc-k">{esc(kind)}</span>{value}{band}'
        + (f'<span class="sc-note">{esc(description)}</span>' if description else "")
        + sub,
        flush=True,
    ).replace('class="panel"', 'class="panel scorecard"', 1)


def _basis(payload: dict[str, Any]) -> Any:
    """The window the portfolio half of this assessment was measured over."""
    return provenance.from_payload(payload.get("time_basis"))


def _scores(payload: dict[str, Any]) -> str:
    tolerance = payload.get("tolerance") or {}
    portfolio = payload.get("portfolio_score") or {}

    investor_subs: list[tuple[str, str]] = []
    if tolerance.get("willingness") is not None:
        investor_subs.append(("willingness", str(tolerance["willingness"])))
    if tolerance.get("capacity") is not None:
        investor_subs.append(("capacity", str(tolerance["capacity"])))

    portfolio_subs: list[tuple[str, str]] = []
    if portfolio.get("base_score") is not None:
        portfolio_subs.append(("range", str(portfolio["base_score"])))
        portfolio_subs.append(
            ("adjustments", f"{portfolio.get('adjustment_points', 0):+.1f}")
        )

    gap = payload.get("gap")
    gap_subs: list[tuple[str, str]] = []
    if payload.get("gap_in_decline") is not None:
        gap_subs.append(
            ("in decline", f"{payload['gap_in_decline'] * 100:+.0f} points")
        )

    if gap is None:
        gap_value = f'<span class="sc-v">{d.DASH}</span>'
        gap_band = f'<span class="chip quiet">{esc(_label(payload.get("status")))}</span>'
        gap_note = ""
    else:
        gap_value = f'<span class="sc-v">{gap:+d}</span>'
        gap_band = f'<span class="sc-band">{esc(payload.get("band_label") or "")}</span>'
        direction = payload.get("direction")
        gap_note = (
            "The portfolio carries more risk than this investor said they could hold."
            if direction == "above"
            else "The portfolio carries less risk than this investor said they could hold."
            if direction == "below"
            else "The portfolio's risk is close to what this investor said they could hold."
        )

    gap_card = d.panel(
        '<span class="sc-k">the gap</span>'
        + gap_value
        + gap_band
        + (f'<span class="sc-note">{esc(gap_note)}</span>' if gap_note else "")
        + (
            '<div class="sc-sub">'
            + "".join(f"<span>{esc(k)} {esc(v)}</span>" for k, v in gap_subs)
            + "</div>"
            if gap_subs
            else ""
        ),
        flush=True,
    ).replace('class="panel"', 'class="panel scorecard"', 1)

    return (
        '<div class="grid-3">'
        + _scorecard(
            "investor tolerance",
            tolerance.get("score"),
            tolerance.get("band_label"),
            tolerance.get("description") or "",
            tolerance.get("status"),
            investor_subs,
        )
        + _scorecard(
            "portfolio risk",
            portfolio.get("score"),
            portfolio.get("band_label"),
            portfolio.get("description") or "",
            portfolio.get("status"),
            portfolio_subs,
        )
        + gap_card
        + "</div>"
    )


def _gapbar(payload: dict[str, Any]) -> str:
    """Both scores on one 1–99 track, with the distance between them shaded.

    The numbers are printed in the legend beneath, so this adds speed rather than
    meaning — a reader who cannot resolve the two marker colours loses nothing.

    **The shading does not depend on the direction of the gap**, and used to. A
    portfolio below tolerance was shaded with the positive token and one above it
    with the negative one, which told the reader a verdict the findings beneath
    explicitly refuse to give. Colour is dropped from that job rather than reversed:
    which score a mark belongs to is a fact, whether the distance is good is not.
    """
    tolerance = (payload.get("tolerance") or {}).get("score")
    portfolio = (payload.get("portfolio_score") or {}).get("score")
    if tolerance is None or portfolio is None:
        return ""

    def position(score: int) -> float:
        return max(0.0, min(100.0, (score - 1) / 98.0 * 100.0))

    low, high = sorted((position(tolerance), position(portfolio)))

    return (
        '<div class="gapbar"><div class="gapbar-track">'
        '<span class="gapbar-span" '
        f'style="left:{low:.2f}%;width:{max(0.0, high - low):.2f}%"></span>'
        f'<span class="gapbar-mark tolerance" style="left:{position(tolerance):.2f}%"></span>'
        f'<span class="gapbar-mark portfolio" style="left:{position(portfolio):.2f}%"></span>'
        "</div>"
        '<div class="gapbar-legend">'
        f'<span><span class="swatch-line tolerance"></span>'
        f"investor tolerance {tolerance}</span>"
        f'<span><span class="swatch-line portfolio"></span>'
        f"portfolio risk {portfolio}</span>"
        f"<span>1 is the least risk this scale describes, 99 the most</span>"
        "</div></div>"
    )


def _assessment(payload: dict[str, Any]) -> str:
    """The headline, the gap track, and the findings behind them."""
    status = payload.get("status")
    if status != "available":
        return d.section(
            d.callout(
                f"<b>{esc(payload.get('headline') or 'No alignment yet.')}</b> "
                + esc(
                    " ".join(
                        f["detail"] for f in payload.get("findings", []) if f.get("detail")
                    )
                ),
                tone="warn",
                icon_name="alert",
            ),
            heading="Alignment",
            meta=f'<span class="chip quiet">{esc(_label(status))}</span>',
        )

    findings = payload.get("findings") or []
    groups = [
        ("gap", "The gap"),
        ("investor", "On the investor's side"),
        ("portfolio", "On the portfolio's side"),
        ("quality", "Worth knowing"),
    ]
    body = ""
    for dimension, heading in groups:
        rows = [f for f in findings if f.get("dimension") == dimension]
        if not rows:
            continue
        items = "".join(
            "<li>"
            f"<b>{esc(f['text'])}</b>"
            + (f'<span class="metric-why">{esc(f["detail"])}</span>' if f.get("detail") else "")
            + "</li>"
            for f in rows
        )
        body += f'<h4 class="u-label">{esc(heading)}</h4><ul class="findings">{items}</ul>'

    caveats = "".join(
        d.callout(esc(c), tone="warn", icon_name="alert")
        for c in payload.get("caveats", [])
    )

    return d.section(
        f"<p class=\"lede\">{esc(payload.get('headline') or '')}</p>"
        + _gapbar(payload)
        + body
        + caveats,
        heading="Alignment",
        meta=_confidence_chip(payload.get("confidence")),
        note=(
            "Every sentence above is generated from a computed figure. Nothing here "
            "recommends a trade, a target weight or a security — this screen states "
            "what the difference is and what drives it, and what to do about it is a "
            "decision rather than a calculation."
        ),
    )


# ============================================================ the investor side


def _investor_detail(payload: dict[str, Any]) -> str:
    tolerance = payload.get("tolerance") or {}
    ceilings = tolerance.get("ceilings") or []
    if not ceilings:
        return ""

    rows = "".join(
        "<tr>"
        f'<td class="wrap">{esc(c["question_text"])}'
        + ('<span class="chip info">sets the limit</span>' if c.get("binding") else "")
        + "</td>"
        f'<td>{esc(d.humanize(c["dimension"]))}</td>'
        f'<td class="wrap">{esc(c["option_text"])}</td>'
        f'<td class="num">{d.pct(c["downside"], 0)}</td>'
        f'<td class="num">{c["ceiling"]}</td>'
        "</tr>"
        for c in ceilings
    )

    binding = tolerance.get("binding_question")
    lead = ""
    if tolerance.get("capacity_limited"):
        lead = (
            "<p>This investor's limit comes from their circumstances rather than "
            "their appetite for risk: they are willing to accept more than their "
            "situation can absorb, and the lower of the two sets the tolerance.</p>"
        )
    elif tolerance.get("willingness_limited"):
        lead = (
            "<p>This investor could afford more risk than they said they want to "
            "take. The lower of the two sets the tolerance.</p>"
        )

    return d.section(
        lead
        + d.table(
            '<tr><th class="wrap">Question</th><th>Dimension</th>'
            '<th class="wrap">Answer</th>'
            '<th class="num">Implied decline</th>'
            '<th class="num" data-sort="num">Limit</th></tr>',
            rows,
            sortable=True,
        ),
        heading="Why the investor scored what they did",
        meta=f"{len(ceilings)} answers"
        + (f" · limit set by {esc(d.humanize(binding))}" if binding else ""),
        note=(
            "Every answer states a limit on the same 1–99 scale the portfolio is "
            "scored on, and the tolerance is the lowest of them — limits bind rather "
            "than average, so a long horizon does not offset money that may be needed "
            "next year. There are no weights in this model and therefore none hidden."
        ),
    )


# ============================================================ the portfolio side


def _portfolio_detail(payload: dict[str, Any]) -> str:
    score = payload.get("portfolio_score") or {}
    components = score.get("components") or []
    if not components:
        return ""

    def row(component: dict[str, Any], excluded: bool = False) -> str:
        raw = component.get("raw")
        normalized = component.get("normalized")
        # A backslash inside an f-string expression is PEP 701 syntax — Python 3.12,
        # and a SyntaxError on the 3.11 floor this project declares. Extracted.
        excluded_class = ' class="excluded-row"' if excluded else ""
        return (
            f"<tr{excluded_class}>"
            f'<td>{esc(component["label"])}</td>'
            f'<td>{esc(d.humanize(component["kind"]))}</td>'
            f'<td class="num">{d.ratio(raw, 4) if raw is not None else d.DASH}</td>'
            f'<td class="num">{d.ratio(normalized, 3) if normalized is not None else d.DASH}</td>'
            f'<td class="num">'
            + (
                f'{component["points"]:+.1f}'
                if component.get("included")
                else f'<span class="chip quiet">{esc(_label(component.get("found_status")))}</span>'
            )
            + "</td>"
            "</tr>"
        )

    head = (
        '<tr><th>Component</th><th>Part</th>'
        '<th class="num">Input</th><th class="num">Normalized</th>'
        '<th class="num">Points</th></tr>'
    )
    body = "".join(row(c) for c in components)

    explanations = "".join(
        f'<li><b>{esc(c["label"])}</b>'
        f'<span class="metric-why">{esc(c.get("explanation") or c.get("reason") or "")}</span></li>'
        for c in components
        if c.get("explanation") or c.get("reason")
    )

    ranges = _ranges(score)

    return d.section(
        ranges
        + d.table(head, body, sortable=False)
        + (f'<ul class="findings">{explanations}</ul>' if explanations else ""),
        heading="Why the portfolio scored what it did",
        meta=f"base {score.get('base_score')} · adjustments "
        f"{score.get('adjustment_points', 0):+.1f}",
        note=esc(score.get("note") or ""),
    )


def _ranges(score: dict[str, Any]) -> str:
    """The two probable ranges side by side, and the divergence between them."""
    historical = score.get("historical") or {}
    implied = score.get("implied") or {}

    stats = (
        '<div class="stat"><span class="stat-k">from its own history</span>'
        f'<span class="stat-v">{d.pct(historical.get("downside"))}</span></div>'
    )
    if implied.get("available"):
        stats += (
            '<div class="stat"><span class="stat-k">from options pricing</span>'
            f'<span class="stat-v">{d.pct(implied.get("downside"))}</span></div>'
        )
        divergence = score.get("divergence")
        if divergence is not None:
            stats += (
                '<div class="stat"><span class="stat-k">difference</span>'
                f'<span class="stat-v">{divergence * 100:+.1f} points</span></div>'
            )
        stats += (
            '<div class="stat"><span class="stat-k">options coverage</span>'
            f'<span class="stat-v">{d.pct(implied.get("coverage"), 0)}</span></div>'
        )

    note = esc(historical.get("note") or "")
    if implied.get("available"):
        note += " " + esc(implied.get("note") or "")
    else:
        note += " " + esc(implied.get("note") or "")

    return (
        '<div class="panel"><div class="panel-body">'
        f'<div class="stat-row">{stats}</div>'
        f'<p class="figure-note">{note} The score follows the historical figure; '
        "the difference between the two is a forward-looking signal history cannot "
        "contain, which is why both are shown rather than one.</p>"
        "</div></div>"
    )


def _excluded(payload: dict[str, Any]) -> str:
    """What was considered and set aside. Never left to be inferred from absence."""
    score = payload.get("portfolio_score") or {}
    excluded = score.get("excluded") or []
    if not excluded:
        return ""

    rows = "".join(
        '<tr class="excluded-row">'
        f'<td>{esc(c["label"])}</td>'
        f'<td class="num">{d.ratio(c["raw"], 4) if c.get("raw") is not None else d.DASH}</td>'
        f'<td class="wrap">{esc(c["reason"])}</td>'
        "</tr>"
        for c in excluded
    )
    return d.section(
        d.table(
            '<tr><th>Measure</th><th class="num">Value</th>'
            '<th class="wrap">Why it is not in the score</th></tr>',
            rows,
        ),
        heading="Measures deliberately left out of the score",
        meta=f"{len(excluded)} considered",
        note=(
            "These are real figures about this portfolio, shown elsewhere and used "
            "here as context rather than as score inputs. Most of them measure the "
            "same thing something already in the score measures, and counting a risk "
            "twice makes it look larger than it is."
        ),
    )


# ============================================================ the questionnaire


def _questionnaire(payload: dict[str, Any], portfolio_id: str) -> str:
    """The form. Real radios in a real POST form, no option pre-selected."""
    definition = payload.get("questionnaire") or {}
    questions = definition.get("questions") or []
    if not questions:
        return ""

    answers = {
        c["question_id"]: c["option_id"]
        for c in ((payload.get("tolerance") or {}).get("ceilings") or [])
    }

    fields = ""
    for question in questions:
        chosen = answers.get(question["id"])
        options = "".join(
            '<label class="qopt">'
            f'<input type="radio" name="{esc(question["id"])}" '
            f'value="{esc(option["id"])}"'
            # Checked only when this is what the investor actually chose. There is
            # no default: an unanswered question must stay unanswered rather than
            # silently acquiring the first or the middle option.
            + (" checked" if chosen == option["id"] else "")
            + ">"
            f'<span class="qopt-t">{esc(option["text"])}</span>'
            f'<span class="qopt-v">limit {option["ceiling"]}</span>'
            "</label>"
            for option in question["options"]
        )
        fields += (
            f'<fieldset class="qset" data-answered="{"yes" if chosen else "no"}">'
            f'<legend>{esc(question["text"])}</legend>'
            f'<span class="qwhy">{esc(question["why"])}</span>'
            f'<div class="qopts">{options}</div>'
            "</fieldset>"
        )

    unanswered = (payload.get("tolerance") or {}).get("unanswered") or []
    progress = (
        d.callout(
            f"<b>{d.count(len(unanswered))} of "
            f"{d.count(len(questions))} questions still to answer.</b> "
            "A score from a partial set is provisional: every unanswered question is "
            "a limit not yet applied, so it can only come down as the rest are "
            "completed.",
            tone="warn",
            icon_name="alert",
        )
        if unanswered
        else ""
    )

    return d.section(
        progress
        + '<form method="post" action="/alignment">'
        + f'<input type="hidden" name="portfolio" value="{esc(portfolio_id)}">'
        + fields
        + '<div style="margin-top:var(--s-5)">'
        '<button class="btn primary" type="submit">Save answers and score</button>'
        "</div></form>",
        heading="The questionnaire",
        meta=f"version {esc(definition.get('version') or '')}",
        note=(
            "Nothing is pre-selected and an unanswered question stays unanswered — "
            "it never becomes a cautious answer nobody gave. Each option shows the "
            "limit it sets on the same 1–99 scale the portfolio is scored on, so the "
            "instrument can be read rather than trusted. Answers are stored with the "
            "questionnaire version they were given under, so rewording a question "
            "later cannot change what a past answer meant."
        ),
    )


# ============================================================ context, methodology


def _bases(payload: dict[str, Any]) -> str:
    """The two scores on this screen do NOT share a time basis, and must say so.

    This is the distinction the whole provenance contract exists for, and this
    screen is where getting it wrong would be most misleading. The portfolio's
    risk score is a reading of modelled volatility over a window of sessions.
    The investor's tolerance is not measured over anything at all -- it is what
    a person said on the day they answered, and giving it a date range would
    assert it had been observed over one.

    So one is a WINDOW and the other is POINT_IN_TIME, and the paragraph names
    both. Neither is stated where the engine cannot support it: with no risk
    block the portfolio sentence is omitted rather than guessed, and with no
    saved response the investor sentence is too.
    """
    lines: list[str] = []
    basis = _basis(payload)
    if basis is not None:
        lines.append(
            "The portfolio's risk score is a reading of modelled volatility over "
            f"{d.provenance(basis, chip=False)}."
        )
        note = d.provenance_note(basis)
        if note:
            lines.append(esc(note))
    saved = (payload.get("investor") or {}).get("response_saved_at")
    if saved:
        # `long_day` rather than the full phrase: `window_phrase` returns
        # "As of 14 Aug 2026" with a capital, and lowercasing it to fit
        # mid-sentence turned the month into "aug".
        stated = fmt.long_day(str(saved)[:10])
        if stated and stated != fmt.DASH:
            lines.append(
                "The investor's tolerance is not a measurement over a period. It "
                f"is what they answered, and it is current as of {esc(stated)}."
            )
    if not lines:
        return ""
    return d.callout(
        "".join(f"<p>{line}</p>" for line in lines), icon_name="info"
    )


def _context(payload: dict[str, Any]) -> str:
    tolerance = payload.get("tolerance") or {}
    score = payload.get("portfolio_score") or {}
    investor = payload.get("investor") or {}
    pairs = [
        ("portfolio", str(payload.get("portfolio", {}).get("name") or "")),
        ("version", d.count(payload.get("portfolio", {}).get("version_no"))),
        # `is None`, not `or` - a score of 0 is impossible today because the scale
        # starts at 1, but the truthiness shortcut encodes that accident rather than
        # the intent, and would render a real 0 as "no score" if the scale ever moved.
        (
            "tolerance",
            str(tolerance["score"]) if tolerance.get("score") is not None else d.DASH,
        ),
        (
            "portfolio risk",
            str(score["score"]) if score.get("score") is not None else d.DASH,
        ),
        (
            "gap",
            f"{payload['gap']:+d}" if payload.get("gap") is not None else d.DASH,
        ),
        ("answers saved", (investor.get("response_saved_at") or d.DASH)[:10]),
        ("compute", f"{payload.get('compute_ms', 0)} ms"),
    ]
    return d.state_strip(pairs)


def _methodology(payload: dict[str, Any]) -> str:
    versions = payload.get("versions") or {}
    rows = "".join(
        f"<tr><th>{esc(d.humanize(key))}</th>"
        f'<td class="mono">{esc(value)}</td></tr>'
        for key, value in sorted(versions.items())
    )
    return d.section(
        "<details class='disclosure'><summary>How these scores were produced</summary>"
        "<div class='disclosure-body'>"
        "<p>Both scores are readings of one quantity: the fall a portfolio could see "
        "over six months in the worse one-in-twenty case. The portfolio's is computed "
        "from its modeled volatility; the investor's comes from the decline they said "
        "they could live with. That is why the two can be subtracted — they are the "
        "same measurement taken from two directions, not two scales that happen to "
        "share a range.</p>"
        "<p>The scale is a stated transformation with published anchor points. It is "
        "<b>not</b> calibrated against a population of investors, carries no claim of "
        "statistical significance, and is not a regulatory suitability determination. "
        "It is computed in-house with its parameters on display, which is the same "
        "standard every other figure in this application is held to.</p>"
        + d.table("", rows, kv=True)
        + "</div></details>",
        heading="Methodology",
        meta=f'<span class="mono">{esc(payload.get("config_hash") or "")}</span>',
    )


# ============================================================ the page


def _selector(portfolios: list[dict[str, Any]], current: str) -> str:
    # Phase 9: inside a model workspace the model is already named, in the rail
    # and in the breadcrumb. A second selector here is how two parts of one page
    # come to disagree about which model is on screen. On the legacy route, where
    # nothing has been chosen, it still renders.
    if workspace.active() is not None:
        return ""
    if len(portfolios) < 2:
        return ""
    buttons = "".join(
        f'<a class="btn sm{" primary" if str(p["id"]) == current else ""}" '
        f'href="/alignment?portfolio={esc(str(p["id"]))}">{esc(p["name"])}</a> '
        for p in portfolios
    )
    return d.section(buttons, heading="Portfolio")


def _nothing_saved() -> str:
    return d.page(
        d.page_head(
            "Alignment",
            sub="Whether a portfolio fits the person holding it.",
        )
        + d.empty(
            "No portfolio to measure against",
            "<p>Alignment compares an investor's tolerance with a portfolio's risk. "
            "Build a portfolio and the comparison appears here.</p>",
            actions='<a class="btn primary" href="/models/new">Build a model</a>',
        ),
        title="Alignment",
        section=SECTION,
    )


def _is_database_failure(exc: Exception) -> bool:
    """Narrow on purpose. A typo'd column is a bug, not an outage."""
    from ramos.db.engine import DatabaseNotConfigured

    if isinstance(exc, DatabaseNotConfigured):
        return True
    try:
        import psycopg
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))


@router.get("/alignment", response_class=HTMLResponse)
def alignment_screen(portfolio: str | None = Query(default=None)) -> HTMLResponse:
    from ramos.db import portfolios as portfolio_store
    from ramos.pipeline.alignment import alignment_payload, build_alignment
    from ramos.pipeline.risk import PortfolioNotFound

    try:
        with _conn() as conn:
            user_id = portfolio_store.current_user_id(conn)
            saved = portfolio_store.list_portfolios(conn)
            if not saved:
                return HTMLResponse(_nothing_saved())

            chosen = portfolio or str(saved[0]["id"])
            if not any(str(p["id"]) == chosen for p in saved):
                chosen = str(saved[0]["id"])

            try:
                bundle = build_alignment(conn, chosen, subject_id=user_id)
            except PortfolioNotFound:
                return HTMLResponse(_nothing_saved())

            payload = alignment_payload(bundle)
            return HTMLResponse(_render(payload, chosen, _selector(saved, chosen)))
    except Exception as exc:  # noqa: BLE001
        if _is_database_failure(exc):
            return HTMLResponse(
                d.database_down(str(exc), title="Alignment", section_key=SECTION)
            )
        log.exception("alignment screen failed")
        raise


@router.post("/alignment")
async def save_alignment(request: Request) -> RedirectResponse:
    """Store the submitted answers and come back to the screen.

    Redirect after post, the pattern every other write in this app uses: a reload
    must not resubmit, and the screen that follows should be the canonical GET.
    """
    from ramos.alignment.questionnaire import REQUIRED_IDS
    from ramos.db import portfolios as portfolio_store
    from ramos.pipeline.alignment import EmptyQuestionnaire, save_questionnaire

    form = await request.form()
    portfolio = str(form.get("portfolio") or "")

    # Only the questions this version defines, and only non-empty string values. An
    # unexpected field is ignored rather than stored; an unanswered one is simply
    # absent, which is what keeps "not answered" different from "answered cautiously".
    #
    # `is not None` and an explicit emptiness test rather than a truthiness check: no
    # option ID is the empty string today, so `if form.get(...)` happens to be
    # correct, but it is correct by coincidence and this is the one place in the
    # answer path that departed from the convention the rest of it keeps.
    answers = {}
    for question_id in REQUIRED_IDS:
        raw = form.get(question_id)
        if raw is None:
            continue
        value = str(raw)
        if value != "":
            answers[question_id] = value

    with _conn() as conn:
        user_id = portfolio_store.current_user_id(conn)
        try:
            save_questionnaire(conn, answers, subject_id=user_id)
        except EmptyQuestionnaire:
            # Storage is append-only and every read takes the latest row, so an empty
            # submission would not be a no-op - it would quietly become the
            # authoritative answers and take a finished profile back to "not
            # answered". Nothing is written and the screen is returned unchanged,
            # which is what a form submitted with nothing selected should do.
            log.info("empty questionnaire submission ignored for %s", user_id)

    target = workspace.after_post(portfolio, "/alignment", "/alignment")
    return RedirectResponse(target, status_code=303)


def _render(payload: dict[str, Any], portfolio_id: str, selector: str) -> str:
    body = (
        d.page_head(
            "Alignment",
            sub=f"{esc(payload['portfolio']['name'])} against this investor's "
            "stated tolerance",
            strip=_context(payload),
        )
        + _scores(payload)
        + _bases(payload)
        + _assessment(payload)
        + _investor_detail(payload)
        + _portfolio_detail(payload)
        + _excluded(payload)
        + _questionnaire(payload, portfolio_id)
        + selector
        + _methodology(payload)
    )
    return d.page(body, title="Alignment", section=SECTION)

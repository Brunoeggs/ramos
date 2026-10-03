"""The Scenarios screen: what happened, what if, and what if the model changes.

Presentation only. Every number arrives from `pipeline.scenarios`, which is the
same payload the JSON routes serve.

**Observed and modeled are separated by the layout, not by a tooltip.** The three
scenario kinds are three tabs, each result carries a badge naming its evidence in
words, and the badge sits in the result area rather than beside a control. §55 is
explicit that this must not depend on hovering, and the reason is plain: a reader
who takes a modeled shock for a measured one has been told something false by the
interface, and no tooltip they did not open can have corrected it.

**A replay draws a path; a shock does not.** An instantaneous shock has no history
between today and itself, and a line drawn across that gap would be a picture of an
interpolation nobody computed. The shock result gets a table of moves instead,
because that is what it actually knows.

**Direct and propagated moves never share styling.** A user's assumption and the
model's inference from it are different kinds of claim, and the security table
marks each row with which it is.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from ramos.api import charts
from ramos import provenance
from urllib.parse import urlencode
from ramos.api import design as d
from ramos.deliverables import format as fmt
from ramos.scenarios import modeled
from ramos.api import workspace
from ramos.api.design import esc

log = logging.getLogger(__name__)

router = APIRouter(tags=["screens"])

#: The rail row this screen marks. Phase 9 moved every model-scoped screen
#: under Models, so the row it lights is Models rather than a row of its own —
#: the screen's own position is carried by the workspace navigation and the
#: breadcrumb, which name the model as well as the section.
SECTION = "models"

#: Machine statuses as sentences. A screen printing `insufficient_coverage` has
#: leaked storage detail into prose.
_STATUS_LABEL = {
    "available": "complete",
    "partial_coverage": "partial coverage",
    "insufficient_coverage": "not enough coverage",
    "insufficient_history": "no history",
    "ill_conditioned": "cannot be solved",
    "invalid_matrix": "not a valid matrix",
    "invalid_scenario": "scenario not valid",
    "missing_security": "security not held",
    "unsupported": "not supported",
    "engine_error": "could not be computed",
}

#: The evidence badge. Words first, colour second — and the words are the whole
#: point of the badge, so they are never abbreviated to fit.
_EVIDENCE = {
    "observed": ("pos", "Observed historical replay"),
    "assumed": ("info", "Assumed scenario"),
    "modeled": ("warn", "Modeled scenario"),
}

_MOVE_SOURCE = {
    "direct": ("info", "direct"),
    "propagated": ("warn", "propagated"),
    "unchanged": ("quiet", "unchanged"),
    "unavailable": ("quiet", "not available"),
}

_TABS = (
    ("historical", "Historical"),
    ("shock", "Custom shock"),
    ("stress", "Stress"),
)


def _conn():
    from ramos.db.engine import session

    return session()


def _label(status: str | None) -> str:
    return _STATUS_LABEL.get(status or "", "not available")


def _evidence_badge(evidence: str | None) -> str:
    """The single most important label on this screen, stated in words."""
    tone, text = _EVIDENCE.get(evidence or "", ("quiet", "Not available"))
    return f'<span class="evidence {tone}">{esc(text)}</span>'


# ==================================================================== controls


def _current_attr(on: bool) -> str:
    """`aria-current="page"`, or nothing.

    Extracted from the f-string it used to sit inside: a backslash in an f-string
    expression is PEP 701 syntax, meaning Python 3.12, and a SyntaxError on the
    3.11 floor this project declares in pyproject.toml.
    """
    return ' aria-current="page"' if on else ""


def _tabs(current: str, portfolio_id: str) -> str:
    """Plain links, so the tabs work with scripting off and are bookmarkable."""
    items = "".join(
        f'<a class="seg-item{" on" if key == current else ""}" '
        f'href="{d.workspace_action("/scenarios", "/scenarios")}'
        f'?portfolio={esc(portfolio_id)}&amp;mode={key}"'
        f"{_current_attr(key == current)}>{esc(label)}</a>"
        for key, label in _TABS
    )
    return f'<nav class="segmented" aria-label="Scenario kind">{items}</nav>'


def _selector(portfolios: list[dict[str, Any]], current: str, mode: str) -> str:
    # Phase 9: suppressed inside a model workspace — the rail and the breadcrumb
    # already name the model, and a second selector lets one page disagree with
    # itself about which model its figures belong to.
    if workspace.active() is not None:
        return ""
    if len(portfolios) < 2:
        return ""
    # `aria-current` as well as the filled style: which portfolio is selected was
    # carried by colour alone, so a reader who cannot see the fill had no way to
    # tell which of these links they were already on.
    return "".join(
        f'<a class="btn sm{" primary" if str(p["id"]) == current else ""}" '
        f'href="/scenarios?portfolio={esc(str(p["id"]))}&amp;mode={esc(mode)}"'
        + (' aria-current="page"' if str(p["id"]) == current else "")
        + f">{esc(p['name'])}</a>"
        for p in portfolios
    )


# ===================================================================== the path


def _path_chart(payload: dict[str, Any]) -> str:
    """The replayed wealth path.

    The SVG idiom `api/analytics.py` and `api/comparison.py` already use — a
    polyline over a 100x40 viewBox, no library, computed points rather than a
    smoothed impression of them. A third near-identical copy rather than a shared
    primitive, matching what those two screens do today; factoring all three into
    `design.py` would touch two working screens for no behaviour change.
    """
    path = payload.get("path") or []
    days = payload.get("path_days") or []
    if len(path) < 2:
        return ""

    low, high = min(path), max(path)
    span = (high - low) or 1.0
    n = len(path) - 1

    def y(v: float) -> float:
        return 38 - (v - low) / span * 34

    line = " ".join(f"{i / n * 100:.3f},{y(v):.3f}" for i, v in enumerate(path))
    area = f"0,40 {line} 100,40"
    base = (
        f'<line class="base" x1="0" y1="{y(1.0):.3f}" x2="100" y2="{y(1.0):.3f}"/>'
        if low <= 1.0 <= high
        else ""
    )
    trough = min(range(len(path)), key=lambda i: path[i])

    start_day = days[0] if days else ""
    end_day = days[-1] if days else ""
    return (
        '<div class="series">'
        '<div class="series-head">'
        f'<span class="series-now">{d.pct(path[-1] - 1.0)}</span>'
        f'<span class="series-when">value of 1.00 invested at the window\'s start '
        f"&middot; {d.day(end_day)}</span></div>"
        '<svg viewBox="0 0 100 40" preserveAspectRatio="none" role="img" '
        f'aria-label="Replayed value from {d.day(start_day)} to {d.day(end_day)}, '
        f'lowest {low:.3f} and ending at {path[-1]:.3f}">'
        f'<polygon class="area" points="{area}"/>{base}'
        f'<polyline class="line" points="{line}"/>'
        "</svg>"
        '<div class="series-scale">'
        f"<span>{d.day(start_day)}</span>"
        f"<span>lowest {low:.3f}"
        + (f" on {d.day(days[trough])}" if days else "")
        + "</span>"
        f"<span>ended {path[-1]:.3f}</span>"
        f"<span>{d.day(end_day)}</span></div></div>"
    )


#: The two questions a named historical event can be asked, and the words the
#: control uses. **Modeled leads, and is the default.**
#:
#: They are genuinely different questions, not two settings of one:
#:
#:   Strict Historical Replay   what did THESE securities return during the
#:                              event, from stored prices, refusing below
#:                              `MINIMUM_GROSS_COVERAGE`
#:   Modeled Historical Stress  what would THIS book be estimated to do if
#:                              conditions like the event's recurred
#:
#: A portfolio of 2024 listings has no answer to the first and a defensible one
#: to the second, which is why the second opens by default -- the first was
#: previously the whole of the historical surface, and a modern book met it with
#: a refusal and nothing else.
SCENARIO_METHODS: tuple[tuple[str, str], ...] = (
    ("modeled", "Modeled Historical Stress"),
    ("strict", "Strict Historical Replay"),
)

#: What a method answers, under the control. One sentence each.
_METHOD_DESCRIBES = {
    "modeled": (
        "Estimates how this book, as it stands today, would behave if market "
        "conditions like this event's recurred. A hypothetical stress estimate, "
        "not this portfolio's history. Shows an estimated impact, a coverage "
        "breakdown, a chart of the estimated path, and every holding's basis."
    ),
    "strict": (
        "Reconstructs what this composition actually returned from stored "
        "prices. Reports nothing when too little of the book has history over "
        "the window, which is correct and is not a failure. Shows the observed "
        "replay, the benchmark comparison and its benchmark picker."
    ),
}

DEFAULT_METHOD = SCENARIO_METHODS[0][0]


def _method(value: str | None) -> str:
    """Which of the two methods was asked for. Unknown falls back to the default."""
    wanted = str(value or "").strip().lower()
    return wanted if wanted in dict(SCENARIO_METHODS) else DEFAULT_METHOD


def _method_control(
    portfolio_id: str, scenario: str, method: str, benchmarks: Sequence[str] = ()
) -> str:
    """Which question this screen is answering. Links, so it needs no scripting.

    `d.segmented` rather than a `<select>`: there are two options, both are
    worth reading at once because they are different claims rather than
    different settings, and a segmented control states which one is live through
    `aria-current` -- the convention the timeframe tabs and the Active/Drafts
    filter already use on this application.

    **Every link carries the whole state.** The portfolio, the window and the
    chosen comparisons all survive a method change, because switching the
    question must not silently re-answer a different one -- the defect this
    codebase recorded on the Stats screen's own `_href` and again on the
    scenario window cards one release later.
    """
    # **Raw ampersands, and no `esc` here.** `d.segmented` escapes the whole
    # href itself, so pre-escaping would send `&amp;amp;` to the browser and the
    # second parameter of every link would be read as part of the first value.
    parts = [("portfolio", portfolio_id), ("mode", "historical")]
    if scenario:
        parts.append(("scenario", scenario))
    parts.extend(("benchmark", str(x)) for x in benchmarks)
    action = d.workspace_action("/scenarios", "/scenarios")
    # **The fragment is the point of the link, not decoration.** Each switch is
    # a full page load with no in-page update, so without it a keyboard or
    # screen-reader user is returned to the top of the document and has to tab
    # back past the rail, the topbar and the scenario form to find the thing
    # they just changed. `#scenario-result` is on the first section each method
    # renders.
    items = [
        (
            f"{action}?{urlencode(parts + [('method', key)])}#scenario-result",
            label,
            key == method,
        )
        for key, label in SCENARIO_METHODS
    ]
    # **Both are described, not only the one that is live.** A reader choosing
    # between two links has to know what the other one answers BEFORE
    # activating it -- and each switch here is a full page load, so finding out
    # by clicking costs a round trip and loses their place. The selected one is
    # marked, which is also what makes the pair readable with the stylesheet
    # off.
    described = "".join(
        f'<div class="method-pair{" on" if key == method else ""}">'
        f"<b>{esc(label)}</b>"
        + (
            '<span class="u-sr"> (showing)</span>'
            if key == method
            else ""
        )
        + f'<span class="hint">{esc(_METHOD_DESCRIBES[key])}</span></div>'
        for key, label in SCENARIO_METHODS
    )
    return d.section(
        d.segmented(items, label="Scenario method")
        + f'<div class="method-pairs">{described}</div>',
        heading="Scenario method",
        meta="two different questions",
    )


# ================================================================ replay result


#: What each withheld-stress code means to the person who has to act on it.
#:
#: **One sentence per code, and every one of them names a DIFFERENT repair.**
#: That is the whole reason the codes exist rather than a single "modeled
#: stress unavailable": a driver whose stored history stops short of the event
#: needs price data loaded, a hole inside the window needs one session
#: backfilled, an unmeasurable sensitivity needs a longer post-inception
#: sample, and a failed reconciliation is a fault in Ramos. Collapsing them
#: sends three readers in four to the wrong place.
#:
#: A code with no entry here still renders -- as itself, under the engine's
#: own sentence. An unknown code is a missed mapping, not a reason to print
#: nothing.
_WITHHELD_MEANING: dict[str, str] = {
    modeled.StressWithheld.INVALID_SCENARIO.value: (
        "The scenario itself does not describe a usable window."
    ),
    modeled.StressWithheld.NO_HOLDINGS.value: (
        "This version of the portfolio has nothing in it to stress."
    ),
    modeled.StressWithheld.MODELED_STRESS_FAILED.value: (
        "Building this estimate raised an error, so nothing below was "
        "reached. This is a failure rather than a finding: it says "
        "nothing about this book, this window or the data behind "
        "either."
    ),
    modeled.StressWithheld.RISK_MODEL_UNAVAILABLE.value: (
        "This book carries no usable return history, so no holding has a "
        "measurable sensitivity to anything. An adjustment basis Ramos "
        "cannot settle for one holding will do this, and the model page "
        "names that holding where it is the cause."
    ),
    modeled.StressWithheld.RISK_MODEL_FAILED.value: (
        "Building the risk model raised an error. A failure rather than "
        "a finding: it does not mean this book lacks the history to "
        "build one."
    ),
    modeled.StressWithheld.DRIVER_UNRESOLVED.value: (
        "No benchmark is resolved for this book, so there is no index whose "
        "measured behaviour could carry the historical environment to its "
        "holdings."
    ),
    modeled.StressWithheld.DRIVER_HISTORY_UNAVAILABLE.value: (
        "No measured market move could be taken from the benchmark over "
        "this window, and nothing is assumed in its place. **The driver "
        "history below is the evidence, not this sentence**: where those "
        "two dates do not span the window, the deployment is missing the "
        "benchmark price history this estimate needs. Where they do span "
        "it, the benchmark reaches the window and was refused for its "
        "own coverage or data quality, which the model page reports."
    ),
    modeled.StressWithheld.DRIVER_WINDOW_TOO_SHORT.value: (
        "The benchmark reaches this window and the window holds fewer "
        "than two of its sessions, so there is a point rather than a "
        "path. The headline is unaffected by this; only the line is."
    ),
    modeled.StressWithheld.DRIVER_READ_FAILED.value: (
        "The benchmark's daily returns could not be read. This is a failure "
        "rather than a finding -- it says nothing about what the market did "
        "over this window."
    ),
    modeled.StressWithheld.DRIVER_PATH_INCOMPLETE.value: (
        "The benchmark reaches this window but not every session of it. A "
        "hole in the driver is a hole in every estimated holding at once, "
        "and is not filled in. The two driver-session counts below are "
        "how big the hole is."
    ),
    modeled.StressWithheld.DRIVER_COMPOUNDING_MISMATCH.value: (
        "Nothing is missing from the benchmark: its daily returns and "
        "its own measured move over this window disagree about what the "
        "market did, so no path is drawn from either. A blended "
        "benchmark whose weights drift can produce this."
    ),
    modeled.StressWithheld.BETA_UNAVAILABLE.value: (
        "No holding in this book carries a measurable sensitivity to the "
        "benchmark, so there is nothing to carry the market's behaviour to. "
        "A sensitivity needs enough of a holding's own post-inception "
        "history to regress."
    ),
    modeled.StressWithheld.MODELED_PATH_UNAVAILABLE.value: (
        "Sensitivities exist and no holding still resolved to a "
        "session-by-session line over this window -- every estimated "
        "line ran to a total loss, or the stored price columns could "
        "not be read. The sentence above says which."
    ),
    modeled.StressWithheld.PATH_RECONCILIATION_FAILED.value: (
        "The estimated line and the estimated headline disagree. They are "
        "the same arithmetic by construction, so this is a fault in Ramos "
        "rather than a finding about this book."
    ),
    modeled.StressWithheld.REPRESENTED_COVERAGE_BELOW_THRESHOLD.value: (
        "Too little of this book resolved to any basis for the estimate to "
        "speak for it. The shares below say how much did."
    ),
    modeled.StressWithheld.SHARES_DO_NOT_RECONCILE.value: (
        "The four exposure shares do not account for the whole book, so the "
        "estimate is withheld rather than shown against figures that cannot "
        "be reconciled. This is a fault in Ramos."
    ),
}


def _withheld_detail(block: Mapping[str, Any], code: str) -> str:
    """The stable code, and the few facts that separate one cause from another.

    **This exists because a sentence cannot diagnose a deployment.** The same
    English -- "the benchmark has no stored history over this window" -- is
    produced by a series that was never loaded, one that begins after the
    event, and one with a gap inside it, and those are three different
    repairs. The code is what a reader can quote back without interpretation;
    the table is what tells those three apart.

    **Nothing here is sensitive, and the omissions are deliberate.** No query,
    no stack, no filesystem path, no identifier, no credential, no
    per-security enumeration. Every figure below is already on this page in
    some form, except the driver's own first and last stored day, which are
    two dates about an index the section names in full one paragraph above.

    **It is OPEN, and that was a correction.** Closed, the two driver
    dates -- the evidence the sentence above points at -- were absent
    from any screenshot of the fault, which is the one artefact a reader
    reporting this actually sends. It is only ever rendered beside a
    withheld figure or a withheld chart, so there is nothing for it to
    be noise on top of.

    It is NOT true that this renders only where the whole figure is
    withheld: `_stress_chart` renders it where only the line is gone and
    every figure above it stands, which is what that callout says.
    """
    meaning = _WITHHELD_MEANING.get(code, "")
    diag = block.get("diagnostic") or {}
    holdings = list(block.get("holdings") or ())

    rows: list[tuple[str, str]] = [
        ("Scenario", str(block.get("scenario_name") or "—")),
        (
            "Window",
            f"{block.get('start') or '—'} to {block.get('end') or '—'}",
        ),
    ]
    # **The driver row appears only once a driver has been LOOKED FOR.**
    # `INVALID_SCENARIO`, `NO_HOLDINGS`, the two risk-model codes and a
    # crash all return before any benchmark is resolved, and the first
    # version printed "Driver: none resolved" for every one of them --
    # asserting that a book has no benchmark when nobody had asked. An
    # unasked question is not a negative answer.
    label = str(block.get("benchmark_label") or "")
    if label:
        rows.append(("Driver", label))
    elif code == modeled.StressWithheld.DRIVER_UNRESOLVED.value:
        rows.append(("Driver", "none resolved for this book"))
    if diag:
        # **Every one of these is a dash when it was not measured.**
        # `d.count(None)` is `d.DASH`, and the engine leaves the field
        # `None` rather than zero on a refusal that returned before the
        # measurement -- so a window nobody counted cannot read as a
        # window holding nothing.
        #
        # The first is named an upper bound because that is what it is:
        # Ramos holds no market calendar, so it counts the distinct days
        # stored history carries inside the window across every security,
        # and a fixture with weekend bars inflates it.
        rows.append(
            (
                "Stored days in window (upper bound)",
                d.count(diag.get("window_sessions")),
            )
        )
        rows.append(
            (
                "Sessions in the benchmark's own replay",
                d.count(diag.get("driver_sessions")),
            )
        )
        # Counted, never assumed equal to the line above. They differ by
        # exactly the hole `DRIVER_PATH_INCOMPLETE` names, so printing the
        # same number twice would show a driver with a hole as complete.
        rows.append(
            (
                "...of those, with a stored return",
                d.count(diag.get("driver_returns_in_window")),
            )
        )
        # A failed read is not an empty history. Both would otherwise be
        # two dashes under a sentence telling the reader to load price
        # data, and only one of them should go and do that.
        if diag.get("driver_bounds_failed"):
            rows.append(
                ("Driver history", "could not be read -- not known to be absent")
            )
        else:
            rows.append(
                (
                    "Driver history",
                    f"{diag.get('driver_first') or d.DASH} to "
                    f"{diag.get('driver_last') or d.DASH}",
                )
            )
    if holdings:
        counts: dict[str, int] = {}
        for h in holdings:
            # **No `or "unavailable"`.** Defaulting an unrecognised or
            # missing provenance to the unavailable bucket reports a
            # mislabelled row as a measurement about the book, in the one
            # table whose purpose is to be audited. An unknown value is
            # counted under itself and surfaces below as unclassified.
            counts[str(h.get("provenance"))] = (
                counts.get(str(h.get("provenance")), 0) + 1
            )
        for key, label in (
            ("observed", "Observed"),
            ("lookthrough", "Look-through"),
            ("modeled", "Modeled"),
            ("unavailable", "Unavailable"),
        ):
            share = block.get(f"{'direct' if key == 'observed' else key}_share")
            rows.append(
                (
                    label,
                    f"{d.count(counts.get(key, 0))} of "
                    f"{d.count(len(holdings))} holdings, "
                    f"{d.pct(share)} of gross exposure",
                )
            )
        # **The four classes have to add up, and when they do not the
        # table says so rather than quietly totalling less than it
        # claims.** This is unreachable while the engine only ever writes
        # the four, which is exactly why it must not be silent if that
        # changes.
        classified = sum(
            counts.get(k, 0)
            for k in ("observed", "lookthrough", "modeled", "unavailable")
        )
        if classified != len(holdings):
            rows.append(
                (
                    "Unclassified",
                    f"{d.count(len(holdings) - classified)} of "
                    f"{d.count(len(holdings))} holdings carry a basis this "
                    "screen does not recognise",
                )
            )
        rows.append(
            ("Represented", f"{d.pct(block.get('represented_share'))} of gross")
        )

    body = "".join(
        f'<tr><th scope="row">{esc(k)}</th><td>{esc(v)}</td></tr>'
        for k, v in rows
    )
    return (
        (f'<p>{esc(meaning)}</p>' if meaning else "")
        # **`<code>`, not a styled span.** It carries the semantics a
        # screen reader needs for an identifier, and it is the element
        # `test_frontend._text_nodes` strips -- so an upper-case
        # snake_case token can appear on screen deliberately without
        # defeating the guard that keeps storage identifiers off every
        # other screen. `.reason-code` wraps it: 36 unbroken characters
        # overflow a 320px viewport, on the one string a reader is
        # explicitly asked to copy.
        + '<p class="hint">Reason code '
        + f'<code class="mono reason-code">{esc(code)}</code>. Quote this '
        "when reporting it.</p>"
        + d.disclosure(
            "What this estimate was working from",
            d.table(
                "",
                body,
                kv=True,
                caption="The scenario, the driver and how much of the book resolved",
            ),
            open_=True,
        )
    )


def _modeled_stress(block: dict[str, Any] | None) -> str:
    """Today's book against a historical environment, as a SEPARATE product.

    Everything about this section is arranged so it cannot be mistaken for the
    replay above it: its own heading, its own evidence chip, a lead sentence
    that says the word "estimate" before any number, and a per-holding column
    that marks every row observed or modeled. The two are different claims and
    a reader who takes one for the other has been misled by the screen rather
    than by the engine.

    The four exposure figures are shown together and are required to reconcile.
    Three percentages that nearly add up are the shape a reader cannot audit --
    33 + 64 + 3 reads as complete whether or not it is -- so the engine carries
    `reconciles` and this refuses to present the block when it is false.
    """
    if not block:
        return ""
    status = str(block.get("status") or "")
    name = esc(str(block.get("scenario_name") or "this window"))
    start, end = block.get("start"), block.get("end")
    # Guarded. A registry window with an unreadable or inverted pair of dates
    # would raise `NotATimeBasis` out of a render and 500 the whole scenarios
    # page -- for a caption. A caption that cannot be built is an absence.
    basis = None
    if start and end:
        try:
            basis = provenance.TimeBasis.scenario(
                label=str(block.get("scenario_name") or "Scenario"),
                start=start,
                end=end,
            )
        except provenance.NotATimeBasis:
            basis = None
    meta = d.provenance(basis) + d.evidence_chip("modeled")

    lead = (
        "<p><b>This is an estimate, not history.</b> The historical event "
        "supplies the market conditions: the move "
        f"{esc(str(block.get('benchmark_label') or 'the benchmark'))} actually "
        f"made over {name}, measured from stored prices. Each holding is then "
        "resolved in order -- its own stored history over the window where it "
        "has any, otherwise its fund's published holdings rebuilt one by one, "
        "otherwise the sensitivity Phase 4 measured for it over its own real "
        "post-inception history, otherwise nothing at all. No price is invented "
        "for a security that did not exist then, no holding is dropped to make "
        "the total reach 100%, and this is not this portfolio's actual return "
        "during the original event.</p>"
    )

    # **The warnings are printed on EVERY branch, including the two refusals.**
    # They were built once, below, and the two early returns did not reach it --
    # so a book whose estimate was withheld lost every sentence saying what had
    # gone wrong on the way, which is exactly the book whose reader needs them.
    warnings = "".join(
        f'<p class="note">{esc(str(w))}</p>' for w in (block.get("warnings") or ())
    )

    refusal_code = str(block.get("chart_withheld_code") or "")
    if status not in ("available", "partial_coverage"):
        # **The refusal names its STAGE, not only its symptom.** This
        # branch is where an unresolved benchmark, a driver whose stored
        # history stops short of the event and a represented share under
        # the floor all land, and the engine's own sentence is the only
        # thing that distinguished them -- which is not something a
        # reader can compare between two deployments.
        return d.section(
            d.callout(
                lead
                + f"<p>{esc(str(block.get('note') or 'No estimate could be formed.'))}</p>"
                # Guarded, exactly as `_stress_chart` is. A block with no
                # code reaches here, and rendering the table for it printed
                # an empty `Reason code` beside a row asserting the book has
                # no benchmark -- about a refusal that never looked for one.
                + (
                    _withheld_detail(block, refusal_code)
                    if refusal_code
                    else ""
                ),
                tone="warn",
                icon_name="alert",
            )
            + warnings,
            heading="Modeled full-portfolio stress",
            meta=meta,
        )

    if not block.get("reconciles"):
        # Refused rather than rendered. The percentages are the reader's only
        # handle on how much of the book the figure speaks for, and showing a
        # set that does not account for the whole book would be worse than
        # showing none.
        return d.section(
            d.callout(
                lead
                + "<p>The observed, look-through, modeled and unavailable "
                "shares of this book do not account for all of it, so the "
                "estimate is withheld rather than presented against figures "
                "that cannot be reconciled.</p>"
                # Read off the payload. The engine stamps this code when
                # its own `reconciles` property is false, so an API
                # consumer gets the same answer the screen does -- it used
                # to be injected here and the payload carried none.
                + _withheld_detail(
                    block,
                    refusal_code
                    or modeled.StressWithheld.SHARES_DO_NOT_RECONCILE.value,
                ),
                tone="warn",
                icon_name="alert",
            )
            + warnings,
            heading="Modeled full-portfolio stress",
            meta=meta,
        )

    figures = d.figures(
        [
            d.figure(
                "Modeled impact",
                f'<span class="figure-v">{d.signed_pct(block.get("impact"))}</span>',
                tone=fmt.tone_of(block.get("impact")),
                note="estimated, not observed",
                lead=True,
            ),
            d.figure(
                "Market move",
                f'<span class="figure-v">{d.signed_pct(block.get("market_move"))}</span>',
                tone=fmt.tone_of(block.get("market_move")),
                note=esc(str(block.get("benchmark_label") or "")) + ", measured",
            ),
            d.figure(
                "Represented exposure",
                f'<span class="figure-v">{d.pct(block.get("represented_share"))}</span>',
                note="of gross: observed, look-through and modeled",
            ),
        ]
    )

    shares = d.table(
        '<tr><th scope="col">Basis</th><th scope="col" class="num">Gross exposure</th>'
        '<th scope="col">What it means</th></tr>',
        f'<tr><th scope="row">Observed history</th>'
        f'<td class="num u-num">{d.pct(block.get("direct_share"))}</td>'
        f"<td>Real stored prices over this window.</td></tr>"
        f'<tr><th scope="row">Look-through</th>'
        f'<td class="num u-num">{d.pct(block.get("lookthrough_share"))}</td>'
        f"<td>Rebuilt from the fund's published holdings, each measured or "
        f"modeled in turn. Today's composition, not the event's.</td></tr>"
        f'<tr><th scope="row">Modeled</th>'
        f'<td class="num u-num">{d.pct(block.get("modeled_share"))}</td>'
        f"<td>Estimated from the holding's own measured sensitivity.</td></tr>"
        f'<tr><th scope="row">Unavailable</th>'
        f'<td class="num u-num">{d.pct(block.get("unavailable_share"))}</td>'
        f"<td>Neither available. Keeps its weight, contributes nothing.</td></tr>"
        f'<tr><th scope="row">Represented</th>'
        f'<td class="num u-num">{d.pct(block.get("represented_share"))}</td>'
        f"<td>What the estimate above speaks for.</td></tr>",
        caption="How much of the book this estimate covers",
    )

    def _evidence(h: dict[str, Any]) -> str:
        """What this row's basis actually rests on. **No black box.**

        Each provenance answers a different question, so each states a
        different thing rather than a shared column that is blank for two of
        the four. An unavailable row carries its reason, which is the one a
        reader most needs and the one an absence cannot supply.
        """
        kind = str(h.get("provenance"))
        if kind == "observed":
            sessions = h.get("observed_sessions")
            return (
                f"{d.count(sessions)} stored sessions in this window"
                if sessions
                else "Stored prices over this window"
            )
        if kind == "lookthrough":
            return (
                f'{d.count(h.get("constituents"))} holdings, '
                f'{d.pct(h.get("resolved_share"))} of the fund resolved'
            )
        if kind == "modeled":
            label = esc(str(block.get("benchmark_label") or "the benchmark"))
            return f"Beta against {label}, over its own history"
        return esc(str(h.get("note") or "No basis available."))

    rows = "".join(
        f'<tr><th scope="row" class="tick">{esc(str(h.get("ticker")))}</th>'
        f'<td>{_PROVENANCE_WORD.get(str(h.get("provenance")), "—")}</td>'
        f'<td class="num u-num">{d.pct(h.get("weight"))}</td>'
        f'<td class="num u-num">{d.signed_pct(h.get("move"))}</td>'
        f'<td class="num u-num">{d.signed_pct(h.get("contribution"))}</td>'
        f'<td class="num u-num">{d.ratio(h.get("coefficient"))}</td>'
        f"<td><span class=\"u-sub\">{_evidence(h)}</span></td></tr>"
        for h in (block.get("holdings") or ())
    )
    detail = d.table(
        '<tr><th scope="col">Ticker</th><th scope="col">Basis</th>'
        '<th scope="col" class="num">Weight</th>'
        '<th scope="col" class="num">Move</th>'
        '<th scope="col" class="num">Contribution</th>'
        '<th scope="col" class="num">Beta</th>'
        '<th scope="col">Evidence</th></tr>',
        rows,
        caption="Every holding, its basis, and what that basis rests on",
        id="stress-holdings",
    )

    return d.section(
        d.callout(lead, icon_name="info")
        + figures
        + _stress_chart(block)
        + shares
        + d.disclosure("Holding by holding", detail)
        + warnings,
        heading="Modeled full-portfolio stress",
        meta=meta,
        note=(
            "A single-factor estimate holds each holding's idiosyncratic movement "
            "at zero, so this says what the book would do ON AVERAGE for a market "
            "move of this size. A real outcome differs by exactly that "
            "idiosyncratic part, which is larger in a crisis than in the calm "
            "sample the sensitivities were measured over. It is a lens, not a "
            "forecast, and it is not this portfolio's history."
        ),
    )


def _stress_chart(block: Mapping[str, Any]) -> str:
    """The estimate as a line, beside the market conditions that produced it.

    **This figure IS the headline, drawn.** The portfolio series is the engine's
    own `path` and its last point is `impact` by construction -- one expression
    evaluated once, not a chart assembled from a second reading. `path_reconciles`
    travels on the payload and is checked here as well, because a chart whose end
    disagrees with the figure above it is the worst thing this section could
    render: both look equally settled and nothing on the screen says which to
    believe. Withheld rather than drawn when it fails.

    Two lines, and they are different claims, so each says which it is in its own
    name. The benchmark's is OBSERVED -- real stored prices, the measured market
    conditions of the event. The portfolio's is MODELED -- what today's book is
    estimated to have done in them. Putting them on one pair of axes is the point
    of the figure; letting a reader mistake one for the other is what the labels
    prevent.

    **Nothing here is a price and nothing here is history.** The series exists
    for the duration of this response. No part of it is written to
    `price_bar`, to any security's return series, or to any stored snapshot.
    """
    points = list(block.get("path") or ())
    if len(points) < 2 or not block.get("path_reconciles"):
        # **A section that quietly loses a figure reads as one that never had
        # it.** Every suppression upstream appends a warning naming its cause,
        # and those are printed below -- but they sit after the shares table and
        # the holding disclosure, which is nowhere near where a chart would be.
        # One line in the chart's own slot, so the absence is where the figure
        # would have been.
        #
        # **And it carries the reason itself, rather than pointing at it.**
        # "The reason is in the notes below" is a sentence a reader has to
        # act on, several screens from where they are looking.
        #
        # The reason is READ, never inferred. A first version picked the
        # warnings whose text contained "chart" or "path", which lost a
        # read failure -- whose sentence contains neither word -- and which
        # a book holding UiPath (ticker `PATH`) could satisfy with an
        # unrelated coverage note. `chart_withheld` is set by the pipeline
        # at each of the places that actually withholds the path.
        why = str(block.get("chart_withheld") or "")
        code = str(block.get("chart_withheld_code") or "")
        return d.callout(
            "<p><strong>No chart is drawn for this estimate.</strong> "
            "The figures above are unaffected.</p>"
            + (
                f"<p>{esc(why)}</p>"
                if why
                else "<p>No reason was recorded. That is a fault in Ramos "
                "rather than a result for this book.</p>"
            )
            # **A code even when the sentence is missing.** The two are
            # recorded at the same sites, so one without the other is a
            # defect -- and a reader who can still quote the stage is
            # better served than one told only that nothing was recorded.
            + (_withheld_detail(block, code) if code else ""),
            icon_name="info",
        )
    label = str(block.get("portfolio_name") or "This portfolio")
    driver = list(block.get("driver_path") or ())
    bench = str(block.get("benchmark_label") or "Benchmark")
    # **The measured line is declared FIRST, and that is not ordering taste.**
    # `charts.slot` assigns a line treatment by POSITION: the first series is
    # solid and the second is dashed. Dashed means estimated, everywhere a
    # reader has ever seen a chart -- so putting the modeled portfolio first
    # drew the estimate solid and the measured benchmark dashed, which is the
    # convention exactly backwards on the one distinction this figure exists to
    # make. The names carry it too, and the names are the guarantee; this makes
    # the line treatment agree with them instead of contradicting them.
    series: list[dict[str, Any]] = [
        {
            "key": "driver",
            "label": f"{bench} (observed)",
            "points": driver if len(driver) == len(points) else [],
            # **Declared even when it cannot be drawn.** A series with no points
            # is NAMED by `charts._absences` with its reason; one left out of
            # the list entirely is silent, and the caption below would still
            # have promised a benchmark line. An absent line and a line nobody
            # asked for look identical otherwise.
            "why": (
                ""
                if len(driver) == len(points)
                else "its measured path does not cover the same sessions"
            ),
            "is_reference": True,
        },
        {
            "key": "modeled",
            "label": f"{label} (modeled)",
            "points": points,
        },
    ]
    return charts.line_chart(
        series,
        id="modeled-stress-path",
        label="Estimated path through this event",
        measure="cumulative return",
        # Fractions, as every other line on this application is. Declared
        # rather than assumed; see `charts.LINE_UNITS`.
        unit="percent",
        # **"Estimated" is in the axis title and that is deliberate.**
        # The portfolio line here is modeled and the benchmark line is
        # measured, which the series names and the caption both say -- but
        # an axis title is what survives a screenshot of the plot alone.
        y_title="Estimated cumulative return (%)",
        # **The disclaimer belongs in the caption, not in `note`.**
        # `charts._reading` uses `note` as the data table's `<caption>` when it
        # has one -- so passing a disclaimer there made the table's accessible
        # name a warning rather than a description of what the table holds. The
        # caption goes into the figcaption, which is the figure's own name, and
        # is where both sentences belong.
        caption=(
            f"The {bench} line is measured from stored prices. The "
            f"{label} line is an estimate: each holding is carried along those "
            "same sessions by its own observed history where it has any, by "
            "its fund's published holdings where it does not, and otherwise by "
            "the sensitivity measured over its own real post-inception "
            "history. It ends at the estimated impact above. It is not this "
            "portfolio's history: no price is invented for a security that did "
            "not exist during this event, and nothing drawn here is stored as "
            "any security's history."
        ),
    )


#: The three bases as words. A column of raw enum values on a client-facing
#: screen is the snake-case-in-visible-text defect this codebase already tests
#: for, and "modeled" has to read as a claim rather than as a status code.
_PROVENANCE_WORD = {
    "observed": "Observed",
    "lookthrough": "Look-through",
    "modeled": "Modeled",
    "unavailable": "Unavailable",
}


def _replay(payload: dict[str, Any], definition: dict[str, Any]) -> str:
    window = definition.get("window") or {}
    status = payload.get("status")

    head = (
        _evidence_badge(payload.get("evidence"))
        + '<p class="evidence-note">These are measured returns from stored history. '
        "They describe how the holdings in this portfolio <em>today</em> behaved over "
        "that period — not what the portfolio held at the time, and not a forecast.</p>"
    )

    if status not in ("available", "partial_coverage"):
        return d.section(
            head
            + d.callout(
                esc(payload.get("note") or "This window could not be replayed."),
                tone="warn",
                icon_name="alert",
            )
            + _coverage_table(payload),
            heading=window.get("name") or "Replay",
            meta=f'<span class="chip quiet">{esc(_label(status))}</span>',
        )

    cumulative = payload.get("cumulative_return")
    cells = [
        d.figure(
            "Return over the window",
            d.pct(cumulative),
            tone="neg" if (cumulative or 0) < 0 else "pos",
            lead=True,
            note="measured",
        ),
        d.figure("Deepest fall", d.pct(payload.get("max_drawdown")), tone="neg"),
        d.figure("Worst session", d.pct(payload.get("worst_day"))),
        d.figure("Best session", d.pct(payload.get("best_day"))),
        d.figure("Volatility then", d.pct(payload.get("volatility"))),
        d.figure(
            "Sessions",
            d.count(payload.get("sessions")),
            note=(
                f"of {payload.get('expected_sessions')}"
                if payload.get("window_narrowed")
                else ""
            ),
        ),
    ]

    warnings = "".join(
        d.callout(esc(w), tone="warn", icon_name="alert")
        for w in payload.get("warnings", [])
    )

    findings = "".join(
        "<li>"
        f"<b>{esc(f['text'])}</b>"
        + (f'<span class="metric-why">{esc(f["detail"])}</span>' if f.get("detail") else "")
        + "</li>"
        for f in payload.get("findings", [])
    )

    return d.section(
        head
        + d.figures(cells)
        + _path_chart(payload)
        + warnings
        + (f'<ul class="findings">{findings}</ul>' if findings else "")
        + _coverage_table(payload)
        + _contribution_table(payload),
        heading=window.get("name") or "Replay",
        meta=(
            f'<span class="chip quiet">{esc(_label(status))}</span>'
            f'<span class="meta-dates">{esc(payload.get("effective_start") or "")}'
            f" to {esc(payload.get('effective_end') or '')}</span>"
        ),
        note=esc(window.get("rationale") or ""),
    )


# ==================================================== the benchmark comparison


#: How many comparison subjects the screen offers. One model plus three
#: benchmarks, matching `pipeline.scenarios.MAX_SCENARIO_SUBJECTS` -- and the cap
#: is about the chart rather than the engine, which takes any number. Past four
#: lines on one pair of axes a reader stops being able to follow any of them.
MAX_COMPARISONS = 3


def _names(items: Sequence[str]) -> str:
    """A readable list. Two names get "and"; more get commas and a final "and".

    A local copy. `pipeline.scenarios` has its own for its own sentences, and a
    screen reaching into a pipeline's private helper is a coupling that outlives
    whatever made it convenient.
    """
    items = list(items)
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _comparison_controls(
    portfolio_id: str,
    scenario_key: str,
    chosen: Sequence[str],
    offered: Sequence[Mapping[str, Any]],
    method: str = DEFAULT_METHOD,
) -> str:
    """Which benchmarks are on the chart, and how to change them.

    Real links carrying the whole selection in the query string, never a control
    that needs scripting. So the page works with JavaScript off, every state is
    bookmarkable, and the back button does what a reader expects -- the rule
    `api/stats.py`'s own selectors already follow.

    Each offered benchmark is a toggle: on the chart, its link removes it; off, its
    link adds it. One link per benchmark rather than an add menu plus a remove
    button, because a toggle cannot get into a state where the two disagree.
    """
    if not offered:
        return ""

    picked = list(chosen)

    def href(keys: Sequence[str]) -> str:
        # **The method, and the workspace.** Two things this was dropping.
        #
        # `method` because adding a comparison must not silently re-answer the
        # other question -- the whole-state rule every other control on this
        # screen already follows.
        #
        # And the path: these links were hardcoded to the legacy `/scenarios`,
        # which has no ambient model, so a reader inside a model workspace who
        # toggled a comparison was walked out of it and landed on whichever
        # book came first. `_frames` on the Benchmarks screen records the same
        # defect and the same fix; `d.workspace_action` is the one place that
        # decision is made.
        parts = [f"portfolio={quote(portfolio_id)}", "mode=historical",
                 f"scenario={quote(scenario_key)}", f"method={quote(method)}"]
        parts += [f"benchmark={quote(k)}" for k in keys]
        return d.workspace_action("/scenarios", "/scenarios") + "?" + "&amp;".join(parts)

    chips = []
    for item in offered:
        key = str(item["key"])
        on = key in picked
        if on:
            wanted = [k for k in picked if k != key]
            verb = "Remove"
        else:
            # Silently ignoring a click past the cap would look broken. The link
            # is rendered as disabled instead, with the reason on it.
            if len(picked) >= MAX_COMPARISONS:
                chips.append(
                    f'<span class="chip quiet" '
                    f'title="The chart carries {MAX_COMPARISONS} comparisons. '
                    f'Remove one to add another.">{esc(str(item["name"]))}</span>'
                )
                continue
            wanted = picked + [key]
            verb = "Add"
        chips.append(
            # `aria-current`, not `aria-pressed` -- see the note in
            # `api/stats.py::_perf_subjects`. A link cannot carry a button state.
            f'<a class="chip{" on" if on else ""}" href="{href(wanted)}"'
            + (' aria-current="true"' if on else "")
            + f'>{esc(str(item["name"]))}'
            f'<span class="u-sr"> — {verb} this comparison</span></a>'
        )

    return (
        '<div class="cmp-pick">'
        '<span class="cmp-pick-label">Compare to</span>'
        f'<div class="cmp-pick-set">{"".join(chips)}</div>'
        "</div>"
    )


#: One sentence per cause, and every one of them is checkable against the
#: security master. The order is "settled fact" first, then "gap in our data",
#: then "we do not know" -- so a reader meets what cannot change before what can.
_ABSENCE_PHRASING: tuple[tuple[str, str, str], ...] = (
    (
        "not_yet_listed",
        "had not yet listed when this window opened, so {verb} be replayed.",
        "had not yet listed when this window opened, so it cannot be replayed.",
    ),
    (
        "delisted",
        "had already stopped trading before this window opened.",
        "had already stopped trading before this window opened.",
    ),
    (
        "no_stored_history",
        "were listed over this window, but Ramos holds no history covering it "
        "— a gap in this system's data, not a fact about the securities.",
        "was listed over this window, but Ramos holds no history covering it "
        "— a gap in this system's data, not a fact about the security.",
    ),
    (
        "history_ends_before_window",
        "have no history on file after dates before this window opened; nothing "
        "on file says whether they stopped trading or the history simply ends.",
        "has no history on file after a date before this window opened; nothing "
        "on file says whether it stopped trading or the history simply ends.",
    ),
    (
        "undetermined",
        "have no stored history in this window, and no listing date on file to "
        "say why.",
        "has no stored history in this window, and no listing date on file to "
        "say why.",
    ),
)


def _absence_sentences(
    subject: Mapping[str, Any],
    late: Sequence[Any],
    more: str,
) -> list[str]:
    """The named holdings, grouped by why each one is missing.

    Falls back to one cause-free sentence when the payload carries no reasons --
    an older cached payload, or a caller that predates `late_reasons`. That
    fallback deliberately does NOT say "had not yet listed": stating no cause is
    honest where stating the wrong one is not.
    """
    reasons = subject.get("late_reasons") or []
    by_code: dict[str, list[str]] = {}
    for entry in reasons:
        if not isinstance(entry, Mapping):
            continue
        code = str(entry.get("reason_code") or "undetermined")
        by_code.setdefault(code, []).append(str(entry.get("ticker") or ""))

    if not by_code:
        return [
            f'<p class="cov-line">{esc(_names([str(x) for x in late]))} '
            f"{'has' if len(late) == 1 else 'have'} no stored history over this "
            f"window, so {'it' if len(late) == 1 else 'they'} cannot be "
            f"replayed.{more}</p>"
        ]

    out: list[str] = []
    rendered: set[str] = set()
    for code, plural, singular in _ABSENCE_PHRASING:
        names = [t for t in by_code.get(code, []) if t]
        if not names:
            continue
        rendered.update(names)
        one = len(names) == 1
        phrase = singular if one else plural
        phrase = phrase.format(verb="it cannot" if one else "they cannot")
        out.append(f'<p class="cov-line">{esc(_names(names))} {phrase}</p>')

    # A reason code with no phrasing row must not make its holdings disappear.
    # `_ABSENCE_PHRASING` is a second enumeration of `ExclusionReason`, and two
    # enumerations of one vocabulary are how they come to disagree -- a fifth
    # member added without a row here would silently shrink this paragraph while
    # the coverage table below still listed the holding. A test pins the two
    # together; this is what happens if it is ever bypassed.
    leftover = [t for names in by_code.values() for t in names if t and t not in rendered]
    if leftover:
        out.append(
            f'<p class="cov-line">{esc(_names(sorted(set(leftover))))} '
            f"{'has' if len(set(leftover)) == 1 else 'have'} no stored history "
            f"over this window.</p>"
        )

    if out and more:
        out[-1] = out[-1][: -len("</p>")] + f"{more}</p>"
    return out


def _unavailable_subject(subject: Mapping[str, Any]) -> str:
    """A subject with no line, named, with its coverage and the holdings to blame.

    §1 of the brief asks for exactly this and it is worth saying why it matters: a
    model missing from a chart looks identical to a model nobody asked for. The
    coverage figure and the tickers turn "nothing here" into "this much of the
    book existed, and these are the holdings that did not".

    **Nothing is normalized or proxied to fill the gap.** Substituting an index
    for a missing holding would produce a line that looks like a measurement and
    is not one.

    **And the reason is now read rather than assumed.** This block used to say
    every named holding "had not yet listed", which is a claim about the security
    that the coverage engine never made and that was false for real holdings --
    T-Mobile carries a listing date of 2007-04-19 against a GFC window opening
    2007-10-09, and is missing because Ramos holds no history for it, not because
    it did not exist. Those need different sentences because they need different
    responses: one is a fact to accept, the other is a gap somebody can fill.
    `_why_uncovered` establishes the cause per holding; this groups them.
    """
    gross = subject.get("coverage_gross")
    late = subject.get("late_holdings") or []
    lines = []
    if gross is not None:
        lines.append(
            f'<p class="cov-line"><b>{esc(d.pct(gross))}</b> of gross exposure '
            f"had history over this window.</p>"
        )
    if late:
        # `late_total` is the true count and `late_holdings` is capped at eight.
        # Naming eight of eleven and stopping reads as "these are the holdings",
        # which is the same silent-truncation defect the ribbon diagram's own
        # `hidden_holdings` exists to avoid.
        total = int(subject.get("late_total") or len(late))
        more = (
            f" {esc(d.count(total - len(late)))} more are not named here."
            if total > len(late)
            else ""
        )
        lines.extend(_absence_sentences(subject, late, more))
    why = str(subject.get("why") or "")
    if why:
        lines.append(f'<p class="cov-line quiet">{esc(why)}</p>')
    return (
        '<div class="cov-out">'
        f'<p class="cov-head">{esc(str(subject.get("label") or "This model"))}'
        f' &middot; <span class="cov-tag">replay unavailable</span></p>'
        + "".join(lines)
        + "</div>"
    )


#: The comparison rows, and what each one is. Only fields the scenario engine
#: actually produces -- §9 of the brief -- so nothing here can be a figure this
#: system does not hold.
_SUMMARY_ROWS: tuple[tuple[str, str, str], ...] = (
    ("cumulative_return", "Scenario return", "pct"),
    ("max_drawdown", "Max drawdown", "pct"),
    ("worst_day", "Worst session", "pct"),
    ("volatility", "Volatility, annualized", "pct"),
    ("trough_day", "Trough", "day"),
    ("recovered_on", "Regained the level", "day"),
    ("sessions", "Sessions", "count"),
    ("coverage_gross", "Gross coverage", "pct"),
)


def _comparison_summary(subjects: Sequence[Mapping[str, Any]]) -> str:
    """One column per subject, one row per figure. A table, not a row of cards.

    Cards were the first shape and were wrong for this: eight figures across four
    subjects is thirty-two cards, and the comparison a reader wants is *along* a
    row. A dense table is also what this dashboard is already made of.
    """
    drawn = [s for s in subjects if s.get("points")]
    if len(drawn) < 2:
        return ""

    head = (
        "<tr><th>Figure</th>"
        + "".join(
            f'<th class="num">{esc(str(s["label"]))}</th>' for s in drawn
        )
        + "</tr>"
    )
    body = []
    for field, label, kind in _SUMMARY_ROWS:
        cells = []
        for s in drawn:
            value = s.get(field)
            if value is None:
                cells.append(
                    f'<td class="num">{d.absent("the engine reports none for this subject")}</td>'
                )
            elif kind == "pct":
                cells.append(f'<td class="num">{esc(d.pct(value))}</td>')
            elif kind == "day":
                cells.append(f'<td class="num">{esc(d.day(value))}</td>')
            else:
                cells.append(f'<td class="num">{esc(d.count(value))}</td>')
        body.append(f"<tr><th>{esc(label)}</th>{''.join(cells)}</tr>")

    return d.table(
        head,
        "".join(body),
        caption="Every figure is the scenario engine's own for that subject, "
        "measured over the same requested window",
    )


def _comparison(
    comparison: Mapping[str, Any],
    portfolio_id: str,
    scenario_key: str,
    offered: Sequence[Mapping[str, Any]],
    method: str = DEFAULT_METHOD,
) -> str:
    """The model against its benchmarks, over one scenario window."""
    subjects = list(comparison.get("subjects") or [])
    controls = _comparison_controls(
        portfolio_id,
        scenario_key,
        comparison.get("requested_benchmarks") or [],
        offered,
        method,
    )

    if comparison.get("refused") and not comparison.get("drawn"):
        return d.section(
            controls + d.callout(esc(str(comparison["refused"])), tone="warn",
                                 icon_name="alert"),
            heading="Comparison",
        )

    scenario = comparison.get("scenario") or {}
    chart = charts.line_chart(
        subjects,
        id="scenario-cmp",
        label=f"Cumulative return through {scenario.get('name') or 'this window'}",
        caption=(
            ""
            if comparison.get("aligned")
            else "The subjects do not all cover the same sessions, so their totals "
            "are not measured over identical periods; each one's own window is in "
            "the table."
        ),
        note="Cumulative return by session, per subject",
        y_title=charts.CUMULATIVE_RETURN_AXIS,
    )

    absent_models = [
        _unavailable_subject(s)
        for s in subjects
        if not s.get("points") and s.get("kind") == "model"
    ]

    note = str(scenario.get("recovery_note") or "")
    return d.section(
        controls
        + "".join(absent_models)
        + chart
        + _comparison_summary(subjects),
        heading="Model against the market",
        meta=(
            f'<span class="chip quiet">{esc(d.count(comparison.get("drawn")))} '
            f"lines</span>"
        ),
        note=esc(note),
    )


def _coverage_table(payload: dict[str, Any]) -> str:
    coverage = payload.get("coverage") or {}
    holdings = coverage.get("holdings") or []
    if not holdings:
        return ""

    rows = "".join(
        "<tr>"
        f'<td class="mono">{esc(h["ticker"])}</td>'
        f'<td class="num">{d.pct(h["weight"])}</td>'
        + (
            '<td><span class="chip pos">has history</span></td>'
            if h["covered"]
            else '<td><span class="chip warn">no history</span></td>'
        )
        + f'<td class="num">{d.count(h["sessions"]) if h["sessions"] else d.DASH}</td>'
        + f'<td class="wrap">{esc(h.get("reason") or "")}</td>'
        "</tr>"
        for h in holdings
    )

    summary = (
        f'<p class="note">This window covers '
        f'<b>{d.pct(coverage.get("gross_share"))}</b> of gross exposure and '
        f'<b>{d.pct(coverage.get("net_share"))}</b> of net. Both are shown because a '
        "book with shorts can be almost fully covered on net while most of its risk "
        "sits in holdings the window cannot speak for. Nothing is proxied, "
        "forward-filled or given a substitute return.</p>"
    )

    return d.section(
        d.table(
            "<tr><th>Holding</th><th class=\"num\">Weight</th><th>Coverage</th>"
            '<th class="num">Sessions</th><th class="wrap">Note</th></tr>',
            rows,
        )
        + summary,
        heading="What this window can speak for",
    )


def _contribution_table(payload: dict[str, Any]) -> str:
    rows_in = payload.get("contributions") or []
    if not rows_in:
        return ""
    ordered = sorted(rows_in, key=lambda c: (c.get("contribution") or 0.0))
    rows = "".join(
        "<tr>"
        f'<td class="mono">{esc(c["ticker"])}</td>'
        f'<td class="num">{d.pct(c.get("weight"))}</td>'
        f'<td class="num">{d.pct(c.get("move"))}</td>'
        f'<td class="num">{d.pct(c.get("contribution"))}</td>'
        "</tr>"
        for c in ordered
    )
    return d.section(
        d.table(
            '<tr><th>Holding</th><th class="num">Average weight</th>'
            '<th class="num">Its own return</th>'
            '<th class="num">Contribution</th></tr>',
            rows,
        ),
        heading="Where the result came from",
        note=(
            "Carino-linked contributions, the same calculation the Analytics screen "
            "uses. They sum to the window's return."
        ),
    )


# ================================================================= shock result


def _shock(payload: dict[str, Any], definition: dict[str, Any]) -> str:
    status = payload.get("status")
    propagated = (payload.get("propagation") or "none") != "none"

    head = _evidence_badge(payload.get("evidence")) + (
        '<p class="evidence-note">The moves you named are assumptions, exact as '
        "entered. Everything else is this model's conditional estimate from "
        "relationships measured over the risk window — the part most likely to be "
        "wrong, and marked as such in the table below.</p>"
        if propagated
        else '<p class="evidence-note">Only the securities you named move. This is '
        "arithmetic on your assumption, with no model between the two, and it "
        "carries no view on how likely the assumption is.</p>"
    )

    if status not in ("available", "partial_coverage"):
        return d.section(
            head
            + d.callout(
                esc(payload.get("note") or "This scenario could not be computed."),
                tone="warn",
                icon_name="alert",
            ),
            heading="Immediate impact",
            meta=f'<span class="chip quiet">{esc(_label(status))}</span>',
        )

    impact = payload.get("impact")
    cells = [
        d.figure(
            "Portfolio impact",
            d.pct(impact),
            tone="neg" if (impact or 0) < 0 else "pos",
            lead=True,
            note="modeled" if propagated else "assumed",
        )
    ]
    if propagated:
        cells.append(
            d.figure("From your assumptions", d.pct(payload.get("direct_impact")))
        )
        cells.append(
            d.figure("From the model", d.pct(payload.get("propagated_impact")))
        )
    cells.append(d.figure("Cash", d.pct(payload.get("cash_weight"))))

    diagnostics = payload.get("diagnostics") or {}
    if diagnostics.get("observations"):
        cells.append(
            d.figure("Sessions behind the model", d.count(diagnostics["observations"]))
        )

    warnings = "".join(
        d.callout(esc(w), tone="warn", icon_name="alert")
        for w in payload.get("warnings", [])
    )
    findings = "".join(
        "<li>"
        f"<b>{esc(f['text'])}</b>"
        + (f'<span class="metric-why">{esc(f["detail"])}</span>' if f.get("detail") else "")
        + "</li>"
        for f in payload.get("findings", [])
    )

    return d.section(
        head
        + d.figures(cells)
        + warnings
        + (f'<ul class="findings">{findings}</ul>' if findings else "")
        + _moves_table(payload)
        + _diagnostics(payload),
        heading="Immediate impact",
        meta=f'<span class="chip quiet">{esc(_label(status))}</span>',
    )


def _moves_table(payload: dict[str, Any]) -> str:
    """Every security, its move, and — decisively — where the move came from."""
    moves = payload.get("moves") or []
    if not moves:
        return ""
    ordered = sorted(
        moves,
        key=lambda m: (
            m.get("source") == "unchanged",
            m.get("contribution") if m.get("contribution") is not None else 0.0,
        ),
    )
    rows = ""
    for m in ordered:
        tone, text = _MOVE_SOURCE.get(m.get("source") or "", ("quiet", "unknown"))
        coefficient = m.get("coefficient")
        rows += (
            f'<tr class="move-{esc(m.get("source") or "unchanged")}">'
            f'<td class="mono">{esc(m["ticker"])}</td>'
            f'<td class="num">{d.pct(m.get("weight"))}</td>'
            f'<td class="num">{d.pct(m.get("move"))}</td>'
            f'<td><span class="chip {tone}">{esc(text)}</span></td>'
            f'<td class="num">{d.ratio(coefficient) if coefficient is not None else d.DASH}</td>'
            f'<td class="num">{d.pct(m.get("contribution"))}</td>'
            f'<td class="wrap">{esc(m.get("note") or "")}</td>'
            "</tr>"
        )
    return d.section(
        d.table(
            '<tr><th>Holding</th><th class="num">Exposure</th>'
            '<th class="num">Move</th><th>Source</th>'
            '<th class="num">Sensitivity</th>'
            '<th class="num">Contribution</th><th class="wrap">Note</th></tr>',
            rows,
        ),
        heading="Every holding, and why it moved",
        note=(
            "A direct move is an assumption you supplied. A propagated move is this "
            "model's estimate. They are different kinds of claim and are never shown "
            "as the same one."
        ),
    )


def _diagnostics(payload: dict[str, Any]) -> str:
    diagnostics = payload.get("diagnostics") or {}
    if not diagnostics.get("observations") and not diagnostics.get("condition_number"):
        return ""
    pairs = [
        ("Sessions", d.count(diagnostics.get("observations"))),
        ("Window", f"{diagnostics.get('window_start') or d.DASH} to {diagnostics.get('window_end') or d.DASH}"),
        ("Securities named", d.count(diagnostics.get("shocked_count"))),
        ("Securities estimated", d.count(diagnostics.get("propagated_count"))),
    ]
    condition = diagnostics.get("condition_number")
    if condition is not None:
        pairs.append(("Matrix condition", f"{condition:,.0f}"))
    share = diagnostics.get("direct_share")
    if share is not None:
        pairs.append(("From your assumptions", d.pct(share)))

    rows = "".join(
        f"<tr><th>{esc(k)}</th><td>{v}</td></tr>" for k, v in pairs
    )
    return d.section(
        d.table("", rows, kv=True),
        heading="What the estimate rests on",
        note=(
            "Facts about the sample rather than a confidence percentage. This model "
            "has no basis for a probability and does not invent one."
        ),
    )


# ================================================================ stress result


def _stress(payload: dict[str, Any]) -> str:
    status = payload.get("status")
    assumptions = payload.get("assumptions") or {}

    head = _evidence_badge(payload.get("evidence")) + (
        '<p class="evidence-note">This changes the risk model\'s own assumptions. '
        "It says how much the portfolio <em>could</em> move, and nothing at all about "
        "which direction — so there is no loss figure here, and one would have to be "
        "invented to show it.</p>"
    )

    if status != "available":
        return d.section(
            head
            + d.callout(
                esc(payload.get("note") or "This stress could not be computed."),
                tone="warn",
                icon_name="alert",
            ),
            heading="Stressed risk",
            meta=f'<span class="chip quiet">{esc(_label(status))}</span>',
        )

    base = payload.get("base_volatility")
    stressed = payload.get("stressed_volatility")
    change = payload.get("volatility_change")

    cells = [
        d.figure("Modeled volatility now", d.pct(base), lead=True),
        d.figure("Under this stress", d.pct(stressed), tone="neg"),
        d.figure(
            "Change",
            f'{"+" if (change or 0) > 0 else ""}{d.pct(change)}',
            tone="neg" if (change or 0) > 0 else "pos",
        ),
        d.figure(
            "Volatility multiplier",
            f"{assumptions.get('volatility_multiplier', 1):g}×",
            note=f"covariance ×{assumptions.get('covariance_multiplier', 1):g}",
        ),
        d.figure(
            "Correlation convergence",
            d.pct(assumptions.get("correlation_convergence")),
        ),
    ]

    warnings = "".join(
        d.callout(esc(w), tone="warn", icon_name="alert")
        for w in payload.get("warnings", [])
    )
    findings = "".join(
        "<li>"
        f"<b>{esc(f['text'])}</b>"
        + (f'<span class="metric-why">{esc(f["detail"])}</span>' if f.get("detail") else "")
        + "</li>"
        for f in payload.get("findings", [])
    )

    return d.section(
        head
        + d.figures(cells)
        + warnings
        + (f'<ul class="findings">{findings}</ul>' if findings else "")
        + _stress_table(payload),
        heading="Stressed risk",
        meta=f'<span class="chip quiet">{esc(_label(status))}</span>',
    )


def _stress_table(payload: dict[str, Any]) -> str:
    rows_in = payload.get("contributions") or []
    if not rows_in:
        return ""
    rows = "".join(
        "<tr>"
        f'<td class="mono">{esc(c["ticker"])}</td>'
        f'<td class="num">{d.pct(c.get("weight"))}</td>'
        f'<td class="num">{d.pct(c.get("base_component"))}</td>'
        f'<td class="num">{d.pct(c.get("stressed_component"))}</td>'
        f'<td class="num">{d.pct(c.get("base_share"))}</td>'
        f'<td class="num">{d.pct(c.get("stressed_share"))}</td>'
        "</tr>"
        for c in rows_in
    )
    return d.section(
        d.table(
            '<tr><th>Holding</th><th class="num">Weight</th>'
            '<th class="num">Risk now</th><th class="num">Risk stressed</th>'
            '<th class="num">Share now</th><th class="num">Share stressed</th></tr>',
            rows,
        ),
        heading="Where the stressed risk sits",
        note=(
            "Contributions carry their sign: a hedge's contribution is negative and "
            "a share can exceed 100%. They are not made positive to tidy the column."
        ),
    )


# ======================================================================== forms


def _historical_form(
    catalogue: dict[str, Any],
    portfolio_id: str,
    chosen: str,
    benchmarks: Sequence[str] = (),
    method: str = DEFAULT_METHOD,
) -> str:
    """The shipped windows as links, each stating why its dates are its dates.

    **Each link carries the chosen comparisons.** These cards were built here and
    the comparison chips in `_comparison_controls`, and only the chips named the
    `benchmark` parameter -- so a reader who had turned on two comparisons for the
    2008 replay and then clicked the 2020 window to see the same book there lost
    both, falling back to the default single line with nothing saying so. Moving
    between windows is the whole point of having several.
    """
    # The method travels with the window for the same reason the comparisons
    # do: moving between windows is the point of having several, and landing on
    # the other question each time is not a window change.
    keep = f"&amp;method={esc(method)}" + "".join(
        f"&amp;benchmark={esc(str(b))}" for b in benchmarks
    )
    items = ""
    for s in catalogue.get("scenarios", []):
        window = s.get("window") or {}
        on = s["key"] == chosen
        items += (
            f'<a class="scenario-card{" on" if on else ""}" '
            f'href="{d.workspace_action("/scenarios", "/scenarios")}'
            f'?portfolio={esc(portfolio_id)}&amp;mode=historical'
            f'&amp;scenario={esc(s["key"])}{keep}"'
            + (' aria-current="page"' if on else "")
            + f'><b>{esc(s["name"])}</b>'
            f'<span class="scenario-when">{esc(window.get("start") or "")} to '
            f'{esc(window.get("end") or "")}</span>'
            f'<span class="scenario-why">{esc(s.get("description") or "")}</span></a>'
        )

    missing = "".join(
        f'<li><b>{esc(u["name"])}</b>'
        f'<span class="metric-why">{esc(u["reason"])}</span></li>'
        for u in catalogue.get("unavailable_events", [])
    )

    return d.section(
        f'<div class="scenario-grid">{items}</div>'
        + (
            '<p class="u-label">Events this history cannot replay</p>'
            f'<ul class="findings">{missing}</ul>'
            if missing
            else ""
        ),
        heading="Historical windows",
        note=(
            "Every date here was read off the stored price history rather than "
            "quoted from memory. Each window is the decline phase, peak to trough, "
            "and each says when the level was regained."
        ),
    )


def _invalid(problems: list[str], field: str) -> tuple[str, str]:
    """`aria-invalid` and a described-by id for a field named in a problem.

    Errors were rendered only as a banner above the form. A reader who tabs
    straight to the field the message names got nothing at the control itself —
    the message existed, but not where the correction happens.
    """
    hit = next((p for p in problems if p.startswith(f"{field}:")), "")
    if not hit:
        return "", ""
    return ' aria-invalid="true"', f" e-{field}"


def _error_note(problems: list[str], field: str) -> str:
    hit = next((p for p in problems if p.startswith(f"{field}:")), "")
    if not hit:
        return ""
    return f'<span class="field-error" id="e-{esc(field)}">{esc(hit)}</span>'


def _shock_form(
    portfolio_id: str,
    tickers: list[str],
    current: dict[str, str],
    problems: list[str] | None = None,
) -> str:
    """A real GET form, so a browser with no scripting gets a full answer.

    Two ways to move the book, and they are separate controls because they are
    separate models. Naming securities and asking the model to estimate the rest
    uses the covariance; a broad market move uses each holding's own beta. A
    scenario picks one — a set of moves half-derived from each has no single
    meaning — so the market field says so rather than the form silently choosing.
    """
    problems = list(problems or [])
    rows = ""
    for t in tickers:
        flag, described = _invalid(problems, t)
        rows += (
            '<div class="shock-row">'
            f'<label class="mono" for="s-{esc(t)}">{esc(t)}</label>'
            f'<input type="number" id="s-{esc(t)}" name="s_{esc(t)}" '
            f'step="1" min="-99" placeholder="0" '
            f'value="{esc(current.get(t, ""))}"{flag} '
            f'aria-describedby="su-{esc(t)}{described}">'
            f'<span class="shock-unit" id="su-{esc(t)}">% move</span>'
            + _error_note(problems, t)
            + "</div>"
        )
    propagate = current.get("__propagate") == "on"
    market = current.get("__market", "")
    market_flag, market_described = _invalid(problems, "market")
    return d.section(
        f'<form method="get" '
        f'action="{d.workspace_action("/scenarios", "/scenarios")}" '
        'class="shock-form">'
        f'<input type="hidden" name="portfolio" value="{esc(portfolio_id)}">'
        '<input type="hidden" name="mode" value="shock">'
        f'<div class="shock-grid">{rows}</div>'
        '<label class="shock-toggle">'
        '<input type="checkbox" name="propagate" value="on"'
        + (" checked" if propagate else "")
        + "> "
        "Estimate the securities I did not name, from their measured relationships"
        "</label>"
        '<div class="shock-row shock-market">'
        '<label for="market">or move the whole market</label>'
        f'<input type="number" id="market" name="market" step="1" min="-99" '
        f'placeholder="0" value="{esc(market)}"{market_flag} '
        f'aria-describedby="market-u{market_described}">'
        '<span class="shock-unit" id="market-u">% — carried to each holding by '
        "its own beta</span>"
        + _error_note(problems, "market")
        + "</div>"
        '<div class="actions"><button class="btn primary" type="submit" '
        'data-pending data-pending-label="Computing">Apply shock</button></div>'
        "</form>",
        heading="Move one or more holdings",
        note=(
            "A move of -20 means that holding falls 20%. A short position gains when "
            "the security it is short falls, and the sign is carried through rather "
            "than absolute values being taken. A market move uses beta and cannot be "
            "combined with the estimate above, because they are different models."
        ),
    )


def _stress_form(portfolio_id: str, current: dict[str, str]) -> str:
    volatility = current.get("vol", "1.5")
    convergence = current.get("corr", "40")
    return d.section(
        f'<form method="get" '
        f'action="{d.workspace_action("/scenarios", "/scenarios")}" '
        'class="stress-form">'
        f'<input type="hidden" name="portfolio" value="{esc(portfolio_id)}">'
        '<input type="hidden" name="mode" value="stress">'
        '<div class="stress-row">'
        '<label for="vol">Volatility multiplier</label>'
        f'<input type="range" id="vol" name="vol" min="0.5" max="3" step="0.1" '
        f'value="{esc(volatility)}" aria-describedby="vol-v">'
        f'<span class="slider-v" id="vol-v">{esc(volatility)}&times;</span>'
        "</div>"
        '<div class="stress-row">'
        '<label for="corr">Correlation convergence</label>'
        f'<input type="range" id="corr" name="corr" min="0" max="100" step="5" '
        f'value="{esc(convergence)}" aria-describedby="corr-v">'
        f'<span class="slider-v" id="corr-v">{esc(convergence)}%</span>'
        "</div>"
        '<div class="actions"><button class="btn primary" type="submit" '
        'data-pending data-pending-label="Computing">Apply stress</button></div>'
        "</form>",
        heading="Stress the risk model",
        note=(
            "Doubling volatility multiplies the covariance by four, because variance "
            "is the square of volatility. Correlation convergence moves every pair "
            "toward one, so 100% is a world in which nothing diversifies anything. "
            "The transformation keeps the matrix valid at every setting rather than "
            "producing one that has to be repaired."
        ),
    )


# =================================================================== the screen


def _context(payload: dict[str, Any]) -> str:
    definition = payload.get("definition") or {}
    portfolio = payload.get("portfolio") or {}
    pairs = [
        ("portfolio", str(portfolio.get("name") or "")),
        ("version", d.count(portfolio.get("version_no"))),
        ("scenario", str(definition.get("name") or "")),
        ("evidence", str(definition.get("evidence") or "")),
        ("status", _label(payload.get("status"))),
        ("compute", f"{payload.get('compute_ms', 0)} ms"),
    ]
    return d.state_strip(pairs)


def _methodology(payload: dict[str, Any]) -> str:
    """How the figure above it was produced. **The one above it, not another.**

    Two things were wrong here and they are different defects.

    **A row with nothing in it was still a row.** Every entry was emitted
    whether or not the payload held a value for it, so a payload carrying no
    definition rendered as a table of labels over blank cells under a heading
    promising an explanation. An empty cell is not a disclosure: a row that
    cannot be filled is left out, and a block with nothing to say renders
    nothing rather than an empty frame.

    **And on the modeled method it described the replay.** The rows come off
    `definition`, which is the HISTORICAL REPLAY's registry entry -- so a reader
    who had chosen Modeled Historical Stress, and was looking at an estimate,
    was told `Kind: historical replay` and `Evidence: observed`. Both true of
    the scenario and false of the product on the screen, in the one box whose
    job is to say what was done.

    The estimate now states its own method instead. The scenario, the window and
    the driver are read off the payload; the coverage floor is the engine's own
    constant; the three resolution bases are this product's documented waterfall,
    written out, and the modeled one is phrased from what the run actually did
    rather than from what the method can do -- `beta x move` and a session-by-
    session path are different sentences and only one of them is true per run.
    A crashed estimate describes no method at all and falls back to the
    scenario's own rows.
    """
    definition = payload.get("definition") or {}
    stress = payload.get("modeled_stress") or {}
    if not definition and not stress:
        # Nothing here describes anything. See the docstring: a frame with no
        # content is worse than no frame, because it reads as an explanation
        # that was given and says nothing.
        return ""
    # **A crash describes no method.** The error block is a truthy
    # `modeled_stress`, so without this the box said "Method: Modeled historical
    # stress", named three resolution bases and quoted the coverage floor over a
    # run that reached none of them.
    if str(stress.get("status") or "") == "error":
        stress = {}
    # `(label, value, mono)`. Only the identifiers are monospaced, which is what
    # they were before this function was touched; the prose rows are prose.
    rows: list[tuple[str, str, bool]] = [
        (
            "Scenario",
            str(definition.get("name") or stress.get("scenario_name") or ""),
            False,
        ),
    ]
    if stress:
        window = ""
        if stress.get("start") and stress.get("end"):
            window = f'{stress["start"]} to {stress["end"]}'
        driver = str(stress.get("benchmark_label") or "")
        index = driver or "the benchmark"
        # **What the run did, not what the method can do.** With a driver every
        # modeled holding is levered along its sessions and compounded; without
        # one the estimate falls back to a single `beta x move`. Printing the
        # first sentence over the second would describe a path that was never
        # walked.
        applied = (
            f"applied to {index}'s own return on each session of the window and "
            "compounded"
            if stress.get("path_sessions")
            else f"applied to {index}'s measured move over the window"
        )
        rows += [
            ("Method", "Modeled historical stress", False),
            (
                "Evidence",
                "Modeled -- an estimate of today's book against this "
                "environment, not what this portfolio did",
                False,
            ),
            ("Window", window, False),
            (
                "Driver",
                f"{driver}, its own measured return over the window" if driver
                else "",
                False,
            ),
            (
                "Observed basis",
                "The holding's own stored prices over the window, where its "
                "history covers them",
                False,
            ),
            (
                "Look-through basis",
                "Otherwise the fund rebuilt from the composition Ramos holds "
                "today, each constituent measured or modeled in turn",
                False,
            ),
            (
                "Modeled basis",
                # Deliberately does not name the regression's window. Two
                # sources reach this table -- Phase 4's split, over the risk
                # model's shared calendar, and a per-holding fit over that
                # security's whole overlap with the index -- and a book can
                # carry both. The holding table says which, per row, because
                # that is the only grain at which it is a fact.
                f"Otherwise an OLS beta against {index}, {applied}",
                False,
            ),
            (
                "Unavailable",
                "Otherwise nothing. The holding keeps its weight and "
                "contributes no move.",
                False,
            ),
            (
                "Represented-coverage floor",
                f"{d.pct(modeled.USABLE_COVERAGE_FLOOR)} of gross, below which "
                "the estimate is withheld rather than reported over part of "
                "the book",
                False,
            ),
        ]
    else:
        rows += [
            ("Kind", d.humanize(str(definition.get("kind") or "")), False),
            ("Evidence", d.humanize(str(definition.get("evidence") or "")), False),
            # No `or "none"` default. A definition that states no propagation
            # model is not a definition that states "none" -- and on a payload
            # carrying no definition at all it was the one row that always had
            # a value, so a table the rest of this function had emptied still
            # rendered, over a single meaningless entry. Every definition the
            # registry ships carries the field, so no real scenario loses it.
            (
                "Propagation model",
                d.humanize(str(definition.get("propagation") or "")),
                False,
            ),
        ]
    rows += [
        ("Registry version", str(definition.get("version") or ""), True),
        ("Scenario fingerprint", str(definition.get("config_hash") or ""), True),
    ]
    replay = payload.get("replay") or {}
    if replay.get("data_fingerprint"):
        rows.append(("Data fingerprint", str(replay["data_fingerprint"]), True))
        rows.append(
            ("Rebalancing", d.policy_label(replay.get("rebalance_policy") or ""),
             False)
        )
    # **A row with no value is dropped, not printed empty.** See the docstring:
    # a blank cell under a label is a sentence the screen cannot support.
    rows = [(k, v, m) for k, v, m in rows if str(v).strip()]
    if not rows:
        return ""
    body = "".join(
        '<tr><th>' + esc(k) + '</th><td'
        + (' class="mono"' if m else "")
        + ">" + esc(v) + "</td></tr>"
        for k, v, m in rows
    )
    return (
        '<details class="disclosure"><summary>How this was produced</summary>'
        + d.table("", body, kv=True)
        + '<p class="note">The scenario fingerprint identifies the method and its '
        "assumptions. The data fingerprint, where a replay produced one, identifies "
        "the exact return series consumed: a same-window revision to stored prices "
        "moves it while the scenario fingerprint stays put, which is why they are "
        "two numbers rather than one.</p></details>"
    )


def _nothing_saved() -> str:
    return d.page(
        d.page_head("Scenarios", sub="what this portfolio does under stress")
        + d.section(
            d.empty(
                "No portfolio to put under stress yet",
                "<p>Scenarios run against a saved portfolio version. Build one and "
                "its holdings can be replayed through the crises this history "
                "covers.</p>",
                actions=(
                    '<a class="btn primary" href="/models/new">'
                    "Build a portfolio</a>"
                ),
            ),
            heading="Scenarios",
        ),
        title="Scenarios",
        section=SECTION,
    )


def _is_database_failure(exc: Exception) -> bool:
    from ramos.config import DatabaseNotConfigured

    if isinstance(exc, DatabaseNotConfigured):
        return True
    try:
        import psycopg
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))


def _parse_shocks(params: Any, tickers: list[str]) -> tuple[dict[str, float], list[str]]:
    """Read `s_TICKER` query parameters into moves, reporting what could not be read.

    A value that will not parse is **named**, not dropped. Phase 4's slider had the
    same rule and the same reason: silently ignoring an unreadable input answers a
    question the user did not ask while appearing to answer the one they did.
    """
    moves: dict[str, float] = {}
    problems: list[str] = []
    for ticker in tickers:
        raw = params.get(f"s_{ticker}")
        if raw is None or str(raw).strip() == "":
            continue
        try:
            percent = float(str(raw))
        except (TypeError, ValueError):
            problems.append(f"{ticker}: {str(raw)!r} is not a number.")
            continue
        if not math.isfinite(percent):
            problems.append(f"{ticker}: {str(raw)!r} is not a finite number.")
            continue
        if percent <= -100.0:
            problems.append(
                f"{ticker}: a move of {percent:g}% would put the price at or below "
                "zero, which is not a price."
            )
            continue
        if percent == 0.0:
            continue
        moves[ticker] = percent / 100.0
    return moves, problems


def _percent_param(params: Any, name: str) -> tuple[float | None, str]:
    """Read a percentage query parameter as a simple return, or say why not.

    `None` means absent, which is a different answer from zero: a market field
    left blank asks for no market move, while a market field set to 0 asks for a
    move of nothing and would still swap the propagation model.
    """
    raw = params.get(name)
    if raw is None or str(raw).strip() == "":
        return None, ""
    try:
        percent = float(str(raw))
    except (TypeError, ValueError):
        return None, f"{name}: {str(raw)!r} is not a number."
    if not math.isfinite(percent):
        return None, f"{name}: {str(raw)!r} is not a finite number."
    if percent <= -100.0:
        return None, (
            f"A market move of {percent:g}% would put every price at or below zero."
        )
    return percent / 100.0, ""


def _float_param(params: Any, name: str, default: float) -> tuple[float, str]:
    raw = params.get(name)
    if raw is None or str(raw).strip() == "":
        return default, ""
    try:
        value = float(str(raw))
    except (TypeError, ValueError):
        return default, f"{name}: {str(raw)!r} is not a number."
    if not math.isfinite(value):
        return default, f"{name}: {str(raw)!r} is not a finite number."
    return value, ""


@router.get("/scenarios", response_class=HTMLResponse)
def scenarios_screen(
    request: Request,
    portfolio: str | None = Query(default=None),
    mode: str = Query(default="historical"),
    scenario: str | None = Query(default=None),
    method: str | None = Query(default=None),
    benchmark: list[str] = Query(default_factory=list),
) -> HTMLResponse:
    from ramos.db import portfolios as portfolio_store
    from ramos.pipeline.risk import PortfolioNotFound, build_state
    from ramos.db import benchmarks as benchmark_store
    from ramos.pipeline.scenarios import (
    modeled_stress,
        catalogue,
        replay_comparison,
        run_safely,
        scenario_payload,
    )
    from ramos.scenarios import registry
    from ramos.scenarios.types import (
        PropagationModel,
        ScenarioDefinition,
        ScenarioKind,
        SecurityShock,
        StressAssumptions,
    )

    if mode not in {key for key, _ in _TABS}:
        mode = "historical"

    try:
        with _conn() as conn:
            user_id = portfolio_store.current_user_id(conn)
            saved = portfolio_store.list_portfolios(conn)
            if not saved:
                return HTMLResponse(_nothing_saved())

            chosen = portfolio or str(saved[0]["id"])
            if not any(str(p["id"]) == chosen for p in saved):
                chosen = str(saved[0]["id"])

            params = request.query_params
            catalogue_data = catalogue(conn)
            problems: list[str] = []
            definition: ScenarioDefinition | None = None
            tickers: list[str] = []
            entered: dict[str, str] = {}

            if mode == "historical":
                key = scenario or (catalogue_data["scenarios"][0]["key"])
                definition = registry.scenario(key)
                if definition is None:
                    problems.append(f"There is no historical scenario called {key!r}.")
            else:
                try:
                    state = build_state(conn, chosen).state
                    tickers = list(state.tickers)
                except PortfolioNotFound:
                    return HTMLResponse(_nothing_saved())

                if mode == "shock":
                    moves, problems = _parse_shocks(params, tickers)
                    propagate = params.get("propagate") == "on"
                    market, market_problem = _percent_param(params, "market")
                    if market_problem:
                        problems.append(market_problem)
                    entered = {
                        t: str(params.get(f"s_{t}") or "")
                        for t in tickers
                        if params.get(f"s_{t}")
                    }
                    entered["__propagate"] = "on" if propagate else ""
                    entered["__market"] = str(params.get("market") or "")

                    # The two propagation models are alternatives, and the form can
                    # express both at once. Rather than picking one silently, say
                    # which was ignored and why — the same rule the JSON route
                    # enforces with a 422.
                    if market is not None and propagate:
                        problems.append(
                            "A market move is carried by each holding's beta, and "
                            "estimating unnamed securities from the covariance is a "
                            "different model. Only the market move was applied; "
                            "clear it to use the covariance estimate instead."
                        )

                    if market is not None:
                        definition = ScenarioDefinition(
                            key="custom_market",
                            name=f"Market {market * 100:+.0f}%",
                            kind=ScenarioKind.IMMEDIATE_SHOCK,
                            shocks=tuple(
                                SecurityShock(t, m) for t, m in sorted(moves.items())
                            ),
                            market_move=market,
                            propagation=PropagationModel.MARKET_BETA,
                        )
                    elif moves:
                        definition = ScenarioDefinition(
                            key="custom_shock",
                            name="Custom shock",
                            kind=ScenarioKind.IMMEDIATE_SHOCK,
                            shocks=tuple(
                                SecurityShock(t, m) for t, m in sorted(moves.items())
                            ),
                            propagation=(
                                PropagationModel.CONDITIONAL_COVARIANCE
                                if propagate
                                else PropagationModel.NONE
                            ),
                        )
                else:
                    vol, vol_problem = _float_param(params, "vol", 1.5)
                    corr, corr_problem = _float_param(params, "corr", 40.0)
                    problems = [p for p in (vol_problem, corr_problem) if p]
                    entered = {"vol": f"{vol:g}", "corr": f"{corr:g}"}
                    assumptions = StressAssumptions(
                        volatility_multiplier=vol,
                        correlation_convergence=max(0.0, min(1.0, corr / 100.0)),
                    )
                    invalid = assumptions.valid()
                    if invalid:
                        problems.append(invalid)
                    elif assumptions.active:
                        definition = ScenarioDefinition(
                            key="custom_stress",
                            name="Custom stress",
                            kind=ScenarioKind.RISK_STRESS,
                            stress=assumptions,
                        )

            payload: dict[str, Any] = {}
            if definition is not None:
                try:
                    payload = scenario_payload(
                        run_safely(conn, definition, chosen)
                    )
                except PortfolioNotFound:
                    return HTMLResponse(_nothing_saved())

            # --- the modeled estimate, for a historical window only.
            #
            # A shock has a size and no duration and a stress changes risk and
            # never return, so neither has a market move to carry to anything.
            #
            # Additive, and caught for the same reason the comparison below is:
            # this is an estimate offered beside the replay, and the replay's own
            # figures do not depend on it. Losing the estimate must not lose the
            # refusal it sits under -- which is the more important of the two.
            chosen_method = _method(method)
            if (
                mode == "historical"
                and definition is not None
                and chosen_method == "modeled"
            ):
                try:
                    payload["modeled_stress"] = modeled_stress(
                        conn, definition, chosen
                    ).as_dict()
                except PortfolioNotFound:
                    return HTMLResponse(_nothing_saved())
                except Exception:  # noqa: BLE001 - one section, never the screen
                    log.exception(
                        "modeled stress failed for %s over %s",
                        chosen,
                        definition.key,
                    )
                    # **Said, not swallowed.** Leaving the key unset renders
                    # nothing at all, and a reader cannot tell a section that
                    # crashed from one that does not apply to this scenario.
                    # This codebase draws that distinction everywhere else --
                    # `ScoreStatus.ERROR` against `RISK_UNAVAILABLE`, a failed
                    # refresh against an absent one -- and it matters most here,
                    # where the missing section is the answer to the refusal
                    # printed directly above it.
                    # **It carries a CODE and its own scenario.** Without
                    # them this block fell through the refusal branch with
                    # an empty reason and a table reading "Scenario -- /
                    # Window -- to -- / Driver none resolved": a crash
                    # rendered as an absence, asserting three things nobody
                    # had looked up. This is the likeliest production
                    # failure and the one the codes exist for.
                    failed_window = definition.window
                    payload["modeled_stress"] = {
                        "status": "error",
                        "chart_withheld_code": (
                            modeled.StressWithheld.MODELED_STRESS_FAILED.value
                        ),
                        "scenario_name": (
                            failed_window.name
                            if failed_window
                            else definition.key
                        ),
                        "start": (
                            failed_window.start.isoformat()
                            if failed_window
                            else None
                        ),
                        "end": (
                            failed_window.end.isoformat()
                            if failed_window
                            else None
                        ),
                        "note": (
                            "The modeled estimate could not be built for this "
                            "book over this window. This is a failure rather "
                            "than a finding: it says nothing about how this "
                            "portfolio would have behaved."
                        ),
                    }

            # --- the benchmark comparison, for a historical replay only.
            #
            # A shock has a size and no duration and a stress changes risk and
            # never return, so neither is asked for one -- `replay_comparison`
            # would refuse them by name anyway, and not calling it keeps a
            # refusal off a screen that has nothing to do with it.
            comparison: dict[str, Any] = {}
            offered: list[dict[str, Any]] = []
            # **Only for the method that draws it.** This replays the model and
            # every selected benchmark through the scenario engine and asks the
            # registry which benchmarks are available -- real work, and under
            # Modeled Historical Stress its entire output was discarded, because
            # that method draws its own path now. Not computing it is the one
            # performance change in this pass and it follows from the rendering
            # decision rather than standing on its own.
            if (
                mode == "historical"
                and definition is not None
                and chosen_method == "strict"
            ):
                offered = [
                    {"key": item.definition.key, "name": item.definition.name}
                    for item in benchmark_store.availability(
                        conn, benchmark_store.list_benchmarks(conn)
                    )
                    if item.available
                ]
                try:
                    comparison = replay_comparison(
                        conn, definition, chosen, benchmarks=benchmark
                    )
                except Exception as exc:  # noqa: BLE001 - never the whole screen
                    # The comparison is additive. The scenario's own figures and
                    # its per-security detail are computed above and do not
                    # depend on it, so losing the chart must not lose the screen.
                    #
                    # WITH THE TRACEBACK, AND WITH WHAT WAS BEING BUILT.
                    #
                    # This logged `%s` of the exception and nothing else, which
                    # is how a `TypeError: 'Query' object is not iterable` --
                    # raised on the first line of `replay_comparison`, on every
                    # workspace request, for a year -- left no evidence anywhere
                    # except the words "(TypeError)" rendered into the sentence
                    # below. Reasoning from a type name produces plausible
                    # candidates and every one of them was wrong; the fault was
                    # a missing parameter one frame above the engine.
                    #
                    # What is caught is deliberately unchanged. Narrowing it
                    # would put the scenario's own figures behind the chart's
                    # reliability, which is the coupling this handler exists to
                    # break. What changes is that the next one is diagnosable.
                    # `%r` of the value itself, never `list(benchmark)`: the
                    # failure this handler was blind to was *caused* by that
                    # value not being iterable, so a log line that iterates it
                    # would raise inside the except block and turn a contained
                    # failure into a 500. A repr always succeeds, and in that
                    # case it is also the single most useful thing on the line.
                    log.exception(
                        "scenarios: comparison failed for model=%s scenario=%s "
                        "benchmarks=%r",
                        chosen,
                        definition.key,
                        benchmark,
                    )
                    comparison = {
                        "refused": (
                            f"The comparison could not be built "
                            f"({type(exc).__name__}). Everything below is "
                            f"unaffected."
                        ),
                        "subjects": [],
                        "drawn": 0,
                    }

            return HTMLResponse(
                _render(
                    payload,
                    catalogue_data,
                    chosen,
                    mode,
                    saved,
                    tickers,
                    entered,
                    problems,
                    scenario or "",
                    comparison=comparison,
                    offered=offered,
                    method=chosen_method,
                )
            )
    except Exception as exc:  # noqa: BLE001
        if _is_database_failure(exc):
            return HTMLResponse(
                d.database_down(str(exc), title="Scenarios", section_key=SECTION)
            )
        log.exception("scenarios screen failed")
        raise


def _render(
    payload: dict[str, Any],
    catalogue_data: dict[str, Any],
    portfolio_id: str,
    mode: str,
    saved: list[dict[str, Any]],
    tickers: list[str],
    entered: dict[str, str],
    problems: list[str],
    chosen_scenario: str,
    comparison: dict[str, Any] | None = None,
    offered: Sequence[Mapping[str, Any]] = (),
    method: str = DEFAULT_METHOD,
) -> str:
    subtitles = {
        "historical": (
            "how this book would be estimated to behave in conditions like a "
            "measured crisis, or what this composition actually returned through "
            "one"
        ),
        "shock": "what happens if named holdings move by an assumed amount",
        "stress": "what happens to risk if volatility rises or diversification fails",
    }
    body = d.page_head(
        "Scenarios",
        sub=subtitles[mode],
        strip=_context(payload) if payload else "",
        actions=_selector(saved, portfolio_id, mode),
    )
    body += _tabs(mode, portfolio_id)

    body += "".join(
        d.callout(esc(p), tone="warn", icon_name="alert") for p in problems
    )

    if mode == "historical":
        picked = chosen_scenario or (
            catalogue_data["scenarios"][0]["key"]
            if catalogue_data.get("scenarios")
            else ""
        )
        keep = (comparison or {}).get("requested_benchmarks") or []
        body += _historical_form(
            catalogue_data,
            portfolio_id,
            picked,
            benchmarks=keep,
            method=method,
        )
        # **Which question, before the answer.** A reader has to know whether
        # they are looking at what these securities did or at what this book
        # would be estimated to do, and the distinction is not one a figure can
        # carry on its own.
        body += _method_control(portfolio_id, picked, method, keep)
        # **Where the method links land.** Switching method is a full page load,
        # so without a target a reader is returned to the top of the document
        # and has to find what changed. `tabindex="-1"` makes it focusable by
        # the fragment without putting it in the tab order; it carries no text,
        # because it names the sections after it rather than being one.
        body += '<div id="scenario-result" tabindex="-1"></div>'
        # **The comparison comes first, and the order is the point.**
        #
        # §10 of the brief sets the structure: scenario definition, then model
        # against benchmark, then the summary, then the security-level detail.
        # The comparison answers "how did this do against the market", which is
        # the question a reader arrives with; the per-security contribution table
        # answers "which holdings caused it", which is the question they ask
        # second. Neither replaces the other and both are still here.
        # **The observed-replay comparison belongs to the replay, and that is
        # the whole of the defect this release exists to fix.**
        #
        # It was rendered under both methods. Its subject panel names a model it
        # cannot replay -- "replay unavailable", the gross coverage, the
        # holdings that had not yet listed -- which is correct, is the honest
        # answer to the question that chart asks, and was the FIRST and largest
        # thing a reader saw after choosing Modeled Historical Stress. The
        # estimate, which answers the question they had actually asked, sat
        # below it. Production reported the screen as still showing the old
        # refusal, and it was: the refusal was simply above the answer.
        #
        # So each method now shows its own chart. Strict replay keeps this one,
        # unchanged, including every word of its refusal. Modeled stress draws
        # the modeled path, which is the estimate itself rather than evidence
        # standing in for it -- it did not have one to draw when this branch was
        # written, and now it does.
        if (
            method == "strict"
            and comparison
            and (comparison.get("subjects") or comparison.get("refused"))
        ):
            body += _comparison(
                comparison, portfolio_id, chosen_scenario or "", offered, method
            )
        # **One method answers at a time, and the other is one click away.**
        #
        # Both used to render, the replay first and the estimate under it -- so
        # a modern book opened on a refusal, scrolled past a coverage table
        # explaining why there was no figure, and found the figure below it.
        # The replay's refusal is correct and is not weakened by any of this;
        # what changed is that it is no longer the only thing a book holding
        # 2024 listings is offered.
        #
        # Neither path can reach the other's numbers: a strict replay renders
        # `payload["replay"]` and a modeled stress renders
        # `payload["modeled_stress"]`, the pipeline builds only the one that was
        # asked for, and the two are different types with no field in common
        # that a figure could cross through.
        if method == "strict":
            if payload.get("replay"):
                body += _replay(payload["replay"], payload.get("definition") or {})
        else:
            body += _modeled_stress(payload.get("modeled_stress"))
    elif mode == "shock":
        body += _shock_form(portfolio_id, tickers, entered, problems)
        if payload.get("shock"):
            body += _shock(payload["shock"], payload.get("definition") or {})
        else:
            body += d.section(
                d.empty(
                    "Nothing moved yet",
                    "<p>Enter a percentage move for one or more holdings above. "
                    "Leave the rest blank and they stay where they are, unless you "
                    "ask the model to estimate them.</p>",
                ),
                heading="Immediate impact",
            )
    else:
        body += _stress_form(portfolio_id, entered)
        if payload.get("stress"):
            body += _stress(payload["stress"])

    if payload:
        body += _methodology(payload)

    return d.page(
        body,
        title="Scenarios",
        section=SECTION,
        # `chart.js` is the crosshair and the scrubber's readout, and nothing
        # else: both axes, every line and the full table are already in this
        # response. It bails immediately when its elements are absent, so
        # shipping it on the shock and stress modes -- which draw no chart -- is
        # harmless, following the pattern `risk.js` established.
        scripts=("js/scenarios.js", "js/chart.js"),
    )

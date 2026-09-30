"""The model cockpit: one screen that answers a portfolio in about ten seconds.

Presentation only. Every figure arrives as a `cockpit.Reading` from
`pipeline.cockpit`, already carrying its evidence, source, window and coverage,
and this module's whole job is to draw it and to draw an absence differently from
a zero.

**The composition.** The screen has one focal object and everything else is
subordinate to it. That object is the risk score drawn *as a position on the
1-99 scale* rather than as a number in a box: the score and the anchors and the
probable range are one picture, because they are one measurement read three ways.
A big number over a small label with three supporting stats beside it is the
template this deliberately is not — it would have made the score look like a
verdict rather than a reading off a ruler.

Below it the density rises as the reader goes down: a four-figure band, then the
holdings with one switchable column, then allocation, then stress. Nothing is a
grid of same-sized cards except the stress strip, where four scenarios genuinely
are four comparable things and the brief asked for cards.

**Motion.** One authored moment: the scale's fill sweeps to the score once, on
load, as a `scaleX` transform from an origin at the left. It exists because it
says "this is a position on a scale" in a way a static mark does not. Everything
else is colour-only feedback at `--d-fast`. Opening a model is a several-times-a-
day action, so there is no page transition, no staggered entrance on the holdings
rows, and no counting-up numbers: a number animating toward its value is a wrong
number displayed on purpose.

**Progressive disclosure.** The deeper sections are native `<details>`, so they
work with scripting off and cost no layout animation. What they contain is a
summary and a route into the Phase 2-8 screen that owns the subject. This screen
deliberately does not reproduce the comparison table, the correlation matrix or
the look-through table: those exist, they are better where they are, and a second
copy is how two screens come to disagree.
"""

from __future__ import annotations

from typing import Sequence

from ramos.alignment import modelscale
from ramos.alignment.portfolio import ScoreStatus
from ramos import palette
from ramos.api import charts
from ramos.api import design as d
from ramos.deliverables import format as fmt
from ramos.api import workspace
from ramos.api.design import esc, icon
from ramos.cockpit import columns as column_catalogue
from ramos.cockpit import scale as scale_model
from ramos.cockpit.assumptions import AssumptionBasis, assumptions_for
from ramos.cockpit.recovery import Recovery, RecoveryKind
from ramos.cockpit.types import Reading, ReadingStatus
from ramos.deliverables import format as fmt
from ramos.pipeline.cockpit import QUICK_STATS, Cockpit, StressCard

#: How an unavailable reading explains itself in one word, before the sentence.
_STATUS_WORD = {
    ReadingStatus.UNAVAILABLE: "Not available",
    ReadingStatus.NOT_APPLICABLE: "Not applicable",
    ReadingStatus.FAILED: "Could not be computed",
}


# ==================================================================== figures


def _format(reading: Reading) -> str:
    """A reading's value in its own units. `DASH` never stands in for a number."""
    value = reading.value
    if value is None:
        return d.DASH
    if reading.unit == "text":
        return esc(str(value))
    if reading.unit == "score":
        return d.count(value)
    if reading.unit == "count":
        return d.decimal(value, 1)
    if reading.unit == "ratio":
        return d.ratio(value)
    if reading.unit == "money":
        return d.money(value)
    if reading.unit in ("days", "months", "years"):
        return d.decimal(value, 1)
    return d.pct(value)


def _tone(reading: Reading) -> str:
    """Only ever tone a figure whose sign carries meaning.

    A dividend yield is not good news for being large and a volatility is not bad
    news for being small, so most readings here are untoned. A drawdown and a
    return are signed quantities a reader reads directionally, and those are the
    two that get colour.
    """
    if reading.key not in ("max_drawdown", "annualized_return"):
        return ""
    if not isinstance(reading.value, (int, float)):
        return ""
    return fmt.tone_of(float(reading.value))


def status_word(status: object) -> str:
    """The words a reader sees when a figure has no value.

    Public because Stats needs the same vocabulary. It renders its own exposure
    figures rather than going through `reading_figure` -- an exposure is a
    distribution with a coverage bar, not a figure in a band -- and a second
    mapping of the same statuses is how one screen comes to say "Not available"
    where another says "Could not be computed" about the identical reading.
    """
    return _STATUS_WORD.get(status, "Not available")


def _reading_figure(reading: Reading, *, lead: bool = False) -> str:
    """One reading as a figure, with its evidence and coverage under it.

    An unavailable reading renders its reason where its value would have been,
    which is the point: a dash on its own is indistinguishable from a zero that
    happens to be small, and both are indistinguishable from a bug.
    """
    if not reading.available:
        # No evidence chip here. The chip for an absent reading rendered "Not
        # available" beside a value that already said "Not applicable", so the
        # cell contradicted itself. The status word is the statement; the reason
        # under it is the detail.
        word = status_word(reading.status)
        return d.figure(
            reading.label,
            f'<span class="figure-absent">{esc(word)}</span>',
            note="",
            sub=f'<p class="figure-why">{esc(reading.note)}</p>',
            lead=lead,
        )

    sub = d.evidence_chip(reading.evidence.value)
    if reading.coverage is not None:
        sub += d.coverage(reading.coverage)
    # The figure's own time basis, under the figure.
    #
    # `Reading` has carried `window` and `as_of` since the cockpit was built and
    # no screen rendered either, so every quick stat on this page was a number
    # with no discoverable period. The band around them says nothing about time
    # either, which is how "Realized volatility 18.7%" came to sit on a screen
    # with no answer to "over what?".
    #
    # A window if the figure has one, otherwise its as-of. Never both: a figure
    # measured over a span already says when it ends, and printing a second date
    # beside it invites a reader to treat the span as something else.
    stated = reading.window or (
        fmt.window_phrase(as_of=reading.as_of) if reading.as_of else ""
    )
    if stated:
        sub += f'<p class="figure-when prov">{esc(stated)}</p>'
    return d.figure(
        reading.label,
        _format(reading),
        tone=_tone(reading),
        sub=sub,
        lead=lead,
    )


# ============================================================== the focal object


def _scale_axis(anchors: Sequence[scale_model.Anchor]) -> str:
    """The 1-99 axis: every anchor a tick, four of them labelled."""
    ticks = []
    for anchor in anchors:
        cls = "rs-tick major" if anchor.major else "rs-tick"
        label = (
            f'<span class="rs-tick-l">{esc(anchor.label)}</span>'
            f'<span class="rs-tick-n u-num">{d.count(anchor.score)}</span>'
            if anchor.major
            else ""
        )
        ticks.append(
            f'<span class="{cls}" style="left:{anchor.offset:.3f}%">{label}</span>'
        )
    return f'<div class="rs-axis">{"".join(ticks)}</div>'


def _model_alignment(cockpit: Cockpit, *, wrapped: bool = True) -> str:
    """The model's Risk Score Range, on the questionnaire's own 0-32 axis.

    A SEPARATE section from `_risk_scale`, and separately named, because §21 of
    the specification is right: two user-facing fields both called "Ramos Risk
    Score" on incompatible scales is how an advisor reads 47 as a number
    between 8 and 32. This one always prints its denominator.

    **RC15 CHANGED WHAT THIS IS, AND THE SECTION SHRANK BECAUSE OF IT.** It
    used to render a measured score with its history state, its observation
    count, its coverage and a paragraph explaining the 95% six-month decline
    ladder the figure came off. None of that survives, because none of it is
    true of the figure any more: a portfolio manager types this range and no
    estimator contributes to it. Keeping the History and Observations figures
    beside it would have been the section asserting an evidential basis that
    does not exist -- the most expensive kind of leftover, because it reads as
    rigour.

    What is gone is not lost. `modelrisk.score` still measures this book on
    this axis and `pipeline.modelrisk.for_portfolio` still calls it; that
    figure carries exactly the history, coverage and volatility this section
    used to print, and it is the thing to surface if the firm ever wants "is
    this book running at its assigned range" on a screen. It is a different
    question from "what is this model classified as", which is what a PM
    assigns and what this draws.
    """
    payload = cockpit.model_risk
    if not payload:
        return ""

    label = payload.get("risk_score_label")
    if not label:
        # WHICH absence, in the meta as well as in the callout. "not set" is
        # true of a model nobody has classified and FALSE of one whose read
        # failed -- somebody did set that one, and the screen could not read
        # it. The two list screens already distinguish them by word
        # (`Not classified` against `Score failed`); this section said "not
        # set" for both and left the distinction to the prose underneath.
        failed = payload.get("status") == ScoreStatus.ERROR.value
        return _section(wrapped)(
            d.callout(f"<p>{esc(payload.get('note') or '')}</p>", tone="warn"),
            heading="Risk Score",
            meta="could not be read" if failed else "not set",
        )

    method = (
        "<p>This range is a <strong>classification a portfolio manager "
        "assigned to this model</strong>. Ramos does not calculate it and "
        "does not infer it -- not from the model's name, its holdings, its "
        "measured volatility, its Sharpe ratio or any Bloomberg field. It "
        "does not move when the book does.</p>"
        "<p>It is not the per-holding Beta, Standard Deviation, R-Squared or "
        "Sharpe Ratio shown elsewhere. Those are Bloomberg readings of "
        "individual securities; this is a statement about the model.</p>"
        f"<p>The axis is the client questionnaire's own: eight questions "
        f"scoring one to four apiece, so {modelscale.RANGE_MAX} is its top. A "
        "model may be placed below the questionnaire's own floor of "
        f"{int(modelscale.SCORE_MIN)}, because a cash or short-duration sleeve "
        "sits below anything that instrument can express about a person.</p>"
    )

    return _section(wrapped)(
        d.figures(
            [
                d.figure(
                    "Risk Score",
                    f'<span class="u-num">{esc(label)}</span>'
                    f'<span class="rs-of"> / '
                    f'{int(payload.get("scale_max") or modelscale.RANGE_MAX)}</span>',
                    lead=True,
                ),
                d.figure("Assigned by", "Portfolio manager"),
            ]
        )
        + d.disclosure("What this is", method),
        heading="Risk Score",
        meta="set by a portfolio manager",
    )


def _risk_scale(cockpit: Cockpit, *, wrapped: bool = True) -> str:
    """The score, the scale it is a position on, and the range it implies.

    Built as one object. The alternative was a score card beside a range card,
    which is two readings of one quantity presented as two facts.
    """
    score = cockpit.reading("risk_score")
    band_range = cockpit.reading("probable_range")
    if score is None:
        return ""

    chip = d.evidence_chip(score.evidence.value)

    if not score.available:
        return _section(wrapped)(
            d.callout(
                f"<p>{esc(score.note)}</p>",
                tone="warn",
                icon_name="alert",
            ),
            heading="Ramos Risk Score",
            meta="not available",
        )

    value = int(float(score.value)) if isinstance(score.value, (int, float)) else 0
    offset = scale_model.position(value)
    band_label = cockpit.score_band_label or ""

    head = (
        f'<div class="rs-head"><span class="rs-v u-num">{d.count(value)}</span>'
        f'<span class="rs-of">of 99</span>'
        + (f'<span class="rs-band">{esc(band_label)}</span>' if band_label else "")
        + f'<span class="rs-chip">{chip}</span></div>'
    )

    track = (
        '<div class="rs-track">'
        f'<span class="rs-fill" style="--to:{offset / 100:.5f}"></span>'
        f'<span class="rs-mark" style="left:{offset:.3f}%"></span>'
        "</div>"
    )

    axis = _scale_axis(cockpit.anchors)

    if band_range is not None and band_range.available and isinstance(
        band_range.value, (int, float)
    ):
        magnitude = abs(float(band_range.value))
        span = (
            '<div class="rs-range">'
            f'<span class="rs-range-k">{esc(band_range.label)}</span>'
            '<div class="rs-range-bar">'
            '<span class="rs-range-fill"></span>'
            '<span class="rs-range-zero"></span>'
            "</div>"
            '<div class="rs-range-ends">'
            f'<span class="u-num u-neg">{d.signed_pct(-magnitude, 1)}</span>'
            '<span class="rs-range-mid">no change</span>'
            f'<span class="u-num u-pos">{d.signed_pct(magnitude, 1)}</span>'
            "</div>"
            f'<p class="note">Over six months, in the worse one case in twenty, '
            f"this book could fall about {esc(d.pct(magnitude, 1))}. The range is "
            "drawn symmetrically because the model assumes no drift: it says how "
            "far this book could move, not which way. Nothing in this system holds "
            "an expected return, so an asymmetric range would be an invention.</p>"
            "</div>"
        )
    elif band_range is not None:
        span = f'<p class="note">{esc(band_range.note)}</p>'
    else:
        span = ""

    return _section(wrapped)(
        f'<div class="riskscale">{head}{track}{axis}{span}</div>'
        + _score_disclosure(cockpit, score),
        heading="Ramos Risk Score",
        meta=esc(score.window),
    )


def _score_disclosure(cockpit: Cockpit, score: Reading) -> str:
    """The whole method, including what was considered and set aside.

    Phase 5 already separates caveats from confidence limits, and the two are
    shown as two lists because they answer different questions: one is how
    complete the picture is, the other is how much the number itself can be
    relied on.
    """
    rows: list[tuple[str, str]] = [
        ("Method", score.method),
        ("Source", score.source),
        ("Estimation window", score.window or d.DASH),
        ("Observations", d.count(cockpit.risk_observations)),
        ("As of", d.day(cockpit.as_of)),
        ("Base score, from the range alone", d.count(cockpit.score_base)),
        ("Adjustments", d.signed_decimal(cockpit.score_adjustment, 1) + " points"),
        ("Risk model fingerprint", cockpit.risk_config_hash[:16] or d.DASH),
    ]
    table = d.table(
        "",
        "".join(
            # Escaped, though every value here is currently either a
            # hand-authored constant or formatter output. The neighbouring quality
            # table escapes its cell, and an inconsistency between two adjacent
            # tables is how the unescaped one later acquires a vendor note.
            f'<tr><th scope="row">{esc(k)}</th><td>{esc(v)}</td></tr>'
            for k, v in rows
        ),
        kv=True,
        caption="How the Ramos Risk Score is produced",
    )

    components = ""
    if cockpit.score_components:
        items = []
        for component in cockpit.score_components:
            label = esc(str(component.get("label") or component.get("key") or ""))
            points = component.get("points")
            included = bool(component.get("included"))
            explanation = esc(str(component.get("explanation") or component.get("reason") or ""))
            mark = (
                d.signed_decimal(points, 1)
                if included and isinstance(points, (int, float))
                else "not counted"
            )
            items.append(
                f"<li><b>{label}</b> <span class=\"u-num\">{mark}</span>"
                f"<span>{explanation}</span></li>"
            )
        components = f'<ul class="findings">{"".join(items)}</ul>'

    excluded = ""
    if cockpit.score_excluded:
        items = []
        for component in cockpit.score_excluded:
            label = esc(str(component.get("label") or component.get("key") or ""))
            why = esc(str(component.get("reason") or component.get("explanation") or ""))
            items.append(f"<li><b>{label}</b><span>{why}</span></li>")
        excluded = (
            "<h3>Considered and set aside</h3>"
            f'<ul class="findings">{"".join(items)}</ul>'
        )

    caveats = ""
    if cockpit.score_caveats:
        caveats = "<h3>What this score does not tell you</h3>" + "".join(
            f"<p>{esc(c)}</p>" for c in cockpit.score_caveats
        )
    limits = ""
    if cockpit.score_limits:
        limits = "<h3>What limits its reliability</h3>" + "".join(
            f"<p>{esc(c)}</p>" for c in cockpit.score_limits
        )

    naming = (
        "<p>This is the Ramos Risk Score. It is this system's own model and it is "
        "not, and does not reproduce, any other product's risk number: the scale, "
        "the anchors, the downside statistic and the adjustments are all defined "
        "in this codebase and documented in "
        "<code>docs/alignment-methodology.md</code>.</p>"
    )

    return d.disclosure(
        "How this score is produced",
        table + components + excluded + caveats + limits + naming,
    )


# ================================================================= assumptions


def _assumption_bar(cockpit: Cockpit, *, trading_days: int) -> str:
    """The market-assumption selector, and what it governs, stated plainly."""
    catalogue = assumptions_for(trading_days)
    selected = next(
        (a for a in catalogue if a.key == cockpit.assumption_key), catalogue[0]
    )
    items = [
        (
            _href(cockpit, assumption=item.key),
            item.label,
            item.key == cockpit.assumption_key,
        )
        for item in catalogue
    ]
    control = d.segmented(items, label="Market assumption", wrap=True)

    basis_word = (
        "measured from stored closes"
        if selected.basis is AssumptionBasis.REALIZED
        else "priced by the options market"
    )
    detail = (
        f'<p class="note"><b>{esc(selected.label)}.</b> {esc(selected.summary)} '
        f"Volatility is {esc(basis_word)}. {esc(selected.rationale)}</p>"
        '<p class="note">This assumption sets the sample the risk model is '
        "estimated on, so it moves the score, the probable range and the risk "
        "column in the holdings panel. The trailing return and realized "
        "volatility below keep the full stored window, which is the sample they "
        "are honest over, and each figure states its own.</p>"
    )
    return d.section(control + detail, heading="Market assumptions")


def _href(cockpit: Cockpit, *, assumption: str | None = None, column: str | None = None) -> str:
    """A link back to this screen with one selection changed and the rest kept."""
    params = []
    chosen_assumption = assumption if assumption is not None else cockpit.assumption_key
    chosen_column = column if column is not None else cockpit.column_key
    if chosen_assumption:
        params.append(f"assumption={chosen_assumption}")
    if chosen_column:
        params.append(f"metric={chosen_column}")
    base = workspace.href(cockpit.model_id, "")
    return f"{base}?{'&'.join(params)}" if params else base


# =================================================================== holdings


def _holdings(cockpit: Cockpit) -> str:
    """The holdings, with one switchable contextual column."""
    column = column_catalogue.column(cockpit.column_key)
    if not cockpit.rows:
        return d.section(
            d.empty(
                "This model has no holdings yet",
                "<p>A model needs at least one position before anything can be "
                "measured about it.</p>",
                actions=(
                    f'<a class="btn primary" '
                    f'href="{workspace.href(cockpit.model_id, "/holdings")}">'
                    "Add holdings</a>"
                ),
            ),
            heading="Holdings",
        )

    control = d.segmented(
        [
            (_href(cockpit, column=item.key), item.short, item.key == cockpit.column_key)
            for item in column_catalogue.COLUMNS
        ],
        label="Contextual metric",
        wrap=True,
    )

    # `data-sort` per column, not just `sortable=True` on the table. The shared
    # JS builds its sort buttons from these attributes, so without them the table
    # carried the flag and did nothing -- silently, with nothing to fail.
    head = (
        '<tr><th scope="col" data-sort="text">Ticker</th>'
        '<th scope="col" data-sort="text">Security</th>'
        f'<th scope="col" class="num" data-sort="num">{esc(column.label)}</th></tr>'
    )
    body = []
    for row in cockpit.rows:
        if row.metric is None:
            cell = f'<td class="num">{d.absent(row.metric_note)}</td>'
        elif column.unit == "fraction":
            shown = d.signed_pct(row.metric, 2) if column.signed else d.pct(row.metric, 2)
            cell = f'<td class="num u-num">{shown}</td>'
        else:
            cell = f'<td class="num u-num">{d.decimal(row.metric, 2)}</td>'
        body.append(
            f'<tr><td class="tick">{esc(row.ticker)}</td>'
            f'<td class="name">{esc(d.title_case(row.name) if row.name else row.ticker)}</td>'
            f"{cell}</tr>"
        )

    table = d.table(
        head,
        "".join(body),
        caption=f"Holdings with {column.label.lower()}",
        sortable=True,
    )
    note = (
        f'<p class="note">{d.evidence_chip(column.evidence.value)} '
        f"<b>{esc(column.label)}.</b> {esc(column.method)} "
        f"Read from {esc(column.source)}.</p>"
    )
    deeper = (
        f'<a class="linkish" href="{workspace.href(cockpit.model_id, "/holdings")}">'
        f'Edit in the full builder {icon("chevron-right", cls="icon-sm")}</a>'
    )
    return d.section(
        control + table + note + deeper,
        heading="Holdings",
        meta=f"{d.count(len(cockpit.rows))} positions",
    )


# ================================================================= allocation


def _allocation(cockpit: Cockpit) -> str:
    """Sector and asset-type mix, with the fund problem stated rather than hidden."""
    if not cockpit.sectors:
        return ""
    # `pct`, not `signed_pct`. A review flagged this as a colour-only cue for a
    # short sector, on the reasoning that `pct` emits no sign. It emits the minus:
    # Python's format spec suppresses only the plus, so `pct(-0.04)` is already
    # "-4.0%" and the red bar has a signed number beside it. `signed_pct` would
    # add a redundant plus to every row of a long-only book.
    sector_bars = d.bars(
        [(label, weight, d.pct(weight, 1)) for label, weight in cockpit.sectors]
    )
    type_bars = d.bars(
        [
            (d.humanize(label), weight, d.pct(weight, 1))
            for label, weight in cockpit.asset_types
        ]
    )

    unclassified = next(
        (weight for label, weight in cockpit.sectors if label == "Unclassified"), 0.0
    )
    caveat = ""
    if unclassified > 0.0:
        caveat = (
            # Narrowed for the same reason as the Stats note beside it: a
            # fund the firm has classified no longer lands here, so naming
            # funds as THE cause would describe a bucket this one may not be.
            f'<p class="note">{esc(d.pct(unclassified, 1))} of this book has no '
            "sector on record. Where that is a fund, its sector is the sector of "
            "what it holds, and resolving that is what the look-through table on "
            "the Risk screen does; it is left unresolved here rather than spread "
            "across the sectors a fund happens to disclose.</p>"
        )

    deeper = (
        f'<a class="linkish" href="{workspace.href(cockpit.model_id, "/risk")}">'
        f'Look through the funds, and the risk each sector carries '
        f'{icon("chevron-right", cls="icon-sm")}</a>'
    )
    return d.section(
        '<h3 class="u-label">By sector</h3>'
        + sector_bars
        + caveat
        + '<h3 class="u-label">By asset type</h3>'
        + type_bars
        + deeper,
        heading="Allocation",
    )


# ==================================================================== quality


def _quality(cockpit: Cockpit) -> str:
    """The components of quality, and the reason there is no single grade."""
    if not cockpit.quality:
        return ""
    rows = []
    for reading in cockpit.quality:
        value = _format(reading) if reading.available else d.absent(reading.note)
        rows.append(
            f'<div class="stat"><span class="stat-k">{esc(reading.label)}</span>'
            f'<span class="stat-v u-num">{value}</span></div>'
        )
    detail = "".join(
        f'<tr><th scope="row">{esc(r.label)}</th><td>{esc(r.method or r.note)}</td></tr>'
        for r in cockpit.quality
    )
    why = (
        "<p>These are shown as four figures and not combined into a single grade. "
        "Any grade would need a weighting of a Sharpe ratio against a "
        "diversification ratio against a fee, and nothing in this system supplies "
        "one: the weights would be this screen's opinion, presented in the same "
        "typeface as a measurement. The components are the honest version, and "
        "<code>docs/model-cockpit-data-lineage.md</code> records exactly what "
        "calibration a defensible composite would need.</p>"
    )
    return d.section(
        f'<div class="stat-row">{"".join(rows)}</div>'
        + d.disclosure(
            "How each of these is measured, and why there is no single grade",
            d.table("", detail, kv=True, caption="Quality components") + why,
        ),
        heading="Quality",
    )


# ============================================================== risk and reward


def _section(wrapped: bool):
    """`d.section` when this block owns its heading, a bare passthrough when not.

    The Stats screen renders the risk/reward plot inside a section it has already
    opened, with its own heading and its own note. Handing it a second, complete
    section produced two `<h2>Risk and reward</h2>` elements nested one inside the
    other. This lets the caller say which of them owns the frame.
    """

    def wrap(body: str, **kwargs: object) -> str:
        if wrapped:
            return d.section(body, **kwargs)  # type: ignore[arg-type]
        return body

    return wrap


def _tone_style(tones: dict[str, str], ticker: str) -> str:
    """One swatch's inline colour, or nothing at all.

    Built outside the f-string it lands in, and omitted entirely when there is
    no tone -- `style="--sc-tone:"` is valid CSS that declares nothing, so it
    reads to anyone auditing the markup as a colour that failed rather than as a
    holding that was never given one.
    """
    tone = tones.get(ticker, "")
    return f' style="--sc-tone:{tone}"' if tone else ""


def _scatter(cockpit: Cockpit, *, wrapped: bool = True) -> str:
    """Risk against reward per holding: two figures, ONE window, two real axes.

    **What this replaced, and why it had to be rebuilt rather than restyled.**
    The old plot took its x from Phase 4's standalone volatility over the
    assumption's lookback and its y from Phase 2's own return over the whole
    stored history -- two different periods, plotted against each other. It
    disclosed that in a note, and the note on this screen and the note on the
    Stats screen describing the same plot did not agree about what the y axis
    even was, so on every render one of them was wrong. It was also drawn in a
    100x40 box with `preserveAspectRatio="none"`, which stretches, with no axes,
    no ticks, no labels and no legend, in a single colour, collapsed by default.

    Both axes now come off one `RiskState` -- `pipeline.cockpit._scatter` reads
    the volatility from the covariance that state carries and the return from
    the very column that covariance was estimated from -- so there is one window
    and `cockpit.scatter_basis` is it. The note that used to apologise for two
    windows is gone, because there are not two.
    """
    points = list(cockpit.scatter)
    dropped = list(cockpit.scatter_excluded)
    basis = cockpit.scatter_basis
    if len(points) < 2:
        if not dropped:
            return ""
        # The section used to disappear here without a word. A missing section is
        # harder to notice than a missing number, so it says so instead.
        return _section(wrapped)(
            d.callout(
                "<p>This plot needs a volatility and a return for at least two "
                "holdings. "
                f"{esc(', '.join(dropped))} could not be placed, so there is not "
                "enough to draw.</p>",
                icon_name="info",
            ),
            heading="Risk and reward",
            meta=d.provenance(basis),
        )

    # Ranked from the whole book so this plot and the diversification diagram
    # give one holding one colour. Ranking the plotted points alone put a
    # holding at a different position on each surface -- see `_segment_tones`.
    book = dict(getattr(cockpit, "weights", {}) or {})
    if not book:
        book = {
            str(p["ticker"]): float(p["weight"])
            for p in points
            if p.get("weight") is not None
        }
    tones = palette.security_tones(palette.rank(book))
    window_text = fmt.window_phrase(
        label=getattr(basis, "requested_label", "") if basis else "",
        start=getattr(basis, "start", None) if basis else None,
        end=getattr(basis, "end", None) if basis else None,
        observations=getattr(basis, "observations", 0) if basis else 0,
    )
    chart = charts.scatter_chart(
        points,
        id="risk-reward",
        x_label="Annualized volatility",
        y_label="Cumulative total return",
        window_text=window_text,
        caption=(
            "Each bubble is one holding. Further right is more volatile, higher "
            "is more return, and the bubble's area is its weight in the book."
        ),
        tones=tones,
    )

    rows = "".join(
        f'<tr><td class="tick"><span class="sc-key" aria-hidden="true"'
        f'{_tone_style(tones, str(p["ticker"]))}></span>'
        f'{esc(str(p["ticker"]))}</td>'
        f'<td class="num u-num">{d.pct(p["risk"], 1)}</td>'
        f'<td class="num u-num">{d.signed_pct(p["reward"], 1)}</td>'
        f'<td class="num u-num">'
        f'{d.pct(p["weight"]) if p["weight"] is not None else d.DASH}</td></tr>'
        for p in sorted(points, key=lambda p: -p["risk"])
    )
    table = d.table(
        '<tr><th scope="col">Ticker</th><th scope="col" class="num">Volatility</th>'
        '<th scope="col" class="num">Total return</th>'
        '<th scope="col" class="num">Weight</th></tr>',
        rows,
        caption="Risk and reward per holding",
    )
    missing = (
        f'<p class="note">Not shown: {esc(", ".join(dropped))}. Each is missing '
        "either a modelled volatility or a return over this window, and a "
        "holding with one axis and not the other cannot be placed. It is named "
        "here rather than drawn at zero, which would put it on the axis looking "
        "like the safest thing in the book.</p>"
        if dropped
        else ""
    )
    repeated = (
        '<p class="note">More holdings than the palette has validated colours, '
        "so a hue repeats. Every bubble is labelled and every holding is in the "
        "table, which is what identifies them.</p>"
        if palette.repeats(len(points))
        else ""
    )
    note = (
        '<p class="note">Volatility is Phase 4 standalone annualized volatility '
        "and return is each holding's own compounded total return. Both are "
        "measured over the same sessions -- the window stated above -- because "
        "both are read from the one return series the covariance was estimated "
        "from. No ratio is formed between them: no engine here publishes one, "
        "and a risk-adjusted figure invented in a screen is the thing this "
        "section exists to avoid.</p>"
    )
    return _section(wrapped)(
        chart
        + d.disclosure("The same holdings as a table", table)
        + note
        + missing
        + repeated,
        heading="Risk and reward",
        meta=d.provenance(basis),
        note=d.provenance_note(basis),
    )


# ===================================================================== stress


def _recovery_line(recovery: Recovery | None) -> str:
    """The answer to "how long to come back", including the three refusals."""
    if recovery is None:
        return ""
    if recovery.kind is RecoveryKind.RECOVERED:
        months = recovery.months or 0.0
        return (
            '<div class="st-rec"><span class="u-label">Recovered</span>'
            f'<b class="u-num">{d.count(recovery.sessions)} sessions</b>'
            f'<span class="st-rec-alt">about {esc(d.decimal(months, 1))} months, '
            f"by {esc(d.day(recovery.recovered_on))}</span></div>"
        )
    if recovery.kind is RecoveryKind.NOT_RECOVERED:
        return (
            '<div class="st-rec pending"><span class="u-label">Recovery</span>'
            "<b>Not recovered within this window</b>"
            f'<span class="st-rec-alt">still below the earlier peak on '
            f"{esc(d.day(recovery.window_end))}</span></div>"
        )
    if recovery.kind is RecoveryKind.NOT_MEASURABLE:
        return (
            '<div class="st-rec pending"><span class="u-label">Recovery</span>'
            "<b>Not measurable for this book</b></div>"
        )
    return (
        '<div class="st-rec pending"><span class="u-label">Recovery</span>'
        "<b>Not modelled for this kind of scenario</b></div>"
    )


#: Why a benchmark leg is blank, in words, keyed on the status the pipeline
#: already recorded and the screen previously ignored.
_BENCHMARK_WHY = {
    "insufficient_history": (
        "The benchmark has no stored history over these dates."
    ),
    "engine_error": "Measuring the benchmark over this window failed.",
    "unavailable": "No reference benchmark was available to compare against.",
}


def _stress_card(card: StressCard, model_id: str) -> str:
    """One replay: what the market did, what this book did, and how long it took."""
    href = (
        workspace.href(model_id, "/scenarios")
        + f"?mode=historical&scenario={esc(card.key)}"
    )
    when = f'<span class="st-when">{esc(card.window)}</span>' if card.window else ""

    if not card.measurable:
        why = card.note or (
            "At least one holding has no stored history over these dates. A "
            "missing security is uncovered rather than flat, so no figure is shown."
        )
        return (
            f'<article class="st-card"><h3>{esc(card.name)}</h3>{when}'
            f'<p class="st-absent">Not measurable for this book</p>'
            f'<p class="note">{esc(why)}</p>'
            + (
                f'<p class="note">Covered: {esc(d.pct(card.coverage, 1))} of gross '
                "weight.</p>"
                if card.coverage is not None
                else ""
            )
            + f'<a class="st-go" href="{href}">Open in scenarios '
            f'{icon("chevron-right", cls="icon-sm")}</a></article>'
        )

    worst = min(
        [v for v in (card.benchmark_move, card.model_return) if v is not None] or [0.0]
    )
    denominator = abs(worst) or 1.0

    def leg(label: str, value: float | None, cls: str, why: str = "") -> str:
        if value is None:
            # `benchmark_status` was being computed and never rendered, so a
            # benchmark that could not be measured showed a bare dash.
            return (
                f'<div class="st-leg"><span class="st-leg-k">{esc(label)}</span>'
                f'<span class="st-leg-v">{d.absent(why)}</span></div>'
            )
        width = min(100.0, abs(value) / denominator * 100.0)
        tone = "u-neg" if value < 0 else "u-pos"
        return (
            f'<div class="st-leg"><span class="st-leg-k">{esc(label)}</span>'
            f'<span class="st-leg-bar"><span class="st-leg-fill {cls}" '
            f'style="width:{width:.2f}%"></span></span>'
            f'<span class="st-leg-v u-num {tone}">{d.signed_pct(value, 1)}</span></div>'
        )

    legs = leg(
        card.benchmark_name or "Benchmark",
        card.benchmark_move,
        "bench",
        why=_BENCHMARK_WHY.get(
            card.benchmark_status, "This benchmark could not be measured here."
        ),
    ) + leg("This model", card.model_return, "model")

    coverage = (
        f'<p class="note">Covered: {esc(d.pct(card.coverage, 1))} of gross weight.</p>'
        if card.coverage is not None and card.coverage < 0.999
        else ""
    )
    return (
        f'<article class="st-card"><h3>{esc(card.name)}</h3>{when}'
        f'<div class="st-legs">{legs}</div>'
        + _recovery_line(card.recovery)
        + coverage
        + f'<a class="st-go" href="{href}">Open in scenarios '
        f'{icon("chevron-right", cls="icon-sm")}</a></article>'
    )


def _stress(cockpit: Cockpit) -> str:
    """The four shipped replays, and the sentence that keeps them honest."""
    if not cockpit.stress:
        return ""
    cards = "".join(_stress_card(card, cockpit.model_id) for card in cockpit.stress)
    note = (
        f'<p class="note">{d.evidence_chip("observed")} These are measured '
        "returns from stored history. They describe how the holdings in this model "
        "<em>today</em> would have behaved over those dates, not what was held at "
        "the time, and they are not a forecast. Both figures on each card are "
        "measured the same way, so they are comparable with each other.</p>"
    )
    return d.section(
        note + f'<div class="st-grid">{cards}</div>',
        heading="Stress tests",
        meta="historical replays",
    )


# ================================================================== go deeper


def _deeper(cockpit: Cockpit) -> str:
    """Where the full analysis lives. The cockpit is its front door, not a copy."""
    rows = [
        ("analytics", "The full return, risk and drawdown record over its own history."),
        ("benchmarks", "Beta, alpha, tracking error and capture against a reference."),
        ("risk", "The covariance matrix, risk contributions and fund look-through."),
        ("scenarios", "Every replay in detail, plus shocks and covariance stress."),
        ("alignment", "This score against an investor's stated tolerance."),
        ("reports", "A figure fixed in time, quotable months from now."),
    ]
    out = []
    for key, why in rows:
        item = workspace.item(key)
        if item is None:
            continue
        out.append(
            f'<a class="link-row" href="{workspace.href(cockpit.model_id, item.suffix)}">'
            f'{d.icon(item.icon)}<span class="link-main">'
            f"<b>{esc(item.label)}</b><span>{esc(why)}</span></span>"
            f'{d.icon("chevron-right", cls="go")}</a>'
        )
    return d.section(
        f'<div class="link-rows">{"".join(out)}</div>',
        heading="Go deeper",
        note=(
            "Nothing on this screen is a second copy of those. The comparison "
            "table, the correlation matrix and the look-through table are read "
            "where they are produced, so there is no second version of them to "
            "disagree with the first."
        ),
    )


# ==================================================================== the page


def _header(cockpit: Cockpit, ws: workspace.Workspace) -> str:
    strip = d.state_strip(
        [
            ("Holdings", d.count(cockpit.holdings_count)),
            ("Rebalance", d.policy_label(cockpit.rebalance_policy)),
            ("Construction", d.mode_label(cockpit.construction_mode)),
            ("Version", f"v{d.count(cockpit.version_no)} of {d.count(cockpit.version_count)}"),
            ("Base currency", esc(cockpit.base_currency)),
            ("As of", d.day(cockpit.as_of)),
        ]
    )
    actions = (
        f'<a class="btn" href="{workspace.href(cockpit.model_id, "/holdings")}">'
        "Holdings</a>"
        f'<a class="btn" href="{workspace.href(cockpit.model_id, "/reports")}">'
        "Create report</a>"
    )
    if ws.is_draft:
        actions += (
            f'<form method="post" action="/models/{esc(cockpit.model_id)}/status" '
            'class="inline-form">'
            '<input type="hidden" name="status" value="active">'
            '<button class="btn primary" type="submit">Activate model</button></form>'
        )
    else:
        actions += (
            f'<form method="post" action="/models/{esc(cockpit.model_id)}/status" '
            'class="inline-form">'
            '<input type="hidden" name="status" value="draft">'
            '<button class="btn ghost" type="submit">Move to drafts</button></form>'
        )
    return d.page_head(
        cockpit.name,
        qualifier="draft" if ws.is_draft else "",
        sub=esc(cockpit.description) if cockpit.description else "",
        strip=strip,
        actions=actions,
    )


def render(cockpit: Cockpit, ws: workspace.Workspace, *, trading_days: int = 252) -> str:
    """The whole cockpit, as one page."""
    draft_note = (
        d.callout(
            "<p>This model is a draft. Activating it says it is in use; it changes "
            "no holding, no version and no figure.</p>",
            icon_name="info",
        )
        if ws.is_draft
        else ""
    )
    warnings = (
        d.callout(
            "".join(f"<p>{esc(w)}</p>" for w in cockpit.warnings),
            tone="warn",
            icon_name="alert",
        )
        if cockpit.warnings
        else ""
    )

    band = d.figures(
        [
            _reading_figure(reading)
            for reading in (cockpit.reading(key) for key in QUICK_STATS)
            if reading is not None
        ]
    )
    # The band's own caption. Every figure in it also states its own window --
    # they do not all share one, because a realized return is Phase 2's and a
    # modelled volatility is Phase 4's -- so this names the analysis the page is
    # built on and the figures qualify themselves where they differ.
    band_meta = d.provenance(cockpit.analytics_basis)
    band_note = d.provenance_note(cockpit.analytics_basis)

    left = _holdings(cockpit)
    right = _allocation(cockpit) + _quality(cockpit) + _scatter(cockpit)

    body = (
        _header(cockpit, ws)
        + draft_note
        + warnings
        # ONE portfolio risk score on this page, and it is the questionnaire
        # one. `_risk_scale` -- the legacy 1-99 reading, "47 of 99, MODERATE",
        # its gauge and its "How the Ramos Risk Score is produced" disclosure --
        # used to render immediately above this and no longer appears here.
        #
        # Two scores for one portfolio, on one screen, differing in scale, band
        # vocabulary and calibration, is not a richer picture: it is an
        # unanswerable question about which one the advisor should read to a
        # client. The questionnaire axis is the one the firm's models and its
        # client questionnaire are both defined on, so it is the one that stays.
        #
        # The FUNCTION is deliberately kept and still exported as `risk_scale`.
        # Stats draws it, `cockpit/diversification.py` is defined as a difference
        # of two 1-99 readings, `alignment/engine.py` measures the investor gap
        # with both sides on that axis, and `MonitorMetric.PORTFOLIO_RISK_SCORE`
        # is a metric live alert rules may already be keyed on. Deleting the
        # computation to remove a panel would break four working features to
        # tidy one.
        + _model_alignment(cockpit)
        # Directly under the score, because it is what moves the score. Reading
        # the rendered page found it three sections lower, which meant changing
        # the assumption behind the headline figure required scrolling past every
        # other panel to reach the control and then scrolling back to see it.
        + _assumption_bar(cockpit, trading_days=trading_days)
        + d.section(band, heading="Quick stats", meta=band_meta, note=band_note)
        + f'<div class="split">{left}<div class="stack">{right}</div></div>'
        + _stress(cockpit)
        + _deeper(cockpit)
    )
    return d.page(
        body,
        title=f"{cockpit.name} — Ramos",
        section="models",
        crumb=d.workspace_crumb(),
        # The scatter's tooltip. Progressive enhancement only: the chart is
        # server-drawn SVG and the table beneath it carries every figure, so
        # nothing on this screen depends on the script arriving.
        scripts=("js/scatter.js",),
    )


__all__ = ["render"]


# ============================================================ shared with Stats
#
# The Stats screen draws the same risk scale, the same reading figures and the
# same risk/reward plot. They are re-exported rather than reimplemented, because
# two implementations of a component that renders the Ramos Risk Score is two
# places for the score to be drawn differently, and the second one is the one
# nobody looks at. Public aliases rather than renames, so every existing call site
# and every existing test keeps working.
risk_scale = _risk_scale
reading_figure = _reading_figure
scatter_plot = _scatter
format_reading = _format
reading_tone = _tone
score_disclosure = _score_disclosure

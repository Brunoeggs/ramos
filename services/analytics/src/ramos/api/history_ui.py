"""The Part-7 Performance and Risk surfaces, drawn from one `PortfolioHistory`.

Presentation only. Nothing here compounds a return, builds a wealth path,
finds a drawdown or decides a date: every figure arrives on the
`PortfolioHistory` that `optimize.history` read off the canonical analysis,
and the one thing this module decides is how to spell it.

**Six surfaces, one object.** Annual Returns, Monthly Returns, the Drawdown
Chart and the two drawdown tables all take the same `PortfolioHistory`, so a
drawdown in the table and the trough in the chart above it cannot disagree --
they are the same episode list and the same underwater curve.
"""

from __future__ import annotations

from collections.abc import Callable

from ramos.api import charts
from ramos.api import design as d
from ramos.api.design import esc
from ramos.optimize.history import MONTHS_PER_PAGE, PortfolioHistory
from ramos.pipeline.analytics import chart_indexes

#: Month numbers to the words a reader expects in a Month column.
MONTH_NAMES: tuple[str, ...] = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)

#: Why the Inflation column has no numbers in it.
#:
#: **Not a placeholder and not a zero.** Ramos holds no consumer-price index,
#: no deflator and no macro feed; the only figure of that name anywhere in the
#: system is an assumption somebody types into a Phase 7 goal projection,
#: which is a statement about their own plan rather than a measurement. A
#: column of `0.00%` under this heading is not a missing feature, it is the
#: claim that prices did not move.
INFLATION_ABSENT = (
    "Ramos holds no consumer-price series, so inflation cannot be measured "
    "for this year. It is not zero; it is unknown."
)


def _month_label(key: str) -> tuple[str, str]:
    """`2026-03` to `("2026", "March")`, defensively."""
    year, _, month = key.partition("-")
    try:
        return year, MONTH_NAMES[int(month) - 1]
    except (ValueError, IndexError):
        return year, month


def _scrollable(markup: str, label: str) -> str:
    """Make `d.table`'s own wrapper the focusable scroll region.

    **The string this replaces could never match.** It looked for
    `<div class="table-wrap"` -- closing quote included -- while `d.table`
    with `tall=True` emits `<div class="table-wrap tall">`. `str.replace`
    returns its input unchanged when it finds nothing, so the attributes were
    silently dropped on the two widest tables in the product and nothing
    errored. Three reviewers found it independently.

    Matching the class list's opening instead works with or without `tall`,
    and the attributes go in front of `class` so no existing class is
    disturbed.
    """
    return markup.replace(
        '<div class="table-wrap',
        f'<div tabindex="0" role="region" aria-label="{esc(label)}" '
        'class="table-wrap',
        1,
    )


def _pct(value: float | None, reason: str) -> str:
    return d.signed_pct(value) if value is not None else d.absent(reason)


def _money(value: float | None, reason: str) -> str:
    return d.money(value) if value is not None else d.absent(reason)


def _window(history: PortfolioHistory) -> str:
    if not (history.analysis_start and history.analysis_end):
        return ""
    return (
        f"{d.day(history.analysis_start)} to {d.day(history.analysis_end)}, "
        f"{d.count(history.observations)} sessions"
    )


# ============================================================ Annual Returns


def annual_returns(history: PortfolioHistory) -> str:
    """One row per calendar year: both portfolios, their balances, every asset.

    **A partial year is marked, never annualized and never hidden.** The
    current year's return runs from 1 January through the last completed
    period in the analysis window, which is what `calendar_years_of` already
    decides -- the rule is generic, so nothing here hard-codes a month-end.
    """
    if not history.columns:
        return d.callout(
            "<p>There is no annual history to report for this analysis.</p>",
            icon_name="info",
        )

    head = (
        '<tr><th scope="col">Year</th>'
        '<th scope="col" class="num" aria-describedby="hist-cpi">'
        "Inflation</th>"
        + "".join(
            f'<th scope="col" class="num">{esc(c.label)} Return</th>'
            f'<th scope="col" class="num">{esc(c.label)} Balance</th>'
            for c in history.columns
        )
        + "".join(
            f'<th scope="col" class="num"><span class="mono">'
            f"{esc(a.ticker)}</span> Return</th>"
            for a in history.assets
        )
        + "</tr>"
    )

    rows: list[str] = []
    partial: list[str] = []
    for label in history.year_labels:
        cells = ""
        incomplete = False
        for column in history.columns:
            found = column.year(label)
            if found is None:
                cells += (
                    f'<td class="num">{d.absent("Not covered for this portfolio.")}</td>'
                    f'<td class="num">{d.absent("No balance for a year this portfolio does not cover.")}</td>'
                )
                continue
            if not found.complete:
                incomplete = True
            cells += (
                f'<td class="num">{d.signed_pct(found.period.ret)}</td>'
                f'<td class="num">{_money(found.balance, "No balance recorded for this year.")}</td>'
            )
        for asset in history.assets:
            period = asset.years.get(label)
            if period is None:
                cells += (
                    f'<td class="num">'
                    + d.absent(
                        f"{asset.ticker} has no stored history inside this "
                        "analysis window for that year."
                    )
                    + "</td>"
                )
                continue
            mark = (
                ' <span class="u-sub">partial</span>' if not period.complete else ""
            )
            cells += f'<td class="num">{d.signed_pct(period.ret)}{mark}</td>'
        if incomplete:
            partial.append(label)
        tag = (
            ' <span class="chip bare">partial year</span>' if incomplete else ""
        )
        rows.append(
            f'<tr><th scope="row">{esc(label)}{tag}</th>'
            # **Short, because the reason is stated once at the column.** The
            # full sentence in every cell meant a twenty-year book announced
            # 140 identical characters before each row's first real figure --
            # and this is the first data cell after the row header, so a
            # screen reader met it before anything worth reading.
            f'<td class="num">{d.absent(word="Unavailable")}</td>{cells}</tr>'
        )

    note = (
        f'<p class="hint">Both balances start from {d.money(history.start_balance)} '
        "at the first session of the analysis window. That is a presentation "
        "figure for comparing two portfolios on one scale, never either "
        "portfolio's own value.</p>"
        '<p class="hint" id="hist-cpi">' + esc(INFLATION_ABSENT) + "</p>"
    )
    for label in partial:
        column = history.columns[0].year(label)
        if column is None:
            continue
        note += (
            f'<p class="hint">{esc(label)} is a <b>partial year</b>: its '
            f"return runs from {d.day(column.period.start)} through "
            f"{d.day(column.period.end)}, the last completed period in this "
            "analysis window, and is not a full calendar year.</p>"
        )
    return (
        _scrollable(
            d.table(
                head,
                "".join(rows),
                caption=(
                    "Calendar-year returns and end-of-year balances for both "
                    "portfolios and every asset, over one shared window"
                ),
                id="hist-annual",
                tall=True,
            ),
            "Annual returns, scrollable table",
        )
        + note
    )


# =========================================================== Monthly Returns


def monthly_returns(
    history: PortfolioHistory, page: int, href: Callable[[int], str]
) -> str:
    """Twelve months a page, with the balance carried straight through.

    `href(n)` builds the link to page `n`. The balances are read off the
    canonical wealth path at each month's last session, so they continue
    across a page boundary exactly as they continue across a year boundary --
    a page is a window onto one list, not a fresh start.
    """
    if not history.month_labels:
        return d.callout(
            "<p>There is no monthly history to report for this analysis.</p>",
            icon_name="info",
        )

    labels = history.month_page(page)
    head = (
        '<tr><th scope="col">Month</th><th scope="col">Year</th>'
        + "".join(
            f'<th scope="col" class="num">{esc(c.label)} Return</th>'
            f'<th scope="col" class="num">{esc(c.label)} Balance</th>'
            for c in history.columns
        )
        + "".join(
            f'<th scope="col" class="num"><span class="mono">'
            f"{esc(a.ticker)}</span> Return</th>"
            for a in history.assets
        )
        + "</tr>"
    )

    rows: list[str] = []
    for key in labels:
        year, month = _month_label(key)
        cells = ""
        for column in history.columns:
            found = column.month(key)
            if found is None:
                cells += (
                    f'<td class="num">{d.absent("Not covered for this portfolio.")}</td>'
                    f'<td class="num">{d.absent("No balance for a month this portfolio does not cover.")}</td>'
                )
                continue
            cells += (
                f'<td class="num">{d.signed_pct(found.period.ret)}</td>'
                f'<td class="num">{_money(found.balance, "No balance recorded for this month.")}</td>'
            )
        for asset in history.assets:
            period = asset.months.get(key)
            cells += (
                f'<td class="num">{d.signed_pct(period.ret)}</td>'
                if period is not None
                else '<td class="num">'
                + d.absent(
                    f"{asset.ticker} has no stored history for that month "
                    "inside this analysis window."
                )
                + "</td>"
            )
        # **The MONTH is the row header, not the year.** With the year as the
        # key a reader moving down a column heard "2026" twelve times over --
        # the row is identified by both, and the month is the half that
        # changes. The year stays visible in its own cell.
        reference = history.columns[0].month(key) if history.columns else None
        tag = (
            ' <span class="chip bare">partial</span>'
            if reference is not None and not reference.complete
            else ""
        )
        rows.append(
            f'<tr><th scope="row">{esc(month)}'
            f'<span class="u-sr"> {esc(year)}</span>{tag}</th>'
            f"<td>{esc(year)}</td>{cells}</tr>"
        )

    table = _scrollable(
        d.table(
            head,
            "".join(rows),
            caption=(
                f"Monthly returns and end-of-month balances, "
                f"{MONTHS_PER_PAGE} months a page, oldest first"
            ),
            id="hist-monthly",
            tall=True,
        ),
        "Monthly returns, scrollable table",
    )
    return (
        table
        + '<p class="hint">A month the analysis window only partly covers is '
        "marked partial. Balances continue from one page to the next: they "
        "are read off one wealth path, not restarted per page or per "
        "year.</p>"
        + _pager(history, page, href)
    )


def _pager(
    history: PortfolioHistory, page: int, href: Callable[[int], str]
) -> str:
    """First / Previous / Next / Last, with real disabled states.

    A control that cannot act is a `<span aria-disabled="true">`, not a link
    that goes nowhere: a disabled anchor is still focusable and still
    announces as a link, so a reader is invited to press something that will
    not move. The pattern `design.segmented` already follows for a filter it
    cannot offer.
    """
    pages = history.pages
    current = min(max(int(page), 1), pages)
    first_last = (
        f'<span class="pg-at">Page {current} of {pages} '
        f"&mdash; {d.count(len(history.month_labels))} months</span>"
    )

    def control(label: str, target: int, enabled: bool) -> str:
        if not enabled:
            # `role="link"` beside `aria-disabled`, which is the established
            # pattern for a link that cannot act. A bare `<span>` carries no
            # role, so `aria-disabled` is not reliably exposed on it and the
            # control read as plain text, indistinguishable from a label.
            # Still a span rather than an `<a>`: a focusable no-op invites a
            # reader to press something that will not move.
            where = "first" if target <= 1 else "last"
            return (
                f'<span class="btn sm" role="link" aria-disabled="true">'
                f'{esc(label)}<span class="u-sr"> (unavailable, already on '
                f'the {where} page)</span></span>'
            )
        return f'<a class="btn sm" href="{esc(href(target))}">{esc(label)}</a>'

    back = current > 1
    forward = current < pages
    return (
        '<nav class="pager" aria-label="Monthly returns pages">'
        + control("First", 1, back)
        + control("Previous", current - 1, back)
        + first_last
        + control("Next", current + 1, forward)
        + control("Last", pages, forward)
        + "</nav>"
    )


# ============================================================ Drawdown chart


def drawdown_chart(history: PortfolioHistory) -> str:
    """Both portfolios' underwater curves, on one calendar.

    The curve is `analytics.metrics.drawdown_curve` -- depth against the
    running peak of compounded wealth, which is the only definition in this
    system -- and the episodes in the tables below are extracted from the very
    same curve. A session a portfolio has no value for is absent from its
    line rather than drawn at zero, which would read as a portfolio at its
    high-water mark.
    """
    drawable = [c for c in history.columns if c.days and c.underwater]
    missing = [c for c in history.columns if c not in drawable]
    if not drawable:
        return d.callout(
            "<p>There is no drawdown path to draw for this analysis.</p>",
            icon_name="info",
        )
    # **Sampled by the canonical sampler, which keeps the troughs.**
    #
    # `chart_indexes` buckets the sessions and keeps each bucket's minimum AND
    # maximum, so a one-day dislocation cannot fall between two samples -- the
    # defect its own docstring records is a drawdown panel reporting a depth
    # the line beside it never reaches. That matters more here than anywhere:
    # the episode tables below quote troughs off the FULL curve, and a reader
    # scrubbing to the lowest drawn point has to find the same number.
    #
    # ONE index set across both lines, so a crosshair names one session and
    # reads both portfolios at it. Sampling each line at its own extremes
    # would give each its own calendar.
    keep = chart_indexes(
        [list(column.underwater) for column in drawable], len(drawable[0].days)
    )
    series = [
        {
            "key": column.key,
            "label": column.label,
            "is_reference": index == 0,
            "points": [
                {
                    "day": column.days[i].isoformat(),
                    "value": column.underwater[i],
                }
                for i in keep
                if i < len(column.days) and i < len(column.underwater)
            ],
        }
        for index, column in enumerate(drawable)
    ]
    # **A line that cannot be drawn is NAMED, not dropped.** An absent line
    # looks exactly like one nobody asked for, and `line_chart._absences`
    # exists to say which is which -- but only for a series it is handed.
    series.extend(
        {
            "key": column.key,
            "label": column.label,
            "points": [],
            "why": "no drawdown path over this window",
        }
        for column in missing
    )
    return charts.line_chart(
        series,
        id="hist-drawdown",
        label="Drawdown",
        unit="percent",
        measure="drawdown",
        y_title=charts.DRAWDOWN_AXIS,
        note=(
            "Depth below the running peak of compounded wealth, measured on "
            "the same sessions for both portfolios. Zero means the portfolio "
            "is at a new high. The line is drawn from a sample of sessions "
            "that keeps every peak and trough, so the deepest point drawn is "
            "the deepest point there was; the episode tables below are "
            "measured on every session."
        ),
    )


# =========================================================== Drawdown tables


def drawdowns(history: PortfolioHistory, column_key: str) -> str:
    """One portfolio's drawdown episodes, deepest first.

    **Episodes, not negative months.** Each row is one excursion below a prior
    peak: it opens on the last session at that peak, bottoms at its worst
    point, and either regains the peak or is still underwater at the end of
    the window. `analytics.metrics.drawdown_episodes` is the one place that is
    decided, and both tables call it through the same `PortfolioHistory` -- so
    Provided and Optimized cannot be measured by different rules.

    An unrecovered episode keeps an empty Recovery By and Recovery Time, and
    its Underwater Period runs to the end of the window. No recovery date is
    invented for it.
    """
    column = next((c for c in history.columns if c.key == column_key), None)
    if column is None:
        return d.callout(
            "<p>This portfolio has no history to read drawdowns from.</p>",
            icon_name="info",
        )
    if not column.episodes_available:
        # **A failure, not a finding.** `drawdown_episodes` returns nothing
        # both for a portfolio that never fell below a peak and for a curve it
        # could not read, and announcing the second as the first is the most
        # confident wrong answer a drawdown table can give.
        return d.callout(
            f"<p><strong>Drawdowns could not be measured for "
            f"{esc(column.label)}.</strong> Its wealth path contains a value "
            "that is not a number, so no episode can be identified. This is a "
            "fault to look into, not a statement that the portfolio never "
            "fell.</p>",
            tone="warn",
            icon_name="alert",
        )
    if not column.episodes:
        return d.callout(
            f"<p><strong>{esc(column.label)} never fell below a previous "
            "peak</strong> over this window, so there is no drawdown episode "
            "to report. That is a reading, not a gap.</p>",
            icon_name="info",
        )

    rows = []
    for rank, episode in enumerate(column.episodes, start=1):
        recovered = episode.recovered_on is not None
        rows.append(
            f'<tr><th scope="row" class="num">{rank}</th>'
            f"<td>{esc(d.day(episode.peak_on))}</td>"
            f"<td>{esc(d.day(episode.trough_on))}</td>"
            f'<td class="num">{d.count(episode.decline_days)}</td>'
            + (
                f"<td>{esc(d.day(episode.recovered_on))}</td>"
                if recovered
                else "<td>"
                + d.absent(
                    "Still below this peak at the end of the analysis window. "
                    "No recovery date is shown because none has happened.",
                    word="Not recovered",
                )
                + "</td>"
            )
            + (
                f'<td class="num">{d.count(episode.recovery_days)}</td>'
                if recovered and episode.recovery_days is not None
                else '<td class="num">'
                + d.absent(
                    # The reason has to match the case. The `else` also
                    # catches a recovered episode with no recorded duration,
                    # and telling that reader "not recovered" is a confident
                    # wrong answer about a portfolio that did recover.
                    "Not recovered, so there is no recovery time."
                    if not recovered
                    else "This episode recovered, but no recovery duration "
                    "was recorded for it."
                )
                + "</td>"
            )
            + f'<td class="num">{d.count(episode.total_days)}'
            + (
                ""
                if recovered
                else '<span class="u-sr"> so far, still underwater</span>'
            )
            + "</td>"
            f'<td class="num">{d.signed_pct(episode.depth)}</td></tr>'
        )

    unrecovered = sum(1 for e in column.episodes if e.recovered_on is None)
    note = (
        '<p class="hint">Sessions, not calendar days. <b>Length</b> is peak to '
        "trough, <b>Recovery Time</b> is trough back to the old peak, and "
        "<b>Underwater Period</b> is peak to recovery &mdash; or to the end of "
        "the window while still underwater. Ranked by depth, deepest first."
        + (
            f" {unrecovered} episode(s) here have not recovered."
            if unrecovered
            else ""
        )
        + "</p>"
    )
    return (
        d.table(
            '<tr><th scope="col" class="num">Rank</th>'
            '<th scope="col">Start<span class="u-sr"> '
            '(last session at the old peak)</span></th>'
            '<th scope="col">End<span class="u-sr"> (the trough)</span></th>'
            '<th scope="col" class="num">Length '
            '<span class="u-sub">(sessions)</span></th>'
            '<th scope="col">Recovery By</th>'
            '<th scope="col" class="num">Recovery Time '
            '<span class="u-sub">(sessions)</span></th>'
            '<th scope="col" class="num">Underwater Period '
            '<span class="u-sub">(sessions)</span></th>'
            '<th scope="col" class="num">Drawdown</th></tr>',
            "".join(rows),
            caption=(
                f"Every drawdown episode for {column.label}, deepest first, "
                "measured against the running peak of compounded wealth"
            ),
            id=f"hist-dd-{esc(column_key)}",
            tall=True,
        )
        + note
    )


# ==================================================== Historical stress periods


def stress_periods(history: PortfolioHistory) -> str:
    """The scenario registry's windows, measured on this analysis's calendar.

    **The same replay the Scenarios screen publishes**, through
    `scenarios.windowed.replay_over`: the opening session is the base rather
    than a return, and the weights entering a period are the portfolio's
    stated ones drifting from that period's own start. Both rules used to live
    only inside `pipeline.scenarios.replay`, so this surface produced
    plausible figures that disagreed with it for a period of the same name.

    **Two readings per portfolio and two names.** A period's cumulative total
    return and its worst peak-to-trough fall are different quantities; this
    codebase has shipped the confusion of merging them and does not repeat it.
    Neither is a CAGR: annualizing a five-week crash would be a number nobody
    can act on.

    A period the analysis window does not reach is unavailable and says what
    it does cover. A period it reaches only partly reports the dates it
    actually measured. Nothing is extrapolated backwards.
    """
    if not history.stress:
        return d.callout(
            "<p>No historical stress period could be measured for this "
            "analysis.</p>",
            icon_name="info",
        )

    head = (
        '<tr><th scope="col">Period</th><th scope="col">Window</th>'
        + "".join(
            f'<th scope="col" class="num">{esc(c.label)} Return</th>'
            f'<th scope="col" class="num">{esc(c.label)} Max Drawdown</th>'
            for c in history.columns
        )
        + "</tr>"
    )
    rows = []
    for reading in history.stress:
        window = reading.window
        span = f"{d.day(window.start)} to {d.day(window.end)}"
        if not reading.available:
            rows.append(
                f'<tr><th scope="row">{esc(window.name)}</th>'
                f"<td>{esc(span)}</td>"
                f'<td colspan="{max(1, len(history.columns) * 2)}">'
                # The reason is VISIBLE, said once. `d.absent` would put it in
                # a hidden node and a `title` as well, so the same sentence
                # reached a screen reader three times and a sighted keyboard
                # user not at all.
                + d.absent(word="Not covered")
                + f' <span class="u-sub">{esc(reading.note)}</span></td></tr>'
            )
            continue
        # Looked up BY KEY against the header's own order, so a portfolio
        # that could not be replayed leaves two marked absences in its own
        # place rather than shifting the other one's figures left.
        by_key = {c.key: c for c in reading.columns}
        cells = ""
        for portfolio in history.columns:
            column = by_key.get(portfolio.key)
            if column is None or column.cumulative_return is None:
                why = (
                    column.note
                    if column is not None and column.note
                    else "This portfolio could not be replayed over this period."
                )
                cells += (
                    f'<td class="num">{d.absent(why)}</td>'
                    f'<td class="num">{d.absent(why)}</td>'
                )
                continue
            cells += (
                f'<td class="num">{_pct(column.cumulative_return, "No return over this period.")}</td>'
                f'<td class="num">{_pct(column.max_drawdown, "No drawdown measured over this period.")}</td>'
            )
        mark = (
            ' <span class="chip bare">partial</span>'
            if not reading.complete
            else ""
        )
        # **EVERY available reading states what it measured, not only a
        # partial one.**
        #
        # `complete` is decided from the analysis calendar's ENDS, so a window
        # both of whose ends are covered is complete even when the aligned
        # calendar inside it is thin -- the calendar is an intersection, so one
        # sparsely priced holding thins it. Showing the span only for partial
        # windows meant such a reading printed a return and a drawdown with no
        # indication of how few sessions were behind them. A session floor used
        # to hide that by refusing the thinnest of them; removing the floor is
        # right, and it makes the disclosure the thing that has to be there.
        covered = (
            f'<span class="u-sub">measured {d.day(reading.effective_start)} '
            f"to {d.day(reading.effective_end)}, "
            f"{d.count(reading.sessions)} "
            f"{'session' if reading.sessions == 1 else 'sessions'}</span>"
        )
        rows.append(
            f'<tr><th scope="row">{esc(window.name)}{mark}</th>'
            f"<td>{esc(span)}<br>{covered}</td>{cells}</tr>"
        )
    return (
        d.table(
            head,
            "".join(rows),
            caption=(
                "Each period's cumulative total return and worst "
                "peak-to-trough fall, replayed from the period's own opening "
                "session"
            ),
            id="hist-stress",
            tall=True,
        )
        + '<p class="hint">Periods and their dates come from the scenario '
        "registry this application already uses, with the reasoning for each "
        "recorded there. <b>Return</b> is the compounded total return over the "
        "period; <b>Max Drawdown</b> is the deepest fall from a running peak "
        "inside it. They are different quantities and neither is annualized. "
        "A period this analysis does not reach is marked unavailable rather "
        "than estimated.</p>"
        '<p class="hint">Each period is replayed from its own opening session, '
        "by the calculation the Scenarios screen uses: the portfolio's target "
        "weights at the start of the period, drifting from there under its "
        "own rebalancing policy, with the opening session as the base the "
        "rest are measured against.</p>"
        + (
            ""
            if history.weights_are_canonical
            else '<p class="hint">This book is held in share quantities. The '
            "Scenarios screen re-values those quantities at each period's own "
            "first priced session, while this table replays one weight vector "
            "for both portfolios — because the portfolio beside it is a "
            "proposal, which has no quantities to re-value. The two screens "
            "are answering slightly different questions for a book of this "
            "kind, so their figures for the same period need not match.</p>"
        )
    )


# ==================================================================== surfaces


def performance(
    history: PortfolioHistory,
    page: int,
    href: Callable[[int], str],
    caveats: str = "",
) -> str:
    """The Performance surface: the complete annual and monthly tables."""
    window = _window(history)
    body = d.section(
        annual_returns(history),
        heading="Annual Returns",
        meta=window,
    )
    body += d.section(
        monthly_returns(history, page, href),
        heading="Monthly Returns",
        meta=f"{MONTHS_PER_PAGE} months a page, oldest first",
    )
    return body + caveats


def risk(history: PortfolioHistory, caveats: str = "") -> str:
    """The Risk surface: the drawdown chart, both tables, and the stress periods."""
    window = _window(history)
    body = d.section(
        drawdown_chart(history),
        heading="Drawdown Chart",
        meta=window,
    )
    provided = history.provided
    body += d.section(
        drawdowns(history, "provided"),
        heading=(
            f"Drawdowns for {provided.label}" if provided else "Drawdowns"
        ),
        meta="Peak to trough to recovery, deepest first",
    )
    optimized = history.optimized
    if optimized is not None:
        body += d.section(
            drawdowns(history, "optimized"),
            # **The selected optimisation's own name**, not a generic word.
            # The heading is how a reader knows which proposal these episodes
            # belong to when they change objective and look again.
            heading=f"Drawdowns for {optimized.label}",
            meta="The same episode rule as the table above",
        )
    body += d.section(
        stress_periods(history),
        heading="Historical Market Stress Periods",
        meta="From the scenario registry, measured on this analysis",
    )
    return body + caveats

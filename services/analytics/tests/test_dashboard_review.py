"""One test per finding from the four review gates, so none can come back.

Pure. No database, no server. Everything here is a property of the source, the
generated markup, or the stylesheet.

The findings these pin were all invisible from the output: a control that drops
sibling state navigates perfectly well, a script that is never included leaves a
chart that still renders, a false absence reason reads as confidently as a true
one, and a colour that fails contrast looks fine to whoever chose it. That is
what makes them worth a test each rather than a careful comment.
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.api import charts  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1] / "src" / "ramos"
STATIC = ROOT / "api" / "static"


def _src(*parts: str) -> str:
    return (ROOT.joinpath(*parts)).read_text(encoding="utf-8")


# ============================================================ the chart primitive


def test_no_raw_value_crosses_to_javascript() -> None:
    """`data-v` was parsed by `chart.js` and never read from.

    Ten bytes a point -- on a figure that carries five series over a decade of
    sessions, tens of kilobytes -- and a standing invitation to compute or format
    in the browser, which is the one thing this module says it never does. The
    y position comes off the server-drawn polyline's own `points`.
    """
    js = (STATIC / "js" / "chart.js").read_text(encoding="utf-8")
    assert "data-v" not in js, "chart.js still reads a raw value"
    assert "parseFloat" not in js or "data-v" not in js
    py = _src("api", "charts.py")
    assert 'data-v="' not in py, "charts.py still emits a raw value"


def test_the_emitted_attributes_are_the_documented_contract() -> None:
    """The header comment in `chart.js` is a three-file agreement, and it drifted.

    It went on naming `data-v` after the attribute was removed. A contract that
    lists an attribute nobody emits is how the next editor adds it back.
    """
    js = (STATIC / "js" / "chart.js").read_text(encoding="utf-8")
    emitted = _src("api", "charts.py")

    # **Every attribute the JS reads must be one the Python writes.** This is the
    # direction that fails silently: a read of something never emitted returns
    # null, the enhancement quietly stops working, and no test and no console
    # message says so. The reverse direction is not asserted, because `data-on`
    # and `data-dim` are set by `chart.js` itself at runtime and are correctly
    # absent from the server's markup.
    for named in set(re.findall(r'getAttribute\("data-([a-z]+)"\)', js)):
        assert f'data-{named}="' in emitted, (
            f"chart.js reads data-{named}, which charts.py does not emit"
        )

    # And the documented contract names nothing that has been removed.
    contract = js[js.index("The attribute contract") : js.index("*/")]
    assert "data-v]" not in contract, "the contract still names the removed data-v"


def test_the_x_spine_is_the_union_of_every_subjects_days() -> None:
    """Not the longest series. "Longest" is not "a superset of the others".

    Two subjects of equal length differing on one session -- a holiday one
    exchange keeps, a coverage gap -- had that session plotted at its own local
    array position rather than at the shared position for its date. A point in
    the wrong place, indistinguishable from a right one. Impossible on the
    performance chart, where every row is built from one `aligned.days`; reachable
    on a scenario comparison, where subjects are deliberately *not* intersected
    onto one calendar.
    """
    # Same count, one day different. Neither is a superset of the other.
    a = {
        "key": "a", "label": "A", "kind": "model", "is_reference": False,
        "points": [
            {"day": "2024-01-02", "value": 0.0},
            {"day": "2024-01-03", "value": 0.01},
            {"day": "2024-01-05", "value": 0.02},
        ],
    }
    b = {
        "key": "b", "label": "B", "kind": "benchmark", "is_reference": True,
        "points": [
            {"day": "2024-01-02", "value": 0.0},
            {"day": "2024-01-04", "value": 0.03},
            {"day": "2024-01-05", "value": 0.04},
        ],
    }
    html = charts.line_chart([a, b], id="u", label="x")

    # The figure's own day list is the union, in order.
    days = re.search(r'data-days="([^"]*)"', html).group(1).split(charts.SERIES_SEP)
    assert days == [
        "2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
    ], days

    # And the shared date at each end lands on the same x for both lines.
    lines = re.findall(r'<polyline class="lc-line [^"]*" points="([^"]*)"', html)
    assert len(lines) == 2
    firsts = {ln.split()[0].split(",")[0] for ln in lines}
    lasts = {ln.split()[-1].split(",")[0] for ln in lines}
    assert len(firsts) == 1, f"the shared first session is at two x positions: {firsts}"
    assert len(lasts) == 1, f"the shared last session is at two x positions: {lasts}"

    # The day only A holds sits strictly between them, at the union's index.
    mid = [ln.split() for ln in lines]
    assert mid[0][1].split(",")[0] != mid[1][1].split(",")[0], (
        "A's 3 Jan and B's 4 Jan were drawn at the same x, which is the defect"
    )


# ==================================================== the live region and absences


def test_the_pointer_does_not_drive_the_live_region() -> None:
    """A polite live region wired to `pointermove` announces once per sample.

    A sighted screen-reader user with a mouse is a common pairing, not an edge
    case, and this is the exact failure the module's own comments said it avoided
    while doing it. `paint`'s second argument is what writes the readout; the
    pointer handler must not pass it.
    """
    js = (STATIC / "js" / "chart.js").read_text(encoding="utf-8")
    tree = ast_free_calls(js, "paint")
    move = js[js.index('addEventListener("pointermove"') :]
    move = move[: move.index("});")]
    # Asserted on WHAT THE HANDLER DOES, not on how it spells it. The first
    # version pinned the literal `paint(indexFromClientX(event.clientX))`, so
    # naming that expression to reuse it broke a test whose invariant was
    # untouched -- and a test that fails on a rename teaches people to edit it
    # without reading why it is there.
    calls = re.findall(r"\bpaint\(([^;]*)\)", move)
    assert calls, "pointermove paints nothing"
    for call in calls:
        assert not call.rstrip().endswith("true"), (
            "pointermove announces to the live region"
        )
    # And the readout is gated on the flag rather than on the element existing.
    assert "if (readout && announce)" in js, (
        "the readout is not gated on a deliberate action"
    )
    assert tree, "no paint() call sites found -- the guard above proves nothing"


def ast_free_calls(js: str, name: str) -> list[str]:
    """Every textual call to `name(`. Not a parse -- this file is ES5 by choice."""
    return re.findall(rf"\b{name}\((.*?)\)", js)


def _code(js: str) -> str:
    """JavaScript with its comments removed.

    A fix that explains the sink it removed will name that sink in prose, and a
    test that cannot tell code from commentary about code fails on the very
    commit that fixes it.
    """
    import re

    js = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    return re.sub(r"^\s*//.*$", "", js, flags=re.M)


def test_a_session_a_subject_has_no_value_on_is_named_in_the_tooltip() -> None:
    """It was dropped from both the tooltip and the readout.

    Which made "this subject has no value today" and "there are only four lines
    on this chart" identical -- while the static data table right below rendered
    that same absence explicitly. The two paths disagreed about one cell.
    """
    js = (STATIC / "js" / "chart.js").read_text(encoding="utf-8")
    assert "absent: true" in js, "an absent session is still dropped"
    # The attribute is now set on a DOM node rather than written into an HTML
    # string — the tooltip is built with `createElement`/`textContent` because a
    # series label is a model's name, and concatenating a decoded attribute back
    # into `innerHTML` parsed it as markup. The mark itself is unchanged, so
    # this asserts the attribute is still applied rather than how it is spelt.
    assert "data-absent" in js, "the absent row is not marked for CSS"
    assert "setAttribute" in js and "innerHTML" not in _code(js), (
        "the tooltip must not be built by concatenating HTML"
    )
    assert '"no value"' in js, (
        "the readout speaks the em dash, which screen readers announce "
        "inconsistently and some not at all"
    )
    css = (STATIC / "css" / "screens.css").read_text(encoding="utf-8")
    assert ".lc-tip-v[data-absent]" in css, "the absent row has no styling"


# ===================================================== state-carrying controls


def test_the_stats_screens_one_href_carries_the_whole_state() -> None:
    """Three controls used `_href`, which named three parameters of six.

    The benchmark control is the *only* way to change the benchmark the
    performance table measures every relative column against, so using it reset
    the timeframe, the comparison subjects and the column selection -- silently.
    One definition of "the whole state", not two that have to be remembered
    together.
    """
    src = _src("api", "stats.py")
    tree = ast.parse(src)
    href = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_href"
    )
    body = ast.get_source_segment(src, href) or ""
    assert "_perf_href(stats, **changes)" in body, (
        "_href no longer delegates, so the two can drift again"
    )
    for named in ("window", "compare", "cols"):
        assert f'"{named}"' in src, f"{named} is not carried anywhere"


def test_the_scenario_window_cards_carry_the_chosen_comparisons() -> None:
    """Same defect class, second screen.

    The cards and the comparison chips were built independently and only the
    chips named `benchmark`, so moving from the 2008 window to the 2020 window --
    which is the whole point of having several -- reset the comparison to one
    default line.
    """
    src = _src("api", "scenarios.py")
    tree = ast.parse(src)
    form = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_historical_form"
    )
    assert any(a.arg == "benchmarks" for a in form.args.args), (
        "_historical_form takes no benchmarks"
    )
    body = ast.get_source_segment(src, form) or ""
    assert "benchmark=" in body, "the card links name no benchmark"
    assert "benchmarks=" in src, "the call site passes none"


def test_the_stats_screen_loads_the_chart_script() -> None:
    """`d.page` merges nothing in; each screen names every script it needs.

    Without it the crosshair, the tooltip, the scrubber readout and the legend
    emphasis were inert on Stats while working on Scenarios. The chart still
    rendered -- it is server-drawn -- so nothing looked broken.
    """
    src = _src("api", "stats.py")
    assert '"js/chart.js"' in src, "Stats emits the chart contract and loads no reader"
    assert '"js/stats.js"' in src, "the ribbon diagram's own script was lost"


# ================================================================ absence reasons


def test_a_performance_row_carries_its_own_reason() -> None:
    """The chart's absence panel fell back to one generic sentence for every cause.

    Too few observations, no stored history, incompatible conventions -- all
    reported as "no data over this window", while the comparison engine's own
    specific message was discarded one function earlier. A stated reason that is
    wrong is worse than none.
    """
    perf = _src("pipeline", "performance.py")
    assert re.search(r"^\s+why: str = \"\"", perf, re.M), "Row has no reason field"
    assert '"why": row.why' in _src("api", "stats.py"), (
        "the reason is not passed to the chart"
    )


def test_a_missing_relative_block_does_not_claim_to_be_the_benchmark() -> None:
    """`block is None` never meant "this subject is the benchmark".

    The benchmark's own key always gets a populated `RelativeMetrics` carrying a
    properly labelled self-referential absence -- `comparison/relative.py` builds
    it. `.get(key)` returns None only when the subject is missing from
    `aligned.returns`, which means *that subject's own analysis failed*. So the
    one sentence printed here was guaranteed to land on a subject that is not the
    benchmark: usually the reader's own model.
    """
    perf = _src("pipeline", "performance.py")
    tree = ast.parse(perf)
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_relative_metric"
    )
    body = ast.get_source_segment(perf, fn) or ""
    guard = body[body.index("if block is None:") :]
    guard = guard[: guard.index("metric = block.get")]
    assert "is the benchmark" not in guard, (
        "the missing-block branch still claims the subject is the benchmark"
    )
    assert "could not be measured" in guard


def test_the_risk_score_absence_tells_the_two_cases_apart() -> None:
    """A benchmark having no risk profile and the score failing to read are two
    different statements, and one branch served both.

    So a model whose cockpit reading was missing was told it was a benchmark.
    `NOT_APPLICABLE` for the question not applying, `UNAVAILABLE` for a failure --
    the distinction Phase 5 spends a whole invariant on.
    """
    perf = _src("pipeline", "performance.py")
    block = perf[perf.index('elif column.source == "score":') :]
    block = block[: block.index("else:\n                found[column.key] = _extra")]
    assert "MetricStatus.NOT_APPLICABLE" in block
    assert "MetricStatus.UNAVAILABLE" in block, (
        "a failed read is still reported as not applicable"
    )
    assert "could not be read for this model" in block


def test_a_failed_window_is_relabelled_rather_than_mislabelled() -> None:
    """Found independently by two reviewers, which is why it is here twice over.

    The fallback set `result = full` and cleared `requested`, then returned
    `window_key=frame.key` -- so the 3M tab stayed `aria-current` over multi-year
    figures, and clearing `requested` made `shortened` False, suppressing the one
    disclosure the module has. Reporting the wrong window is worse than reporting
    the wrong tab.
    """
    perf = _src("pipeline", "performance.py")
    branch = perf[perf.index("performance: windowed comparison failed") :]
    branch = branch[: branch.index("aligned = result.aligned")]
    assert "timeframes.timeframe(timeframes.DEFAULT)" in branch, (
        "the failed window is not relabelled"
    )
    assert "fell_back = True" in branch
    assert re.search(r"^\s+fell_back: bool = False", perf, re.M), (
        "Performance cannot report the fallback"
    )
    assert "perf.fell_back" in _src("api", "stats.py"), (
        "the screen does not disclose the fallback"
    )


def test_one_disjoint_subject_does_not_blank_the_whole_section() -> None:
    """`align.py` intersects across every usable subject at once.

    So one added comparison with no overlapping history collapsed the shared
    calendar to empty -- and the refusal then covered the model against its
    primary benchmark too, which alone may share fifteen years. That layer was
    built for a portfolio and one benchmark, where this is nearly impossible to
    trigger; four added subjects is what made it reachable. The retry is the same
    call over fewer subjects: nothing proxied, no calendar invented.
    """
    perf = _src("pipeline", "performance.py")
    assert "if not days and len(refs) > 2:" in perf, "no pared-back retry"
    assert "no sessions in common" in perf, "the dropped subject is not named"


def test_the_dropped_warning_names_only_causes_that_reach_it() -> None:
    """It named "no stored history", which never routes through `dropped`.

    That benchmark reaches the chart and is named in its own absence panel with
    the engine's reason, so listing it here sent a reader looking in the wrong
    place for an explanation that was on screen.
    """
    src = _src("api", "stats.py")
    warn = src[src.index('"Not compared: "') :]
    warn = warn[: warn.index("tone=")]
    assert "no stored history" not in warn
    assert "no such benchmark" in warn


# ============================================================== the a11y findings


def test_a_link_never_carries_a_button_state() -> None:
    """`aria-pressed` is defined for the button role.

    The ARIA-in-HTML mapping does not license it on an `<a href>`'s implicit link
    role, so most screen readers drop it silently and the toggle state reaches no
    reader at all. `aria-current="true"` is the primitive for "this link is the
    currently selected state of a view", is what the timeframe control and the
    Active/Drafts tabs already use, and is what `components.css` already styles.

    The chart legend's own key is a real `<button>` and keeps `aria-pressed`,
    which is the correct use and the one this test must not break.
    """
    for module in (("api", "stats.py"), ("api", "scenarios.py")):
        # Comments stripped first: both modules now carry a note explaining *why*
        # `aria-pressed` is wrong here, and a scan over raw source matches the
        # explanation and reports the fix as the defect.
        src = "\n".join(
            line
            for line in _src(*module).splitlines()
            if not line.lstrip().startswith("#")
        )
        for match in re.finditer(r"aria-pressed", src):
            window = src[max(0, match.start() - 400) : match.start()]
            assert "<button" in window, (
                f"{module[-1]}: aria-pressed on something that is not a button"
            )

    # And the legend's button still has it, so the pattern was not simply deleted.
    assert "aria-pressed" in _src("api", "charts.py")
    assert "<button" in _src("api", "charts.py")


def test_the_column_picker_groups_are_real_fieldsets() -> None:
    """Its own docstring claimed a `<fieldset>`; it emitted a styled `<p>`.

    Visual grouping with no programmatic relationship, so a reader arriving at one
    checkbox through forms-mode navigation heard "Prior-year return, checkbox" and
    not which of the four groups it belongs to -- the free behaviour the comment
    cited as the reason not to build a custom listbox.
    """
    src = _src("api", "stats.py")
    picker = src[src.index("def _column_picker") :]
    picker = picker[: picker.index("\ndef ")]
    assert "<fieldset" in picker and "<legend" in picker
    assert '<p class="pick-head"' not in picker


def test_an_unavailable_timeframe_states_its_reason_to_a_keyboard() -> None:
    """The reason lived in a `title` and in screen-reader-only text.

    A `title` needs a hovering pointer; `.u-sr` needs a screen reader. So a
    sighted keyboard-only reader -- a real audience, not a hypothetical -- saw a
    struck-through label and had no route to why.
    """
    src = _src("api", "stats.py")
    block = src[src.index('class="seg-off"') - 400 : src.index('class="seg-off"') + 500]
    assert 'tabindex="0"' in block, "not focusable"
    assert "data-why=" in block, "the reason is not in an attribute CSS can reveal"
    css = (STATIC / "css" / "screens.css").read_text(encoding="utf-8")
    assert ".seg-off:focus-visible::after" in css, "focus reveals nothing"
    assert "content: attr(data-why)" in css


def test_the_correlation_ramp_is_mixed_per_theme() -> None:
    """62% was tuned once and used in both themes, and fails AA in the dark one.

    Mixing an already-light hue that far into a near-black surface raises the
    cell's luminance toward the text's; computed at roughly 4.3:1 for both hues
    against `--ink` at 11px, about 0.2 short of 4.5:1, and short at exactly the
    strongest correlations a reader looks at hardest. Light theme measures 6.9 to
    7.9:1 and is unchanged.

    Per theme rather than a lighter token, because the tokens are also the ramp
    legend's own gradient stops -- lightening them would flatten the legend to
    make the cells pass.
    """
    css = (STATIC / "css" / "screens.css").read_text(encoding="utf-8")
    assert "--corr-mix" in css, "the mix fraction is not a variable"
    assert "var(--v) * var(--corr-mix)" in css, "the positive cell hardcodes a mix"
    assert "var(--v) * -1 * var(--corr-mix)" in css, "the negative cell hardcodes one"
    # Both dark states: "system dark" stamps no attribute, an explicit choice does.
    assert '@media (prefers-color-scheme: dark)' in css
    assert ':root[data-theme="dark"] .corr-grid' in css
    dark = re.findall(r"\.corr-grid \{ --corr-mix: (\d+)%;? \}", css)
    assert dark and all(int(v) <= 45 for v in dark), (
        f"the dark mix is still too strong: {dark}"
    )


def test_the_ramp_legend_uses_its_own_midpoint() -> None:
    """`--corr-mid` was declared in all three theme blocks and read nowhere.

    The legend's centre was `--surface` -- the page rather than the scale's own
    neutral -- so the gradient's midpoint moved with the page background instead
    of naming the zero the scale is about.
    """
    css = (STATIC / "css" / "screens.css").read_text(encoding="utf-8")
    tokens = (STATIC / "css" / "tokens.css").read_text(encoding="utf-8")
    assert "--corr-mid:" in tokens
    assert "var(--corr-mid)" in css, "the token is still dead"


def test_the_tooltip_swatches_carry_a_dash_pattern() -> None:
    """The legend's swatches paired hue with a dash; the tooltip's were all solid.

    So the one place a reader compares five values at once was the one place the
    redundant encoding was missing. Each row also carries its series' name, so it
    was never colour-alone -- it was inconsistent, which is its own cost.
    """
    css = (STATIC / "css" / "screens.css").read_text(encoding="utf-8")
    block = css[css.index(".lc-tip-sw.q1") : css.index(".lc-tip-sw.q5") + 200]
    styles = set(re.findall(r"border-top-style: (\w+)", block))
    assert len(styles) >= 2, f"the tooltip swatches vary only by hue: {styles}"


def test_no_reduced_motion_rule_disables_motion_that_does_not_exist() -> None:
    """Five chart selectors were named and none of them transitions anything.

    The crosshair and dots are positioned by `transform` from JavaScript, and
    `components.css`'s global allow-list already excludes `transform`, so they
    snap by construction. A block that turns off nothing reads as a safety net
    over motion that is not there, which is how a real omission later gets
    mistaken for a covered one.
    """
    css = (STATIC / "css" / "screens.css").read_text(encoding="utf-8")
    for block in re.findall(
        r"@media \(prefers-reduced-motion: reduce\) \{(.*?)\n\}", css, re.S
    ):
        for selector in re.findall(r"^\s*(\.[\w-]+)[,{]", block, re.M):
            if not selector.startswith(".lc-"):
                continue
            # Every chart selector named here must actually transition something.
            assert re.search(
                rf"\{re.escape(selector)}\b[^{{]*\{{[^}}]*transition:", css
            ) or re.search(rf"{re.escape(selector)}[^{{]*\{{[^}}]*transition", css), (
                f"{selector} is in a reduced-motion block but transitions nothing"
            )

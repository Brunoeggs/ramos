"""Touch selection persists; hover stays transient. And a session is a session.

Two questions settled before the chart work is frozen.

The touch half runs the SHIPPED `chart.js` under node against a DOM stub and
drives real pointer events through it, because the thing under test is
behaviour -- "does a tap survive the `pointerleave` the browser fires straight
after it" cannot be answered by reading the source, and the previous version of
this code carried a comment saying a tap should persist while the handler
cleared it unconditionally. `test_advisor_scenario.py` already established this
pattern: run the real file, skip where node is absent.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import tempfile
from datetime import date

import pytest

from ramos.api import charts


def _node() -> str | None:
    return shutil.which("node")


def _chart_js() -> str:
    root = pathlib.Path(charts.__file__).parent / "static" / "js"
    return (root / "chart.js").read_text(encoding="utf-8")


#: A DOM stub with exactly the surface `chart.js` touches, and nothing else.
#:
#: Hand-written rather than jsdom because this repository has no node
#: dependencies and is not about to acquire one to run four assertions. The
#: stub records what the script did; it makes no decisions of its own.
STUB = r"""
function attrNode(tag) {
  var el = {
    tag: tag, attrs: {}, children: [], listeners: {}, style: {}, value: "0",
    textContent: "", hidden: false, className: { baseVal: "" },
    getAttribute: function (k) { return k in this.attrs ? this.attrs[k] : null; },
    setAttribute: function (k, v) { this.attrs[k] = String(v); },
    removeAttribute: function (k) { delete this.attrs[k]; },
    hasAttribute: function (k) { return k in this.attrs; },
    appendChild: function (c) { this.children.push(c); return c; },
    addEventListener: function (type, fn) {
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    },
    dispatch: function (type, ev) {
      (this.listeners[type] || []).forEach(function (fn) { fn(ev || {}); });
    },
    getBoundingClientRect: function () {
      return { left: 0, top: 0, width: 1000, height: 380 };
    },
    querySelector: function () { return null; },
    querySelectorAll: function () { return []; },
    contains: function (other) { return other === this; },
    closest: function () { return null; },
    focus: function () {}, blur: function () {}
  };
  return el;
}

var DAYS = __DAYS__;
// The separator the SERVER packs with, substituted from
// `charts.SERIES_SEP` rather than written out here. A harness that feeds
// the script a format the server never produces proves nothing about the
// script, and this one did exactly that while the server used commas.
var SEP = __SEP__;
// The plot pads, substituted from `charts.PAD_*`. The stub publishes them
// on the figure because the SERVER does, and `xFor` below reads them back
// -- it used to hardcode 62 and 14, which is a third copy of the geometry
// living in the one file whose job is to catch copies of it disagreeing.
var PADS = __PADS__;

var svg = attrNode("svg");
// The real viewBox, substituted like the pads. It said 380 while
// `charts.HEIGHT` moved to 400, so the stub had stopped mirroring the
// server in the one dimension the tooltip placement reads.
svg.viewBox = { baseVal: { width: __W__, height: __H__ } };
var crossLine = attrNode("line");
var dot = attrNode("circle");
var cross = attrNode("g");
cross.setAttribute("hidden", "");
cross.querySelector = function (sel) {
  return sel === ".lc-cross-line" ? crossLine : null;
};
cross.querySelectorAll = function (sel) {
  return sel === ".lc-dot" ? [dot] : [];
};

var lineEl = attrNode("polyline");
lineEl.className = { baseVal: "lc-line q1" };
lineEl.setAttribute("data-d", DAYS.join(SEP));
lineEl.setAttribute("data-t", DAYS.map(function (_, i) {
  return (i + 1) + ".00%";
}).join(SEP));
lineEl.setAttribute("data-label", "Portfolio");
lineEl.setAttribute("data-key", "p");
lineEl.points = {
  numberOfItems: DAYS.length,
  getItem: function (i) { return { x: i, y: 100 + i }; }
};

var tip = attrNode("div");
var plot = attrNode("div");
var scrub = attrNode("input");
var readout = attrNode("output");

var figure = attrNode("figure");
figure.setAttribute("data-lc", "");
figure.setAttribute("data-pad-l", PADS.l);
figure.setAttribute("data-pad-r", PADS.r);
figure.setAttribute("data-pad-t", PADS.t);
figure.setAttribute("data-pad-b", PADS.b);
figure.setAttribute("data-days", DAYS.join(SEP));
figure.setAttribute("data-daylabels", DAYS.join(SEP));
figure.querySelector = function (sel) {
  return ({
    ".lc-svg": svg, ".lc-cross": cross, ".lc-tip": tip,
    ".lc-plot": plot, ".lc-scrub": scrub, ".lc-readout": readout
  })[sel] || null;
};
figure.querySelectorAll = function (sel) {
  if (sel === ".lc-line") return [lineEl];
  if (sel === ".lc-key") return [];
  return [];
};
figure.contains = function (node) {
  return node === figure || node === svg || node === scrub;
};

var outside = attrNode("div");

global.window = { matchMedia: function () { return { matches: false }; } };
global.document = {
  listeners: {},
  querySelectorAll: function (sel) {
    return sel === "[data-lc]" ? [figure] : [];
  },
  createElement: attrNode,
  createTextNode: function (text) {
    var node = attrNode("#text");
    node.textContent = text;
    return node;
  },
  addEventListener: function (type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  },
  dispatch: function (type, ev) {
    (this.listeners[type] || []).forEach(function (fn) { fn(ev || {}); });
  }
};

// Count every write to the live region BEFORE the script runs. A plain
// property cannot tell one write from ten identical ones, and how often
// this speaks is exactly what the announcement rule is about.
var announcements = 0;
(function () {
  var held = readout.textContent;
  Object.defineProperty(readout, "textContent", {
    get: function () { return held; },
    set: function (v) { held = v; announcements += 1; }
  });
})();

__CHART_JS__

// ---- the harness the assertions read -------------------------------------
function state() {
  return {
    hidden: cross.hasAttribute("hidden"),
    x1: crossLine.getAttribute("x1"),
    // A real HTMLInputElement coerces whatever is assigned to a string.
    // Read it the way the DOM would, or the stub reports a type no
    // browser ever produces.
    scrub: String(scrub.value),
    readout: readout.textContent,
    announcements: announcements,
    // What the script actually attached. Without this every assertion below
    // that reads only a HIDDEN final state would also pass against a script
    // that bailed out of setup and attached nothing at all -- the stub's
    // crosshair starts hidden, so "hidden" is its resting state.
    wired: Object.keys(svg.listeners).sort()
  };
}
// x position for an index, mirroring the script's own scale -- off the
// published pads, so this cannot drift from the server the way a literal
// 62 did. The stub publishes no `data-pos`, so the script takes its evenly
// spaced branch and this is the same arithmetic.
function xFor(i) {
  var n = Math.max(DAYS.length - 1, 1);
  return PADS.l + (i / n) * (1000 - PADS.l - PADS.r);
}
function clientXFor(i) { return xFor(i); }

var out = {};
__SCRIPT__
console.log(JSON.stringify(out));
"""


def _run(script: str, days: list[str]) -> dict:
    """Drive the shipped script under node and read back what the DOM became.

    Written to a FILE rather than passed to `node -e`. The program is the whole
    of `chart.js` plus the stub plus the case, and Windows caps a command line
    at about 32,767 characters -- which `chart.js` alone is already halfway to.
    Crossing it raises a WinError about the argument list rather than failing an
    assertion, so the suite would have started reporting an OS fault as a chart
    regression the next time the module grew.
    """
    program = (
        STUB.replace("__DAYS__", json.dumps(days))
        .replace("__SEP__", json.dumps(charts.SERIES_SEP))
        .replace("__W__", json.dumps(charts.WIDTH))
        .replace("__H__", json.dumps(charts.HEIGHT))
        .replace("__PADS__", json.dumps({
            "l": charts.PAD_L, "r": charts.PAD_R,
            "t": charts.PAD_T, "b": charts.PAD_B,
        }))
        .replace("__CHART_JS__", _chart_js())
        .replace("__SCRIPT__", script)
    )
    with tempfile.TemporaryDirectory() as box:
        path = pathlib.Path(box) / "case.js"
        path.write_text(program, encoding="utf-8")
        return _node_says(path)


def _node_says(path: pathlib.Path) -> dict:
    done = subprocess.run(
        [_node(), str(path)],
        capture_output=True,
        text=True,
        # utf-8 explicitly: the readout separator is a middle dot, and Windows
        # would otherwise decode it as cp1252 mojibake rather than fail.
        encoding="utf-8",
        # A script that never terminates must fail this test, not hang the run.
        timeout=60,
    )
    if done.returncode != 0:
        raise AssertionError(done.stderr[-2000:])
    lines = (done.stdout or "").strip().splitlines()
    assert lines, f"the case printed nothing; stderr was {done.stderr[-500:]!r}"
    return json.loads(lines[-1])


DAYS = [f"2026-01-{d:02d}" for d in range(1, 21)]


needs_node = pytest.mark.skipif(_node() is None, reason="node is not installed")

# Applied PER TEST, not to the module. Two of the cases below read the shipped
# source and the server's own markup and need no interpreter at all; under a
# module-wide mark they vanished on a runner without node, which is exactly the
# runner where the behavioural half is already unverified.


def _wired(out_state: dict) -> None:
    """The script attached its handlers.

    Every assertion in this file that reads only a HIDDEN final state would also
    pass against a script that bailed out of `setup` and attached nothing -- the
    stub's crosshair starts hidden, so hidden is its resting state and "the
    selection was cleared" and "nothing ever ran" are the same observation. A
    renamed selector or an early return would have been reported as a pass.
    """
    for event in ("pointerdown", "pointerleave", "pointermove", "pointerup"):
        assert event in out_state["wired"], (
            f"chart.js never attached {event}; this case tested nothing"
        )


# ======================================================== mouse stays transient


@needs_node
def test_a_mouse_leaving_the_plot_clears_the_crosshair():
    """A hover is a question the pointer asks in passing. When it goes, the
    answer goes -- otherwise a crosshair stands on a chart nobody is reading."""
    out = _run(
        """
        svg.dispatch("pointermove", {clientX: clientXFor(5), pointerType: "mouse"});
        out.during = state();
        svg.dispatch("pointerleave", {pointerType: "mouse"});
        out.after = state();
        """,
        DAYS,
    )
    assert out["during"]["hidden"] is False, "the hover drew nothing"
    assert out["after"]["hidden"] is True, "a mouse hover became sticky"


@needs_node
def test_a_mouse_hover_does_not_survive_a_second_leave():
    """Guarding against the obvious wrong fix: making every interaction sticky
    to solve touch."""
    out = _run(
        """
        svg.dispatch("pointermove", {clientX: clientXFor(3), pointerType: "mouse"});
        out.first = state();
        svg.dispatch("pointerleave", {pointerType: "mouse"});
        svg.dispatch("pointermove", {clientX: clientXFor(9), pointerType: "mouse"});
        out.second = state();
        svg.dispatch("pointerleave", {pointerType: "mouse"});
        out.after = state();
        """,
        DAYS,
    )
    _wired(out["after"])
    # Both hovers must actually have drawn, or "hidden at the end" is just the
    # stub's resting state and this asserts nothing.
    assert out["first"]["hidden"] is False
    assert out["second"]["hidden"] is False
    assert out["second"]["x1"] != out["first"]["x1"]
    assert out["after"]["hidden"] is True


# ============================================================= touch persists


@needs_node
def test_a_touch_tap_survives_the_pointerleave_that_follows_it():
    """THE DEFECT THIS PASS EXISTS FOR.

    A browser fires `pointerleave` immediately after `pointerup` on touch, and
    the handler was `clear` unconditionally -- so a tap painted a value and the
    same gesture erased it. The comment beside it already said a tap should
    keep its value; the handler did not, which is the second time in this
    codebase a chart comment has described behaviour the code did not have.
    """
    out = _run(
        """
        svg.dispatch("pointerdown", {clientX: clientXFor(7), pointerType: "touch"});
        out.tapped = state();
        svg.dispatch("pointerleave", {pointerType: "touch"});
        out.after = state();
        """,
        DAYS,
    )
    assert out["tapped"]["hidden"] is False, "the tap drew nothing"
    assert out["after"]["hidden"] is False, "the tap was erased by the leave"
    assert out["after"]["x1"] == out["tapped"]["x1"], "the selection moved"


@needs_node
def test_a_second_tap_moves_the_selection():
    out = _run(
        """
        svg.dispatch("pointerdown", {clientX: clientXFor(4), pointerType: "touch"});
        out.first = state();
        svg.dispatch("pointerleave", {pointerType: "touch"});
        svg.dispatch("pointerdown", {clientX: clientXFor(15), pointerType: "touch"});
        svg.dispatch("pointerleave", {pointerType: "touch"});
        out.second = state();
        """,
        DAYS,
    )
    assert out["second"]["hidden"] is False
    assert out["first"]["x1"] != out["second"]["x1"], "the second tap did nothing"


@needs_node
def test_a_touch_drag_moves_the_selection_and_keeps_it():
    """`pointermove` fires for touch only while the contact is held, so a drag
    is a moving selection rather than a hover."""
    out = _run(
        """
        svg.dispatch("pointerdown", {clientX: clientXFor(2), pointerType: "touch"});
        svg.dispatch("pointermove", {clientX: clientXFor(12), pointerType: "touch"});
        out.dragged = state();
        svg.dispatch("pointerleave", {pointerType: "touch"});
        out.after = state();
        """,
        DAYS,
    )
    assert out["after"]["hidden"] is False
    assert out["after"]["x1"] == out["dragged"]["x1"]


@needs_node
def test_a_selected_observation_is_a_real_supplied_one():
    """Every x the crosshair can take is one of the drawn points' own
    positions. A tap between two observations snaps to the nearer, never to a
    position between them."""
    out = _run(
        """
        out.positions = [];
        for (var i = 0; i < DAYS.length; i++) out.positions.push(xFor(i));
        // A tap a third of the way between two observations.
        var between = (xFor(6) + xFor(7)) / 2 - 1;
        svg.dispatch("pointerdown", {clientX: between, pointerType: "touch"});
        svg.dispatch("pointerleave", {pointerType: "touch"});
        out.after = state();
        """,
        DAYS,
    )
    positions = [round(p, 6) for p in out["positions"]]
    assert round(float(out["after"]["x1"]), 6) in positions, (
        "the crosshair landed between two observations"
    )


@needs_node
def test_a_tap_outside_the_figure_puts_the_selection_down():
    out = _run(
        """
        svg.dispatch("pointerdown", {clientX: clientXFor(8), pointerType: "touch"});
        svg.dispatch("pointerleave", {pointerType: "touch"});
        out.held = state();
        document.dispatch("pointerdown", {target: outside});
        out.after = state();
        """,
        DAYS,
    )
    assert out["held"]["hidden"] is False
    assert out["after"]["hidden"] is True, "a tap elsewhere did not dismiss it"


@needs_node
def test_escape_puts_the_selection_down():
    out = _run(
        """
        svg.dispatch("pointerdown", {clientX: clientXFor(8), pointerType: "touch"});
        svg.dispatch("pointerleave", {pointerType: "touch"});
        out.held = state();
        document.dispatch("keydown", {key: "Escape"});
        out.after = state();
        """,
        DAYS,
    )
    _wired(out["after"])
    assert out["held"]["hidden"] is False, "there was no selection to dismiss"
    assert out["after"]["hidden"] is True


# ====================================================== the keyboard path holds


@needs_node
def test_the_scrubber_still_announces_and_its_reading_persists():
    """The accessible path must not regress: arrowing announces, and tabbing
    away does not erase the answer a reader just asked for."""
    out = _run(
        """
        scrub.value = "11";
        scrub.dispatch("input", {});
        out.scrubbed = state();
        scrub.dispatch("blur", {});
        out.after = state();
        """,
        DAYS,
    )
    assert out["scrubbed"]["readout"], "the scrubber announced nothing"
    assert DAYS[11] in out["scrubbed"]["readout"]
    assert out["after"]["hidden"] is False, "tabbing away erased the reading"


@needs_node
def test_a_mouse_hover_after_a_touch_selection_returns_to_it():
    """On a hybrid device a hover is still transient, and leaving returns to
    whatever was deliberately selected rather than wiping the chart."""
    out = _run(
        """
        svg.dispatch("pointerdown", {clientX: clientXFor(5), pointerType: "touch"});
        svg.dispatch("pointerleave", {pointerType: "touch"});
        out.selected = state();
        svg.dispatch("pointermove", {clientX: clientXFor(17), pointerType: "mouse"});
        out.hovering = state();
        svg.dispatch("pointerleave", {pointerType: "mouse"});
        out.after = state();
        """,
        DAYS,
    )
    assert out["hovering"]["x1"] != out["selected"]["x1"], "the hover did nothing"
    assert out["after"]["hidden"] is False
    assert out["after"]["x1"] == out["selected"]["x1"], (
        "leaving did not return to the selected observation"
    )


# ============================== a timeframe change cannot leave a stale reading


def test_a_timeframe_change_is_a_navigation_so_no_selection_can_survive_it():
    """The strongest form of the guarantee, and it is structural.

    The timeframe control is a list of LINKS, so changing it is a document
    navigation: the script is re-evaluated against new markup and there is no
    prior state for a stale tooltip to come from. An in-place JS update would
    have had to clear the selection explicitly and could have forgotten to.
    """
    from ramos.api import analytics as a_screen
    from ramos.comparison import timeframes

    offers = timeframes.offers(
        anchor=date(2026, 9, 30), earliest=date(2020, 1, 2)
    )
    html = a_screen._frames("P1", None, offers, "1y")
    assert "<a href=" in html, "the timeframe control is not a link"
    assert "onclick" not in html and "data-window-js" not in html

    source = _chart_js()
    for hazard in ("history.pushState", "fetch(", "XMLHttpRequest"):
        assert hazard not in source, (
            f"chart.js does {hazard}, so a timeframe change would not reload"
        )


@needs_node
def test_the_selection_state_is_per_figure_and_starts_empty():
    """Two charts on one screen must not share a selection, and neither may
    start with one."""
    out = _run(
        """
        out.initial = state();
        """,
        DAYS,
    )
    assert out["initial"]["hidden"] is True
    source = _chart_js()
    setup = source[source.index("function setup(") :]
    assert "var selected = null;" in setup, (
        "the selection is not scoped to one figure's setup"
    )

@needs_node
def test_the_slider_goes_back_with_the_selection():
    """The defect three reviewers found in this pass's own first version.

    `pointermove` writes `scrub.value` for EVERY pointer type, hover included.
    So on a hybrid device a mouse passing over a standing selection dragged the
    thumb away with it, and `restore()` repainted the crosshair without taking
    the slider back: the crosshair named one session while the thumb sat on
    another, and the next arrow key stepped from the one the reader never chose.

    It survived because nothing in this file read `scrub` at all -- forcing
    `scrub.value = 0` inside `pointermove` failed no test in the suite.
    """
    out = _run(
        """
        scrub.value = "5";
        scrub.dispatch("input", {});
        out.selected = state();
        svg.dispatch("pointermove", {clientX: clientXFor(17), pointerType: "mouse"});
        out.hovering = state();
        svg.dispatch("pointerleave", {pointerType: "mouse"});
        out.after = state();
        """,
        DAYS,
    )
    _wired(out["after"])
    assert out["selected"]["scrub"] == "5"
    assert out["hovering"]["scrub"] != "5", "the hover did not move the slider"
    assert out["after"]["scrub"] == "5", (
        "the slider stayed where the hover left it, so the next arrow key would "
        "move from a session the reader never selected"
    )
    assert out["after"]["x1"] == out["selected"]["x1"]


@needs_node
def test_a_touch_gesture_announces_where_it_ended_not_where_it_began():
    """A drag moves the crosshair through `pointermove`, which deliberately does
    NOT announce -- one utterance per pointer sample is the failure the module's
    deliberate-interaction rule exists to prevent. Without an announcement at
    the END of the gesture the live readout went on naming the session the drag
    started from while the crosshair showed where it finished: the visible state
    and the spoken state disagreeing, which is the one thing a chart may not do.
    """
    out = _run(
        """
        svg.dispatch("pointerdown", {clientX: clientXFor(4), pointerType: "touch"});
        out.tapped = state();
        svg.dispatch("pointermove", {clientX: clientXFor(15), pointerType: "touch"});
        out.dragged = state();
        svg.dispatch("pointerup", {clientX: clientXFor(15), pointerType: "touch"});
        svg.dispatch("pointerleave", {pointerType: "touch"});
        out.after = state();
        """,
        DAYS,
    )
    _wired(out["after"])
    assert DAYS[4] in out["tapped"]["readout"]
    # Mid-drag the readout is deliberately still the tap's: no announcement per
    # sample. The gesture ending is what reconciles them.
    assert DAYS[15] in out["after"]["readout"], (
        "the readout still names the session the drag started from"
    )
    assert out["after"]["hidden"] is False

def test_the_plot_keeps_horizontal_touch_movement_for_itself():
    """No node: a fact about the stylesheet, and the one this file's drag cases
    rest on.

    A browser claims a horizontal touch drag for panning after a few pixels
    unless the element says otherwise, firing `pointercancel` and ending the
    gesture. So without `touch-action` the drag behaviour `chart.js` implements
    -- and that the cases above exercise through a stub with no such rule --
    would be reachable from the harness and from nowhere a reader could stand.
    Tests asserting behaviour the CSS forbids is the worst shape of green.

    `pan-y` and not `none`: vertical scrolling stays the page's, or a reader
    cannot scroll past a full-width chart.
    """
    css = (
        pathlib.Path(charts.__file__).parent / "static" / "css" / "screens.css"
    ).read_text(encoding="utf-8")
    rule = css[css.index(".lc-svg {") :]
    rule = rule[: rule.index("}")]
    assert "touch-action: pan-y" in rule, (
        "the plot surrenders horizontal touch movement, so a drag never starts"
    )

@needs_node
def test_a_tap_speaks_once_and_a_drag_speaks_once_more():
    """How OFTEN the live region is written, which no test here could see.

    `pointerdown` announces the tap and `pointerup` announces the end of the
    gesture, so a plain tap -- one contact, one session, nothing moved -- said
    the same sentence twice. That is the per-sample chatter the deliberate-
    interaction rule exists to prevent, arriving at a slower rate and therefore
    less obviously. A drag genuinely has two things to say and says two.
    """
    tap = _run(
        """
        svg.dispatch("pointerdown", {clientX: clientXFor(6), pointerType: "touch"});
        svg.dispatch("pointerup", {clientX: clientXFor(6), pointerType: "touch"});
        svg.dispatch("pointerleave", {pointerType: "touch"});
        out.after = state();
        """,
        DAYS,
    )
    _wired(tap["after"])
    assert tap["after"]["announcements"] == 1, (
        "a tap that moved nowhere announced the same session twice"
    )

    drag = _run(
        """
        svg.dispatch("pointerdown", {clientX: clientXFor(6), pointerType: "touch"});
        svg.dispatch("pointermove", {clientX: clientXFor(7), pointerType: "touch"});
        svg.dispatch("pointermove", {clientX: clientXFor(14), pointerType: "touch"});
        svg.dispatch("pointerup", {clientX: clientXFor(14), pointerType: "touch"});
        svg.dispatch("pointerleave", {pointerType: "touch"});
        out.after = state();
        """,
        DAYS,
    )
    # Two: the tap it began as, and where it ended. NOT one per sample -- two
    # `pointermove`s passed through without speaking.
    assert drag["after"]["announcements"] == 2, drag["after"]["announcements"]
    assert DAYS[14] in drag["after"]["readout"]


@needs_node
def test_a_mouse_dragging_across_the_plot_never_speaks():
    """The pairing this rule was written for: a mouse and a screen reader
    together. Tens of samples a second, and not one of them may announce."""
    out = _run(
        """
        for (var i = 0; i < 18; i += 1) {
          svg.dispatch("pointermove", {clientX: clientXFor(i), pointerType: "mouse"});
        }
        out.after = state();
        """,
        DAYS,
    )
    _wired(out["after"])
    assert out["after"]["hidden"] is False, "the hover drew nothing"
    assert out["after"]["announcements"] == 0, (
        "a mouse moving across the plot announced "
        f"{out['after']['announcements']} times"
    )

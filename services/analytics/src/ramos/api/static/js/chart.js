/* The large multi-series chart — progressive enhancement only.
 *
 * The chart is drawn on the server: both axes, every line, the legend with its
 * end labels, and the full data table are all in the HTML before this file
 * loads. If it fails to load, the page is a static chart plus a table, which is
 * complete rather than broken. `stats.js` and `risk.js` state the same contract
 * and this follows them.
 *
 * What it adds, and nothing else:
 *   1. A crosshair and a tooltip that follow a pointer across the plot.
 *   2. The same readout driven by the native range scrubber, which is the
 *      keyboard and touch path.
 *   3. Clicking a legend key emphasises that line.
 *
 * Three things it deliberately does NOT do:
 *
 *   - **No arithmetic.** Not one return, not one cumulative sum. Every value it
 *     shows was measured by Phase 2 and travels pre-formatted in `data-t`. Two
 *     implementations of the same arithmetic is how a chart and the table under
 *     it come to disagree, which `risk.js` already refuses for the same reason.
 *
 *   - **No formatting.** Every string it displays was formatted by
 *     `ramos/deliverables/format.py` on the way out and travels in `data-t` and
 *     `data-daylabels`. A `toFixed(2)` here would be a second formatter, and a
 *     second formatter is how the same figure ends up with two last digits.
 *
 *   - **No eased position.** The crosshair and tooltip are placed with an
 *     immediate `transform`; only opacity is transitioned. An eased translate
 *     chasing a pointer reads as the chart being slow, not as polish, and
 *     `transform` is deliberately outside the global reduced-motion allow-list
 *     so it snaps for a reader who asked for that.
 *
 * The attribute contract, which is a three-file agreement with `api/charts.py`
 * and `screens.css`. Renaming any of these breaks the enhancement silently:
 *   figure:   [data-lc] [data-days] [data-daylabels] [data-dim]
 *   line:     .lc-line  [data-d] [data-t] [data-label] [data-key] [data-on]
 *   parts:    .lc-svg .lc-cross .lc-cross-line .lc-dot .lc-tip .lc-scrub
 *             .lc-readout .lc-key[data-series]
 */
(function () {
  // The em dash the static table already uses for a session a subject has no
  // value on. Not formatted arithmetic -- a literal, so this stays the
  // no-JavaScript-formats-a-number module it says it is.
  var NONE = "\u2014";

  "use strict";

  var DOT_R = 3.5;

  // **The server packs every per-point list with `|`, not `,`.**
  //
  // A comma is a thousands separator. `data-t` carries values already spelled
  // by the house formatter, and `format.money` is `f"{n:,.2f}"` -- so a balance
  // of 12,345.67 split into TWO tokens where its day contributed one, and every
  // later value paired with the wrong date. The plotted line is a separate
  // attribute and stayed correct, which is why this read as a tooltip bug
  // rather than as a broken chart. See `charts.SERIES_SEP`, which refuses to
  // emit a value containing the separator rather than trusting that none can.
  var SEP = "|";

  function split(value) {
    return value ? value.split(SEP) : [];
  }

  function num(value, fallback) {
    var n = parseFloat(value);
    return isFinite(n) ? n : fallback;
  }

  function reduced() {
    return (
      window.matchMedia &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    );
  }

  function setup(figure) {
    var svg = figure.querySelector(".lc-svg");
    var cross = figure.querySelector(".lc-cross");
    var tip = figure.querySelector(".lc-tip");
    var plot = figure.querySelector(".lc-plot");
    var scrub = figure.querySelector(".lc-scrub");
    var readout = figure.querySelector(".lc-readout");
    if (!svg || !cross) return;

    var days = split(figure.getAttribute("data-days"));
    var labels = split(figure.getAttribute("data-daylabels"));
    if (!days.length) return;

    // One pass over the DOM, not one per pointer event. Each line's values and
    // its pre-formatted strings are read once and kept.
    var lines = [].slice.call(figure.querySelectorAll(".lc-line")).map(function (el) {
      var own = split(el.getAttribute("data-d"));
      var text = split(el.getAttribute("data-t"));
      // The formatted string and nothing else. There is no raw value here, and
      // that is the point: the dot's y position is read off this polyline's own
      // `points` by `yOf`, which is the only construction under which the
      // crosshair cannot land somewhere the line is not.
      var by = {};
      for (var i = 0; i < own.length; i++) {
        by[own[i]] = { t: text[i] };
      }
      return {
        el: el,
        label: el.getAttribute("data-label") || "",
        key: el.getAttribute("data-key") || "",
        slot: (el.className.baseVal || el.getAttribute("class") || "").split(/\s+/)
          .filter(function (c) { return /^q[1-5]$/.test(c); })[0] || "q1",
        by: by
      };
    });
    if (!lines.length) return;

    var dots = [].slice.call(cross.querySelectorAll(".lc-dot"));
    var line = cross.querySelector(".lc-cross-line");

    // The geometry the server used. **Read from the figure, not assumed.**
    //
    // The comment here used to claim the pads came off the viewBox when only
    // the width and height did; all four were hardcoded. That made
    // `charts.PAD_L` a number which, if it ever moved in Python, would map a
    // pointer to the wrong date with the line still drawn correctly -- and
    // RC16.1.2 moves it, to make room for the axis titles. It is no longer a
    // constant at all: `charts._pad_left` sizes it per chart from the labels
    // that chart will draw, so there is nothing here that COULD be hardcoded.
    //
    // **The fallbacks are the OLD values, not the current ones.** A figure
    // carrying no `data-pad-*` is markup rendered before this release, and
    // that markup was drawn with 62/14/14/34 -- so those are the numbers
    // that line up with it. Using today's would be confidently wrong for the
    // one case the fallback exists to serve. In practice it is unreachable:
    // `design.asset()` cache-busts this script by mtime, so new markup
    // cannot pair with old script or the reverse except through bfcache.
    var box = svg.viewBox.baseVal;
    var padL = num(figure.getAttribute("data-pad-l"), 62);
    var padR = num(figure.getAttribute("data-pad-r"), 14);
    var padT = num(figure.getAttribute("data-pad-t"), 14);
    var padB = num(figure.getAttribute("data-pad-b"), 34);
    var plotW = box.width - padL - padR;

    // **Where each session actually sits on the axis, as the server placed it.**
    //
    // Position in the DRAWN SAMPLE is only a faithful proxy for position in time
    // while the sample is evenly spaced, and `pipeline.analytics.chart_indexes`
    // keeps each bucket's extremes, so it is not: two adjacent drawn points can
    // be one session apart or twenty. The server already lays the axis out on
    // each point's true session ordinal when it has one. This read used to
    // assume even spacing unconditionally, so on the Analytics growth and
    // drawdown charts the crosshair and its dots were drawn at a different x
    // from the line itself.
    var pos = split(figure.getAttribute("data-pos")).map(function (v) {
      return parseFloat(v);
    });
    // Length AND finiteness. A list of the right length carrying one
    // unparseable token would otherwise give `xOf` a NaN, and a crosshair at
    // NaN simply does not render -- an interaction that silently stops
    // working, which is the shape of defect this whole change removes.
    var even =
      pos.length !== days.length ||
      pos.some(function (v) { return !isFinite(v); });

    function fractionAt(index) {
      if (even) return index / Math.max(days.length - 1, 1);
      return pos[index];
    }

    function xOf(index) {
      return padL + fractionAt(index) * plotW;
    }

    // The y scale is recovered from a drawn point rather than recomputed: the
    // dots must land exactly on the polyline the server drew, and inferring the
    // scale from two of its own points is the only way to guarantee that without
    // duplicating the tick arithmetic.
    function yOf(lineData, day) {
      var points = lineData.el.points;
      var own = split(lineData.el.getAttribute("data-d"));
      var i = own.indexOf(day);
      if (i < 0 || !points || i >= points.numberOfItems) return null;
      return points.getItem(i).y;
    }

    function paint(index, announce) {
      if (index < 0) index = 0;
      if (index > days.length - 1) index = days.length - 1;
      var day = days[index];
      var x = xOf(index);

      line.setAttribute("x1", x);
      line.setAttribute("x2", x);

      var rows = [];
      for (var i = 0; i < lines.length; i++) {
        var got = lines[i].by[day];
        var dot = dots[i];
        var y = got && dot ? yOf(lines[i], day) : null;
        if (y === null) {
          if (dot) dot.setAttribute("r", 0);
          // The row is still emitted, carrying the absence. Dropping it made a
          // subject with no session on this date indistinguishable from a chart
          // that has one line fewer -- and the static data table below renders
          // exactly this absence, so the two paths disagreed about the same cell.
          rows.push({
            slot: lines[i].slot,
            label: lines[i].label,
            text: NONE,
            absent: true,
          });
          continue;
        }
        dot.setAttribute("r", DOT_R);
        dot.setAttribute("cx", x);
        dot.setAttribute("cy", y);
        rows.push({ slot: lines[i].slot, label: lines[i].label, text: got.t });
      }

      cross.removeAttribute("hidden");

      if (tip && plot) {
        // Built as DOM nodes with `textContent`, never as an HTML string.
        //
        // The reason is specific and was a live stored-XSS bug. A series label is
        // a model's own name — free text somebody typed into the builder. The
        // server escapes it correctly on the way out, so the attribute really
        // does read `data-label="&lt;img src=x onerror=...&gt;"`. But
        // `getAttribute` returns the value the *parser* decoded, which is the
        // original `<img src=x onerror=...>` again — and concatenating that into
        // `innerHTML` parses it a second time, as markup. Escaping is not a
        // property a value carries; it belongs to one crossing into one context,
        // and this was a second crossing with no escaping of its own.
        //
        // `textContent` cannot parse markup at all, so the bug cannot come back
        // by someone forgetting a helper. `day`, `labels[index]` and the `data-t`
        // strings go through it for the same reason — they are server-formatted
        // today, and a sink that is only safe while its inputs stay trusted is
        // the arrangement that just failed here.
        tip.textContent = "";
        var head = document.createElement("div");
        head.className = "lc-tip-day";
        head.textContent = labels[index] || day;
        tip.appendChild(head);
        for (var r = 0; r < rows.length; r++) {
          var row = document.createElement("div");
          row.className = "lc-tip-row";

          var left = document.createElement("span");
          var swatch = document.createElement("span");
          swatch.className = "lc-tip-sw " + rows[r].slot;
          left.appendChild(swatch);
          left.appendChild(document.createTextNode(rows[r].label));

          var value = document.createElement("span");
          value.className = "lc-tip-v";
          if (rows[r].absent) value.setAttribute("data-absent", "1");
          value.textContent = rows[r].text;

          row.appendChild(left);
          row.appendChild(value);
          tip.appendChild(row);
        }
        tip.hidden = false;
        // Placed in CSS pixels from the plot's own box, flipping to the left of
        // the crosshair near the right edge so it never leaves the figure.
        var rect = plot.getBoundingClientRect();
        var scale = rect.width / box.width;
        var px = x * scale;
        var flip = px > rect.width - tip.offsetWidth - 16;
        tip.style.transform =
          "translate(" +
          Math.round(flip ? px - tip.offsetWidth - 12 : px + 12) +
          "px," +
          Math.round(padT * scale) +
          "px)";
      }

      // **`announce`, not `if (readout)`.** This is the polite live region and
      // it is written only when a discrete, deliberate action asked for a
      // reading: a scrubber keypress or drag step, or a touch tap. Pointer
      // movement calls `paint(index)` with no second argument and reaches none of
      // this. The condition used to be the element's mere existence, so every
      // pointer sample rewrote it.
      if (readout && announce) {
        // One sentence, from the same server-formatted strings the tooltip uses.
        var parts = [labels[index] || day];
        for (var k = 0; k < rows.length; k++) {
          // "no value" rather than the em dash: a lone dash is announced
          // inconsistently across screen readers and by some not at all, which
          // would turn a stated absence back into a silent omission.
          parts.push(
            rows[k].label + " " + (rows[k].absent ? "no value" : rows[k].text)
          );
        }
        var sentence = parts.join(" · ");
        readout.textContent = sentence;
        /* The slider's OWN announcement. Without `aria-valuetext` a range
         * input announces its raw value -- "412" -- because that is what it
         * is. The reader then hears a meaningless ordinal before the live
         * region catches up, and on a slider that IS the value they are
         * moving through, the date is the only useful name it has. */
        if (scrub) scrub.setAttribute("aria-valuetext", sentence);
      }
    }

    /* The one piece of interaction state on this chart: the index of a
     * DELIBERATE selection, or null.
     *
     * A hover is a question -- the pointer is passing over and the answer goes
     * away with it. A tap is a statement: on a touch screen there is no hover
     * at all, so the tap IS how a reader asks to see a value, and erasing it
     * the instant the finger lifts leaves nothing behind. The two need
     * different lifetimes, and one nullable index is the whole difference.
     *
     * Set by a touch tap or drag, and by the scrubber, which is deliberate for
     * the same reason. NEVER by a mouse or pen hover -- making desktop hover
     * sticky to solve touch would leave a crosshair standing on a chart the
     * reader has moved away from. */
    var selected = null;
    /* Where the current touch contact started, so the end of a gesture can tell
     * a tap (already announced) from a drag (not yet). */
    var began = null;

    function clear() {
      cross.setAttribute("hidden", "");
      if (tip) tip.hidden = true;
    }

    /* What a transient interaction ending should do. With a deliberate
     * selection standing, it returns to that selection rather than wiping the
     * chart; with none, it clears as before. */
    function restore() {
      if (selected === null) {
        clear();
        return;
      }
      paint(selected);
      /* And the slider goes back with it. `pointermove` writes `scrub.value`
       * for EVERY pointer type, hover included, so without this a mouse passing
       * over a standing selection left the thumb at the hover index: the
       * crosshair said one session, the thumb said another, and the next arrow
       * key moved from the one the reader had not chosen. */
      if (scrub) scrub.value = selected;
    }

    function dismiss() {
      selected = null;
      clear();
    }

    function indexFromClientX(clientX) {
      var rect = svg.getBoundingClientRect();
      if (!rect.width) return 0;
      var user = ((clientX - rect.left) / rect.width) * box.width;
      var n = Math.max(days.length - 1, 1);
      var ratio = Math.max(0, Math.min(1, (user - padL) / plotW));
      if (even) return Math.round(ratio * n);
      // Unevenly spaced: scaling the ratio back is not the inverse of `xOf`, so
      // the nearest published position is what a pointer landed on. Linear
      // rather than a bisection because the arrays here are at most a few
      // hundred long and a scan cannot go wrong at a tie.
      var best = 0, gap = Infinity;
      for (var i = 0; i < pos.length; i++) {
        var away = Math.abs(pos[i] - ratio);
        if (away < gap) { gap = away; best = i; }
      }
      return best;
    }

    // --- pointer. `pointermove` covers mouse, pen and touch-drag in one.
    //
    // **`paint(i)` and never `paint(i, true)`.** The second argument is what
    // writes the live region, and pointer movement must not. A pointer emits tens
    // of samples a second and the readout is `aria-live="polite"`, so binding the
    // two produces a continuous stream of announcements for anyone using a mouse
    // and a screen reader together -- which is a common pairing, not an edge
    // case. Exactly three callers pass true, and each is one DELIBERATE act
    // rather than a sample of a continuous one: the scrubber's `input`, which
    // fires once per keypress or drag step; a touch `pointerdown`, which is a
    // tap; and a touch `pointerup`, which is a gesture ending. That is the rate
    // a spoken readout can carry.
    //
    // The slider is moved in step with the pointer so that arrowing onward
    // continues from where the reader is looking. Setting `.value` does not
    // dispatch `input`, so this does not reach the readout by that route.
    //
    // It follows a HOVER too, which is why `restore` below has to take the
    // slider back: without that, a mouse passing over a standing selection left
    // the thumb somewhere the crosshair was not.
    svg.addEventListener("pointermove", function (event) {
      var index = indexFromClientX(event.clientX);
      paint(index);
      if (scrub) scrub.value = index;
      /* A touch drag is a moving selection, not a hover: the finger is still
       * down and the reader is still asking. `pointermove` fires for touch only
       * while the contact is held, so this cannot be reached by a hover.
       *
       * How far a drag gets on a real device is up to `touch-action`, which
       * `.lc-svg` sets to `pan-y` -- vertical scrolling still belongs to the
       * page, horizontal movement to the chart. Without that declaration the
       * browser claims the drag for panning after a few pixels and only the tap
       * and the scrubber work; the behaviour below would have been reachable
       * only from the test harness. */
      if (event.pointerType === "touch") selected = index;
    });

    /* **`restore`, not `clear`.** This was `clear` unconditionally, and on
     * touch the browser fires `pointerleave` immediately after `pointerup` --
     * so the tap painted a value and the leave erased it in the same gesture.
     * The comment below already said a tap should keep its value; the handler
     * did not. A mouse leaving still clears, because `selected` is null for a
     * hover and `restore` falls through to `clear`. */
    svg.addEventListener("pointerleave", restore);

    /* The end of a touch gesture announces once.
     *
     * A drag moves `selected` through `pointermove`, which deliberately does
     * NOT announce -- one utterance per sample is the failure this module's
     * rule about deliberate interactions exists to prevent. But without this
     * the readout went on naming the session the drag started from while the
     * crosshair showed where it ended: the visible state and the spoken state
     * disagreeing, which is the one thing a chart may never do. */
    svg.addEventListener("pointerup", function (event) {
      if (event.pointerType !== "touch" || selected === null) return;
      /* Only when the gesture MOVED. A plain tap has already announced from
       * `pointerdown`, and saying the same session twice for one contact is the
       * per-sample chatter this rule exists to prevent, just at a slower rate. */
      if (selected === began) return;
      paint(selected, true);
    });

    // A touch tap reads a value and KEEPS it, rather than flashing it away.
    // Deliberate and discrete, so this one does announce.
    svg.addEventListener("pointerdown", function (event) {
      if (event.pointerType === "touch") {
        var index = indexFromClientX(event.clientX);
        selected = index;
        began = index;
        paint(index, true);
        if (scrub) scrub.value = index;
      }
    });

    // --- the scrubber: the keyboard and touch path, and the only thing that
    // drives the live region. Arrow keys, Home, End and the Page keys all work
    // natively on a range input; nothing is bound for them here.
    if (scrub) {
      scrub.addEventListener("input", function () {
        /* `true` is the whole point of this handler and it was missing.
         * `paint` writes the live region only when asked to, and the comment
         * above claimed this was the caller that asks -- it was not, so a
         * keyboard reader moved the slider and heard nothing at all. The
         * tooltip updated, which is why it looked as though it worked. */
        var index = parseInt(scrub.value, 10) || 0;
        /* Deliberate, like a tap: a reader who has arrowed to a session has
         * asked for it, and tabbing away should not erase the answer. */
        selected = index;
        paint(index, true);
      });
      /* Leaving the slider returns to whatever is deliberately selected --
       * which, after a scrub, is where the slider was left. */
      scrub.addEventListener("blur", restore);
    }

    /* Two ways to put a deliberate selection down again.
     *
     * A tap anywhere outside the figure, which is what a touch reader reaches
     * for, and Escape, which is what content shown on hover has to answer to.
     * Without either, a tapped crosshair would stand until the page changed. */
    document.addEventListener("pointerdown", function (event) {
      if (selected !== null && !figure.contains(event.target)) dismiss();
    });
    document.addEventListener("keydown", function (event) {
      /* Guarded on a standing selection, because this listener is on the
       * document and fires for every Escape on the page. Unguarded, closing an
       * unrelated menu also wiped the crosshair of a chart the reader had the
       * pointer on. */
      if (selected === null) return;
      if (event.key === "Escape" || event.key === "Esc") dismiss();
    });

    // --- legend emphasis. A press, not a hover: hovering a legend to dim four
    // lines is a state change a reader did not ask for, and on touch there is no
    // hover at all.
    figure.querySelectorAll(".lc-key").forEach(function (key) {
      key.addEventListener("click", function () {
        var wanted = key.getAttribute("data-series");
        var already = key.getAttribute("aria-pressed") === "true";
        figure.querySelectorAll(".lc-key").forEach(function (other) {
          other.setAttribute("aria-pressed", "false");
        });
        lines.forEach(function (l) {
          l.el.removeAttribute("data-on");
        });
        if (already) {
          figure.removeAttribute("data-dim");
          return;
        }
        key.setAttribute("aria-pressed", "true");
        figure.setAttribute("data-dim", "");
        lines.forEach(function (l) {
          if (l.key === wanted) l.el.setAttribute("data-on", "");
        });
      });
    });

    // Nothing is painted on load: an un-hovered chart should look like the
    // server drew it. The readout already carries the last session's values from
    // the server, so it is not empty either.
    if (reduced()) figure.setAttribute("data-reduced", "");
  }

  var figures = document.querySelectorAll("[data-lc]");
  for (var i = 0; i < figures.length; i++) setup(figures[i]);
})();

/* The risk-and-reward scatter: a tooltip, and nothing else.
 *
 * THIS FILE DRAWS NOTHING AND COMPUTES NOTHING. Every bubble is a
 * server-rendered `<circle>` that already carries its own position, its own
 * radius and its own colour, and every string this shows was formatted by
 * `ramos/deliverables/format.py` on the way out and travels in a `data-`
 * attribute. There is no raw number here to round differently from the table.
 *
 * It follows `funds.js` and `chart.js` rather than inventing a third idiom:
 * read `data-` attributes, build DOM nodes with `textContent`, toggle
 * attributes on server-drawn elements and let the stylesheet decide what they
 * mean. Nothing is ever assigned to `innerHTML`. That is deliberate beyond
 * tidiness -- this application shipped a stored XSS once, where a model's name
 * was escaped into an attribute, read back with `getAttribute` (which returns
 * what the parser DECODED) and concatenated into `innerHTML`, where it parsed a
 * second time as markup. A file that never writes markup cannot bring it back.
 *
 * ACCESSIBILITY. The SVG is `aria-hidden` and carries no tab stops, and that is
 * the decision rather than an omission. The accessible reading of this chart is
 * the table below it, which carries every holding, every figure and the window
 * -- including the holdings whose label would not fit beside their bubble.
 * Making the circles focusable would add one tab stop per holding whose only
 * effect is to tint a shape screen readers are told to ignore, which is the
 * same trade `funds.js` already declined for the fund ring's legend.
 */
(function () {
  "use strict";

  var figures = document.querySelectorAll("[data-scatter]");
  if (!figures.length) return;

  Array.prototype.forEach.call(figures, function (fig) {
    var tip = fig.querySelector(".sc-tip");
    var dots = fig.querySelectorAll(".sc-dot");
    if (!tip || !dots.length) return;

    /* One row of the tooltip: a label and its already-formatted value. */
    function row(label, value) {
      if (!value) return null;
      var line = document.createElement("div");
      line.className = "sc-tip-row";
      var k = document.createElement("span");
      k.className = "sc-tip-k";
      k.textContent = label;
      var v = document.createElement("span");
      v.className = "sc-tip-v";
      v.textContent = value;
      line.appendChild(k);
      line.appendChild(v);
      return line;
    }

    function show(dot) {
      var head = document.createElement("div");
      head.className = "sc-tip-head";
      head.textContent = dot.getAttribute("data-ticker") || "";

      var body = document.createDocumentFragment();
      body.appendChild(head);
      var rows = [
        ["Return", dot.getAttribute("data-return")],
        ["Volatility", dot.getAttribute("data-vol")],
        ["Weight", dot.getAttribute("data-weight")],
        ["Window", dot.getAttribute("data-window")]
      ];
      for (var i = 0; i < rows.length; i++) {
        var line = row(rows[i][0], rows[i][1]);
        if (line) body.appendChild(line);
      }

      tip.textContent = "";
      tip.appendChild(body);
      tip.removeAttribute("hidden");

      /* Positioned from the circle's own rendered box, so the tooltip cannot
       * land somewhere the bubble is not -- the same guarantee `chart.js` gets
       * by reading its crosshair position off the polyline's own points.
       *
       * CLAMPED to the figure. The tooltip is translated -50% horizontally, so
       * a bubble near the left axis put half of it outside the figure and, in a
       * narrow column, off the viewport entirely -- where it cannot be read at
       * all. Half its own width is the margin it needs at each edge. */
      var box = dot.getBoundingClientRect();
      var frame = fig.getBoundingClientRect();
      var left = box.left - frame.left + box.width / 2;
      var top = box.top - frame.top;
      var half = tip.offsetWidth / 2;
      if (half > 0) {
        if (left < half) left = half;
        if (left > frame.width - half) left = frame.width - half;
      }
      tip.style.left = left + "px";
      tip.style.top = top + "px";

      fig.setAttribute("data-focus", "");
      mark(dot.getAttribute("data-k"));
    }

    function hide() {
      tip.setAttribute("hidden", "");
      fig.removeAttribute("data-focus");
      mark(null);
    }

    /* `data-k` is a ticker. It is COMPARED, never interpolated into a selector:
     * building `[data-k="' + key + '"]` breaks on a key containing a quote and
     * is the shape injection takes in a file like this one. A loop needs no
     * selector at all. */
    function mark(key) {
      for (var i = 0; i < dots.length; i++) {
        if (key !== null && dots[i].getAttribute("data-k") === key) {
          dots[i].setAttribute("data-on", "");
        } else {
          dots[i].removeAttribute("data-on");
        }
      }
    }

    /* `pointerover` rather than `mouseover`, so a pen and a touch both reach
     * it rather than relying on emulated mouse events. */
    fig.addEventListener("pointerover", function (e) {
      var dot = e.target.closest ? e.target.closest(".sc-dot") : null;
      if (dot) show(dot);
    });
    fig.addEventListener("pointerleave", hide);

    /* On touch there is no pointer to move away, so `pointerleave` never fires
     * and the tooltip would stay on screen until something else was tapped.
     * A tap anywhere that is not a bubble dismisses it. */
    document.addEventListener("pointerdown", function (e) {
      if (!fig.contains(e.target)) hide();
    });

    /* Escape dismisses it. Content shown on hover has to be dismissible
     * without moving the pointer, and this costs one handler. */
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" || e.key === "Esc") hide();
    });
  });
})();

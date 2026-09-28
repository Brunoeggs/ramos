/* The fund drill-down's allocation ring: emphasis, and nothing else.
 *
 * THIS FILE DRAWS NOTHING AND COMPUTES NOTHING. The ring is server-rendered
 * SVG whose arcs already carry their own geometry, and the legend beside it is
 * ordinary text carrying every label and every percentage. What this adds is
 * the pairing between the two -- hovering or focusing a legend row dims the
 * other arcs -- which is a convenience for a reader with a pointer and a loss
 * of nothing at all for a reader without one.
 *
 * It follows `stats.js`'s chord wiring rather than inventing a second idiom:
 * toggle `data-on` and `data-focus` attributes on server-drawn elements, and
 * let the stylesheet decide what those mean. No element is created, no
 * `innerHTML` is written, no string is formatted and no number is read. That
 * is deliberate beyond tidiness -- `charts.py`'s own header records the stored
 * XSS this application already shipped once, where a model's name was escaped
 * into an attribute, read back out with `getAttribute` (which returns what the
 * parser DECODED), and concatenated into `innerHTML`, where it parsed a second
 * time as markup. A file that never writes markup cannot reintroduce it.
 */
(function () {
  "use strict";

  var figures = document.querySelectorAll("[data-ring]");
  if (!figures.length) return;

  Array.prototype.forEach.call(figures, function (fig) {
    var keys = fig.querySelectorAll(".ring-key[data-slice]");
    var arcs = fig.querySelectorAll(".ring-arc[data-slice]");
    if (!keys.length || !arcs.length) return;

    /* `data-slice` is a constituent key -- a ticker, a Bloomberg id, or a
     * name-derived fallback. It is compared, never interpolated into a
     * selector: `querySelector('[data-slice="' + key + '"]')` would break on a
     * key containing a quote and is the shape injection takes in a file like
     * this one. A loop over the two NodeLists needs no selector at all. */
    function mark(key) {
      var i;
      for (i = 0; i < arcs.length; i++) {
        setOn(arcs[i], key !== null && arcs[i].getAttribute("data-slice") === key);
      }
      for (i = 0; i < keys.length; i++) {
        setOn(keys[i], key !== null && keys[i].getAttribute("data-slice") === key);
      }
      if (key === null) fig.removeAttribute("data-focus");
      else fig.setAttribute("data-focus", "");
    }

    function setOn(el, on) {
      if (on) el.setAttribute("data-on", "");
      else el.removeAttribute("data-on");
    }

    function keyOf(target) {
      var row = target.closest ? target.closest(".ring-key[data-slice]") : null;
      return row ? row.getAttribute("data-slice") : null;
    }

    fig.addEventListener("mouseover", function (e) {
      var key = keyOf(e.target);
      if (key !== null) mark(key);
    });
    fig.addEventListener("mouseleave", function () {
      mark(null);
    });

    /* `focusin` is wired but REACHES NOTHING TODAY, and saying so is the
     * point: a legend row is an `<li>` of `<span>`s with no `tabindex`, so
     * nothing inside it can take focus and this handler never fires. It is
     * here so that a row which later becomes a real control gets the same
     * emphasis as a hover without anybody having to remember this file.
     *
     * That is not a gap in the screen's accessibility, and the earlier version
     * of this comment overstated it by claiming the emphasis was "reachable
     * from a keyboard". It is not, and it does not need to be: the legend is
     * static text carrying every label and every percentage, and the holdings
     * table below carries them again with the identifier and the sector. The
     * emphasis is a pointer convenience over data that is already fully
     * readable without it. Making the rows focusable to light this up would
     * add a dozen tab stops that do nothing but tint an `aria-hidden` circle. */
    fig.addEventListener("focusin", function (e) {
      var key = keyOf(e.target);
      if (key !== null) mark(key);
    });
    fig.addEventListener("focusout", function () {
      mark(null);
    });
  });
})();

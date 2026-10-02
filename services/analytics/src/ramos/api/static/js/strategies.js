/* The Strategies setup form: show the constraint the chosen objective needs.
 *
 * THIS FILE DECIDES NOTHING. Which objective takes which parameter is decided
 * by the server, from `REQUIRED_PARAMETERS` -- it renders one panel per FIELD,
 * stamps each with the objectives that field serves, and marks the ones that
 * do not apply `hidden` and `disabled`. All this does is move those two
 * attributes when the radio changes, so a reader does not have to submit the
 * form to discover which field the objective they just picked needs.
 *
 * WITH SCRIPTING OFF THE PAGE IS STILL CORRECT. The server already rendered the
 * right panel for the objective currently selected; choosing another and
 * submitting reveals its field on the next render. That is a round trip rather
 * than an instant swap, and it is the whole of what is lost. Nothing here is
 * load-bearing for correctness: the domain refuses a missing or unreadable
 * parameter whatever the browser did or did not do, because `_parameters`
 * cannot read a field the form did not send and `validate` refuses the request
 * that results.
 *
 * It follows `funds.js` rather than inventing a second idiom: read attributes
 * off server-drawn elements, toggle attributes back, and let the stylesheet and
 * the markup mean what they already meant. No element is created, no
 * `innerHTML` is written, no value is formatted, and no selector is built by
 * concatenating a string -- which is the shape injection takes in a file like
 * this one, and which `charts.py`'s own header records this application
 * shipping once already.
 */
(function () {
  "use strict";

  var forms = document.querySelectorAll("form[data-strategies]");
  if (!forms.length) return;

  Array.prototype.forEach.call(forms, function (form) {
    var radios = form.querySelectorAll("input[data-objective]");
    var panels = form.querySelectorAll(".method-panel[data-when]");
    if (!radios.length || !panels.length) return;

    function chosen() {
      var i;
      for (i = 0; i < radios.length; i++) {
        if (radios[i].checked) return radios[i].getAttribute("data-objective");
      }
      return null;
    }

    /* Membership in a space-separated token list, tested by padding both
     * sides and looking for the padded key. Four of the fifteen objectives
     * share the minimum-expected-return box and three share the CVaR
     * confidence box, so a panel belongs to SEVERAL objectives and the old
     * equality test would have shown it for one of them and hidden it for the
     * rest.
     *
     * Still plain string comparison, and still no selector built by
     * concatenation -- `querySelector('[data-when="' + key + '"]')` breaks on
     * a value containing a quote and is exactly the pattern worth not having
     * in a file that touches the DOM. */
    function owns(panel, key) {
      if (key === null) return false;
      var list = " " + (panel.getAttribute("data-when") || "") + " ";
      return list.indexOf(" " + key + " ") !== -1;
    }

    /* `disabled` as well as `hidden`, and the second attribute is the one that
     * matters for correctness.
     *
     * `hidden` takes a control out of the page and out of the tab order. It
     * does NOT take it out of the form submission: a hidden input is still
     * sent. With one panel per field there are no duplicate names left to
     * arbitrate between, so nothing is currently wrong either way -- but a
     * field the reader cannot see and cannot edit should not be able to send a
     * value at all, and `disabled` is the only attribute that says so. It also
     * means the server's per-objective whitelist is a second line rather than
     * the only one. */
    function show(key) {
      var i, j, panel, applies, controls;
      for (i = 0; i < panels.length; i++) {
        panel = panels[i];
        applies = owns(panel, key);
        if (applies) panel.removeAttribute("hidden");
        else panel.setAttribute("hidden", "");
        controls = panel.querySelectorAll("input, select, textarea");
        for (j = 0; j < controls.length; j++) {
          if (applies) controls[j].removeAttribute("disabled");
          else controls[j].setAttribute("disabled", "");
        }
      }
    }

    /* `change` rather than `click`: a radio group is also reachable with the
     * arrow keys, and a click handler would leave a keyboard user looking at
     * the previous objective's constraint. */
    form.addEventListener("change", function (event) {
      var target = event.target;
      if (target && target.hasAttribute && target.hasAttribute("data-objective")) {
        show(chosen());
      }
    });

    /* The server's own answer is already correct on first render, so this only
     * re-asserts it -- which matters after a browser restores form state on a
     * back navigation, where the checked radio can differ from the markup the
     * server sent. */
    show(chosen());
  });
})();

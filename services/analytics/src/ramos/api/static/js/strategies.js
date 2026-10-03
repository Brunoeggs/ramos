/* The Strategies setup form: show the constraint the chosen objective needs.
 *
 * THIS FILE DECIDES NOTHING. Which objective takes which parameter is decided
 * by the server, from `REQUIRED_PARAMETERS` -- it renders one panel per FIELD,
 * stamps each with the objectives that field serves, and marks the ones that
 * do not apply `hidden` and `disabled`. All this does is move those two
 * attributes when the selection changes, so a reader does not have to submit
 * the form to discover which field the objective they just picked needs.
 *
 * WITH SCRIPTING OFF THE PAGE IS STILL CORRECT. The server already rendered the
 * right panel and the right description for the objective currently selected;
 * choosing another and submitting reveals its field on the next render. That is
 * a round trip rather than an instant swap, and it is the whole of what is lost.
 * Nothing here is load-bearing for correctness: the domain refuses a missing or
 * unreadable parameter whatever the browser did or did not do, because
 * `_parameters` cannot read a field the form did not send and `validate`
 * refuses the request that results.
 *
 * RC16.1: the objective moved from fifteen radio cards to ONE `<select>`. The
 * contract this file reads is otherwise unchanged -- the chosen value is still
 * an objective identifier, the panels still carry `data-when` -- so the only
 * difference is where the value is read from, plus the description line that
 * replaced fifteen permanently-expanded ones.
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
    var select = form.querySelector("select[data-objective-select]");
    var panels = form.querySelectorAll(".method-panel[data-when]");
    var notes = form.querySelectorAll(".method-describes[data-for]");
    if (!select) return;

    function chosen() {
      /* `select.value` rather than walking the options: a `<select>` always
       * has exactly one value, so there is no "none checked" state to handle
       * the way a radio group had. An empty string is still treated as no
       * selection, because a form restored by a back navigation can land
       * there. */
      return select.value || null;
    }

    /* Membership in a space-separated token list, tested by padding both
     * sides and looking for the padded key. Four of the fifteen objectives
     * share the minimum-expected-return box and three share the CVaR
     * confidence box, so a panel belongs to SEVERAL objectives and an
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
      var i, j, panel, applies, controls, note;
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
      /* The description line. Every objective's sentence is in the document
       * already and exactly one is visible, so this swaps `hidden` rather than
       * writing text -- which keeps the rule that no string crosses into this
       * file. The span is inside the select's own `aria-describedby` target,
       * so a screen reader reads the description of whatever is selected
       * rather than of whatever was selected when the page loaded. */
      for (i = 0; i < notes.length; i++) {
        note = notes[i];
        if (key !== null && note.getAttribute("data-for") === key) {
          note.removeAttribute("hidden");
        } else {
          note.setAttribute("hidden", "");
        }
      }
    }

    /* `change` rather than `click`: a `<select>` is also operated with the
     * arrow keys and from the keyboard-only listbox, and a click handler would
     * leave a keyboard user looking at the previous objective's constraint. */
    select.addEventListener("change", function () {
      show(chosen());
    });

    /* The server's own answer is already correct on first render, so this only
     * re-asserts it -- which matters after a browser restores form state on a
     * back navigation, where the restored value can differ from the markup the
     * server sent. */
    show(chosen());
  });
})();

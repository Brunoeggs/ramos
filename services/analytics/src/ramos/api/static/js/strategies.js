/* The Strategies setup form: show the constraint the chosen objective needs.
 *
 * THIS FILE DECIDES NOTHING. Three of the five objectives take no
 * method-specific parameter and two take exactly one, and which is which is
 * decided by the server -- it renders every panel and marks the ones that do
 * not apply `hidden`. All this does is move that `hidden` attribute when the
 * radio changes, so a reader does not have to submit the form to discover which
 * field the objective they just picked needs.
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

    /* Compared by equality against each panel's own attribute rather than
     * used to build a selector. A `querySelector('[data-when="' + key + '"]')`
     * would break on a value containing a quote and is exactly the pattern
     * worth not having in a file that touches the DOM. */
    function show(key) {
      var i, panel, applies;
      for (i = 0; i < panels.length; i++) {
        panel = panels[i];
        applies = key !== null && panel.getAttribute("data-when") === key;
        if (applies) panel.removeAttribute("hidden");
        else panel.setAttribute("hidden", "");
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

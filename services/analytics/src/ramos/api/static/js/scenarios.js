/* Scenarios screen — progressive enhancement only.
 *
 * The screen is a set of ordinary GET forms and links, and every scenario is
 * computed on the server. Nothing here is required for the page to work: with
 * scripting off the stress sliders still submit, the shock inputs still submit,
 * and the answer still arrives. This file only removes the round trip's silence.
 *
 * Two jobs, both cosmetic:
 *   1. Echo a slider's value beside it while it is being dragged, so the number
 *      is visible before the form is submitted.
 *   2. Say, in the volatility readout, what the multiplier does to the
 *      covariance — because the square is the thing people get wrong and the
 *      form is where they are choosing it.
 *
 * Bails immediately when its elements are absent, so including it on any page is
 * harmless, following the pattern `risk.js` established.
 */
(function () {
  "use strict";

  function bind(input, readout, format) {
    if (!input || !readout) return;
    function paint() {
      var text = format(parseFloat(input.value));
      readout.textContent = text;
      // The *meaning* layered on the number existed only visually: a screen
      // reader announced "100" where a sighted user read "nothing diversifies".
      // `aria-valuetext` replaces the announced value with the same sentence.
      if (text) input.setAttribute('aria-valuetext', text);
    }
    input.addEventListener("input", paint);
    paint();
  }

  var vol = document.getElementById("vol");
  var volOut = document.getElementById("vol-v");
  bind(vol, volOut, function (v) {
    if (!isFinite(v)) return "";
    // Variance is the square of volatility. Saying so next to the control is
    // worth more than saying it in a note further down the page.
    return v.toFixed(1) + "× vol · " + (v * v).toFixed(2) + "× covariance";
  });

  var corr = document.getElementById("corr");
  var corrOut = document.getElementById("corr-v");
  bind(corr, corrOut, function (v) {
    if (!isFinite(v)) return "";
    if (v === 0) return "0% · unchanged";
    if (v === 100) return "100% · nothing diversifies";
    return v.toFixed(0) + "%";
  });
})();

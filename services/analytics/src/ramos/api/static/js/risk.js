/* Risk screen: live weight sliders.
 *
 * Progressive enhancement, on the contract the rest of this app uses. The form
 * is a real GET form with real range inputs and a submit button, so with
 * scripting off a browser posts it and the server renders a complete answer.
 * This file only removes the round trip.
 *
 * It deliberately does NOT recompute risk locally. The covariance matrix lives
 * on the server and shipping it to the client would mean two implementations of
 * the same arithmetic, which is exactly the disagreement Phase 4 exists to
 * prevent. Instead the readout updates instantly — that is pure arithmetic on
 * weights — and the risk figure is fetched, debounced, from the one engine.
 */
(function () {
  'use strict';

  var form = document.querySelector('form[data-whatif]');
  if (!form) return;

  var sliders = Array.prototype.slice.call(
    form.querySelectorAll('[data-weight-slider]')
  );
  if (!sliders.length) return;

  function pct(value) {
    return (value * 100).toFixed(2) + '%';
  }

  /* The weight readout is local arithmetic and updates on every input event.
     Nothing about it needs the server. */
  function paint(slider) {
    var base = parseFloat(slider.getAttribute('data-base')) || 0;
    var delta = (parseFloat(slider.value) || 0) / 100;
    var readout = document.getElementById('wv-' + slider.getAttribute('data-ticker'));
    if (!readout) return;
    readout.textContent = pct(base + delta);
    readout.classList.toggle('slider-delta', delta !== 0);
  }

  sliders.forEach(function (slider) {
    paint(slider);
    slider.addEventListener('input', function () {
      paint(slider);
    });
  });

  /* The risk figure comes from the server, debounced, with a sequence guard so a
     slow response for an old position cannot overwrite a newer one — the same
     pattern the security lookup uses in app.js. */
  var seq = 0;
  var timer = null;

  function request() {
    var mine = ++seq;
    var params = new URLSearchParams(new FormData(form));
    fetch(form.getAttribute('action') + '?' + params.toString(), {
      headers: { 'X-Requested-With': 'fetch' }
    })
      .then(function (response) {
        return response.ok ? response.text() : null;
      })
      .then(function (html) {
        if (mine !== seq || !html) return;
        var parsed = new DOMParser().parseFromString(html, 'text/html');
        var fresh = parsed.querySelector('form[data-whatif]');
        var current = document.querySelector('form[data-whatif]');
        if (!fresh || !current || !fresh.parentNode || !current.parentNode) return;
        /* Replace only the panel that follows the form — the measured result —
           so slider focus and keyboard position survive the update. */
        var freshResult = fresh.parentNode.querySelector('.panel');
        var currentResult = current.parentNode.querySelector('.panel');
        if (freshResult && currentResult) {
          currentResult.innerHTML = freshResult.innerHTML;
        }
      })
      .catch(function () {
        /* A failed request leaves the last good figure on screen rather than
           replacing it with a zero. The submit button still works. */
      });
  }

  function schedule() {
    if (timer) window.clearTimeout(timer);
    timer = window.setTimeout(request, 220);
  }

  form.addEventListener('input', function (event) {
    if (event.target.matches('[data-weight-slider], input[name="funding"]')) {
      schedule();
    }
  });
})();

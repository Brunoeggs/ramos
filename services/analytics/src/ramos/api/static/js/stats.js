/* Stats screen: two enhancements, and neither is load-bearing.
 *
 * Everything on this page already works with scripting off. Focusing a holding in
 * the correlation diagram is a link that re-renders the page with `?focus=`, and
 * the refresh control is a real form post. What follows makes both feel immediate
 * without becoming the mechanism — if this file fails to load, the page is
 * slower and complete rather than broken.
 *
 * 1. Hover-and-focus dimming on the ribbon diagram. Purpose: state indication.
 *    Reading a chord diagram means following one holding's curves out of a bundle,
 *    and dimming the rest is how that is done. It is a chart-reading affordance,
 *    not decoration, which is why it earns motion at all — 120ms on opacity, fast
 *    enough to feel like a highlight rather than an animation.
 *
 * The refresh control's own busy state is in app.js, not here: it lives in the
 * topbar, which is on every workspace page rather than only on this one.
 */
(function () {
  'use strict';

  // ------------------------------------------------------------ the diagram

  function wire(chord) {
    var ribbons = chord.querySelectorAll('.ch-rib');
    var segments = chord.querySelectorAll('.ch-seg');
    // The server may already have focused a holding via `?focus=`. Remember it,
    // so releasing a hover returns to that state rather than clearing it — the
    // reader's explicit selection outranks their pointer's last position.
    var pinned = chord.getAttribute('data-focus') || '';

    function paint(ticker) {
      var i;
      if (!ticker) {
        chord.removeAttribute('data-focus');
        for (i = 0; i < ribbons.length; i++) ribbons[i].removeAttribute('data-on');
        for (i = 0; i < segments.length; i++) segments[i].removeAttribute('data-on');
        return;
      }
      chord.setAttribute('data-focus', ticker);
      for (i = 0; i < ribbons.length; i++) {
        var r = ribbons[i];
        var hit = r.getAttribute('data-a') === ticker || r.getAttribute('data-b') === ticker;
        if (hit) r.setAttribute('data-on', '');
        else r.removeAttribute('data-on');
      }
      for (i = 0; i < segments.length; i++) {
        var s = segments[i];
        if (s.getAttribute('data-t') === ticker) s.setAttribute('data-on', '');
        else s.removeAttribute('data-on');
      }
    }

    function enter(ticker) {
      return function () { paint(ticker); };
    }
    function leave() { paint(pinned); }

    for (var i = 0; i < segments.length; i++) {
      var t = segments[i].getAttribute('data-t');
      segments[i].addEventListener('mouseenter', enter(t));
      segments[i].addEventListener('mouseleave', leave);
    }

    // The legend rows are the real interaction surface: they are links, they are
    // keyboard reachable, and they are readable. Hover previews; clicking still
    // navigates and the server pins it.
    var legend = chord.parentNode && chord.parentNode.parentNode;
    if (!legend) return;
    var rows = legend.querySelectorAll('.ch-leg');
    for (var j = 0; j < rows.length; j++) {
      var ticker = (rows[j].querySelector('.ch-t') || {}).textContent;
      if (!ticker) continue;
      ticker = ticker.trim();
      rows[j].addEventListener('mouseenter', enter(ticker));
      rows[j].addEventListener('mouseleave', leave);
      // Focus, not just hover: a keyboard reader tabbing the legend gets the
      // same highlight a pointer user gets, which is the whole point of putting
      // the labels in a list of links instead of around the circle.
      rows[j].addEventListener('focus', enter(ticker));
      rows[j].addEventListener('blur', leave);
    }
  }

  var charts = document.querySelectorAll('svg.chord');
  for (var k = 0; k < charts.length; k++) wire(charts[k]);

})();

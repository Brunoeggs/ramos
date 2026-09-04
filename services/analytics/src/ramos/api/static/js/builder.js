/* ============================================================================
   Portfolio builder enhancement.

   Keeps the weight total live while typing. Everything here is an enhancement:
   the server recomputes the total, the validation and the exposure on every
   submit, so the builder is fully usable with this file blocked. What it buys is
   not having to add up percentages in your head between round trips.
   ========================================================================== */

(() => {
  'use strict';

  const meter = document.getElementById('meter');
  if (!meter) return;

  const value = document.getElementById('meter-value');
  const fill = document.getElementById('meter-fill');
  const note = document.getElementById('meter-note');
  if (!value || !fill || !note) return;

  /* Read the same way the server does: strip the punctuation people actually
     type into a percentage field, and treat an unparseable cell as zero rather
     than as NaN — one bad character must not blank the whole total. */
  const read = () =>
    Array.from(document.querySelectorAll('input[data-weight]')).reduce((sum, el) => {
      const n = parseFloat(el.value.replace(/[,%$\s]/g, ''));
      return sum + (Number.isFinite(n) ? n : 0);
    }, 0);

  const render = () => {
    const total = read();
    const off = Math.abs(total - 100) > 0.01;
    value.textContent = `${total.toFixed(2)}%`;
    /* A scale factor, not a width: the fill is full-width and scaled along X, so
       the bar updates on the compositor while someone is typing rather than
       triggering a layout pass per keystroke. */
    fill.style.setProperty('--fill', String(Math.max(0, Math.min(1, Math.abs(total) / 100))));
    note.textContent = off
      ? `${Math.abs(total - 100).toFixed(2)} points ${total > 100 ? 'over' : 'under'}`
      : 'balanced';
    meter.classList.toggle('off', off);
    meter.classList.toggle('ok', !off);
  };

  /* Delegated, so rows added by the server on the next render are covered
     without rebinding. The first real keystroke retires the untouched state — up
     to that point the server's neutral reading stands. */
  document.addEventListener('input', (e) => {
    if (!e.target.matches('input[data-weight]')) return;
    delete meter.dataset.untouched;
    render();
  });

  /* Only sync on load if the server rendered a real total. On a blank builder,
     recomputing here would find zero and paint "100.00 points under" in red
     before the user has typed anything. */
  if (meter.dataset.untouched === undefined) render();

  /* A ticker typed into the last row adds another blank row, so building a
     twelve-holding portfolio does not mean twelve trips through "Add row".
     Capped: this grows the form, and an unbounded version turns a stray
     keystroke into a hundred inputs. */
  const table = document.querySelector('[data-holdings]');
  if (!table) return;

  const MAX_ROWS = 60;

  table.addEventListener('input', (e) => {
    const input = e.target;
    if (!input.matches('input[name="ticker"]')) return;
    if (!input.value.trim()) return;
    const rows = table.tBodies[0].rows;
    const last = rows[rows.length - 1];
    if (!last || !last.contains(input)) return;
    if (rows.length >= MAX_ROWS) return;

    const blank = last.cloneNode(true);
    blank.querySelectorAll('input').forEach((el) => {
      el.value = '';
      el.removeAttribute('aria-invalid');
      el.removeAttribute('title');
    });
    /* The cloned row inherits resolved facts — a name, a sector, a price — that
       belong to the holding above it. Clearing them is not cosmetic: leaving
       them would show a security the row does not contain. */
    blank.querySelectorAll('[data-resolved]').forEach((el) => {
      el.textContent = '—';
    });
    table.tBodies[0].appendChild(blank);
  });
})();

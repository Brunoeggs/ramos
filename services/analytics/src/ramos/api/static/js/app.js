/* ============================================================================
   Shell behaviour.

   Progressive enhancement throughout: every screen renders, navigates and
   submits with this file absent. What it adds is the interaction that a server
   round-trip cannot give — collapsing the rail, sorting a column, filtering a
   table in place, looking a security up without leaving the page.

   No framework, no build step. This is served as a plain file by the same
   application server that renders the HTML, which is the whole point: there is
   nothing between the repository and the browser.
   ========================================================================== */

(() => {
  'use strict';

  const root = document.documentElement;
  const app = document.querySelector('.app');
  const STORE = 'ramos.ui';

  /* Preferences that survive a reload. One key, one object: a dozen
     localStorage keys is how a stale one ends up contradicting a fresh one. */
  const prefs = (() => {
    try {
      return JSON.parse(localStorage.getItem(STORE) || '{}');
    } catch {
      return {};
    }
  })();

  const save = (patch) => {
    Object.assign(prefs, patch);
    try {
      localStorage.setItem(STORE, JSON.stringify(prefs));
    } catch {
      /* Private browsing, quota, a locked profile. A preference that cannot be
         written is not worth an error the user can do nothing about. */
    }
  };

  const reduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* ======================================================================== */
  /* Theme                                                                    */
  /* ======================================================================== */

  /* The attribute is set by an inline script in <head> before first paint, so
     there is no flash of the wrong theme. This only handles changing it.

     Colour transitions are enabled for a 240ms window around the switch and
     then removed. Leaving them on permanently would put a 140ms fade on every
     table-row hover in the product, which is exactly the trailing smear that
     dense tables must not have. */
  const applyTheme = (mode, animate) => {
    if (animate && !reduced()) {
      root.dataset.themeChanging = '';
      setTimeout(() => delete root.dataset.themeChanging, 260);
    }
    if (mode === 'system') root.removeAttribute('data-theme');
    else root.dataset.theme = mode;
    document.querySelectorAll('[data-theme-set]').forEach((el) => {
      el.setAttribute('aria-checked', String(el.dataset.themeSet === mode));
    });
    const label = document.querySelector('[data-theme-label]');
    if (label) label.textContent = mode === 'system' ? 'System' : mode === 'dark' ? 'Dark' : 'Light';
    /* The trigger shows the theme currently in force. A sun that never changes
       is a control reporting the wrong state — and this is the one control on
       the bar whose only job is to say what state you are in. */
    const trigger = document.querySelector('[data-menu="theme-menu"]');
    if (trigger) {
      const dark = (root.dataset.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light')) === 'dark';
      const on = trigger.querySelector(dark ? '[data-glyph="moon"]' : '[data-glyph="sun"]');
      const off = trigger.querySelector(dark ? '[data-glyph="sun"]' : '[data-glyph="moon"]');
      if (on) on.classList.remove('u-hide');
      if (off) off.classList.add('u-hide');
    }
  };

  /* Following the system while set to "system" means reacting when the system
     changes, not only on reload. */
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
    if (!(prefs.theme && prefs.theme !== 'system')) applyTheme('system', false);
  });

  const resolved = () =>
    root.dataset.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');

  document.addEventListener('click', (e) => {
    const set = e.target.closest('[data-theme-set]');
    if (set) {
      const mode = set.dataset.themeSet;
      save({ theme: mode });
      applyTheme(mode, true);
      closeMenus();
      return;
    }
    /* The single-button form: cycle to the opposite of what is on screen. An
       explicit choice, so it stops following the OS from here on. */
    const cycle = e.target.closest('[data-theme-cycle]');
    if (cycle) {
      const next = resolved() === 'dark' ? 'light' : 'dark';
      save({ theme: next });
      applyTheme(next, true);
    }
  });

  applyTheme(prefs.theme || 'system', false);

  /* ======================================================================== */
  /* Rail: collapse (desktop) and drawer (narrow)                             */
  /* ======================================================================== */

  if (app) {
    if (prefs.rail === 'collapsed') root.dataset.rail = 'collapsed';

    const setDrawer = (open) => {
      if (open) root.dataset.drawer = 'open';
      else delete root.dataset.drawer;
      const btn = document.querySelector('.rail-toggle-mobile');
      if (btn) btn.setAttribute('aria-expanded', String(open));
      /* The drawer is a fixed overlay; letting the page behind it scroll under
         the user's thumb is the classic drawer bug. */
      document.body.style.overflow = open ? 'hidden' : '';
    };

    document.addEventListener('click', (e) => {
      if (e.target.closest('.rail-toggle')) {
        const next = root.dataset.rail === 'collapsed' ? 'expanded' : 'collapsed';
        if (next === 'collapsed') root.dataset.rail = 'collapsed';
        else delete root.dataset.rail;
        save({ rail: next });
        const btn = e.target.closest('.rail-toggle');
        btn.setAttribute('aria-expanded', String(next !== 'collapsed'));
        return;
      }
      if (e.target.closest('.rail-toggle-mobile')) {
        setDrawer(root.dataset.drawer !== 'open');
        return;
      }
      if (e.target.closest('.scrim')) setDrawer(false);
      /* Following a link from inside the drawer should close it, so the new
         page does not arrive with the drawer still over it. */
      else if (e.target.closest('.rail a') && root.dataset.drawer === 'open') setDrawer(false);
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && root.dataset.drawer === 'open') setDrawer(false);
    });

    /* Crossing the breakpoint with the drawer open would leave body overflow
       locked on a layout that no longer has a drawer. */
    matchMedia('(min-width: 901px)').addEventListener('change', (m) => {
      if (m.matches) setDrawer(false);
    });
  }

  /* ======================================================================== */
  /* Menus                                                                    */
  /* ======================================================================== */

  /* Anchored popovers positioned against their trigger, and scaled from it. The
     menu is moved to <body> so it cannot be clipped by an ancestor that
     scrolls — a dropdown inside `overflow: auto` is the most common way an
     otherwise correct menu ends up half-visible. */
  function closeMenus(except) {
    document.querySelectorAll('.menu[data-open]').forEach((m) => {
      if (m === except) return;
      delete m.dataset.open;
      const trigger = document.querySelector(`[data-menu="${m.id}"]`);
      if (trigger) trigger.setAttribute('aria-expanded', 'false');
    });
  }

  function placeMenu(menu, trigger) {
    const r = trigger.getBoundingClientRect();
    const w = menu.offsetWidth || 200;
    const alignRight = r.right > window.innerWidth / 2;
    const left = alignRight ? Math.max(8, r.right - w) : Math.min(r.left, window.innerWidth - w - 8);
    menu.style.position = 'fixed';
    menu.style.top = `${r.bottom + 4}px`;
    menu.style.left = `${left}px`;
    menu.style.setProperty('--menu-origin', alignRight ? 'top right' : 'top left');
  }

  /* The first thing a keyboard user should reach inside an opened menu. */
  function firstItem(menu) {
    return menu.querySelector(
      'a[href], button:not([disabled]), [role="menuitem"], [role="menuitemradio"]',
    );
  }

  document.addEventListener('click', (e) => {
    const trigger = e.target.closest('[data-menu]');
    if (trigger) {
      const menu = document.getElementById(trigger.dataset.menu);
      if (!menu) return;
      const open = 'open' in menu.dataset;
      closeMenus(menu);
      if (open) {
        delete menu.dataset.open;
        trigger.setAttribute('aria-expanded', 'false');
      } else {
        if (menu.parentElement !== document.body) document.body.appendChild(menu);
        placeMenu(menu, trigger);
        menu.dataset.open = '';
        trigger.setAttribute('aria-expanded', 'true');
        /* Every menu is rendered at the end of <body>, so without this the next
           Tab press goes into the page rather than into the menu that just
           opened — the items are reachable only after everything else on the
           page. Mild for a theme picker; not for the menu carrying Sign out.

           Skipped when the pointer opened it: moving focus on a mouse click
           steals it from wherever the user actually is. `e.detail` is 0 for a
           keyboard-synthesised click and non-zero for a real one. */
        if (e.detail === 0) firstItem(menu)?.focus();
      }
      return;
    }
    if (!e.target.closest('.menu')) closeMenus();
  });

  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    /* Return focus to the control that opened it. Closing a menu and leaving
       focus on a now-hidden element strands a keyboard user at the top of the
       document on their next Tab. */
    const open = document.querySelector('.menu[data-open]');
    const trigger = open && document.querySelector(`[data-menu="${open.id}"]`);
    closeMenus();
    if (trigger && open.contains(document.activeElement)) trigger.focus();
  });

  window.addEventListener(
    'resize',
    () => {
      document.querySelectorAll('.menu[data-open]').forEach((m) => {
        const t = document.querySelector(`[data-menu="${m.id}"]`);
        if (t) placeMenu(m, t);
      });
    },
    { passive: true }
  );

  /* ======================================================================== */
  /* Tables: sort, filter, scroll affordance, row navigation                   */
  /* ======================================================================== */

  /* The sort affordance is attached here rather than in the markup, so a header
     can only look sortable on a table where sorting actually works. */
  const SORT_MARK =
    '<svg class="sort-mark icon-sm" viewBox="0 0 16 16" aria-hidden="true">' +
    '<path d="M8 3.5v9M4.5 9L8 12.5 11.5 9"/></svg>';

  /* Sort keys come from a data attribute when the cell's text is not what you
     sort by — a formatted date, a percentage, a figure with thousands
     separators. Falling back to text would sort "1,200" before "9". */
  const cellKey = (row, index) => {
    const cell = row.cells[index];
    if (!cell) return '';
    if (cell.dataset.sortValue !== undefined) return cell.dataset.sortValue;
    return cell.textContent.trim();
  };

  const numeric = (value) => {
    const n = parseFloat(String(value).replace(/[^0-9.eE+-]/g, ''));
    return Number.isNaN(n) ? null : n;
  };

  function sortTable(table, th) {
    const head = th.parentElement;
    const index = Array.prototype.indexOf.call(head.cells, th);
    const body = table.tBodies[0];
    if (!body) return;
    const rows = Array.from(body.rows);
    const wasAscending = th.getAttribute('aria-sort') === 'ascending';
    const dir = wasAscending ? -1 : 1;

    Array.from(head.cells).forEach((c) => c.removeAttribute('aria-sort'));
    th.setAttribute('aria-sort', dir === 1 ? 'ascending' : 'descending');

    const asNumbers = th.dataset.sort === 'num';
    rows.sort((a, b) => {
      const ka = cellKey(a, index);
      const kb = cellKey(b, index);
      if (asNumbers) {
        const na = numeric(ka);
        const nb = numeric(kb);
        /* Missing values sink, in both directions. A dash sorting above a real
           figure in one direction and below it in the other is worse than
           either. */
        if (na === null && nb === null) return 0;
        if (na === null) return 1;
        if (nb === null) return -1;
        return (na - nb) * dir;
      }
      return ka.localeCompare(kb, undefined, { numeric: true, sensitivity: 'base' }) * dir;
    });

    /* One reflow, not one per row. */
    const frag = document.createDocumentFragment();
    rows.forEach((r) => frag.appendChild(r));
    body.appendChild(frag);
  }

  document.querySelectorAll('table[data-sortable]').forEach((table) => {
    const head = table.tHead && table.tHead.rows[0];
    if (!head) return;
    Array.from(head.cells).forEach((th) => {
      if (th.dataset.sort === undefined) return;
      /* Keyboard-reachable: this is a control, so it is a real button rather
         than a div with a click handler. Styled by `.th-sort` in CSS, not by
         inline attributes — an inline style could not restate text-transform,
         which the button's own UA rules reset, so the sortable headers rendered
         in sentence case beside uppercase ones. */
      const text = th.innerHTML;
      th.innerHTML = `<button type="button" class="th-sort">${text}${SORT_MARK}</button>`;
      th.addEventListener('click', () => sortTable(table, th));
    });
  });

  /* Filter. Operates on rows already in the DOM: the tables on this surface are
     tens of rows, and a round trip to hide three of them would be slower and
     would lose the scroll position. */
  document.querySelectorAll('[data-filter-for]').forEach((input) => {
    const table = document.getElementById(input.dataset.filterFor);
    if (!table) return;
    const body = table.tBodies[0];
    const countEl = document.querySelector(`[data-filter-count="${input.dataset.filterFor}"]`);
    const total = body ? body.rows.length : 0;
    let emptyRow = null;

    const run = () => {
      const q = input.value.trim().toLowerCase();
      let shown = 0;
      Array.from(body.rows).forEach((row) => {
        if (row.dataset.filterEmpty !== undefined) return;
        const hit = !q || row.textContent.toLowerCase().includes(q);
        if (hit) {
          delete row.dataset.filtered;
          shown++;
        } else {
          row.dataset.filtered = '';
        }
      });
      if (countEl) countEl.textContent = q ? `${shown} of ${total}` : `${total} rows`;

      /* Filtering to nothing must say so inside the table, not leave an empty
         frame that reads as a failed load. */
      if (shown === 0 && !emptyRow) {
        emptyRow = body.insertRow();
        emptyRow.dataset.filterEmpty = '';
        const cell = emptyRow.insertCell();
        cell.colSpan = table.tHead.rows[0].cells.length;
        cell.className = 'filter-empty';
        cell.textContent = 'No rows match this filter.';
      }
      if (emptyRow) emptyRow.hidden = shown !== 0;
    };

    input.addEventListener('input', run);
    /* Escape clears rather than blurs: the filter is a lens, and taking the
       lens off is the action the key is for. */
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && input.value) {
        e.stopPropagation();
        input.value = '';
        run();
      }
    });
    run();
  });

  /* The scrolled-edge shadow, so a table that continues sideways says so. */
  document.querySelectorAll('.table-wrap').forEach((wrap) => {
    const update = () => {
      const max = wrap.scrollWidth - wrap.clientWidth;
      if (max <= 1) {
        delete wrap.dataset.scrollX;
        /* Not overflowing any more, so it must stop being a tab stop: an
           unreachable-content affordance for content that is all reachable is
           just an extra press between the reader and the next control. */
        if (wrap.tabIndex === 0) {
          wrap.removeAttribute('tabindex');
          wrap.removeAttribute('role');
          wrap.removeAttribute('aria-label');
        }
        return;
      }
      const atEnd = wrap.scrollLeft >= max - 1;
      const atStart = wrap.scrollLeft <= 1;
      wrap.dataset.scrollX = atEnd ? 'left' : atStart ? 'right' : 'both';
      /* A div with `overflow: auto` is not in the tab order, so a table that
         continues sideways had no keyboard path to the columns it was hiding —
         it said so visually and then offered no way to act on it. Made focusable
         only while it actually overflows, and named after its own heading so it
         is announced as a region rather than as an unlabelled stop. */
      if (wrap.tabIndex !== 0) {
        wrap.tabIndex = 0;
        wrap.setAttribute('role', 'region');
        const heading = wrap.closest('.section, .panel')?.querySelector('h2, h3');
        wrap.setAttribute(
          'aria-label',
          heading ? heading.textContent.trim() + ', scrollable table' : 'Scrollable table'
        );
      }
    };
    wrap.addEventListener('scroll', update, { passive: true });
    new ResizeObserver(update).observe(wrap);
    update();
  });

  /* A row that represents one record navigates to it. The row keeps a real
     anchor in its first cell for keyboard and middle-click; this only widens
     the target for a pointer. */
  document.addEventListener('click', (e) => {
    const row = e.target.closest('tr[data-href]');
    if (!row) return;
    if (e.target.closest('a, button, input, select, textarea, label')) return;
    if (e.metaKey || e.ctrlKey) window.open(row.dataset.href, '_blank');
    else window.location.href = row.dataset.href;
  });

  /* ======================================================================== */
  /* Security lookup                                                          */
  /* ======================================================================== */

  /* The only genuinely asynchronous thing in the shell, so it is the only place
     with a loading state. Debounced, and it never shows results for a query the
     user has already typed past. */
  const lookup = document.querySelector('[data-lookup]');
  if (lookup) {
    const panel = document.getElementById('lookup-results');
    let timer = null;
    let seq = 0;

    const render = (html) => {
      panel.innerHTML = html;
      if (panel.parentElement !== document.body) document.body.appendChild(panel);
      placeMenu(panel, lookup);
      panel.dataset.open = '';
    };

    /* Escaped before interpolation, not because a security name is user-typed —
       it comes from the vendor's own reference data — but because this builds
       markup from a JSON response rather than from the server's rendered HTML,
       and the escaping every other value in this application receives happens in
       `esc()` on the Python side, which this path never touches. A ticker a user
       onboards is chosen by them; the name that comes back is chosen by the
       vendor. Neither is a place to find out that a name contained a bracket. */
    const attr = (v) => String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

    const hit = (s) =>
      `<a class="menu-item" href="/portfolios/new?add=${encodeURIComponent(s.ticker)}">` +
      `<span class="tick">${attr(s.ticker)}</span>` +
      `<span class="label" style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted)">${attr(s.name || '')}</span>` +
      `<span class="hint">${Number(s.bars).toLocaleString()} bars</span></a>`;

    const run = async () => {
      const q = lookup.value.trim();
      if (q.length < 1) {
        delete panel.dataset.open;
        return;
      }
      const mine = ++seq;
      render(
        '<div class="menu-empty"><div class="skeleton skeleton-line" style="width:70%"></div>' +
          '<div class="skeleton skeleton-line" style="width:45%"></div></div>'
      );
      try {
        const res = await fetch(`/api/securities/search?q=${encodeURIComponent(q)}&limit=8`, {
          headers: { accept: 'application/json' },
        });
        if (mine !== seq) return; // a later keystroke already owns the panel
        if (!res.ok) throw new Error(String(res.status));
        const rows = await res.json();
        if (mine !== seq) return;
        render(
          rows.length
            ? rows.map(hit).join('')
            : `<div class="menu-empty">No stored security matches <b>${q.replace(/[<&]/g, '')}</b>.` +
              ' Add it from the builder to fetch its history.</div>'
        );
      } catch {
        if (mine !== seq) return;
        render('<div class="menu-empty">Lookup failed. The server may be restarting.</div>');
      }
    };

    lookup.addEventListener('input', () => {
      clearTimeout(timer);
      timer = setTimeout(run, 140);
    });
    lookup.addEventListener('focus', () => {
      if (lookup.value.trim()) run();
    });
    lookup.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        delete panel.dataset.open;
        lookup.blur();
      }
    });
    document.addEventListener('click', (e) => {
      if (!e.target.closest('[data-lookup], #lookup-results')) delete panel.dataset.open;
    });

    /* Focus the lookup from anywhere. A keyboard-initiated action, so nothing
       about it animates. */
    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        lookup.focus();
        lookup.select();
      }
    });
  }

  /* ======================================================================== */
  /* Request feedback                                                          */
  /* ======================================================================== */

  /* Some of these posts take seconds — fetching twenty years of history for a
     security classifies an adjustment basis and repairs bad bars. A button that
     looks idle while that happens gets clicked again. */
  document.addEventListener('submit', (e) => {
    const form = e.target;
    if (form.dataset.noPending !== undefined) return;
    const btn = form.querySelector('[data-pending-label]');
    const submitter = e.submitter;
    const target = submitter && submitter.dataset.pendingLabel !== undefined ? submitter : btn;
    if (!target) return;

    /* A second submit while the first is in flight. The pending style's
       `pointer-events: none` stops a second mouse click and does nothing about
       Enter on a button that still has focus — so the person most likely to fire
       a long, rate-limited request twice is a keyboard user, who is also the one
       getting the least feedback that the first press registered. Guarded here
       rather than by disabling the button: disabling mid-submit cancels the
       submission in some browsers. */
    if (form.dataset.busy !== undefined) {
      e.preventDefault();
      return;
    }
    form.dataset.busy = '';

    /* Fix the width first, so swapping the label does not reflow the row. */
    target.style.minWidth = `${target.offsetWidth}px`;
    target.dataset.pending = '';
    /* A state assistive technology can query, beside a spinner it cannot see. */
    target.setAttribute('aria-busy', 'true');
    const label = target.querySelector('.btn-label') || target;
    const idle = label.textContent;
    label.textContent = target.dataset.pendingLabel;

    /* And a spoken equivalent, on the forms that carry a live region. A file
       download does not navigate, so without this there is no event at all to
       tell a screen-reader user that anything is happening — across a wait this
       feature measures in seconds.

       The wording comes from the form where the form supplies one. It used to be
       this one sentence for every caller, which is true of an export and false
       of anything else — a workbook sync announcing "the download will start
       when it is ready" would be telling a screen-reader user to wait for a file
       that is never coming. The export form supplies none and keeps this text. */
    const status = form.querySelector('[data-pending-status], [data-export-status]');
    if (status) {
      status.textContent = form.dataset.pendingMessage
        || 'Refreshing market data, then building the workbook. '
           + 'The download will start when it is ready.';
    }
    startProgress();

    /* A download leaves the page in place: no event fires when a file finishes
       arriving, so none of the above would ever clear and the button would read
       'Refreshing...' until the next navigation.
       Released on a timer, and the timer claims nothing about the outcome.
       Saying 'the workbook is ready' here would be inventing a fact this code
       does not have — the request may still be running, or may have redirected
       to a refusal. So the label goes back to what it was and the live region is
       emptied, which is all that is actually known. */
    if (form.dataset.export === undefined) return;
    window.setTimeout(() => {
      delete form.dataset.busy;
      delete target.dataset.pending;
      target.removeAttribute('aria-busy');
      target.style.minWidth = '';
      label.textContent = idle;
      if (status) status.textContent = '';
      if (progress) delete progress.dataset.active;
    }, EXPORT_RELEASE_MS);
  });

  /* How long an export button stays busy. Long enough that a double-press
     cannot fire a second hundred-and-fifty-request refresh, short enough
     that the button is never permanently stuck. A guard, not a prediction:
     nothing here knows when the download actually finished. */
  const EXPORT_RELEASE_MS = 45000;

  const progress = document.querySelector('.route-progress');

  function startProgress() {
    if (!progress) return;
    progress.dataset.active = '';
  }

  /* A full navigation gets the same acknowledgement. Only for same-origin
     document links: a download or a new tab is not a navigation this window is
     waiting for. */
  document.addEventListener('click', (e) => {
    const a = e.target.closest('a[href]');
    if (!a || a.target === '_blank' || a.hasAttribute('download')) return;
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin) return;
    if (url.pathname === location.pathname && url.search === location.search) return;
    startProgress();
  });

  /* An explicit re-read of the page's data. A link to the same URL is not it —
     the browser may answer that from cache, which is exactly what the user is
     asking not to happen. */
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-reload]');
    if (!btn) return;
    btn.dataset.pending = '';
    startProgress();
    location.reload();
  });

  /* Restoring from the back/forward cache would otherwise show a progress bar
     stuck at three-quarters from the navigation that left the page. */
  window.addEventListener('pageshow', () => {
    if (progress) delete progress.dataset.active;
    document.querySelectorAll('[data-pending]').forEach((el) => {
      delete el.dataset.pending;
      el.style.minWidth = '';
      const label = el.querySelector('.btn-label') || el;
      if (el.dataset.idleLabel) label.textContent = el.dataset.idleLabel;
    });
  });

  /* ======================================================================== */
  /* Refresh control: a busy state, and one submission                        */
  /* ======================================================================== */

  /* The control is a real form post and works with this file absent — the
     browser's own loading indicator is the feedback in that case. What this adds
     is the two things a full-page post cannot: a visible busy state on a control
     whose round trip is seconds long, and a guard against the second click that
     a button which looks idle for that long reliably gets.

     Not `disabled` on the button: disabling a submit control mid-submit can
     cancel the submission in some browsers, which would turn feedback into a
     refresh that never happened. `aria-busy` plus the stylesheet's
     pointer-events rule is what stops the second click. */
  document.querySelectorAll('form[data-refresh]').forEach((form) => {
    form.addEventListener('submit', (event) => {
      if (form.dataset.busy !== undefined) {
        event.preventDefault();
        return;
      }
      form.dataset.busy = '';
      const button = form.querySelector('button[type=submit]');
      if (button) button.setAttribute('aria-busy', 'true');
      /* The spoken equivalent of the spinning icon. `aria-busy` alone is a state
         most screen readers do not volunteer, and this round trip is seconds
         long. Written after the region exists and is empty, which is what makes
         a polite live region announce once. */
      const status = form.querySelector('[data-refresh-status]');
      if (status) status.textContent = 'Refreshing market data. This may take a moment.';
    });
  });

  /* ======================================================================== */
  /* Coverage timeline reveal                                                 */
  /* ======================================================================== */

  /* The one authored moment on the dashboard: the spans grow along the axis
     they are measured against, so the animation states the thing the chart is
     for. Runs once, on the region that is already visible, and is skipped
     entirely under reduced motion — the spans are simply there. */
  const timeline = document.querySelector('[data-timeline]');
  if (timeline && !reduced()) {
    timeline.querySelectorAll('.tl-span').forEach((span, i) => {
      span.style.setProperty('--i', String(i));
    });
    timeline.dataset.revealed = '';
  }

  /* ======================================================================== */
  /* Bulk selection on the people screen                                      */
  /* ======================================================================== */

  /* SELECT-ALL IS AN ENHANCEMENT, AND THE MARKUP SAYS SO. The control ships
     `hidden` and is revealed here, so a browser with scripting off never shows
     a checkbox that would do nothing when clicked. The per-row checkboxes are
     ordinary form controls and work either way; this only saves an operator
     three hundred clicks.

     It selects the rows the SERVER decided were removable -- it cannot invent a
     target, because it only ticks boxes that were rendered. Every id is
     revalidated server-side on submit regardless, so this is convenience and
     never a control. */
  const bulkAll = document.querySelector('[data-bulk-all]');
  const bulkToggle = document.querySelector('[data-bulk-toggle]');
  if (bulkAll && bulkToggle) {
    const boxes = () => document.querySelectorAll('[data-bulk-select]');
    /* The server refuses a selection larger than this, so ticking past it would
       build a submission it has already said it will not accept. The number
       comes from the server rather than being repeated here -- and if the
       attribute is ever missing, the fallback is the cap, not "unlimited",
       because an unbounded select-all is the defect this whole change fixes:
       one field per member is what reached Starlette's 1000-field parser limit
       and returned "Too many fields" before the handler ran.

       This is convenience, never enforcement. `remove_selected` checks the
       length itself, so a hand-built form is refused whatever the page did. */
    const cap = Number(bulkToggle.dataset.bulkMax) || 200;
    bulkAll.hidden = false;
    bulkToggle.addEventListener('change', () => {
      let ticked = 0;
      boxes().forEach((box) => {
        box.checked = bulkToggle.checked && ticked < cap;
        if (box.checked) ticked += 1;
      });
      /* Say so rather than silently ticking fewer than the label promised. */
      if (bulkToggle.checked && boxes().length > cap) {
        bulkToggle.indeterminate = true;
      }
    });
    /* Unticking one row must untick "all", or the control claims a state the
       form does not have. `indeterminate` is the honest third state for a
       partial selection and costs one line. */
    document.addEventListener('change', (e) => {
      if (!e.target.matches('[data-bulk-select]')) return;
      const all = Array.from(boxes());
      const checked = all.filter((b) => b.checked).length;
      bulkToggle.checked = checked === all.length && all.length > 0;
      bulkToggle.indeterminate = checked > 0 && checked < all.length;
    });
  }
})();

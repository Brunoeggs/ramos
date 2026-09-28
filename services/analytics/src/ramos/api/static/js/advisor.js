/* The advisor model sheet's live calculator.
 *
 * TWO INPUTS, AND THEY EDIT NOTHING. Investment Amount and Advisor Fee are
 * scenario values an advisor drives in front of a client. This file repaints
 * the cells that depend on them; it posts nothing, saves nothing and reaches
 * no route. The server has already rendered an authoritative sheet from the
 * same two numbers in the query string, and pressing Recalculate re-renders it
 * server-side -- so with scripting off the page still works, and with
 * scripting on the reader gets the answer without a round trip.
 *
 * ---------------------------------------------------------------------------
 * ONE ARITHMETIC, QUOTED TWICE
 * ---------------------------------------------------------------------------
 *
 * Every function below is the JavaScript of a function in
 * `ramos/advisor/modelsheet.py`, and the pairing is the whole risk this file
 * carries. `test_advisor_scenario.py` runs both over the same inputs and
 * requires the same answers, because two implementations of one formula is
 * exactly the disagreement this codebase spends its docstrings preventing.
 *
 *   market_value(nav, weight)       nav * weight
 *   total_shares(mv, price)         mv / price          (price 0 -> absent)
 *   projected_annual_income(mv, y)  mv * y
 *   fee_monthly(nav, fee)           (fee / 12) * nav    DIVIDE FIRST
 *   fee_annual(nav, fee)            nav * fee
 *   net_distribution(income, fee)   income - fee
 *
 * `fee_monthly` divides before multiplying because the workbook's `U5` says
 * `(U3/12)*F3`. The other order differs only in the last bits of a float,
 * which is the kind of difference that becomes a penny nobody can account for.
 *
 * ---------------------------------------------------------------------------
 * AN ABSENCE IS AN ABSENCE, HERE TOO
 * ---------------------------------------------------------------------------
 *
 * `null` propagates through every function, exactly as `None` does in Python.
 * A cell the server rendered as a marked gap is left ALONE -- this file never
 * turns a gap into a number, because a gap means Ramos does not hold the
 * input, and no amount the advisor types changes that. A missing price still
 * means no share count; a missing yield still means no income.
 */
(function () {
  "use strict";

  var form = document.querySelector("[data-scenario]");
  if (!form) return;

  var amountInput = form.querySelector("[data-scenario-amount]");
  var feeInput = form.querySelector("[data-scenario-fee]");
  if (!amountInput && !feeInput) return;

  /* The server's own fallbacks, published on the form. Without these the
   * live view could mirror the six formulas perfectly and still disagree
   * with the page it submits to, because the FORMULAS are only half the
   * contract -- `Scenario.of` also decides what a typed value MEANS. */
  var DEFAULT_AMOUNT = attrNumber(form, "data-default-amount");
  var DEFAULT_FEE = attrNumber(form, "data-default-fee");
  var MAX_FEE = attrNumber(form, "data-max-fee");

  function attrNumber(el, name) {
    if (!el) return null;
    var raw = el.getAttribute(name);
    if (raw === null || raw === "") return null;
    var n = Number(raw);
    return isFinite(n) ? n : null;
  }

  /* Read the same way the server does: strip the punctuation people actually
   * type into a money or percentage field. An unparseable entry is `null`,
   * never 0 -- zero is a number somebody meant, and this did not. */
  function typed(el) {
    if (!el) return null;
    var raw = String(el.value == null ? "" : el.value)
      .trim()
      .replace(/,/g, "")
      .replace(/\$/g, "")
      .replace(/%/g, "");
    if (!raw) return null;
    var n = Number(raw);
    return isFinite(n) ? n : null;
  }

  function finite(n) {
    return typeof n === "number" && isFinite(n) ? n : null;
  }

  /* `modelsheet.Scenario.of`, in the browser. THE RULES, not just the
   * arithmetic:
   *
   *   an amount is used when it parses, is finite and is strictly positive;
   *   otherwise the book's own NAV.
   *   a fee is used when it parses, is finite and is in [0, MAX_FEE);
   *   otherwise the template's rate.
   *
   * `MAX_FEE` is the one that matters in front of a client. It exists
   * because `149` meaning `1.49` is the likeliest human error on this field,
   * and without this branch the live view charges a hundred and forty-nine
   * per cent of the investment and reports a deeply negative distribution --
   * then silently corrects itself the moment Recalculate is pressed. Same
   * input, two answers, and the wrong one is the one somebody is looking at.
   *
   * A blank field is mid-edit and resolves to the default too, for the same
   * reason: an absence on this screen means "Ramos does not hold this", and
   * a half-typed number is not that. */
  function resolveAmount(el) {
    var value = finite(typed(el));
    return value !== null && value > 0 ? value : DEFAULT_AMOUNT;
  }

  function resolveFee(el) {
    var percent = finite(typed(el));
    if (percent === null) return DEFAULT_FEE;
    var rate = percent / 100;
    if (MAX_FEE !== null && rate >= 0 && rate < MAX_FEE) return rate;
    return DEFAULT_FEE;
  }

  function marketValue(nav, weight) {
    if (finite(nav) === null || finite(weight) === null) return null;
    return finite(nav * weight);
  }

  function totalShares(value, price) {
    if (finite(value) === null || finite(price) === null || price === 0) return null;
    return finite(value / price);
  }

  function projectedIncome(value, rate) {
    if (finite(value) === null || finite(rate) === null) return null;
    return finite(value * rate);
  }

  function feeMonthly(nav, fee) {
    if (finite(nav) === null || finite(fee) === null) return null;
    return finite((fee / 12) * nav);
  }

  function feeAnnual(nav, fee) {
    if (finite(nav) === null || finite(fee) === null) return null;
    return finite(nav * fee);
  }

  function netDistribution(income, charge) {
    if (finite(income) === null || finite(charge) === null) return null;
    return finite(income - charge);
  }

  /* `deliverables/format.py`'s money, as closely as a browser can. Display
   * only -- nothing downstream reads a formatted string. */
  function money(n) {
    return n.toLocaleString(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function quantity(n) {
    return n.toLocaleString(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  /* A cell the server rendered as a marked gap stays one. `.gap` is
   * `design.absent()`'s own class and carries the reason the value is
   * missing; overwriting it would replace a stated absence with a number the
   * inputs cannot justify. */
  function locked(cell) {
    return !cell || cell.querySelector(".gap") !== null;
  }

  function paint(cell, value, format) {
    if (locked(cell)) return;
    cell.textContent = value === null ? "—" : format(value);
  }

  var rows = [].slice.call(document.querySelectorAll("[data-holding]"));
  var totals = {
    annual: document.querySelector("[data-total-annual]"),
    monthly: document.querySelector("[data-total-monthly]"),
    yield: document.querySelector("[data-total-yield]"),
    feeAnnual: document.querySelector("[data-fee-annual]"),
    feeMonthly: document.querySelector("[data-fee-monthly]"),
    net: document.querySelector("[data-net-monthly]"),
  };

  function number(el, name) {
    if (!el) return null;
    var raw = el.getAttribute(name);
    if (raw === null || raw === "") return null;
    var n = Number(raw);
    return isFinite(n) ? n : null;
  }

  function recompute() {
    /* RESOLVED, not merely parsed -- see `resolveAmount`/`resolveFee`. */
    var nav = resolveAmount(amountInput);
    var fee = resolveFee(feeInput);

    var income = 0;
    var covered = rows.length > 0;

    rows.forEach(function (row) {
      var weight = number(row, "data-weight");
      var price = number(row, "data-price");
      var rate = number(row, "data-yield");

      var value = marketValue(nav, weight);
      var shares = totalShares(value, price);
      var earned = projectedIncome(value, rate);

      paint(row.querySelector("[data-market-value]"), value, money);
      paint(row.querySelector("[data-total-shares]"), shares, quantity);
      paint(row.querySelector("[data-projected-income]"), earned, money);

      /* The total is the sum of the column the reader can see. One absent
       * row makes it absent -- the same refusal `summary_for` makes, and the
       * same one `SUM` makes over an `#N/A`. */
      if (earned === null) covered = false;
      else income += earned;
    });

    var annual = covered ? finite(income) : null;
    var monthly = annual === null ? null : finite(annual / 12);
    var avgYield =
      annual === null || finite(nav) === null || nav === 0
        ? null
        : finite(annual / nav);
    var charge = feeMonthly(nav, fee);

    paint(totals.annual, annual, money);
    paint(totals.monthly, monthly, money);
    paint(totals.yield, avgYield, function (n) {
      return (n * 100).toFixed(2) + "%";
    });
    paint(totals.feeAnnual, feeAnnual(nav, fee), money);
    paint(totals.feeMonthly, charge, money);
    paint(totals.net, netDistribution(monthly, charge), money);
  }

  /* One delegated listener rather than one per input, the way `builder.js`
   * does it. */
  form.addEventListener("input", function (e) {
    if (!e.target.matches("[data-scenario-amount], [data-scenario-fee]")) return;
    recompute();
  });

  /* The server already rendered these figures from the same two numbers, so
   * there is nothing to repaint on load -- and repainting would risk
   * disagreeing with it before anybody typed anything. The button stays a
   * real submit for scripting-off readers; with scripting on it is redundant
   * and harmless. */
})();

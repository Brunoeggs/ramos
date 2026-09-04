"""A draft with named securities removed. Pure, and deliberately narrow.

This exists for exactly one purpose: to let the per-security engines run for the
holdings whose own data is sound, when the *portfolio* cannot be analysed because
one holding's adjustment basis is quarantined.

Read that sentence carefully, because the thing it does not say is the whole
design. `without()` does **not** produce a portfolio. It produces a vehicle whose
only legitimate outputs are per-security readings — one security's own return,
its own volatility, its own beta and R² against the benchmark, its own Sharpe.
Those four quantities are functions of that security's own return column and the
benchmark's, and of nothing else in the vector. Every portfolio-level figure a
reduced draft could be made to yield — a modeled volatility, a portfolio beta, a
drawdown, a contribution — describes a book nobody owns, and
`ramos.analytics.engine.analyze` says so in its own refusal message:

    "Analysing the rest of the portfolio without it would report a different
    portfolio than the one saved."

That refusal is correct and is not weakened here. The portfolio-level gate in
`engine.analyze` is untouched; the Risk screen, the cockpit, the Stats screen and
every stored snapshot still see `DATA_QUALITY_BLOCKED` for a book holding a
quarantined security. The one caller of this module extracts per-security numbers
and discards the rest, and a test asserts the reduced result never reaches a
portfolio field.

Why the weights are renormalized
--------------------------------
Not cosmetics, and not a reallocation. `portfolio.validation` makes
`weights_unbalanced` an **error** for a weight model, and `engine.analyze` refuses
on validation errors before it reaches any security — so a twelve-holding model
minus a 4% holding totals 96% and the reduced analysis would refuse for a second,
unrelated reason. Renormalizing is what makes the subset analysable at all.

It is safe here *because* of what this module is for: not one of the four
per-security quantities reads the weight vector.

- `own_return` is `compound(series.asset_returns[ticker])` — that security's own
  column.
- `standalone_volatility` is the diagonal of the covariance matrix — that
  security's own variance.
- `beta` and `r_squared` are one OLS slope and one squared correlation of that
  security's column against the factor's.
- the trailing Sharpe is that security's column against the risk-free series.

`tests/test_export_security_stats.py` proves it rather than asserting it: the same
three securities are analysed at three distinct weight vectors — 0.50/0.333/0.167
reached through this function, 1/3 apiece in a book of their own, and 90/5/5 — and
every one of the eighteen figures is required to be bit-identical. The blocked
fixture's holdings are 0.40/0.30/0.20/0.10 rather than four equal quarters for
exactly that reason: four quarters renormalize to 1/3 apiece, which is the vector
the clean book already has, and the comparison would have proved nothing about the
rescale.

What it does not adjust
-----------------------
Nothing else. `cash` is left alone — for a weight model the renormalized weights
total one and there is no residual; for a share-quantity book the weights come
from quantities and prices, `weights_unbalanced` does not apply, and rescaling
quantities would change the very market values the workbook reports.
"""

from __future__ import annotations

from collections.abc import Collection

from ramos.portfolio.types import ConstructionMode, PortfolioDraft
from ramos.portfolio.weights import normalize_weights


def without(draft: PortfolioDraft, omit: Collection[str]) -> PortfolioDraft:
    """The same draft without `omit`, renormalized so it still validates.

    Tickers are matched case-insensitively, because `Holding.__post_init__`
    upper-cases its own and a caller reading a payload has no such guarantee.

    Returns the draft unchanged when `omit` names nothing it holds, so a caller
    can pass an empty set and get byte-identical behaviour rather than a
    renormalized copy of a book that was already balanced.
    """
    drop = {str(t).strip().upper() for t in omit if str(t).strip()}
    if not drop:
        return draft

    kept = tuple(h for h in draft.holdings if h.ticker not in drop)
    if len(kept) == len(draft.holdings):
        return draft

    if draft.construction_mode is ConstructionMode.WEIGHT_MODEL:
        # `normalize_weights` divides by the **signed** total, which is right --
        # it is the same total `validation` measures against 1.0 -- and has one
        # consequence worth naming. Remove the dominant long leg of a hedge and
        # the remaining net can be near zero: the surviving weights then scale to
        # large magnitudes, and at exactly zero `normalize_weights` returns them
        # untouched, so the subset still fails `weights_unbalanced` and no
        # per-security figure is recovered at all.
        #
        # Neither outcome can produce a wrong number: the large-magnitude case
        # still yields the correct per-security readings, because none of them
        # reads the weight vector, and the zero case yields nothing rather than
        # something. What it can do is fail quietly, so `pipeline.export` states
        # the outcome in the workbook when a reduced pass recovers nothing --
        # whatever the reason.
        kept = normalize_weights(kept)
    return draft.with_holdings(kept)

"""Immediate price shocks: what the user assumed, and what the model infers.

**The direct arithmetic.** A portfolio's instantaneous return under a set of
security moves is `Sigma_i w_i * r_i`, where `w_i` is the signed fraction of net
asset value. That is all. It handles shorts, leverage, cash and weights above 100%
without a single special case, *provided the weights are the engine's signed NAV
fractions* — the same precondition Phase 2 states for its series builder. Feeding
it gross-normalized weights would book a phantom cash residual the moment a short
exists, which is the defect Phase 2 documents and Phase 3 repeated.

A short shocked downward gains. A short shocked upward loses, without limit, which
is why no ceiling is imposed on an upward move: a squeeze is a real event and the
one case where the sign handling most needs to be right.

**Two propagation models, and a scenario picks one.**

`CONDITIONAL_COVARIANCE` is the multivariate conditional mean of a joint
distribution: given `r_S = s` for the shocked set `S`, the unshocked set `U` is
estimated at

    E[r_U | r_S = s] = Sigma_US Sigma_SS^-1 s

The mean is taken as zero, which over a single shock horizon is both conservative
and the only choice that does not smuggle a drift assumption into a stress test.

Three things follow, and all three are why this model rather than a simpler one:

- **It is not correlation times the shock.** For a single shocked security the
  coefficient collapses to `sigma_ij / sigma_ii = rho_ij * sigma_j / sigma_i` — a
  regression beta, carrying the units of a return per unit of return. Correlation
  is dimensionless; multiplying it by a return produces a number that is not a
  return, and would give a 10%-volatility security and a 40%-volatility security
  the same response to the same shock. They do not have the same response.
- **It is order-free.** The whole system is solved once. There is no sequential
  application in which shocking NVDA and then AMD differs from the reverse,
  because there is no state to mutate between them.
- **It is scale-free in time.** Both blocks carry the same annualization, so the
  factor cancels and a periodic covariance and an annualized one give identical
  coefficients. That removes an entire class of factor-of-252 error from this path.

`MARKET_BETA` estimates every security from `r_i = beta_i * m` using Phase 4's own
per-security regressions against the stamped benchmark, holding each residual at
zero. It answers a genuinely different question — a broad move, not a named
security's move — and a scenario naming both is refused rather than blended,
because a set of moves half-derived from one model and half from another has no
single meaning.

**What neither model claims.** Both rest on relationships measured over the Phase 4
window, and both are therefore weakest exactly when a stress is most interesting:
in a crisis, relationships converge and a coefficient estimated in calm conditions
understates how much moves together. That is not a flaw to be corrected inside the
propagation — it is the reason correlation stress exists as a separate tool.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from ramos.risk.matrix import RiskMatrix, submatrix
from ramos.risk.types import RiskState
from ramos.scenarios.linalg import condition_estimate, solve
from ramos.scenarios.types import (
    Diagnostics,
    MoveSource,
    PropagationModel,
    ScenarioStatus,
    SecurityMove,
)

#: A conditional system this ill-conditioned is refused outright.
#:
#: A backstop rather than the main guard, and worth being honest about why. The
#: condition number of `Sigma_SS` bounds the propagation only when the shock
#: vector is generic; it says nothing about the case where the shock happens to
#: run *along* the near-null direction of the shocked block. `MAX_AMPLIFICATION`
#: is what catches that, and it catches it by measuring the answer rather than
#: the matrix.
MAX_CONDITION = 1.0e10

#: How far a propagated response may exceed the shock that produced it, measured
#: in each security's own standard deviations.
#:
#: **This is the guard that matters, and it exists because review broke the other
#: one.** Consider two near-identical securities — dual share classes, a fund and
#: its sister fund — shocked in *opposite* directions. That spread trade points
#: almost exactly along the near-null eigenvector of `Sigma_SS`, so
#: `Sigma_SS^-1 s` explodes while `cond(Sigma_SS)` stays unremarkable. Measured on
#: a matrix Phase 4 certifies as `ok`: a 5% spread between a pair correlated
#: 0.999999 propagated a third holding to **+4,880%**, reported as available.
#:
#: The bound is dimensionless — response-in-sigmas over shock-in-sigmas — so it
#: means the same thing for a 60%-volatility security as for a 10% one, and it is
#: measured rather than guessed:
#:
#:   - the reference book, eight realistic shock sets:      0.42 - 1.51
#:   - 300 random valid books with random shocks, worst:    5.42
#:   - spread trades on a near-twin pair:                   9.8 - 976
#:
#: 8.0 sits in the empty space between them. A model asked to extrapolate an
#: eight-sigma response from a shock it was told about is no longer interpolating
#: within anything it measured.
MAX_AMPLIFICATION = 8.0

#: Reconciliation tolerance for `Sigma w*r` against the portfolio impact. The
#: identity is exact in real arithmetic, so anything above rounding is a defect
#: rather than a tolerance to be widened.
RECONCILIATION_TOLERANCE = 1e-12


def index_of(matrix: RiskMatrix, ticker: str) -> int:
    """Row index of one ticker in a matrix. Callers have already checked membership."""
    return list(matrix.tickers).index(ticker)


def portfolio_impact(moves: Sequence[SecurityMove]) -> float:
    """`Sigma w_i r_i` over every security with a usable move.

    `math.fsum` rather than `sum`: the contributions of a levered book span orders
    of magnitude and naive accumulation loses the small ones.
    """
    return math.fsum(
        m.contribution for m in moves if m.contribution is not None
    )


def direct_moves(
    tickers: Sequence[str],
    weights: Sequence[float],
    shocks: Mapping[str, float],
) -> tuple[list[SecurityMove], list[str]]:
    """Apply named shocks and leave everything else unchanged.

    Returns the moves and the list of shocked tickers that are not in the book —
    reported rather than ignored, because a scenario naming a security the
    portfolio does not hold is almost always a mistake worth surfacing.
    """
    held = {t: i for i, t in enumerate(tickers)}
    unknown = [t for t in shocks if t not in held]

    moves: list[SecurityMove] = []
    for i, ticker in enumerate(tickers):
        weight = weights[i]
        if ticker in shocks:
            move = float(shocks[ticker])
            moves.append(
                SecurityMove(
                    ticker=ticker,
                    weight=weight,
                    move=move,
                    source=MoveSource.DIRECT,
                    contribution=weight * move,
                )
            )
        else:
            # Zero, and labelled `UNCHANGED` rather than left out. A security that
            # the scenario says nothing about contributes nothing, and saying so
            # explicitly is what distinguishes it from one the model could not
            # reach — which is `UNAVAILABLE` and a different statement.
            moves.append(
                SecurityMove(
                    ticker=ticker,
                    weight=weight,
                    move=0.0,
                    source=MoveSource.UNCHANGED,
                    contribution=0.0,
                )
            )
    return moves, unknown


def propagate_covariance(
    state: RiskState,
    shocks: Mapping[str, float],
) -> tuple[list[SecurityMove], Diagnostics, ScenarioStatus, str]:
    """Direct shocks plus the conditional mean of everything else.

    The covariance used is `state.covariance` — the base matrix, deliberately, even
    when the scenario also carries a risk stress. Propagating through a stressed
    covariance would make the estimated *returns* depend on a volatility
    assumption, entangling two axes a reader has every reason to expect to be
    independent. The limitation this leaves is stated in §5 of the methodology.
    """
    covariance = state.covariance
    tickers = list(state.tickers)
    weights = list(state.weights)

    if covariance is None:
        return (
            [],
            Diagnostics(),
            ScenarioStatus.INSUFFICIENT_HISTORY,
            "This portfolio has no covariance matrix, so nothing can be propagated "
            "from a shock. The named securities can still be shocked directly.",
        )

    # **The base matrix has to be one a covariance matrix could be.** Phase 4
    # measures this and records it; propagating without reading it meant an
    # indefinite matrix — one describing no possible set of random variables —
    # produced confident conditional estimates. Review found exactly that.
    if not state.validity.usable:
        return (
            [],
            Diagnostics(),
            ScenarioStatus.INVALID_MATRIX,
            (
                "This book's covariance matrix is not in a state that supports "
                f"conditional estimates ({state.validity.status.value.replace('_', ' ')}). "
                "The named securities can still be shocked directly, which needs no "
                "matrix at all."
            ),
        )

    named = [t for t in tickers if t in shocks]
    unknown = sorted(t for t in shocks if t not in tickers)
    if not named:
        return (
            [],
            Diagnostics(unavailable=tuple(unknown)),
            ScenarioStatus.MISSING_SECURITY,
            "None of the shocked securities is in this portfolio's risk model.",
        )

    others = [t for t in tickers if t not in shocks]

    # Sigma_SS, in the order of `named`, and Sigma_US as rows over `others`.
    ss = submatrix(covariance, named)
    if ss is None:
        return (
            [],
            Diagnostics(unavailable=tuple(unknown)),
            ScenarioStatus.INSUFFICIENT_HISTORY,
            "The covariance of the shocked securities could not be read.",
        )

    # Two different degeneracies land here and they read differently to a user.
    # A shocked security that never moved has no variance to condition on at all;
    # two shocked securities that moved identically have variance but no
    # independent direction between them. Naming the wrong one sends the reader
    # looking for the wrong problem.
    flat = [t for t in named if covariance.cells[index_of(covariance, t)][index_of(covariance, t)] <= 0.0]
    condition = condition_estimate(ss.cells)
    if flat:
        return (
            [],
            Diagnostics(
                condition_number=condition,
                shocked_count=len(named),
                unavailable=tuple(unknown),
            ),
            ScenarioStatus.ILL_CONDITIONED,
            (
                f"{', '.join(flat)} did not move at all over the risk window, so "
                "there is no measured relationship to carry a shock from. The move "
                "can still be applied directly to that holding without propagation."
            ),
        )
    if condition is None or condition > MAX_CONDITION:
        return (
            [],
            Diagnostics(
                condition_number=condition,
                shocked_count=len(named),
                unavailable=tuple(unknown),
            ),
            ScenarioStatus.ILL_CONDITIONED,
            (
                "The securities named in this shock moved so nearly identically "
                "over the risk window that the system relating them to the rest of "
                "the book cannot be solved stably. Propagating anyway would produce "
                "confident numbers from an unstable inverse. Shock fewer of them, or "
                "shock them directly without propagation."
            ),
        )

    rhs = [[float(shocks[t])] for t in named]
    solution = solve(ss.cells, rhs)
    if solution is None:
        return (
            [],
            Diagnostics(
                condition_number=condition,
                shocked_count=len(named),
                unavailable=tuple(unknown),
            ),
            ScenarioStatus.ILL_CONDITIONED,
            (
                "The covariance of the shocked securities is singular to working "
                "precision, so the conditional system has no unique solution. No "
                "regularization is applied: a repaired matrix would return numbers "
                "describing a covariance nobody supplied."
            ),
        )

    index = {t: i for i, t in enumerate(covariance.tickers)}
    alpha = [row[0] for row in solution]

    # Standard deviations in the matrix's own units, for the amplification check.
    sigma = {
        t: math.sqrt(max(0.0, covariance.cells[i][i]))
        for i, t in enumerate(covariance.tickers)
    }
    shock_sigmas = max(
        (abs(float(shocks[t])) / sigma[t] for t in named if sigma.get(t)),
        default=0.0,
    )

    moves: list[SecurityMove] = []
    propagated = 0
    # Holdings the matrix has no row for. Unreachable today, because Phase 4 builds
    # the covariance over exactly `state.tickers` — but the status must stay correct
    # if that ever changes, rather than relying on a warning a caller may not read.
    outside: list[str] = []
    for i, ticker in enumerate(tickers):
        weight = weights[i]
        if ticker in shocks:
            move = float(shocks[ticker])
            moves.append(
                SecurityMove(
                    ticker=ticker,
                    weight=weight,
                    move=move,
                    source=MoveSource.DIRECT,
                    contribution=weight * move,
                )
            )
            continue
        row = index.get(ticker)
        if row is None:
            outside.append(ticker)
            moves.append(
                SecurityMove(
                    ticker=ticker,
                    weight=weight,
                    move=None,
                    source=MoveSource.UNAVAILABLE,
                    contribution=None,
                    note="Not in the covariance matrix, so no response is estimated.",
                )
            )
            continue
        cells = covariance.cells[row]
        move = math.fsum(cells[index[named[k]]] * alpha[k] for k in range(len(named)))
        # The sensitivity behind the move, for one shocked security. With several
        # it is a vector and no single number represents it, so it is left absent
        # rather than reported as the first element of something.
        coefficient = (move / float(shocks[named[0]])) if len(named) == 1 and shocks[named[0]] else None
        moves.append(
            SecurityMove(
                ticker=ticker,
                weight=weight,
                move=move,
                source=MoveSource.PROPAGATED,
                contribution=weight * move,
                coefficient=coefficient,
            )
        )
        propagated += 1

    # Measured on the response rather than on the matrix. See `MAX_AMPLIFICATION`.
    if shock_sigmas > 0.0:
        worst = 0.0
        culprit = ""
        for m in moves:
            if m.source is not MoveSource.PROPAGATED or m.move is None:
                continue
            scale = sigma.get(m.ticker)
            if not scale:
                continue
            ratio = (abs(m.move) / scale) / shock_sigmas
            if ratio > worst:
                worst, culprit = ratio, m.ticker
        if worst > MAX_AMPLIFICATION:
            return (
                [],
                Diagnostics(
                    observations=covariance.observations,
                    condition_number=condition,
                    shocked_count=len(named),
                    unavailable=tuple(unknown),
                ),
                ScenarioStatus.ILL_CONDITIONED,
                (
                    f"These moves imply a response for {culprit} about "
                    f"{worst:.0f} times larger, relative to its own volatility, than "
                    "the shock that produced it. That happens when the securities "
                    "named are asked to move apart despite having moved almost "
                    "identically over the risk window: the model has no measured "
                    "basis for pulling them apart and answers with an extrapolation "
                    "rather than an estimate. Shock them in the same direction, "
                    "shock fewer of them, or apply the moves directly without "
                    "propagation."
                ),
            )

    direct_total = math.fsum(
        m.contribution for m in moves
        if m.source is MoveSource.DIRECT and m.contribution is not None
    )
    total = portfolio_impact(moves)

    diagnostics = Diagnostics(
        observations=covariance.observations,
        window_start=state.days[0] if state.days else None,
        window_end=state.days[-1] if state.days else None,
        condition_number=condition,
        shocked_count=len(named),
        propagated_count=propagated,
        unavailable=tuple(sorted(set(unknown) | set(outside))),
        direct_share=(direct_total / total) if total else None,
    )
    status = (
        ScenarioStatus.PARTIAL_COVERAGE if outside else ScenarioStatus.AVAILABLE
    )
    note = (
        f"{', '.join(outside)} are not in this book's risk model, so no response is "
        "estimated for them and their weight is not represented in the impact."
        if outside
        else ""
    )
    return moves, diagnostics, status, note


def propagate_market_beta(
    state: RiskState,
    market_move: float,
    betas: Mapping[str, float | None],
    *,
    overrides: Mapping[str, float] | None = None,
    benchmark_label: str = "",
) -> tuple[list[SecurityMove], Diagnostics, ScenarioStatus, str]:
    """A broad market move, carried to each security by its own beta.

    Residuals are held at zero, which is the model's defining assumption and its
    main limitation: it says what each security does *on average* for a market move
    of this size, and a book's actual outcome differs from that by exactly the
    idiosyncratic part Phase 4 measures separately.

    A security whose beta could not be estimated is `UNAVAILABLE`, not zero. Zero
    would assert that it is uncorrelated with the market, which is a strong claim
    and usually a false one; the absence of an estimate is a different statement
    and is reported as one.
    """
    overrides = dict(overrides or {})
    tickers = list(state.tickers)
    weights = list(state.weights)

    moves: list[SecurityMove] = []
    unavailable: list[str] = []
    modeled = 0

    for i, ticker in enumerate(tickers):
        weight = weights[i]
        if ticker in overrides:
            move = float(overrides[ticker])
            moves.append(
                SecurityMove(
                    ticker=ticker,
                    weight=weight,
                    move=move,
                    source=MoveSource.DIRECT,
                    contribution=weight * move,
                )
            )
            continue
        beta = betas.get(ticker)
        if beta is None or not math.isfinite(beta):
            unavailable.append(ticker)
            moves.append(
                SecurityMove(
                    ticker=ticker,
                    weight=weight,
                    move=None,
                    source=MoveSource.UNAVAILABLE,
                    contribution=None,
                    note=(
                        "No beta could be estimated for this holding over the risk "
                        "window, so its response is unknown rather than zero."
                    ),
                )
            )
            continue
        move = beta * market_move
        moves.append(
            SecurityMove(
                ticker=ticker,
                weight=weight,
                move=move,
                source=MoveSource.PROPAGATED,
                contribution=weight * move,
                coefficient=beta,
                note=(
                    f"Beta of {beta:.2f} against {benchmark_label}."
                    if benchmark_label
                    else f"Beta of {beta:.2f}."
                ),
            )
        )
        modeled += 1

    if not modeled and not overrides:
        return (
            moves,
            Diagnostics(unavailable=tuple(unavailable)),
            ScenarioStatus.INSUFFICIENT_HISTORY,
            (
                "No holding in this portfolio has a usable beta over the risk "
                "window, so a market move cannot be carried to any of them."
            ),
        )

    direct_total = math.fsum(
        m.contribution for m in moves
        if m.source is MoveSource.DIRECT and m.contribution is not None
    )
    total = portfolio_impact(moves)

    diagnostics = Diagnostics(
        observations=state.observations,
        window_start=state.days[0] if state.days else None,
        window_end=state.days[-1] if state.days else None,
        shocked_count=len(overrides),
        propagated_count=modeled,
        unavailable=tuple(unavailable),
        direct_share=(direct_total / total) if total else None,
    )
    status = (
        ScenarioStatus.PARTIAL_COVERAGE if unavailable else ScenarioStatus.AVAILABLE
    )
    note = ""
    if unavailable:
        note = (
            f"{len(unavailable)} holding(s) have no usable beta, so the impact "
            "below covers only the rest of the book."
        )
    return moves, diagnostics, status, note


def reconcile(
    moves: Sequence[SecurityMove], impact: float
) -> tuple[float, bool]:
    """`impact - Sigma contributions`. Reported, never normalized away.

    The identity is exact by construction — the impact *is* the sum — so this
    exists to catch a future edit that computes the total some other way. A
    residual that is not rounding means two routes to the same number disagree,
    and that is worth a failing test rather than a quiet correction.
    """
    total = math.fsum(m.contribution for m in moves if m.contribution is not None)
    residual = impact - total
    return residual, abs(residual) <= RECONCILIATION_TOLERANCE

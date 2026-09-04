"""Pairwise readings off an already-built correlation matrix.

Pure and I/O-free, like the rest of `ramos/risk/`. Every function here takes a
`RiskMatrix` that `matrix.py` already built and reads it. **Nothing in this module
computes a correlation.** That is the Phase 4 rule and it is the reason this file
is small: a ranking derived from a second matrix would rank pairs the heat map on
the Risk screen does not show, and both would look equally settled.

Two things this module exists to get right, both of which a naive implementation
gets wrong in a way that renders as a confident number.

**A zero is not always a zero.** `correlation_matrix` gives a security that never
moved a row, a column *and a diagonal* of zeros — deliberately, because a security
with no variance has no correlation with anything. So a pair involving it reads
`0.0`, which is indistinguishable from perfect diversification if you only look at
the cell. Ranked naively, a security that has not traded becomes the best
diversifier in the book and gets shown to somebody as a finding. `measurable()`
detects it the way the convention allows — a measurable security has `1.0` on its
own diagonal — and every function here excludes it and says so.

**The interesting pair is not the extreme pair.** A 0.99 correlation between two
holdings at 0.4% each is arithmetically the top of the list and practically
nothing. `Pair.joint` is the product of the two gross weights, and
`ranked(..., by="material")` orders by `|rho| * joint` so the pairs a reader is
shown are the ones that move the book. Both orderings are available because they
answer different questions; neither is a default that hides the other.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Literal, Mapping

from ramos.risk.matrix import RiskMatrix

#: Correlation at or above which two securities are treated as one cluster.
#:
#: 0.70 is a stated convention, not a discovery: it is roughly where two equities
#: stop being separable positions and start being one bet expressed twice, and it
#: is the number the clustering is documented against. `clusters()` takes it as a
#: parameter so no caller has to accept it silently, and the screen prints it.
CLUSTER_THRESHOLD = 0.70


@dataclass(frozen=True, slots=True)
class Pair:
    """Two securities and what the matrix says about them."""

    a: str
    b: str
    correlation: float
    weight_a: float
    weight_b: float

    @property
    def joint(self) -> float:
        """Gross weight product — how much of the book this pair actually is.

        Gross, so a hedge counts as a position. `abs` on each leg rather than on
        the product, because two shorts are as jointly material as two longs and
        signing the product would rank them below a pair half their size.
        """
        return abs(self.weight_a) * abs(self.weight_b)

    @property
    def materiality(self) -> float:
        return abs(self.correlation) * self.joint

    @property
    def diversifying(self) -> bool:
        return self.correlation < 0.0


def measurable(matrix: RiskMatrix) -> tuple[str, ...]:
    """The tickers whose correlation row means something.

    A measurable security carries `1.0` on its own diagonal. A security with no
    variance carries `0.0` there — see `matrix.correlation_matrix`, which sets the
    whole row, column and diagonal to zero rather than pretending a flat line is
    perfectly correlated with itself.
    """
    out: list[str] = []
    for i, ticker in enumerate(matrix.tickers):
        cell = matrix.cells[i][i] if i < len(matrix.cells) else 0.0
        if cell > 0.5:
            out.append(ticker)
    return tuple(out)


def unmeasurable(matrix: RiskMatrix) -> tuple[str, ...]:
    """The complement of `measurable`, reported rather than dropped in silence."""
    keep = set(measurable(matrix))
    return tuple(t for t in matrix.tickers if t not in keep)


def ranked(
    matrix: RiskMatrix,
    weights: Mapping[str, float] | None = None,
    *,
    by: Literal["correlation", "material"] = "correlation",
    limit: int = 0,
) -> tuple[Pair, ...]:
    """Every measurable off-diagonal pair, ordered.

    `by="correlation"` is the arithmetic order: most correlated first. `by="material"`
    weights each pair by how much of the book it is, which is the order worth
    showing a reader. Ties break on the ticker names so the output is stable — an
    unstable order makes two screenshots of the same portfolio disagree.
    """
    ok = measurable(matrix)
    index = {t: i for i, t in enumerate(matrix.tickers)}
    w = dict(weights or {})
    out: list[Pair] = []
    for i, a in enumerate(ok):
        for b in ok[i + 1 :]:
            ia, ib = index[a], index[b]
            rho = matrix.cells[ia][ib]
            out.append(
                Pair(
                    a=a,
                    b=b,
                    correlation=float(rho),
                    weight_a=float(w.get(a, 0.0)),
                    weight_b=float(w.get(b, 0.0)),
                )
            )
    if by == "material":
        out.sort(key=lambda p: (-p.materiality, p.a, p.b))
    else:
        out.sort(key=lambda p: (-p.correlation, p.a, p.b))
    return tuple(out[:limit]) if limit > 0 else tuple(out)


def extremes(
    matrix: RiskMatrix, weights: Mapping[str, float] | None = None
) -> tuple[Pair | None, Pair | None]:
    """The most and least correlated measurable pairs.

    Both or neither. A book with fewer than two measurable securities has no pair,
    and returning one half of the answer would put a "most correlated" row on a
    screen with nothing beside it to compare against.
    """
    order = ranked(matrix, weights, by="correlation")
    if not order:
        return None, None
    return order[0], order[-1]


def clusters(
    matrix: RiskMatrix, *, threshold: float = CLUSTER_THRESHOLD
) -> tuple[tuple[str, ...], ...]:
    """Groups of securities linked at or above `threshold`.

    Single linkage on the absolute correlation — a transitive closure, not a
    centroid method. Deliberately the simplest defensible definition: it needs no
    distance metric nobody supplied, no cluster count nobody chose, and no random
    initialisation, so it returns the same groups every time for the same matrix.
    Its known property is chaining (A-B at 0.72 and B-C at 0.72 puts A and C
    together at whatever their own correlation is), which is why the screen names
    the threshold and shows the pairs rather than only the groups.

    Absolute correlation, because a short leg at -0.9 against its own hedge is one
    bet expressed twice as surely as a long pair at +0.9.

    Unmeasurable securities are excluded. A singleton group is still a group: it is
    the honest statement that this holding is linked to nothing else in the book.
    """
    ok = measurable(matrix)
    index = {t: i for i, t in enumerate(matrix.tickers)}
    parent = {t: t for t in ok}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(ok):
        for b in ok[i + 1 :]:
            if abs(matrix.cells[index[a]][index[b]]) >= threshold:
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[rb] = ra

    groups: dict[str, list[str]] = {}
    for t in ok:
        groups.setdefault(find(t), []).append(t)
    # Largest first, then alphabetically by the first member, so the order is
    # stable and the biggest concentration reads first.
    return tuple(
        tuple(sorted(members))
        for members in sorted(
            groups.values(), key=lambda m: (-len(m), sorted(m)[0])
        )
    )


def average_correlation(
    matrix: RiskMatrix, weights: Mapping[str, float] | None = None
) -> float | None:
    """Mean off-diagonal correlation over the measurable pairs.

    Unweighted by default and weighted by joint gross weight when weights are
    given. Returned as `None` rather than `0.0` when there is no pair to average —
    zero is a correlation and "there is no pair" is not one.
    """
    order = ranked(matrix, weights, by="correlation")
    if not order:
        return None
    if weights:
        total = sum(p.joint for p in order)
        if total > 0.0:
            return sum(p.correlation * p.joint for p in order) / total
    return sum(p.correlation for p in order) / len(order)


def neighbours(
    matrix: RiskMatrix,
    ticker: str,
    weights: Mapping[str, float] | None = None,
    *,
    limit: int = 0,
) -> tuple[Pair, ...]:
    """Every measurable pair involving one security, most correlated first.

    `Pair.a` is always the requested ticker on the way out, so a caller rendering
    a row does not have to work out which end it asked about.
    """
    want = ticker.strip().upper()
    out: list[Pair] = []
    for p in ranked(matrix, weights, by="correlation"):
        if p.a == want:
            out.append(p)
        elif p.b == want:
            out.append(
                Pair(
                    a=p.b,
                    b=p.a,
                    correlation=p.correlation,
                    weight_a=p.weight_b,
                    weight_b=p.weight_a,
                )
            )
    return tuple(out[:limit]) if limit > 0 else tuple(out)


def pair_of(pairs: Iterable[Pair], a: str, b: str) -> Pair | None:
    want = {a.strip().upper(), b.strip().upper()}
    for p in pairs:
        if {p.a, p.b} == want:
            return p
    return None

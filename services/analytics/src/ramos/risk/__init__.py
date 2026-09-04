"""Phase 4 — deep risk. Pure and I/O-free, like `analytics` and `comparison`.

Every calculation here consumes one `RiskState` or a state explicitly derived from
it. Nothing in this package chooses its own window, observations, weights,
annualization, missing-data behaviour, return basis or constituent universe — a
dashboard where the covariance matrix says one thing and the risk decomposition
quietly used another sample is worse than no dashboard, because both numbers look
equally confident.
"""

from ramos.risk.spectral import (
    EFFECTIVE_THRESHOLD,
    Concentration,
    Eigen,
    concentration,
    symmetric_eigen,
)

__all__ = [
    "EFFECTIVE_THRESHOLD",
    "Concentration",
    "Eigen",
    "concentration",
    "symmetric_eigen",
]

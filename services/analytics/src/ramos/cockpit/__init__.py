"""The model cockpit's disclosure layer. Pure, and it measures nothing.

Phases 2 to 7 built the measurements. This package builds the contract under
which a simplified screen is allowed to quote them:

* `types` — `Reading`, the one type a cockpit figure may be. It cannot be
  constructed without naming its evidence and its source, and it refuses to hold
  a value under an unavailable status.
* `assumptions` — the market assumptions this system can actually explain, which
  is the estimation window and one basis switch. There are no capital market
  assumptions here because nothing in this platform produces one.
* `columns` — the contextual metric a holdings row can show, each one an existing
  Phase 2, 4 or 7 output, named with the engine that produced it.
* `recovery` — how long a replayed fall took to come back, and the three cases
  where that question has no answer.

Orchestration is `pipeline.cockpit`; the screen is `api.cockpit`. Nothing in this
package imports either, or touches a database.
"""

from ramos.cockpit.assumptions import (
    AssumptionBasis,
    MarketAssumption,
    assumption,
    assumptions_for,
)
from ramos.cockpit.columns import COLUMNS, HoldingColumn, column
from ramos.cockpit.recovery import Recovery, RecoveryKind
from ramos.cockpit.types import Evidence, NotAReading, Reading, ReadingStatus

__all__ = [
    "COLUMNS",
    "AssumptionBasis",
    "Evidence",
    "HoldingColumn",
    "MarketAssumption",
    "NotAReading",
    "Reading",
    "ReadingStatus",
    "Recovery",
    "RecoveryKind",
    "assumption",
    "assumptions_for",
    "column",
]

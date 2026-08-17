"""Ramos portfolio analytics engine.

Layering (see docs/architecture.html):

    ramos.uw          vendor boundary - the only module that knows Unusual Whales exists
    ramos.marketdata  normalization, corporate actions, reconciliation, return series
    ramos.rates       risk-free curve
    ramos.pipeline    orchestration: fetch -> normalize -> classify -> series

Nothing here performs I/O except `ramos.uw` and `ramos.pipeline`. The analytics
functions added in Phase 2 stay pure so they can be unit-tested in isolation and
reused by other applications or agents.
"""

from ramos.config import ENGINE_VERSION, settings

__all__ = ["ENGINE_VERSION", "settings"]

"""Vendor error taxonomy.

Callers should be able to distinguish "this ticker has no data" from "we lost API
access" from "the vendor is down", because the correct response differs: skip,
alert loudly, or retry.
"""

from __future__ import annotations


class UWError(RuntimeError):
    """Base for all Unusual Whales client errors."""


class UWAuthError(UWError):
    """401/403 — bad key, or the plan no longer covers this endpoint.

    Raised loudly on purpose: a silent tier downgrade would quietly degrade
    analytics (e.g. losing the risk-free rate) rather than failing.
    """


class UWNotFound(UWError):
    """404 — unknown symbol or resource."""


class UWUnprocessable(UWError):
    """422 — the vendor rejected the parameters."""


class UWRateLimited(UWError):
    """429 — retried with backoff before this surfaces."""


class UWServerError(UWError):
    """5xx — retried with backoff before this surfaces."""


class UWDataError(UWError):
    """The response parsed but violates an invariant we depend on."""

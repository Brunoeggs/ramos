"""Unusual Whales vendor boundary."""

from .client import RateStatus, UWClient
from .errors import (
    UWAuthError,
    UWDataError,
    UWError,
    UWNotFound,
    UWRateLimited,
    UWServerError,
    UWUnprocessable,
)

__all__ = [
    "UWClient",
    "RateStatus",
    "UWError",
    "UWAuthError",
    "UWNotFound",
    "UWUnprocessable",
    "UWRateLimited",
    "UWServerError",
    "UWDataError",
]

"""Enrichment: the four template fields Ramos cannot compute, and their bridge.

`types` is pure. `workbook` writes and reads one file on disk and is the only
runtime user of openpyxl in this application; the client export path still uses
the standard library alone, and a test keeps it that way.

Orchestration is `ramos.pipeline.enrichment`; persistence is `ramos.db.enrichment`;
the admin screen is `ramos.api.enrichment`.
"""

from ramos.enrichment.types import (
    COUNT_TO_FREQUENCY,
    PREFERENCE,
    STALE_AFTER,
    Field,
    Kind,
    Rejected,
    Source,
    Status,
    Value,
    normalize_frequency,
    status_for,
)

__all__ = [
    "COUNT_TO_FREQUENCY",
    "PREFERENCE",
    "STALE_AFTER",
    "Field",
    "Kind",
    "Rejected",
    "Source",
    "Status",
    "Value",
    "normalize_frequency",
    "status_for",
]

"""Canonical sector taxonomy.

Finding 05: UW exposes three mutually incompatible sector schemes.

  * /api/stock/{t}/info        -> "Technology"                (title case, coarse)
  * /api/companies/{t}/profile -> "TECHNOLOGY" + industry      (upper case)
  * /api/etfs/{t}/weights      -> "Health Technology",
                                  "Process Industries", ...    (FactSet/RBICS style)

These cannot be joined. Without normalization, a portfolio's sector exposure and the
same portfolio's ETF look-through exposure disagree, and neither reconciles to a
benchmark — while sector exposure is a headline number on several screens.

We normalize to an 11-sector GICS-like set at ingest and keep the raw value alongside,
so a mapping error is always traceable and correctable.
"""

from __future__ import annotations

from enum import Enum


class Sector(str, Enum):
    ENERGY = "Energy"
    MATERIALS = "Materials"
    INDUSTRIALS = "Industrials"
    CONSUMER_DISCRETIONARY = "Consumer Discretionary"
    CONSUMER_STAPLES = "Consumer Staples"
    HEALTH_CARE = "Health Care"
    FINANCIALS = "Financials"
    INFORMATION_TECHNOLOGY = "Information Technology"
    COMMUNICATION_SERVICES = "Communication Services"
    UTILITIES = "Utilities"
    REAL_ESTATE = "Real Estate"
    #: Cash, cash equivalents, money-market.
    CASH = "Cash"
    #: Multi-sector wrappers (broad ETFs) before look-through resolves them.
    DIVERSIFIED = "Diversified"
    #: Recognized input that maps nowhere clean, or missing data.
    UNCLASSIFIED = "Unclassified"


#: Raw label (lower-cased, whitespace-collapsed) -> canonical sector.
#: Covers all three vendor schemes in one table.
_SECTOR_ALIASES: dict[str, Sector] = {
    # ---- scheme A/B: /stock/info and /companies/profile ----
    "energy": Sector.ENERGY,
    "basic materials": Sector.MATERIALS,
    "materials": Sector.MATERIALS,
    "industrials": Sector.INDUSTRIALS,
    "industrial goods": Sector.INDUSTRIALS,
    "consumer cyclical": Sector.CONSUMER_DISCRETIONARY,
    "consumer discretionary": Sector.CONSUMER_DISCRETIONARY,
    "consumer defensive": Sector.CONSUMER_STAPLES,
    "consumer staples": Sector.CONSUMER_STAPLES,
    "healthcare": Sector.HEALTH_CARE,
    "health care": Sector.HEALTH_CARE,
    "financial services": Sector.FINANCIALS,
    "financial": Sector.FINANCIALS,
    "financials": Sector.FINANCIALS,
    "technology": Sector.INFORMATION_TECHNOLOGY,
    "information technology": Sector.INFORMATION_TECHNOLOGY,
    "communication services": Sector.COMMUNICATION_SERVICES,
    "communications": Sector.COMMUNICATION_SERVICES,
    "utilities": Sector.UTILITIES,
    "real estate": Sector.REAL_ESTATE,
    # ---- scheme C: /etfs/weights (FactSet/RBICS style) ----
    "electronic technology": Sector.INFORMATION_TECHNOLOGY,
    "technology services": Sector.INFORMATION_TECHNOLOGY,
    "health technology": Sector.HEALTH_CARE,
    "health services": Sector.HEALTH_CARE,
    "finance": Sector.FINANCIALS,
    "retail trade": Sector.CONSUMER_DISCRETIONARY,
    "consumer durables": Sector.CONSUMER_DISCRETIONARY,
    "consumer services": Sector.CONSUMER_DISCRETIONARY,
    "consumer non-durables": Sector.CONSUMER_STAPLES,
    "distribution services": Sector.INDUSTRIALS,
    "industrial services": Sector.INDUSTRIALS,
    "producer manufacturing": Sector.INDUSTRIALS,
    "transportation": Sector.INDUSTRIALS,
    "commercial services": Sector.INDUSTRIALS,
    "process industries": Sector.MATERIALS,
    "non-energy minerals": Sector.MATERIALS,
    "energy minerals": Sector.ENERGY,
    "utilities services": Sector.UTILITIES,
    "communications services": Sector.COMMUNICATION_SERVICES,
    # ---- wrappers / non-equity ----
    "cash": Sector.CASH,
    "cash and equivalents": Sector.CASH,
    "money market": Sector.CASH,
    "diversified": Sector.DIVERSIFIED,
    "multi-sector": Sector.DIVERSIFIED,
    "etf": Sector.DIVERSIFIED,
    "miscellaneous": Sector.UNCLASSIFIED,
    "other": Sector.UNCLASSIFIED,
}

#: Sector ETF proxies, used for sector benchmarks and factor-shock propagation.
SECTOR_ETFS: dict[Sector, str] = {
    Sector.ENERGY: "XLE",
    Sector.MATERIALS: "XLB",
    Sector.INDUSTRIALS: "XLI",
    Sector.CONSUMER_DISCRETIONARY: "XLY",
    Sector.CONSUMER_STAPLES: "XLP",
    Sector.HEALTH_CARE: "XLV",
    Sector.FINANCIALS: "XLF",
    Sector.INFORMATION_TECHNOLOGY: "XLK",
    Sector.COMMUNICATION_SERVICES: "XLC",
    Sector.UTILITIES: "XLU",
    Sector.REAL_ESTATE: "XLRE",
}


def normalize_sector(raw: object) -> Sector:
    """Map any vendor sector label onto the canonical set.

    Unrecognized values return UNCLASSIFIED rather than raising: an unmapped label
    should degrade one security's exposure, not fail a whole portfolio's analysis.
    Use `unmapped_labels` in the ingest job to find and fix gaps.
    """
    if raw is None:
        return Sector.UNCLASSIFIED
    key = " ".join(str(raw).strip().lower().split())
    if not key:
        return Sector.UNCLASSIFIED
    return _SECTOR_ALIASES.get(key, Sector.UNCLASSIFIED)


def is_mapped(raw: object) -> bool:
    """Whether `raw` has an explicit mapping (as opposed to falling through)."""
    if raw is None:
        return False
    key = " ".join(str(raw).strip().lower().split())
    return key in _SECTOR_ALIASES


def unmapped_labels(raw_values: object) -> list[str]:
    """Distinct labels with no mapping. Feed the data-quality surface."""
    seen: dict[str, None] = {}
    for value in raw_values or []:  # type: ignore[union-attr]
        if value is None:
            continue
        key = " ".join(str(value).strip().lower().split())
        if key and key not in _SECTOR_ALIASES:
            seen.setdefault(str(value).strip(), None)
    return sorted(seen)

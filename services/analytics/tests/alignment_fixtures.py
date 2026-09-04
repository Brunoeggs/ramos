"""Scaffolding for the Phase 5 tests.

Two kinds of helper.

`answers(...)` builds questionnaire response dictionaries from short keyword
arguments, so a test can say what kind of investor it means rather than spelling out
seven ids.

`risk_payload(...)` builds a **synthetic Phase 4 payload** shaped exactly like
`pipeline.risk.risk_payload`'s output. That is deliberate and is the only way to test
the thing that matters most about the portfolio score: its status-awareness. A test
needs to be able to say "the factor split is present but not interpretable" or "the
look-through is stale", and constructing those states through the real engine would
mean manufacturing a portfolio whose covariance happens to be near-singular. Building
the payload directly makes the status the subject of the test rather than a side
effect of the fixture.

The shapes here are checked against the real thing by `test_alignment_api.py`, which
runs against a live database — so a drift between this fixture and the real payload
shows up as a failure there rather than as a quietly passing unit test.
"""

from __future__ import annotations

import math
from typing import Any

from ramos.alignment.scale import HORIZON_FACTOR, SESSIONS_PER_YEAR

#: A complete, internally consistent, middle-of-the-road response set.
BALANCED = {
    "tolerable_decline": "moderate",
    "drawdown_reaction": "hold",
    "objective": "balanced",
    "horizon": "5_to_10",
    "liquidity": "small",
    "income_dependence": "modest",
    "loss_impact": "uncomfortable",
}


def answers(**overrides: str) -> dict[str, str]:
    """A balanced response set with the named answers replaced."""
    return {**BALANCED, **overrides}


def partial(*question_ids: str) -> dict[str, str]:
    """Only the named questions answered, from the balanced set."""
    return {k: v for k, v in BALANCED.items() if k in question_ids}


def metric(
    value: float | None,
    status: str = "available",
    *,
    unit: str = "fraction",
    note: str = "",
) -> dict[str, Any]:
    """A `Metric` as it serializes — always the full object, never a bare null."""
    return {
        "key": "m",
        "value": value,
        "status": status,
        "note": note,
        "unit": unit,
    }


def daily_sigma(annual: float) -> float:
    return annual / math.sqrt(SESSIONS_PER_YEAR)


def cvar_for_ratio(annual_volatility: float, ratio: float) -> float:
    """The daily CVaR-95 that produces a given fat-tail ratio.

    Lets a test say "this book's tail is 1.3x normal" and get the input that means
    it, rather than hard-coding a number whose relationship to the assertion is
    invisible.
    """
    from ramos.alignment.scale import GAUSSIAN_CVAR_95_MULTIPLE

    return GAUSSIAN_CVAR_95_MULTIPLE * daily_sigma(annual_volatility) * ratio


def risk_payload(
    *,
    volatility: float | None = 0.155,
    volatility_status: str = "available",
    status: str = "ok",
    tickers: tuple[str, ...] = ("AAA", "BBB"),
    weights: tuple[float, ...] = (0.6, 0.4),
    cash: float = 0.0,
    effective_dimensions: float | None = 6.0,
    concentration_available: bool = True,
    fragile: bool = False,
    matrix_status: str = "ok",
    observations: int = 4000,
    minimum_observations: int = 60,
    lookthrough_residual: float | None = 0.0,
    lookthrough_reconciled: bool = True,
    lookthrough_stale: tuple[str, ...] = (),
    forward_status: str = "unavailable",
    forward_coverage: float = 0.0,
    implied: dict[str, float] | None = None,
    include_factor: bool = True,
    factor_status: str = "available",
    systematic_share: float | None = 0.7,
    correlation: tuple[tuple[float, ...], ...] | None = None,
    config_hash: str = "risk-hash",
    version_id: str | None = "ver-1",
    version_no: int | None = 1,
) -> dict[str, Any]:
    """A Phase 4 payload with every status independently controllable."""
    order = len(tickers)
    gross = math.fsum(abs(w) for w in weights)
    net = math.fsum(weights)

    if correlation is None:
        correlation = tuple(
            tuple(1.0 if i == j else 0.3 for j in range(order)) for i in range(order)
        )

    # A periodic covariance whose diagonal annualizes back to `volatility` for every
    # holding — enough for the implied-range construction to have something real to
    # substitute into.
    per_name = (volatility or 0.0) / math.sqrt(SESSIONS_PER_YEAR)
    covariance_cells = tuple(
        tuple(
            (per_name**2) if i == j else (per_name**2) * correlation[i][j]
            for j in range(order)
        )
        for i in range(order)
    )

    payload: dict[str, Any] = {
        "status": status,
        "message": "" if status == "ok" else "the risk model is unavailable",
        "portfolio": {"id": "pf-1", "name": "Test book", "version_no": version_no},
        "config_hash": config_hash,
        "conventions": {
            "portfolio_version_id": version_id,
            "minimum_observations": minimum_observations,
            "observations": observations,
        },
        "realized_volatility": metric(volatility, volatility_status),
        "state": {
            "tickers": list(tickers),
            "weights": list(weights),
            "cash_weight": cash,
            "net_exposure": net,
            "gross_exposure": gross,
            "leverage_ratio": (gross / net) if abs(net) > 1e-12 else None,
            "observations": observations,
            "validity": {"status": matrix_status, "usable": matrix_status in ("ok", "near_singular")},
            "covariance": {
                "tickers": list(tickers),
                "cells": [list(row) for row in covariance_cells],
                "periods_per_year": SESSIONS_PER_YEAR,
                "annualized": False,
                "observations": observations,
            },
            "correlation": {
                "tickers": list(tickers),
                "cells": [list(row) for row in correlation],
                "observations": observations,
            },
        },
    }

    if status != "ok":
        payload.update(
            {
                "decomposition": None,
                "concentration": None,
                "factor": None,
                "conditional": None,
                "lookthrough": None,
                "forward": None,
            }
        )
        return payload

    payload["decomposition"] = {
        "volatility": metric(volatility, volatility_status),
        "variance": metric((volatility or 0.0) ** 2, volatility_status),
        "undiversified_volatility": metric(volatility, volatility_status),
        "diversification_ratio": metric(1.2, "available", unit="ratio"),
        "contributions": [],
        "share_dispersion": 1.0,
        "fragile": fragile,
        "residual": 0.0,
        "reconciled": True,
        "status": "available" if volatility is not None else "unavailable",
        "available": volatility is not None,
        "note": "",
    }

    payload["concentration"] = {
        "eigenvalues": [],
        "explained": [],
        "cumulative": [],
        "first": 0.4,
        "top_three": 0.8,
        "components_for_90": 3,
        "effective_dimensions": effective_dimensions,
        "first_loadings": [],
        "basis": "covariance",
        "scale": "annualized",
        "observations": observations,
        "available": concentration_available,
        "note": "",
    }

    if include_factor:
        payload["factor"] = {
            "beta": metric(1.0, factor_status, unit="ratio"),
            "total_variance": metric((volatility or 0.0) ** 2, factor_status),
            "systematic_variance": metric(0.01, factor_status),
            "idiosyncratic_variance": metric(0.005, factor_status),
            "systematic_volatility": metric(0.1, factor_status),
            "idiosyncratic_volatility": metric(0.07, factor_status),
            "systematic_share": metric(systematic_share, factor_status, unit="ratio"),
            "r_squared": metric(0.7, factor_status, unit="ratio"),
            "securities": [],
            "benchmark": "S&P 500",
            "residual": 0.0,
            "reconciled": True,
            "observations": observations,
            "status": factor_status,
            "available": factor_status == "available",
            "note": "",
        }
    else:
        payload["factor"] = None

    payload["conditional"] = {
        "average_overall": 0.5,
        "average_stressed": 0.45,
        "average_calm": 0.4,
        "average_shift": -0.05,
        "downside_asymmetry": 0.05,
        "pairs": [],
        "benchmark": "S&P 500",
        "stress_threshold": -0.02,
        "stressed_observations": 400,
        "calm_observations": 400,
        "total_observations": observations,
        "status": "available",
        "available": True,
        "note": "",
    }

    payload["lookthrough"] = {
        "exposures": [],
        "residuals": [],
        "residual_weight": lookthrough_residual,
        "opaque": [],
        "stale": list(lookthrough_stale),
        "sources": [],
        "reconciliation": 0.0,
        "reconciled": lookthrough_reconciled,
        "amplified": [],
        "available": lookthrough_reconciled,
        "note": "",
        "warnings": [],
        "concentration_shift": {
            "top": 5,
            "direct": 0.7,
            "effective": 0.6,
            "shift": -0.1,
            "names_direct": order,
            "names_effective": order,
        },
    }

    implied = implied or {}
    payload["forward"] = {
        "securities": [
            {
                "ticker": ticker,
                "weight": weights[i],
                "implied": implied.get(ticker),
                "implied_day": "2026-08-18",
                "last_realized": None,
                "last_realized_day": None,
                "average_premium": None,
                "pairs": 200,
                "iv_rank": None,
                "stale": False,
                "status": "available" if implied.get(ticker) else "unavailable",
                "note": "",
            }
            for i, ticker in enumerate(tickers)
        ],
        "covered_weight": forward_coverage,
        "uncovered": [t for t in tickers if not implied.get(t)],
        "stale": [],
        "iv_tenor_days": 30,
        "realized_horizon_days": 30,
        "source": "unusual_whales",
        "as_of": "2026-08-18",
        "status": forward_status,
        "available": forward_status == "available",
        "note": "",
        "warnings": [],
        "portfolio_implied": None,
        "portfolio_implied_reason": "",
    }
    return payload


def analytics_payload(
    *,
    volatility: float | None = 0.155,
    volatility_status: str = "available",
    tail_ratio: float | None = 1.0,
    cvar_status: str = "available",
    max_drawdown: float | None = -0.3,
    top_5: float | None = 0.7,
) -> dict[str, Any]:
    """A Phase 2 payload carrying only what the score reads."""
    cvar = (
        cvar_for_ratio(volatility, tail_ratio)
        if volatility and tail_ratio is not None
        else None
    )
    return {
        "risk": {
            "volatility": metric(volatility, volatility_status),
            "downside_deviation": metric(0.11),
            "var_95": metric(0.02),
            "cvar_95": metric(cvar, cvar_status),
            "cvar_99": metric(0.05),
        },
        "drawdown": {"max_drawdown": metric(max_drawdown)},
        "concentration": {
            "top_5": metric(top_5),
            "hhi": metric(0.18),
            "effective_holdings": metric(5.5),
        },
        "returns": {
            "annualized_return": metric(0.09),
            "cumulative_return": metric(1.4),
        },
    }


def downside_of(annual_volatility: float) -> float:
    """The six-month 95% decline a volatility implies, for readable assertions."""
    return annual_volatility * HORIZON_FACTOR

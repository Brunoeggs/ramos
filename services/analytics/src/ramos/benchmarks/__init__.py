"""Benchmark definitions and the registry that gives them stable identity.

Pure and I/O-free. Persistence lives in `db.benchmarks`; the comparison engine in
`ramos.comparison` consumes these definitions and runs them through the same
canonical return-series machinery a portfolio uses.
"""

from ramos.benchmarks.types import (
    SYSTEM_BENCHMARKS,
    SYSTEM_TICKERS,
    WEIGHT_TOLERANCE,
    BenchmarkAvailability,
    BenchmarkComponent,
    BenchmarkDefinition,
    BenchmarkKind,
    system_benchmark,
)

__all__ = [
    "SYSTEM_BENCHMARKS",
    "SYSTEM_TICKERS",
    "WEIGHT_TOLERANCE",
    "BenchmarkAvailability",
    "BenchmarkComponent",
    "BenchmarkDefinition",
    "BenchmarkKind",
    "system_benchmark",
]

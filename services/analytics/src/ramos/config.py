"""Configuration and analytic conventions.

Conventions live here rather than being scattered through the engine because every
one of them changes results. They are stamped onto stored analytics so a number can
always be traced to the assumptions that produced it (see ENGINE_VERSION).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# Bump when a change alters computed output. Stored with every result; a mismatch
# invalidates cached analytics rather than silently serving stale numbers.
ENGINE_VERSION = "0.1.0"

#: Repository root. Single source of truth — deriving it per-module with parents[n] is
#: how paths silently break when a file moves to a different depth.
REPO_ROOT = Path(__file__).resolve().parents[4]
DOCS_DIR = REPO_ROOT / "docs"

_REPO_ROOT = REPO_ROOT  # retained for existing internal references


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader. Avoids a dependency for one small job.

    Existing environment variables always win, so real env config beats the file.
    """
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(_REPO_ROOT / ".env")


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Conventions:
    """Analytic conventions. Recorded on every result."""

    trading_days_per_year: int = int(os.environ.get("RAMOS_TRADING_DAYS_PER_YEAR", "252"))
    # 'total_return' | 'price_return'
    return_basis: str = os.environ.get("RAMOS_RETURN_BASIS", "total_return")
    risk_free_tenor: str = os.environ.get("RAMOS_RISK_FREE_TENOR", "3month")
    # Monthly rate observations are held constant across each month's trading days.
    risk_free_interpolation: str = "step"

    def fingerprint(self) -> dict[str, object]:
        return {
            "engine_version": ENGINE_VERSION,
            "trading_days_per_year": self.trading_days_per_year,
            "return_basis": self.return_basis,
            "risk_free_tenor": self.risk_free_tenor,
            "risk_free_interpolation": self.risk_free_interpolation,
        }


@dataclass(frozen=True)
class Settings:
    uw_api_key: str = os.environ.get("UW_API_KEY", "")
    uw_base_url: str = os.environ.get("UW_BASE_URL", "https://api.unusualwhales.com")
    data_dir: Path = Path(os.environ.get("RAMOS_DATA_DIR", str(_REPO_ROOT / "data")))
    database_url: str = os.environ.get("DATABASE_URL", "")
    use_os_truststore: bool = _flag("RAMOS_USE_OS_TRUSTSTORE", True)
    conventions: Conventions = field(default_factory=Conventions)

    def require_api_key(self) -> str:
        if not self.uw_api_key:
            raise RuntimeError(
                "UW_API_KEY is not set. Copy .env.example to .env and add your key."
            )
        return self.uw_api_key


settings = Settings()


def install_tls_trust() -> None:
    """Use the OS certificate store for HTTPS.

    Required on hosts behind a TLS-inspecting proxy, where the trust anchor is in the
    Windows/macOS store but not in certifi's bundle. Without this, every request fails
    with CERTIFICATE_VERIFY_FAILED. Never disable verification instead.
    """
    if not settings.use_os_truststore:
        return
    try:
        import truststore

        truststore.inject_into_ssl()
    except Exception:  # pragma: no cover - best effort, falls back to certifi
        pass

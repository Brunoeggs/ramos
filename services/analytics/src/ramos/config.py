"""Configuration and analytic conventions.

Conventions live here rather than being scattered through the engine because every
one of them changes results. They are stamped onto stored analytics so a number can
always be traced to the assumptions that produced it (see ENGINE_VERSION).
"""

from __future__ import annotations

import os
import secrets as _secrets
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


def _resolve_data_dir(raw: str) -> Path:
    """Where the data directory really is, independent of the working directory.

    See `Settings.data_dir` for why this exists. An empty value or a relative one
    resolves against the repository root; an absolute one is taken as given.
    """
    value = (raw or "").strip()
    if not value:
        return REPO_ROOT / "data"
    path = Path(value)
    return path if path.is_absolute() else (REPO_ROOT / path).resolve()


def _csv(name: str) -> tuple[str, ...]:
    """A comma-separated environment list, whitespace-trimmed and de-blanked."""
    raw = os.environ.get(name, "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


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


#: Deployment environments. `development` is the only one that relaxes anything,
#: and it must be asked for by name — the default is the strict one. A flag whose
#: safe setting depends on somebody remembering to set it is not a safe setting
#: (§74).
ENVIRONMENTS = ("development", "production")


@dataclass(frozen=True)
class Security:
    """Authentication, session and cookie policy.

    Every value here is read from the environment because every one of them
    differs between a laptop and a deployment, and because the alternative is a
    constant in source that somebody eventually ships.
    """

    #: Signs CSRF tokens. Generated per process when unset, which is correct for
    #: development (a restart invalidates open forms, and nothing else) and wrong
    #: for a deployment behind more than one worker, where the two processes would
    #: reject each other's tokens. `require_session_secret` is what makes that a
    #: startup failure rather than an intermittent one.
    session_secret: str = os.environ.get("RAMOS_SESSION_SECRET", "")

    #: Encrypts stored TOTP secrets. Base64 of 32 random bytes.
    #:
    #: A SEPARATE KEY FROM `session_secret`, ON PURPOSE. Deriving one from the
    #: other would have cost nothing to write and would have made rotating the
    #: session secret -- an ordinary, responsible act -- silently destroy every
    #: advisor's enrolment, discovered only when they next tried to sign in.
    #: Key separation is what keeps those two operational decisions independent.
    #:
    #: Unlike `session_secret` there is NO per-process fallback, not even in
    #: development: a per-process encryption key would make yesterday's stored
    #: secret undecryptable today, which reads as "MFA is broken" rather than as
    #: "this key is ephemeral". `ramos.platform.secretbox.load_key` refuses an
    #: absent key, and MFA fails closed rather than degrading to plaintext.
    mfa_key: str = os.environ.get("RAMOS_MFA_KEY", "")

    #: How long a password-verified challenge stays open.
    #:
    #: SHORT, because this is the window in which somebody holding only the
    #: password has a live artifact. Five minutes is enough to read a code off a
    #: phone and long enough to survive a fumbled entry.
    mfa_challenge_minutes: int = int(os.environ.get("RAMOS_MFA_CHALLENGE_MINUTES", "5"))

    #: Enrolment gets longer, because it is a different task: open the app, add
    #: an account, scan, then type. Five minutes is genuinely tight for somebody
    #: doing it for the first time, and a challenge that expires mid-scan sends
    #: them back to the password screen for no security gain -- the secret is
    #: not active until a code proves it either way.
    mfa_enrolment_minutes: int = int(os.environ.get("RAMOS_MFA_ENROLMENT_MINUTES", "15"))

    #: The second-factor throttle. MUCH TIGHTER THAN THE PASSWORD'S, because the
    #: secret is six digits: an attacker who already holds the password is making
    #: a one-in-a-million guess per try, and ten tries per fifteen minutes would
    #: be a gift. Five per window per account, and a source ceiling above it so
    #: one attacker cannot lock an office out from a shared address.
    mfa_window_minutes: int = int(os.environ.get("RAMOS_MFA_WINDOW_MINUTES", "15"))
    mfa_max_attempts: int = int(os.environ.get("RAMOS_MFA_MAX_ATTEMPTS", "5"))
    mfa_source_multiplier: int = int(os.environ.get("RAMOS_MFA_SOURCE_MULTIPLIER", "20"))

    environment: str = os.environ.get("RAMOS_ENV", "production").strip().lower()

    #: Absolute lifetime, and idle timeout. Both, because either alone leaves a
    #: hole: an idle timeout alone lets a session live forever if it is used, and
    #: an absolute lifetime alone leaves an abandoned browser signed in for its
    #: whole duration.
    session_lifetime_hours: int = int(os.environ.get("RAMOS_SESSION_HOURS", "12"))
    session_idle_minutes: int = int(os.environ.get("RAMOS_SESSION_IDLE_MINUTES", "60"))

    cookie_name: str = os.environ.get("RAMOS_COOKIE_NAME", "ramos_session")
    #: SameSite=Lax rather than Strict: the application is navigated to by links
    #: and Strict would drop the session on arrival from any external page,
    #: including the operator's own bookmark manager. Lax still withholds the
    #: cookie from cross-site POSTs, which is the case that matters here, and the
    #: CSRF token covers the rest.
    cookie_samesite: str = os.environ.get("RAMOS_COOKIE_SAMESITE", "lax")

    #: Login backoff. Not a lockout: an attacker who can lock out an account by
    #: guessing at it has a denial of service rather than a wall (§12).
    login_window_minutes: int = int(os.environ.get("RAMOS_LOGIN_WINDOW_MINUTES", "15"))
    login_max_attempts: int = int(os.environ.get("RAMOS_LOGIN_MAX_ATTEMPTS", "10"))
    #: How much more a single source may fail than a single account, before it is
    #: throttled. Higher because many people legitimately share one address, and a
    #: source ceiling as tight as the account one locks out an office when one
    #: person mistypes.
    login_source_multiplier: int = int(
        os.environ.get("RAMOS_LOGIN_SOURCE_MULTIPLIER", "20")
    )

    #: Public API rate limits, per key per minute. Analytics is separated from
    #: plain reads because one costs a second of CPU and the other costs a
    #: millisecond, and one number for both is either too loose or useless (§38).
    api_rate_per_minute: int = int(os.environ.get("RAMOS_API_RATE_PER_MINUTE", "120"))
    api_heavy_per_minute: int = int(os.environ.get("RAMOS_API_HEAVY_PER_MINUTE", "12"))

    #: The interactive OpenAPI explorer. Off unless asked for: it is a complete
    #: map of the API and there is no reason for a deployment to publish one.
    expose_docs: bool = _flag("RAMOS_EXPOSE_DOCS", False)

    #: Whether `X-Forwarded-For` may be believed. Off by default, and it must stay
    #: off unless a proxy in front of this process actually sets it: a caller who
    #: can choose their own apparent address can step around the login throttle
    #: by changing it on every attempt.
    trust_forwarded_for: bool = _flag("RAMOS_TRUST_FORWARDED_FOR", False)

    #: How many trusted proxies sit in front of this process. Read together with
    #: `trust_forwarded_for`, and the reason the pair exists rather than the flag
    #: alone: `X-Forwarded-For` is *appended* to, so its leftmost entry is whatever
    #: the original caller sent — attacker-chosen. Each proxy appends the address
    #: it received the request from, so with one trusted hop the **rightmost**
    #: entry is the real client and every entry left of it is unverifiable. Taking
    #: the leftmost is the classic spoofable reading of this header.
    trusted_proxy_hops: int = int(os.environ.get("RAMOS_TRUSTED_PROXY_HOPS", "1"))

    #: A single-valued header the edge *overwrites* rather than appends to —
    #: `cf-connecting-ip` behind Cloudflare. Preferred over `X-Forwarded-For`
    #: where one exists, because a header that is always replaced cannot carry a
    #: caller-supplied prefix at all. Empty means "not behind such a proxy".
    client_ip_header: str = os.environ.get("RAMOS_CLIENT_IP_HEADER", "").strip().lower()

    #: Host names this deployment answers to. A request whose `Host` is not one of
    #: these is refused before routing. Empty disables the check, which is right
    #: for a laptop and wrong for anything reachable from the Internet: without it
    #: the application will happily answer to any name pointed at it, which is how
    #: a password-reset link or an absolute redirect ends up carrying somebody
    #: else's domain (§62). `*` disables it explicitly, for an operator who has
    #: decided that on purpose.
    allowed_hosts: tuple[str, ...] = _csv("RAMOS_ALLOWED_HOSTS")

    #: Origins accepted on the pre-session `POST /login`, which cannot carry a
    #: CSRF token because there is no session to bind one to. Defaults to the
    #: allowed hosts, so a correct deployment needs no second list.
    allowed_origins: tuple[str, ...] = _csv("RAMOS_ALLOWED_ORIGINS")

    #: HSTS, as three separate decisions because they carry very different
    #: commitments. `max_age` alone is reversible by lowering it; `includeSubDomains`
    #: silently commits every current and future subdomain; `preload` is close to
    #: irreversible, taking months to undo through a browser vendor. So the default
    #: is a short max-age with neither extension, and each is turned on by name once
    #: the domain architecture is settled (§23).
    hsts_max_age: int = int(os.environ.get("RAMOS_HSTS_MAX_AGE", "86400"))
    hsts_include_subdomains: bool = _flag("RAMOS_HSTS_INCLUDE_SUBDOMAINS", False)
    hsts_preload: bool = _flag("RAMOS_HSTS_PRELOAD", False)

    #: Largest request body this process will read, in bytes. The host is one
    #: computer with no worker queue, so an unbounded body is an unbounded
    #: allocation. 2 MiB clears every form this application actually posts — the
    #: largest is a portfolio builder submission — by three orders of magnitude.
    max_request_bytes: int = int(os.environ.get("RAMOS_MAX_REQUEST_BYTES", str(2 * 1024 * 1024)))

    @property
    def is_development(self) -> bool:
        return self.environment == "development"

    @property
    def origins(self) -> tuple[str, ...]:
        """Origins permitted to post to the pre-session login route.

        Derived from `allowed_hosts` when no explicit list is given, so the
        ordinary deployment configures one thing rather than two and cannot have
        them disagree.
        """
        if self.allowed_origins:
            return self.allowed_origins
        return tuple(
            f"https://{host}" for host in self.allowed_hosts if host and host != "*"
        )

    def hsts_header(self) -> str:
        """The `Strict-Transport-Security` value, or "" when it is switched off."""
        if self.hsts_max_age <= 0:
            return ""
        value = f"max-age={self.hsts_max_age}"
        if self.hsts_include_subdomains:
            value += "; includeSubDomains"
        if self.hsts_preload:
            value += "; preload"
        return value

    @property
    def cookie_secure(self) -> bool:
        """`Secure` everywhere except an explicitly-declared development host.

        Not "off when the request looks like HTTP" — that reasoning hands the
        decision to whoever controls the request (§74).
        """
        return not self.is_development

    def require_session_secret(self) -> str:
        if self.session_secret:
            return self.session_secret
        if self.is_development:
            return _EPHEMERAL_SECRET
        raise RuntimeError(
            "RAMOS_SESSION_SECRET is not set. Generate one with "
            "`python -m ramos.jobs.bootstrap --secret` and put it in the "
            "environment. Refusing to run with a per-process key outside "
            "development, because two workers would then reject each other's "
            "CSRF tokens intermittently rather than plainly."
        )

    def validate(self) -> list[str]:
        """Every configuration problem this deployment has, as sentences.

        Returns rather than raises so the caller decides what to do: `check_startup`
        refuses to boot on these, and a settings screen could show them without the
        process having to be down to report them.

        The rule for what belongs here: a setting whose wrong value is *silent*. A
        bad `DATABASE_URL` announces itself on the first request. A `SameSite=None`
        cookie without `Secure`, or an `allowed_hosts` list nobody filled in, works
        perfectly and is simply not secure.
        """
        problems: list[str] = []

        samesite = self.cookie_samesite.strip().lower()
        if samesite not in _SAMESITE_VALUES:
            problems.append(
                f"RAMOS_COOKIE_SAMESITE is {self.cookie_samesite!r}; it must be one "
                f"of {', '.join(sorted(_SAMESITE_VALUES))}. A value a browser does "
                "not recognise is treated as though the attribute were absent."
            )
        elif samesite == "none" and not self.cookie_secure:
            problems.append(
                "RAMOS_COOKIE_SAMESITE=none requires a Secure cookie, and Secure is "
                "off in development. Browsers reject SameSite=None without Secure, "
                "so the session cookie would be dropped altogether."
            )

        # Checked in every environment, not only production. An unreplaced
        # placeholder passes every other check here — it is a non-empty list, so
        # the setting looks configured — and produces a process that refuses
        # *every* request with 421, because no real caller sends
        # `Host: RAMOS_PUBLIC_HOSTNAME`. A total outage that reads like a tunnel
        # fault rather than a forgotten substitution. It is no more valid on a
        # laptop than in production, so it is refused on both.
        unresolved = [h for h in self.allowed_hosts if _PLACEHOLDER in h.upper()]
        if unresolved:
            problems.append(
                f"RAMOS_ALLOWED_HOSTS still contains a placeholder: {unresolved}. "
                "Run `scripts/set-hostname.ps1 -Hostname <the real name>`, or pass "
                "-Hostname to the deployment script."
            )

        if self.trust_forwarded_for and self.trusted_proxy_hops < 1:
            problems.append(
                "RAMOS_TRUST_FORWARDED_FOR is on but RAMOS_TRUSTED_PROXY_HOPS is "
                f"{self.trusted_proxy_hops}. With no trusted hop there is no entry "
                "in X-Forwarded-For this process may believe, and the login throttle "
                "would key on an address the caller chooses."
            )

        if self.hsts_preload and not self.hsts_include_subdomains:
            problems.append(
                "RAMOS_HSTS_PRELOAD is on without RAMOS_HSTS_INCLUDE_SUBDOMAINS. The "
                "preload list will not accept the header in that form, so the "
                "commitment is made without the benefit."
            )

        if not self.is_development:
            if not self.session_secret:
                problems.append(
                    "RAMOS_SESSION_SECRET is not set. Generate one with "
                    "`python -m ramos.jobs.bootstrap --secret`."
                )
            if not self.allowed_hosts:
                problems.append(
                    "RAMOS_ALLOWED_HOSTS is empty, so this process answers to any "
                    "Host header. Set it to the name this deployment is reached by, "
                    "or to `*` if that is genuinely what is wanted."
                )
            if self.max_request_bytes <= 0:
                problems.append(
                    "RAMOS_MAX_REQUEST_BYTES is not positive, so request bodies are "
                    "unbounded on a host that is one computer."
                )
            # MFA IS MANDATORY, so a deployment without this key cannot complete
            # a single sign-in -- every account is enrolment-required and
            # enrolment writes an encrypted secret. Checked at startup with the
            # other invisible misconfigurations rather than discovered by the
            # first advisor who tries to log in, which is what "the application
            # started fine" would otherwise mean.
            if not self.mfa_key:
                problems.append(
                    "RAMOS_MFA_KEY is not set, and multi-factor authentication is "
                    "mandatory. It encrypts stored TOTP secrets and has no "
                    "fallback. Generate one with "
                    "`python -m ramos.jobs.bootstrap --mfa-key` and put it in "
                    "SSM at ${RAMOS_SSM_PREFIX}/RAMOS_MFA_KEY."
                )
            else:
                # Checked for SHAPE here, not merely for presence: a truncated or
                # mistyped value is a key that loads fine at boot and fails on
                # every enrolment, which is the failure this whole function
                # exists to move forward in time.
                from ramos.platform.secretbox import SecretBoxError, load_key

                try:
                    load_key(self.mfa_key)
                except SecretBoxError as exc:
                    problems.append(f"RAMOS_MFA_KEY is unusable: {exc}")

        return problems

    def check_startup(self) -> None:
        """Refuse to serve a deployment misconfigured in a way nothing would show.

        Called from the ASGI lifespan, so the failure is at `uvicorn` startup with
        the reasons printed — not on the first render, where it arrives as a 500 on
        one page and the operator has to go looking. A liveness probe would
        otherwise report a green process every one of whose real screens was
        failing.
        """
        problems = self.validate()
        if not problems:
            return
        listed = "\n".join(f"  - {p}" for p in problems)
        raise RuntimeError(
            "Refusing to start: this deployment's security configuration is "
            f"incomplete.\n{listed}\n"
            "Set RAMOS_ENV=development to run without these on a laptop."
        )


#: The token every staged config carries until a real hostname is chosen.
#: Matched case-insensitively so a lowercased copy is caught too.
_PLACEHOLDER = "RAMOS_PUBLIC_HOSTNAME"

#: The three values a browser understands. Anything else is silently ignored by
#: the browser, which is why an unrecognised one is a startup failure here.
_SAMESITE_VALUES = frozenset({"strict", "lax", "none"})


#: Used only when the environment is development and no secret was supplied.
_EPHEMERAL_SECRET = _secrets.token_urlsafe(32)


@dataclass(frozen=True)
class Settings:
    uw_api_key: str = os.environ.get("UW_API_KEY", "")
    uw_base_url: str = os.environ.get("UW_BASE_URL", "https://api.unusualwhales.com")
    #: Where fetched market data and the Bloomberg master workbook live.
    #:
    #: Anchored to the repository, not to the working directory, and that is a
    #: correction rather than a preference. `.env` and `.env.example` both ship
    #: `RAMOS_DATA_DIR=./data`, and a relative path resolves against whatever
    #: directory the process happens to have been started in. `scripts/start.ps1`
    #: pushes into `services/analytics` before launching; a Windows service
    #: starts wherever the service manager puts it. So the same setting pointed
    #: at two different folders depending on how the application was started.
    #:
    #: This is not hypothetical: both folders exist on the development machine,
    #: each holding a `master_bloomberg_enrichment.<tenant>.xlsx` for the same
    #: workspace, four days and fifteen kilobytes apart. That is the shape of
    #: "I refreshed the master, saved it, and Ramos exported the old numbers" —
    #: the operator edits one file and the application reads the other, with
    #: nothing anywhere saying so.
    #:
    #: An absolute `RAMOS_DATA_DIR` is honoured unchanged; only a relative one is
    #: resolved, and it is resolved to the one place that does not depend on how
    #: the process was launched.
    data_dir: Path = _resolve_data_dir(os.environ.get("RAMOS_DATA_DIR", ""))
    database_url: str = os.environ.get("DATABASE_URL", "")
    use_os_truststore: bool = _flag("RAMOS_USE_OS_TRUSTSTORE", True)
    conventions: Conventions = field(default_factory=Conventions)
    security: Security = field(default_factory=Security)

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

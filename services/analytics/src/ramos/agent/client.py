"""The agent's HTTP client: two credentials, bounded backoff, honest errors.

Three calls, matching `ramos.api.agent`. Everything here is about surviving a
network that is sometimes not there, and about telling the two authentication
failures apart -- because they need different people to fix them.
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from typing import Any

import httpx

from ramos.agent.credentials import Credentials
from ramos.config import install_tls_trust

log = logging.getLogger(__name__)

#: Backoff. Bounded, and with jitter so a workstation coming back from a network
#: outage does not retry in lockstep with anything else.
BASE_DELAY = 2.0
MAX_DELAY = 300.0
MAX_ATTEMPTS = 6

#: A submission is a few hundred kilobytes of JSON and the server writes a
#: snapshot; a universe fetch is a small read. Separate, because a timeout tuned
#: for the fast call would abandon the slow one part way through a write.
READ_TIMEOUT = 30.0
SUBMIT_TIMEOUT = 120.0


class AgentError(RuntimeError):
    """Base for everything the agent can fail with."""


class OuterAuthError(AgentError):
    """Cloudflare Access refused the service token.

    Its own type because the fix is somebody else's: a service token is issued,
    rotated and revoked in the Cloudflare dashboard, and Ramos knows nothing
    about it. Reporting this as a Ramos authentication failure sends the
    operator to the wrong screen.
    """


class RamosAuthError(AgentError):
    """Ramos refused the API key, or the key lacks `enrichment:sync`."""


class Refused(AgentError):
    """The server understood the submission and declined it.

    Not a transport failure and **never retried**. A refusal is a statement
    about the workbook -- a stale generation, a hash that does not match -- and
    retrying it identically produces the same answer while looking like a
    network problem in the log.
    """

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class Unavailable(AgentError):
    """The server or the network is temporarily not there. Retryable."""


@dataclass(frozen=True)
class Head:
    generation: int | None
    spec_version: str | None
    universe_hash: str | None
    poll_seconds: int = 300


class Client:
    def __init__(self, base_url: str, credentials: Credentials, *, timeout: float | None = None) -> None:
        # THE OS CERTIFICATE STORE, and this was missing.
        #
        # `install_tls_trust` was called by exactly one client -- the Unusual
        # Whales vendor client -- so the agent verified against certifi's bundle
        # alone. On a machine behind a TLS-inspecting proxy the trust anchor is
        # in the Windows store and not in that bundle, and every request fails
        # with CERTIFICATE_VERIFY_FAILED before it reaches Cloudflare.
        #
        # That is not a hypothetical here. The development machine terminates
        # TLS with Norton, and a Bloomberg workstation inside a firm's network
        # is the *most* likely place to find corporate interception. The failure
        # would have looked like an agent that could not reach Ramos at all,
        # with a certificate error in a scheduled task's log, on a host where
        # a browser opens the same URL without complaint.
        #
        # Found by running `scripts/agent-startup-probe.py`, not by reading.
        install_tls_trust()
        self.base_url = base_url.rstrip("/")
        self.credentials = credentials
        self._timeout = timeout

    # ------------------------------------------------------------------ calls

    def head(self) -> Head:
        """The cheap poll. One row, a few bytes."""
        data = self._get("/api/agent/universe/head", timeout=READ_TIMEOUT)
        return Head(
            generation=data.get("generation"),
            spec_version=data.get("spec_version"),
            universe_hash=data.get("universe_hash"),
            poll_seconds=int(data.get("poll_seconds") or 300),
        )

    def universe(self) -> dict[str, Any]:
        """Everything needed to build the workbook locally."""
        return self._get("/api/agent/universe", timeout=READ_TIMEOUT)

    def submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send the resolved values.

        **Safe to retry.** The server deduplicates on the payload fingerprint,
        so a call that timed out after the server committed returns the existing
        snapshot on the next attempt rather than creating a second. That is what
        makes a bounded retry here correct rather than dangerous.
        """
        return self._post("/api/agent/enrichment", payload, timeout=SUBMIT_TIMEOUT)

    # ------------------------------------------------------------- transport

    def _get(self, path: str, *, timeout: float) -> dict[str, Any]:
        return self._call("GET", path, None, timeout)

    def _post(self, path: str, body: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        return self._call("POST", path, body, timeout)

    def _call(
        self, method: str, path: str, body: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = self.credentials.headers()
        last: Exception | None = None

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                with httpx.Client(timeout=self._timeout or timeout) as http:
                    response = http.request(method, url, headers=headers, json=body)
            except httpx.RequestError as exc:
                # No response at all: DNS, TLS, connect, read timeout. The one
                # class that is genuinely worth retrying.
                last = Unavailable(f"{type(exc).__name__}: {exc}")
                if attempt < MAX_ATTEMPTS:
                    self._sleep(attempt)
                continue

            outcome = self._interpret(response)
            if isinstance(outcome, dict):
                return outcome
            if not isinstance(outcome, Unavailable):
                raise outcome
            last = outcome
            # Only when another attempt will follow. Sleeping after the final
            # one adds up to five minutes to a failure the caller already
            # cannot avoid.
            if attempt < MAX_ATTEMPTS:
                self._sleep(attempt)

        raise last or Unavailable("no attempt was made")

    def _interpret(self, response: httpx.Response) -> dict[str, Any] | Exception:
        """Turn a response into a result or the right kind of failure.

        The distinction that matters most is 403-from-Cloudflare against
        403-from-Ramos. Both are "forbidden" and they need different people.
        Cloudflare's own refusals carry `cf-ray` and an HTML body; Ramos answers
        JSON with an `error` field. Checking for the JSON shape is the reliable
        half -- a `cf-ray` header is present on *every* response through
        Cloudflare, including successful ones, so its presence proves nothing.
        """
        status = response.status_code

        if status in (502, 503, 504, 429):
            return Unavailable(f"HTTP {status} from {response.url}")

        body: dict[str, Any] | None
        try:
            parsed = response.json()
            body = parsed if isinstance(parsed, dict) else None
        except ValueError:
            body = None

        if status in (401, 403):
            if body is not None and "error" in body:
                return RamosAuthError(
                    body.get("message")
                    or "Ramos refused the API key. Check that it exists, is not "
                    "revoked, and carries the `enrichment:sync` scope."
                )
            return OuterAuthError(
                "Cloudflare Access refused the service token "
                f"(HTTP {status}, no Ramos error body). Check that the token "
                "exists, has not expired, and that the Access policy for "
                "/api/agent/* includes it."
            )

        if status == 409:
            # A 409 is definitionally "understood, and not acceptable as-is",
            # so it is a refusal whatever the body looks like. Requiring JSON
            # here sent a 409 from an intermediary proxy down the generic path,
            # where it was retried on every poll forever and read in the log as
            # a transient network fault.
            if body is not None:
                return Refused(
                    body.get("message") or "The submission was refused.",
                    reason=body.get("reason") or body.get("error"),
                )
            return Refused(
                "The submission was refused, and the response carried no Ramos "
                f"error body: {response.text[:200]!r}",
                reason="unparseable_409",
            )

        if status >= 400:
            detail = (body or {}).get("message") or response.text[:200]
            if status >= 500:
                return Unavailable(f"HTTP {status}: {detail}")
            return AgentError(f"HTTP {status}: {detail}")

        if body is None:
            # A 200 that is not JSON is almost always Cloudflare's own
            # interstitial -- the login page an interactive user would see.
            # Reported as an outer-auth failure because that is what it is.
            return OuterAuthError(
                "The server answered with a non-JSON body. This is usually the "
                "Cloudflare Access login page, which means the service token "
                "was not accepted for this path."
            )
        return body

    def _sleep(self, attempt: int) -> None:
        """Exponential, capped, jittered.

        Jitter is not decoration: without it every agent and every retry inside
        one agent lines up on the same schedule, and a service coming back from
        an outage is met by a synchronised wall of requests.
        """
        delay = min(BASE_DELAY * (2 ** (attempt - 1)), MAX_DELAY)
        delay *= 0.5 + random.random()  # noqa: S311 - backoff jitter, not crypto
        log.info("agent: retrying in %.1fs (attempt %d)", delay, attempt)
        time.sleep(delay)

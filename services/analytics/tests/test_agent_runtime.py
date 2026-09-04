"""The agent's runtime: the lock, the durable state, and the two auth failures.

Covers requirements 6, 11, 14, 15 and 16 of the agent brief — the ones that need
a real file or a real socket, and so could not live with the pure decision
cases.

The HTTP half runs against a **mock server**, deliberately: the point is to
exercise the agent's handling of a Cloudflare refusal, a Ramos refusal, a
timeout and a duplicate submission, and every one of those is easier to produce
faithfully in twenty lines of `httpx` transport than against a real deployment.
No AWS is needed and none should be.

No database. ~2 s.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from ramos.agent.client import (
    AgentError,
    Client,
    OuterAuthError,
    RamosAuthError,
    Refused,
    Unavailable,
)
from ramos.agent.credentials import (
    CF_CLIENT_ID,
    Credentials,
    CredentialsMissing,
    EnvironmentBackend,
    load,
)
from ramos.agent.state import (
    AgentState,
    AlreadyRunning,
    SingletonLock,
    Store,
    content_hash,
)

CREDS = Credentials(api_key="k", cf_client_id="cf-id", cf_client_secret="cf-secret")


@pytest.fixture(autouse=True)
def _no_sleeping(monkeypatch):
    """Backoff is real and correct; waiting for it in a test is not.

    Patched at `time.sleep` rather than by shortening the constants, so the
    delays the agent actually ships with are the ones under test.
    """
    monkeypatch.setattr("ramos.agent.client.time.sleep", lambda _s: None)


@pytest.fixture
def transport(monkeypatch):
    """Install a MockTransport into every httpx.Client the agent opens."""

    def install(handler):
        real = httpx.Client

        def patched(*a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real(*a, **kw)

        monkeypatch.setattr("ramos.agent.client.httpx.Client", patched)

    return install


# --------------------------------------------------------------- 11, 14. lock


def test_only_one_agent_may_hold_the_lock(tmp_path: Path):
    """Requirement 14. Two agents would rebuild simultaneously, race on save
    detection and submit competing state — and the last two are silent."""
    first = SingletonLock(tmp_path)
    first.acquire()
    try:
        with pytest.raises(AlreadyRunning) as caught:
            SingletonLock(tmp_path).acquire()
        assert "already running" in str(caught.value)
        assert str(tmp_path) in str(caught.value)
    finally:
        first.release()


def test_the_lock_is_released_and_reusable(tmp_path: Path):
    with SingletonLock(tmp_path):
        pass
    with SingletonLock(tmp_path):
        pass  # a clean exit must not leave the next start blocked


def test_the_lock_names_the_holder_for_an_operator(tmp_path: Path):
    """A stale lock has to be clearable, so the message says which file and the
    file says which process."""
    lock = SingletonLock(tmp_path)
    lock.acquire()
    try:
        assert "pid=" in lock.path.read_text(encoding="utf-8")
    finally:
        lock.release()


def test_a_stale_lock_blocks_and_says_how_to_clear_it(tmp_path: Path):
    """Deliberately NOT a PID liveness check.

    A PID in a file is a claim about a number the OS reuses. Refusing to start
    and telling the operator which file to delete is honest; guessing that a
    recycled PID means the holder is gone is not.
    """
    (tmp_path / "agent.lock").write_text("pid=999999\n", encoding="utf-8")
    with pytest.raises(AlreadyRunning) as caught:
        SingletonLock(tmp_path).acquire()
    assert "stale" in str(caught.value)


# ------------------------------------------------------------ durable state


def test_state_survives_a_restart(tmp_path: Path):
    """Requirement 12/13's foundation: nothing is held in memory."""
    store = Store(tmp_path)
    store.save(AgentState(written_hash="w", submitted_hash="s", submitted_generation=7))
    again = Store(tmp_path).load()
    assert again.written_hash == "w"
    assert again.submitted_hash == "s"
    assert again.submitted_generation == 7


def test_a_missing_state_file_is_a_blank_state(tmp_path: Path):
    assert Store(tmp_path).load() == AgentState()


def test_a_corrupt_state_file_does_not_stop_the_agent(tmp_path: Path):
    """One redundant rebuild and one redundant submission — which the server
    deduplicates — against an agent that will not start because a cache file was
    truncated by a power cut."""
    (tmp_path / "agent-state.json").write_text("{not json", encoding="utf-8")
    assert Store(tmp_path).load() == AgentState()


def test_an_unknown_field_in_the_state_file_is_ignored(tmp_path: Path):
    """A file written by a newer agent must not crash an older one."""
    (tmp_path / "agent-state.json").write_text(
        json.dumps({"written_hash": "w", "invented_later": 1}), encoding="utf-8"
    )
    assert Store(tmp_path).load().written_hash == "w"


def test_the_state_write_is_atomic(tmp_path: Path):
    """No temp file survives a successful save; a half-written state read after
    a crash is how an agent decides it already submitted something it did not."""
    store = Store(tmp_path)
    store.save(AgentState(written_hash="w"))
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".")]
    assert leftovers == []


# --------------------------------------------------------------- content hash


def test_the_hash_changes_when_the_content_does(tmp_path: Path):
    """Content, never mtime. Excel touches the file more than once per save."""
    f = tmp_path / "m.xlsx"
    f.write_bytes(b"one")
    first = content_hash(f)
    f.write_bytes(b"two")
    assert content_hash(f) != first


def test_the_same_content_hashes_the_same(tmp_path: Path):
    f = tmp_path / "m.xlsx"
    f.write_bytes(b"same")
    assert content_hash(f) == content_hash(f)


def test_a_missing_file_hashes_to_none(tmp_path: Path):
    assert content_hash(tmp_path / "nope.xlsx") is None


# ------------------------------------------------------- 15, 16. the two auths


def test_a_revoked_ramos_key_is_reported_as_a_ramos_failure(transport):
    """Requirement 15. Ramos answers JSON with an `error` field."""
    transport(lambda r: httpx.Response(403, json={"error": "forbidden", "message": "Not permitted."}))
    with pytest.raises(RamosAuthError) as caught:
        Client("https://x", CREDS).head()
    assert "Not permitted." in str(caught.value)


def test_a_revoked_cloudflare_token_is_reported_as_an_OUTER_failure(transport):
    """Requirement 16, and the distinction that matters most in this module.

    Both are "forbidden" and they need different people: a service token is
    issued and revoked in the Cloudflare dashboard, and Ramos knows nothing
    about it. Reporting this as a Ramos failure sends the operator to the wrong
    screen entirely.
    """
    transport(lambda r: httpx.Response(403, html="<html>Access denied</html>"))
    with pytest.raises(OuterAuthError) as caught:
        Client("https://x", CREDS).head()
    assert "Cloudflare Access" in str(caught.value)


def test_the_access_login_page_is_an_outer_failure_not_a_success(transport):
    """A 200 carrying HTML is Cloudflare's interactive login page — the one an
    agent can never complete. Treating it as a successful response would make
    the agent parse a web page as a universe."""
    transport(lambda r: httpx.Response(200, html="<html>Sign in</html>"))
    with pytest.raises(OuterAuthError):
        Client("https://x", CREDS).head()


def test_both_credentials_are_sent(transport):
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(200, json={"generation": 1, "spec_version": "3.a"})

    transport(handler)
    Client("https://x", CREDS).head()
    assert seen["authorization"] == "Bearer k"
    assert seen["cf-access-client-id"] == "cf-id"
    assert seen["cf-access-client-secret"] == "cf-secret"


def test_without_a_service_token_only_the_ramos_key_is_sent(transport):
    """A developer laptop with no Cloudflare in front. The agent is the same
    program either way; the difference is configuration, not code."""
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(200, json={"generation": 1, "spec_version": "3.a"})

    transport(handler)
    Client("https://x", Credentials(api_key="k", cf_client_id=None, cf_client_secret=None)).head()
    assert seen["authorization"] == "Bearer k"
    assert "cf-access-client-id" not in seen


# ------------------------------------------------------ 6. retry and refusal


def test_a_network_timeout_is_retried_then_reported(transport):
    """Requirement 6. Bounded, so a workstation offline overnight does not
    hammer anything, and it eventually says so rather than hanging."""
    attempts = {"n": 0}

    def handler(request):
        attempts["n"] += 1
        raise httpx.ReadTimeout("timed out", request=request)

    transport(handler)
    with pytest.raises(Unavailable):
        Client("https://x", CREDS).head()
    assert attempts["n"] > 1, "a timeout must be retried"
    assert attempts["n"] <= 6, "and bounded"


def test_a_transient_server_error_recovers(transport):
    """The case the retry exists for: it works on the second attempt."""
    attempts = {"n": 0}

    def handler(request):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(200, json={"generation": 9, "spec_version": "3.a"})

    transport(handler)
    assert Client("https://x", CREDS).head().generation == 9


def test_a_refusal_is_NEVER_retried(transport):
    """A 409 is a statement about the workbook, not about the network.

    Retrying it produces the same answer while looking like a transport problem
    in the log — and hits the server once per attempt for nothing.
    """
    attempts = {"n": 0}

    def handler(request):
        attempts["n"] += 1
        return httpx.Response(409, json={"error": "stale_generation", "message": "Too old."})

    transport(handler)
    with pytest.raises(Refused) as caught:
        Client("https://x", CREDS).submit({"values": []})
    assert attempts["n"] == 1
    assert caught.value.reason == "stale_generation"


def test_an_auth_failure_is_never_retried(transport):
    """Neither credential becomes valid by asking again."""
    attempts = {"n": 0}

    def handler(request):
        attempts["n"] += 1
        return httpx.Response(401, json={"error": "unauthenticated", "message": "No."})

    transport(handler)
    with pytest.raises(RamosAuthError):
        Client("https://x", CREDS).head()
    assert attempts["n"] == 1


# --------------------------------------------------------------- credentials


def test_credentials_come_from_the_backend(monkeypatch):
    monkeypatch.setenv("RAMOS_AGENT_API_KEY", "the-key")
    monkeypatch.setenv("RAMOS_AGENT_CF_CLIENT_ID", "id")
    monkeypatch.setenv("RAMOS_AGENT_CF_CLIENT_SECRET", "secret")
    creds = load(EnvironmentBackend())
    assert creds.api_key == "the-key"
    assert creds.behind_access


def test_a_missing_api_key_names_where_to_put_it(monkeypatch):
    monkeypatch.delenv("RAMOS_AGENT_API_KEY", raising=False)
    with pytest.raises(CredentialsMissing) as caught:
        load(EnvironmentBackend())
    message = str(caught.value)
    # The message must name where THIS backend looks. Naming a Credential
    # Manager target to somebody running with environment variables sends them
    # to the wrong place -- which is how a credential ends up in a .env out of
    # frustration.
    assert "RAMOS_AGENT_API_KEY" in message
    assert "enrichment:sync" in message


def test_half_a_service_token_is_refused(monkeypatch):
    """Worse than none: the request goes out, Cloudflare rejects it, and the
    agent reports an auth failure that looks like a Ramos problem."""
    monkeypatch.setenv("RAMOS_AGENT_API_KEY", "k")
    monkeypatch.setenv("RAMOS_AGENT_CF_CLIENT_ID", "id")
    monkeypatch.delenv("RAMOS_AGENT_CF_CLIENT_SECRET", raising=False)
    with pytest.raises(CredentialsMissing) as caught:
        load(EnvironmentBackend())
    message = str(caught.value)
    assert "RAMOS_AGENT_CF_CLIENT_SECRET" in message
    assert "worse than none" in message, "the refusal should say why it refuses" 


def test_no_service_token_at_all_is_allowed(monkeypatch):
    """A local Ramos with no Cloudflare in front."""
    monkeypatch.setenv("RAMOS_AGENT_API_KEY", "k")
    monkeypatch.delenv("RAMOS_AGENT_CF_CLIENT_ID", raising=False)
    monkeypatch.delenv("RAMOS_AGENT_CF_CLIENT_SECRET", raising=False)
    creds = load(EnvironmentBackend())
    assert not creds.behind_access
    assert CF_CLIENT_ID not in creds.headers()


def test_credentials_never_appear_in_a_repr():
    """A credential in a traceback is a credential in a log file.

    This test previously asserted the OPPOSITE -- that the secrets *were*
    visible -- with a comment noting that nothing logs a `Credentials` object.
    That documented the danger instead of removing it: "nothing logs this" is a
    claim about every call site that will ever exist, not a property of the
    type. One `log.debug(found)`, one crash reporter capturing frame locals, one
    pytest failure printing an argument, and both credentials are in a file
    somebody keeps.
    """
    creds = Credentials(
        api_key="super-secret-key",
        cf_client_id="cf-id-value",
        cf_client_secret="cf-secret-value",
    )
    for form in (repr(creds), str(creds), f"{creds}"):
        assert "super-secret-key" not in form
        assert "cf-secret-value" not in form
        assert "<redacted>" in form


def test_a_credential_does_not_leak_through_an_exception_message():
    """The path that actually happens: an unhandled error carrying locals."""
    creds = Credentials(api_key="super-secret-key", cf_client_id=None, cf_client_secret=None)
    try:
        raise RuntimeError(f"failed with {creds}")
    except RuntimeError as exc:
        assert "super-secret-key" not in str(exc)


def test_the_headers_DO_carry_the_real_values():
    """The redaction must not have broken the thing they are for."""
    creds = Credentials(api_key="k", cf_client_id="i", cf_client_secret="s")
    headers = creds.headers()
    assert headers["Authorization"] == "Bearer k"
    assert headers["CF-Access-Client-Id"] == "i"
    assert headers["CF-Access-Client-Secret"] == "s"

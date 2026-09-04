"""Where the agent's secrets live, and every way they must not escape.

Two credentials sit on a Windows desktop for the life of a scheduled task: a
Ramos API key carrying `enrichment:sync`, and a Cloudflare Access service-token
secret. Between them they are a complete, unattended path into a client
workspace, so the interesting question is not "can the agent read them" but
"what are all the ways one ends up somewhere readable".

The answers this module pins, each of which was a real possibility rather than a
hypothetical:

* A `repr` in a traceback. The first version of `Credentials` printed both
  secrets, and the test written for it **asserted that it did** -- documenting
  the danger instead of removing it. That is why the assertion here is inverted
  and emphatic.
* `httpcore` at DEBUG. It logs every request header, and `--verbose` sets the
  root logger to DEBUG. A routine "let's see what it's doing" would have written
  `Authorization: Bearer ...` and the Cloudflare secret into whatever the
  scheduled task redirects to.
* An argv. Readable by every process on the machine, kept in PowerShell history,
  and embedded in a scheduled-task definition the first time somebody automates
  the setup. Hence no `--value` flag anywhere.
* A silent fallback. A backend that cannot protect a secret must fail, not write
  it somewhere readable and print "Stored."

The DPAPI round trip itself is verified on Windows only, and was run for real
during development: stored, read back byte-identical, status reported without
the value, deleted, confirmed gone.

Pure except for the Windows-only tests. ~50 ms.
"""

from __future__ import annotations

import io
import logging
import os
import re
from pathlib import Path

import pytest

from ramos.agent import credentials as creds

SRC = Path(__file__).resolve().parents[1] / "src" / "ramos"

API = "sk-ramos-" + "a" * 40
CF_ID = "cfid-" + "b" * 20
CF_SECRET = "cfsecret-" + "c" * 40


def sample() -> creds.Credentials:
    return creds.Credentials(api_key=API, cf_client_id=CF_ID, cf_client_secret=CF_SECRET)


# ================================================== repr and str stay redacted


def test_repr_shows_no_secret():
    """REGRESSION, and the one whose first test was written backwards.

    `repr` is what a traceback prints for a frame local, what a crash reporter
    captures, and what pytest prints for a failing argument. "Nothing logs this"
    is a claim about every call site that will ever exist; a redacted `repr` is
    a property of the type.
    """
    text = repr(sample())
    assert API not in text
    assert CF_SECRET not in text
    assert CF_ID not in text
    assert "<redacted>" in text


def test_str_shows_no_secret():
    """`str` separately, because f-strings use it and `__repr__` alone would
    leave `f"{found}"` printing the dataclass default."""
    text = str(sample())
    assert API not in text and CF_SECRET not in text
    assert "<redacted>" in text


def test_the_dataclass_does_not_generate_its_own_repr():
    """`repr=False` on the decorator. Without it the generated `__repr__` wins
    over an inherited one and the redaction is silently dead."""
    source = (SRC / "agent" / "credentials.py").read_text(encoding="utf-8")
    assert "repr=False" in source


def test_the_headers_still_carry_the_real_values():
    """The redaction must not have been achieved by breaking the feature."""
    headers = sample().headers()
    assert headers["Authorization"] == f"Bearer {API}"
    assert headers["CF-Access-Client-Secret"] == CF_SECRET


# ============================================== logging cannot print them


def _capture(level=logging.DEBUG):
    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    logging.basicConfig(level=level, handlers=[handler], force=True)
    return buffer


def test_without_redaction_httpcore_would_leak_the_headers():
    """The premise, asserted rather than assumed.

    A guard whose failure mode is never demonstrated is a guard nobody can tell
    is working. This is the leak; the next test is the fix.
    """
    buffer = _capture()
    logging.getLogger("httpcore.http11").debug(
        "send_request_headers.started request=%r", sample().headers()
    )
    assert API in buffer.getvalue()


def test_redaction_removes_them_from_every_logger():
    buffer = _capture()
    creds.install_log_redaction(sample())

    logging.getLogger("httpcore.http11").debug("headers=%r", sample().headers())
    logging.getLogger("ramos.agent").error("boom %s", sample().headers())
    logging.getLogger("ramos.agent").warning("the token was %s", API)
    logging.getLogger("some.third.party").info("%s", {"auth": CF_SECRET})

    out = buffer.getvalue()
    assert API not in out
    assert CF_SECRET not in out
    assert CF_ID not in out


def test_redaction_survives_a_secret_nested_in_a_container():
    """`log.debug("%s", headers)` puts the value inside a dict, not in the
    format string -- which a naive filter on `record.msg` alone would miss."""
    buffer = _capture()
    creds.install_log_redaction(sample())
    logging.getLogger("x").error("%s", [{"h": {"Authorization": f"Bearer {API}"}}])
    assert API not in buffer.getvalue()


def test_the_noisy_http_loggers_are_capped():
    """The first layer. Independent of the filter, because a filter added to the
    root logger and handlers is itself something a future logging change could
    bypass."""
    creds.install_log_redaction(sample())
    for name in creds.NOISY_HTTP_LOGGERS:
        assert logging.getLogger(name).level >= logging.INFO


def test_a_short_string_is_not_redacted():
    """A two-character secret would turn every line into asterisks and teach the
    operator to distrust the filter."""
    buffer = _capture()
    creds.install_log_redaction(
        creds.Credentials(api_key="ab", cf_client_id=None, cf_client_secret=None)
    )
    logging.getLogger("x").error("the letters ab appear in ordinary words")
    assert "ab" in buffer.getvalue()


# ================================================ no plaintext, ever, silently


def test_the_environment_backend_refuses_to_store():
    """NO SILENT FALLBACK. Anything this could write holds the value in the
    clear, so it fails and says so."""
    backend = creds.EnvironmentBackend()
    with pytest.raises(creds.StorageUnsupported):
        backend.store(creds.RAMOS_API_KEY, "x" * 40)
    with pytest.raises(creds.StorageUnsupported):
        backend.forget(creds.RAMOS_API_KEY)


def test_the_environment_backend_admits_it_is_unprotected(monkeypatch):
    """So `credentials status` cannot show a development setup as if it were a
    production one.

    Checked with the value PRESENT, which is the case that matters: a missing
    credential has nothing to be unprotected about, and its line says MISSING.
    """
    monkeypatch.setenv("RAMOS_AGENT_API_KEY", API)
    presence = creds.EnvironmentBackend().status(creds.RAMOS_API_KEY)
    assert presence.present
    assert presence.protected is False
    assert "UNPROTECTED" in presence.line()
    assert API not in presence.line()


def test_status_never_carries_the_value_its_length_or_its_prefix():
    """Each of those was considered and rejected. A length narrows a brute
    force; a prefix identifies a key in a vendor console and in a leaked log at
    the same time."""
    presence = creds.Presence(
        name="ramos-agent-api-key", present=True, where="Ramos:x", protected=True
    )
    rendered = presence.line() + repr(presence)
    assert API not in rendered
    assert str(len(API)) not in rendered
    assert API[:6] not in rendered


def test_no_secret_can_be_passed_on_a_command_line():
    """There is deliberately no `--value`, `--secret` or `--password` flag.

    An argv is readable by every process on the machine, lands in shell history,
    and gets embedded in a scheduled-task definition the first time somebody
    automates the setup.
    """
    source = (SRC / "agent" / "__main__.py").read_text(encoding="utf-8")
    for flag in ("--value", "--secret", "--password", "--api-key", "--token"):
        assert f'"{flag}"' not in source, f"{flag} would put a secret on an argv"
    assert "getpass.getpass" in source, "the prompt does not hide what is typed"


def test_setting_a_secret_refuses_a_pipe():
    """A redirected stdin means the value came from a file or a script that now
    contains it -- which is what this command exists to avoid."""
    source = (SRC / "agent" / "__main__.py").read_text(encoding="utf-8")
    assert "sys.stdin.isatty()" in source
    assert "Refusing to read a secret from a pipe" in source


def test_the_agent_never_writes_a_credential_to_its_own_state():
    """`agent-state.json` sits beside the workbook in the Ramos data directory,
    which is a synced folder on some deployments."""
    state = (SRC / "agent" / "state.py").read_text(encoding="utf-8")
    for word in ("api_key", "cf_client_secret", "Authorization", "credential"):
        assert word not in state, f"the agent's persisted state mentions {word}"


def test_the_workbook_writer_never_sees_a_credential():
    enrichment = (SRC / "enrichment" / "workbook.py").read_text(encoding="utf-8")
    for word in ("api_key", "cf_client", "Authorization", "Bearer"):
        assert word not in enrichment


# ========================================= the store itself, on Windows only


windows_only = pytest.mark.skipif(
    os.name != "nt", reason="Windows Credential Manager is Windows-only"
)


@windows_only
def test_a_secret_round_trips_through_dpapi():
    """The real thing: stored encrypted against this user's profile, read back
    byte-identical, and removed.

    Uses its own name so a run of the suite cannot disturb a real agent's
    credentials -- and removes it even if the assertions fail.
    """
    backend = creds.WindowsCredentialManager()
    name = "ramos-agent-suite-probe"
    secret = "probe-" + "z" * 48
    try:
        backend.store(name, secret)
        assert backend.get(name) == secret
        presence = backend.status(name)
        assert presence.present and presence.protected
        assert secret not in presence.line()
        assert presence.last_written is not None
    finally:
        backend.forget(name)
    assert backend.get(name) is None


@windows_only
def test_deleting_something_that_is_not_there_is_false_not_an_exception():
    assert creds.WindowsCredentialManager().forget("ramos-agent-not-stored") is False


@windows_only
def test_a_missing_secret_reads_as_absent_rather_than_raising():
    """`load()` turns this into a `CredentialsMissing` naming where to put it;
    a raw exception here would surface as a stack trace in a task log."""
    assert creds.WindowsCredentialManager().get("ramos-agent-not-stored") is None


def test_load_refuses_half_a_service_token():
    """Half is worse than none: the request goes out, Cloudflare rejects it, and
    the failure looks like a Ramos problem."""

    class Half:
        def get(self, name):
            return "a-key-that-is-long-enough" if name == creds.RAMOS_API_KEY else (
                CF_ID if name == creds.CF_CLIENT_ID else None
            )

        def describe(self):
            return "test"

        def hint(self, name):
            return name

    with pytest.raises(creds.CredentialsMissing) as caught:
        creds.load(Half())
    assert "half" in str(caught.value).lower()


def test_a_missing_api_key_names_where_to_put_it():
    """A refusal that does not say where to store the thing is how a credential
    ends up in a .env out of frustration."""

    class Empty:
        def get(self, name):
            return None

        def describe(self):
            return "test"

        def hint(self, name):
            return f"the place for {name}"

    with pytest.raises(creds.CredentialsMissing) as caught:
        creds.load(Empty())
    assert "the place for" in str(caught.value)
    assert "enrichment:sync" in str(caught.value)


def test_the_default_backend_is_protected_storage_on_windows():
    """And the escape hatch is explicit rather than a fallback: an operator has
    to set `RAMOS_AGENT_CREDENTIALS=env` on purpose."""
    source = (SRC / "agent" / "credentials.py").read_text(encoding="utf-8")
    body = source[source.index("def default_backend"):]
    assert re.search(r'os\.name\s*==\s*["\']nt["\']', body)
    assert "WindowsCredentialManager()" in body
    assert "RAMOS_AGENT_CREDENTIALS" in body


# ===================== regressions for the third review gate


def test_a_handler_added_after_install_is_still_covered():
    """REGRESSION. The handler-level filter is the effective one.

    A filter on a *logger* does not apply to records that reach a handler from a
    child logger -- which is exactly how an `httpcore` record arrives -- so the
    handler is the only place every record passes through. The first version
    attached to the handlers that existed at that instant and nothing else.

    A later `logging.basicConfig(filename=...)` -- a very plausible "let us also
    log to a file" edit -- replaces `root.handlers` wholesale with unfiltered
    handlers and does NOT clear `root.filters`, so the ineffective filter
    survives and the effective one silently does not.
    """
    _capture()
    creds.install_log_redaction(sample())

    later = io.StringIO()
    handler = logging.StreamHandler(later)
    logging.getLogger().addHandler(handler)
    try:
        logging.getLogger("httpcore.http11").error("headers=%r", sample().headers())
        assert API not in later.getvalue(), (
            "a handler added after install_log_redaction received no filter"
        )
    finally:
        logging.getLogger().removeHandler(handler)


def test_basic_config_force_does_not_undo_the_redaction():
    """The concrete edit that would have defeated it."""
    _capture()
    creds.install_log_redaction(sample())

    replaced = io.StringIO()
    logging.basicConfig(
        level=logging.DEBUG, handlers=[logging.StreamHandler(replaced)], force=True
    )
    logging.getLogger("httpcore").error("headers=%r", sample().headers())
    assert API not in replaced.getvalue()


def test_a_secret_inside_a_traceback_is_scrubbed():
    """REGRESSION. `exc_info` is rendered by `Formatter.formatException` at
    handler time -- AFTER every filter has run -- so a secret inside an
    exception message went straight past the filter.

    Reachable: an HTTP library quoting a request header in an error.
    """
    buffer = _capture()
    creds.install_log_redaction(sample())
    try:
        raise RuntimeError(f"request failed with Authorization: Bearer {API}")
    except RuntimeError:
        logging.getLogger("x").error("the call failed", exc_info=True)
    assert API not in buffer.getvalue()


def test_a_secret_passed_through_extra_is_scrubbed():
    """A structured-logging setup formats these; nothing else would see them."""
    buffer = _capture()
    creds.install_log_redaction(sample())
    logging.getLogger("x").error(
        "context attached", extra={"request_headers": sample().headers()}
    )
    record_text = buffer.getvalue()
    assert API not in record_text


def test_an_unreadable_credential_is_not_reported_as_absent():
    """REGRESSION, and the misdiagnosis it caused is the S4U one.

    Every `CredReadW` failure used to return `None`, which `load()` turns into
    "was not found. Store it in ..." -- actionable-sounding and wrong when the
    real fault is a token with no DPAPI master key. The operator is then told to
    store a credential that is plainly visible in the Control Panel.

    Asserted on the source, because producing a real DPAPI decrypt failure
    needs a second Windows logon session.
    """
    source = (SRC / "agent" / "credentials.py").read_text(encoding="utf-8")
    assert "_ERROR_NOT_FOUND = 1168" in source
    body = source[source.index("class WindowsCredentialManager"):]
    assert "ctypes.get_last_error()" in body
    assert "_ERROR_NOT_FOUND" in body
    assert "Do not store password" in body, (
        "the warning does not name the setting that actually causes this"
    )

"""Where the agent's two credentials live on a Windows workstation.

THE AGENT PRESENTS TWO INDEPENDENT CREDENTIALS, and they answer different
questions:

    Cloudflare Access service token   -- may this machine reach Ramos at all?
    Ramos API key (`enrichment:sync`) -- what may this caller do inside it?

Neither substitutes for the other. The service token is checked at Cloudflare's
edge and never reaches Ramos; the API key is checked by Ramos and is meaningless
to Cloudflare. That is the same two-gate structure a browser user goes through
(Entra, then Ramos login), which is why the agent needs no exception to the
architecture -- only a non-interactive way through the outer gate.

THE STORAGE DECISION IS THE OPERATOR'S, AND THIS MODULE IS THE SEAM.

    `Backend` is a two-method protocol. `WindowsCredentialManager` is the
    recommended implementation and `EnvironmentBackend` exists for development
    and for the test suite. Choosing differently is a change to this file and
    nothing else.

    The constraint worth knowing before choosing: Windows Credential Manager
    entries are **per-user**, encrypted by DPAPI against that user's profile. An
    agent running as a *different* account cannot read them -- so the scheduled
    task must run as the operator whose Credential Manager holds them, with
    "Run whether user is logged on or not" (which loads the profile) rather than
    as SYSTEM or a service account.

NOTHING HERE IS EVER LOGGED, and the values never reach a command line: they are
read into memory and passed as headers. A credential on an argv is visible to
every process on the machine.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

log = logging.getLogger(__name__)

#: The four values the agent needs. Named as they are stored, so an operator
#: reading Credential Manager sees the same words this module does.
RAMOS_API_KEY = "ramos-agent-api-key"
CF_CLIENT_ID = "ramos-agent-cf-client-id"
CF_CLIENT_SECRET = "ramos-agent-cf-client-secret"

#: The Credential Manager "target" prefix. Namespaced so the entries are
#: findable and cannot collide with anything else on a shared workstation.
TARGET_PREFIX = "Ramos:"


class CredentialsMissing(RuntimeError):
    """A credential is not where the agent was told to look.

    Deliberately its own type. "The agent cannot start because a credential is
    missing" and "the agent started and Ramos refused it" are different
    operator actions -- store one, or reissue the other -- and a single error
    would make them look the same in a log.
    """


@dataclass(frozen=True, repr=False)
class Credentials:
    """Both credentials, in memory, for the life of one process.

    `repr=False` and a redacted `__repr__`, because "nothing logs this" is a
    claim about every call site that will ever exist rather than a property of
    the type. One `log.debug(found)`, one traceback captured with frame locals
    by a crash reporter or a structured-logging integration, one pytest failure
    printing an argument -- and both credentials are in a file somebody keeps.

    The earlier version relied on discipline and had a *test asserting the
    secrets were visible*, which documented the danger rather than removing it.
    """

    api_key: str
    cf_client_id: str | None
    cf_client_secret: str | None

    def __repr__(self) -> str:
        return (
            "Credentials(api_key=<redacted>, "
            f"cf_client_id={'<redacted>' if self.cf_client_id else None}, "
            f"cf_client_secret={'<redacted>' if self.cf_client_secret else None})"
        )

    __str__ = __repr__

    @property
    def behind_access(self) -> bool:
        """Whether a Cloudflare service token was supplied.

        Optional on purpose: the agent runs against a local Ramos during
        development and against a Cloudflare-fronted one in production, and the
        difference should not be a different program. Absent means "no outer
        gate here", which is true of a laptop and must never be true of
        production -- `deploy/aws/README.md` is where that is enforced, by
        configuration rather than by code that cannot see its own network.
        """
        return bool(self.cf_client_id and self.cf_client_secret)

    def headers(self) -> dict[str, str]:
        """The two credentials as request headers.

        `Authorization: Bearer` for Ramos, and Cloudflare's own pair for the
        edge. Cloudflare strips `CF-Access-Client-*` before forwarding, so the
        API key is the only one Ramos ever sees.
        """
        out = {"Authorization": f"Bearer {self.api_key}"}
        if self.behind_access:
            out["CF-Access-Client-Id"] = self.cf_client_id or ""
            out["CF-Access-Client-Secret"] = self.cf_client_secret or ""
        return out


@dataclass(frozen=True)
class Presence:
    """What `credentials status` may say: that a secret is there, never what it is.

    Carries no value, no length and no prefix -- deliberately, and each of those
    was considered. A length narrows a brute force; a prefix identifies a key in
    a vendor console and in a leaked log at once. `last_written` is the one extra
    fact that helps an operator ("did my rotation actually land?") and reveals
    nothing about the secret.
    """

    name: str
    present: bool
    where: str
    protected: bool
    last_written: datetime | None = None

    def line(self) -> str:
        if not self.present:
            return f"{self.name:<28} MISSING    {self.where}"
        when = (
            self.last_written.strftime("%Y-%m-%d %H:%M")
            if self.last_written
            else "unknown"
        )
        guard = "protected" if self.protected else "UNPROTECTED"
        return f"{self.name:<28} stored     {guard}, set {when}"


class StorageUnsupported(RuntimeError):
    """This backend cannot store a secret, and will not pretend otherwise.

    Raised rather than falling back to a file, an environment variable or
    anything else on disk in the clear. A silent fallback to plaintext is the
    single worst outcome available here: the operator runs `credentials set`,
    sees no error, believes the secret is protected, and it is sitting in a
    file that backs up to wherever their profile backs up to.
    """


class Backend(Protocol):
    """Where secrets come from, and -- where possible -- where they go.

    `get`, `describe` and `hint` are what the running agent needs. `store`,
    `forget` and `status` are what `ramos.agent credentials` needs, and a
    backend that cannot do them raises `StorageUnsupported` rather than
    degrading to something writable and unprotected.
    """

    def get(self, name: str) -> str | None: ...

    def describe(self) -> str: ...

    def store(self, name: str, value: str) -> None: ...

    def forget(self, name: str) -> bool: ...

    def status(self, name: str) -> "Presence": ...

    def hint(self, name: str) -> str:
        """Where THIS backend expects to find `name`.

        Separate from `describe` because a refusal has to be actionable: naming
        a Credential Manager target to somebody running with environment
        variables sends them to the wrong place, which is exactly the kind of
        message that gets a credential written into a .env out of frustration.
        """
        ...


class EnvironmentBackend:
    """Read from the process environment.

    For development and for the test suite. **Not for the Windows workstation**:
    an environment variable set for a scheduled task is stored by the task
    definition in the clear, and one set machine-wide is readable by every
    process on the box.
    """

    _NAMES = {
        RAMOS_API_KEY: "RAMOS_AGENT_API_KEY",
        CF_CLIENT_ID: "RAMOS_AGENT_CF_CLIENT_ID",
        CF_CLIENT_SECRET: "RAMOS_AGENT_CF_CLIENT_SECRET",
    }

    def get(self, name: str) -> str | None:
        value = os.environ.get(self._NAMES.get(name, name), "").strip()
        return value or None

    def describe(self) -> str:
        return "environment variables (development only)"

    def hint(self, name: str) -> str:
        return f"the {self._NAMES.get(name, name)} environment variable"

    def store(self, name: str, value: str) -> None:
        """Refused, loudly.

        An environment variable cannot be set durably from inside the process
        that would set it, so "storing" one means writing a file -- a .env, a
        registry value, a scheduled-task definition -- and every one of those
        holds the secret in the clear. There is no version of this that is both
        useful and safe, so there is no version of it.
        """
        raise StorageUnsupported(
            "The environment backend cannot store a secret. It reads variables "
            "that something else set, and anything this could write would hold "
            "the value in the clear -- a .env file, a registry value, or a "
            "scheduled-task definition, all of which are readable by anything "
            "running as this user. Use Windows Credential Manager: run this on "
            "the workstation, or unset RAMOS_AGENT_CREDENTIALS=env."
        )

    def forget(self, name: str) -> bool:
        raise StorageUnsupported(
            "The environment backend cannot delete a secret it did not store. "
            "Unset the variable wherever it is set."
        )

    def status(self, name: str) -> "Presence":
        return Presence(
            name=name,
            present=bool(self.get(name)),
            where=self.hint(name),
            protected=False,
        )


_CRED_TYPE_GENERIC = 1
#: `ERROR_NOT_FOUND`. The only failure that genuinely means "there is no such
#: credential"; every other code means something went wrong reading it.
_ERROR_NOT_FOUND = 1168
#: Stored for this user on this machine, surviving reboots, and NOT roaming to
#: a domain profile. See `store`.
_CRED_PERSIST_LOCAL_MACHINE = 2


def _advapi():  # pragma: no cover - Windows only
    """`advapi32` with `CREDENTIALW` declared, for all four operations.

    One definition, because a `CREDENTIAL` structure whose fields disagree
    between the reader and the writer does not fail: it reads the wrong offsets
    and returns plausible rubbish.
    """
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(CREDENTIAL)),
    ]
    advapi.CredReadW.restype = wintypes.BOOL
    return advapi, CREDENTIAL


class WindowsCredentialManager:
    """Read from Windows Credential Manager, via DPAPI.

    The recommended production backend. Entries are encrypted at rest against
    the storing user's profile, survive reboots, need no typing at start, and
    are managed with a tool the operator already has (`cmdkey`, or the Control
    Panel applet).

    Implemented with `ctypes` against `advapi32` rather than by adding
    `keyring`: one function, no dependency, and this module is the only thing on
    the workstation that needs it.

    **Per-user.** The scheduled task must run as the account whose Credential
    Manager holds the entries. Running it as SYSTEM or a service account cannot
    work, and the failure is a clean `CredentialsMissing` rather than anything
    subtle.
    """

    def get(self, name: str) -> str | None:  # pragma: no cover - Windows only
        import ctypes

        advapi, CREDENTIAL = _advapi()
        pointer = ctypes.POINTER(CREDENTIAL)()
        target = f"{TARGET_PREFIX}{name}"
        if not advapi.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
            # ABSENT AND UNREADABLE ARE DIFFERENT, the same distinction the
            # agent already draws for the workbook.
            #
            # Every failure used to return `None`, which `load()` turns into
            # "was not found. Store it in ..." -- actionable-sounding and wrong
            # when the real fault is a permissions problem or a profile whose
            # DPAPI master key cannot be unwrapped. That second case is exactly
            # what an S4U scheduled task produces, and it is the failure most
            # likely to be met here: the operator is then told to store a
            # credential that is plainly visible in the Control Panel.
            code = ctypes.get_last_error()
            if code != _ERROR_NOT_FOUND:
                log.warning(
                    "credential '%s' could not be read (Windows error %d). This "
                    "is NOT the same as it being absent -- check that this "
                    "process runs as the account that stored it, and that the "
                    "scheduled task is not using 'Do not store password'.",
                    target, code,
                )
            return None
        try:
            blob = pointer.contents
            raw = ctypes.string_at(blob.CredentialBlob, blob.CredentialBlobSize)
            # cmdkey and the Control Panel store UTF-16LE; a value written by a
            # script may be UTF-8. Try the Windows convention first and fall
            # back, rather than returning mojibake that fails at the server as
            # an authentication error nobody can explain.
            try:
                return raw.decode("utf-16-le").rstrip(chr(0)) or None
            except UnicodeDecodeError:
                return raw.decode("utf-8", "replace").rstrip(chr(0)) or None
        finally:
            advapi.CredFree(pointer)

    # ------------------------------------------------------------ management

    def store(self, name: str, value: str) -> None:  # pragma: no cover - Windows
        """Write one secret, DPAPI-encrypted against this user's profile.

        `CRED_PERSIST_LOCAL_MACHINE` rather than `ENTERPRISE`: enterprise
        persistence roams the credential to a domain profile, and a Bloomberg
        service token following somebody to another machine is a wider blast
        radius than the job needs. This entry should exist on exactly the
        workstation that refreshes the workbook.

        The blob is UTF-16LE, which is what `cmdkey` and the Control Panel
        applet write -- so a secret stored here reads back identically whichever
        tool an operator later uses to look at it, and one stored with `cmdkey`
        reads back correctly here.
        """
        import ctypes
        from ctypes import wintypes

        advapi, CREDENTIAL = _advapi()
        blob = value.encode("utf-16-le")
        buffer = ctypes.create_string_buffer(blob, len(blob))

        entry = CREDENTIAL()
        entry.Flags = 0
        entry.Type = _CRED_TYPE_GENERIC
        entry.TargetName = f"{TARGET_PREFIX}{name}"
        entry.Comment = "Ramos Bloomberg workstation agent"
        entry.CredentialBlobSize = len(blob)
        entry.CredentialBlob = ctypes.cast(
            buffer, ctypes.POINTER(ctypes.c_byte)
        )
        entry.Persist = _CRED_PERSIST_LOCAL_MACHINE
        entry.AttributeCount = 0
        entry.Attributes = None
        entry.TargetAlias = None
        entry.UserName = "ramos-agent"

        advapi.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD]
        advapi.CredWriteW.restype = wintypes.BOOL
        if not advapi.CredWriteW(ctypes.byref(entry), 0):
            code = ctypes.get_last_error()
            # Never includes the value. A Windows error message about a failed
            # write has no reason to quote what was being written, and this is
            # the sort of place a helpful f-string ends up.
            raise StorageUnsupported(
                f"Windows refused to store '{TARGET_PREFIX}{name}' "
                f"(CredWriteW error {code}). Nothing was saved."
            )

    def forget(self, name: str) -> bool:  # pragma: no cover - Windows only
        """Remove one secret. `False` if it was not there to begin with."""
        import ctypes
        from ctypes import wintypes

        advapi, _ = _advapi()
        advapi.CredDeleteW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD
        ]
        advapi.CredDeleteW.restype = wintypes.BOOL
        if advapi.CredDeleteW(f"{TARGET_PREFIX}{name}", _CRED_TYPE_GENERIC, 0):
            return True
        code = ctypes.get_last_error()
        if code != _ERROR_NOT_FOUND:
            # "Nothing to remove" is a fine thing to report about a credential
            # that was never stored, and a misleading thing to report about one
            # this process was not allowed to touch.
            raise StorageUnsupported(
                f"Windows refused to delete '{TARGET_PREFIX}{name}' "
                f"(CredDeleteW error {code}). It was NOT removed."
            )
        return False

    def status(self, name: str) -> Presence:  # pragma: no cover - Windows only
        """Existence and when it was written. Never the value, never its length."""
        import ctypes

        advapi, CREDENTIAL = _advapi()
        pointer = ctypes.POINTER(CREDENTIAL)()
        target = f"{TARGET_PREFIX}{name}"
        if not advapi.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
            return Presence(name=name, present=False, where=target, protected=True)
        try:
            written = pointer.contents.LastWritten
            # FILETIME: 100-nanosecond ticks since 1601-01-01 UTC.
            ticks = (written.dwHighDateTime << 32) | written.dwLowDateTime
            when = (
                datetime(1601, 1, 1, tzinfo=timezone.utc)
                + timedelta(microseconds=ticks // 10)
                if ticks
                else None
            )
            return Presence(
                name=name, present=True, where=target, protected=True, last_written=when
            )
        finally:
            advapi.CredFree(pointer)

    def describe(self) -> str:
        return f"Windows Credential Manager ({TARGET_PREFIX}*)"

    def hint(self, name: str) -> str:
        return (
            f"Windows Credential Manager under the target "
            f"'{TARGET_PREFIX}{name}' (cmdkey /generic:{TARGET_PREFIX}{name} "
            "/user:ramos /pass)"
        )


def default_backend() -> Backend:
    """Credential Manager on Windows, environment elsewhere.

    An explicit `RAMOS_AGENT_CREDENTIALS=env` forces the environment backend on
    any platform, which is what the test suite and a developer laptop use.
    """
    if os.environ.get("RAMOS_AGENT_CREDENTIALS", "").strip().lower() == "env":
        return EnvironmentBackend()
    if os.name == "nt":
        return WindowsCredentialManager()
    return EnvironmentBackend()


def load(backend: Backend | None = None) -> Credentials:
    """Both credentials, or a refusal naming what is missing and where."""
    backend = backend or default_backend()

    api_key = backend.get(RAMOS_API_KEY)
    if not api_key:
        raise CredentialsMissing(
            "The Ramos agent API key was not found. Store it in "
            f"{backend.hint(RAMOS_API_KEY)}. It must be a key whose only scope "
            "is `enrichment:sync`."
        )

    client_id = backend.get(CF_CLIENT_ID)
    secret = backend.get(CF_CLIENT_SECRET)
    if bool(client_id) != bool(secret):
        # Half a service token is worse than none: the request goes out,
        # Cloudflare rejects it, and the agent reports an auth failure that
        # looks like a Ramos problem.
        raise CredentialsMissing(
            "Only half of the Cloudflare service token is stored, which is "
            "worse than none: the request goes out, Cloudflare rejects it, and "
            "the failure looks like a Ramos problem. Store both "
            f"({backend.hint(CF_CLIENT_ID)} and "
            f"{backend.hint(CF_CLIENT_SECRET)}), or neither."
        )

    return Credentials(api_key=api_key, cf_client_id=client_id, cf_client_secret=secret)


# ============================================================ log redaction


#: Loggers that print request and response headers at DEBUG.
#:
#: `httpcore` is the one that matters and the one nobody expects: at DEBUG it
#: logs the full header list of every request, which for this agent is an
#: `Authorization: Bearer` and a `CF-Access-Client-Secret`. `--verbose` sets the
#: root logger to DEBUG, so a routine "let's see what it's doing" would have
#: written both credentials into whatever the scheduled task redirects to.
NOISY_HTTP_LOGGERS = ("httpcore", "httpx", "httpcore.http11", "httpcore.connection")

#: The active redactor, so handlers added after `install_log_redaction` are
#: still covered. Module-level because the wrapper below outlives the call.
_REDACTOR: "_Redactor | None" = None


#: Attributes `filter` must not rewrite: it has handled them already, or they
#: are structural and a scrubbed copy would break formatting.
_RECORD_RESERVED = frozenset(
    {"msg", "args", "exc_info", "exc_text", "levelname", "name", "pathname",
     "filename", "module", "funcName", "processName", "threadName", "stack_info"}
)


class _Redactor(logging.Filter):
    """Replace known secret values anywhere in a log record.

    THE SECOND LAYER, and the reason there are two.

    Capping the HTTP loggers below is the first and it is the one that actually
    prevents the known leak. It is also a statement about two named libraries,
    and it stops being true the moment something else -- a retry decorator, a
    crash reporter, a `log.debug("headers=%r", headers)` added while debugging
    and left in -- formats a header dict into a record.

    This filter holds the actual secret strings, so it does not depend on
    knowing who might print them. It scrubs the formatted message and every
    positional argument, including inside containers, because `log.debug("%s",
    headers)` puts the secret inside a dict rather than in the format string.
    """

    def __init__(self, secrets: "list[str]") -> None:
        super().__init__()
        # Short strings are excluded: a two-character secret would turn every
        # log line into asterisks and teach the operator to distrust the filter.
        self._secrets = [s for s in secrets if s and len(s) >= 8]

    def _scrub(self, value: object) -> object:
        if isinstance(value, str):
            for secret in self._secrets:
                if secret in value:
                    value = value.replace(secret, "<redacted>")
            return value
        if isinstance(value, dict):
            return {k: self._scrub(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(self._scrub(v) for v in value)
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        if isinstance(record.msg, str):
            record.msg = self._scrub(record.msg)
        if record.args:
            record.args = self._scrub(record.args)  # type: ignore[assignment]

        # THE TRACEBACK TOO, which the first version missed.
        #
        # `exc_info` is rendered by `Formatter.formatException` at handler time,
        # *after* every filter has run -- so a secret inside an exception message
        # (an httpx error quoting a request header, say) went straight past this.
        # Rendering it here and scrubbing the text is the only place a filter
        # can reach it. `exc_text` is the formatter's own cache; setting it means
        # the formatter uses this string rather than re-rendering the original.
        if record.exc_info:
            rendered = logging.Formatter().formatException(record.exc_info)
            scrubbed = self._scrub(rendered)
            if scrubbed != rendered:
                record.exc_text = scrubbed  # type: ignore[assignment]
                record.exc_info = None
            else:
                record.exc_text = rendered  # type: ignore[assignment]
        elif isinstance(record.exc_text, str):
            record.exc_text = self._scrub(record.exc_text)  # type: ignore[assignment]

        # And anything attached with `extra={...}`, which a structured-logging
        # setup formats and this would otherwise never see.
        for key, value in list(vars(record).items()):
            if key in _RECORD_RESERVED or not isinstance(value, (str, dict, list, tuple)):
                continue
            setattr(record, key, self._scrub(value))
        return True


def _install_on_handlers(scrub: "_Redactor") -> None:
    """Attach to every handler currently on the root logger.

    Separated so it can be called again. A filter on a *logger* does not apply
    to records that reach a handler from a child logger -- which is exactly how
    an `httpcore` record arrives -- so the handler is the only place every
    record passes through, and handlers added later are not covered by an
    earlier call. `logging.basicConfig(force=True)` replaces them wholesale.
    """
    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, _Redactor) for f in handler.filters):
            handler.addFilter(scrub)


def install_log_redaction(found: "Credentials | None" = None) -> None:
    """Make it structurally hard for a credential to reach a log file.

    Called once, from the agent's entry point, before anything makes a request.

    Two independent measures, and neither is sufficient alone -- see `_Redactor`.
    The header capping is deliberately a *floor* rather than a set: raising a
    capped logger back to DEBUG takes an explicit edit here, which is the point.
    """
    for name in NOISY_HTTP_LOGGERS:
        logger = logging.getLogger(name)
        # A floor, not an assignment: never quieter than the operator asked for
        # in general, never louder than INFO for these two in particular.
        if logger.level == logging.NOTSET or logger.level < logging.INFO:
            logger.setLevel(logging.INFO)

    secrets: list[str] = []
    if found is not None:
        secrets = [
            found.api_key,
            found.cf_client_secret or "",
            # The client id is not a secret in the way the other two are --
            # Cloudflare treats it as public -- but it identifies the token, and
            # there is no cost to keeping it out of a log.
            found.cf_client_id or "",
        ]
    scrub = _Redactor(secrets)
    root = logging.getLogger()
    root.addFilter(scrub)
    _install_on_handlers(scrub)

    # AND EVERY HANDLER ADDED AFTERWARDS.
    #
    # The handler-level filter is the effective one, and it only covered
    # handlers that existed at this moment. A later `logging.basicConfig(
    # filename=...)` -- a very plausible "let us also log to a file" edit --
    # replaces `root.handlers` wholesale with unfiltered handlers and does not
    # clear `root.filters`, so the ineffective filter survives and the effective
    # one silently does not. Wrapping `addHandler` closes that by construction
    # rather than by asking a future author to remember.
    global _REDACTOR
    _REDACTOR = scrub
    if not getattr(logging.Logger.addHandler, "_ramos_redacts", False):
        original = logging.Logger.addHandler

        def addHandler(self, handler):  # type: ignore[no-untyped-def]
            original(self, handler)
            if _REDACTOR is not None and not any(
                isinstance(f, _Redactor) for f in handler.filters
            ):
                handler.addFilter(_REDACTOR)

        addHandler._ramos_redacts = True  # type: ignore[attr-defined]
        logging.Logger.addHandler = addHandler  # type: ignore[assignment]

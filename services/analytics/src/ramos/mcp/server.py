"""An MCP server over stdio. Read-only, key-authenticated, tenant-scoped.

    venv/Scripts/python.exe -m ramos.mcp.server

Reads `RAMOS_MCP_API_KEY` from the environment — an ordinary API key, created in
the application under Settings → API keys, with whatever scopes it was given.

Four properties, in the order they matter.

**Identity comes from the credential, never from the model.** No tool takes a
`tenant_id`, a `user_id` or a workspace name. There is nowhere in any schema below
for a model to assert who it is, so a prompt claiming to be another workspace is
asserting something nothing reads (§44). The tenant is resolved once at startup
from the key and installed as the connection scope for every call.

**Every tool goes through `pipeline.readonly`.** The same functions the public API
calls, which is what §41 asks for. This module contains no SQL, imports no `db.*`
module except to resolve the key, and could not reach a table directly if a tool
wanted to.

**Nothing writes.** Ten tools, all reads. No portfolio can be created, edited or
versioned through this server; no report can be generated; no scenario result is
stored. §43 permits write tools with the same authorization and audit, and this
build has none — a read-only surface is one whose safety can be argued from its
shape rather than from its checks.

**No shell, no filesystem, no SQL, no eval.** The tool list is fixed and closed.
There is no `query` tool, no `execute` tool, and no parameter anywhere that is
interpolated into a statement (§42).

The protocol is JSON-RPC 2.0 over stdio — `initialize`, `tools/list`,
`tools/call`, and `ping`. Implemented directly rather than against an SDK because
that subset is small, and adding a dependency to a security surface is a decision
that should buy more than four message types.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any, Callable

from ramos.db import platform as pstore
from ramos.db.engine import DatabaseNotConfigured, session, unscoped_session
from ramos.pipeline import auth as auth_pipeline
from ramos.pipeline import readonly
from ramos.platform.policy import decide
from ramos.platform.types import ActorKind, Permission, Principal

log = logging.getLogger("ramos.mcp")

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "ramos"
SERVER_VERSION = "1.0.0"

#: The environment variable the key is read from. Not a command-line argument:
#: an argument is in the process list and in the shell history.
KEY_ENV = "RAMOS_MCP_API_KEY"

_PORTFOLIO = {
    "type": "object",
    "properties": {
        "portfolio_id": {
            "type": "string",
            "description": "The portfolio's id, as returned by list_portfolios.",
        }
    },
    "required": ["portfolio_id"],
    "additionalProperties": False,
}

_NOTHING = {"type": "object", "properties": {}, "additionalProperties": False}


class Tool:
    """One exposed capability: a name, a schema, a permission and a callable."""

    def __init__(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        permission: Permission,
        run: Callable[..., dict[str, Any]],
    ) -> None:
        self.name = name
        self.description = description
        self.schema = schema
        self.permission = permission
        self.run = run

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.schema,
        }


#: Every tool. `additionalProperties: False` on each schema is load-bearing — it
#: is what makes an unexpected argument (a `tenant_id`, say) a validation failure
#: rather than a silently ignored field that a reader might assume was honoured.
TOOLS: tuple[Tool, ...] = (
    Tool(
        "list_portfolios",
        "List the portfolios in this workspace, with size and current version.",
        _NOTHING,
        Permission.PORTFOLIO_READ,
        lambda conn, **_: readonly.list_portfolios(conn),
    ),
    Tool(
        "get_portfolio",
        "Read one portfolio and its holdings.",
        _PORTFOLIO,
        Permission.PORTFOLIO_READ,
        lambda conn, portfolio_id: readonly.read_portfolio(conn, portfolio_id),
    ),
    Tool(
        "get_analytics",
        (
            "Return, risk, drawdown and risk-adjusted metrics for one portfolio, "
            "over its full common history. Every figure carries a status."
        ),
        {
            "type": "object",
            "properties": {
                "portfolio_id": {"type": "string"},
                "window": {
                    "type": "string",
                    "description": "Window specification; 'max' by default.",
                },
            },
            "required": ["portfolio_id"],
            "additionalProperties": False,
        },
        Permission.ANALYTICS_READ,
        lambda conn, portfolio_id, window="max": readonly.analytics(
            conn, portfolio_id, window=window
        ),
    ),
    Tool(
        "get_risk",
        (
            "Modeled volatility and per-holding risk contributions from the "
            "covariance model. Modeled at fixed weights, not realized."
        ),
        _PORTFOLIO,
        Permission.ANALYTICS_READ,
        lambda conn, portfolio_id: readonly.risk(conn, portfolio_id),
    ),
    Tool(
        "get_alignment",
        (
            "The portfolio's risk score, the investor's tolerance score, and the "
            "signed gap between them. Recommends nothing."
        ),
        _PORTFOLIO,
        Permission.ANALYTICS_READ,
        lambda conn, portfolio_id: readonly.alignment(conn, portfolio_id),
    ),
    Tool(
        "get_options",
        (
            "Aggregated option Greeks for one portfolio, with the coverage behind "
            "each total and the units they are expressed in."
        ),
        _PORTFOLIO,
        Permission.ANALYTICS_READ,
        lambda conn, portfolio_id: readonly.options(conn, portfolio_id),
    ),
    Tool(
        "list_scenarios",
        "The shipped historical scenarios that can be replayed.",
        _NOTHING,
        Permission.SCENARIO_RUN,
        lambda conn, **_: readonly.scenarios(conn),
    ),
    Tool(
        "run_scenario",
        (
            "Replay one historical window against a portfolio. Observed history, "
            "not a forecast. Stores nothing."
        ),
        {
            "type": "object",
            "properties": {
                "portfolio_id": {"type": "string"},
                "scenario_key": {
                    "type": "string",
                    "description": "A key from list_scenarios, e.g. 'gfc_2008'.",
                },
            },
            "required": ["portfolio_id", "scenario_key"],
            "additionalProperties": False,
        },
        Permission.SCENARIO_RUN,
        lambda conn, portfolio_id, scenario_key: readonly.run_scenario(
            conn, portfolio_id, scenario_key
        ),
    ),
    Tool(
        "list_reports",
        "Reports generated in this workspace.",
        {
            "type": "object",
            "properties": {"portfolio_id": {"type": "string"}},
            "additionalProperties": False,
        },
        Permission.REPORT_READ,
        lambda conn, portfolio_id=None: readonly.list_reports(
            conn, portfolio_id=portfolio_id
        ),
    ),
    Tool(
        "get_report",
        "Read one generated report's metadata and section statuses.",
        {
            "type": "object",
            "properties": {"report_id": {"type": "string"}},
            "required": ["report_id"],
            "additionalProperties": False,
        },
        Permission.REPORT_READ,
        lambda conn, report_id: readonly.read_report(conn, report_id),
    ),
)

BY_NAME = {tool.name: tool for tool in TOOLS}


class Unauthenticated(RuntimeError):
    pass


def resolve_principal() -> Principal:
    """Turn the configured key into a principal, once, at startup.

    Failing here rather than per-call is deliberate: a server that starts without
    a usable credential and then refuses every tool looks like a broken tool
    server. One clear message at launch is easier to act on.
    """
    presented = os.environ.get(KEY_ENV, "").strip()
    if not presented:
        raise Unauthenticated(
            f"{KEY_ENV} is not set. Create a key in the application under "
            "Settings -> API keys and put it in the environment. It is shown once."
        )
    with unscoped_session() as conn:
        resolved = auth_pipeline.resolve_api_key(conn, presented)
    if resolved.principal is None:
        reason = resolved.decision.reason if resolved.decision else "key not recognised"
        raise Unauthenticated(f"{KEY_ENV} was rejected: {reason}.")
    return resolved.principal


class Server:
    """The JSON-RPC loop."""

    def __init__(self, principal: Principal) -> None:
        self.principal = principal

    # ------------------------------------------------------------------ calling

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Run one tool, with authorization and audit around it."""
        tool = BY_NAME.get(name)
        if tool is None:
            # The tool list is closed. An unknown name is not routed anywhere.
            raise ValueError(f"no tool named {name!r}")

        verdict = decide(self.principal, tool.permission)
        if not verdict.allowed:
            self._audit(name, "denied", {"reason": verdict.code})
            raise PermissionError(verdict.public)

        self._meter(name)

        # Only the parameters the schema declares are passed on. An extra key —
        # `tenant_id`, `user_id`, `sql` — is dropped here rather than reaching a
        # service that might read it (§44).
        allowed = set(tool.schema.get("properties", {}))
        clean = {k: v for k, v in arguments.items() if k in allowed}

        # The connection is scoped to the key's tenant, and to nothing else. There
        # is no argument that could widen it.
        with session(tenant_id=self.principal.tenant_id) as conn:
            result = tool.run(conn, **clean)

        self._audit(name, "allowed", {"arguments": sorted(clean)})
        return result

    def _meter(self, name: str) -> None:
        """The same per-key ceiling the HTTP public API applies, applied here.

        Both surfaces read `pipeline.readonly` and both authenticate with an API
        key, so a limit on one and not the other is a limit on neither: the same
        key runs `run_scenario` in a loop over stdio and reaches the same
        database, on the same single-process host that is serving the browser.

        The counter is the audit trail — `api_calls_since` reads the rows
        `_audit` writes — so MCP and `/api/v1` share one allowance per key rather
        than getting one each, which is the honest reading of "this key may make
        N calls a minute".

        Fail-open on an accounting error, matching `publicapi._guard`: metering
        must not deny a legitimate call because an audit write failed. The
        deliberate consequence is that a database that cannot write audit rows is
        also not throttling — logged loudly for exactly that reason.
        """
        from ramos.api.publicapi import HEAVY
        from ramos.config import settings

        if not self.principal.api_key_id:
            return
        heavy = name.split("_")[-1] in HEAVY or name in {"run_scenario", "get_risk"}
        ceiling = (
            settings.security.api_heavy_per_minute
            if heavy
            else settings.security.api_rate_per_minute
        )
        try:
            with unscoped_session() as conn:
                used = pstore.api_calls_since(
                    conn, self.principal.api_key_id, minutes=1, heavy=heavy or None
                )
        except Exception:  # noqa: BLE001 - see the docstring
            log.exception("could not meter %s; allowing the call unmetered", name)
            return
        if used >= ceiling:
            self._audit(name, "denied", {"reason": "rate_limited", "heavy": heavy})
            raise PermissionError(
                f"Too many requests. This key may make {ceiling} "
                f"{'analytical ' if heavy else ''}calls per minute."
            )

    def _audit(self, tool: str, result: str, detail: dict[str, Any]) -> None:
        try:
            with unscoped_session() as conn:
                pstore.record_audit(
                    conn,
                    action=f"mcp.{tool}",
                    result=result,
                    tenant_id=self.principal.tenant_id,
                    user_id=self.principal.user_id,
                    actor=ActorKind.API_KEY,
                    resource_type="mcp_tool",
                    resource_id=tool,
                    detail={**detail, "api_key_id": self.principal.api_key_id},
                )
        except Exception:  # noqa: BLE001 - auditing must not break a tool call
            log.exception("mcp audit failed for %s", tool)

    # ----------------------------------------------------------------- protocol

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        message_id = message.get("id")
        params = message.get("params") or {}

        # A notification has no id and expects no reply.
        if message_id is None and method and method.startswith("notifications/"):
            return None

        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": (
                        "Read-only analytics for one Ramos workspace. Every tool "
                        "reads the workspace this server's credential belongs to; "
                        "there is no way to select another. Figures carry a status "
                        "— an unavailable metric means the data is not there, not "
                        "that the value is zero."
                    ),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": [t.as_dict() for t in TOOLS]}
            elif method == "tools/call":
                name = str(params.get("name") or "")
                arguments = params.get("arguments") or {}
                if not isinstance(arguments, dict):
                    raise ValueError("arguments must be an object")
                payload = self.call(name, arguments)
                result = {
                    "content": [
                        {"type": "text", "text": json.dumps(payload, indent=2, default=str)}
                    ],
                    "isError": False,
                }
            else:
                return _error(message_id, -32601, f"unknown method {method!r}")
        except PermissionError as exc:
            return _tool_error(message_id, str(exc))
        except readonly.NotFound as exc:
            return _tool_error(message_id, f"No such {exc} in this workspace.")
        except ValueError as exc:
            return _error(message_id, -32602, str(exc))
        except DatabaseNotConfigured:
            return _tool_error(message_id, "The database is unreachable.")
        except Exception:  # noqa: BLE001 - never surface a traceback to a client
            log.exception("mcp call failed: %s", method)
            return _tool_error(message_id, "The request could not be completed.")

        return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _error(message_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}


def _tool_error(message_id: Any, message: str) -> dict[str, Any]:
    """A refusal the model can read, as tool content rather than a protocol error.

    Protocol errors are for malformed requests. "You may not do that" and "that
    does not exist" are answers, and a model handles an answer better than it
    handles a transport failure.
    """
    return {
        "jsonrpc": "2.0",
        "id": message_id,
        "result": {"content": [{"type": "text", "text": message}], "isError": True},
    }


def serve(stdin=None, stdout=None) -> int:
    """Read messages until the stream closes."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout

    try:
        principal = resolve_principal()
    except Unauthenticated as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except DatabaseNotConfigured as exc:
        print(f"database not configured: {exc}", file=sys.stderr)
        return 2

    log.info(
        "mcp serving workspace %s as %s",
        principal.tenant.slug,
        principal.user.email,
    )
    server = Server(principal)

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            stdout.write(json.dumps(_error(None, -32700, "invalid JSON")) + "\n")
            stdout.flush()
            continue
        reply = server.handle(message)
        if reply is not None:
            stdout.write(json.dumps(reply, default=str) + "\n")
            stdout.flush()
    return 0


def main() -> int:  # pragma: no cover - the entry point
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    return serve()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

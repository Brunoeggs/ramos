"""The container health check, with a Host header the middleware will accept.

WHY THIS FILE EXISTS AT ALL, rather than `curl -f localhost:8000/api/health`.

    `SecurityMiddleware.__call__` checks the `Host` header BEFORE routing,
    before identity, before anything -- deliberately, because everything
    downstream (an absolute redirect, a cookie domain, a link in a rendered
    page) is built from a host that would otherwise have been accepted on the
    caller's word. A `Host` outside `RAMOS_ALLOWED_HOSTS` gets 421, and
    `/api/health` is no exception despite being PUBLIC.

    Measured against the frozen application:

        Host: ramos.example.com   ->  200  {"status":"ok"}
        Host: 10.0.1.23           ->  421  "This server does not answer to that address."
        Host: localhost           ->  421  "This server does not answer to that address."

    So the obvious health check fails permanently, and the obvious fix --
    adding `localhost` to `RAMOS_ALLOWED_HOSTS`, or setting it to `*` -- widens
    a security control to satisfy a probe. That is the wrong trade and it is
    not made here.

THE HOST COMES FROM THE ALLOW-LIST ITSELF.

    This reads `RAMOS_ALLOWED_HOSTS` and sends its first entry. So the check
    cannot drift from what the middleware permits: change the allow-list and
    the probe follows, because they are the same value. There is no second
    place to keep in step, and no way for this to pass while real traffic is
    refused -- which is the failure a hardcoded probe host would eventually
    produce.

WHAT IT DOES NOT DO. It adds no route, no exemption and no anonymous surface.
It is an ordinary client of the endpoint that already exists.

Exit 0 on HTTP 200. Exit 1 on anything else, including the 503 the endpoint
returns when the database probe fails -- that is the endpoint doing its job and
the task genuinely is not able to serve.
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request

#: Longer than a healthy response and shorter than the interval ECS will use.
#: `/api/health` opens a fresh connection to Postgres on every call -- there is
#: no pool -- so it is a dependency check with real latency, not a liveness ping.
TIMEOUT_SECONDS = 5


def _host() -> str:
    """The first entry of `RAMOS_ALLOWED_HOSTS`.

    Comma-separated, same as the application parses it. A `*` entry means the
    check is off in the middleware, so anything is acceptable here and
    `localhost` is the honest thing to send.
    """
    raw = os.environ.get("RAMOS_ALLOWED_HOSTS", "").strip()
    if not raw:
        # The application refuses to boot with this empty outside development,
        # so reaching here means either a development container or a
        # misconfiguration the app itself will report more clearly than a
        # health check can.
        return "localhost"
    first = raw.split(",")[0].strip()
    if not first or first == "*":
        return "localhost"
    return first


def main() -> int:
    port = os.environ.get("RAMOS_PORT", "8000")
    url = f"http://127.0.0.1:{port}/api/health"
    request = urllib.request.Request(url, headers={"Host": _host()})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                print(f"health: HTTP {response.status}", file=sys.stderr)
                return 1
    except urllib.error.HTTPError as exc:
        # 503 is the endpoint saying the database is unreachable. 421 means the
        # Host was refused, which is a configuration problem in THIS file's
        # input rather than in the application -- named, because the two look
        # identical from outside.
        detail = "Host refused; check RAMOS_ALLOWED_HOSTS" if exc.code == 421 else ""
        print(f"health: HTTP {exc.code} {detail}".rstrip(), file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - a probe reports, never raises
        print(f"health: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

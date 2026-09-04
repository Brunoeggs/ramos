"""Section screens that are not the portfolio builder or the data spine.

Two kinds live here.

**Planned sections.** The navigation anticipates the platform this becomes, so the
rail already lists Risk, Scenarios, Reports, Alignment,
Strategies, Clients, Accounts and Activity. None of those are built. Rather than
leave a dead link — or worse, render a convincing dashboard of numbers nobody
computed — each routes to a screen that says which phase owns it, what it will
contain, and where the work that does exist actually lives.

**Every phase number here is read off the roadmap in `docs/architecture.html` §11.**
Four were wrong on the first pass, which matters more here than anywhere else in
the product: a screen whose entire job is to be honest about not existing cannot
cite the wrong phase. `test_frontend.py` now checks each one against the document
rather than trusting this file.

That is a deliberate choice about honesty in an unfinished product. A mocked
analytics page with plausible Sharpe ratios would be indistinguishable from a
working one at a glance, and the first person to quote a figure off it would be
quoting a number the engine never produced.

**Settings.** Real, and read-only. The conventions on this screen are the ones
stamped onto every stored result, and they are set by environment rather than by
a form on purpose: changing one invalidates every cached analytic, which is a
deployment decision rather than a click.
"""

from __future__ import annotations

import os
import platform
import sys

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from ramos.api import currency
from ramos.api import design as d
from ramos.api.design import esc, icon
from ramos.config import ENGINE_VERSION, REPO_ROOT, settings

router = APIRouter(tags=["screens"])


def _may_manage(request: Request) -> bool:
    """Whether this caller administers the workspace.

    Used to gate host detail on `/settings`, which is classified `AUTHENTICATED`
    — the lowest bar the application has. Answered through `policy.decide` rather
    than by reading a role off the principal, so this screen cannot disagree with
    the middleware about what an administrator is.

    Fails closed: no principal, or any error deciding, hides the detail.
    """
    from ramos.api.security import principal_of
    from ramos.platform.policy import decide
    from ramos.platform.types import Permission

    who = principal_of(request)
    if who is None:
        return False
    try:
        return decide(who, Permission.USER_MANAGE).allowed
    except Exception:  # noqa: BLE001 - a screen must render even if policy raises
        return False


def _db_state() -> tuple[bool, str]:
    from ramos.db.engine import session

    try:
        with session() as conn:
            conn.execute("SELECT 1")
        return True, "connected"
    except Exception as exc:
        return False, str(exc).split("\n")[0][:160]


# =========================================================== planned screens

#: What each planned section will contain, and what exists today that is the
#: nearest real thing. Keyed by the nav key so a section cannot be described here
#: and missing from the rail, or the reverse.
PLANNED: dict[str, dict[str, object]] = {
    "clients": {
        "will": [
            "The household, and the people in it.",
            "Which portfolios belong to whom, and the accounts they sit in.",
            "Notes and the record of what was discussed.",
        ],
        "why": "Clients are shown output but never given access — this is an advisor "
               "tool. Until roles, permissions and row-level authorization exist, a "
               "client record would be a grouping label with nothing enforcing who may "
               "read it.",
        "today": [
            ("Portfolios, which will be grouped under a client", "/portfolios", "layers"),
        ],
    },
    "accounts": {
        "will": [
            "Registration type, custodian and tax treatment per account.",
            "Which holdings sit in which account, so an allocation can be placed rather "
            "than only designed.",
            "Contribution and withdrawal history.",
        ],
        "why": "Tax treatment changes which holding belongs where, so this cannot be a "
               "label on a portfolio — it has to be its own record.",
        "today": [
            ("Holdings and weights, which accounts will locate", "/portfolios", "layers"),
        ],
    },
}


def _planned_screen(key: str) -> str:
    item = d.section_of(key)
    spec = PLANNED[key]
    ok, detail = _db_state()

    will = "".join(
        f'<li>{icon("chevron-right")}<span>{esc(line)}</span></li>'
        for line in spec["will"]  # type: ignore[union-attr]
    )
    today = "".join(
        f'<a class="link-row" href="{href}">{icon(glyph)}<span>{esc(label)}</span>'
        f'{icon("chevron-right", cls="go icon-sm")}</a>'
        for label, href, glyph in spec["today"]  # type: ignore[union-attr]
    )

    body = d.page_head(
        item.label if item else key.title(),
        qualifier="not built yet",
        sub=str(item.intent) if item and item.intent else "",
        strip=d.state_strip([("owned by", esc(item.phase if item else ""))]),
    )

    body += f"""
<div class="planned">
  <div class="planned-phase">
    <span class="chip info">{icon("clock")}{esc(item.phase if item else "")}</span>
    <span class="note" style="margin:0">This section is declared in the navigation so the
      shape of the platform is visible. It has no data and no computation behind it.</span>
  </div>

  {d.section(
      f'<ul class="planned-list">{will}</ul>'
      + d.callout(str(spec["why"]), icon_name="info"),
      heading="What it will contain",
  )}

  {d.section(
      f'<div class="panel"><div class="panel-body" style="padding:var(--s-2)">{today}</div></div>',
      heading="What exists today",
      note="These are working screens over real stored data. Nothing on this page is.",
  )}
</div>
"""
    return d.page(
        body,
        title=f"{item.label if item else key} / {d.APP_NAME}",
        # Accounts has no rail row of its own: it is reached through Clients,
        # which is the record it hangs off. Marking Clients is what tells a
        # reader where they are rather than leaving the rail blank.
        section="clients" if key == "accounts" else key,
        health=d.health_chip(ok, detail),
    )


# One route per planned section. Explicit rather than a single catch-all
# `/{section}` route: a catch-all would swallow every future typo'd URL and
# answer it with a plausible-looking page instead of a 404.


@router.get("/clients", response_class=HTMLResponse)
def clients() -> str:
    return _planned_screen("clients")


@router.get("/accounts", response_class=HTMLResponse)
def accounts() -> str:
    return _planned_screen("accounts")




# ================================================================== settings


def _mask(value: str) -> str:
    """A secret, shown as present without being shown.

    Printing the key would put it in a screenshot, a screen share and the browser
    cache. Printing nothing would leave "is it configured?" unanswerable from the
    UI, which is the actual question.
    """
    if not value:
        return '<span class="chip neg">not set</span>'
    return (
        f'<span class="chip pos">{icon("check")}set</span> '
        f'<span class="mono" style="color:var(--muted)">'
        f"…{esc(value[-4:])} ({len(value)} chars)</span>"
    )


def _account_panel(request: Request) -> str:
    """Who is signed in, and the one thing they can change about themselves.

    A password change needs no role — only the current password — so this is the
    one form on the Settings screen that every signed-in person can use.
    """
    from ramos.api.security import current_principal
    from ramos.platform.credentials import MINIMUM_PASSWORD_LENGTH

    who = current_principal()
    if who is None:  # pragma: no cover - the route table guarantees a principal
        return ""

    identity = d.table(
        "",
        "".join(
            f"<tr><th>{esc(k)}</th><td>{v}</td></tr>"
            for k, v in (
                ("Signed in as", f"<b>{esc(who.user.display)}</b>"),
                ("Email", f'<span class="mono">{esc(who.user.email)}</span>'),
                ("Workspace", esc(who.tenant.name)),
                (
                    "Role",
                    f'<span class="chip bare role-{esc(who.role.value)}">'
                    f"{esc(who.role.label)}</span> {esc(who.role.describes)}",
                ),
                (
                    "Permissions",
                    f'<span class="mono">{len(who.permissions)}</span> '
                    '<span class="hint">checked on the server, on every request</span>',
                ),
            )
        ),
        kv=True,
        caption="The signed-in account",
    )

    # A sign-out that does not depend on the script.
    #
    # The account menu in the top bar is opened by JavaScript, so with scripting
    # off it is present in the markup and invisible — which would make signing out
    # impossible on a page that otherwise works perfectly. This application's rule
    # is that JS is progressive enhancement, and a person cannot be enhanced into
    # being able to leave.
    signout = f"""
<form method="post" action="/logout" class="inline-form">
  <button class="btn" type="submit">{icon("log-out")} Sign out</button>
</form>
"""

    form = f"""
<form method="post" action="/account/password" class="stack">
  <div class="field-row">
    <div class="field">
      <label for="pw-current">Current password</label>
      <input type="password" id="pw-current" name="current_password" required
             autocomplete="current-password">
    </div>
    <div class="field">
      <label for="pw-new">New password</label>
      <input type="password" id="pw-new" name="new_password" required
             autocomplete="new-password" minlength="{MINIMUM_PASSWORD_LENGTH}"
             aria-describedby="pw-new-h">
      <span class="hint" id="pw-new-h">
        At least {MINIMUM_PASSWORD_LENGTH} characters. Length is what makes a
        password hard to guess; there is no rule about symbols.
      </span>
    </div>
    <div class="field">
      <label for="pw-confirm">Repeat it</label>
      <input type="password" id="pw-confirm" name="confirm_password" required
             autocomplete="new-password">
    </div>
  </div>
  <button class="btn" type="submit">Change password</button>
</form>
"""
    return identity + signout + form


@router.get("/settings", response_class=HTMLResponse)
def settings_screen(
    request: Request, pw: str = "", pwok: str = "", error: str = "", done: str = ""
) -> str:
    """Configuration as it is actually resolved, not as the file says.

    Read-only, and that is the design. Every value here either changes computed
    output — in which case editing it from a web form would silently invalidate
    stored analytics — or is a secret that belongs in `.env`. So the screen's job
    is to answer "what is this process actually running with", which is the
    question that matters when a number looks wrong.
    """
    ok, detail = _db_state()
    conv = settings.conventions
    banner = ""
    if pw or error:
        banner = d.callout(esc(pw or error), tone="crit", icon_name="alert", alert=True)
    elif pwok or done:
        banner = d.callout(esc(pwok or done), icon_name="check")

    def kv(rows: list[tuple[str, str]]) -> str:
        return d.table(
            "",
            "".join(f"<tr><th>{esc(k)}</th><td>{v}</td></tr>" for k, v in rows),
            kv=True,
        )

    conventions = kv(
        [
            ("Engine version", f'<span class="mono">{esc(ENGINE_VERSION)}</span>'),
            ("Return basis", f'<span class="mono">{esc(d.humanize(conv.return_basis))}</span>'),
            ("Trading days / year", f'<span class="mono">{conv.trading_days_per_year}</span>'),
            (
                "Risk-free tenor",
                f'<span class="mono">{esc(d.humanize(conv.risk_free_tenor))} treasury</span>',
            ),
            (
                "Rate interpolation",
                f'<span class="mono">{esc(conv.risk_free_interpolation)}</span>'
                ' <span class="note" style="display:inline;margin:0">monthly observations held'
                " constant across each month's trading days</span>",
            ),
        ]
    )

    # The database URL carries a password. Split it so the host and database are
    # visible — which is what you check — and the credentials are not.
    url = settings.database_url or ""
    if "@" in url:
        shown = url.split("@", 1)[1]
        db_display = f'<span class="mono">…@{esc(shown)}</span>'
    elif url:
        db_display = f'<span class="mono">{esc(url)}</span>'
    else:
        db_display = '<span class="chip neg">not set</span>'

    connections = kv(
        [
            (
                "Database",
                (
                    f'<span class="chip pos"><span class="dot"></span>connected</span> '
                    if ok
                    else f'<span class="chip neg"><span class="dot bad"></span>unreachable</span> '
                )
                + db_display
                + (
                    # The driver's own message names the host, the port and the
                    # role it was refused as. That is exactly what an operator
                    # needs to tell "wrong password" from "not running", and
                    # exactly what a viewer has no use for. Shown to whoever can
                    # act on it; everyone else is told the state and who to ask.
                    ""
                    if ok
                    else (
                        f'<p class="note" style="margin-top:var(--s-2)"><code>{esc(detail)}</code></p>'
                        if _may_manage(request)
                        else '<p class="note" style="margin-top:var(--s-2)">The database is '
                        "unreachable. A workspace administrator can see why.</p>"
                    )
                ),
            ),
            ("Market-data API key", _mask(settings.uw_api_key)),
            ("Market-data base URL", f'<span class="mono">{esc(settings.uw_base_url)}</span>'),
            (
                "TLS trust store",
                f'<span class="mono">{"operating system" if settings.use_os_truststore else "certifi"}</span>'
                ' <span class="note" style="display:inline;margin:0">verification is never'
                " disabled</span>",
            ),
        ]
    )

    # The host's own particulars — where this process lives on disk, which
    # process it is, what it is running on — are shown only to a caller who can
    # manage the workspace.
    #
    # Not because any of it is secret: none of it is, and an operator debugging a
    # wrong number needs all of it. It is that `/settings` is `AUTHENTICATED`,
    # which is the *lowest* bar this application has — every member of every
    # workspace, including a viewer who may not so much as edit a holding. The
    # data directory is the sharpest of them: it is the folder holding every
    # tenant's Bloomberg master workbook, and on the filesystem those files are
    # separated by ACLs rather than by row-level security. No route serves them
    # and no path is user-supplied, so naming the folder is not itself a way in —
    # it is the map somebody would want if they ever found one.
    #
    # Everything above this line — the conventions, the database verdict, the
    # masked vendor key — stays visible to everyone, because that is the half
    # that explains a number on a screen.
    privileged = _may_manage(request)
    runtime_rows = [
        ("Python", f'<span class="mono">{esc(sys.version.split()[0])}</span>'),
    ]
    if privileged:
        runtime_rows += [
            ("Platform", f'<span class="mono">{esc(platform.platform())}</span>'),
            ("Process ID", f'<span class="mono">{os.getpid()}</span>'),
            ("Repository root", f'<span class="mono">{esc(REPO_ROOT)}</span>'),
            ("Data directory", f'<span class="mono">{esc(settings.data_dir)}</span>'),
        ]
    runtime_rows.append(
        (
            "Served by",
            '<span class="mono">uvicorn &rarr; ramos.api.app:app</span>'
            ' <span class="note" style="display:inline;margin:0">a normal ASGI server;'
            " no wrapper, no build step</span>",
        )
    )
    if not privileged:
        runtime_rows.append(
            (
                "Host detail",
                '<span class="note" style="display:inline;margin:0">The platform, '
                "process id and filesystem paths are shown to workspace "
                "administrators.</span>",
            )
        )
    runtime = kv(runtime_rows)

    body = f"""
{d.page_head(
    "Settings",
    sub="What this process is actually running with.",
    strip=d.state_strip([("engine", esc(ENGINE_VERSION)),
                        ("db", "connected" if ok else "unreachable")]),
)}
{banner}

<div class="setting-group">
{d.section(
    conventions,
    heading="Analytic conventions",
    meta="read-only",
    note="Set by environment rather than by a form, because each of these changes "
         "computed output. They are stamped onto every stored result, so altering one "
         "invalidates cached analytics by design rather than silently serving numbers "
         "produced under the old assumption.",
)}
</div>

<div class="setting-group">
{d.section(
    connections,
    heading="Connections",
    note="Secrets live in <code>.env</code>, which is not committed. "
         "<code>.env.example</code> documents what is required.",
)}
</div>

<div class="setting-group">
{d.section(
    _account_panel(request),
    heading="Your account",
    note="Changing your password signs out every other session you have open.",
)}
</div>

<div class="setting-group">
{d.section(
    currency.settings_panel(request),
    heading="Currency",
    note="A portfolio reports in its base currency. Holdings that trade in another "
         "need a stored rate for every day in the window — this deployment's "
         "market-data provider publishes none, so rates are entered here.",
)}
</div>

<div class="setting-group">
{d.section(runtime, heading="Runtime")}
</div>
"""
    return d.page(body, title=f"Settings / {d.APP_NAME}", section="platform",
                  health=d.health_chip(ok, detail))

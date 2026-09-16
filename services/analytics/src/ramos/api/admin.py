"""Workspace administration: people, API keys, and the audit log.

Three screens, all behind a permission the route inventory declares and the
middleware enforces. Nothing on these pages is protected by not being linked to —
the account menu hides the links a role does not carry, and that hiding is a
courtesy rather than a control (§31). Typing the path as a viewer gets a 403 from
the middleware before this module is reached.

The one piece of real interaction design here is the API key flow. A key is shown
once, in full, on the page that created it, and never again — because the only
alternative is storing something recoverable, which is the thing that makes a
leaked database into leaked credentials.
"""

from __future__ import annotations

import logging
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ramos.api import design as d
from ramos.api.design import esc, icon
from ramos.api.security import client_ip_of, csrf_for, request_id_of, require_principal
from ramos.db import platform as store
from ramos.db.engine import DatabaseNotConfigured, session, unscoped_session
from ramos.deliverables.format import stamp
from ramos.pipeline import auth
from ramos.platform import credentials
from ramos.platform.mfa import MfaStatus
from ramos.platform.policy import (
    can_change_membership,
    can_change_status,
    can_grant_role,
    can_remove_member,
    can_reset_password,
    outranks,
)
from ramos.platform.types import (
    MembershipStatus,
    Permission,
    Principal,
    Role,
    Scope,
)

log = logging.getLogger(__name__)
router = APIRouter(tags=["admin"])


def _back(
    path: str, message: str, *, ok: bool = True, field: str = "", **keep: str
) -> RedirectResponse:
    """Back to the screen, carrying the message, the field it names, and the input.

    `field` is what turns a banner into an error identified at the control; `keep`
    is what stops a refusal from emptying the form.
    """
    query = [f"{'done' if ok else 'error'}={quote(message)}"]
    if field:
        query.append(f"field={quote(field)}")
    query += [f"{k}={quote(v)}" for k, v in keep.items() if v]
    return RedirectResponse(f"{path}?{'&'.join(query)}", status_code=303)


def _banner(error: str, done: str) -> str:
    if error:
        return d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
    if done:
        return d.callout(esc(done), icon_name="check")
    return ""


def _hidden_csrf(request: Request) -> str:
    return f'<input type="hidden" name="csrf_token" value="{esc(csrf_for(request))}">'


def _grid(headers: list[str], rows: list[list[str]], *, caption: str, **kw) -> str:
    """Build a table from cell lists.

    `design.table` takes prebuilt `<tr>` markup, which every other screen assembles
    inline. These four tables are plain enough that a local helper reads better
    than four comprehensions, and it keeps the `scope`/`caption` handling in the
    primitive where it belongs.
    """
    head = "<tr>" + "".join(f"<th>{h}</th>" for h in headers) + "</tr>"
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return d.table(head, body, caption=caption, **kw)


# ------------------------------------------------------------------- people


@router.get("/admin/users", response_class=HTMLResponse)
def users_screen(
    request: Request,
    error: str = "",
    done: str = "",
    field: str = "",
    email: str = "",
    name: str = "",
    role: str = "",
) -> Response:
    who = require_principal(request)
    try:
        with unscoped_session() as conn:
            members = store.members_of(conn, who.tenant_id)
            # ONE QUERY FOR THE WHOLE LIST, and inside this block because the
            # connection closes with it. Asking per row is how a five-hundred
            # member workspace becomes five hundred round trips; an id missing
            # from the result is simply not enrolled, which is what an absent
            # row means.
            mfa_states = store.mfa_status_for(conn, [u.id for u, _r, _s in members])
    except DatabaseNotConfigured as exc:
        return HTMLResponse(
            d.database_down(str(exc), title="People", section_key="settings")
        )

    rows = []
    removable = 0
    # `member_role`, not `role`: the query parameter of that name carries what the
    # person had selected when the form was refused, and a loop variable sharing it
    # would hand the last member's role back to the form instead.
    for user, member_role, status in members:
        is_self = user.id == who.user_id
        may_remove = _removable(who, user, member_role, is_self)
        if may_remove:
            removable += 1
        rows.append(
            [
                _select_cell(user, may_remove),
                (
                    f'<b>{esc(user.display)}</b>'
                    + (' <span class="chip bare">you</span>' if is_self else "")
                    + f'<br><span class="muted">{esc(user.email)}</span>'
                ),
                f'<span class="chip bare role-{esc(member_role.value)}">'
                f"{esc(member_role.label)}</span>",
                _status_pill(user.is_enabled, status),
                _mfa_pill(mfa_states.get(user.id, MfaStatus.NOT_ENROLLED)),
                esc(stamp(user.last_login_at)) if user.last_login_at else "—",
                _row_actions(request, who, user, member_role, status, is_self),
            ]
        )

    table = _grid(
        [
            # The column header is a real label for the checkboxes beneath it,
            # visually hidden because a word here would crowd a 3ch column.
            '<span class="sr-only">Select</span>',
            "Person",
            "Role",
            "Status",
            "Two-factor",
            "Last signed in",
            "Actions",
        ],
        rows,
        caption=f"People in {esc(who.tenant.name)}",
    )

    body = d.page_head(
        "People",
        sub=(
            f"Everyone with access to {esc(who.tenant.name)}. Roles decide what "
            "each person may do; the server checks every one of them on every "
            "request, whatever the screen shows."
        ),
    )
    body += _banner(error, done)
    # ONE FORM AROUND THE TABLE. The per-row controls are their own forms inside
    # the cells and HTML forms cannot nest, so the checkboxes are associated with
    # this one by the `form=` attribute instead -- standard HTML, no script, and
    # it keeps the existing row actions exactly as they were.
    body += d.section(
        _bulk_form(request, removable) + table,
        heading="Members",
    )
    body += d.section(
        # The refusal is echoed back onto the field it names, and everything typed
        # comes back with it. A form that empties itself on a validation failure
        # makes the second attempt as much work as the first.
        _invite_form(
            request,
            who,
            problem=(field, error) if field else ("", ""),
            values={"email": email, "name": name, "role": role},
        ),
        heading="Add someone",
    )
    body += d.section(_role_reference(), heading="What the roles mean")
    return HTMLResponse(
        d.page(body, title="People · Ramos", section="settings", crumb="People")
    )


def _select_cell(user, may_remove: bool) -> str:
    """The checkbox, or nothing at all for a row that cannot be removed.

    `form="bulk-remove"` binds the control to the form rendered above the table
    without nesting it inside the per-row forms, which HTML forbids. The label is
    screen-reader-only and names the person, so a checkbox column does not
    announce itself thirty times as "checkbox".
    """
    if not may_remove:
        return ""
    return (
        f'<input type="checkbox" form="bulk-remove" name="user" '
        f'value="{esc(user.id)}" id="sel-{esc(user.id)}" '
        f'class="bulk-select" data-bulk-select>'
        f'<label class="sr-only" for="sel-{esc(user.id)}">'
        f"Select {esc(user.display)} for removal</label>"
    )


#: How many people one explicit checkbox submission may name.
#:
#: THIS EXISTS BECAUSE OF A REAL PRODUCTION FAILURE, and the number is chosen
#: against a limit in Starlette rather than against a taste about list length.
#: A urlencoded body is parsed by `FormParser`, whose `max_fields` is 1000 and
#: whose `on_field_end` raises `MultiPartException` on the 1001st field; the
#: request then becomes `{"detail": "Too many fields. Maximum number of fields
#: is 1000."}` before this module's handler runs at all. One checkbox per member
#: means the request grows with the workspace, so a tenant with a thousand test
#: accounts could not use the very feature built to clean it up.
#:
#: THAT LIMIT IS DELIBERATE DoS HARDENING AND IS NOT RAISED. The answer is that
#: "remove everybody eligible" stops being a list: `mode=all` sends three fields
#: whatever the tenant's size, and the server derives the set. An explicit
#: selection stays a list -- it has to, since it names particular people -- and
#: is bounded well under the parser's ceiling so it can never approach it.
MAX_SELECTED = 200


def _bulk_form(request: Request, removable: int) -> str:
    """Two submits, and they are two different operations rather than two doses.

    `Remove selected users` posts the ticked boxes: one field each, bounded by
    MAX_SELECTED, for naming particular people.

    `Remove all N eligible users` posts `mode=all` and NOTHING ELSE that grows
    -- three fields at any tenant size. The server recomputes the set from the
    authenticated tenant, so the browser never states who "all" is and cannot
    widen it by editing the page.

    NO SELECTION IS PRE-TICKED and neither button is a bare "delete everything":
    both land on a server-rendered confirmation first, and the all-form's
    confirmation names a count the server computed for itself.

    `Select all removable users` is a progressive enhancement -- `app.js` binds
    it, and with scripting off it simply is not drawn, leaving the individual
    checkboxes working and the all-form, which needs no script at all, as the
    way to act on more people than anybody would tick by hand.
    """
    if not removable:
        return ""
    capped = (
        f'<span class="muted">Ticking boxes is for up to {MAX_SELECTED} people; '
        f"use the button on the right for all {removable}.</span>"
        if removable > MAX_SELECTED
        else ""
    )
    return f"""
<form method="post" action="/admin/users/remove-selected" id="bulk-remove"
      class="bulk-bar">
  {_hidden_csrf(request)}
  <input type="hidden" name="mode" value="selected">
  <div class="bulk-all" data-bulk-all hidden>
    <input type="checkbox" id="bulk-select-all" data-bulk-toggle
           data-bulk-max="{MAX_SELECTED}">
    <label for="bulk-select-all">Select all removable users</label>
  </div>
  <span class="muted">{removable} of the people below can be removed by you.</span>
  {capped}
  <button class="btn danger" type="submit">Remove selected users</button>
</form>
<form method="post" action="/admin/users/remove-selected" class="bulk-bar">
  {_hidden_csrf(request)}
  <input type="hidden" name="mode" value="all">
  <span class="muted">Or remove everyone you are allowed to remove, in one
    step \u2014 this request stays the same size whatever the workspace
    holds.</span>
  <button class="btn danger" type="submit">Remove all {removable} eligible users</button>
</form>
"""


def _mfa_pill(status: MfaStatus) -> str:
    """Whether this person has a working second factor. THE STATUS, AND NOTHING ELSE.

    An administrator sees one word. They cannot see the secret, the QR, the
    current code or a recovery code -- none of those is reachable from any
    administrative screen, and the secret is not even decrypted to render this:
    `mfa_status_for` reads the status column and never touches the ciphertext.

    `pending` is shown as "Setup required" rather than as a state of its own,
    because that is what it means operationally: a secret was generated and
    never proved, so the account is exactly as unprotected as one with no row at
    all. Giving it its own word would suggest a middle state that authenticates
    something, and it does not.
    """
    if status is MfaStatus.ACTIVE:
        return '<span class="chip ok">Enabled</span>'
    return '<span class="chip warn">Setup required</span>'


def _status_pill(enabled: bool, status: MembershipStatus) -> str:
    """Status shown as a word, not only as a colour (§97, WCAG 1.4.1)."""
    if not enabled:
        return '<span class="chip neg"><span class="dot bad"></span>Disabled</span>'
    if status is MembershipStatus.SUSPENDED:
        return '<span class="chip warn"><span class="dot"></span>Suspended</span>'
    return '<span class="chip bare"><span class="dot"></span>Active</span>'


def _row_actions(
    request: Request,
    who: Principal,
    user,
    role: Role,
    status: MembershipStatus,
    is_self: bool,
) -> str:
    if is_self:
        # Self-service role changes are refused by the policy; not offering them
        # is the honest presentation of that.
        return '<span class="muted">—</span>'

    if not outranks(who, role).allowed:
        # Somebody senior to the viewer of this page. The server refuses the change
        # either way; showing no control is the honest rendering of that, and the
        # protection is the policy rather than the missing button (§31).
        return '<span class="muted">—</span>'

    options = "".join(
        f'<option value="{r.value}"{" selected" if r is role else ""}>{esc(r.label)}</option>'
        for r in (Role.VIEWER, Role.MEMBER, Role.ADMIN, Role.OWNER)
        if can_grant_role(who, r).allowed
    )
    suspend = "Restore" if status is MembershipStatus.SUSPENDED else "Suspend"
    return f"""
<div class="row-actions">
  <form method="post" action="/admin/users/role" class="inline-form">
    {_hidden_csrf(request)}
    <input type="hidden" name="user" value="{esc(user.id)}">
    <label class="sr-only" for="role-{esc(user.id)}">Role for {esc(user.display)}</label>
    <select id="role-{esc(user.id)}" name="role">{options}</select>
    <button class="btn" type="submit">Set role</button>
  </form>
  <form method="post" action="/admin/users/status" class="inline-form">
    {_hidden_csrf(request)}
    <input type="hidden" name="user" value="{esc(user.id)}">
    <input type="hidden" name="action" value="{esc(suspend.lower())}">
    <button class="btn ghost" type="submit">{esc(suspend)}</button>
  </form>
  <form method="post" action="/admin/users/password" class="inline-form">
    {_hidden_csrf(request)}
    <input type="hidden" name="user" value="{esc(user.id)}">
    <label class="sr-only" for="pw-{esc(user.id)}">
      New password for {esc(user.display)}
    </label>
    <input type="password" id="pw-{esc(user.id)}" name="password"
           placeholder="New password" autocomplete="new-password"
           minlength="{credentials.MINIMUM_PASSWORD_LENGTH}" required>
    <button class="btn ghost" type="submit">Reset password</button>
  </form>
  <form method="post" action="/admin/users/mfa/reset" class="inline-form">
    {_hidden_csrf(request)}
    <input type="hidden" name="user" value="{esc(user.id)}">
    <button class="btn ghost" type="submit"
            title="Remove this person's authenticator. They set up a new one on their next sign-in.">
      Reset 2FA
    </button>
  </form>
  <form method="post" action="/admin/users/remove" class="inline-form">
    {_hidden_csrf(request)}
    <input type="hidden" name="user" value="{esc(user.id)}">
    <button class="btn danger" type="submit">Remove</button>
  </form>
</div>
"""


def _removable(who: Principal, user, role: Role, is_self: bool) -> bool:
    """Whether this row may be selected for removal.

    THE SAME TWO CONDITIONS `_row_actions` ALREADY USES, and deliberately not a
    third opinion: never yourself, never somebody senior to you. Reading them
    from one helper is what keeps the checkbox column and the per-row controls
    from drifting apart and telling an operator two different stories.

    THIS IS PRESENTATION, NOT PROTECTION. `can_remove_member` is consulted again
    on the server for every submitted id, so an unticked box is a courtesy and a
    forged one is refused (section 31). The last-owner guard is not repeated
    here on purpose -- it depends on how many owners remain after a selection,
    which is a question only the server can answer about the whole list.
    """
    return not is_self and outranks(who, role).allowed


def _invite_form(
    request: Request,
    who: Principal,
    *,
    problem: tuple[str, str] = ("", ""),
    values: dict[str, str] | None = None,
) -> str:
    """Create an account directly.

    No email invitation: this application sends no mail and has no queue to send
    it from, so a flow that pretends to would be a button that silently does
    nothing (§95). An admin sets an initial password and hands it over; the person
    changes it from Settings.
    """
    kept = values or {}
    chosen_role = kept.get("role") or Role.MEMBER.value
    options = "".join(
        f'<option value="{r.value}"{" selected" if r.value == chosen_role else ""}>'
        f"{esc(r.label)}</option>"
        for r in (Role.VIEWER, Role.MEMBER, Role.ADMIN, Role.OWNER)
        if can_grant_role(who, r).allowed
    )
    named, message = problem
    email_attrs, email_note = d.field_error("nu-email", message if named == "email" else "")
    pw_attrs, pw_note = d.field_error("nu-pw", message if named == "password" else "")
    role_attrs, role_note = d.field_error("nu-role", message if named == "role" else "")
    return f"""
<form method="post" action="/admin/users" class="stack">
  {_hidden_csrf(request)}
  <div class="field-row">
    <div class="field">
      <label for="nu-email">Email</label>
      <input type="email" id="nu-email" name="email" required
             value="{esc(kept.get("email", ""))}"
             autocomplete="off" aria-describedby="nu-email-h"{email_attrs}>
      <span class="hint" id="nu-email-h">Their sign-in address.</span>
      {email_note}
    </div>
    <div class="field">
      <label for="nu-name">Name</label>
      <input type="text" id="nu-name" name="name" autocomplete="off"
             value="{esc(kept.get("name", ""))}">
    </div>
    <div class="field">
      <label for="nu-role">Role</label>
      <select id="nu-role" name="role"{role_attrs}>{options}</select>
      {role_note}
    </div>
  </div>
  <div class="field">
    <label for="nu-pw">Initial password</label>
    <input type="password" id="nu-pw" name="password" required
           autocomplete="new-password" minlength="{credentials.MINIMUM_PASSWORD_LENGTH}"
           aria-describedby="nu-pw-h"{pw_attrs}>
    <span class="hint" id="nu-pw-h">
      At least {credentials.MINIMUM_PASSWORD_LENGTH} characters. Give it to them
      over something other than email, and ask them to change it from Settings.
      There is no reset link — this application sends no mail.
    </span>
    {pw_note}
  </div>
  <button class="btn primary" type="submit">{icon("plus")} Create account</button>
</form>
"""


def _role_reference() -> str:
    from ramos.platform.types import ROLE_PERMISSIONS

    rows = []
    for role in (Role.VIEWER, Role.MEMBER, Role.ADMIN, Role.OWNER):
        granted = sorted(p.value for p in ROLE_PERMISSIONS[role])
        rows.append(
            [
                f'<span class="chip bare role-{role.value}">{esc(role.label)}</span>',
                esc(role.describes),
                f'<span class="muted">{len(granted)}</span>',
            ]
        )
    return _grid(
        ["Role", "What it allows", "Permissions"],
        rows,
        caption="Roles and what each one carries",
    )


@router.post("/admin/users")
def create_account(
    request: Request,
    email: str = Form(""),
    name: str = Form(""),
    role: str = Form("member"),
    password: str = Form(""),
) -> Response:
    who = require_principal(request)
    try:
        wanted = Role(role)
    except ValueError:
        return _back("/admin/users", "That is not a role.", ok=False)

    verdict = can_grant_role(who, wanted)
    if not verdict.allowed:
        _audit(who, "user.create", "denied", request, detail={"why": verdict.code})
        return _back(
            "/admin/users", verdict.public, ok=False, field="role",
            email=email, name=name,
        )

    try:
        hashed = credentials.hash_password(password)
    except credentials.WeakPassword as exc:
        # The password itself is never echoed back — the whole point of it.
        return _back(
            "/admin/users", str(exc), ok=False, field="password",
            email=email, name=name, role=role,
        )
    finally:
        # Same correction as `reset_password`: the plaintext stops existing
        # before anything below can raise into a `log.exception`, rather than
        # relying on a belief about which frames a traceback can reach.
        password = ""  # noqa: F841 - deliberately clearing the frame

    try:
        with unscoped_session() as conn:
            existing = store.user_by_email(conn, email)
            if existing is not None:
                # An address that already has an account elsewhere is added to this
                # workspace rather than duplicated — but its password is *not*
                # reset, because an admin here has no business changing a
                # credential that also opens another workspace.
                if store.membership(conn, existing.id, who.tenant_id) is not None:
                    return _back(
                        "/admin/users",
                        "They are already in this workspace.",
                        ok=False,
                        field="email",
                        name=name,
                        role=role,
                    )
                store.upsert_membership(
                    conn,
                    tenant_id=who.tenant_id,
                    user_id=existing.id,
                    role=wanted,
                    status=MembershipStatus.ACTIVE,
                )
                store.record_audit(
                    conn,
                    action="user.membership.add",
                    result="allowed",
                    tenant_id=who.tenant_id,
                    user_id=who.user_id,
                    resource_type="user",
                    resource_id=existing.id,
                    client_ip=client_ip_of(request),
                    request_id=request_id_of(request),
                    detail={"email": existing.email, "role": wanted.value},
                )
                return _back(
                    "/admin/users",
                    f"{existing.email} added as {wanted.label}. "
                    "They keep the password they already had.",
                )

            created = store.create_user(
                conn, email=email, name=name or None, password_hash=hashed
            )
            store.upsert_membership(
                conn,
                tenant_id=who.tenant_id,
                user_id=created.id,
                role=wanted,
                status=MembershipStatus.ACTIVE,
            )
            store.record_audit(
                conn,
                action="user.create",
                result="allowed",
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                resource_type="user",
                resource_id=created.id,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                detail={"email": created.email, "role": wanted.value},
            )
    except DatabaseNotConfigured:
        return _back("/admin/users", "The database is unreachable.", ok=False)
    except Exception:  # noqa: BLE001
        rid = request_id_of(request)
        log.exception("account creation failed [%s]", rid)
        return _back("/admin/users", f"Could not create that account. Reference {rid}.",
                     ok=False)

    return _back("/admin/users", f"{email} can now sign in as {wanted.label}.")


@router.post("/admin/users/role")
def set_role(request: Request, user: str = Form(""), role: str = Form("")) -> Response:
    who = require_principal(request)
    try:
        wanted = Role(role)
    except ValueError:
        return _back("/admin/users", "That is not a role.", ok=False)

    try:
        with unscoped_session() as conn:
            # Locked, so the role this decision is authorized against cannot
            # change between the check and the write. See `db.platform.membership`.
            current = store.membership(conn, user, who.tenant_id, for_update=True)
            if current is None:
                # Not "no such user" — a user id from another workspace and a
                # user id that does not exist give the same answer (§19).
                return _back("/admin/users", "Not found.", ok=False)

            # How many owners would remain if this change went through. Demoting
            # the last one leaves a workspace nobody can administer.
            remaining = store.owner_count(
                conn,
                who.tenant_id,
                excluding_user=user if current.role is Role.OWNER else None,
            )
            if current.role is Role.OWNER and wanted is not Role.OWNER:
                remaining_after = remaining
            else:
                remaining_after = max(remaining, 1)

            verdict = can_change_membership(
                who,
                user,
                wanted,
                current_role=current.role,
                owners_remaining=remaining_after,
            )
            if not verdict.allowed:
                store.record_audit(
                    conn,
                    action="user.role.change",
                    result="denied",
                    tenant_id=who.tenant_id,
                    user_id=who.user_id,
                    resource_type="user",
                    resource_id=user,
                    client_ip=client_ip_of(request),
                    request_id=request_id_of(request),
                    detail={"why": verdict.code, "attempted": wanted.value},
                )
                return _back("/admin/users", verdict.public, ok=False)

            store.upsert_membership(
                conn,
                tenant_id=who.tenant_id,
                user_id=user,
                role=wanted,
                status=current.status,
            )
            store.record_audit(
                conn,
                action="user.role.change",
                result="allowed",
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                resource_type="user",
                resource_id=user,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                detail={"from": current.role.value, "to": wanted.value},
            )
    except DatabaseNotConfigured:
        return _back("/admin/users", "The database is unreachable.", ok=False)

    return _back("/admin/users", f"Role set to {wanted.label}.")


@router.post("/admin/users/status")
def set_status(request: Request, user: str = Form(""), action: str = Form("")) -> Response:
    who = require_principal(request)
    if user == who.user_id:
        return _back("/admin/users", "You cannot suspend your own access.", ok=False)

    suspending = action == "suspend"
    try:
        with unscoped_session() as conn:
            current = store.membership(conn, user, who.tenant_id, for_update=True)
            if current is None:
                return _back("/admin/users", "Not found.", ok=False)

            verdict = can_change_status(
                who,
                user,
                current_role=current.role,
                suspending=suspending,
                owners_remaining=store.owner_count(
                    conn, who.tenant_id, excluding_user=user
                ),
            )
            if not verdict.allowed:
                store.record_audit(
                    conn,
                    action="user.status.change",
                    result="denied",
                    tenant_id=who.tenant_id,
                    user_id=who.user_id,
                    resource_type="user",
                    resource_id=user,
                    client_ip=client_ip_of(request),
                    request_id=request_id_of(request),
                    detail={"why": verdict.code, "target_role": current.role.value},
                )
                return _back("/admin/users", verdict.public, ok=False)

            store.upsert_membership(
                conn,
                tenant_id=who.tenant_id,
                user_id=user,
                role=current.role,
                status=MembershipStatus.SUSPENDED
                if suspending
                else MembershipStatus.ACTIVE,
            )
            revoked = 0
            if suspending:
                # Suspension has to bind now. Their live sessions would otherwise
                # keep working until they happened to expire, which is scheduling
                # a revocation rather than performing one.
                revoked = store.revoke_user_sessions(conn, user)
            store.record_audit(
                conn,
                action="user.status.change",
                result="allowed",
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                resource_type="user",
                resource_id=user,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                detail={
                    "to": "suspended" if suspending else "active",
                    "sessions_revoked": revoked,
                },
            )
    except DatabaseNotConfigured:
        return _back("/admin/users", "The database is unreachable.", ok=False)

    return _back(
        "/admin/users",
        "Access suspended and open sessions signed out."
        if suspending
        else "Access restored.",
    )


# --------------------------------------------------------------- removal
#
# REMOVAL TAKES AWAY A MEMBERSHIP, NOT AN IDENTITY, and the whole design follows
# from one fact about the schema: `app_user` is the parent of three ON DELETE
# CASCADE foreign keys that have nothing to do with access control --
# `activity_event`, `transition_plan` and `goal_plan`. Deleting the user row to
# tidy a member list would take a workspace's history and two kinds of
# deliverable with it, silently, and `portfolio` does not reference a user at
# all so nothing would be gained even in the case people expect.
#
# So `remove_membership` deletes one `tenant_membership` row. The person keeps
# their identity, their memberships in other workspaces, and every audit row,
# activity row and deliverable they ever produced. `audit_event.user_id`
# carries no foreign key precisely so the trail outlives the membership.


def _removal_targets(
    conn, who: Principal, ids: list[str]
) -> tuple[list[tuple[str, str, Role]], str]:
    """Validate every requested target. Returns (targets, refusal).

    ALL-OR-NOTHING, AND VALIDATED BEFORE ANYTHING IS WRITTEN. The caller runs
    this first and only mutates if the refusal is empty, so an invalid or
    protected id in a list of three hundred stops the operation rather than
    leaving a partially-removed workspace. No write has happened at the point a
    refusal is returned, so there is nothing to undo -- atomicity here is by
    construction rather than by rolling back work already done.
    """
    seen: set[str] = set()
    targets: list[tuple[str, str, Role]] = []
    for raw_id in ids:
        target = raw_id.strip()
        if not target:
            continue
        # DUPLICATES COLLAPSE. A repeated id is not an error -- a browser can
        # submit one by accident -- but it must not be processed twice, or the
        # count shown to the operator disagrees with what happened.
        if target in seen:
            continue
        seen.add(target)

        # SHAPE FIRST, DATABASE SECOND. These columns are `uuid`, so handing
        # Postgres "not-a-uuid" raises rather than returning no rows -- and the
        # request then surfaces as a generic 404 from the error handler, which
        # tells the operator nothing and looks like a missing route. Parsing the
        # id here turns a malformed submission into the same ordinary refusal as
        # an unknown one, and keeps a bad entry in a list of three hundred from
        # aborting the transaction mid-validation.
        try:
            uuid.UUID(target)
        except ValueError:
            return [], "One of the selected people is not in this workspace."

        # The membership row IS the tenant check. `store.membership` takes the
        # tenant explicitly, so an id from another workspace returns None here
        # and is refused as "not in this workspace" -- it never reaches a write.
        # FOR UPDATE, like every other mutating path on this screen: without it
        # a concurrent promotion could land between this read and the delete.
        current = store.membership(conn, target, who.tenant_id, for_update=True)
        if current is None:
            return [], "One of the selected people is not in this workspace."

        verdict = can_remove_member(
            who,
            target,
            current_role=current.role,
            owners_remaining=store.owner_count(
                conn, who.tenant_id, excluding_user=target
            ),
        )
        if not verdict.allowed:
            return [], verdict.public

        user = store.user_by_id(conn, target)
        targets.append((target, user.display if user else target, current.role))
    return targets, ""


def _eligible_for_all(conn, who: Principal) -> list[tuple[str, str, Role]]:
    """Every membership this actor may remove, computed FROM THE DATABASE.

    THE CLIENT NEVER SAYS WHO "ALL" IS. The tenant comes from `who`, which the
    middleware resolved from the session -- not from a form field, not from a
    header, not from a list the page rendered. A request that says `mode=all`
    expresses an operation; it does not carry its own operands, so there is
    nothing in it to tamper with.

    RECOMPUTED EVERY TIME, on the preview post and again on the executing post,
    inside the executing transaction. The two posts are separate requests
    against a live workspace: somebody can be promoted above the actor, or
    become the last owner, in the seconds between them. The count an operator
    confirms is therefore a statement about the moment they read it, and the set
    that is removed is decided again at the moment of removal.

    SKIPPING, NOT REFUSING, and only here. `_removal_targets` is all-or-nothing
    because the operator named specific people and a silent omission would be a
    lie about what was asked. This path asks for "everybody eligible", so a
    person who stopped being eligible is simply not eligible -- refusing the
    whole operation because one of a thousand rows changed would make the
    feature unusable on exactly the busy workspace it is for. The difference is
    visible in the result: the summary reports what was removed, recounted.
    """
    eligible: list[tuple[str, str, Role]] = []
    for user, role, _status in store.members_of(conn, who.tenant_id):
        if user.id == who.user_id:
            # THE ACTOR IS EXCLUDED BEFORE POLICY IS EVEN ASKED. `outranks` lets
            # peers manage peers, so an owner running this would otherwise reach
            # every other owner AND themselves; can_remove_member does refuse
            # self-removal, but relying on that here would make "all" mean
            # something the operator would have to read the policy to predict.
            continue
        verdict = can_remove_member(
            who,
            user.id,
            current_role=role,
            owners_remaining=store.owner_count(
                conn, who.tenant_id, excluding_user=user.id
            ),
        )
        if verdict.allowed:
            eligible.append((user.id, user.display, role))
    return eligible


def _lock_targets(conn, who: Principal, targets: list[tuple[str, str, Role]]) -> None:
    """Take the same row locks the per-id path takes, for the set.

    `_removal_targets` reads each membership `FOR UPDATE` so a concurrent
    promotion cannot land between the check and the delete. The all-path must
    not be weaker for being larger, so it locks too -- after eligibility is
    decided, over the rows it decided on.
    """
    for target, _display, _role in targets:
        store.membership(conn, target, who.tenant_id, for_update=True)


def _remove_many(conn, who: Principal, targets: list[tuple[str, str, Role]]) -> dict:
    """The set form of `_remove_one`: same three effects, three statements.

    Order matters and is the same as the single path: revoke what must not
    outlive the membership, then delete the membership. Every statement carries
    `tenant_id`, so nothing here can reach another workspace's rows.
    """
    ids = [t for t, _d, _r in targets]
    if not ids:
        return {"removed": 0, "sessions_revoked": 0, "keys_revoked": 0}
    sessions = store.revoke_sessions_for_users_in_tenant(
        conn, tenant_id=who.tenant_id, user_ids=ids
    )
    keys = store.revoke_api_keys_for_users_in_tenant(
        conn, tenant_id=who.tenant_id, user_ids=ids
    )
    removed = store.remove_memberships(
        conn, tenant_id=who.tenant_id, user_ids=ids
    )
    return {"removed": removed, "sessions_revoked": sessions, "keys_revoked": keys}


def _remove_one(conn, who: Principal, request: Request, target: str) -> dict:
    """Delete the membership and clean up what must not survive it."""
    sessions = store.revoke_user_sessions_in_tenant(
        conn, user_id=target, tenant_id=who.tenant_id
    )
    keys = store.revoke_user_api_keys(
        conn, user_id=target, tenant_id=who.tenant_id
    )
    removed = store.remove_membership(conn, tenant_id=who.tenant_id, user_id=target)
    return {"removed": removed, "sessions_revoked": sessions, "keys_revoked": keys}


@router.post("/admin/users/mfa/reset")
def reset_mfa(request: Request, user: str = Form("")) -> Response:
    """Destroy one person's second factor. A DESTRUCTIVE SECURITY OPERATION.

    AUTHORIZED BY THE SAME RULE AS A PASSWORD RESET, and for the same reason
    `can_reset_password` exists: taking away somebody's authenticator is, on the
    next login, the power to make them enrol a new one -- which is account
    takeover by a different route if the actor may not otherwise act on them.
    `outranks` is therefore consulted, so an admin cannot reset an owner's
    factor any more than they can reset an owner's password.

    THE TENANCY BOUNDARY IS THE MEMBERSHIP LOOKUP. `store.membership(conn,
    target, who.tenant_id)` is the tenant check -- an id belonging to another
    workspace has no row and is refused before anything is destroyed. That is
    the same predicate the removal and password-reset paths use, not a second
    authorization system invented for this screen.

    SELF-RESET IS REFUSED, and the reason is worth stating because it looks
    over-cautious. Resetting your own factor from inside an authenticated
    session means a stolen session cookie is enough to replace the second factor
    with the attacker's own -- which is precisely the attack MFA exists to stop,
    performed through the MFA administration screen. Somebody who has lost their
    authenticator uses a recovery code, or asks another administrator.
    """
    who = require_principal(request)
    target = (user or "").strip()
    try:
        uuid.UUID(target)
    except ValueError:
        return _back("/admin/users", "Not found.", ok=False)

    try:
        with unscoped_session() as conn:
            current = store.membership(conn, target, who.tenant_id, for_update=True)
            if current is None:
                return _back("/admin/users", "Not found.", ok=False)

            verdict = can_reset_password(who, target, current_role=current.role)
            if not verdict.allowed:
                store.record_audit(
                    conn,
                    action="user.mfa.reset",
                    result="denied",
                    tenant_id=who.tenant_id,
                    user_id=who.user_id,
                    resource_type="user",
                    resource_id=target,
                    client_ip=client_ip_of(request),
                    request_id=request_id_of(request),
                    detail={"why": verdict.code.value if verdict.code else "denied"},
                )
                return _back("/admin/users", verdict.public, ok=False)

            # Five effects, all inside one transaction: the secret, the recovery
            # codes, the replay state, any open challenge, and the attempt
            # ledger. `reset_mfa` owns the first four.
            auth.reset_mfa(conn, target)

            # And the sessions. Done HERE rather than inside `reset_mfa` because
            # it is the one effect that is about this workspace rather than
            # about the identity: somebody who also belongs to another
            # workspace keeps their session there, exactly as removal does.
            #
            # IT MATTERS THAT THIS HAPPENS AT ALL. Without it, a person whose
            # factor has just been destroyed keeps every live session they had
            # -- so an administrator resetting a compromised account would take
            # away the attacker's ability to log in again while leaving them
            # logged in.
            sessions = store.revoke_user_sessions_in_tenant(
                conn, user_id=target, tenant_id=who.tenant_id
            )

            target_user = store.user_by_id(conn, target)
            store.record_audit(
                conn,
                action="user.mfa.reset",
                result="allowed",
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                resource_type="user",
                resource_id=target,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                # NO SECRET, NO CODE, NO URI. The audit row records that a reset
                # happened and to whom; the material destroyed is not written
                # down anywhere, which is the whole point of destroying it.
                detail={"target_role": current.role.value, "sessions_revoked": sessions},
            )
    except DatabaseNotConfigured:
        return _back("/admin/users", "The database is unreachable.", ok=False)

    display = target_user.display if target_user else "That person"
    return _back(
        "/admin/users",
        f"{display} will set up two-factor authentication again at their next "
        f"sign-in. Their old authenticator no longer works.",
    )


@router.post("/admin/users/remove")
def remove_member(request: Request, user: str = Form("")) -> Response:
    """Remove one person from this workspace."""
    who = require_principal(request)
    try:
        with unscoped_session() as conn:
            targets, refusal = _removal_targets(conn, who, [user])
            if refusal or not targets:
                store.record_audit(
                    conn,
                    action="user.remove",
                    result="denied",
                    tenant_id=who.tenant_id,
                    user_id=who.user_id,
                    resource_type="user",
                    resource_id=user or "(none)",
                    client_ip=client_ip_of(request),
                    request_id=request_id_of(request),
                    detail={"why": refusal or "no target"},
                )
                return _back(
                    "/admin/users", refusal or "Not found.", ok=False
                )

            target, display, role = targets[0]
            counts = _remove_one(conn, who, request, target)
            store.record_audit(
                conn,
                action="user.remove",
                result="allowed",
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                resource_type="user",
                resource_id=target,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                detail={"target_role": role.value, **counts},
            )
    except DatabaseNotConfigured:
        return _back("/admin/users", "The database is unreachable.", ok=False)

    return _back(
        "/admin/users",
        f"{display} was removed from this workspace. Their account and history "
        f"are unchanged.",
    )


@router.post("/admin/users/remove-selected")
async def remove_selected(request: Request) -> Response:
    """Remove several people at once, behind an explicit confirmation.

    TWO POSTS, NOT ONE. The first renders a confirmation naming the exact count;
    the second, carrying `confirm=yes`, performs the removal. The pattern is
    server-rendered rather than a scripted dialog for two reasons: this
    application's pages must work with JavaScript off, and a confirmation the
    server draws is one the server has already validated -- the count an operator
    reads is the count `_removal_targets` accepted, not the number of boxes a
    browser thinks are ticked.

    EVERY ID IS REVALIDATED ON THE SECOND POST. The hidden fields on the
    confirmation are input like any other; nothing is remembered between the two
    requests, and a tampered confirmation form is refused exactly as a tampered
    first submission would be.
    """
    who = require_principal(request)
    form = await request.form()
    mode = (str(form.get("mode", "selected")).strip() or "selected").lower()
    confirm = str(form.get("confirm", ""))

    if mode not in ("selected", "all"):
        return _back("/admin/users", "That is not a removal I understand.", ok=False)

    ids: list[str] = []
    if mode == "selected":
        ids = [str(v) for v in form.getlist("user")]
        if not ids:
            return _back("/admin/users", "Nobody was selected.", ok=False)
        # BOUNDED, AND REFUSED RATHER THAN TRUNCATED. Silently dropping the
        # surplus would remove a different set from the one the operator ticked
        # and report success. The ceiling is this module's, well under the form
        # parser's 1000, so a supported selection can never reach the parser.
        if len(ids) > MAX_SELECTED:
            return _back(
                "/admin/users",
                f"Too many people selected at once ({len(ids)}). Select up to "
                f"{MAX_SELECTED}, or use \u201cRemove all eligible users\u201d, "
                f"which needs no selection.",
                ok=False,
            )

    try:
        with unscoped_session() as conn:
            if mode == "all":
                # Derived here, inside the transaction that will do the work --
                # on the preview post and again on the executing post.
                targets = _eligible_for_all(conn, who)
                refusal = ""
                if targets:
                    _lock_targets(conn, who, targets)
                    # Decided again under the locks: a promotion could have
                    # committed between the read above and the lock.
                    targets = _eligible_for_all(conn, who)
            else:
                targets, refusal = _removal_targets(conn, who, ids)
            if refusal:
                store.record_audit(
                    conn,
                    action="user.remove.bulk",
                    result="denied",
                    tenant_id=who.tenant_id,
                    user_id=who.user_id,
                    resource_type="user",
                    resource_id=f"{len(ids)} selected",
                    client_ip=client_ip_of(request),
                    request_id=request_id_of(request),
                    detail={"why": refusal, "submitted": len(ids), "mode": mode},
                )
                return _back("/admin/users", refusal, ok=False)
            if not targets:
                # For `all` this is not an empty selection but an empty ELIGIBLE
                # SET -- a workspace where the only member the actor could act on
                # is themselves. Saying "nobody was selected" there would be
                # false; nothing was selected because nothing is selectable.
                return _back(
                    "/admin/users",
                    "There is nobody here you can remove."
                    if mode == "all"
                    else "Nobody was selected.",
                    ok=False,
                )

            if confirm != "yes":
                # Nothing has been written. The connection commits an empty
                # transaction on the way out and the operator gets a page.
                return HTMLResponse(_confirm_page(request, who, targets, mode=mode))

            counts = _remove_many(conn, who, targets)

            # ONE audit row for the operation, plus one per person. The summary
            # is what an auditor reads; the per-target rows are what makes each
            # removal individually attributable, which a count alone cannot do.
            for target, _display, role in targets:
                store.record_audit(
                    conn,
                    action="user.remove",
                    result="allowed",
                    tenant_id=who.tenant_id,
                    user_id=who.user_id,
                    resource_type="user",
                    resource_id=target,
                    client_ip=client_ip_of(request),
                    request_id=request_id_of(request),
                    detail={"target_role": role.value, "bulk": True},
                )
            store.record_audit(
                conn,
                action="user.remove.bulk",
                result="allowed",
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                resource_type="user",
                resource_id=f"{len(targets)} removed",
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                detail={"submitted": len(ids), "mode": mode, **counts},
            )
    except DatabaseNotConfigured:
        return _back("/admin/users", "The database is unreachable.", ok=False)

    return _back(
        "/admin/users",
        f"{len(targets)} people were removed from this workspace. Their accounts "
        f"and history are unchanged.",
    )


#: How many people the confirmation lists by name before it stops.
#:
#: A thousand-row confirmation is not a confirmation: nobody reads it, and it is
#: the page an operator is meant to check the COUNT on. The count is always
#: exact and always the server's own.
CONFIRM_PREVIEW_ROWS = 50


def _confirm_page(
    request: Request, who: Principal, targets: list, *, mode: str = "selected"
) -> str:
    """The confirmation. Server-rendered, so it needs no script to be safe.

    THE `all` FORM CARRIES NO IDS. That is the whole point of the second post
    being constant-size as well as the first: re-sending a thousand hidden
    fields to confirm would hit the form parser on the confirming request
    instead of the confirming one, which is the same bug one step later. It
    re-sends `mode=all`, and the server works the set out again.

    The `selected` form still carries its ids, because those ARE the operation
    -- and it is bounded by MAX_SELECTED, so it cannot approach the parser's
    ceiling either.
    """
    shown = targets[:CONFIRM_PREVIEW_ROWS]
    rows = "".join(
        f"<tr><td>{esc(display)}</td>"
        f'<td><span class="chip bare role-{esc(role.value)}">'
        f"{esc(role.label)}</span></td></tr>"
        for _id, display, role in shown
    )
    if len(targets) > len(shown):
        rows += (
            f'<tr><td colspan="2" class="muted">'
            f"and {len(targets) - len(shown)} more</td></tr>"
        )
    hidden = f'<input type="hidden" name="mode" value="{esc(mode)}">'
    if mode == "selected":
        hidden += "".join(
            f'<input type="hidden" name="user" value="{esc(tid)}">'
            for tid, _d, _r in targets
        )
    body = d.page_head(
        "Remove selected people",
        sub=(
            f"This removes {len(targets)} "
            f"{'person' if len(targets) == 1 else 'people'} from "
            f"{esc(who.tenant.name)}."
        ),
    )
    body += d.callout(
        f"Remove {len(targets)} selected "
        f"{'user' if len(targets) == 1 else 'users'} from this workspace? "
        "This cannot be undone from here \u2014 anyone removed would have to be "
        "invited again. Their sign-in accounts, their audit history and anything "
        "they created are kept.",
        tone="crit",
        icon_name="alert",
        alert=True,
    )
    body += d.section(
        d.table(
            "<tr><th>Person</th><th>Role</th></tr>",
            rows,
            caption=f"To be removed from {esc(who.tenant.name)}",
        ),
        heading="Who this affects",
    )
    body += d.section(
        f"""
<form method="post" action="/admin/users/remove-selected" class="inline-form">
  {_hidden_csrf(request)}
  {hidden}
  <input type="hidden" name="confirm" value="yes">
  <button class="btn danger" type="submit">
    Remove {len(targets)} {"user" if len(targets) == 1 else "users"}
  </button>
  <a class="btn ghost" href="/admin/users">Cancel</a>
</form>
""",
        heading="Confirm",
    )
    return d.page(
        body, title="Remove people \u00b7 Ramos", section="settings", crumb="People"
    )


# ----------------------------------------------------------------- API keys


@router.get("/admin/keys", response_class=HTMLResponse)
def keys_screen(request: Request, error: str = "", done: str = "") -> Response:
    """The keys screen. It has NO `secret` parameter, and that is the fix.

    A newly issued key used to travel here as `?secret=...`, on the reasoning
    that it rides the query string exactly once and is stored nowhere
    retrievable. Both halves are true and the conclusion was wrong: a URL is not
    a private channel. It lands in browser history, in the `Referer` of every
    subsequent request the page makes, in Cloudflare's logs, in a reverse
    proxy's access log and in the web server's own -- none of which are places a
    credential is ever deleted from.

    Removing the parameter from the signature rather than merely not linking to
    it is deliberate: with it present, any caller could put a value there and
    have the page render it, and a future `_back("/admin/keys", ..., secret=x)`
    would silently work.

    The secret is now rendered directly into the POST response. See `create_key`.
    """
    who = require_principal(request)
    try:
        # SCOPED, not unscoped, and migration 014 is why. `api_key` now
        # carries a strict `tenant_id = ramos_tenant()` policy, so on an
        # unscoped connection this screen would read no keys, create none and
        # revoke none -- silently, because a policy that matches nothing is
        # not an error. The tenant is the caller's own, and the store
        # functions still pass it in their own predicates: the policy is the
        # backstop, not the filter.
        with session(tenant_id=who.tenant_id) as conn:
            keys = store.list_api_keys(conn, who.tenant_id)
    except DatabaseNotConfigured as exc:
        return HTMLResponse(
            d.database_down(str(exc), title="API keys", section_key="settings")
        )

    return HTMLResponse(_keys_page(request, keys, error=error, done=done))


def _keys_page(
    request: Request,
    keys: list,
    *,
    error: str = "",
    done: str = "",
    secret: str = "",
) -> str:
    """The screen, with an optional one-time secret.

    `secret` is a PARAMETER OF THIS FUNCTION AND OF NOTHING ELSE. It is never a
    query parameter, never a form field and never stored: the only caller that
    passes it is `create_key`, which has the value in a local because it just
    generated it, and which returns this HTML as its own response body.
    """
    body = d.page_head(
        "API keys",
        sub=(
            "Credentials for the public API. A key is scoped to this workspace and "
            "can never reach another one, and it can do no more than the person who "
            "created it — narrowing their role narrows every key they hold."
        ),
    )
    body += _banner(error, done)

    if secret:
        # Shown once, and "once" is now literal rather than conventional: this
        # string exists in one HTTP response body and in no URL, no store, no
        # log and no audit row. Reloading the screen cannot produce it, because
        # the GET route has nowhere to get it from.
        body += d.callout(
            "<b>Copy this now — it is not shown again.</b><br>"
            f'<code class="secret-once">{esc(secret)}</code><br>'
            "Only a hash of it is stored, so it cannot be looked up or re-sent. "
            "Reloading this page will not show it again. If it is lost, revoke "
            "the key and create another.",
            tone="warn",
            icon_name="key",
            alert=True,
        )

    rows = []
    for key in keys:
        live = key["revoked_at"] is None
        rows.append(
            [
                f'<b>{esc(key["name"])}</b><br>'
                f'<span class="muted"><code>{esc(credentials.API_KEY_PREFIX)}'
                f'{esc(key["prefix"])}…</code></span>',
                ", ".join(esc(s) for s in key["scopes"]) or "—",
                esc(key["owner"]),
                esc(stamp(key["last_used_at"])) if key["last_used_at"] else "never",
                '<span class="chip bare"><span class="dot"></span>Active</span>'
                if live
                else '<span class="chip neg"><span class="dot bad"></span>Revoked</span>',
                _revoke_form(request, key["id"]) if live else "",
            ]
        )

    body += d.section(
        _grid(
            ["Key", "Scopes", "Created by", "Last used", "Status", "Actions"],
            rows,
            caption="API keys in this workspace",
        )
        if rows
        else d.callout("No keys yet.", icon_name="info"),
        heading="Keys",
    )
    body += d.section(_key_form(request), heading="Create a key")
    return d.page(
        body, title="API keys · Ramos", section="settings", crumb="API keys"
    )


def _revoke_form(request: Request, key_id: str) -> str:
    return f"""
<form method="post" action="/admin/keys/revoke" class="inline-form">
  {_hidden_csrf(request)}
  <input type="hidden" name="key" value="{esc(key_id)}">
  <button class="btn ghost" type="submit">Revoke</button>
</form>
"""


def _key_form(request: Request) -> str:
    boxes = "".join(
        f"""
    <label class="check">
      <input type="checkbox" name="scopes" value="{s.value}">
      <span><code>{esc(s.value)}</code> — {esc(s.label)}</span>
    </label>"""
        for s in Scope
    )
    return f"""
<form method="post" action="/admin/keys" class="stack">
  {_hidden_csrf(request)}
  <div class="field">
    <label for="nk-name">Name</label>
    <input type="text" id="nk-name" name="name" required autocomplete="off"
           placeholder="Nightly export" aria-describedby="nk-name-h">
    <span class="hint" id="nk-name-h">What this key is for, so it can be told apart later.</span>
  </div>
  <fieldset class="field">
    <legend>Scopes</legend>
    {boxes}
    <span class="hint">
      Read-only, except one. Every scope below grants reads only, so a leaked key
      cannot change a portfolio, generate a report or move money -- with a single
      deliberate exception: `enrichment:sync` writes one thing, an enrichment
      snapshot, and exists for the Bloomberg workstation agent. It is inert unless
      the key's owner is an OWNER, because a key's authority is its scopes
      intersected with its owner's role.
    </span>
  </fieldset>
  <button class="btn primary" type="submit">{icon("key")} Create key</button>
</form>
"""


@router.post("/admin/keys")
async def create_key(request: Request) -> Response:
    who = require_principal(request)
    form = await request.form()
    name = str(form.get("name") or "").strip()
    if not name:
        return _back("/admin/keys", "A key needs a name.", ok=False)

    wanted: list[Scope] = []
    for raw in form.getlist("scopes"):
        try:
            wanted.append(Scope(str(raw)))
        except ValueError:
            return _back("/admin/keys", "Unknown scope.", ok=False)
    if not wanted:
        # A key with no scopes can do nothing. Creating one is always a mistake,
        # and it is a mistake that looks like a working key until it is used.
        return _back("/admin/keys", "Choose at least one scope.", ok=False)

    issued = credentials.issue_api_key()
    try:
        # SCOPED, not unscoped, and migration 014 is why. `api_key` now
        # carries a strict `tenant_id = ramos_tenant()` policy, so on an
        # unscoped connection this screen would read no keys, create none and
        # revoke none -- silently, because a policy that matches nothing is
        # not an error. The tenant is the caller's own, and the store
        # functions still pass it in their own predicates: the policy is the
        # backstop, not the filter.
        with session(tenant_id=who.tenant_id) as conn:
            key_id = store.create_api_key(
                conn,
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                name=name,
                key_prefix=issued.prefix,
                key_hash=issued.hashed,
                scopes=wanted,
            )
            # The audit row records the key's identity and never its secret:
            # `resource_id` is the row id, and `detail` carries the name and the
            # scopes. Nothing here can reconstruct the credential.
            store.record_audit(
                conn,
                action="apikey.create",
                result="allowed",
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                resource_type="api_key",
                resource_id=key_id,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                detail={"name": name, "scopes": [s.value for s in wanted]},
            )
            keys = store.list_api_keys(conn, who.tenant_id)
    except DatabaseNotConfigured:
        return _back("/admin/keys", "The database is unreachable.", ok=False)

    # RENDERED HERE, NOT REDIRECTED TO.
    #
    # This used to be a 303 to `/admin/keys?secret=...`, defended on the grounds
    # that the secret rode the URL exactly once and was stored nowhere
    # retrievable. Both true, and beside the point: a URL is not a private
    # channel. It is written to browser history, sent as the `Referer` of every
    # subsequent request the page makes, and logged by Cloudflare, by any
    # reverse proxy and by the web server -- none of which are places anybody
    # deletes a credential from afterwards.
    #
    # So the POST answers with the page itself. The plaintext exists in exactly
    # one HTTP response body and nowhere else: not in a URL, not in the
    # database (only a SHA-256), not in the audit row, not in a cookie, not in a
    # session, not in a log.
    #
    # NOT a server-side flash keyed by session, which was the other option the
    # brief allowed. That needs somewhere to put the value between two requests,
    # and the only process-local place is module state -- which this package
    # deliberately has none of, and on which the multi-worker safety claim in
    # `docs/deployment-aws.md` rests. A flash dict would be lost whenever the
    # POST and the GET landed on different uvicorn workers, which is a
    # credential that silently vanishes for the user who just created it.
    #
    # The cost, stated: this breaks POST-redirect-GET, so a browser reload
    # re-submits the form. That creates a SECOND key -- visible in the list
    # above, individually revocable, and named the same -- rather than
    # re-revealing the first one's secret, which is the property that matters.
    return HTMLResponse(
        _keys_page(request, keys, done="Key created.", secret=issued.secret),
        status_code=201,
    )


@router.post("/admin/keys/revoke")
def revoke_key(request: Request, key: str = Form("")) -> Response:
    who = require_principal(request)
    try:
        # SCOPED, not unscoped, and migration 014 is why. `api_key` now
        # carries a strict `tenant_id = ramos_tenant()` policy, so on an
        # unscoped connection this screen would read no keys, create none and
        # revoke none -- silently, because a policy that matches nothing is
        # not an error. The tenant is the caller's own, and the store
        # functions still pass it in their own predicates: the policy is the
        # backstop, not the filter.
        with session(tenant_id=who.tenant_id) as conn:
            # Scoped in the UPDATE itself: a key id belonging to another workspace
            # matches nothing and is reported as not found, never as forbidden.
            removed = store.revoke_api_key(conn, key_id=key, tenant_id=who.tenant_id)
            store.record_audit(
                conn,
                action="apikey.revoke",
                result="allowed" if removed else "denied",
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                resource_type="api_key",
                resource_id=key,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
            )
    except DatabaseNotConfigured:
        return _back("/admin/keys", "The database is unreachable.", ok=False)

    return _back(
        "/admin/keys",
        "Key revoked. It stops working immediately." if removed else "Not found.",
        ok=removed,
    )


# ---------------------------------------------------------------- audit log


@router.get("/admin/audit", response_class=HTMLResponse)
def audit_screen(request: Request, action: str = "") -> Response:
    who = require_principal(request)
    try:
        with unscoped_session() as conn:
            actions = store.audit_actions(conn, who.tenant_id)
            events = store.read_audit(
                conn, who.tenant_id, limit=200, action=action or None
            )
    except DatabaseNotConfigured as exc:
        return HTMLResponse(
            d.database_down(str(exc), title="Audit", section_key="settings")
        )

    body = d.page_head(
        "Audit log",
        sub=(
            "Who did what, to which object, and whether it was allowed. Separate "
            "from Activity, which records the analytical work: this records the "
            "security-relevant actions, and it is append-only — the database "
            "refuses an update or a delete on it, including from here."
        ),
    )

    # The `segmented` component rather than a bespoke chip row.
    #
    # The first version marked the active filter with a class that had no CSS rule
    # anywhere and no ARIA at all, so the current filter was invisible to a screen
    # reader and to everybody else. `segmented` already drives both the visual state
    # and the accessible state from `aria-current`, and already meets the 24px
    # target minimum with real spacing — three defects answered by using the
    # component that exists.
    def chip(label: str, href: str, *, current: bool) -> str:
        mark = ' aria-current="true"' if current else ""
        return f'<a href="{esc(href)}"{mark}>{esc(label)}</a>'

    chips = [chip("All", "/admin/audit", current=not action)]
    chips += [
        chip(a, f"/admin/audit?action={quote(a)}", current=action == a) for a in actions
    ]
    body += (
        '<nav class="segmented wrap" aria-label="Filter by action">'
        + "".join(chips)
        + "</nav>"
    )

    if not events:
        body += d.callout(
            "Nothing recorded under that filter."
            if action
            else "Nothing recorded yet.",
            icon_name="info",
        )
        return HTMLResponse(
            d.page(body, title="Audit · Ramos", section="settings", crumb="Audit")
        )

    rows = [
        [
            esc(stamp(e["occurred_at"])),
            esc(e["email"] or f'({e["actor"]})'),
            f'<code>{esc(e["action"])}</code>',
            _result_pill(e["result"]),
            (
                f'{esc(e["resource_type"] or "")} '
                f'<span class="muted">{esc((e["resource_id"] or "")[:40])}</span>'
            ).strip()
            or "—",
            f'<span class="muted">{esc(str(e["detail"] or {})[:120])}</span>',
        ]
        for e in events
    ]
    body += d.section(
        _grid(
            ["When", "Who", "Action", "Result", "Object", "Detail"],
            rows,
            caption="Security audit events, most recent first",
        ),
        heading="Events",
        meta=f"{len(events)} shown",
    )
    return HTMLResponse(
        d.page(body, title="Audit · Ramos", section="settings", crumb="Audit")
    )


def _result_pill(result: str) -> str:
    if result == "allowed":
        return '<span class="chip bare"><span class="dot"></span>allowed</span>'
    if result == "denied":
        return '<span class="chip warn"><span class="dot"></span>denied</span>'
    return '<span class="chip neg"><span class="dot bad"></span>failed</span>'


def _audit(who: Principal, action: str, result: str, request: Request, **kw) -> None:
    try:
        with unscoped_session() as conn:
            store.record_audit(
                conn,
                action=action,
                result=result,
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                **kw,
            )
    except Exception:  # noqa: BLE001
        log.exception("audit write failed for %s", action)


@router.post("/admin/users/password")
def reset_password(
    request: Request, user: str = Form(""), password: str = Form("")
) -> Response:
    """Set a replacement password for somebody else's account.

    THE CLOSED-SYSTEM RECOVERY PATH, and the only one that is not a shell on the
    host. There is no Forgot Password, no emailed link and no self-service
    recovery, deliberately: this application sends no mail, and a reset flow that
    half-works is worse than one honestly absent. So recovery is an
    administrator doing it on purpose, in front of an audit row.

    Four things this route is careful about, in the order they bite:

    * **The plaintext exists only inside this function.** It is hashed
      immediately, never logged, never written to the audit detail, never put in
      the redirect, and never echoed into the form -- `_back` is called without
      it even on the `WeakPassword` path, which is the one place a well-meaning
      "keep the input" would have leaked it into a URL and then into every proxy
      log between here and the browser.
    * **`can_reset_password` is asked before anything is hashed.** A reset is a
      complete account takeover, so an admin who could reset an owner's password
      would *be* an owner with no role change to audit -- escalation by
      credential rather than by permission. `outranks` closes that.
    * **Sessions are revoked in the same transaction as the hash.** A password
      that no longer works while the old session still does is not a reset; it
      is a locked-out user and an attacker who is still signed in.
    * **The audit row records who, whom, where and when, and nothing else.**
      No password, no hash, no length, no prefix.
    """
    who = require_principal(request)

    if user == who.user_id:
        # Refused, and not an oversight -- see `can_reset_password`. The
        # self-service path requires the CURRENT password, which is the only
        # thing standing between a stolen session and a permanent takeover.
        return _back(
            "/admin/users",
            "Change your own password from Settings, which asks for your "
            "current one.",
            ok=False,
        )

    try:
        with unscoped_session() as conn:
            # AUTHORIZE FIRST, HASH SECOND, and both halves of that ordering
            # were review findings.
            #
            # Hashing first spent ~40ms of Argon2id before discovering the
            # caller was not allowed -- a CPU amplification any USER_MANAGE
            # holder could trigger in a loop against a single-process
            # deployment with no worker queue.
            #
            # `for_update=True` locks the membership row for the rest of this
            # transaction, so the role this decision is made on cannot be
            # changed underneath it. See `db.platform.membership`.
            current = store.membership(conn, user, who.tenant_id, for_update=True)
            if current is None:
                # "Not yours" and "does not exist" are one answer (§19).
                return _back("/admin/users", "Not found.", ok=False)

            verdict = can_reset_password(who, user, current_role=current.role)
            if not verdict.allowed:
                store.record_audit(
                    conn,
                    action="user.password.reset",
                    result="denied",
                    tenant_id=who.tenant_id,
                    user_id=who.user_id,
                    resource_type="user",
                    resource_id=user,
                    client_ip=client_ip_of(request),
                    request_id=request_id_of(request),
                    detail={"why": verdict.code, "target_role": current.role.value},
                )
                return _back("/admin/users", verdict.public, ok=False)

            try:
                hashed = credentials.hash_password(password)
            except credentials.WeakPassword as exc:
                # Nothing is kept. The rejected password must not travel in a
                # redirect -- a URL passes through every proxy log, browser
                # history and referrer between here and the screen.
                return _back(
                    "/admin/users", str(exc), ok=False, field="password"
                )
            finally:
                # THE PLAINTEXT STOPS EXISTING HERE, and the reason is a review
                # finding that corrected a claim this code used to make.
                #
                # The old comment said `log.exception` below was safe "because
                # `password` is not in any frame this traceback can reach". That
                # was false: `password` is a parameter of THIS function, Python
                # does not clear a live local, and the `except` block shares the
                # frame. Nothing leaks into the log text today -- `Logger.exception`
                # does not print locals -- but the first crash reporter anybody
                # wires in captures frame locals by default, and Sentry's logging
                # integration is a routine thing to add to a module that already
                # calls `log.exception` expecting it to be seen.
                #
                # Rebinding breaks that path with no dependency on what a future
                # observability tool does.
                password = ""  # noqa: F841 - deliberately clearing the frame

            store.set_password(conn, user, hashed)
            # Every session issued under the old password is now untrustworthy.
            # In the same transaction as the hash, so there is no window in
            # which the new password works and the old session does too.
            revoked = store.revoke_user_sessions(conn, user)
            target = store.user_by_id(conn, user)
            store.record_audit(
                conn,
                action="user.password.reset",
                result="allowed",
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                resource_type="user",
                resource_id=user,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                # Who, whom, where, when. The email is an identifier the audit
                # trail already carries elsewhere; the credential is not here in
                # any form, not even its length.
                detail={
                    "email": target.email if target else None,
                    "target_role": current.role.value,
                    "sessions_revoked": revoked,
                },
            )
    except DatabaseNotConfigured:
        return _back("/admin/users", "The database is unreachable.", ok=False)
    except Exception:  # noqa: BLE001
        rid = request_id_of(request)
        # Safe because the plaintext was rebound to "" above, inside a `finally`
        # that runs on every path out of the hash -- not because of a belief
        # about which frames a traceback reaches. The earlier version of this
        # comment asserted the latter and was wrong.
        log.exception("password reset failed [%s]", rid)
        return _back(
            "/admin/users", f"Could not reset that password. Reference {rid}.", ok=False
        )

    name = target.email if target else "That account"
    return _back(
        "/admin/users",
        f"{name} now signs in with the password you set"
        + (f", and {revoked} session(s) were signed out." if revoked else "."),
    )

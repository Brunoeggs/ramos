# Emergency recovery: the last OWNER cannot sign in

**Emergency use only.** This procedure requires trusted shell access to the
production host and it can grant OWNER authority over a workspace. It is not a
password-reset tool.

## Read this first

**This is not how you reset somebody's password.** Ordinary recovery —
an advisor or portfolio manager who has forgotten theirs — is done in the
application, by an administrator:

> Sign in as OWNER or ADMIN → **Administration → People** → find the account →
> **Reset password** → type a replacement → hand it over out of band.

That path is audited, respects the role hierarchy (an admin cannot reset an
account that outranks them), and revokes the target's live sessions
immediately. It requires no host access and no shell.

**Use the procedure below only when nobody can sign in as an OWNER at all** —
because the sole owner has forgotten their password, left, or lost their
second factor at the Entra gate and their Ramos account cannot be reached to
appoint a replacement.

## Why there is no self-service alternative

Deliberate, and not an omission:

- **Ramos sends no mail.** There is no SMTP configuration, no queue and no
  worker. A "Forgot password" link that half-works is worse than one honestly
  absent — it becomes a button people press that silently does nothing.
- **A public recovery endpoint would be anonymous by definition.** The person
  cannot sign in; that is the premise. Ramos's anonymous surface is exactly four
  routes and is asserted as an equality by
  `services/analytics/tests/test_no_self_registration.py`. Adding a fifth for
  recovery would be the one hole a closed account system cannot have.
- **Recovery is therefore an operational dependency**, written down here rather
  than discovered at 2am.

## What this grants, and why that is the constraint

`ramos.jobs.bootstrap` does three things to the address you give it:

1. Sets that account's password to the one you type.
2. Enables the account if it was disabled.
3. **Makes it an OWNER of the bootstrap workspace**, and revokes every session
   it holds.

Point 3 is why this must never be used for an ordinary reset. Running it against
an advisor's address does not "reset the advisor's password" — it **promotes
them to OWNER**, silently, with an audit row that says
`auth.bootstrap.reset` and nothing on any screen to draw attention to it.

## Preconditions

- You are authorised by the firm to act on the production host.
- You have shell access to it (AWS: SSM Session Manager; the Windows
  workstation: an interactive session as an administrator).
- You know the email address of the account to recover.
- A second person is aware this is happening. It is a privilege grant.

## Procedure

1. **Record why.** Before touching anything, note in the firm's own incident
   record: who is performing this, which address is being recovered, and what
   made it necessary. The application's audit row will say *what* happened; it
   cannot say why.

2. **Open a shell on the production host.** Do not run this from a developer
   machine pointed at production, and do not run it from a workstation whose
   `.env` you have not read.

3. **Confirm which database you are about to touch.** This reads configuration
   and nothing else — it opens no connection and changes nothing:

   ```python
   # python - <<'EOF'
   import os
   from urllib.parse import urlsplit
   from ramos.config import settings

   target = urlsplit(settings.database_url)
   print("host    :", target.hostname)
   print("database:", (target.path or "/").lstrip("/"))
   print("user    :", target.username)
   print("env     :", os.environ.get("RAMOS_ENV", "(unset)"))
   # EOF
   ```

   The password is deliberately not printed.

   If the host and database are not the ones you intend, **stop**.

   Do **not** use `python -m ramos.jobs.migrate` as a check. It has no
   read-only mode: invoked with any argument, including `--help`, it applies
   every pending migration. That was verified rather than assumed.

4. **Run the recovery.** It prompts for the password; nothing is passed on the
   command line, because an argv is readable by every process on the machine
   and lands in shell history.

   ```
   python -m ramos.jobs.bootstrap --email person@yourfirm.com
   ```

5. **Hand the password over out of band** — not by email, and not in the same
   channel used to report the incident.

6. **Have them change it immediately**, from **Settings → Password** in the
   application. That path asks for the current password, which is what makes a
   stolen session unable to lock them out.

7. **Review the grant.** If the recovered account should not remain an OWNER of
   the bootstrap workspace, an OWNER must now correct its role in
   **Administration → People**. This is a separate, deliberate step; the
   recovery does not undo itself.

## Afterwards — the operational review

Within one working day:

- **Read the audit trail.** Filter Administration → Audit for
  `auth.bootstrap.create` / `auth.bootstrap.reset`. Confirm exactly one entry,
  for the address and at the time you expect.
- **Confirm the role is correct.** Check that the recovered account holds the
  role it should, not the one the recovery gave it.
- **Confirm no other account changed.** Look for `user.password.reset`,
  `user.role.change` and `user.status.change` rows around the same window.
- **Record the outcome** in the firm's incident record, including the role
  correction if one was made.

## Reducing how often this is needed

**Keep at least two OWNER accounts**, held by different people. Ramos already
refuses to demote or suspend the last owner — but it cannot stop one person
forgetting a password. Two owners turns this emergency procedure into an
ordinary in-application reset.

## Not in this document

No password, no key, no connection string and no secret of any kind appears
here, and none should ever be added. This file is committed to the repository.

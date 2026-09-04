# The workstation agent, and the closed account system

Deployment record for the two additions that finished Option C's workstation
half and closed Ramos's account system by policy. Nothing here moves an engine,
a formula, a hash, a window, a convention or a methodology.

**Full suite at the close of this work:** `3125 passed, 59 skipped, 1 warning in
758.33s (0:12:38)`, process exit code **0**.

---

## 1. Account creation

There is exactly one way an account comes into existence through the
application, and one way outside it.

```
OWNER or ADMIN  ->  /admin/users
                ->  email · name · role · initial password
                ->  Argon2id hash            (plaintext lives only in the request)
                ->  create_user + membership(ACTIVE) + audit row
```

* Gated by `Permission.USER_MANAGE`, held only by `ADMIN` and `OWNER`, plus a
  CSRF token. The role dropdown offers only roles at or below the creator's,
  enforced server-side by `policy.can_grant_role`.
* `db.platform.create_user` has **two** call sites: this screen, and
  `jobs.bootstrap` (which needs a shell on the host and is the first-run and
  last-resort path only). `test_no_self_registration.py` pins that by **file and
  count**, never by line number.
* An email that already has an account in another workspace is added here as a
  membership and **keeps its existing password** — an admin here has no business
  changing a credential that also opens somebody else's workspace. The screen
  says so.

## 2. Admin password reset

`POST /admin/users/password`. The closed system's only in-application recovery
path, and deliberately not `jobs.bootstrap` (which also makes its target an
OWNER of the bootstrap workspace, so it was never an advisor-recovery tool).

```
OWNER or ADMIN  ->  /admin/users  ->  Reset password (per user row)
                ->  authorize      (can_reset_password: USER_MANAGE + outranks)
                ->  Argon2id hash  (plaintext cleared in a `finally`)
                ->  set_password + revoke_user_sessions   (one transaction)
                ->  audit row: who, whom, workspace, when
```

**`outranks` is the guard that matters.** A reset is a complete account
takeover, so an admin able to reset an owner's password *is* an owner — with no
role change anywhere in the audit trail. Escalation by credential rather than by
permission, and the same door the Phase 8 review found open on demotion.

**Nobody resets their own password here.** `/account/password` demands the
*current* password, and that demand is the only thing between a stolen session
cookie and a permanent lockout of the real owner. An administrator's own session
reaching a no-old-password reset would delete that protection for precisely the
accounts worth stealing. An owner who has genuinely forgotten their own password
is the `jobs.bootstrap` case — an operational dependency, written down rather
than discovered.

**No `owners_remaining` guard, and that is correct rather than forgotten:** a
reset removes nobody's role, so the workspace has as many owners afterwards as
before.

What never leaves the request, asserted against the stored artifacts rather than
against the code that writes them: the plaintext, its hash, its length, and its
first four characters are all absent from the audit row; a rejected weak
password does **not** ride back in the redirect (a URL passes through every
proxy log, browser history and referrer between here and the screen).

## 3. Self-registration remains impossible

Verified, not assumed:

| Check | Result |
|---|---|
| Public registration route | None. Anonymous surface is exactly `GET`/`POST /login`, `GET /api/health`, `GET /api/v1` (key-only) |
| Hidden API registration endpoint | None. 158 classified routes; `/api/v1` is read-only by construction |
| Automatic Entra → Ramos provisioning | Structurally absent — see below |
| Anonymous may create users | No. `USER_MANAGE` + CSRF, middleware refuses first |
| Advisor (VIEWER) may create users | No. `USER_MANAGE ∉ _VIEWER` |
| Portfolio Manager (MEMBER) may create users | No. `USER_MANAGE ∉ _MEMBER`; only by promotion to ADMIN |
| Only OWNER/ADMIN may create/disable/reset/change | Yes, plus `outranks` in both directions |
| Login reveals whether an email exists | No. One sentence for unknown email, wrong password, disabled account, and verified-password-with-no-membership |
| Disabled user blocked despite Entra | Yes. Suspension revokes live sessions and login requires an active membership |
| The two systems are independent | Yes — there is no linkage in either direction to be independent *of* |

**No code reads an identity assertion from a header.** Not `CF_Authorization`,
not `Cf-Access-Jwt-Assertion`, not `X-Forwarded-Email`, not OIDC, not SAML.
There is no SSO integration to disable, no header-trust setting to leave on, and
no arrangement in which a Ramos session exists without `pipeline.auth.login`
verifying an Argon2id hash.

The anonymous-surface test asserts that set as an **equality**, because the name
is the least reliable part of a registration hole: a self-service enrolment at
`/welcome` or `/invite/{token}` is the same hole under a word nobody thought to
grep for.

Frontend audit: no Create account / Register / Sign up / Join control anywhere.
The one "Create account" button is the admin form. The sign-in page reads
*"Access is by invitation. Accounts are created by an administrator."*

## 3b. A new API key is shown once, and never through a URL

`POST /admin/keys` answers **201 with the page itself**. It used to answer 303
to `/admin/keys?secret=ramos_sk_...`, defended on the grounds that the secret
rode the query string exactly once and that only a SHA-256 reaches the database.
Both true, and beside the point: **a URL is not a private channel.** It is
written to browser history, sent as the `Referer` of every subsequent request
the page makes, and logged by Cloudflare, by cloudflared and by the web server —
none of which is a place a credential is ever deleted from, and this deployment
passes through at least three of them.

The plaintext now exists in exactly one HTTP response body: not in a URL, not in
the database, not in the audit row, not in a cookie, not in a session, not in a
log. `keys_screen` no longer has a `secret` parameter *at all*, so a future
`_back("/admin/keys", secret=x)` fails rather than silently working, and a
caller-supplied `?secret=` renders nothing.

**Not a session-keyed server-side flash**, which was the other allowed option. It
needs somewhere to hold the value between two requests, and the only
process-local place is module state — which this package deliberately has none
of, and on which the multi-worker safety claim in
[deployment-aws.md](deployment-aws.md) rests. A flash dict would silently lose
the credential whenever the POST and the GET landed on different uvicorn
workers.

**The cost, stated:** this breaks POST-redirect-GET, so a browser reload
re-submits the form. That creates a **second key** — visible in the list,
individually revocable, named the same — rather than re-revealing the first
one's secret, which is the property that matters.

Everything else is unchanged: `APIKEY_MANAGE` (ADMIN and OWNER) plus CSRF,
one-time display, SHA-256 storage, no recovery, and `enrichment:sync` behaving
exactly as before.

**Swept, not spot-checked.** All 286 routes and 788 handler parameters were
inspected: every credential-shaped parameter in the application is a `Form` on a
`POST` — `/login`, `/account/password`, `/admin/users`, `/admin/users/password`.
None is a query parameter, and no redirect anywhere builds a URL carrying one.
Two tests keep it that way.

---

---

## 4. The agent state machine

`ramos/agent/decisions.py` is pure and I/O-free. Seven actions:

```
NO_UNIVERSE    Ramos has no universe yet. Run Sync. (Not an error.)
UNREADABLE     The file is there and could not be read this moment. WAIT.
REBUILD        Build the workbook for the current generation.
SUBMIT         The operator saved a refresh. Read it and send the values.
UNRECOGNISED   No universe stamp, or one this agent cannot reason about. Refuse.
REFUSED        The server rejected this exact file and nothing has changed.
IDLE           Up to date. Waiting for a Bloomberg refresh.
```

**The order of the rules is the design.** A saved refresh is submitted *before*
a newer generation is prepared. That single ordering implements the approved
N/N+1 behaviour: a completed Bloomberg refresh is never discarded because a
portfolio manager added a holding while it was running, and the workbook sitting
open in Excel is never rewritten underneath the operator.

`UNREADABLE` is checked **before** absence, and that ordering is load-bearing:
absent means *build*, so an unreadable file that read as absent would be
overwritten at precisely the moment Excel is most likely to be writing a refresh
into it.

## 5. Windows credential storage

Two credentials, answering different questions:

| Credential | Gate | Checked by |
|---|---|---|
| Cloudflare Access service token | outer | Cloudflare's edge; never reaches Ramos |
| Ramos API key (`enrichment:sync`) | inner | Ramos; meaningless to Cloudflare |

Stored in **Windows Credential Manager, DPAPI-encrypted against the operator's
profile**, under `Ramos:ramos-agent-*`. `CRED_PERSIST_LOCAL_MACHINE` rather than
`ENTERPRISE`: a Bloomberg service token following somebody to another machine is
a wider blast radius than the job needs.

```
python -m ramos.agent credentials set    api-key | cf-client-id | cf-client-secret
python -m ramos.agent credentials status [name]
python -m ramos.agent credentials delete  name
```

* **No `--value` flag, and there will not be one.** An argv is readable by every
  process on the machine, lands in shell history, and gets embedded in a
  scheduled-task definition the first time somebody automates the setup. `set`
  prompts with echo off, asks twice, and **refuses a pipe**.
* **`status` reports existence and when it was written. Never the value, its
  length, or its prefix** — a length narrows a brute force; a prefix identifies
  a key in a vendor console and in a leaked log at once.
* **No silent fallback to plaintext.** `EnvironmentBackend.store` raises rather
  than writing a `.env`, a registry value or anything else readable.
* The Cloudflare **client id** is not a secret (Cloudflare shows it in their
  dashboard) but is stored alongside the others, because splitting one
  credential pair across two mechanisms is how half of it goes missing — and
  half a service token is worse than none.

Verified for real on the development machine: stored, read back byte-identical,
status printed without the value, deleted, confirmed gone, machine left clean.

**Log redaction, two independent layers.** `httpcore` logs every request header
at DEBUG and `--verbose` sets DEBUG — that is the leak, and the suite
demonstrates it *before* asserting the fix. The noisy HTTP loggers are floored
at INFO, and a filter holding the actual secret strings scrubs message, args,
`extra=` attributes and the rendered traceback, on every handler including ones
added after install. `Credentials.__repr__`/`__str__` are redacted.

## 6. Windows startup configuration — the decision

**Recommended: B — "Run only when user is logged on", triggered At log on.**

This is the configuration that was actually verified, and it is also the one
best matched to the workflow.

What was measured, by creating real Scheduled Tasks and reading their output:

| Mode | Result |
|---|---|
| **Run only when user is logged on** (interactive token) | **All seven checks pass.** Profile loaded, DPAPI round trip, API key visible, workbook directory writable, singleton lock acquired, agent state readable, HTTPS reachable. Task `Last Result: 0`. |
| Run whether user is logged on or not, **password stored** (batch logon) | **Not tested** — needs the account password, which was not requested. |
| Run whether user is logged on or not, **"Do not store password"** (S4U) | **Not tested** — `schtasks /NP` and `Register-ScheduledTask -LogonType S4U` both returned *Access is denied* without Administrator. |

**"Run whether user is logged on or not" is not one setting**, and the
distinction is invisible in the Task Scheduler UI:

* **password stored** → a batch logon. The profile loads, the DPAPI user master
  key is available, Credential Manager reads succeed.
* **"Do not store password"** → an **S4U** logon. The token carries no
  credentials, so the DPAPI master key cannot be unwrapped and Credential
  Manager reads come back **empty — as an absence, not an error**. Nothing logs
  a cause. The operator sees *"the API key was not found"* for a key plainly
  visible in the Control Panel.

Four reasons B is the right default here rather than merely the fallback:

1. It is the one variant **verified working** on a real Scheduled Task.
2. DPAPI availability is guaranteed, so the S4U trap cannot be reached at all.
3. **The workflow needs a logged-in human anyway.** Refresh All is a manual step
   at that desk; the agent's value either side of it is realised when the
   operator is there.
4. It stores no account password with the Task Scheduler service.

If the firm later wants the agent running with nobody logged in, run
`scripts/verify-agent-startup.ps1` **elevated, on the workstation, as the
operator account**. It tests all three variants and prints a recommendation. Use
mode A only if that run passes, and **never** with "Do not store password".

**Whatever is chosen, the task must run as the account whose Credential Manager
holds the secrets.** SYSTEM and a service account cannot read them. An S4U/DPAPI
incompatibility is never to be worked around by moving secrets to a file.

## 7. Authentication: Cloudflare Service Auth + `enrichment:sync`

The agent presents both credentials on every request and neither substitutes for
the other.

`ENRICHMENT_SYNC` is granted to **no role but OWNER**, and a key's authority is
its scopes **intersected** with its owner's role — so a key an admin mints with
that scope is inert. The scope notably does **not** carry `PORTFOLIO_READ`: the
agent receives tickers and returns values, and which models those tickers came
from is none of its business.

All three `/api/agent/*` routes carry `api_key=True`. That is load-bearing twice
over: without it the middleware does not resolve a presented Bearer key at all
(the feature could never have authenticated), **and** a caller with no key falls
through to the session cookie — making a `csrf=False` write reachable from a
cross-site page riding an OWNER's browser session.

`agent.client` tells the two 403s apart by shape: Ramos answers JSON with an
`error` field; Cloudflare's own refusals do not. A `cf-ray` header proves
nothing — it is on every response through Cloudflare, successful ones included.

## 8. Generation and universe hash

A generation answers **which securities**, and nothing else. It advances only
when the union of active models' holdings changes, or when the workbook's layout
does — deliberately **not** when the rolling date windows move, since those roll
daily and would advance the generation every morning, making every in-flight
refresh look stale.

The workbook carries both the number and the hash at `Control!B11`/`B12`
(`SCHEMA_VERSION = 3`), written as **text** with an explicit number format: a
generation is an identifier, not a quantity, and Excel turns a long numeric hash
into scientific notation.

* **Number and hash together.** The number is guessable and survives a restore
  from a backup taken when it meant something else; the hash is the identity.
  A matching number with a different hash triggers a rebuild.
* **A refresh that outlived its generation is accepted, not refused.** The values
  are correct readings for generation N. The snapshot records `generation = N`,
  `is_current` is false, and the export **names what it does not cover**.
* `check_submission` uses `<` and not `<=`, so resubmitting the *same* generation
  is a legitimate re-refresh with newer values.

## 9. Rebuild and save detection

**Content hashes, never timestamps.** Excel touches the file more than once
during a save, filesystem timestamps are coarse, and on a synced or network
folder they are occasionally wrong. This codebase has already been bitten once
by trusting an mtime.

A file differing from both the last thing the agent *wrote* and the last thing
it successfully *submitted* means a human saved something — that is a completed
Bloomberg refresh, and it is submitted before any consideration of the universe.

**The second look happens immediately before the write**, after `wb.build()`
rather than before it. `build` assembles a whole workbook and is easily long
enough for a Save to land inside; `wb.save` ends in an unconditional
`os.replace`. A sub-millisecond gap remains between the check and the rename
that no userspace check can close; the server-side generation and hash rules
cover that residue.

`wb.save` writes a temp file and replaces only on success, so a locked workbook
leaves the previous master untouched.

## 10. Snapshot activation

One core, two transports. `pipeline.enrichment.activate_from_values` is the
single entry for both the browser upload (A′) and the agent POST; what differs
is recorded as `transport`, never expressed as a branch.

* Validation completes **before** anything is activated.
* A refusal writes a `rejected` snapshot and never touches the active one.
* At most one snapshot is active, enforced by a **partial unique index** — two
  submissions racing produce one winner and one serialization failure, never two
  actives and never a window with none.
* Activation only accepts a `building` snapshot, so a rejected one cannot be
  revived by a second call.
* The `enrichment_epoch` row is written **inside the activation transaction**, so
  a failed activation cannot cross the migration boundary. There is no `UPDATE`
  and no `DELETE` against that table anywhere in `src/ramos`, asserted by a grep.

## 11. Advisory locking and rate limiting

```
POST /api/agent/enrichment
   1. rate limit      20 attempts / 60 min / workspace   -> 429 + Retry-After
   2. advisory lock   pg_try_advisory_xact_lock, per workspace -> 503 + Retry-After
   3. activation      idempotency check INSIDE the lock
```

**The ordering is load-bearing and is asserted structurally**, because an
ordering bug has no runtime signature until two requests collide — at which
point it shows up as a database serialization error in a log nobody is watching.
With the lock taken *after* the fingerprint check, two identical payloads both
find nothing stored, both build, and the partial unique index hands the loser a
serialization error: safe, and it reports a database exception to an agent that
did nothing wrong.

* **Per workspace, not global.** Two firms' agents have nothing to serialize
  against each other, and one lock for all of them would make a busy tenant look
  like an outage to a quiet one.
* **Transaction-scoped**, so it releases on commit *and* on rollback with no
  unlock to forget. A crashed worker's lock dies with its session.
* **`try`, not a blocking wait.** Waiting holds a connection in a process with no
  worker queue, and turns a hammering client into a queue of stuck requests.
* Distinct from `SYNC_SCOPE`: a sync rewriting the master and a submission
  activating a snapshot are different operations, and sharing a lock would make
  an ordinary model save a cause of submission failures.

**429 and 503, never 409.** `agent.client` treats 409 as "this will never be
accepted, stop" — so a 409 here would turn a passing rate limit into a
workstation that needs somebody to notice and restart it. Both codes are already
mapped to retry-with-backoff.

The counter reads **attempts** from the append-only audit trail, not snapshots:
a refusal and an idempotent repeat both create no snapshot, so a loop retrying a
refusal would be invisible to a snapshot-based counter. The window is a rolling
one, so a limited agent recovers without intervention.

Bounds: `MAX_VALUES = 12_000`, `MAX_SUBMISSIONS_PER_WINDOW = 20`,
`RATE_WINDOW_MINUTES = 60`, `RETRY_AFTER_SECONDS = 15`, `POLL_SECONDS = 300`.

## 12. Idempotency

The server deduplicates on the payload fingerprint under the same generation, so
a call that timed out *after* the server committed returns the existing snapshot
rather than creating a second. That is what makes a bounded retry correct rather
than dangerous.

The rate limiter does not interact badly with it: a refusal stores nothing, so a
refused retry cannot create a duplicate. And because the limit is far above real
use — a handful of refreshes a day at most, zero on most days — normal operation
never approaches it.

Agent-side: a refusal is recorded against `refused_hash`, never `submitted_hash`
(which means "the server accepted this"). Writing a rejection there made the
next pass report IDLE — *"up to date, waiting for a Bloomberg refresh"* — about a
refresh that had been thrown away.

## 13. Retry and backoff

`MAX_ATTEMPTS = 6` inside one call, bounded exponential backoff with jitter, and
only for the failure class that is genuinely worth retrying (no response at all:
DNS, TLS, connect, read timeout). A sleep is never taken after the final
attempt.

Between passes, the interval lengthens by ×4 to a ceiling of 1200s — and **only
for categories whose policy says so**. A locked workbook explicitly does not
back off: the operator is about to press Save, and noticing that quickly is the
whole value of the agent.

## 14. Failure escalation and recovery

Six categories, because a locked workbook and a revoked key both increment
"failures" and could not need more different responses.

| Category | WARN at | ERROR at | Backs off |
|---|---|---|---|
| `workbook_locked` | 3 | 10 | no |
| `workbook_invalid` | 2 | 5 | no |
| `ramos_unreachable` | 2 | 6 | yes |
| `cloudflare_auth` | 1 | 2 | yes |
| `ramos_auth` | 1 | 2 | yes |
| `server_refusal` | 1 | 1 | no |

Milestones at attempts 1, 3, 10, then hourly — plus each category's own
thresholds. Ninety-six identical ERROR lines teach an operator to scroll past
ERROR.

Every ERROR names what the operator should do; a line nobody can act on never
reaches ERROR. Cloudflare's gate and Ramos's are named separately because
different people fix them in different consoles.

Recovery is exactly one line carrying both numbers — *"recovered after 37
minutes and 9 failed attempts"* — because either alone is useless. A pass that
reached the server and did what it meant to clears **every** category, since it
is evidence about the network and both credentials at once. A healthy pass that
was never failing says nothing.

**This is observability and never authority.** No failure count may become a
reason to treat a snapshot as invalid, a generation as stale or an enrichment as
incomplete. `Health` is never persisted — a restart clears every streak, which is
honest, and keeps a failure count off the disk beside `agent-state.json`, the
file the decision layer reads. Asserted, because *"we have failed nine times,
something must be wrong with the data"* reads as prudence.

## 15. Crash and restart behaviour

Every fact the agent reasons from is read off disk at the start of each pass;
nothing is held in memory across one. A crash between the operator's save and a
confirmed submission is an ordinary case, not an exception.

* Restart while waiting → IDLE.
* Restart after a save but before submission → the file differs from what the
  agent wrote and matches nothing it submitted, so the refresh is **picked up**.
* Restart after a confirmed submission → nothing is resent.
* A lost or truncated state file → everything unknown, so it re-submits, and the
  server deduplicates by fingerprint. One redundant submission is the right
  trade against an agent that will not start because a cache file was truncated.
* An `O_EXCL` singleton lock stops two agents running; it is released on a clean
  stop and on an exception unwind, so the next start is not blocked by a file the
  operator has to know to delete.
* An exception that escapes `step()` is caught by the loop, logged with a
  traceback, reported as `pass_failed` and escalated — the agent keeps running.

## 16. A′ — the emergency workflow

A′ is the browser download/upload of the master workbook, and it remains
implemented and supported as the **migration mechanism and the permanent
emergency fallback**:

```
GET  /admin/enrichment/master     download the master workbook   (TENANT_MANAGE)
POST /admin/enrichment/master     upload a refreshed one          (TENANT_MANAGE, CSRF)
POST /admin/enrichment/sync       rebuild the universe            (TENANT_MANAGE, CSRF)
POST /admin/enrichment/import     import from the server-side file (TENANT_MANAGE, CSRF)
```

It converges on the same `activate_from_values`, with the same validation, the
same generation rules and the same atomic activation. Use it when the agent
cannot run — a workstation being rebuilt, a credential not yet issued, a network
change — and not as the daily workflow.

## 17. The normal daily operator workflow

```
1.  A portfolio manager edits a model in Ramos.
        `sync_quietly` fires from the mutating handler; the securities union
        changes, so `record_generation` advances to N+1.

2.  The agent polls /api/agent/universe/head (every 5 minutes).
        Sees generation N+1, fetches the universe, and rebuilds the local
        master workbook with live BQL columns and the new stamp.
        If a refresh is pending it SUBMITS THAT FIRST and rebuilds next pass.

3.  The operator opens the master in Excel on the Bloomberg workstation.
        The agent will not overwrite a file it cannot read. Nothing is lost.

4.  Refresh All.  Wait for every cell to resolve.

5.  Save.  (This is where the manual boundary is, and it stays there.)

6.  The agent's next pass sees a content hash matching neither what it wrote
    nor what it submitted -> SUBMIT.
        Reads the workbook, validates the readings, POSTs the values with the
        generation and hash from that same read.

7.  Ramos validates, builds a snapshot, and activates it atomically.
        At most one active snapshot; the previous becomes `superseded`.

8.  Every advisor Excel download now quotes that snapshot.
        The Export Details tab names the snapshot id, generation, activation
        time and universe hash.
```

The agent never opens Excel, never drives COM, never runs a macro and never
triggers a BQL refresh. Step 4 is a human step and stays one until Bloomberg
confirm a supported, licence-clean way to drive it. A grep guard in the suite
enforces that.

---

## REVIEW DEFECTS CAUGHT BEFORE PRODUCTION

Every one of these was in code written the same day and believed correct. They
are listed because they name the invariants most worth not regressing.

### Critical / High — security

| # | Defect | Consequence |
|---|---|---|
| 1 | `/api/agent/*` missing `api_key=True` | The feature **could never have authenticated**, and a caller with no key fell through to the session cookie — a `csrf=False` write reachable from a cross-site page riding an OWNER's browser session, with no CSRF token and no origin check |
| 2 | `Credentials.__repr__` printed both secrets — **and the test asserted it did** | Any traceback, crash reporter or failing pytest argument would have written both credentials somewhere durable. The test documented the danger instead of removing it |
| 3 | Plaintext password stayed a live local in the frame `log.exception` is called from | The comment claimed it could not be reached. False: it is a handler parameter and the `except` block shares the frame. The first crash reporter anybody wires in captures frame locals by default |
| 4 | Argon2id hash computed **before** the authorization check | ~40 ms of CPU any `USER_MANAGE` holder could burn in a loop against a single process with no worker queue |
| 5 | TOCTOU on the role a decision is authorized against | Under READ COMMITTED, a promotion committing between the check and the write let an admin reset a now-owner's password. Fixed with `FOR UPDATE OF m` — `OF m` matters, since a bare `FOR UPDATE` would lock the joined `tenant` row and serialize every administrative action in the workspace |
| 6 | Log redaction covered only handlers existing at install time; `exc_info` bypassed it entirely | A later `logging.basicConfig(filename=…)` replaces `root.handlers` wholesale without clearing `root.filters` — the ineffective filter survives, the effective one silently does not. And a secret inside an exception message is rendered *after* every filter runs |

### Critical / High — operational

| # | Defect | Consequence |
|---|---|---|
| 7 | The final workbook check ran before `wb.build()`, not before the write | `build` assembles a whole workbook — easily long enough for a Save to land inside — and `wb.save` ends in an unconditional `os.replace`. **A completed Bloomberg refresh, destroyed** |
| 8 | `content_hash` returned `None` for both "absent" and "unreadable" | Absent means *build*. A transient lock during Excel's own multi-step save looked like an empty directory, and the agent overwrote a just-saved refresh while reporting an ordinary `rebuilt` |
| 9 | An all-rejected Bloomberg refresh reported as "not refreshed yet" | A disconnected terminal or lapsed licence told the operator to do work they had just spent twenty minutes doing, at INFO, with every per-cell reason discarded |
| 10 | A refusal written into `submitted_hash` (documented as "accepted") | The next pass reported *"up to date, waiting for a Bloomberg refresh"* about a refresh that had been thrown away |
| 11 | **Four of six categories never escalated at their own threshold** | `_is_milestone` gated emission on a fixed set (1, 3, 10). `workbook_invalid` (`error_after=5`) and `ramos_unreachable` (`error_after=6`) first spoke at attempt **10**. Worse than a delay: `should_back_off` is not gated, so the agent visibly slowed down while the log said nothing about why. **My own tests missed it by landing on milestones** |
| 12 | `_rebuild` was the one call site of three that did not separate auth errors | Both auth types subclass `AgentError`, so a key revoked between a poll and the universe fetch reported `rebuild_failed` → classified as a *workbook* problem → told the operator to re-run Sync, patiently, about a credential that will never heal |
| 13 | Unguarded value extraction could kill the process | `float(r.value)` on a reading whose type did not match its declared `Kind` raised out of `step()`, and the loop had no guard. The scheduled task **terminated** — the agent going dark with nothing logged, because neither the reporter nor the escalator ran |
| 14 | `install_tls_trust()` had exactly one caller — the vendor client | The agent verified against certifi alone and failed `CERTIFICATE_VERIFY_FAILED` on any machine behind a TLS-inspecting proxy. **Found by running the startup probe, not by reading.** A Bloomberg workstation inside a firm's network is the likeliest place to meet corporate interception |
| 15 | Every `CredReadW` failure read as "not stored" | A token with no DPAPI master key — precisely the S4U case — told the operator to store a credential plainly visible in the Control Panel |
| 16 | `snapshot_values` returned 9 keys where `values_for` returns 14 | Two of the missing five are read by the resolver, so **every field resolved off a snapshot raised `KeyError`** inside the per-field boundary: eleven Bloomberg columns going blank one at a time, each under a warning that read like ordinary missing data |
| 17 | `layout_fingerprint()` did not cover the Control sheet | Documented as *"what `SCHEMA_VERSION` is a version of"*, it returned byte-identical output across the v2→v3 bump that added the two stamps. It was pinning half a layout |

All seventeen are fixed, and each has a named regression test.

---

## What remains outstanding

### AWS-dependent

**Nothing in `deploy/aws/` has been executed.** The templates parse, the scripts
are syntax-checked and pure ASCII, four review gates ran over them — and no AWS
account has seen any of it. Runbook steps 1–12 are all operator-blocked (no AWS
CLI, no credentials on this machine).

Open decision **N2** is unresolved by measurement: whether RDS will grant
`BYPASSRLS` to a role created by the master user. `deploy/aws/verify-rls-backup.sh`
settles it on the first real instance; if it will not,
`aws rds start-export-task` is the storage-level substitute.

### Cloudflare-dependent

* The tunnel, and the ingress in `cloudflared/config.yml`.
* The Access application and policy for the browser surface.
* **Two path-scoped exceptions**, both required: **Bypass** for `GET /api/health`
  (an uptime monitor has no browser and cannot complete an interactive login;
  the route answers `{"status":"ok"}` and nothing else, which is why it is
  anonymous by design), and **Service Auth** for `/api/v1/*` and `/api/agent/*`.
* Issuing the service token whose id and secret the agent stores.
* Turning **off** Rocket Loader, Auto Minify (HTML) and Email Obfuscation — all
  three rewrite HTML between origin and browser, and this application's CSP
  admits exactly one inline script by SHA-256 of its exact bytes. Brotli is fine.

### Entra-dependent

* The app registration, **single-tenant** — that setting is what excludes
  arbitrary Microsoft accounts, and it lives in Entra rather than in a
  Cloudflare rule somebody could edit later.
* The redirect URI, the Graph permissions, and admin consent.
* Adding Entra as the Access login method, with the email-domain rule as a
  second independent refusal.
* Nothing in Ramos changes. There is no SSO integration to configure.

### Bloomberg / operator-dependent

* Running `scripts/verify-agent-startup.ps1` elevated on the workstation, if
  mode A is ever wanted instead of B.
* Storing the three credentials with `credentials set`.
* Registering the scheduled task.
* The daily Refresh All, which stays manual.
* Confirming with Bloomberg whether a supported, licence-clean automated BQL
  refresh exists. Until then the manual boundary is enforced by a grep guard.

---

## Accepted risks — documented, and deliberately not fixed

Reviewed and **accepted** before the pre-deployment freeze. Each is recorded
here so it stays a decision rather than becoming a surprise. None is to be
"fixed" opportunistically; changing any of them is a new decision.

### 1. Ramos has no internal MFA

Microsoft Entra MFA, enforced at Cloudflare Access, is the **outer** MFA
boundary and the only one. A leaked Ramos password combined with a live Entra
session is a full sign-in.

Accepted because the outer gate is where the firm's Conditional Access policy
already lives, and reimplementing a second factor inside Ramos would duplicate
it without inheriting any of that policy. It remains the largest gap in the
application's own identity layer, and it is the first thing to revisit if the
outer gate is ever removed or bypassed.

### 2. Last-OWNER recovery requires host access

If nobody can sign in as an OWNER, recovery is `ramos.jobs.bootstrap` on the
production host. Procedure: [owner-recovery-runbook.md](owner-recovery-runbook.md).

Accepted, and **no public or self-service recovery is to be added.** Ramos sends
no mail, and a recovery endpoint would have to be anonymous by definition —
which is the one hole a closed account system cannot have. The mitigation is
operational: **keep at least two OWNER accounts, held by different people**,
which turns this emergency into an ordinary in-application reset.

Ordinary password recovery is *not* this. It is `POST /admin/users/password` in
the admin UI, which is audited, respects the role hierarchy, and grants nothing.

### 3. `hashtext()` advisory-lock collisions

`pg_try_advisory_xact_lock(hashtext(scope))` hashes to 32 bits, so two
workspaces' lock keys could in principle collide — the loser would see a
spurious `503 busy` and retry.

Accepted as negligible, and consistent with the pre-existing `SYNC_SCOPE`
pattern. Changing it here alone would leave the codebase with two conventions
for the same thing, which is worse than the risk.

### 4. Rate limiting is a loop guard, not a strict quota

`MAX_SUBMISSIONS_PER_WINDOW` is checked before the attempt is recorded, so
concurrent requests can briefly overshoot 20/hour.

Accepted: the control exists to stop a broken retry loop or a misconfigured
agent, not to meter a paying caller. A strict quota would need the counter and
the check in one atomic statement, which buys nothing against the failure this
guards. The module says so in its own docstring.

### 5. Agent health streaks reset on process restart

`agent.health.Health` is deliberately not persisted, so a crash-looping agent
never accumulates a streak and never escalates through it.

Accepted, and the reasoning is structural rather than pragmatic: a streak is a
claim about one continuous run, and persisting it would put a failure count on
disk beside `agent-state.json` — the file the decision layer reads — which is
exactly how an observability signal becomes a control input.

**The crash-loop signal is the Task Scheduler's**, not the agent's: the process
exits non-zero and the task records the result. That is the right place to watch
it, and it is a separate signal by design.

### 6. `BRK.B` / `BRKB` symbology

`etf_holding` stores fund composition under the provider's symbology and
`security` stores quote symbology; they disagree on dual-class shares. A book
holding Berkshire directly *and* through SPY gets two look-through rows.

Accepted and **reported, not repaired**. Stripping punctuation is right for
these two and a guess in general, and a wrong merge would flow into Phase 4's
concentration shift looking exactly like a right one. A separate data-quality
task, needing a mapping populated from the provider.

### 7. An advisor cannot open Scenarios or Strategies

`/models/{id}/scenarios` requires `SCENARIO_RUN` and `/models/{id}/strategies`
requires `OPTIMIZER_RUN`, both member-tier, because this codebase bundles
*viewing* a scenario with *running* one.

Pre-existing, unchanged by instruction, and accepted as a known product
limitation. It is the same shape `WORKBOOK_EXPORT` solved by splitting a
permission — if it is ever worth solving again, that is the pattern.

---

## Still-open engineering risks

Distinct from the accepted list above: these are not decisions, they are things
that have not yet been proven.

1. **The AWS deployment is unexecuted.** Everything in `deploy/aws/` is
   syntax-checked and reviewed by four gates, and no AWS account has seen any of
   it. Expect first-run problems.
2. **Open decision N2 is unresolved by measurement** — whether RDS will grant
   `BYPASSRLS` to a role created by the master user.
   `deploy/aws/verify-rls-backup.sh` settles it on the first real instance; if it
   will not, `aws rds start-export-task` is the storage-level substitute.
3. **The S4U/DPAPI variant is untested here.** Mode B is verified and
   recommended. If the firm ever wants the agent running with nobody logged in,
   that must be verified on the workstation first — and never by weakening
   credential storage.

## Testing

```
pytest services/analytics/tests/test_no_self_registration.py \
       tests/test_agent_health.py tests/test_agent_credentials.py \
       tests/test_agent_decisions.py tests/test_agent_step.py -q     # ~3 s, no DB
pytest services/analytics/tests/test_password_reset.py \
       tests/test_agent_concurrency.py -q                            # ~60 s, needs DB
pytest services/analytics -q                                         # ~13 min, the gate
```

**Do not run two suites against the same database at once.** Both take
`pg_try_advisory_xact_lock` for the enrichment sync, and the loser reports
`locked` — which reads exactly like a broken sync and is not.

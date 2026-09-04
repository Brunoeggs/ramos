# Platform hardening — methodology

Phase 8. What changed when this application stopped assuming one trusted person
was the only one who could reach it, and what the new features do and do not
claim.

Companion to [analytics](analytics-methodology.md),
[comparison](comparison-methodology.md), [risk](risk-methodology.md),
[alignment](alignment-methodology.md), [scenarios](scenario-methodology.md) and
[deliverables](deliverables-monitoring-methodology.md).

---

## 1. The shape of the change

Phases 0–7 built objects with identities, versions, snapshots and fingerprints.
Phase 8 wraps them in access control and adds four features that need it. It does
not change what any of those objects *mean*:

```
User → Session → Tenant membership → Role → Permission → the existing objects
```

The same portfolio version is the same portfolio version regardless of who may see
it. Every regression figure from Phases 2–7 is unchanged, and §12 records the
evidence.

Four things were added on top of that boundary: a portfolio optimizer, options
with Greeks, multi-currency, and two external surfaces (a public API and an MCP
server).

---

## 2. Identity

`app_user` existed from Phase 0 as an ownership anchor with no credentials. Phase 8
gave it `password_hash`, `is_enabled`, `last_login_at` and `password_set_at`, and a
unique index on `lower(email)` — without which one address can hold two accounts
and a user who registers as `Bruno@…` cannot sign in as `bruno@…`.

**An advisor and a client are still different concepts.** `client` has carried a
schema comment since Phase 0 saying it is a label rather than a login, and it still
is: no credentials, no invite flow, no client-facing surface. A `client` row is
something an advisor writes on a portfolio.

### 2.1 Passwords

Argon2id, through `argon2-cffi`, at the library's defaults: 64 MiB, three passes,
four lanes, a 16-byte random salt per hash, a 32-byte tag. Measured on the
development machine at ~40 ms to hash and ~37 ms to verify.

The library generates the salt, encodes the parameters into the stored string, and
verifies in constant time. Nothing in `platform/credentials.py` implements a hash,
chooses a salt or compares two digests by hand.

Rules:

- minimum length 12, maximum 1024 (the maximum is a denial-of-service guard: Argon2
  will happily hash a megabyte);
- no composition rule, because "one capital and one digit" measurably pushes people
  toward `Password1!` and buys nothing that length does not buy more of;
- `check_needs_rehash` runs after every successful login, so raising the cost later
  upgrades each account as its owner next signs in;
- no password-reset email, because this application sends no mail. Recovery is
  `ramos.jobs.bootstrap`, run by somebody at the machine.

### 2.2 The first account

There is no default credential. Not `admin/admin`, not one printed at startup, not
an open registration form:

```
venv/Scripts/python.exe -m ramos.jobs.bootstrap --email you@example.com
```

It prompts twice, without echo, and refuses a password on the command line or from
a pipe — an argument is in the shell history and the process list. Run against an
address that already exists it resets that account's password and revokes its
sessions, which makes it the recovery path as well as the first-run path.

The session signing secret comes from the same command:

```
venv/Scripts/python.exe -m ramos.jobs.bootstrap --secret
```

---

## 3. Sessions

Server-side, opaque, and carrying nothing. A token that encodes a user id has
claims to validate on every request; one that encodes nothing is a lookup key and
the row it finds is the authority.

| Property | Value | Why |
|---|---|---|
| Identifier | 256 random bits, url-safe | Nothing to guess |
| Storage | SHA-256 of the token | A stolen database yields no usable cookie |
| Absolute lifetime | 12 hours (`RAMOS_SESSION_HOURS`) | An abandoned browser expires |
| Idle timeout | 60 minutes (`RAMOS_SESSION_IDLE_MINUTES`) | A session in constant use still ages out |
| Rotation | New identifier issued at login | Session fixation |
| Logout | `revoked_at` set server-side | Deleting the cookie is not revocation |

Both timeouts, because either alone leaves a hole: an idle timeout lets a session
live forever if it is used, and an absolute lifetime leaves an abandoned browser
signed in for its whole duration. Both are applied **in SQL**, so an expired
session is simply not found rather than found-and-then-checked.

SHA-256 rather than Argon2 for the token: a 256-bit random secret has nothing to
brute-force, and 40 ms per request to defend against a search nobody can run would
be a cost with no benefit. Argon2 is for passwords, which are low-entropy; SHA-256
is for high-entropy secrets. They are different problems.

### 3.1 The cookie

`HttpOnly`, `SameSite=Lax`, `Path=/`, explicit `Max-Age`, and `Secure` everywhere
except an explicitly-declared development environment.

`Secure` is decided by `RAMOS_ENV`, not by whether the request arrived over HTTPS.
The second reasoning hands the decision to whoever controls the request. The
default is `production`, so a deployment that configures nothing gets the strict
setting.

`SameSite=Lax` rather than `Strict`: the application is navigated to by links and
`Strict` drops the session on arrival from any external page, including a bookmark
manager. `Lax` still withholds the cookie from cross-site POSTs, which is the case
that matters, and the CSRF token covers the rest.

### 3.2 Nothing is cached in the session

A session row records **which user** and **which tenant**. Whether that user is
still enabled, whether the membership still exists, and what role it now carries
are read fresh on every request. That is why a suspension binds on the next request
rather than at the next sign-in, and it is what §87's "role changed mid-session"
case asks for.

---

## 4. CSRF

Every cookie-authenticated state change requires a token. The token is
`HMAC(signing_key, "csrf:" + session_token)` — derived rather than stored, so it is
bound to one session and a token lifted from another is refused. Compared with
`hmac.compare_digest`.

It arrives in a form field (`csrf_token`) or a header (`X-CSRF-Token`). The form
field is what the plain-HTML forms use, and those forms are the whole
no-JavaScript contract this application keeps.

**The token is injected in `design.page()`, not at the call sites.** Twelve screens
written across seven phases build their forms as f-strings. Editing twelve files
would leave the thirteenth form — the one somebody adds next month — silently
403ing the first time it is submitted, which reads to a user as "the button does
nothing". Injecting in the one place every document is assembled means a form
cannot be written without a token. This is the same technique, and the same
reasoning, as Phase 7's `scope` injection inside `design.table()`.

Reading the token from a form body means consuming the body, so the middleware
buffers and replays it. Without the replay the handler downstream receives an empty
request.

`POST /login` is the one exception, recorded in the route inventory with its
reason: there is no session yet for a token to be bound to.

---

## 5. Tenancy

### 5.1 The model

```
Tenant
  ├── tenant_membership (user, role, status)
  ├── portfolios, clients, households
  ├── reports, snapshots, monitoring, alerts, activity
  └── API keys
```

Data belongs to a **tenant**. `user_id` survives on every table as provenance — who
made this — and is no longer the authorization key. That distinction is why
`list_portfolios` no longer filters by user: a portfolio belongs to a workspace,
and hiding a colleague's book from an admin looking at their own workspace is a
missing feature rather than a security boundary.

One membership per person per tenant, enforced by a unique constraint. Two rows
with different roles is a question with no answer, and whichever the query ordered
first would become the answer.

### 5.2 Roles

| Role | Adds |
|---|---|
| Viewer | Reads portfolios, analytics, reports, monitoring |
| Member | Builds portfolios, runs models, generates reports, runs the optimizer |
| Admin | Manages people and API keys, reads the audit log |
| Owner | Workspace settings |

Strictly nested — each contains the one below — so a promotion never removes
anything. A test asserts the nesting.

Two guards on membership changes:

- **no role above your own.** An admin who can mint owners is an owner with an
  extra step, and the extra step is not a boundary;
- **nobody changes their own role**, and **the last owner cannot be demoted**. A
  workspace with no owner has nobody who can appoint one, and it is reachable by a
  single ordinary click.

### 5.3 Enforcement: two layers, deliberately

**Row-level security in Postgres** is the primary mechanism, not a belt on top of
one. This application has roughly 150 hand-written SQL statements across eight
`db/*.py` modules, a great many of them reading a row by its bare primary key.
Retrofitting `AND tenant_id = %s` onto every one is a change no reviewer can verify
by reading, and a single miss is a cross-tenant read.

So the predicate lives in the database. Every owned table has a policy keyed on a
`ramos.tenant_id` session setting, and every one is `FORCE`d — without `FORCE`,
Postgres exempts the table owner, and this application connects as the role that
owns its tables, so the policies would be present, correct and completely inert.

The scope is attached to the **connection**, not to the query:
`ramos.db.engine.session()` reads a `ContextVar` set once per request by the
middleware and issues `set_config('ramos.tenant_id', …)` on connect. That is why
about ninety `with session() as conn:` call sites became tenant-scoped without
being touched.

With no tenant in scope, `ramos_tenant()` is NULL, `tenant_id = NULL` is NULL, and
nothing matches. **Unset means nothing is visible, never everything** — a property
of three-valued logic rather than of anything the migration remembered to do.

**Application-level policy** (`platform/policy.py`) is the second layer and answers
a different question. RLS says *which rows exist for this caller*; `decide()` says
*whether this caller may perform this action*. A viewer denied `portfolio.write` is
a different protection from a member of another tenant seeing no rows, and removing
either leaves a hole the other does not cover.

### 5.4 Indirect ownership

Child tables carry no tenant column; their policies walk the ownership path:

| Table | Path |
|---|---|
| `portfolio_version` | → `portfolio` |
| `position`, `cash_position` | → `portfolio_version` → `portfolio` |
| `tax_lot` | → `position` → `portfolio_version` → `portfolio` |
| `transaction` | → `portfolio` |
| `benchmark_component` | → `benchmark` |
| `comparison_subject` | → `comparison` |

Denormalising a copy of the tenant onto each child would make the policies simpler
and introduce a way for the copy to disagree with the parent. The paths are written
out one per table in the migration, which is also the answer to "what protects a
child object somebody requests directly".

### 5.5 System rows

`benchmark` and `scenario` ship a registry that belongs to nobody — five benchmark
definitions and four historical windows are part of the product. Those rows have
`is_system = true` and a NULL tenant, and a `CHECK` constraint makes the two
inseparable, so a NULL tenant can never be read as "shared with everyone" by
accident.

Their write policy permits a change only when **no tenant is in scope at all** —
which is a deployment operation (`ramos.jobs.seed`), never a request, because the
middleware installs a tenant on every authenticated request. That condition is the
distinction between "the product is being installed" and "somebody is using it",
and it is why registry seeding moved out of the request path in Phase 8.

### 5.6 Migrating the existing data

Migration `004`:

1. creates the tables and the `ramos_tenant()` function;
2. creates a `bootstrap` tenant and gives every existing user an owner membership;
3. adds a nullable `tenant_id` to thirteen tables and populates it;
4. **verifies coverage and refuses to continue if any row is unassigned**, then adds
   `NOT NULL`;
5. sets each `tenant_id` column's default to `ramos_tenant()`;
6. enables and forces RLS, and creates the policies.

Step 5 is what let a `NOT NULL` column be added to thirteen tables without editing
the thirty-odd INSERT statements that write to them. It is also a correctness
property: the default is the *same expression* the policy checks, so a row cannot
land in the wrong tenant — omit the column and it is right by construction, state
it wrongly and the `WITH CHECK` refuses.

Nothing is left NULL and interpreted as global. The verification step is a hard
failure precisely so that a partial migration cannot produce a table where NULL
means "everyone's".

---

## 6. Authorization and the route inventory

`platform/routes.py` is a machine-readable classification of every route: its
access class, the permission it requires, whether it needs a CSRF token, and
whether an API key may reach it.

**The default is deny.** `access_for()` returns `None` for an unclassified route
and the middleware refuses it — loudly in the log, blandly to the caller. Two tests
enforce the correspondence in both directions: every served route appears in the
inventory, and every entry still matches a real route. A route added without a
decision about who may reach it fails the suite instead of shipping open.

The anonymous surface is four routes: `GET /login`, `POST /login`,
`GET /api/health`, `GET /api/v1` (contract discovery), plus the static assets. A
test pins that list, so widening it is a deliberate edit.

Things that used to be anonymous and are not:

- `/docs`, `/redoc`, `/openapi.json` — off entirely unless `RAMOS_EXPOSE_DOCS`
  says otherwise, and authenticated when on. They are a complete map of the API;
- `/architecture` and `/uw-api-findings.md` — internal design documents;
- `/reports/{id}/print` — a full financial document. Knowing the id is not access;
- `/settings` — it describes the deployment;
- every market-data route, because an unauthenticated ingest surface is a free way
  to spend the vendor quota this deployment pays for.

### 6.1 What a refusal says

`Decision` carries two explanations. `reason` is written for an audit reader
("role viewer lacks portfolio.write", "object in tenant b12a…"); `public` is what
the caller is told. The public map is many-to-few on purpose, so "belongs to
somebody else" and "does not exist" are both **"Not found."** — otherwise the
application is an oracle for which identifiers exist in other workspaces.

---

## 7. Audit

`audit_event` is separate from Phase 7's `activity_event`. Activity records what a
user did to a portfolio, for the user; audit records who did what to which object,
for whoever has to answer that question later. Merging them would mean either that
product activity inherits an append-only constraint it does not need, or that
security records inherit activity's editability, which they must never have.

**Append-only, enforced by a trigger** on UPDATE, DELETE and TRUNCATE. "An admin
can read the audit log" and "an admin can edit the audit log" are different powers
and only the first exists. There is no update function in `db/platform.py` because
there is nothing for one to call.

Recorded: login success and failure, throttling, logout, password change, user
creation, membership and role changes, key creation and revocation, every
authorization denial, every public-API call, every MCP tool call.

Denials are recorded as well as successes, because a hundred failures is the
interesting event and it is invisible if only successes are logged.

**Secrets are scrubbed on the way in.** `_scrub()` redacts any field whose name
contains `password`, `secret`, `token`, `hash`, `credential` or `authorization`,
recursively. That is belt-and-braces over "do not pass secrets to this function":
call sites are written by people, and this is checked by a test.

`record_audit` never raises into its caller. An action that succeeded and then
reported failure because of its own bookkeeping — and rolled itself back — is worse
than a missing log line.

---

## 8. Login throttling

Two counters over a 15-minute window, with **different ceilings**:

| Counter | Ceiling | Defends against |
|---|---|---|
| Failures for one address | 10 | Guessing at one account |
| Failures from one source | 200 (20×) | Spraying many accounts from one place |

The first implementation took `max()` of the two, which read as "be strict about
whichever is worse" and was a brittle global lockout wearing a careful face: every
caller behind one address shares the second counter, so one person mistyping ten
times locked out everyone else on that address. That is the weapon §12 says not to
build, and it was caught by the test suite locking itself out.

`X-Forwarded-For` is ignored unless `RAMOS_TRUST_FORWARDED_FOR` is set. A caller
who can choose their own apparent address walks straight through a source-keyed
throttle by changing it on every attempt.

### 8.1 Account enumeration

A failed sign-in says the same thing whatever went wrong — wrong password, unknown
address, disabled account. It also takes the same *time*: `verify_password` burns an
equivalent Argon2 verification against a fixed dummy hash when there is no user, so
an early return cannot turn the form into a stopwatch oracle. A test asserts the
timing, not only the wording.

---

## 9. The public API

`/api/v1`, a deliberate surface rather than the internal routes published.

The internal `/api/...` payloads are the shape of a screen's needs — database
identifiers, engine status vocabularies, config hashes, debug fields — and they
change whenever a screen does. A published contract that moves every time somebody
edits a chart is not a contract.

So `pipeline/readonly.py` is a translation layer. Every response is built from
named fields; `PUBLISHED_METRICS` maps a published name to where the figure lives
internally, and that map is what has to be edited — deliberately — when the
internal shape moves.

| Property | |
|---|---|
| Credential | `ramos_sk_` + 256 random bits, SHA-256 stored, shown once |
| Scope | `analytics:read`, `portfolios:read`, `reports:read`, `scenarios:run` |
| Tenant | From the key. Never from a header, a parameter or a body |
| Writes | None. There is no write route |
| Errors | `{"error": {"code", "message", "request_id"}}` |
| Rate limit | 120/min, 12/min for analytical calls |

**A key's authority is its scopes intersected with its owner's role**, not their
union. A key created by a viewer with an `analytics:read` scope reads analytics; the
same key created by an admin still only reads analytics. Demoting the owner narrows
every key they hold without anyone having to remember to revoke them. A key whose
owner's membership is suspended stops working immediately.

Rate limiting counts from the audit trail, so the log is the counter and there is no
second store to fall out of step with it. Analytical calls are separated from plain
reads because one costs a second of CPU and the other a millisecond, and one number
for both is either too loose or useless.

A browser session may also read `/api/v1` — the same person, the same permissions,
and useful for exploration. What a session may **not** do is skip the key model:
key-authenticated calls are metered and audited as such, and an API key presented at
an internal browser route is refused rather than falling back to the cookie.

---

## 10. The MCP server

`python -m ramos.mcp.server`, over stdio, authenticated by an ordinary API key in
`RAMOS_MCP_API_KEY`.

Ten read-only tools: list and read portfolios, analytics, risk, alignment, options,
scenarios (list and run), reports (list and read).

Four properties:

1. **Identity comes from the credential.** No tool schema has a `tenant_id`, a
   `user_id` or a workspace name, and every schema sets
   `additionalProperties: false`, so a model asserting one is asserting something
   nothing reads. The dispatcher additionally filters arguments to the declared
   properties before calling.
2. **Every tool goes through `pipeline.readonly`** — the same functions the public
   API calls. The module contains no SQL and imports no `db` module except
   `db.platform` to resolve the key; a test asserts both.
3. **Nothing writes.** No mutation tool exists. §43 permits them with the same
   authorization and audit; a read-only surface is one whose safety can be argued
   from its shape rather than from its checks.
4. **No shell, filesystem, SQL or eval.** The tool list is closed; an unknown name
   is not routed anywhere.

Every call is authorized through `decide()` and audited as `mcp.<tool>`.

---

## 11. The optimizer

Three objectives over one feasible set, consuming Phase 4's `RiskState`.

**There is no second covariance engine.** `state.covariance` is the matrix the Risk
screen shows; `volatility_of` is the same function that produces the number on the
screen next door. A test asserts the module never calls `covariance_matrix`.

### 11.1 The feasible set

Every supported constraint reduces to a box plus one equality: `l ≤ w ≤ u`,
`Σw = T`. A locked holding is a bound whose lower and upper are equal; long-only is
a lower bound of zero; a cash floor is a total below one.

That set has an **exact** projection — `w_i = clamp(v_i − θ, l_i, u_i)` for one
scalar θ, found by bisection — and having one is what lets a projected-gradient
method be trusted here: every iterate is feasible, not merely converging toward
feasibility, so a run stopped early still returns a portfolio that honours its
constraints.

### 11.2 Minimum variance

Minimise `wᵀΣw`. Convex whenever Σ is PSD. Validated three ways:

| Check | Result |
|---|---|
| Two uncorrelated assets vs `σ₂²/(σ₁²+σ₂²)` | agrees to 1×10⁻⁹ |
| Two correlated assets vs `(v₂−c)/(v₁+v₂−2c)` | agrees to 1×10⁻⁸ |
| Three assets vs `Σ⁻¹1/(1ᵀΣ⁻¹1)` by Gaussian elimination | agrees to 1×10⁻⁷ |

The third is the strongest: a projected gradient and a linear solve are entirely
different algorithms, and agreement to eight figures is hard to achieve by two
matching mistakes.

### 11.3 Risk parity

Equalise CCTR, by cyclical coordinate descent on the convex surrogate
`min ½wᵀΣw − Σ bᵢ ln wᵢ`, whose stationary point has `wᵢ(Σw)ᵢ ∝ bᵢ` — which *is*
the equal-contribution condition, since σₚ is common to every holding. Each
coordinate has a closed-form update:

```
wᵢ = (−a + √(a² + 4σᵢᵢbᵢ)) / (2σᵢᵢ),   a = Σ_{j≠i} σᵢⱼwⱼ
```

Measured: on the real eight-holding book, **every CCTR share is exactly 0.125**,
and on a four-asset correlated matrix the spread between contributions is
7×10⁻¹⁶ after two sweeps.

**Long-only.** Risk parity with shorts is not well posed: a negative contribution
can be made equal to a positive one only by ignoring its sign, which is exactly the
Phase 4 error of taking absolute values to tidy a chart. The engine refuses rather
than solving a different problem.

The first implementation rescaled and re-projected on *every* sweep, which fought
the coordinate updates — each sweep moved a weight to its conditional optimum and
the rescale moved it somewhere else. It still returned equal contributions on two
assets, which is how it looked correct; on four correlated assets it returned a
spread of 1.8×10⁻² and a *negative* contribution. The descent now runs unnormalised
and is scaled once at the end.

### 11.4 Maximum Sharpe

Maximise `(wᵀμ − r_f)/√(wᵀΣw)`. Validated against `w ∝ Σ⁻¹(μ − r_f)` for the
uncorrelated case (agrees to 1×10⁻⁷) and against a local search over the feasible
set.

**Expected returns are never derived.** There is no expected-return model anywhere
in this system — §46, and Phase 7's rule that a realized return is what happened
rather than what will. Without an explicit vector the engine returns
`MISSING_EXPECTED_RETURNS` and no allocations. A *partial* vector is also refused,
by name: a blank is not a zero, and filling one in asserts that holding will return
nothing.

The risk-free rate comes from the same `RiskFreeCurve` Phase 2 uses for Sharpe,
averaged over the risk window, so an optimizer Sharpe and an analytics Sharpe rest
on the same rate.

### 11.5 The annualization bug

The covariance is annualized **once**, at the top of the engine, and everything
downstream is on that basis.

`RiskState.covariance` is periodic. Expected returns a user types are annual, and
`volatility_of` reports an annualized figure — so a Sharpe ratio built against the
periodic matrix divides an annual excess return by a *daily* volatility. The first
version did, and reported a Sharpe of **5.05** where the true figure was **0.32**: a
factor of √252.

The optimal weights were unaffected, which is what made it dangerous. Scaling a
covariance by a constant does not move the argmin of a variance or the argmax of a
Sharpe ratio, so every allocation looked right while every ratio beside it was
wrong. This is Phase 4's "periodic and annualized covariance are different types"
invariant, and Phase 8 walked straight into it.

### 11.6 A stricter matrix bar than the Risk screen's

Phase 4 treats `NEAR_SINGULAR` as usable, and for *reporting* it is: the volatility
of a given weight vector is well defined whatever the condition number. Optimising
is a different question. A degenerate direction is one along which the objective
does not change, so the "optimal" weights are arbitrary within it — and arbitrary in
a way a fourth decimal place of price data will flip, producing a completely
different allocation from the same portfolio tomorrow.

So the optimizer requires `MatrixStatus.OK`. Measured: the real eight-holding book
has condition number 199 and passes; a rank-deficient matrix reports one degenerate
direction and is refused with a message naming it. Nothing is shrunk and nothing is
projected — Phase 4's "measured, never repaired" rule holds here too.

### 11.7 A proposal is a proposal

`OptimizationProposal` carries weights and **no way to apply them**: no portfolio
id to write to, no `save`, no `version`. A test asserts the whole `ramos.optimize`
package contains no `INSERT`, no `UPDATE` and no import of `ramos.db`.

`/strategies/adopt` turns one into a portfolio, when a person clicks it, through
Phase 1's ordinary `save_version` — so the result is indistinguishable from one
typed into the builder and can be edited, compared and restored like any other. The
source version is not modified, replaced or archived.

Adopting uses the weights **the user was shown**, not a fresh optimisation. Re-running
would produce a different proposal if the data moved between page load and click, and
adopting something they never saw is worse than adopting something slightly stale. The
version note records the config hash it came from.

Every failure returns a refusal with no allocations. There is no code path that
returns the starting portfolio and calls it optimised.

---

## 12. Options

### 12.1 What the provider actually publishes

Verified against the live API before anything was built. The provider's options
endpoints were listed in `docs/uw-api-findings.md` as *available* and had never been
called; "available" and "works" are different claims.

| Endpoint | What it gives |
|---|---|
| `/api/stock/{t}/option-contracts` | Per contract: OCC symbol, delta, gamma, theta, vega, rho, IV, OI, volume, NBBO |
| `/api/stock/{t}/greeks` | Call and put Greeks per (expiry, strike) |
| `/api/stock/{t}/option-chains` | Every listed contract symbol (14,160 for SPY) |
| `/api/stock/{t}/expiry-breakdown` | 33 expiries with OI and volume |
| `/api/stock/{t}/interpolated-iv` | IV by tenor |

All present and working. Options with Greeks is built on real data.

### 12.2 The units — verified, not assumed

§60 calls Greek units a common silent-error area. They were established by
comparison with Black-Scholes at the provider's own quoted IV:

| Greek | Unit | Evidence |
|---|---|---|
| delta | per share, per $1 | put-call parity `Δc − Δp` = 1.001–1.010 across strikes |
| gamma | per share, per $1² | matches BS Γ at the quoted IV |
| **vega** | per share, **per 1 percentage point** of IV | ratio to BS vega-per-1.00 = **99.0–99.8** at 30/58/93 DTE |
| theta | per share, **per calendar day** | ratio to BS theta-per-year ÷ 365 = 1.05 |

Vega is the dangerous one: quoted per 0.01 of volatility rather than per 1.00, so a
portfolio vega aggregated without noticing is out by a hundred. `GreekUnits` records
the convention on every set and the screen states it beside every total.

A curiosity worth knowing: the provider quotes each leg from its own implied
volatility, so a call and a put at one strike do **not** share a gamma (0.01343
against 0.01557 on the tested strike). That is a real characteristic of the data,
not an error in this code.

### 12.3 A contract is not a share

Market value is `contracts × multiplier × price`, signed. Phase 1's `position_value`
is `quantity × price`, correct for every instrument the system held until now and
off by a factor of a hundred for this one — so `OptionPosition` carries its own
multiplier and computes its own value rather than reusing the equity path.

The multiplier is a **field**, defaulting to 100. An adjusted contract after a split
carries something else, and a literal hundred in an arithmetic expression is the
classic error.

Market value is not underlying notional (§59). A written SPY 700 put is a liability
of a few thousand dollars, not a position of seventy thousand. Exposure is reported
separately.

### 12.4 Signs

`contracts` is signed and every derived figure inherits it. Measured on a written
put: delta **+78.47** (a written put is bullish), theta **+50.34** (the writer
collects decay), vega **−215.17** (the writer is short volatility), market value
**−1,503**. Taking a magnitude anywhere would report a covered call as a second long
position.

### 12.5 Aggregation and coverage

Each total is `Σ (per-share Greek × contracts × multiplier)` over the positions that
*have* that Greek — and that set differs Greek by Greek, because a provider row can
carry a delta and no vega. So **each total reports its own coverage**, not the
portfolio's.

A total with no contributors is `None`, not zero. Zero is a claim that the book has
no exposure; `None` is the absence of a claim. Expired contracts leave every total
and are listed; unquoted contracts are excluded and named; a stale quote is included
and flagged, because excluding it would understate the book while using it silently
would misstate it.

### 12.6 Options are beside the risk model, not inside it

Option positions live in their own tables, not in `position`. Writing one into
`position` would make every Phase 2–7 number quietly wrong for that portfolio, in
two separate ways: by the multiplier, and by the whole of the convexity a linear
model has no term for.

**The disclosure**, stated on the screen rather than corrected:

> Phase 4's modeled volatility treats every holding as linear in its underlying.
> That is exact for shares and an approximation for options — good for small moves,
> and wrong by exactly the amount gamma measures for large ones. It carries no
> volatility factor, so vega risk is absent from it entirely.

Building a nonlinear risk model is a phase of its own. Presenting a linear one as
though it covered options is a wrong number that looks like a right one.

---

## 13. Multi-currency

### 13.1 The data reality

**The provider publishes no exchange rates.** `/api/forex/*` returns 404 — "Route
not found" — and the economy endpoint's indicator list is `gdp, gdp-per-capita,
treasury-yield, fed-funds, cpi, inflation, retail-sales, durables, unemployment,
payrolls`. Verified against the live API.

So the machinery is real and the source is manual. That is the honest answer to
§63: conversion is arithmetic that works when rates exist, entered under Settings,
rather than a three-letter label attached to unconverted values. It is the same
treatment Phase 7 gave tax: the computation exists so somebody who supplies data
gets a number, and nothing is invented in its absence.

### 13.2 The quote convention

One direction, chosen once and stated everywhere:

> **rate(BASE, QUOTE, day) = units of QUOTE per ONE unit of BASE**

`EUR/USD = 1.09` means one euro buys 1.09 dollars. Converting from EUR to USD
multiplies; the other direction divides. There is **one stored row per pair** — the
inverse is computed, never stored, because two rows that ought to be reciprocals are
two rows that can disagree.

An inverted rate is the worst error available here: it produces a number of
plausible size, in the right currency, and wrong. €100,000 reported as $91,743
instead of $109,000 looks entirely reasonable and is out by 19%.

### 13.3 FX-aware returns

A foreign holding's base-currency return is not the local return:

```
1 + r_base = (1 + r_local)(1 + r_fx)
r_base = r_local + r_fx + r_local·r_fx
```

The third term is the interaction, and dropping it is the common shortcut. It is
small on a quiet day and not small on the days that matter: a stock down 20% in a
month the currency also fell 10% loses **28%, not 30%**.

**Conversion happens at the price level, before returns are computed.** Converting
only the terminal market value leaves the history in local currency and produces a
return series that never saw the currency move — the exact failure §66 names.

Because the returns Phase 4 estimates its covariance from are then base-currency
returns, **currency risk is inside the risk estimate** rather than omitted. What the
model cannot do is *separate* the two: there is no currency factor in the
covariance, so no figure says how much of the risk is the currency and how much is
the asset. A screen may say "this volatility includes currency risk" and may not say
"currency contributes N% of it".

### 13.4 Missing is missing

`MAX_CARRY_FORWARD_DAYS = 0`. Not "a small number" — zero. Currency and equity
calendars differ, so a day the FX market did not trade genuinely has no rate, and
the temptation to fill it is precisely the temptation §55 warns about.

A day with no rate has no base-currency return. It is left out and **counted**, and
the coverage travels back to the caller so a partial conversion reports itself as
partial. No rate defaults to 1.0, none is carried forward, and no nearest day is
substituted.

A default of 1.0 is worse than an error because it is exactly right on the USD-only
book that most testing happens against.

### 13.5 Explicit, not implied

`portfolio.base_currency` and `security.currency` have existed since Phase 0 with a
default of `'USD'` and were never written by anything. Migration 005 backfills both
explicitly and makes them `NOT NULL`, so from here on `'USD'` means *somebody
recorded USD* rather than *nobody asked*. `price_bar` gains a currency column for
the same reason: a security's listing currency can be corrected, and re-reading it
from the security row afterwards would silently reinterpret history.

A USD-only book is unaffected: the identity conversion is exact and marked as the
identity rather than as a rate of 1.0 — different facts, and told apart.

---

## 14. Deployment

### 14.1 What this is and is not

The application server is Uvicorn. It is **not** a public ingress and should not be
one. Terminate TLS, and apply whatever rate limiting and IP policy the deployment
needs, in front of it — a reverse proxy, a tunnel, or a platform that provides both.

Before exposing this machine:

1. `RAMOS_ENV=production` (the default) so cookies are `Secure`;
2. `RAMOS_SESSION_SECRET` set to a real value — the application refuses to start
   without one outside development, because a per-process key makes two workers
   reject each other's CSRF tokens intermittently rather than plainly;
3. TLS in front, and `RAMOS_TRUST_FORWARDED_FOR=1` **only if** that proxy sets the
   header;
4. `RAMOS_EXPOSE_DOCS` left off;
5. bind Uvicorn to `127.0.0.1` and let the proxy reach it, rather than `0.0.0.0`;
6. database credentials and `UW_API_KEY` in the environment, never in source;
7. take a backup — `pg_dump -Fc` — before running migrations. Phase 8's migrations
   add `NOT NULL` constraints and enable row-level security, and while both are
   written to be re-runnable, neither is trivially reversible.

### 14.2 Connection pooling — the one thing worth doing before load

Measured on the development machine:

| | |
|---|---|
| Opening a Postgres connection | **~55 ms** |
| A query on an open connection | **0.145 ms** |
| The three authorization queries | **0.26 ms** total, all indexed |
| Connections per authenticated JSON request | **2** (was 1) |
| Connections per dashboard render | **7** (was 6) |

Authorization itself is cheap and is *not* an N+1: resolving a caller is three
queries — session, user, membership — on **one** connection, and the session lookup
is an index scan on a unique hash. What it costs is one extra connection per
request, because the middleware resolves identity before a handler opens its own.

The dominant cost is not authorization; it is that this application has never
pooled connections. `db.engine.connect()` opens a fresh one every time, which was
invisible when a screen made six and is merely more visible now that it makes
seven. Under any real concurrency the fix is a pool (`psycopg_pool`), configured at
the deployment boundary — the scope is set per connection by `_apply_scope`, so a
pooled connection is re-scoped on checkout and the isolation property is unchanged.

Left undone deliberately: adding a pool is a dependency and a lifecycle concern
that belongs with the deployment topology, and §73 says not to hard-code that into
domain code.

### 14.3 Security headers

Sent on every response:

| Header | Value |
|---|---|
| `Content-Security-Policy` | `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; form-action 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'` |
| `X-Content-Type-Options` | `nosniff` |
| `Referrer-Policy` | `same-origin` |
| `X-Frame-Options` | `DENY` |
| `Cross-Origin-Opener-Policy` | `same-origin` |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` (production only) |

The CSP is not a restriction the application had to be designed around — it is a
description of what it already did. This application serves its own CSS and JS as
real files and loads nothing from anywhere else. `script-src 'self'` with no
`unsafe-inline` is what makes it meaningful; `style-src` allows inline styles
because the screens set computed geometry (chart bar heights) as `style=`
attributes.

### 14.4 Errors

No response carries a stack trace, a SQL statement, an exception class, a
filesystem path or a DSN. Each carries an `X-Request-Id`, echoed in the body of an
error, and the detail is in the server log under that id.

A malformed identifier — a path parameter that is not a UUID — is answered as
**404, identically to a well-formed one that does not exist**. The queries are
parameterised, so nothing is injected; what was wrong was that Postgres raised
`InvalidTextRepresentation` and the result was an unhandled 500 carrying a database
error class.

---

## 15. What review found

Nine ECC agents ran across three gates: six read-only discovery agents before any
code was written, three review agents after the security layer, and three at the
final gate. Every finding below is real, was fixed, and has a test that fails
against the code as it was.

### The two that mattered most

**An admin could strip an owner's role.** `can_grant_role` refused *granting* a role
above the actor's — so an admin could not mint an owner — and nothing checked the
rank of the person being acted on. Setting an existing owner to viewer was
permitted, and repeated against every owner but one it leaves the admin the
effective top of a workspace they do not own. Escalation by subtraction, with the
guard against escalation by addition already in place. `set_status` had no rank
check at all and additionally revoked every session the target held.

Fixed with `outranks()`: an actor may not act on somebody whose current role is
above their own. Strictly greater, so peers may still manage peers.

**`adopt()` had never once worked.** `Holding` and `PortfolioDraft` are
`slots=True` dataclasses and therefore have no `__dict__`; the function used
`type(holding)(**holding.__dict__)` and raised `AttributeError` on every call. It
was the only path from a proposal into a portfolio and no test exercised it.

### The rest

| Gate | Finding |
|---|---|
| Security | `POST /api/securities/onboard` had no CSRF token, and the test meant to catch that accepted *any* route carrying a note — so a note describing side effects satisfied it. Now an explicit allowlist. |
| Python | The descent step grew by 1.6× per success with no ceiling. Past ~1500 successes it reaches infinity, and `inf × 0.5` is still infinity — so backtracking could never probe a smaller step and the method reported convergence at a point it had never examined. |
| Python | `_descend` reports any stationary point as converged, which is sound for a convex objective and not for the Sharpe ratio it is also used for. Maximum Sharpe now checks its own answer and reports `converged=False` outside the region where the guarantee holds. |
| Python | `min_weight` was silently dropped for a long/short book while `Constraints.active` went on reporting it as applied — a proposal whose own stamp asserted a constraint nothing enforced. Now refused, because a floor on position *size* is not a box constraint. |
| Python | The risk-parity long-only guard read the `long_only` flag; a locked holding takes the weight it already has whatever that flag says, so a pinned short walked past it. Now the test is whether the feasible set admits a short. |
| Python | `FxSeries.returns` carried `previous` across a gap, so a two-day currency move was reported as one day's return — inflating the FX volatility inside the covariance the risk model estimates. |
| Silent failure | `_risk_free` caught every exception and returned 0.0, with a comment claiming the fallback was disclosed. It was not: a rate of zero from a database outage looked exactly like a measured zero. |
| Final code | `float()` accepts `"nan"` and `"inf"`. Then `nan <= 0` is False, `abs(nan) < tolerance` is False, and **Postgres ranks NaN above every number**, so `CHECK (rate > 0)` accepts it. Three guards, one value, all bypassed. And the usual `x = x` trick does not work either — Postgres treats NaN as equal to itself. |
| Final code | `adopt` bypassed the validation gate every other write path uses, so a caller could save an allocation summing to 8.2 that the builder would refuse. |
| Accessibility | The administration screens existed only in the account menu, which JavaScript opens — so with scripting off they were present in the markup and unreachable. Now in the rail, permission-gated. |
| Accessibility | The audit filter marked its active option with a class that had no CSS rule and no ARIA, under the 24px target minimum, with no gap between items. Now the `segmented` component that already solved all three. |
| Accessibility | Phase 8's forms regressed to banner-only errors and lost everything typed on a refusal. Now the field is marked and the values come back — never the password. |
| Accessibility | Opening a menu never moved focus into it; the menus are rendered at the end of `<body>`, so the next Tab went into the page. Fixed in the shared handler, which also gained focus restoration on Escape. |
| Accessibility | `autofocus` on the sign-in field raced the `role="alert"` banner in the same fresh document. Dropped on any response that carries a banner. |

Two browser-only regressions were caught by the checks rather than by review: the
Content-Security-Policy blocked the page's own theme bootstrap (a flash of the
wrong theme on every load — exactly what §75 warns a too-strict policy does
silently), and the account chip overflowed a 390px viewport by 128px.

### What review confirmed rather than found

Worth recording because it was checked adversarially and held: no authentication
bypass, no session fixation, correct logout invalidation, no cross-tenant read or
write through any route or any direct SQL, correct child-table ownership paths,
append-only audit enforced by a trigger, no secret readable through any surface,
and no way for a model-supplied tenant identifier to reach the MCP service layer.

---

## 16. What Phase 8 does not do

- **No password reset by email.** This application sends no mail. Recovery is the
  bootstrap command.
- **No self-registration.** An admin creates accounts.
- **No SSO, no OAuth, no MFA.** Password and session only.
- **No tenant switching UI.** One active tenant per session; a person in two
  workspaces signs in to the first alphabetically. `switch_tenant` exists and is
  authorization-checked, and no screen calls it yet — §32 permits deferring this
  when multi-membership is not needed in v1.
- **No public API writes.** Every `/api/v1` route is a read.
- **No MCP writes.**
- **No automatic FX source.** The provider has none.
- **No nonlinear options risk.** Disclosed rather than approximated.
- **No expected-return model.** Max-Sharpe requires explicit assumptions.
- **No scheduler**, still. Phase 7's absence is unchanged.

---

## 17. Regression evidence

Every Phase 2–7 figure is unchanged for the existing single-tenant portfolio,
migrated to the bootstrap tenant:

| Phase | Pinned |
|---|---|
| 2 | CAGR 0.1717, volatility 0.2051, max drawdown −0.5510, hash `28d657096c2aba6261213eafe494f09d` |
| 3 | beta 0.9877, alpha 0.0570, 4,894 observations |
| 4 | modeled volatility 0.2055, PCA₁ 0.6185, hash `02197dbe7b81b89521c2eca50ee749b8` |
| 5 | portfolio 69, tolerance 51, gap 18, hash `89ff0dac756263f627b2e504e1b418c2` |
| 6 | GFC replay −0.5291, max drawdown −0.5505, 354 sessions |
| 7 | snapshot fingerprints, drift, transition, seeded Monte Carlo |

One nuance on Phase 5. The alignment config hash identifies the *inputs*, and the
investor's response set is one of them. Before Phase 8 there was one account, so
"the assessment" and "that account's assessment" were the same sentence; they are
not now. Read as the account that owns those responses, the hash is byte-identical.
Asking as a different person is a different question and legitimately produces a
different hash — which is the fingerprint doing its job rather than a regression.

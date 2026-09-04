# The Bloomberg enrichment handoff — state machine and architecture

**Status: approved architecture, Phase 1 largely implemented.** Section 10 says
exactly what exists and what each piece is verified by. What is still to build
is the A-prime admin controls, the agent API and the workstation agent itself.

Decision N1 is settled: **Option C is the production workflow**, with **A′ as a
temporary migration mechanism and a permanent emergency fallback**. This document
is the state machine that was asked for before implementation begins.

The target, stated as the operator's experience:

> Open Master Excel → Bloomberg Refresh All → wait → Save.

Nothing else. No download, no upload, no reconciling a security list.

---

## 1. The idea that makes A′ → C not a redesign

**One enrichment core, two transports.**

A′ and C are not two architectures. They are the same state machine with a
different courier: in A′ a person carries the bytes through a browser, in C an
agent carries them over HTTPS. Every rule that matters — what a generation is,
what validates, what activates, what an export quotes, what a stale submission
is refused for — lives in the core and is identical under both.

```
                    ┌─────────────────────────────────────────┐
   A′  browser ───► │                                         │
                    │   THE ENRICHMENT CORE                   │
                    │   generations · validation · snapshots  │ ──► export
   C   agent   ───► │   atomic activation · staleness rules   │
                    └─────────────────────────────────────────┘
```

Concretely: both submission paths converge on one function,
`pipeline.enrichment.activate_snapshot(...)`. A′ reaches it from a multipart
upload; C reaches it from a JSON payload. Building A′ first therefore builds
most of C, and the later work is an agent, two routes and a key scope — not a
change to how enrichment works.

That is the answer to *"design A′ now so that moving to C later does not require
redesigning the enrichment architecture."* The core is built once, now.

---

## 2. What does not exist today, and must

Today there is **no version concept anywhere in enrichment**:

- `enrichment_universe` is a per-tenant table recomputed from a query. It has no
  generation, and CLAUDE.md is emphatic that this is deliberate — "the universe
  is a query, never a ledger", so no lost event can leave it wrong.
- `security_enrichment` is keyed `(security_id, field, source)` and **mutated in
  place**, newest-wins. It is deliberately *not* tenant-scoped: values are facts
  about a security, shared across workspaces.
- The export reads that store live. Two exports minutes apart can quote
  different values with nothing recording which was which.

Three things are added. Nothing existing is removed or repurposed.

### 2a. Universe generation — *which securities must be refreshed*

```sql
enrichment_universe_generation (
    tenant_id      uuid    NOT NULL,
    generation     bigint  NOT NULL,     -- monotonic per tenant
    universe_hash  text    NOT NULL,     -- sha256 of the sorted security set
    spec_version   text    NOT NULL,     -- workbook layout + field set
    security_count integer NOT NULL,
    computed_at    timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, generation)
)
```

The generation advances **only when the content changes**. The sync already
computes the union; it now hashes it, compares against the current generation's
hash, and inserts a new row only on a difference.

This matters more than it looks. `sync_quietly` is scheduled as a background
task from **eleven mutating handlers** — every model save, every position edit.
Most of those do not change the union at all. If every sync bumped the
generation, the agent would rebuild the workbook continuously and the operator
would never reach a stable file to refresh.

**Rolling windows deliberately do not bump the generation.** The prior-year and
trailing-beta windows roll daily, so the BQL formula text differs every day. If
that fed the generation, the universe would appear to change every morning and
every in-flight refresh would look stale. A generation answers *which securities*;
the windows are a property of *when you refreshed*, recorded on the snapshot as
`source_as_of` and stamped in the workbook.

`spec_version` is the second, independent rebuild trigger: it changes when the
workbook layout or field set changes across a Ramos upgrade. The agent rebuilds
if **either** differs from its local workbook's stamp. Two triggers, one rebuild
path.

### 2b. Enrichment snapshot — *what an export quotes*

```sql
enrichment_snapshot (
    id                    uuid PRIMARY KEY,
    tenant_id             uuid NOT NULL,
    generation            bigint NOT NULL,   -- the universe it was refreshed against
    spec_version          text NOT NULL,
    status                text NOT NULL,     -- building | active | superseded | rejected
    payload_fingerprint   text NOT NULL,     -- sha256 of the submitted values
    transport             text NOT NULL,     -- 'browser' (A′) | 'agent' (C)
    submitted_by          uuid,              -- user, or the api_key id
    created_at            timestamptz NOT NULL,
    activated_at          timestamptz,
    value_count           integer NOT NULL,
    covered_securities    integer NOT NULL,
    notes                 jsonb NOT NULL DEFAULT '{}'
)

enrichment_snapshot_value (
    snapshot_id  uuid NOT NULL REFERENCES enrichment_snapshot(id) ON DELETE CASCADE,
    security_id  uuid NOT NULL,
    field        text NOT NULL,
    source       text NOT NULL,
    value_text   text,  value_num numeric(20,6),  value_date date,
    status       text NOT NULL,
    source_as_of timestamptz,
    PRIMARY KEY (snapshot_id, security_id, field, source)
)

-- Exactly one active snapshot per tenant, enforced by the database rather than
-- by the code that writes it.
CREATE UNIQUE INDEX enrichment_snapshot_one_active
    ON enrichment_snapshot (tenant_id) WHERE status = 'active';
```

A snapshot is a **frozen, per-tenant copy** of the values for that tenant's
universe. It duplicates rows from `security_enrichment` on purpose — roughly 24
securities × 12 fields = ~290 rows, so a daily snapshot for a year is ~105,000
rows and a few megabytes. That is a trivial price for the guarantee the brief
asks for: *the exact enrichment snapshot used by an export.*

`security_enrichment` keeps its current job unchanged — the latest known value
per security, shared across tenants, the thing the admin screen shows freshness
for. The snapshot is what an *export* quotes.

### 2c. Agent state — *observability, not authority*

```sql
enrichment_agent_state (
    tenant_id            uuid NOT NULL,
    agent_id             text NOT NULL,
    last_poll_at         timestamptz,
    known_generation     bigint,
    workbook_built_at    timestamptz,
    last_submit_at       timestamptz,
    last_result          text,
    PRIMARY KEY (tenant_id, agent_id)
)
```

Purely so the admin screen can say "the workstation agent last checked in 4
minutes ago and is on generation 37". **No decision reads it.** An agent that has
never reported is not thereby trusted or distrusted; every submission is
validated on its own terms.

---

## 3. The state machine

### 3a. Snapshot lifecycle

```
                    submit
   (nothing) ──────────────────►  building
                                     │
                    validation       │
              ┌──────────────────────┴──────────────────────┐
              │ passes                             fails    │
              ▼                                             ▼
           active ◄── supersedes ── (next active)        rejected
              │                                              │
              │ a newer snapshot activates                   │ terminal.
              ▼                                              │ the previous
          superseded                                         │ ACTIVE snapshot
                                                             │ is untouched.
```

**A rejected snapshot can never become active**, and that is structural rather
than procedural: activation is the single `UPDATE ... SET status='active'`
guarded by the partial unique index. A failed import writes a `rejected` row and
leaves the previous `active` row exactly where it was. There is no code path in
which a failure replaces a good snapshot.

### 3b. The handoff, end to end

```
  PM edits a model in Ramos/AWS
        │
        │  background sync recomputes the union
        ▼
  ┌──────────────────────────────────────────────┐
  │ union unchanged?  →  nothing happens.        │   ← the common case
  │ union changed?    →  generation N+1 inserted │
  └──────────────────────────────────────────────┘
        │
        │  AWS → WORKSTATION           (agent polls; see §5)
        ▼
  agent sees generation > its own
        │
        │  builds/updates the LOCAL master workbook using the
        │  EXISTING ramos.enrichment.workbook code, unchanged,
        │  stamping generation + universe_hash into Control!
        ▼
  operator: Open → Refresh All → wait → Save        ← the only manual step
        │
        │  agent detects the save (content hash, not mtime)
        ▼
  agent reads the workbook with the EXISTING reader,
  gets the resolved values, and posts them
        │
        │  WORKSTATION → AWS
        ▼
  ┌──────────────────────────────────────────────┐
  │ validate  →  build snapshot  →  activate     │
  │ atomically, or reject and change nothing     │
  └──────────────────────────────────────────────┘
        │
        ▼
  PM or Advisor clicks Download Excel
        │
        ▼
  Ramos model data  +  ACTIVE snapshot  →  advisor template
        →  resolved values pasted in, zero BQL
```

**Only the values cross the network. The .xlsx never does** — under Option C the
master workbook is created on the workstation, lives on the workstation, and is
read on the workstation. AWS holds the universe and the resolved values, and has
no copy of the file. (A′ is the exception, and is why it is temporary.)

---

## 4. The concurrency rule — a refresh outlives its generation

This is the case the brief asks to be defined explicitly, and it is the one that
would otherwise be resolved by accident.

**Situation.** The agent prepared a workbook for generation **N**. The operator
opens it and starts a Refresh All that takes twenty minutes. Meanwhile a
Portfolio Manager adds a holding, and AWS advances to **N+1**.

**Rule: the submission is accepted, activated, and labelled — not rejected.**

| | |
|---|---|
| The values submitted | real Bloomberg readings for the securities in N |
| Snapshot `generation` | **N**, recorded as submitted |
| `is_current` | **false**, because the tenant is on N+1 |
| Consequence for the export | usable, and it **names the securities in N+1 that the snapshot has no value for** |
| Next action | the agent immediately pulls N+1 and prepares the next workbook |

**Why accept rather than refuse.** The values are correct. Refusing would throw
away a completed Bloomberg refresh — expensive human time and terminal time —
because a security was *added*, which changes nothing about the readings already
taken. The thing that must never happen is claiming coverage for N+1, and that
is exactly what `is_current = false` plus the uncovered list prevents.

So: **a generation-N snapshot is never treated as complete for N+1.** It is
treated as complete for N and incomplete for N+1, which is what it is.

Two adjacent cases, for completeness:

- **A security was removed** between N and N+1. The snapshot then carries values
  nothing reads. Harmless: the export reads only the securities the current
  models hold.
- **The same generation is submitted twice** (an agent retry, or a second save).
  Idempotent by `payload_fingerprint`: an identical fingerprint for the same
  generation is a no-op that returns the existing snapshot. A *different*
  fingerprint is a legitimate re-refresh — new snapshot, supersede the old.

---

## 5. Why the agent polls, and how often

**Ramos has no scheduler, no worker queue and no job runner** — stated in
CLAUDE.md and true. And the workstation has no inbound path: it sits behind the
firm's network with no port open, which is the correct posture and not one to
change for this.

So AWS cannot notify the workstation, and the agent polls:

```
GET /api/agent/universe/head   →   {"generation": 37, "spec_version": "3"}
```

One row, a few bytes, every **5 minutes** by default. On a change it fetches the
full universe and rebuilds. Between changes it costs one trivial request — and
the poll interval is the *only* latency in the AWS → workstation direction, so
it is the one number worth tuning if a PM's edit needs to reach the workbook
faster.

In the other direction there is no polling at all: the agent watches the
workbook file and reacts to a save.

**The save is detected by content hash, not modification time.** This codebase
has already been bitten by filesystem timestamps — they are coarse, occasionally
wrong on a synced or network folder, and Excel's save sequence touches the file
more than once. A hash costs milliseconds on a 26 KB file and cannot report a
save that did not happen.

---

## 6. Staleness and the anti-clobber rules

The brief's requirement 11: *model edits must never be overwritten by a stale
workbook.* Five independent refusals, each covering a different way it could
happen.

| # | Refusal | Catches |
|---|---|---|
| 1 | Agent will not submit a workbook whose `Control!` stamp differs from the generation it prepared | a file swapped, restored from backup, or edited by hand |
| 2 | Server refuses a `generation` it never issued | a fabricated or corrupted payload |
| 3 | Server refuses `universe_hash` ≠ the hash recorded for that generation | an ancient workbook whose stamp happens to collide |
| 4 | Server refuses `generation < active_snapshot.generation` | a genuinely old refresh arriving after a newer one |
| 5 | Activation is one transaction behind a partial unique index | two submissions racing; a crash mid-activation |

Rule 4 uses `<`, not `<=`: submitting the **same** generation again is legitimate
— it is a re-refresh with newer Bloomberg values — and supersedes.

**The model is never touched by any of this.** Enrichment writes no portfolio,
version or position row. "A stale workbook overwrites a model edit" is not a
scenario that needs preventing at the data layer, because the two never share a
table; what the rules above protect is the *enrichment snapshot* from going
backwards, and the export from quoting coverage it does not have.

---

## 7. What A′ is, in exactly this model

A′ is the same state machine with the operator as the transport. It is worth
seeing that no rule changes:

| Step | C (agent) | A′ (browser) |
|---|---|---|
| Learn the generation | `GET /api/agent/universe/head` | the admin screen shows it |
| Get the workbook | agent builds it locally | **Download master** — server builds and stamps it |
| Refresh | Excel, on the workstation | Excel, on the workstation |
| Return the values | agent reads the file, posts JSON | **Upload refreshed master** — server reads the file |
| Validate | identical | identical |
| Activate | identical | identical |

The only real difference is *where the file is built and read*: on the
workstation under C, on the server under A′. Under A′ the server therefore keeps
its current openpyxl dependency and its `/var/lib/ramos/data` directory; under C
it needs neither, and the workbook never leaves the Bloomberg machine.

**A′ stays available permanently as an emergency path** — if the agent is broken
or the workstation is replaced, an owner can still download, refresh and upload
by hand. It is not the routine workflow once C exists.

---

## 8. The API surface

Four routes. Two are A′, two are C.

```
A′   GET  /admin/enrichment/master        download the current workbook
     POST /admin/enrichment/master        upload a refreshed one

C    GET  /api/agent/universe/head        {generation, spec_version}   ← the poll
     GET  /api/agent/universe             the full universe + field/window spec
     POST /api/agent/enrichment           {generation, universe_hash,
                                           payload_fingerprint, values[]}
```

**`/api/agent/*`, deliberately not `/api/v1/*`.** The public API is read-only by
construction — every route goes through `pipeline.readonly` and CLAUDE.md records
that as an invariant. The agent must *write*. Putting it on `/api/v1` would
either break that invariant or hide a write behind a read-only façade. A separate
path, separately classified in `platform.routes.ACCESS`, keeps both true.

### Who may call what

| Route | Authorization |
|---|---|
| `/admin/enrichment/*` | `TENANT_MANAGE` — **owner only**, and already the case today |
| `/api/agent/*` | an API key carrying a new `enrichment:sync` scope, and nothing else |

An **Advisor (`VIEWER`) and a Portfolio Manager (`MEMBER`) can do neither.** They
download the *advisor* workbook with `WORKBOOK_EXPORT`; the Bloomberg master is
not theirs to touch. That is the brief's requirement and it is already the
strictest tier in the system.

The agent's key is deliberately narrow: `enrichment:sync` grants the two agent
routes and no portfolio, client, report or admin capability. And a key's
authority is its scopes **intersected with its owner's role** — an existing rule
— so the key cannot outlive or exceed the account it belongs to.

Under Cloudflare Access the agent presents **two credentials**, the same
structure as the browser path: a Cloudflare service token to reach Ramos at all,
and the Ramos API key to be authorized inside it. `/api/agent/*` therefore needs
its own path-scoped Access application with a Service Auth policy — the same
treatment `/api/v1` needs, for the same reason.

---

## 9. The two domains stay separate, and the guard gets extended

Unchanged and non-negotiable:

```
DASHBOARD    Unusual Whales → Ramos engines → every screen, snapshot, report
EXCEL        Ramos universe → agent → Master Excel → Bloomberg/BQL → values
                            → agent → AWS snapshot → advisor Excel
```

`test_domain_isolation.py` greps every engine package for an enrichment import
and fails on the first hit. **The new snapshot tables and modules join that
list** — a snapshot is enrichment data wearing a new name, and it would be the
obvious back door. `enrichment.Source` still has two members and neither is
Ramos, so a computed figure has nowhere to claim it came from.

**Requirement 8 — "the advisor Excel must not require Bloomberg" — is already
true and already asserted.** The client export contains zero external-data
formulas, checked over the finished bytes, and every retained formula carries its
own cached result. What changes is only *which* enrichment values it quotes: the
active snapshot rather than the live store. The workbook it produces is the same
kind of file.

---

## 10. Implementation status

Phase 1 is largely built. What exists, and what it is verified by:

| Piece | Where | Verified by |
|---|---|---|
| Generations, snapshots, agent state | migration `012` | `test_enrichment_snapshots.py` |
| The migration boundary | migration `013`, `db.enrichment.epoch` | `test_enrichment_epoch.py` |
| Hashes, staleness rules, coverage | `enrichment/generation.py` | `test_enrichment_generation.py` |
| **The activation core** | `pipeline.enrichment.activate_from_values` | via the import and snapshot suites |
| Workbook stamp (`SCHEMA_VERSION` 3) | `enrichment/workbook.py` | round-trip, and `_as_generation` cases |
| `record_generation` in the sync | `pipeline.enrichment._sync` | measured live: 21 securities → generation 1 |
| A′ import → activation | `pipeline.enrichment.import_workbook` | `test_enrichment_bridge.py` |
| Export reads the active snapshot | `pipeline.export.read`/`render` | `test_enrichment_epoch.py` §9 |

Still to build: the A′ **download/upload controls** on the admin screen, then
`/api/agent/*`, the `enrichment:sync` scope, and the workstation agent.

### One thing the implementation settled that the design left open

The workbook had nowhere to carry a generation. `SCHEMA_VERSION` is now **3**,
adding `universe_generation` and `universe_hash` to the Control sheet — because
a refresh that cannot be tied to an issued generation is exactly what the state
machine refuses, so without the stamp there is no Option C at all.

Both are written as **text** with an explicit number format. A generation is an
identifier rather than a quantity, and Excel will render a long numeric hash in
scientific notation and hand the importer a different string than the one
written. The reader accepts whatever Excel gives back — int, float or string —
and returns *no stamp* rather than a guess for anything that is not a whole
number, because a wrong generation is worse than an absent one.

The bump forces one workbook rewrite per workspace. That is what
`_workbook_layout_is_old` exists for, and it is the expected cost of the
migration rather than a defect.

---

## 11. Build order

Both phases ship the same core; neither is thrown away.

**Phase 1 — now, for the migration window.**
Generations, snapshots, validation, atomic activation, the staleness rules, the
export pinned to the active snapshot, and the A′ download/upload controls on the
admin screen that already exists. This is what makes AWS usable on day one.

**Phase 2 — once AWS production is stable.**
The two agent routes, the `enrichment:sync` scope, and the workstation agent
itself — which runs the *existing* `ramos.enrichment.workbook` module unchanged,
so it is a client program rather than a second implementation.

No schema change between the phases. No re-architecture. Phase 2 adds a
transport to a core that is already carrying A′.

### What Phase 2 costs, stated honestly

A program that must run unattended on a Windows workstation: a scheduled task or
service, a credential on that machine, a log somebody reads, and a failure mode
where it stops and nobody notices until a workbook is stale. The admin screen's
agent-state row exists for exactly that, and the freshness reporting the export
already does is the backstop — a stale snapshot is *reported* on the `Export
Details` tab rather than silently quoted.

**And one thing Phase 2 does not solve.** Bloomberg's Refresh All remains manual.
There is no supported, licence-clean way to drive a BQL refresh headlessly that
this design should assume; if the firm's Bloomberg representative confirms one
exists, it slots in at exactly one place — the agent triggers it instead of
waiting for a save — and nothing else in this document changes.

---

## 12. The migration boundary, and the one-time fallback

An export reads the **active snapshot**. A workspace that has never had one —
because it predates snapshots entirely — may temporarily read the legacy
`security_enrichment` store instead, so the AWS cutover does not blank eleven
columns on the first download.

**That compatibility path ends permanently at the first successful activation.**

```
   PRE-SNAPSHOT WORKSPACE          POST-FIRST-ACTIVATION WORKSPACE
   no epoch row                    epoch row exists
        │                                │
        ▼                                ▼
   legacy store allowed            active snapshot ONLY, forever
                                   ── missing?    reported, not backfilled
                                   ── invalid?    reported, not backfilled
                                   ── incomplete? reported, not backfilled
```

**The boundary is a durable write-once row, not an inference.**
`enrichment_epoch` holds `first_activated_at`, `first_snapshot_id` and
`first_generation`, written inside the activation transaction with
`ON CONFLICT DO NOTHING`.

It is deliberately **not** derived from `active_snapshot() is None`, and that is
the single most important decision in this section. Those are different
questions. An active snapshot can be absent because of a defect, a corrupted
row, a half-applied migration, or a future administrative supersede — and every
one of those would silently reopen the legacy read path on a workspace that
crossed months ago, while the provenance said nothing was wrong.

Write-once is enforced by the code and asserted by tests: there is no `UPDATE`
and no `DELETE` against the table anywhere, and the only `INSERT` is in
`db/enrichment.py`. A reversible boundary is one an incident-response session
reopens at 2am to "get the export working".

### Provenance makes the two paths impossible to confuse

Every export records which read path produced it. `EnrichmentRead.provenance()`
returns the same keys either way, so a missing `snapshot_id` is a fact a reader
is *told* rather than one they have to notice:

| Key | Snapshot export | Legacy export |
|---|---|---|
| `enrichment_source` | `snapshot` | **`legacy_live_store`** |
| `snapshot_id` | the uuid | `null` |
| `generation` | e.g. `37` | `null` |
| `activated_at` | when it became active | `null` |
| `universe_hash` | the digest | `null` |
| `uncovered` | securities with no value | `[]` |

Two workbooks from different read paths cannot look identical in their
provenance, which is the property the whole fallback is conditional on.

### Scheduled for removal

The legacy branch is compatibility scaffolding and is marked as such in
`read_for_export` — a test asserts the marker is there, because scaffolding
nobody labelled is scaffolding that stays. Once every production workspace has
crossed, delete the branch and `SOURCE_LEGACY` with it.

**The legacy store itself stays**, for rollback and migration verification. What
must not survive is its being a *hidden production read path*, and that is what
the epoch row prevents.

---

## 13. Open question for you

**How long should a snapshot's history be kept?** Every activation writes ~290
rows, so retention is measured in megabytes rather than gigabytes, and keeping
everything is defensible. But "which values did the March report quote" is only
answerable if the March snapshot still exists — and that is the same guarantee
Phase 7 makes for analysis snapshots. Recommendation: **keep them all**, and
revisit if it ever exceeds a gigabyte, which at this rate is about forty years.

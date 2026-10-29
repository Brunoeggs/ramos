# Developing Ramos on a second computer

How to clone this repository onto another Windows machine, get a working local
environment, and build the same production artifact AWS is deployed from.

Nothing here changes the deployment architecture. The artifact is still built by
the `git archive` command in [`deploy/aws/README.md`](../deploy/aws/README.md)
§4a, from a commit, and that is deliberately the only place it is written down —
two copies of a packaging command drift, and the one that drifts is the one
nobody re-read.

**The repository holds everything needed to develop and to build a release. It
holds nothing needed to *run* production**: no secret, no database contents, no
tunnel credential. Those live on the production host and in SSM, and the
sections below say what each machine has to supply for itself.

---

## 1. What has to be on the machine first

| | |
|---|---|
| **Python 3.11 or newer** | `requires-python = ">=3.11"` in `services/analytics/pyproject.toml`. |
| **PostgreSQL 17** | Local, for development only. Production is RDS and is never a development target — see §6. |
| **Node 20+** | Only for the browser-check scripts in `scripts/*.mjs`. The application ships no JavaScript build step and needs none of this to run. |
| **Git** | |
| **VS Code** | |

**Use the same Python minor version on both computers.** This is not tidiness.
`pyproject.toml` declares 3.11 as the floor while the original workstation runs
3.14, and that gap has already shipped one defect: an f-string nesting a
single-quoted expression is a `SyntaxError` on 3.11 and perfectly legal on 3.14,
so it ran green on one machine and would have failed on the other. Check with
`python -V` on each before you start, and if they differ, develop against the
lower one.

---

## 2. Clone and open

```powershell
cd $HOME\Desktop
git clone https://github.com/<your-account>/<your-repo>.git ramos
cd ramos
code .
```

The folder name is yours to choose, but `scripts/start.ps1` and `start.bat`
resolve everything relative to the repository root, so no path is baked in.

VS Code needs no workspace file. There is no `.vscode/` directory in the
repository on purpose: editor settings are per-person, and committing them makes
one person's font size everybody's merge conflict.

---

## 3. Python environment

The virtual environment lives at the **repository root**, as `venv/`, and is
gitignored. Every command in `CLAUDE.md`, `start.ps1` and the READMEs spells it
`venv\Scripts\python.exe`, so creating it anywhere else means editing all of
them.

```powershell
py -3.11 -m venv venv
venv\Scripts\python.exe -m pip install --upgrade pip
venv\Scripts\python.exe -m pip install -e "services/analytics[dev,api,db]"
```

The three extras are not optional in practice: `api` is the web application,
`db` is the Postgres driver, `dev` is the test suite. `requirements-production.txt`
is the pinned *runtime* set the EC2 host installs and is deliberately narrower —
it omits `pytest`, `openpyxl` and `pyyaml`. Do not use it for development.

Browser-check tooling, only if you intend to run `npm run inspect` and friends:

```powershell
npm install
```

---

## 4. Local database

Development runs against a local Postgres. `pgcrypto` has to exist before the
schema applies, and only a superuser can create it:

```powershell
psql -U postgres -c "CREATE ROLE ramos LOGIN PASSWORD '<a local password>';"
psql -U postgres -c "CREATE DATABASE ramos OWNER ramos;"
psql -U postgres -d ramos -c "CREATE EXTENSION IF NOT EXISTS pgcrypto;"
```

Then apply the schema and every migration, and seed the reference data:

```powershell
venv\Scripts\python.exe -m ramos.jobs.migrate
venv\Scripts\python.exe -m ramos.jobs.seed
venv\Scripts\python.exe -m ramos.jobs.verify_database
```

**There is no default account, and a test asserts there is not.** Create the
first one deliberately:

```powershell
venv\Scripts\python.exe -m ramos.jobs.bootstrap --secret
venv\Scripts\python.exe -m ramos.jobs.bootstrap --email you@example.com
```

The first command prints a session secret for `RAMOS_SESSION_SECRET`; the second
creates the account and makes it an OWNER of the bootstrap workspace.

Your local database starts **empty of portfolios**. It is not a copy of
production and must not become one: production holds real client model
portfolios, and `docs/owner-recovery-runbook.md` is the only sanctioned path to
production data.

---

## 5. Configuration

```powershell
Copy-Item .env.example .env
```

`.env` is gitignored on both machines and has to be filled in on each. Every
value in `.env.example` is a placeholder; the comments beside each one explain
what it changes. The four that matter on a fresh machine:

| | |
|---|---|
| `DATABASE_URL` | Your **local** database, not RDS. |
| `RAMOS_SESSION_SECRET` | From `jobs.bootstrap --secret`. Generate a *different* one per machine; it is local-only. |
| `UW_API_KEY` | Your Unusual Whales key. Advanced+ tier — the `/api/economy/*` endpoints supply the risk-free rate. |
| `RAMOS_ENV` | `development` locally. It defaults to `production`, which marks the session cookie `Secure` and so breaks sign-in over plain `http://127.0.0.1`. |

Write `.env` with no BOM. Windows PowerShell 5.1's `Set-Content -Encoding utf8`
adds one, `config._load_dotenv` reads the file as UTF-8 without stripping it, and
`str.strip()` does not remove U+FEFF — so the **first key in the file** silently
never loads. `Copy-Item` is safe; if you rewrite the file from a script, use
`[System.IO.File]::WriteAllText`.

---

## 6. Running it, and the one rule about tests

```powershell
.\start.bat                 # serve on http://127.0.0.1:8000 and open a browser
.\start.bat offline         # the tests that need no database or network
.\start.bat stop
```

The equivalent bare command, and what `start.ps1` runs:

```powershell
venv\Scripts\python.exe -m uvicorn ramos.api.app:app --host 127.0.0.1 --port 8000
```

Every screen requires a signed-in caller; an anonymous request lands on
`/login`.

**Never point the test suite at production, and clearing the shell variable does
not prevent it.** `Remove-Item Env:\DATABASE_URL` clears the override and
`config._load_dotenv` then puts `.env`'s value straight back on the first
`import ramos`. `tests/dbguard.py` runs before collection and refuses any target
that is not a loopback host with a non-production `RAMOS_ENV`; it is fail-closed
on a host it cannot classify. `RAMOS_TEST_TARGET_IS_DISPOSABLE=1` releases it,
and the name is the assertion you are making. The full suite takes over thirty
minutes — run a module, not the suite, while you work.

---

## 7. Claude Code

`CLAUDE.md` at the repository root is the map and is committed, so both machines
get the same guidance. So is `.claude/settings.json`, which carries the
permission allow-list and the plugin configuration — no secrets.

What is **not** committed, and is restored per machine:

- `.claude/skills/` and `.agents/` — about 4 MB of skill markdown, restored from
  the committed `skills-lock.json`. They are gitignored for a second reason
  beyond size: they produce large numbers of false matches for frontend terms
  like `spacing`, `transition` and `easing`, and search tools skip ignored paths.
- `.claude/settings.local.json` — per-machine overrides.
- `.serena/` — Serena's index cache and a project file that records absolute
  paths from the machine that wrote it.

---

## 8. Building the production artifact

Identical on either computer, because `git archive` emits **tracked files from a
commit** rather than the working directory. Every mtime comes from the commit, so
the same commit produces the same bytes and the same SHA-256 anywhere — and the
exclusion of `.env`, `venv/`, `node_modules/`, the Bloomberg workbook and the
release artifacts is structural rather than a list somebody maintains.

The command is in [`deploy/aws/README.md`](../deploy/aws/README.md) §4a. Run it
from a clean tree at the commit you intend to ship, and check the result:

```powershell
git status --short                     # must be clean
tar -tzf ramos-ec2-app-<sha>.tar.gz | Measure-Object -Line
sha256sum ramos-ec2-app-<sha>.tar.gz
```

The artifact lands at the repository root and is gitignored by four anchored
rules. Do not widen them to a bare `*.tar.gz`: they are anchored with a leading
`/` precisely so they cannot hide a `.py`, `.sql` or `.css` file somewhere in the
tree.

**The two approved PDFs are deliberately not in the archive.**
`services/analytics/src/ramos/api/assets/docs/` holds the User Manual and the
Compliance Review Memorandum, `api/documentation.py` serves them to signed-in
staff, and both are withheld from the repository — so no build cut from a clone
contains them. `git archive` reads the **commit**, not the working directory, so
copying them back into that folder does not put them in the tarball. A release
meant to carry them has to place them on the host separately, after the archive
is extracted.

Nothing breaks without them. `user_manual_published()` reads the filesystem, so
a build that does not contain a document does not offer one — which is the state
that route was written for.

**Building is not deploying.** The deployment steps, the service cutover, the
health check and the rollback are `deploy/aws/README.md`, and the restart
interrupts anyone mid-edit.

---

## 9. Working across the two computers

```powershell
git pull --ff-only          # start of a session
# ... work ...
git add -A
git commit -m "..."
git push
```

`--ff-only` on the pull is worth the habit: with one person on two machines, a
merge commit means you left work uncommitted somewhere, and finding out at the
pull is cheaper than finding out at the merge.

Three things that do **not** travel, and must be set up once per machine: `.env`,
`venv/`, and the local database. None of them is in the repository and none of
them should be.

Before committing, glance at `git status` for anything that should not be there.
The ignore rules cover the known shapes — dotenv files, keys and keystores,
`data/`, exported client workbooks (`Ramos_*.xlsx`), the Bloomberg master
workbook, tunnel credentials, release artifacts — but a rule only covers a shape
somebody has already thought of. **A secret removed in a later commit is still in
the history**, and history is what a clone copies.

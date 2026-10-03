"""The Bloomberg master must never become an input to Ramos's own analytics.

Ramos has two data domains and they have different authoritative sources. The
dashboard's figures come from Unusual Whales through Ramos's own engines. The
Bloomberg master enrichment workbook supplies reference fields for the client Excel
deliverable, because that workbook has to reproduce a presentation the firm's
clients have always received.

Both are correct and they are allowed to disagree — the firm's template asks
Bloomberg for a *raw daily beta against the SPX index over a fixed twelve-month
window*, and Ramos computes an OLS slope against the benchmark ETF's total-return
series over the portfolio's own shared calendar. Different reference, different
convention, different window. Reconciling them is a separate exercise; letting
either leak into the other destroys the information.

Today the domains are separated **by omission** — there is simply no edge in the
import graph from an engine to the enrichment package. Separation by omission is
the kind that ends quietly, in a one-line import added by somebody solving a
different problem, and nothing would fail. So it is asserted.

A source grep rather than a runtime check, deliberately, and for the same reason
`test_export_recalc.py` greps the client-export modules for `openpyxl`: this suite
imports the whole library, so a runtime `sys.modules` check would pass however the
imports were arranged.

See `docs/two-analytical-domains.md`.
"""

from __future__ import annotations

import pathlib
import re

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "ramos"

#: The Ramos analytical domain: pure engines plus the one batched-read module that
#: feeds them. Every figure the dashboard shows about risk or return is computed in
#: here, and none of it may consult the Bloomberg master.
#:
#: `db/analytics.py` is in the list and the other `db/` modules are not, because it
#: is the read path the engines are given their inputs through — the place a
#: "just fall back to the enrichment value" shortcut would be most tempting and
#: least visible.
ENGINE_PACKAGES = (
    "analytics",
    "risk",
    "comparison",
    "scenarios",
    "alignment",
    "cockpit",
    "benchmarks",
    "marketdata",
    "portfolio",
    "optimize",
    "options",
    "fx",
)

ENGINE_MODULES = ("db/analytics.py", "db/risk.py", "db/benchmarks.py")

#: Both spellings of every route into the enrichment package. `import x.y` and
#: `from x import y` are different lines and a test that only knew one of them
#: would be worth less than no test, because it would read as protection.
_FORBIDDEN = re.compile(
    r"""^\s*(?:
          from\s+ramos\.enrichment
        | from\s+ramos\.enrichment\.\w+
        | import\s+ramos\.enrichment
        | from\s+ramos\.db\s+import\s+(?:[\w\s,]*\b)?enrichment
        | from\s+ramos\.db\.enrichment
        | import\s+ramos\.db\.enrichment
        | from\s+ramos\.pipeline\s+import\s+(?:[\w\s,]*\b)?enrichment
        | from\s+ramos\.pipeline\.enrichment
        | import\s+ramos\.pipeline\.enrichment
      )\b""",
    re.VERBOSE,
)

#: The only modules allowed to read the enrichment store, and why. A fourth name
#: appearing here without a reason beside it is the change this test exists to make
#: somebody argue for.
SANCTIONED = {
    "pipeline/export.py": "builds the client workbook -- the one delivery path",
    "pipeline/batch.py": "the same workbook, many models",
    "api/enrichment.py": "the admin screen that drives the master workbook",
    "api/portfolios.py": "schedules the universe sync after a model save",
    "api/views.py": "the same, from the builder",
    "api/models.py": "the same, from the model screens",
    "pipeline/refresh.py": "records a vendor reading into the store",
    "db/enrichment.py": "the store itself",
    "pipeline/enrichment.py": "the orchestration",
    # The workstation agent, which is a *transport* for the master workbook and
    # not a new opinion about what is in it. All three are on the Bloomberg side
    # of the line by construction: they move values the terminal produced, and
    # none of them computes, derives or substitutes one.
    #
    # `activate_from_values` is the single entry both transports converge on --
    # the operator's browser upload and the agent's POST -- so the agent adds a
    # courier rather than a second path into the store, and the validation,
    # generation rules and atomic activation are the same code either way.
    "api/agent.py": "the agent's three routes; hands values to the one activation core",
    "agent/runner.py": "reads the workbook the operator refreshed, on the workstation",
    "agent/__main__.py": "the agent's entry point",
    # The ETF drill-down. These two import `enrichment.etf`, which is the pure
    # CONTRACT -- what a fund field is, what a percent means, which bucket a
    # constituent's weight counts toward -- and neither reads
    # `security_enrichment`, `db/enrichment.py` or any stored advisor value.
    #
    # The argument for admitting them, since that is what this table is for.
    # The two-domain rule exists because a Bloomberg *statistic* and a Ramos
    # statistic of the same name are different measurements: the master's beta
    # is raw daily against SPX over a fixed year, Ramos's is an OLS slope
    # against a benchmark ETF over the book's own calendar, and averaging them
    # under one heading destroys both. Nothing of that kind crosses here. A
    # fund's composition is not a second opinion about a number Ramos computes;
    # it is reference data Ramos has always consumed, from Unusual Whales, and
    # Bloomberg is a second SOURCE for the same physical quantity rather than a
    # second definition of it. `db/risk.py` deliberately does NOT appear in
    # this table for exactly that reason: it needed one shared string and
    # `marketdata/sources.py` was created so an engine read-path would not have
    # to cross the line to get it.
    "pipeline/funds.py": "reads the ETF contract -- units, buckets -- never the store",
    # RC16.1. The modeled historical stress asks `etf.is_fund_candidate` which
    # of a book's holdings are worth looking for a composition for -- the same
    # predicate `pipeline/enrichment.py` uses to decide which securities the
    # master workbook requests one FOR, which is why it must be the same
    # function and not a second list of asset types. It reads nothing else from
    # the package, and it reaches no stored advisor value: the compositions it
    # then loads come from `db/risk.py`, which is market reference data Ramos
    # has consumed since Phase 0 and which deliberately does not appear in this
    # table. No Bloomberg STATISTIC crosses, which is what the rule is about.
    "pipeline/scenarios.py": "asks the ETF contract which holdings are funds",
    "api/funds.py": "the drill-down screen; orders the exposure buckets",
    # The advisor's model sheet, and the same crossing as `pipeline/funds.py`
    # one line up: it imports `enrichment.etf.is_confirmed_fund` to decide
    # whether a ticker offers the fund drill-down, and nothing else from the
    # enrichment package. It reads no stored advisor value directly.
    #
    # The Bloomberg columns it DISPLAYS reach it through
    # `pipeline.export.read`, which is the sanctioned delivery path at the top
    # of this table -- so the advisor screen and the client workbook resolve
    # one record set through one crossing, which is the arrangement the
    # two-domain rule wants. A second resolve here would be a second opinion
    # about the same twelve fields.
    #
    # `advisor/modelsheet.py` is deliberately NOT in this table and must not
    # need to be: it is pure, and it receives figures rather than fetching
    # them.
    "pipeline/advisor.py": "reads the ETF contract for the drill-down gate; "
                           "its Bloomberg columns come through pipeline/export.py",
}


def _python_files():
    for package in ENGINE_PACKAGES:
        root = SRC / package
        if not root.exists():
            continue
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            yield path
    for relative in ENGINE_MODULES:
        path = SRC / relative
        if path.exists():
            yield path


def _offenders(path: pathlib.Path) -> list[str]:
    source = path.read_text(encoding="utf-8")
    return [
        line.strip()
        for line in source.splitlines()
        if _FORBIDDEN.match(line)
    ]


# ============================================ 1. the engines cannot reach Bloomberg


def test_no_engine_module_imports_the_enrichment_package():
    """The whole point, in one assertion.

    A hit here means a Bloomberg-sourced figure can reach a dashboard screen, a
    stored snapshot or a report — and that a beta on the Risk screen may silently
    become the firm's Bloomberg beta rather than Ramos's own second opinion.
    """
    found = {}
    for path in _python_files():
        offenders = _offenders(path)
        if offenders:
            found[str(path.relative_to(SRC))] = offenders
    assert found == {}, (
        "these modules are in the Ramos analytical domain and must not read the "
        f"Bloomberg master: {found}"
    )


def test_the_engine_list_is_not_empty_and_the_files_are_real():
    """A guard on the guard.

    The assertion above passes trivially if `_python_files()` yields nothing —
    a renamed package, a moved `src` root, a typo in `ENGINE_PACKAGES`. It has
    happened to this kind of test before, and a green grep over zero files is
    worse than no test at all.
    """
    files = list(_python_files())
    assert len(files) > 40, f"only {len(files)} engine files found; the list is stale"
    for relative in ENGINE_MODULES:
        assert (SRC / relative).exists(), relative
    for package in ENGINE_PACKAGES:
        assert (SRC / package).is_dir(), package


def test_the_pattern_actually_matches_every_spelling():
    """And a guard on the regex, which is the part most likely to be quietly wrong."""
    for line in (
        "from ramos.enrichment import types",
        "from ramos.enrichment.types import Field",
        "import ramos.enrichment",
        "from ramos.db import enrichment",
        "from ramos.db import enrichment as store",
        "from ramos.db.enrichment import store_value",
        "from ramos.pipeline import enrichment",
        "from ramos.pipeline import enrichment as enrichment_pipeline",
        "from ramos.pipeline.enrichment import resolve",
        "    from ramos.pipeline import enrichment",
    ):
        assert _FORBIDDEN.match(line), line
    for line in (
        "from ramos.analytics import analyze",
        "from ramos.db import analytics as analytics_store",
        "# from ramos.enrichment import types",
        "from ramos.pipeline import risk as risk_pipeline",
    ):
        assert not _FORBIDDEN.match(line), line


# ============================================ 2. the crossing points are declared


def test_every_module_that_reads_the_store_is_a_declared_crossing_point():
    """The reverse direction: who *does* import it, and is that still the list?

    Not a prohibition — a census. A new name appearing here is not necessarily
    wrong, but it is a decision about the architecture and it should have to be
    made on purpose rather than noticed later.
    """
    actual = {}
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = str(path.relative_to(SRC)).replace("\\", "/")
        if relative.startswith("enrichment/"):
            continue  # the package's own internals
        if _offenders(path):
            actual[relative] = True
    unexpected = sorted(set(actual) - set(SANCTIONED))
    assert unexpected == [], (
        "these modules newly read the Bloomberg master; add them to SANCTIONED "
        f"with a reason, or remove the import: {unexpected}"
    )


# ============================================ 3. the store cannot hold a Ramos figure


def test_there_is_no_ramos_source_to_store_a_ramos_figure_under():
    """`enrichment.Source` has two members and neither is Ramos.

    The third line of defence, and the cheapest. A derived value has nowhere to
    claim it came from, which is why `Value.origin` exists to carry the name an
    operator is shown instead.
    """
    from ramos.enrichment.types import Source

    assert {s.name for s in Source} == {"BLOOMBERG", "VENDOR"}, [s.name for s in Source]


#: Every table that holds Bloomberg-sourced enrichment. All of them are reached
#: through `db/enrichment.py` and nowhere else.
#:
#: The snapshot tables joined this list the day they were created, before any
#: statement was written against them — deliberately, because a snapshot is
#: enrichment data wearing a new name and is the obvious place for the
#: separation to be lost by accident. `enrichment_universe_generation` is here
#: too: it is not values, but a query against it from an engine would mean an
#: engine had started caring which securities Bloomberg covers.
ENRICHMENT_TABLES = (
    "security_enrichment",
    "enrichment_snapshot",
    "enrichment_snapshot_value",
    "enrichment_universe_generation",
    "enrichment_agent_state",
    # The migration boundary. It holds no value, but an engine querying it would
    # mean an engine had started caring which read path the *export* uses --
    # which is the two domains touching by a different route.
    "enrichment_epoch",
)


@pytest.mark.parametrize("table", ENRICHMENT_TABLES)
def test_the_store_is_reached_through_one_module(table):
    """Every enrichment statement lives in `db/enrichment.py`.

    So the DB-level vocabulary guards — the `se_field` and `esv_field` CHECKs —
    cannot be bypassed by a query written somewhere else. Parametrized rather
    than looped so a failure names the table.
    """
    writers = []
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        source = path.read_text(encoding="utf-8")
        if table not in source:
            continue
        relative = str(path.relative_to(SRC)).replace("\\", "/")
        if relative == "db/enrichment.py":
            continue
        # A mention in a comment or a docstring is not a query, and the test has
        # to be able to tell. The earlier form looked for a SQL verb within 400
        # characters of the table name, which flags ordinary prose: a docstring
        # saying "delete it once every workspace has crossed; the
        # `enrichment_epoch` row can stay" matched, because "delete" is in it.
        #
        # A table name in a *query* appears in one of four syntactic positions.
        # Matching those is both stricter than the verb-proximity rule -- prose
        # almost never puts a bare table name straight after FROM or INTO -- and
        # more complete, since it catches a JOIN the old pattern could miss when
        # the verb was more than 400 characters away.
        if re.search(
            rf"\b(?:FROM|INTO|UPDATE|JOIN)\s+{table}\b",
            source,
            re.IGNORECASE,
        ):
            writers.append(relative)
    assert writers == [], f"SQL against {table} outside its store: {writers}"


def test_the_enrichment_table_list_matches_the_schema():
    """A guard on the guard, and the one that would otherwise rot silently.

    A new enrichment table added to a migration and not to `ENRICHMENT_TABLES`
    is a table no isolation test covers — and nothing about the test above would
    fail to say so. This reads the migrations instead.
    """
    migrations = SRC / "db" / "migrations"
    created = set()
    for path in sorted(migrations.glob("*.sql")):
        sql = path.read_text(encoding="utf-8")
        for match in re.finditer(
            r"CREATE TABLE IF NOT EXISTS\s+(security_enrichment|enrichment_\w+)", sql
        ):
            created.add(match.group(1))

    # `enrichment_universe` and `enrichment_sync` are deliberately absent from
    # ENRICHMENT_TABLES: the first is a per-tenant list of securities recomputed
    # from a query and the second is a run log. Neither holds a Bloomberg value,
    # so neither can carry one into an engine.
    expected = set(ENRICHMENT_TABLES) | {"enrichment_universe", "enrichment_sync"}
    assert created == expected, (
        "a migration creates an enrichment table this test does not classify: "
        f"{sorted(created - expected)}"
    )


#: Names that are deliberately a figure in **both** domains: Bloomberg's in the
#: advisor workbook, Ramos's own on every dashboard screen. The overlap is the
#: architecture, not an accident, and it is enumerated here so that it stays a
#: decision -- a *new* name joining this set has to be added on purpose.
#:
#: This list was previously a prohibition, and it fired when these six landed.
#: That was the reminder working: the decision is recorded in migration 009, in
#: `enrichment.Field`'s docstring, and in `docs/two-analytical-domains.md`.
DELIBERATELY_IN_BOTH_DOMAINS = frozenset(
    {"beta", "sharpe", "volatility", "r_squared", "prior_year_return", "ytd_return"}
)

#: Names that must **never** become enrichment fields, and the reason is not
#: taste. `price` and `weight` are what a model *is* rather than statistics about
#: it, and the template computes `Market Value = $F$3*H` and `Total Shares = Q/G`
#: from them -- so a Bloomberg price beside Ramos's own weights would make two
#: cells on the same row disagree about what the book holds. The rest name
#: figures no legacy advisor column asks for, so importing one would be adding a
#: second opinion with no client-facing reason to have it.
NEVER_AN_ENRICHMENT_FIELD = frozenset(
    {"price", "last_price", "weight", "allocation", "alpha", "tracking_error",
     "max_drawdown", "correlation", "information_ratio", "risk_score"}
)


def test_the_two_domain_overlap_is_exactly_what_was_decided():
    """A census of the names that mean two different numbers.

    Not a prohibition -- these six are Bloomberg's in the client workbook and
    Ramos's on every screen, deliberately. What is asserted is that the set has
    not grown or shrunk without somebody saying so, because each member is a
    place where "the beta" is ambiguous and a reader has to be told which one
    they are looking at.
    """
    from ramos.enrichment.types import Field

    overlap = {f.value for f in Field} & (
        DELIBERATELY_IN_BOTH_DOMAINS | NEVER_AN_ENRICHMENT_FIELD
    )
    assert overlap == DELIBERATELY_IN_BOTH_DOMAINS, (
        "the set of names meaning one thing to Bloomberg and another to Ramos "
        f"changed: {sorted(overlap)}. See docs/two-analytical-domains.md."
    )


@pytest.mark.parametrize("reserved", sorted(NEVER_AN_ENRICHMENT_FIELD))
def test_a_never_field_is_not_an_enrichment_field(reserved):
    """The half of the old prohibition that still stands, and always will."""
    from ramos.enrichment.types import Field

    assert reserved not in {f.value for f in Field}, (
        f"{reserved!r} became an enrichment field; see "
        "NEVER_AN_ENRICHMENT_FIELD for why that forks the valuation"
    )

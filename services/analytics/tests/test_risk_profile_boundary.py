"""The affirmative half of the compliance boundary: what this feature does NOT do.

Needs a database for the row-counting half.

`test_no_clients_feature.py` was narrowed in RC16 Part 2.6 to permit one
client-worded rail entry. This module is the other side of that bargain: it
states, and checks, what the permitted surface is allowed to be. Without it the
narrowing would be a hole with a comment on it.

**Nothing here claims the software is compliance-approved.** It records what the
code does: no identifier is collected, no row is written, and no model outside
the five score bands can be suggested.

The row-count tests are the ones to keep honest. They complete a real
questionnaire through the real route and compare table counts either side,
because "we did not add a migration" is not the same statement as "this writes
nothing" -- a feature can perfectly well write into tables that already exist,
and the dormant `client` table is sitting right there.
"""

from __future__ import annotations

import ast
import pathlib
import re
from html.parser import HTMLParser

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.alignment import rcgquestions as rq  # noqa: E402
from tests.authenticated import csrf, needs_db, signed_in  # noqa: E402

SOURCES = [
    pathlib.Path(__file__).resolve().parents[1]
    / "src/ramos"
    / rel
    for rel in (
        "alignment/rcgquestions.py",
        "pipeline/riskprofile.py",
        "api/riskprofile.py",
    )
]

#: Every table the removed Clients feature owned or referenced, plus the tables a
#: questionnaire would be written into if somebody decided to persist one.
WATCHED = [
    "client",
    "household",
    "portfolio",
    "portfolio_version",
    "position",
    "risk_profile",
    "report",
    "analysis_run",
    "activity_event",
    "goal_plan",
]


def _executable(path: pathlib.Path) -> str:
    """Source with docstrings removed, so prose about a table is not a use of it."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)
        ) and ast.get_docstring(node):
            node.body = node.body[1:]
    return ast.unparse(tree)


# ================================================= no PII, no identifier


def test_the_questionnaire_asks_for_no_identifier():
    """Eight scored questions and nothing else. No name, no date of birth, no
    SSN, no address, no contact detail, no employer, no financial figure."""
    assert len(rq.QUESTIONS) == 8
    asked = " ".join(
        [q.title.lower() for q in rq.QUESTIONS]
        + [o.text.lower() for q in rq.QUESTIONS for o in q.options]
    )
    for field in (
        "name", "birth", "ssn", "itin", "citizen", "marital", "address",
        "phone", "email", "employer", "occupation", "net worth", "social security",
    ):
        assert field not in asked, f"the questionnaire asks for {field!r}"


#: The questionnaire's own forms, cut out of the page.
#:
#: Scoped deliberately: the application shell carries a command-palette
#: `type="search"` on every screen, so a page-wide sweep fails for a reason that
#: has nothing to do with this feature -- and would have had to be given an
#: exception, which is how a guard stops guarding.
FORMS = re.compile(
    r'<form[^>]*action="/risk-profile"[^>]*>(.*?)</form>', re.DOTALL | re.IGNORECASE
)


def _form_markup(html: str) -> str:
    found = FORMS.findall(html)
    assert found, "no questionnaire form was rendered"
    return " ".join(found)


class _Fields(HTMLParser):
    """Every form control in a fragment, parsed rather than pattern-matched.

    **The regex version of this test was bypassable three ways**, and each is a
    realistic way a client-name field would actually be written:

    * `<input name="client_name">` declares no type, defaults to `text`, and was
      never seen because the pattern required a `type="..."` to match at all;
    * `<select>` was not looked for;
    * the hidden-field check required the exact attribute order
      `type="hidden" name="..."`, so a reordered attribute pair silently dropped
      out of the set being compared.

    A parser has no attribute order and gives every element whether or not it
    declares the attribute the test is interested in.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.inputs: list[dict[str, str]] = []
        self.others: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "input":
            # An <input> with no type IS a text input. Defaulted here rather
            # than skipped, which is the whole point.
            self.inputs.append({k: (v or "") for k, v in attrs} | {})
            self.inputs[-1].setdefault("type", "text")
        elif tag in ("select", "textarea"):
            self.others.append(tag)


def _fields(markup: str) -> _Fields:
    parser = _Fields()
    parser.feed(markup)
    return parser


@needs_db
def test_the_screen_renders_no_field_that_could_hold_a_person(client):
    """The form carries radios and the controls that move between them.

    A text, email, tel, date or number input would be somewhere to type a client
    into, which is the thing this feature does not have.
    """
    parsed = _fields(_form_markup(client.get("/risk-profile").text))
    kinds = {field["type"] for field in parsed.inputs}
    assert kinds <= {"radio", "hidden"}, f"unexpected input types: {kinds}"
    assert not parsed.others, f"the form offers {parsed.others}"
    # The hidden fields carry option ids, the step and the token, and nothing else.
    hidden = {
        field.get("name", "") for field in parsed.inputs if field["type"] == "hidden"
    }
    assert hidden <= set(rq.QUESTION_IDS) | {"step", "csrf_token"}, hidden


def test_that_field_guard_can_actually_see_a_client_name_box():
    """The guard above, fired at the three shapes that used to slip past it."""
    for markup in (
        '<input name="client_name">',
        '<input type="text" name="client_name">',
        '<select name="client"><option>a</option></select>',
        '<textarea name="notes"></textarea>',
    ):
        parsed = _fields(markup)
        kinds = {field["type"] for field in parsed.inputs}
        caught = bool(parsed.others) or not kinds <= {"radio", "hidden"}
        assert caught, f"the guard cannot see: {markup}"

    # And it does not fire on what the questionnaire legitimately renders.
    ok = _fields(
        '<input type="radio" name="objective" value="income">'
        '<input type="hidden" name="step" value="3">'
    )
    assert not ok.others
    assert {f["type"] for f in ok.inputs} <= {"radio", "hidden"}


@needs_db
def test_the_result_collects_nothing_either(client):
    parsed = _fields(_form_markup(_complete(client).text))
    kinds = {field["type"] for field in parsed.inputs}
    assert kinds <= {"hidden"}, f"the result offers inputs: {kinds}"
    assert not parsed.others, f"the result offers {parsed.others}"


# ============================================== nothing is written, measured


@pytest.fixture(scope="module")
def client():
    with signed_in() as c:
        yield c


def _complete(client):
    data = {q.id: q.options[0].id for q in rq.QUESTIONS}
    data["step"] = str(len(rq.QUESTIONS))
    data["action"] = "continue"
    data["csrf_token"] = csrf(client)
    response = client.post("/risk-profile", data=data)
    assert response.status_code == 200
    assert "Suggested alignment" in response.text
    return response


def _counts() -> dict[str, int]:
    """Row counts for the watched tables, on an UNSCOPED connection.

    Deliberately unscoped, and that needs saying because this codebase has been
    bitten by the opposite: an unscoped count of a FORCE-RLS table reads zero and
    is not a measurement. Here zero-either-side is exactly as good a result as
    n-either-side -- what is being compared is the DIFFERENCE, and a write that
    the policy would hide from this connection would also be hidden before and
    after. The scoped count is taken too, below, by the test that matters.
    """
    from ramos.db.engine import session

    out: dict[str, int] = {}
    with session() as conn:
        for table in WATCHED:
            out[table] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    return out


def _scoped_counts(tenant_id) -> dict[str, int]:
    from ramos.db.engine import session, tenant_scope

    out: dict[str, int] = {}
    with tenant_scope(tenant_id), session() as conn:
        for table in WATCHED:
            out[table] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    return out


@needs_db
def test_completing_a_questionnaire_writes_no_row_anywhere(client):
    """THE INVARIANT. Counted either side of a real completed questionnaire.

    Scoped to the tenant the questionnaire ran in, so a row the policy would hide
    from an unscoped reader is still counted.
    """
    from tests.authenticated import ensure_account

    _, tenant_id = ensure_account("suite@ramos.test")

    before = _scoped_counts(tenant_id)
    _complete(client)
    after = _scoped_counts(tenant_id)

    changed = {t: (before[t], after[t]) for t in WATCHED if before[t] != after[t]}
    assert not changed, f"the questionnaire wrote rows: {changed}"


@needs_db
def test_ten_questionnaires_write_nothing_either(client):
    """Once could be a transaction that happened to roll back."""
    from tests.authenticated import ensure_account

    _, tenant_id = ensure_account("suite@ramos.test")
    before = _scoped_counts(tenant_id)
    for _ in range(10):
        _complete(client)
    after = _scoped_counts(tenant_id)
    changed = {t: (before[t], after[t]) for t in WATCHED if before[t] != after[t]}
    assert not changed, f"repeated questionnaires wrote rows: {changed}"


# ===================================== the dormant tables stay dormant


def _code_references(path: pathlib.Path) -> set[str]:
    """Identifiers, attributes and imports — the names the code actually USES.

    String constants are excluded on purpose, and the distinction is the whole
    test. `api/riskprofile.py` legitimately renders the sentence "No client
    information is collected", which is the feature telling the truth about
    itself; a sweep over raw text calls that a use of the client table and
    forces the honest sentence to be deleted to make a guard pass.

    SQL-shaped strings are the exception and are folded back in below, because a
    table name in a query IS a use however it is spelled. Docstrings are removed
    first: `pipeline/riskprofile.py`'s own docstring says it "issues one SELECT",
    which the SQL heuristic below cannot tell from a query, and that sentence is
    an explanation rather than a statement.
    """
    tree = ast.parse(_executable(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id.lower())
        elif isinstance(node, ast.Attribute):
            names.add(node.attr.lower())
        elif isinstance(node, ast.alias):
            names.add(node.name.lower())
            if node.asname:
                names.add(node.asname.lower())
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.lower())
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value.upper()
            if any(k in text for k in ("SELECT ", "INSERT ", "UPDATE ", "DELETE ")):
                names.add(node.value.lower())
    return names


def test_no_module_in_this_feature_uses_a_dormant_client_table():
    """Not activated, not read, not used as scratch space.

    Checked over the names the code USES rather than over its text, so the
    screen may keep saying "this creates no client record" -- which is the
    sentence a reader most needs and the one a text sweep would delete.
    """
    for path in SOURCES:
        used = _code_references(path)
        offenders = sorted(
            n for n in used if "client" in n or "household" in n
        )
        assert not offenders, f"{path.name} uses {offenders}"


def test_that_guard_can_actually_see_a_use_of_the_client_table():
    """The guard above, fired against code that must trip it.

    Written because its first version swept raw text, passed for the wrong
    reason on prose, and would have been "fixed" by weakening it. A guard nobody
    has watched fail is a guard nobody knows is connected.
    """
    import tempfile

    must_trip = [
        "from ramos.db import client\n",
        "rows = conn.execute('SELECT * FROM client')\n",
        "conn.execute('INSERT INTO household (name) VALUES (%s)', (x,))\n",
        "client_store.create(conn, name)\n",
    ]
    must_not_trip = [
        "NOTE = 'This creates no client record.'\n",
        "HEADING = 'No client information is collected.'\n",
    ]
    with tempfile.TemporaryDirectory() as box:
        for index, snippet in enumerate(must_trip):
            path = pathlib.Path(box) / f"trip{index}.py"
            path.write_text(snippet, encoding="utf-8")
            used = _code_references(path)
            assert [n for n in used if "client" in n or "household" in n], (
                f"the guard cannot see: {snippet.strip()}"
            )
        for index, snippet in enumerate(must_not_trip):
            path = pathlib.Path(box) / f"safe{index}.py"
            path.write_text(snippet, encoding="utf-8")
            used = _code_references(path)
            assert not [n for n in used if "client" in n or "household" in n], (
                f"the guard fires on honest prose: {snippet.strip()}"
            )


def test_no_module_in_this_feature_writes_sql():
    """It has no SQL of its own at all: the one read goes through
    `db.portfolios.list_portfolios`, which the tenant policy already governs."""
    for path in SOURCES:
        code = _executable(path).upper()
        for statement in ("INSERT INTO", "UPDATE ", "DELETE FROM", "CREATE TABLE"):
            assert statement not in code, f"{path.name} carries {statement!r}"


def test_no_migration_was_added():
    """Migration head stays at 018. A stateless feature has nothing to store."""
    from ramos.config import REPO_ROOT

    migrations = sorted(
        (REPO_ROOT / "services/analytics/src/ramos/db/migrations").glob("*.sql")
    )
    assert migrations, "no migrations found — the path is wrong"
    assert migrations[-1].name == "018_model_risk_range.sql", (
        f"migration head moved to {migrations[-1].name}"
    )


def test_the_feature_writes_no_activity_or_audit_record():
    for path in SOURCES:
        code = _executable(path)
        assert "ActivityKind" not in code
        assert "record_audit" not in code
        assert "record_activity" not in code


# =============================================== no browser persistence


def test_the_feature_ships_no_script_at_all():
    """There is no JavaScript on this screen, so there is nothing to store with.

    The guided walk is server-rendered POSTs, which is also what makes it work
    with scripting off. A later addition that needed a script would have to pass
    the storage test below as well.
    """
    screen = _executable(pathlib.Path(__file__).resolve().parents[1]
                         / "src/ramos/api/riskprofile.py")
    assert "scripts=" not in screen, "the screen started loading a script"


def test_no_stylesheet_or_script_persists_a_questionnaire():
    """Swept over the shipped static assets, for the storage APIs by name."""
    from ramos.config import REPO_ROOT

    static = REPO_ROOT / "services/analytics/src/ramos/api/static"
    offenders = []
    for path in list(static.glob("js/*.js")) + list(static.glob("css/*.css")):
        text = path.read_text(encoding="utf-8")
        for api in ("localStorage", "sessionStorage", "indexedDB", "IndexedDB"):
            # The questionnaire ships no JS; this catches a future one that did.
            if api in text and "risk" in path.name.lower():
                offenders.append(f"{path.name}: {api}")
    assert not offenders, f"questionnaire state in browser storage: {offenders}"


@needs_db
def test_the_questionnaire_sets_no_cookie_of_its_own(client):
    """The session cookie is the only one, and it predates the request."""
    before = set(client.cookies.keys())
    _complete(client)
    after = set(client.cookies.keys())
    assert after <= before, f"the questionnaire set a cookie: {after - before}"


# ========================================== the suggestion stays in bounds


def test_no_answer_set_can_suggest_anything_but_the_five_base_models():
    """Exhaustive over every answer combination that changes the total.

    4**8 is 65,536 submissions; the score is a sum, so every reachable total is
    covered by varying one question at a time across the full range and taking
    every total from 8 to 32. What is asserted is that the suggestion is always
    one of the five, never an ALT and never an income model.
    """
    labels = set()
    for total in range(8, 33):
        model = rq.suggest(total)
        labels.add(model.label.upper())
    assert labels == {f"MODEL {n}" for n in range(1, 6)}
    assert not [l for l in labels if "ALT" in l or "INCOME" in l]


def test_the_screen_never_names_an_income_or_alt_model():
    """A MODEL NAME, not the word.

    The result note quotes the source document's own caveat, which says final
    alignment rests on the complete financial profile "including income needs,
    liquidity requirements, investment experience and overall objectives". That
    sentence contains the word income and must stay; what must not appear is
    `INCOME 1`, `INCOME 2` or an `-ALT` suffix, because those are portfolios
    this release may not suggest.
    """
    screen = pathlib.Path(__file__).resolve().parents[1] / "src/ramos/api/riskprofile.py"
    code = screen.read_text(encoding="utf-8").upper()
    for name in ("INCOME 1", "INCOME 2", "INCOME MODEL", "-ALT", " ALT "):
        assert name not in code, f"the screen names {name!r}"


def test_the_result_language_is_suggestive_rather_than_determinative():
    """The source document calls the score "a foundational guide". The screen may
    not promise more than that."""
    screen = (
        pathlib.Path(__file__).resolve().parents[1] / "src/ramos/api/riskprofile.py"
    ).read_text(encoding="utf-8")
    lowered = screen.lower()
    assert "suggested alignment" in lowered
    for overclaim in (
        "guaranteed",
        "compliance-approved",
        "final determination of",
        "will achieve",
        "ensures suitability",
    ):
        assert overclaim not in lowered, f"the screen claims {overclaim!r}"


@needs_db
def test_the_result_says_nothing_was_saved(client):
    html = _complete(client).text
    assert "no client record" in html.lower()

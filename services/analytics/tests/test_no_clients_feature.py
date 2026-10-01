"""The Clients feature is gone, and cannot come back by accident.

Needs a database for the rendered-surface half; the inventory half does not.

WHAT WAS REMOVED, AND WHAT DELIBERATELY WAS NOT.

Clients was a Phase 10 placeholder, not a working CRM: one rail row, one route
(`GET /clients`), a shared "not built yet" renderer, and one permission. Removing
it for compliance therefore removed a *surface*, not a data path -- nothing ever
wrote a client record.

Removed: the `clients` nav item; `GET /clients` and `GET /accounts`; the
`PLANNED` content map and `_planned_screen()` that rendered them; the
`CLIENT_READ` permission and its VIEWER grant; the Phase 10 entry in
`docs/architecture.html`, which is served by a live route and advertised the
capability as planned.

`/accounts` went with it rather than surviving alone. It carried no rail row of
its own, rendered marked as the *Clients* section, and described the accounts
hanging off a client record -- so leaving it would have left exactly the thing
this removal exists to prevent: an endpoint reachable only by typing the URL.

**`CLIENT_WRITE` was renamed, not deleted, and that is the one judgement call
here.** Despite the name it never gated a client record: its only two consumers
are `POST /alignment` and `POST /api/investor/questionnaire`, which store an
investor's questionnaire answers in `risk_profile` with `subject_type='user'`.
Deleting it would have taken Phase 5's write path with it. It is now
`INVESTOR_PROFILE_WRITE`, which is what it always did. The role model is
unchanged -- same roles, same routes, same authority -- and permission values are
code-only, so no stored credential referenced the old string (API keys carry
`Scope`, a different enum).

**No database structure was touched, and no migration was written.** The `client`
and `household` tables, `portfolio.client_id`, `portfolio.household_id` and
`report.client_id` remain, dormant. Three reasons, in order of weight: dropping
them is a destructive migration against production data; `portfolio` and `report`
are load-bearing tables for Models and Reports and altering them to remove an
unused nullable column risks far more than it removes; and the `'client'` and
`'household'` values in the `risk_profile.subject_type` and `goal_plan.subject_type`
CHECK constraints are accepted-but-never-written enum members on tables Alignment
and Projection own. None of it is reachable: no route, no query, no UI, no
permission. The compliance objective is the elimination of the feature, and
schema that nothing can reach is not a feature.

=============================================================================
NARROWED IN RC16 PART 2.6, DELIBERATELY AND BY EXACTLY ONE SURFACE.
=============================================================================

**This guard was narrowed, not defeated.** It now permits one thing it used to
forbid: a rail entry labelled `New Client` pointing at `/risk-profile`, which is
the entry point to a stateless risk questionnaire. Everything else it forbade,
it still forbids, and the narrowing is written as an allow-list of one rather
than as a hole: `PERMITTED_ENTRY` names the single label and the single href,
and any OTHER client-ish label or href still fails.

The distinction that makes this admissible is not the wording. It is that the
new surface has no client in it. It collects no name, no date of birth, no SSN,
no address, no contact detail and no financial detail; it writes no row to any
table; it creates no record, no profile and no relationship; and it reads the
dormant `client` and `household` tables not at all. It asks eight scored
questions from `RCG-2026001`, adds them up with the engine Phase 5 already owns,
and names the model whose band the total falls in. Closing the tab ends it.

So the thing the removal was for -- a client-management feature, with records
about people -- is still absent, and is still asserted absent below. What exists
now is a calculator that happens to be the first thing an advisor opens when a
prospective client is sitting with them, which is why the product owner's own
word for it is the one on the rail.

`test_risk_profile_boundary.py` carries the affirmative half: that the
questionnaire persists nothing, collects no identifier, and cannot suggest a
model outside the five score bands. A narrowing with no affirmative contract
beside it would be a hole with a comment on it.

**This file does not make any claim about regulatory approval.** It records what
the software does and does not do.
"""

from __future__ import annotations

import re

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.api import design as d  # noqa: E402
from ramos.platform.routes import ACCESS, Access  # noqa: E402
from ramos.platform.types import Permission, Role, permissions_for  # noqa: E402

#: URLs the removed feature answered on, plus the shapes a direct-object-reference
#: attempt would take against them.
REMOVED_PATHS = [
    "/clients",
    "/accounts",
    "/clients/",
    "/api/clients",
    "/api/client",
    "/api/households",
    "/clients/new",
    "/clients/00000000-0000-0000-0000-000000000000",
    "/accounts/00000000-0000-0000-0000-000000000000",
    "/models/00000000-0000-0000-0000-000000000000/clients",
]

#: Client-MANAGEMENT language. Deliberately not the bare word "client": this
#: product legitimately says "the client Excel workbook" and "client sheet" all
#: over the advisor export, which is a spreadsheet an advisor sends to their
#: customer and has nothing to do with the removed feature. Testing for the bare
#: word would either fail forever or force that feature to be renamed.
FORBIDDEN_UI = [
    "add client",
    "create client",
    "edit client",
    "delete client",
    "client record",
    "client profile",
    "client portfolio",
    "manage clients",
    "household",
]

#: The ONE client-worded surface this guard now permits: the rail entry to the
#: stateless risk questionnaire. See the module docstring for why.
#:
#: Written as a label/href pair rather than as a bare string so the permission is
#: specific to the entry point. `New Client` is allowed where it links to
#: `/risk-profile` and nowhere else -- a second row carrying the same words, or
#: this row repointed at a client-management path, both still fail.
PERMITTED_ENTRY_LABEL = "New Client"
PERMITTED_ENTRY_HREF = "/risk-profile"

#: The phrase that used to be in FORBIDDEN_UI above. It is still swept for, but
#: as "appears only inside the permitted rail link" rather than "never appears".
PERMITTED_ENTRY_PHRASE = PERMITTED_ENTRY_LABEL.lower()

#: Every screen both string sweeps cover. ONE list, so the permitted-phrase
#: sweep cannot drift narrower than the general one -- which is exactly what
#: happened when they were written separately.
SWEPT_SCREENS = [
    "/", "/models", "/discovery", "/reports", "/platform",
    "/platform/overview", "/settings", "/activity", "/portfolios",
    "/data-spine", "/analytics", "/benchmarks", "/risk", "/alignment",
    "/scenarios", "/monitoring", "/transition", "/projection", "/strategies",
]


# ================================================== the inventory, no DB needed


def test_no_route_in_the_inventory_serves_the_clients_feature():
    """The route inventory is fail-closed: an unclassified route is refused at
    runtime. So the inventory is the authoritative list of what exists, and the
    Clients entries are not in it."""
    offenders = [
        f"{method} {path}"
        for method, path in ACCESS
        # `/account/password` is the signed-in user changing their OWN password.
        # A different sense of the word, and not the removed feature.
        if re.search(r"/clients?\b|/households?\b|/accounts\b", path)
    ]
    assert not offenders, f"the route inventory still serves Clients: {offenders}"


def test_no_permission_names_the_removed_feature():
    """CLIENT_READ gated exactly one route and left with it. CLIENT_WRITE was
    renamed because it never gated a client at all -- see the module docstring."""
    named = [p.name for p in Permission if "CLIENT" in p.name or "HOUSEHOLD" in p.name]
    assert not named, f"a client permission survives: {named}"

    values = [p.value for p in Permission if "client" in p.value or "household" in p.value]
    assert not values, f"a client permission value survives: {values}"


def test_the_rename_did_not_widen_or_narrow_any_role():
    """The one permission that changed changed only its name.

    Asserted as exact set differences between adjacent roles, so a rename that
    quietly became a re-grant fails here rather than in production.
    """
    viewer = permissions_for(Role.VIEWER)
    member = permissions_for(Role.MEMBER)

    assert Permission.INVESTOR_PROFILE_WRITE in member
    assert Permission.INVESTOR_PROFILE_WRITE not in viewer, (
        "an advisor gained the investor-questionnaire write when it was renamed"
    )
    assert viewer < member


def test_the_investor_questionnaire_is_still_gated_by_the_renamed_permission():
    """Deleting the permission would have broken Phase 5. It was renamed, and
    both of its consumers moved with it."""
    for route in (("POST", "/alignment"), ("POST", "/api/investor/questionnaire")):
        assert route in ACCESS, f"{route} vanished from the inventory"
        rule = ACCESS[route]
        assert rule.permission is Permission.INVESTOR_PROFILE_WRITE, (
            f"{route} is gated by {rule.permission}, not the renamed permission"
        )


def test_the_navigation_has_no_clients_row():
    """Not hidden with CSS, not conditioned on a role: absent from the model the
    rail is built from, so no branch of the renderer can emit it.

    **Narrowed in RC16 Part 2.6 to permit exactly one entry**, and the narrowing
    is an allow-list rather than a relaxed pattern: the href test is unchanged
    and still admits no client-worded path, while the label test now permits the
    single pair `New Client` -> `/risk-profile` and nothing else. A `Clients`
    row, a `Client profiles` row, or a `New Client` row pointing anywhere else
    all still fail here.
    """
    items = [item for group in d.SECTIONS for item in group.items]
    keys = [item.key for item in items]
    hrefs = [item.href for item in items]

    assert "clients" not in keys and "accounts" not in keys, keys
    # The href rule did not move. `/risk-profile` carries no client in its path,
    # which is the point: there is no client object for a URL to name.
    assert not [h for h in hrefs if "client" in h or h == "/accounts"], hrefs

    permitted = (PERMITTED_ENTRY_LABEL, PERMITTED_ENTRY_HREF)
    offenders = [
        f"{item.label} -> {item.href}"
        for item in items
        if ("client" in item.label.lower() or "household" in item.label.lower())
        and (item.label, item.href) != permitted
    ]
    assert not offenders, f"an unpermitted client-worded nav row: {offenders}"


def test_the_permitted_entry_is_present_and_points_at_the_questionnaire():
    """The allow-list above is an exception for something that must exist.

    Asserted positively so the exception cannot quietly become dead permission:
    if the rail entry is removed or repointed, this fails and whoever did it is
    told the guard was narrowed on purpose for a surface that is now gone.
    """
    items = [item for group in d.SECTIONS for item in group.items]
    matching = [i for i in items if i.label == PERMITTED_ENTRY_LABEL]
    assert len(matching) == 1, f"expected exactly one {PERMITTED_ENTRY_LABEL} row"
    assert matching[0].href == PERMITTED_ENTRY_HREF
    # It is gated, and on the questionnaire's own permission rather than on
    # anything named for a client.
    assert matching[0].needs == Permission.RISK_PROFILE_USE.value


def test_the_planned_screen_machinery_is_gone_from_sections():
    """`PLANNED` and `_planned_screen` existed only to render Clients and
    Accounts. Leaving an empty content map and a renderer nothing can call would
    be scaffolding nobody labelled."""
    from ramos.api import sections

    assert not hasattr(sections, "PLANNED")
    assert not hasattr(sections, "_planned_screen")
    assert not hasattr(sections, "clients")
    assert not hasattr(sections, "accounts")


def test_no_destructive_migration_was_added():
    """The compliance objective is the removal of a feature, not the destruction
    of historical database state. Nothing may drop the dormant tables or the
    columns that reference them."""
    from pathlib import Path

    from ramos.config import REPO_ROOT

    migrations = sorted(
        (REPO_ROOT / "services/analytics/src/ramos/db/migrations").glob("*.sql")
    )
    assert migrations, "no migrations found — the path is wrong"

    # `_` IS A WORD CHARACTER, so `\bclient\b` does not match `client_id`.
    # The first version of this test used exactly that and could not detect
    # `ALTER TABLE portfolio DROP COLUMN client_id` -- the destruction of one of
    # the three columns this test's own docstring promises to protect. It caught
    # only a bare `DROP TABLE client`, which is not how a column gets dropped.
    # Verified against the six statements below before the pattern was widened.
    pattern = re.compile(
        r"\b(DROP\s+TABLE|DROP\s+COLUMN|TRUNCATE|DELETE\s+FROM)\b[^\n;]*"
        r"\b(client|household)(_id)?\b",
        re.IGNORECASE,
    )
    offenders = []
    for path in migrations:
        for match in pattern.finditer(path.read_text(encoding="utf-8")):
            offenders.append(f"{path.name}: {match.group(0)[:80]}")
    assert not offenders, f"a destructive client migration was added: {offenders}"


def test_the_destructive_migration_guard_can_actually_see_a_drop():
    """The guard above, tested against statements that must trip it.

    Written because the first version of that pattern could not: it required a
    word boundary after `client`, and `_` is a word character, so every realistic
    way of dropping `portfolio.client_id` sailed past it. A guard nobody has
    fired once is a guard nobody knows is connected.
    """
    import re as _re

    pattern = _re.compile(
        r"\b(DROP\s+TABLE|DROP\s+COLUMN|TRUNCATE|DELETE\s+FROM)\b[^\n;]*"
        r"\b(client|household)(_id)?\b",
        _re.IGNORECASE,
    )
    must_trip = [
        "ALTER TABLE portfolio DROP COLUMN client_id;",
        "ALTER TABLE portfolio DROP COLUMN household_id;",
        "ALTER TABLE report DROP COLUMN client_id;",
        "DROP TABLE client;",
        "DROP TABLE household CASCADE;",
        "DELETE FROM client;",
        "TRUNCATE household;",
    ]
    for statement in must_trip:
        assert pattern.search(statement), f"the guard cannot see: {statement}"

    must_not_trip = [
        "CREATE TABLE client (id uuid PRIMARY KEY);",
        "ALTER TABLE portfolio ADD COLUMN client_id uuid;",
        "DROP TABLE portfolio_version;",
        "DELETE FROM login_attempt WHERE client_addr IS NULL;",
    ]
    for statement in must_not_trip:
        assert not pattern.search(statement), (
            f"the guard fires on something harmless: {statement}"
        )


def test_the_dormant_schema_is_still_declared():
    """The retention is deliberate, so it is asserted rather than left to be
    noticed. If somebody later decides to drop these, this test is where they
    will be told that the decision was made once already."""
    from ramos.jobs.verify_database import EXPECTED_TABLES

    assert "client" in EXPECTED_TABLES
    assert "household" in EXPECTED_TABLES


# ============================================ the rendered surface, needs a DB


def _db_available() -> bool:
    try:
        from ramos.db.engine import connect

        with connect() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


needs_db = pytest.mark.skipif(not _db_available(), reason="no reachable DATABASE_URL")


@pytest.fixture(scope="module")
def client():
    from tests.authenticated import signed_in

    with signed_in() as c:
        yield c


@needs_db
@pytest.mark.parametrize("path", REMOVED_PATHS)
def test_every_removed_url_is_not_found(client, path):
    """Typing the old URL must not reach a working feature.

    404, not a redirect and not a 403: a redirect would imply a destination and a
    403 would confirm the resource exists to anyone probing for it.
    """
    resp = client.get(path, follow_redirects=False)
    assert resp.status_code == 404, f"{path} answered {resp.status_code}"


@needs_db
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_no_client_mutation_endpoint_survives(client, method):
    """There was never a client write path; there must still not be one."""
    for path in ("/clients", "/api/clients", "/accounts"):
        resp = client.request(method, path)
        assert resp.status_code in (404, 405), (
            f"{method} {path} answered {resp.status_code}"
        )


@needs_db
def test_no_screen_renders_client_management_language(client):
    """The string audit, over what the server actually sends.

    Rendered HTML rather than source, because the question is what a reader sees.
    Scoped to client-MANAGEMENT phrasing: the advisor Excel deliverable is
    legitimately called "the client workbook" throughout this product and is a
    different feature entirely.
    """
    offenders = []
    for path in SWEPT_SCREENS:
        resp = client.get(path)
        if resp.status_code != 200:
            continue
        lowered = resp.text.lower()
        for phrase in FORBIDDEN_UI:
            if phrase in lowered:
                offenders.append(f"{path}: {phrase!r}")
    assert not offenders, f"client-management language on live screens: {offenders}"


@needs_db
def test_the_permitted_phrase_appears_only_inside_its_own_rail_link(client):
    """`new client` left FORBIDDEN_UI, so it is swept for separately and harder.

    The rail is on every screen, so the phrase legitimately appears on all of
    them -- but only ever as the text of the link to `/risk-profile`. This strips
    that link and then requires the phrase to be gone. A screen that grew a
    "Create new client" button, or a heading calling the questionnaire a client
    record, fails here even though the words are the permitted ones.
    """
    link = re.compile(
        r'<a[^>]+href="' + re.escape(PERMITTED_ENTRY_HREF) + r'"[^>]*>.*?</a>',
        re.IGNORECASE | re.DOTALL,
    )
    # **The SAME screens the general sweep covers, plus the questionnaire's own
    # two surfaces.** The first version of this test checked six, which quietly
    # narrowed the phrase from "forbidden on nineteen screens" to "checked on
    # six" -- and left `/risk-profile`, the surface most likely to grow a
    # "Create new client" button, unchecked entirely.
    screens = SWEPT_SCREENS + ["/risk-profile"]
    offenders = []
    for path in screens:
        resp = client.get(path)
        if resp.status_code != 200:
            continue
        without_the_link = link.sub(" ", resp.text).lower()
        if PERMITTED_ENTRY_PHRASE in without_the_link:
            offenders.append(path)

    # And the result page, which is only reachable through a POST.
    from ramos.alignment import rcgquestions as rq
    from tests.authenticated import csrf

    data = {q.id: q.options[0].id for q in rq.QUESTIONS}
    data["step"] = str(len(rq.QUESTIONS))
    data["action"] = "continue"
    data["csrf_token"] = csrf(client)
    result = client.post("/risk-profile", data=data)
    if result.status_code == 200:
        without_the_link = link.sub(" ", result.text).lower()
        if PERMITTED_ENTRY_PHRASE in without_the_link:
            offenders.append("/risk-profile (result)")

    assert not offenders, (
        f"{PERMITTED_ENTRY_PHRASE!r} outside its own rail link on: {offenders}"
    )


@needs_db
def test_no_rendered_navigation_links_to_a_client_route(client):
    """CSS and JS cannot be the mechanism. The href must not be in the markup at
    all, for any role."""
    from tests.authenticated import signed_in

    for role in (Role.VIEWER, Role.MEMBER):
        with signed_in(f"clients-{role.value}@ramos.test", role=role) as scoped:
            html = scoped.get("/models").text
            assert 'href="/clients"' not in html, f"{role.value} sees a Clients link"
            assert 'href="/accounts"' not in html, f"{role.value} sees an Accounts link"


def test_the_static_assets_reference_no_client_feature():
    """No JS calls a client endpoint and no stylesheet hides a Clients row."""
    from ramos.config import REPO_ROOT

    static = REPO_ROOT / "services/analytics/src/ramos/api/static"
    offenders = []
    for path in list(static.rglob("*.js")) + list(static.rglob("*.css")):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"/clients?\b|/households?\b", text):
            offenders.append(f"{path.name}: {match.group(0)}")
    assert not offenders, f"static assets reference the removed feature: {offenders}"


#: Ways a document or stylesheet can present Clients as a CURRENT destination.
#: Deliberately narrow: `docs/architecture.html` discusses the advisory domain at
#: length -- "a client answers a risk questionnaire", "a client-ready proposal" --
#: and that prose is about the business this product serves, not about a feature
#: it ships. Only the navigation and roadmap claims are false after the removal.
STALE_DESTINATION_CLAIMS = [
    r"Models,\s*Clients",
    r"Clients,\s*Discovery",
    r"Clients\s*&(amp;)?\s*accounts",
    r"PHASE\s*10",
]


def test_no_served_file_still_presents_clients_as_a_destination():
    """The served files, not just the rendered screens.

    Two stale references survived the first pass and both were reachable:
    `static/css/shell.css` is mounted and sent byte-for-byte, so its rationale
    comment naming "Models, Clients, Discovery and Reports" is visible in
    view-source; and `docs/architecture.html` is served at `GET /architecture` to
    any authenticated user, where a Phase 9 bullet still said in the present
    tense that Clients "are the product". Neither drove behaviour, and both are
    exactly what somebody auditing this removal would grep for.
    """
    from ramos.config import DOCS_DIR, REPO_ROOT

    targets = [DOCS_DIR / "architecture.html"]
    static = REPO_ROOT / "services/analytics/src/ramos/api/static"
    targets += list(static.rglob("*.css")) + list(static.rglob("*.js"))

    offenders = []
    for path in targets:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for claim in STALE_DESTINATION_CLAIMS:
            for match in re.finditer(claim, text, re.IGNORECASE):
                offenders.append(f"{path.name}: {match.group(0)!r}")
    assert not offenders, (
        f"a served file still presents Clients as a destination: {offenders}"
    )


# ============================ the closed account model is untouched by all this


def test_the_anonymous_route_set_did_not_change():
    """Removing a feature must not open one.

    Reuses `test_no_self_registration.EXPECTED_PUBLIC` rather than restating the
    four routes, because two transcriptions of one closed set are how they come
    to disagree -- and the whole value of that set is that it is checked as an
    equality in exactly one place.
    """
    from tests.test_no_self_registration import EXPECTED_PUBLIC

    public = {route for route, rule in ACCESS.items() if rule.access is Access.PUBLIC}
    assert public == set(EXPECTED_PUBLIC), (
        "the Clients removal changed the set of routes reachable with no "
        f"credential: {sorted(public ^ set(EXPECTED_PUBLIC))}"
    )

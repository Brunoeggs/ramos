"""Frontend and runtime contract tests.

These protect the two properties that are easy to break and expensive to notice:

**The runtime model.** This is an ordinary ASGI application served by uvicorn, and
its frontend is a set of real files on disk served over HTTP. Nothing about it
depends on a wrapper script, a launcher or any particular development tool being
open. The tests here fail if that stops being true — if the app object moves, if
the static mount disappears, or if a stylesheet gets inlined back into a Python
string.

**The presentation boundary.** Storage identifiers, enum values, serialized dicts,
`None` and raw ISO timestamps are storage details. The frontend is what stands
between them and a reader, and every one of them has leaked into a screen at least
once. These tests walk the rendered HTML of every screen looking for the leak
rather than trusting each call site to remember.

They deliberately do NOT assert colours, spacing or layout. Those are design
decisions that should be free to change; what is asserted is the invariant behind
the decision — that a token exists, that a contrast pair is defined in both
themes, that the reduced-motion override is last.
"""

from __future__ import annotations

import re

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from fastapi.testclient import TestClient  # noqa: E402

from ramos.api import design as d  # noqa: E402
from ramos.api.app import app  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402


@pytest.fixture(scope="module")
def client():
    # Phase 8: every screen and JSON route requires a signed-in caller. This signs
    # in through the real /login route — there is no test-only way past the
    # middleware, deliberately.
    with signed_in() as c:
        yield c


#: Every screen a person can reach by clicking. Kept as a list rather than
#: derived from the router so that adding a route without adding it here is a
#: visible omission rather than silent coverage loss.
SCREENS = [
    "/",
    "/data-spine",
    "/portfolios",
    "/portfolios/new",
    "/import",
    "/settings",
    "/analytics",
    "/benchmarks",
    "/risk",
    "/scenarios",
    "/reports",
    "/monitoring",
    "/transition",
    "/projection",
    "/alignment",
    "/strategies",
    "/activity",
]


# ============================================================ runtime model


def test_the_asgi_entry_point_is_where_the_command_line_says_it_is():
    """`uvicorn ramos.api.app:app` is the documented way to run this.

    Asserted as an import so that renaming the module or the app object breaks a
    test rather than a README.
    """
    import importlib

    module = importlib.import_module("ramos.api.app")
    assert hasattr(module, "app"), "ramos.api.app:app must exist"
    from fastapi import FastAPI

    assert isinstance(module.app, FastAPI)


def test_static_files_are_mounted_from_a_real_directory():
    """The frontend is files on disk, not strings in Python."""
    assert d.STATIC_DIR.is_dir()
    for expected in [
        "css/tokens.css",
        "css/base.css",
        "css/shell.css",
        "css/components.css",
        "css/screens.css",
        "js/app.js",
        "js/builder.js",
        "images/logo.png",
        "images/compact.png",
    ]:
        assert (d.STATIC_DIR / expected).is_file(), f"missing static asset {expected}"

    mounts = [r for r in app.routes if getattr(r, "path", None) == "/static"]
    assert mounts, "/static is not mounted"


def test_a_missing_asset_404s_rather_than_falling_through_to_a_screen(client):
    """`html=False` on the mount, so a typo'd asset path is a 404 and not a page.

    A directory index served at an asset URL is how a broken reference goes
    unnoticed for weeks.
    """
    assert client.get("/static/css/does-not-exist.css").status_code == 404
    assert client.get("/static/").status_code in (404, 405)


@pytest.mark.parametrize("route", SCREENS)
def test_every_screen_answers_200_and_carries_the_shell(client, route):
    resp = client.get(route)
    assert resp.status_code == 200, route
    html = resp.text
    assert html.startswith("<!doctype html>"), route
    assert '<html lang="en">' in html, f"{route} must declare a language"
    assert 'class="rail"' in html, f"{route} is missing the navigation rail"
    assert 'id="main"' in html, f"{route} has no main landmark to skip to"
    assert 'class="skip"' in html, f"{route} has no skip link"
    assert "<title>" in html and "</title>" in html, route
    # A tab title that is only the product name is useless with a dozen open.
    title = html[html.index("<title>") + 7 : html.index("</title>")]
    assert title not in ("", d.APP_NAME), f"{route} has a non-distinguishing title"


# =========================================================== navigation model


def test_every_nav_destination_resolves(client):
    """A link in the rail cannot 404. It is on every screen, so a broken one is
    broken everywhere."""
    for group in d.SECTIONS:
        for item in group.items:
            resp = client.get(item.href)
            assert resp.status_code == 200, f"{item.label} -> {item.href}"


def test_planned_sections_say_so_rather_than_faking_a_screen(client):
    """The honesty requirement, asserted.

    A mocked analytics page with plausible statistics is indistinguishable from a
    working one at a glance, and the first person to quote a figure off it would be
    quoting a number the engine never produced. So every planned section states
    its phase and says it is not built.
    """
    planned = [
        item
        for group in d.SECTIONS
        for item in group.items
        if item.state == "planned"
    ]
    # There are none today. Clients and Accounts were the only two, and the
    # Clients removal took both -- so the assertion that USED to stand here,
    # `assert planned, "the navigation should anticipate the platform"`, was
    # asserting a product fact that is no longer true and would now fail for the
    # right reason at the wrong place. What it was protecting is kept: the rule
    # below still binds the moment anybody marks a section planned again, which
    # is the only time it has anything to say.
    #
    # That no section is planned *right now* is asserted where it belongs, in
    # test_no_clients_feature.py, against the routes rather than the rail.
    for item in planned:
        assert item.phase, f"{item.key} is planned but names no phase"
        assert item.intent, f"{item.key} is planned but does not say what it will do"

        html = client.get(item.href).text
        assert "not built yet" in html, f"{item.href} does not say it is unbuilt"
        assert item.phase in html, f"{item.href} does not name its phase"
        # And it points at something real instead of dead-ending.
        assert 'class="link-row"' in html, f"{item.href} offers nowhere to go"


#: The roadmap in `docs/architecture.html` §11, transcribed. Each entry is the
#: phase number and enough of its title to identify it unambiguously in the
#: document, so the assertion below reads the document rather than trusting this
#: list either.
ROADMAP = {
    0: "Data spine",
    1: "Portfolio builder",
    2: "Analytics engine",
    3: "Benchmarks",
    4: "Deep risk",
    5: "Risk score",
    6: "Scenarios",
    7: "Deliverables",
    8: "Platform hardening",
    9: "Model workspace",
    # Phase 10 was "Clients & accounts". It was removed from
    # docs/architecture.html together with the feature, because a roadmap that
    # still advertises a capability the product deliberately does not have is a
    # claim, not a record -- and that document is served by a live route.
}


def test_every_phase_label_matches_the_roadmap():
    """A placeholder screen exists to be honest about not existing. Citing the
    wrong phase defeats the entire point of it.

    Four labels were wrong when these screens were first built: Risk said Phase 3
    (which is Benchmarks) when Deep risk is Phase 4; Reports said Phase 6 (which is
    Scenarios) when Deliverables is Phase 7; Activity and Strategies named phases
    describing something else again. Each was plausible and each was wrong, which
    is exactly the failure mode a reader cannot catch. So the numbers are checked
    against the document that owns them.
    """
    from ramos.config import DOCS_DIR

    doc = (DOCS_DIR / "architecture.html").read_text(encoding="utf-8")

    # The roadmap transcription above must itself agree with the document.
    for number, title in ROADMAP.items():
        marker = f"PHASE {number}"
        assert marker in doc, f"{marker} is not in the architecture document"
        section = doc[doc.index(marker) : doc.index(marker) + 400]
        assert title in section, (
            f"{marker} in the document is not '{title}...' — the roadmap moved and "
            "this transcription did not"
        )

    planned = [
        item
        for group in d.SECTIONS
        for item in group.items
        if item.state == "planned"
    ]
    for item in planned:
        assert item.phase.startswith("Phase "), item.phase
        number = int(item.phase.removeprefix("Phase ").strip())
        assert number in ROADMAP, f"{item.key} cites {item.phase}, which is not a phase"
        # A finished phase cannot be claimed by a screen that says it is unbuilt.
        assert number not in BUILT_PHASES, (
            f"{item.key} claims {item.phase}, which is already complete"
        )


#: Phases that are built, and therefore have a working screen rather than a
#: placeholder. Nothing unbuilt may claim one of these, and none of them needs a
#: placeholder anticipating it. Phase 2 joined the list when the analytics engine
#: landed and `/analytics` stopped being a stub, and Phase 3 when `/benchmarks`
#: did.
#: Phase 8 was missing from this set while Phases 0-7 were listed, which left the
#: rail-coverage test below *requiring* a placeholder that cited a phase the product
#: had already shipped. Phase 9 joins it with the information-architecture work.
BUILT_PHASES = {0, 1, 2, 3, 4, 5, 6, 7, 8, 9}


def test_the_rail_covers_every_unbuilt_phase():
    """Every phase that is not built has somewhere to live in the navigation.

    Not decoration: the point of the rail is that an operator can see the shape of
    the platform before it is built. A phase with no destination is a whole feature
    area with no visible home, and Phases 5 and 6 — the investor-alignment loop and
    the scenario engine — were both missing on the first pass.
    """
    cited = {
        int(item.phase.removeprefix("Phase ").strip())
        for group in d.SECTIONS
        for item in group.items
        if item.state == "planned"
    }
    missing = set(ROADMAP) - BUILT_PHASES - cited
    assert not missing, f"no section anticipates phase(s): {sorted(missing)}"


def test_a_built_phase_is_not_still_advertised_as_planned():
    """The other direction, and the one that rots quietly.

    A section whose work has shipped but whose rail entry still says "not built
    yet" is worse than a missing placeholder: it tells an operator a working
    screen does not exist.
    """
    still_planned = {
        int(item.phase.removeprefix("Phase ").strip())
        for group in d.SECTIONS
        for item in group.items
        if item.state == "planned"
    } & BUILT_PHASES
    assert not still_planned, (
        f"phase(s) {sorted(still_planned)} are built but the rail still calls them planned"
    )


def test_a_planned_rail_entry_answers_and_says_it_is_unbuilt(client):
    """A nav entry with nowhere to go is a 500 waiting to happen.

    This was a two-directional check against `sections.PLANNED`, the content map
    behind the placeholder screens. That map is gone -- it held exactly Clients
    and Accounts, and both went with the Clients removal -- so the direction it
    protected ("content that no rail entry reaches") has no subject and cannot be
    written. The direction that still means something is this one, and it binds
    against whatever the rail actually claims rather than against a second list
    that could disagree with it.
    """
    for item in (
        item
        for group in d.SECTIONS
        for item in group.items
        if item.state == "planned"
    ):
        resp = client.get(item.href)
        assert resp.status_code == 200, f"{item.href} is in the rail but does not answer"
        assert "not built" in resp.text.lower(), (
            f"{item.href} is declared planned but its screen does not say so"
        )


def _current_markers(html: str, nav_class: str) -> int:
    """`aria-current="page"` occurrences inside one navigation block.

    Crude on purpose: it slices from the block's class attribute to the next
    `</nav>`, which is exactly right for the two blocks it is used on and needs no
    parser.
    """
    needle = f'class="{nav_class}"'
    if needle not in html:
        return 0
    start = html.index(needle)
    end = html.index("</nav>", start)
    return html[start:end].count('aria-current="page"')


def test_the_current_section_is_marked_on_every_screen(client):
    """`aria-current` is how a screen reader and a sighted reader both learn where
    they are. It regressed silently once when a screen forgot to pass its key.

    Phase 9 made this two questions rather than one. There are now two navigation
    landmarks — the global rail and, inside an open model, that model's own — and
    the invariant is one current marker *per landmark*, not per document. Counting
    the whole page would make the correct two-level state look like a bug and a
    genuinely unmarked workspace look correct.
    """
    for route in (
        "/", "/data-spine", "/portfolios", "/import", "/settings",
        "/analytics", "/benchmarks", "/models", "/discovery", "/platform",
        "/platform/overview", "/reports", "/activity",
    ):
        html = client.get(route).text
        assert _current_markers(html, "rail-body") == 1, (
            f"{route} does not mark exactly one global section"
        )


# ======================================================= presentation boundary


#: Things that are storage details and must never reach a reader. Each of these
#: has actually appeared on a screen at some point in this project's history.
LEAKS = [
    # Python's repr of a dict, from the data-quality flag payload.
    (re.compile(r"\{'[a-z_]+':"), "a serialized Python dict"),
    # A bare None where a value is absent.
    (re.compile(r">\s*None\s*<"), "the literal None"),
    (re.compile(r">\s*null\s*<"), "the literal null"),
    # Python booleans, which are not how a person writes yes and no.
    (re.compile(r">\s*(True|False)\s*<"), "a raw Python boolean"),
    # A microsecond-precision ISO timestamp in visible text.
    (re.compile(r">\s*\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+"), "a raw ISO timestamp"),
]

#: snake_case in visible text. Applied to text nodes only: attributes legitimately
#: carry storage values (form field names, option values, the tooltip that keeps
#: the exact issue code recoverable).
_SNAKE = re.compile(r"\b[a-z]{2,}(?:_[a-z0-9]{2,})+\b")

#: snake_case that is allowed to be visible because it IS the subject: code shown
#: as code, and environment variable names in recovery instructions.
_SNAKE_OK = {
    "start_bat",
    "uw_api_key",
    "database_url",
    "ramos_use_os_truststore",
    "risk_free_rate",
    "data_quality_flag",
    "price_bar",
    "postgresql_x64_17",
}


def _text_nodes(html: str) -> str:
    """Visible text, with tags, script, style and attribute values removed."""
    html = re.sub(r"<script\b.*?</script>", " ", html, flags=re.S)
    html = re.sub(r"<style\b.*?</style>", " ", html, flags=re.S)
    html = re.sub(r"<svg\b.*?</svg>", " ", html, flags=re.S)
    # Drop <code> spans: those show code on purpose.
    html = re.sub(r"<code\b.*?</code>", " ", html, flags=re.S)
    html = re.sub(r"<[^>]+>", "\n", html)
    return html


@pytest.mark.parametrize("route", SCREENS)
def test_no_storage_detail_reaches_a_screen(client, route):
    html = client.get(route).text
    for pattern, what in LEAKS:
        found = pattern.search(html)
        assert not found, f"{route} shows {what}: {found.group(0)!r}"


@pytest.mark.parametrize("route", SCREENS)
def test_no_snake_case_in_visible_text(client, route):
    """`weight_model` is a storage value; "Target weights" is what an advisor calls
    it. The distinction is the frontend's job and it has to hold on every screen.

    Attributes are exempt by construction: a form field is named `construction_mode`
    because that is the wire contract, and the exact issue code stays recoverable
    from the cell's tooltip. Only what a person reads is checked.
    """
    text = _text_nodes(client.get(route).text)
    offenders = {
        m for m in _SNAKE.findall(text) if m.lower() not in _SNAKE_OK
    }
    assert not offenders, f"{route} shows snake_case identifiers: {sorted(offenders)}"


def test_formatters_never_emit_none_or_a_bare_number():
    """The formatters are the boundary. Each one is asserted on its absent case,
    because the absent case is the one that ships broken."""
    assert d.count(None) == d.DASH
    assert d.pct(None) == d.DASH
    assert d.money(None) == d.DASH
    assert d.day(None) == d.DASH
    assert d.when(None) == d.DASH
    assert d.years(None, None) == d.DASH
    assert d.detail_text(None) == d.DASH

    # Thousands separators, because 48645 reads as a phone number.
    assert d.count(48645) == "48,645"
    # Percent is a presentation unit; fractions are the wire format.
    assert d.pct(0.25) == "25.00%"
    # A timestamp for a person, not for a parser.
    assert d.when("2026-08-18T08:17:43.117482+00:00") == "18 Aug 2026, 08:17"
    # Enum values become the words the product uses for them.
    assert d.mode_label("weight_model") == "Target weights"
    assert d.policy_label("semiannual") == "Semi-annual"
    assert d.humanize("total_return") == "total return"
    assert d.humanize("3month") == "3-month"


def test_a_serialized_dict_becomes_a_sentence():
    """The stored data-quality payload is a JSON object, and printing it raw put
    Python repr syntax on screen, truncated mid-word. The human-readable field is
    the whole point of the row."""
    payload = {
        "close": 6.1683,
        "detail": "first close 6.1683 deviates 982.2% from the following 15-bar median",
    }
    out = d.detail_text(payload)
    assert out.startswith("first close 6.1683 deviates")
    assert "{" not in out and "'" not in out

    # With no readable field, the keys are at least de-underscored rather than
    # dumped as an identifier soup.
    assert "_" not in d.detail_text({"bad_key": 1})


def test_unclassified_is_marked_as_a_gap_not_rendered_as_a_sector():
    """"Unclassified" is the vendor failing to classify ETFs, not a sector.

    Rendering it like a real one lets a data gap read as a finding.
    """
    assert 'class="gap"' in d.sector_cell("Unclassified")
    assert 'class="gap"' in d.sector_cell(None)
    assert d.sector_cell("Financials") == "Financials"


def test_classification_values_are_not_colour_coded():
    """Green on "price-only" would imply a quality judgement the data does not
    carry. The exception is marked; the norm stays plain."""
    assert d.basis_cell("price_return") == '<span class="tag">price-only</span>'
    assert "exception" in d.basis_cell("total_return")
    assert "unknown" in d.basis_cell(None)


# ================================================================== theming


def test_both_themes_define_every_token(client):
    """A colour whose only definition lives inside a `prefers-color-scheme` block
    cannot be reached by the in-app toggle, and a token defined for one theme only
    inherits the other theme's value — which is how a "dark mode" ends up with one
    light panel nobody can explain."""
    css = client.get("/static/css/tokens.css").text

    def tokens(block: str) -> set[str]:
        return set(re.findall(r"(--[a-z0-9-]+):", block))

    root = css[css.index(":root {") : css.index("@media (prefers-color-scheme: dark)")]
    media_start = css.index("@media (prefers-color-scheme: dark)")
    attr_start = css.index(':root[data-theme="dark"]')
    media = css[media_start:attr_start]
    attr = css[attr_start:]

    # Metrics and motion are theme-independent by design; colours are not. The
    # exclusion list is exact rather than prefix-based: `--r` as a prefix also
    # swallowed --rule, --rule-2 and --raised, which are exactly the tokens this
    # test exists to check.
    metrics = {"--r-sm", "--r", "--r-lg", "--r-pill", "--hair", "--row", "--row-pad",
               "--cell-x", "--edge-x", "--rail", "--rail-collapsed", "--topbar",
               "--lift", "--lift-high", "--sans", "--mono"}
    colours = {
        t
        for t in tokens(root)
        if t not in metrics
        and not t.startswith(("--t-", "--s-", "--d-", "--ease", "--z-", "--tr-", "--lh"))
    }
    themed = {"--ground", "--chrome", "--chrome-deep", "--surface", "--raised", "--sunken",
              "--ink", "--ink-2", "--muted", "--faint", "--rule", "--rule-2",
              "--accent", "--accent-ink", "--accent-soft", "--accent-line", "--accent-on",
              "--pos", "--pos-soft", "--neg", "--neg-soft", "--warn", "--warn-soft",
              "--info", "--info-soft"}
    assert themed <= colours, f"declared in neither theme: {themed - colours}"

    missing_media = themed - tokens(media)
    missing_attr = themed - tokens(attr)
    assert not missing_media, f"missing from the system-dark block: {sorted(missing_media)}"
    assert not missing_attr, f"missing from the toggled-dark block: {sorted(missing_attr)}"


def test_the_dark_block_lets_an_explicit_light_choice_win(client):
    """`@media (prefers-color-scheme: dark)` must be guarded, or choosing Light on
    a machine set to dark does nothing."""
    css = client.get("/static/css/tokens.css").text
    media = css[css.index("@media (prefers-color-scheme: dark)") :]
    assert ':root:not([data-theme="light"])' in media[:200], (
        "the system-dark block is unguarded, so an explicit light choice cannot win"
    )


def test_text_on_the_accent_is_a_token_not_a_hardcoded_white(client):
    """The dark theme's accent is a LIGHT blue. White on it measured 2.39:1, which
    made the primary action the least readable text in the product."""
    tokens = client.get("/static/css/tokens.css").text
    components = client.get("/static/css/components.css").text
    assert "--accent-on" in tokens
    primary = components[components.index(".btn.primary {") :][:300]
    assert "var(--accent-on)" in primary
    assert "#fff" not in primary.lower()


def test_no_border_colour_is_used_as_text(client):
    """`--rule` and `--rule-2` are tuned to be a 1px line against a surface. As
    text they measured 1.31:1 and 1.86:1 — legible only to someone who already
    knew what it said. Borders and text are different jobs."""
    for name in ("base.css", "shell.css", "components.css", "screens.css"):
        css = client.get(f"/static/css/{name}").text
        for match in re.finditer(r"(?<!-)\bcolor:\s*var\((--rule-?2?)\)", css):
            pytest.fail(f"{name} uses {match.group(1)} as a text colour")


# ================================================================== assets


def test_the_icon_set_is_drawn_not_typed(client):
    """Unicode glyphs and emoji are not an icon system: they carry another
    designer's stroke weight and shift between platforms."""
    assert len(d.ICONS) >= 20
    for name, body in d.ICONS.items():
        assert "<path" in body or "<circle" in body or "<rect" in body, name

    svg = d.icon("search")
    assert 'viewBox="0 0 16 16"' in svg
    assert 'aria-hidden="true"' in svg, "an icon beside a label must not be announced twice"
    assert 'data-glyph="search"' in svg

    # A misspelled name renders nothing rather than raising: a missing icon is a
    # visible gap, not a 500 on a screen that otherwise works.
    assert d.icon("no-such-icon") == ""


@pytest.mark.parametrize("route", SCREENS)
def test_no_screen_ships_an_emoji_as_an_icon(client, route):
    html = client.get(route).text
    emoji = re.findall(r"[\U0001F300-\U0001FAFF←-⇿☀-➿]", html)
    assert not emoji, f"{route} uses {emoji[:5]} where a drawn icon belongs"


def test_asset_urls_survive_a_missing_file():
    """A missing asset should show up in the network panel, where it can be
    diagnosed, rather than as a 500 from the template layer."""
    assert d.asset("css/tokens.css").startswith("/static/css/tokens.css?v=")
    assert d.asset("nope.css") == "/static/nope.css"


# ================================================================= behaviour


def test_the_builder_still_works_with_scripting_off(client):
    """Every action on the builder is a submit button and the server re-renders.

    The script layer adds a live weight total and grows the table; nothing depends
    on it. Asserted because "add a little JavaScript" is how a form quietly stops
    working without one.
    """
    html = client.get("/portfolios/new").text
    assert 'method="post"' in html
    assert 'action="/portfolios/new"' in html
    for action in ("add", "save", "normalize", "equalize"):
        assert f'value="{action}"' in html, f"the {action} action needs a submit button"
    assert 'name="ticker"' in html and 'name="weight"' in html


def test_a_blank_builder_is_not_reported_as_wrong(client):
    """A new portfolio is empty and therefore invalid, but telling someone their
    blank form is broken before they have typed a character trains them to ignore
    the panel that will later carry something worth reading."""
    html = client.get("/portfolios/new").text
    assert "data-untouched" in html, (
        "the enhancement script needs to know not to paint a blank form red"
    )
    assert "no holdings yet" in html
    assert "points under" not in html


def test_the_lookup_seeds_the_builder(client):
    """`?add=TICKER` is where the top-bar lookup navigates, so finding a security
    and starting a portfolio from it is one action rather than two."""
    html = client.get("/portfolios/new?add=MSFT").text
    assert 'value="MSFT"' in html

    # The value arrives in a URL, so it is validated rather than trusted. A
    # rejected seed opens an ordinary blank builder: the intent was "start a
    # portfolio", and an error page serves nobody.
    for hostile in ("<script>", "A" * 40, "../../etc", "' OR 1=1"):
        resp = client.get("/portfolios/new", params={"add": hostile})
        assert resp.status_code == 200
        assert "<script>alert" not in resp.text
        assert "script&gt;" in resp.text or hostile.upper() not in resp.text


def test_sorting_affordances_only_appear_where_sorting_works(client):
    """A header that looks sortable on a table that does not sort is a lie the
    user finds out about by clicking. The affordance is attached by the script, to
    tables that opt in."""
    html = client.get("/data-spine").text
    assert "data-sortable" in html
    assert 'data-sort="num"' in html, "numeric columns must sort as numbers"
    # A formatted figure needs its raw value, or "1,200" sorts below "9".
    assert "data-sort-value" in html


def test_the_database_being_down_produces_a_readable_screen(monkeypatch, client):
    """The one screen that must render with the store gone.

    It names the two things that are actually wrong in practice rather than
    printing a driver exception and leaving the reader to work out which.
    """
    from ramos.api import app as app_module

    monkeypatch.setattr(
        app_module, "_db_ok", lambda: (False, "connection refused on port 5432")
    )
    # Phase 9: the dashboard this exercises moved from `/` to `/platform/overview`.
    # `/` is now a redirect and touches no database.
    resp = client.get("/platform/overview")
    assert resp.status_code == 200
    html = resp.text
    assert "Cannot reach PostgreSQL" in html
    assert "connection refused on port 5432" in html, "the cause must still be visible"
    assert "DATABASE_URL" in html, "the screen must say what to check"
    # The shell survives, so navigation still works while the store is down.
    assert 'class="rail"' in html
    assert "no database" in html

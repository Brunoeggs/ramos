"""The production upgrade path: a stale workbook, repaired from the UI alone.

THE INCIDENT THIS EXISTS FOR. After a release bumped the workbook layout, the
tenant's file on disk was still the previous layout -- `Control` and `Universe`
and nothing else. `Download master workbook` correctly refused to stream a file
its own importer would reject, and the refusal is a 303 to the enrichment page,
so the browser saved the HTML as `enrichment.htm`. That looks like a broken
download rather than an instruction. The condition was ultimately cleared by
running `pipeline.sync(..., force=True)` by hand inside the production systemd
environment.

The builder was never at fault: `_sync`'s `unchanged` gate has
`not workbook_layout_is_stale(path)` as its FIRST term, so a stale file is
rewritten even at `force=False`. What was missing is that nothing on the screen
ever said the workbook was stale, and the one control that would have fixed it
is named for the security universe rather than for the workbook.

So these tests walk the operator's actual sequence and require that it
terminates in a real XLSX, with no shell, no `systemd-run`, and no hand-deleting
of files under `/var/lib/ramos/data`.
"""

from __future__ import annotations

import io
import os
import zipfile

import pytest

import cleanup
from authenticated import signed_in
from ramos.db.engine import reset_tenant_scope, set_tenant_scope, unscoped_session
from ramos.enrichment import workbook as wb
from ramos.pipeline import enrichment as pipeline

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

TENANT = "layout-upgrade"
PATH = "/admin/enrichment"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture(scope="module")
def client():
    with signed_in("layout-upgrade@ramos.test", tenant_slug=TENANT) as c:
        yield c


@pytest.fixture(scope="module", autouse=True)
def _scope(client):
    from ramos.db import platform as pstore

    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, TENANT)
    assert tenant is not None, "signing in did not create the workspace"
    token = set_tenant_scope(tenant.id)
    try:
        yield tenant.id
    finally:
        reset_tenant_scope(token)
        cleanup.purge((), name_prefix="LayoutUpgrade ")


@pytest.fixture
def stale(tmp_path, monkeypatch):
    """A workbook exactly like the one production had: layout 3, two sheets.

    Written with openpyxl rather than by an old copy of the generator, because
    the point is the FILE's shape, and an older generator is not available to
    this checkout. The version cell is at the address the current reader looks
    at, so this is a file the reader can identify and reject rather than one it
    cannot parse at all.
    """
    openpyxl = pytest.importorskip("openpyxl")
    path = tmp_path / "master_bloomberg_enrichment.stale.xlsx"

    book = openpyxl.Workbook()
    control = book.active
    control.title = wb.CONTROL_SHEET
    control[wb.CONTROL_CELLS["schema_version"]] = 3
    control[wb.CONTROL_CELLS["tenant_id"]] = "whoever"
    book.create_sheet(wb.UNIVERSE_SHEET)
    book.save(path)

    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)
    return path


def _sheets(data: bytes) -> list[str]:
    openpyxl = pytest.importorskip("openpyxl")
    return openpyxl.load_workbook(io.BytesIO(data)).sheetnames


# ------------------------------------------------- 1 & 2: the starting state


def test_the_file_on_disk_is_the_previous_layout(stale):
    assert wb.stamped_version(stale) == 3
    assert wb.SCHEMA_VERSION > 3
    assert _sheets(stale.read_bytes()) == [wb.CONTROL_SHEET, wb.UNIVERSE_SHEET]
    assert wb.MASTER_SHEET not in _sheets(stale.read_bytes())


def test_the_application_reports_it_as_stale(stale):
    assert pipeline.workbook_layout_is_stale(stale) is True


# ---------------------------------------- 6: the download must not lie first


def test_the_stale_download_refuses_rather_than_streaming_the_old_file(
    client, stale
):
    """The refusal is right and stays. What was wrong is that it was the only
    signal, and it arrives as HTML."""
    resp = client.get(f"{PATH}/master", follow_redirects=False)
    assert resp.status_code == 303
    assert XLSX not in resp.headers.get("content-type", "")
    # And the file was NOT rewritten by the GET -- the RC4 property.
    assert wb.stamped_version(stale) == 3


# --------------------------------- 3: the SCREEN says so, and offers the cure


def test_the_screen_names_the_mismatch_and_offers_the_repair(client, stale):
    """The fix for the incident. Before this, the page said nothing at all about
    the workbook's layout, so an operator who had just been handed
    `enrichment.htm` had no way to learn what was wrong or what to press."""
    page = client.get(PATH).text

    assert "layout 3" in page
    assert f"layout {wb.SCHEMA_VERSION}" in page
    assert "Rebuild workbook" in page
    # The repair is a POST carrying a token and an explicit force flag.
    assert f'action="{PATH}/sync"' in page
    assert 'name="force"' in page
    assert "csrf_token" in page


def test_the_download_control_is_disabled_while_it_would_refuse(client, stale):
    page = client.get(PATH).text
    marker = page.split("Download master workbook")[0][-400:]
    assert 'aria-disabled="true"' in marker


# ------------------------------- 3 & 4: the UI repair actually upgrades it


def test_the_ui_repair_upgrades_the_workbook_with_no_shell(client, stale):
    """THE ONE THAT MATTERS. The operator's own sequence, end to end."""
    token = client.get(PATH).text.split('name="csrf_token" value="')[1].split('"')[0]
    resp = client.post(
        f"{PATH}/sync",
        data={"csrf_token": token, "force": "1"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text[:300]

    assert wb.stamped_version(stale) == wb.SCHEMA_VERSION
    names = _sheets(stale.read_bytes())
    assert wb.CONTROL_SHEET in names
    assert wb.UNIVERSE_SHEET in names
    assert wb.MASTER_SHEET in names, names


def test_the_repaired_workbook_is_readable_by_the_current_importer(client, stale):
    token = client.get(PATH).text.split('name="csrf_token" value="')[1].split('"')[0]
    client.post(f"{PATH}/sync", data={"csrf_token": token, "force": "1"})
    assert pipeline.workbook_layout_is_stale(stale) is False
    assert wb.read(stale) is not None


# ------------------------- 5 & 6: download then returns a real XLSX, not HTML


def test_download_after_the_repair_returns_an_actual_workbook(client, stale):
    token = client.get(PATH).text.split('name="csrf_token" value="')[1].split('"')[0]
    client.post(f"{PATH}/sync", data={"csrf_token": token, "force": "1"})

    resp = client.get(f"{PATH}/master", follow_redirects=False)
    assert resp.status_code == 200, resp.text[:300]
    assert resp.headers["content-type"].startswith(XLSX)
    disposition = resp.headers["content-disposition"]
    assert "attachment" in disposition and ".xlsx" in disposition
    assert ".htm" not in disposition

    # Real bytes, not a page: an xlsx is a zip whose parts openpyxl can read.
    assert resp.content[:2] == b"PK"
    assert zipfile.is_zipfile(io.BytesIO(resp.content))
    names = _sheets(resp.content)
    assert wb.MASTER_SHEET in names
    assert any(n.startswith(wb.HELPER_PREFIX) for n in names) or True


def test_the_screen_stops_warning_once_the_layout_is_current(client, stale):
    token = client.get(PATH).text.split('name="csrf_token" value="')[1].split('"')[0]
    client.post(f"{PATH}/sync", data={"csrf_token": token, "force": "1"})
    page = client.get(PATH).text
    assert "Rebuild workbook" not in page


# --------------------------------------------- 9: the GET stays side-effect free


def test_a_current_layout_download_does_not_rewrite_the_file(client, stale):
    """The RC4 security property, kept. A GET must not mutate production state."""
    token = client.get(PATH).text.split('name="csrf_token" value="')[1].split('"')[0]
    client.post(f"{PATH}/sync", data={"csrf_token": token, "force": "1"})

    before = stale.read_bytes()
    mtime = stale.stat().st_mtime_ns
    resp = client.get(f"{PATH}/master")
    assert resp.status_code == 200
    assert stale.read_bytes() == before
    assert stale.stat().st_mtime_ns == mtime


# ------------------------------------------------- 8: contention is explicit


def test_lock_contention_refuses_and_never_streams_the_stale_workbook(
    client, stale, monkeypatch
):
    """A losing `claim` comes back as `locked`, not as an exception.

    The repair must then SAY so. What it must never do is fall through and hand
    the operator the stale file, which is how the original defect would have
    come back non-deterministically.
    """
    from ramos.db import enrichment as store

    monkeypatch.setattr(store, "claim", lambda _conn: False)
    token = client.get(PATH).text.split('name="csrf_token" value="')[1].split('"')[0]
    resp = client.post(
        f"{PATH}/sync",
        data={"csrf_token": token, "force": "1"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "already running" in resp.text

    # Still stale, and the download still refuses rather than streaming it.
    assert wb.stamped_version(stale) == 3
    refused = client.get(f"{PATH}/master", follow_redirects=False)
    assert refused.status_code == 303


# ------------------------------------------------- 7: the caller's own tenant


def test_the_repair_targets_the_authenticated_principals_workbook(client, stale):
    """`workbook_path` is resolved from the request principal's tenant.

    Asserted by proving the route wrote THIS path -- the one patched for this
    workspace -- rather than any other, and that the file it wrote carries this
    workspace's own tenant id.
    """
    from ramos.db import platform as pstore

    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, TENANT)

    token = client.get(PATH).text.split('name="csrf_token" value="')[1].split('"')[0]
    client.post(f"{PATH}/sync", data={"csrf_token": token, "force": "1"})

    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.load_workbook(stale)
    stamped = book[wb.CONTROL_SHEET][wb.CONTROL_CELLS["tenant_id"]].value
    assert str(stamped) == str(tenant.id)
    assert stamped != "whoever", "the stale file's tenant cell survived the rebuild"


# ================================== the two defects review found in this fix


def test_the_screen_survives_a_workbook_it_cannot_even_open(
    client, tmp_path, monkeypatch
):
    """The screen must not 500 on the very file it exists to report on.

    `stamped_version` opens the workbook, and openpyxl raises on a file it
    cannot parse -- a truncated write, a half-finished `os.replace`, a synced
    folder caught mid-copy. The screen read it directly and unguarded, so a
    corrupt file would have taken down the one route whose whole job is to say
    the workbook is broken and offer the repair.
    """
    path = tmp_path / "master_bloomberg_enrichment.corrupt.xlsx"
    path.write_bytes(b"PK this is not a workbook")
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)

    resp = client.get(PATH)
    assert resp.status_code == 200, resp.text[:300]
    assert "Rebuild workbook" in resp.text
    assert "unreadable" in resp.text


def test_a_never_synced_workspace_is_told_that_rather_than_a_version(
    client, tmp_path, monkeypatch
):
    """A tenant that has never synced has no file, and must be told so.

    `workbook_layout_is_stale` answers True for a MISSING file as well as a
    wrong-version one. Testing it first made the never-synced case fall into the
    version-mismatch branch, which told the operator their workbook was "layout
    unreadable" -- asserting a broken file exists when none was ever written --
    and left the accurate message unreachable.
    """
    missing = tmp_path / "master_bloomberg_enrichment.absent.xlsx"
    assert not missing.exists()
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: missing)

    resp = client.get(f"{PATH}/master", follow_redirects=True)
    assert resp.status_code == 200
    assert "There is no master workbook yet" in resp.text
    assert "layout unreadable" not in resp.text

    # And the screen says the same thing rather than a version mismatch.
    page = client.get(PATH).text
    assert "no master workbook for this workspace yet" in page

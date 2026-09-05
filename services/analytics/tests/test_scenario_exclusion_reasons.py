"""Why a holding is missing from a replay, and the claim the screen used to invent.

THE DEFECT. The Scenarios screen reported every holding it could not replay as
having "had not yet listed". That is a claim about the security, and nothing
established it -- `_coverage` decides covered/uncovered purely on whether
`price_bar` holds a session inside the window, and its own `reason` string was
correctly cause-agnostic. The causal sentence was added afterwards, in the UI,
and applied to every uncovered holding regardless.

It was false for a real holding. MODEL 2 holds TMUS, whose `security.ipo_date`
is 2007-04-19 -- five months BEFORE the Global Financial Crisis window opens on
2007-10-09. It was listed and trading. Ramos's earliest stored bar for it is
2013-05-01. The security existed; the history is missing. Reported as "had not
yet listed", that is not a smaller error than a wrong number: it tells an
operator there is nothing to fix, when the remedy is to ingest the data.

WHAT DID NOT CHANGE, and these tests pin it:

- `MINIMUM_GROSS_COVERAGE` is still exactly 0.80.
- The coverage DECISION is unchanged -- a holding with no stored session in the
  window is still excluded, and the arithmetic is still gross-weighted.
- MODEL 2 over the GFC still reports 21.00% and still refuses a figure.
- Nothing is proxied, forward-filled, back-filled or spliced from a predecessor.

Only the explanation changed, and only where evidence supports a different one.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.pipeline.scenarios import _why_uncovered
from ramos.scenarios.types import (
    COMPLETE_COVERAGE,
    MINIMUM_GROSS_COVERAGE,
    Coverage,
    ExclusionReason,
    HoldingCoverage,
    ScenarioStatus,
)

#: The Global Financial Crisis window, as the registry defines it.
GFC_START = date(2007, 10, 9)
GFC_END = date(2009, 3, 9)


# ==================================================== G. the threshold is fixed


def test_the_coverage_floor_is_exactly_eighty_percent():
    """The one number this whole investigation was forbidden to move."""
    assert MINIMUM_GROSS_COVERAGE == 0.80
    assert COMPLETE_COVERAGE == 0.999


# ============================== B/C/E. the classifier, from evidence alone


def test_a_security_listed_after_the_window_is_not_yet_listed():
    """B. The only case where "had not yet listed" is a true sentence.

    VST's real values: listed 2016-10-04, a decade after the window opened.
    """
    got = _why_uncovered(
        listed_on=date(2016, 10, 4),
        delisted_on=None,
        first_stored=date(2016, 10, 4),
        last_stored=None,
        start=GFC_START,
    )
    assert got["reason_code"] is ExclusionReason.NOT_YET_LISTED
    assert "2016-10-04" in got["reason"], "the date is not quoted for checking"


def test_a_listed_security_with_no_stored_history_is_not_called_unlisted():
    """C. THE REGRESSION. TMUS's real values.

    Listed 2007-04-19, before the window opened on 2007-10-09; earliest stored
    bar 2013-05-01. It was trading. Calling this "had not yet listed" is the
    defect, and it must not be reachable again.
    """
    got = _why_uncovered(
        listed_on=date(2007, 4, 19),
        delisted_on=None,
        first_stored=date(2013, 5, 1),
        last_stored=None,
        start=GFC_START,
    )
    assert got["reason_code"] is ExclusionReason.NO_STORED_HISTORY
    assert "not yet listed" not in got["reason"].lower()
    assert "had not listed" not in got["reason"].lower()
    assert "2013-05-01" in got["reason"], (
        "the earliest bar held is not reported, so the gap cannot be checked"
    )
    assert "gap" in got["reason"].lower(), (
        "the reason does not say this is a data gap rather than a fact about "
        "the security"
    )


def test_a_security_with_no_history_at_all_still_says_so_precisely():
    got = _why_uncovered(
        listed_on=date(1990, 1, 1),
        delisted_on=None,
        first_stored=None,
        last_stored=None,
        start=GFC_START,
    )
    assert got["reason_code"] is ExclusionReason.NO_STORED_HISTORY
    assert "no price history is stored" in got["reason"].lower()


def test_a_delisted_security_is_named_as_delisted():
    got = _why_uncovered(
        listed_on=date(1990, 1, 1),
        delisted_on=date(2001, 6, 1),
        first_stored=date(1990, 1, 2),
        last_stored=None,
        start=GFC_START,
    )
    assert got["reason_code"] is ExclusionReason.DELISTED
    assert "2001-06-01" in got["reason"]


def test_no_listing_date_claims_no_cause():
    """The honest fallback. Excluding the holding never needed a cause, so the
    absence of evidence produces an absence of claim rather than the likeliest
    story."""
    got = _why_uncovered(
        listed_on=None, delisted_on=None, first_stored=None,
        last_stored=None, start=GFC_START
    )
    assert got["reason_code"] is ExclusionReason.UNDETERMINED
    assert "not yet listed" not in got["reason"].lower()
    assert "no listing date on file" in got["reason"].lower()


def test_the_classifier_never_invents_a_predecessor():
    """E. ABBV's real values: listed 2013-01-02, spun out of Abbott.

    Abbott's history is not ABBV's, and this function has no field in which a
    predecessor could be named or its returns borrowed. The security is excluded
    on its own record.
    """
    got = _why_uncovered(
        listed_on=date(2013, 1, 2),
        delisted_on=None,
        first_stored=date(2013, 1, 2),
        last_stored=None,
        start=GFC_START,
    )
    assert got["reason_code"] is ExclusionReason.NOT_YET_LISTED
    assert set(got) == {"reason_code", "reason"}, (
        "the classifier grew a field a predecessor could be spliced through"
    )
    for forbidden in ("abt", "abbott", "predecessor", "proxy", "substitut"):
        assert forbidden not in got["reason"].lower()


@pytest.mark.parametrize(
    "listed_on,expected",
    [
        (GFC_START, ExclusionReason.NO_STORED_HISTORY),  # listed exactly at open
        (date(2007, 10, 10), ExclusionReason.NOT_YET_LISTED),  # one day after
        (date(2007, 10, 8), ExclusionReason.NO_STORED_HISTORY),  # one day before
    ],
)
def test_the_boundary_is_the_window_start(listed_on, expected):
    """A security listed ON the day the window opens was there for it."""
    got = _why_uncovered(
        listed_on=listed_on, delisted_on=None, first_stored=None,
        last_stored=None, start=GFC_START
    )
    assert got["reason_code"] is expected


# ============================== F/H/I. the arithmetic and the policy, unmoved


def _cov(*pairs: tuple[str, float, bool]) -> Coverage:
    holdings = tuple(
        HoldingCoverage(ticker=t, weight=w, covered=c) for t, w, c in pairs
    )
    return Coverage(
        holdings=holdings,
        net_covered=sum(w for _, w, c in pairs if c),
        gross_covered=sum(abs(w) for _, w, c in pairs if c),
        net_total=sum(w for _, w, _ in pairs),
        gross_total=sum(abs(w) for _, w, _ in pairs),
    )


def test_coverage_is_the_exact_gross_weight_sum():
    """F. MODEL 2's real weights over the GFC, to the cent.

    Covered: AMZN, ETN, GILD, MCK, NFLX, NVDA, WMT at 0.03 each = 0.21.
    Uncovered: EGGS .22, EGGY .22, CLIP .10, EGGQ .10, GOOG .05, ABBV .04,
    TMUS .03, VST .03 = 0.79. Gross total 1.00, so 21.00% exactly.
    """
    coverage = _cov(
        ("AMZN", 0.03, True), ("ETN", 0.03, True), ("GILD", 0.03, True),
        ("MCK", 0.03, True), ("NFLX", 0.03, True), ("NVDA", 0.03, True),
        ("WMT", 0.03, True),
        ("EGGS", 0.22, False), ("EGGY", 0.22, False), ("CLIP", 0.10, False),
        ("EGGQ", 0.10, False), ("GOOG", 0.05, False), ("ABBV", 0.04, False),
        ("TMUS", 0.03, False), ("VST", 0.03, False),
    )
    assert coverage.gross_total == pytest.approx(1.00)
    assert coverage.gross_covered == pytest.approx(0.21)
    assert coverage.gross_share == pytest.approx(0.21)
    # Excluded holdings stay in the DENOMINATOR. Dropping them would report this
    # book as 100% covered over a window it cannot describe.
    assert len(coverage.holdings) == 15
    assert len(coverage.uncovered) == 8


def test_below_the_floor_still_refuses():
    """H. 21% is below 80%, and the status says so."""
    coverage = _cov(("A", 0.21, True), ("B", 0.79, False))
    assert coverage.gross_share == pytest.approx(0.21)
    assert coverage.status() is ScenarioStatus.INSUFFICIENT_COVERAGE


def test_at_and_above_the_floor_still_reports():
    """I. The floor is a floor, not a ceiling -- the fix did not raise it."""
    at = _cov(("A", 0.80, True), ("B", 0.20, False))
    assert at.gross_share == pytest.approx(0.80)
    assert at.status() is ScenarioStatus.PARTIAL_COVERAGE

    full = _cov(("A", 1.00, True))
    assert full.status() is ScenarioStatus.AVAILABLE


def test_gross_uses_absolute_weights_so_a_short_leg_cannot_hide():
    """A 130/30 book whose short leg is uncovered must not read as covered."""
    coverage = _cov(("LONG", 1.30, True), ("SHORT", -0.30, False))
    # Net flatters it to 130%: the uncovered short is subtracted from the
    # denominator, so the missing leg makes the book look MORE covered.
    assert coverage.net_share == pytest.approx(1.30 / 1.00)
    # Gross tells the truth -- 81.25%, and it is the one the policy reads.
    assert coverage.gross_share == pytest.approx(1.30 / 1.60)
    assert coverage.gross_share < coverage.net_share
    assert coverage.status() is ScenarioStatus.PARTIAL_COVERAGE


# ============================================ K. nothing synthetic was added


def test_no_proxy_or_synthetic_history_was_introduced():
    """K. The fix touched explanation, never data.

    Greps the two modules the fix changed for the mechanisms that would have
    manufactured coverage instead of describing its absence.
    """
    from pathlib import Path

    from ramos.config import REPO_ROOT

    src = REPO_ROOT / "services/analytics/src/ramos"
    for rel in ("pipeline/scenarios.py", "db/scenarios.py", "api/scenarios.py"):
        text = (src / rel).read_text(encoding="utf-8")
        lowered = text.lower()
        for forbidden in (
            "forward_fill", "ffill", "backfill", "back_fill",
            "synthetic", "fabricat",
        ):
            assert forbidden not in lowered, f"{rel} mentions {forbidden}"
        # A predecessor/proxy substitution would need a mapping to splice from.
        for forbidden in ("predecessor_ticker", "proxy_ticker", "alias_ticker"):
            assert forbidden not in lowered, f"{rel} gained {forbidden}"
    assert Path(src).is_dir()


# ================================ A/D/J. against the real workspace, needs a DB


def _db_available() -> bool:
    try:
        from ramos.db.engine import connect

        with connect() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


needs_db = pytest.mark.skipif(not _db_available(), reason="no reachable DATABASE_URL")


@needs_db
def test_google_is_excluded_for_the_right_reason_and_no_class_a_history_is_borrowed():
    """A + D. GOOG is the name that prompted this investigation.

    Google listed in 2004, so "had not yet listed" over a 2007-2009 window reads
    as obviously wrong -- and it is not. The security Ramos holds is Alphabet's
    **Class C**, created by the April 2014 share split, and its record says
    `ipo_date` 2014-03-27 with no bar before that date. The Class C share did not
    exist during the crisis.

    The pre-split history belongs to the Class A line, which trades as GOOGL and
    is a DIFFERENT security. It is not in this database at all, and borrowing it
    would be exactly the share-class splicing the brief forbids. So the exclusion
    is correct; what was wrong was only that every other absence wore the same
    sentence.
    """
    from ramos.db.engine import session

    with session() as conn:
        row = conn.execute(
            "SELECT ipo_date, inception_date FROM security WHERE ticker = 'GOOG'"
        ).fetchone()
        if row is None:
            pytest.skip("GOOG is not held in this database")
        listed_on = row[0] or row[1]
        first = conn.execute(
            """
            SELECT min(b.day) FROM price_bar b
            JOIN security s ON s.id = b.security_id
            WHERE s.ticker = 'GOOG' AND b.session = 'r'
            """
        ).fetchone()[0]
        alias = conn.execute(
            "SELECT count(*) FROM security WHERE ticker = 'GOOGL'"
        ).fetchone()[0]

    assert listed_on is not None, "GOOG carries no listing date to reason from"
    assert listed_on > GFC_START, (
        f"GOOG lists as {listed_on}, on or before the window opened -- if that is "
        "right then its exclusion is a data gap, not a listing fact"
    )
    assert first is None or first >= listed_on

    got = _why_uncovered(
        listed_on=listed_on, delisted_on=None, first_stored=first,
        last_stored=None, start=GFC_START
    )
    assert got["reason_code"] is ExclusionReason.NOT_YET_LISTED

    # And no alias resolution quietly reached for the Class A line. `alias` is
    # reported rather than asserted on: whether GOOGL happens to be held is a
    # fact about the workspace, not about this code. What must hold either way is
    # that nothing resolves one ticker's history through another.
    from ramos.db import scenarios as store

    for forbidden in ("resolve_alias", "alias_for", "predecessor_of"):
        assert not hasattr(store, forbidden), (
            f"{forbidden} appeared; splicing one security's history onto another "
            "is a methodology decision, not an implementation detail"
        )
    sql = __import__("inspect").getsource(store)
    assert "GOOGL" not in sql and "googl" not in sql, (
        f"the scenario store names a specific alias ticker (GOOGL held: {alias})"
    )


@needs_db
def test_model_two_over_the_gfc_still_reports_twenty_one_percent_and_refuses():
    """The whole reported symptom, end to end. Coverage and policy unmoved."""
    from ramos.db.engine import session
    from ramos.pipeline.scenarios import replay
    from ramos.scenarios import registry

    definition = registry.scenario("gfc_2008")
    with session() as conn:
        book = conn.execute(
            "SELECT id FROM portfolio WHERE name = 'MODEL 2' AND is_archived = false"
        ).fetchone()
        if book is None:
            pytest.skip("MODEL 2 is not in this workspace")
        result = replay(conn, definition, str(book[0]))

    assert result.coverage.gross_share == pytest.approx(0.21, abs=5e-5)
    assert result.status is ScenarioStatus.INSUFFICIENT_COVERAGE

    by_code: dict[str, list[str]] = {}
    for h in result.coverage.uncovered:
        by_code.setdefault(h.reason_code.value, []).append(h.ticker)

    assert "TMUS" in by_code.get("no_stored_history", []), (
        "TMUS is listed 2007-04-19, before this window opened; reporting it as "
        "unlisted is the defect this module exists for"
    )
    for ticker in ("EGGS", "EGGY", "EGGQ", "CLIP", "GOOG", "ABBV", "VST"):
        assert ticker in by_code.get("not_yet_listed", []), (
            f"{ticker} listed after the window opened and should say so"
        )


@needs_db
def test_the_screen_states_only_causes_the_data_supports():
    """J. The rendered sentence, not the payload.

    The bug lived in presentation, so the regression has to read what the server
    actually sends.
    """
    import re

    from tests.authenticated import signed_in

    with signed_in() as client:
        book = client.get("/api/portfolios")
        model = next(
            (m for m in book.json() if (m.get("name") or "") == "MODEL 2"), None
        )
        if model is None:
            pytest.skip("MODEL 2 is not in this workspace")
        resp = client.get(
            f"/models/{model['id']}/scenarios",
            params=[
                ("mode", "historical"),
                ("scenario", "gfc_2008"),
                ("benchmark", "sp500"),
            ],
        )

    assert resp.status_code == 200
    text = re.sub(r"<[^>]+>", "", resp.text)

    assert "21.00%" in text or "21%" in text
    assert not re.search(r"TMUS[^.]*had not yet listed", text), (
        "the screen still tells the reader TMUS was unlisted"
    )
    assert re.search(r"TMUS[^.]*no history", text), (
        "the screen does not report TMUS's absence as a data gap"
    )
    assert "had not yet listed" in text, (
        "the accurate case lost its sentence -- the seven genuinely unlisted "
        "holdings should still say so"
    )


# ================ the two enumerations of one vocabulary, held together


def test_every_exclusion_reason_has_a_sentence_on_the_screen():
    """`_ABSENCE_PHRASING` is a second enumeration of `ExclusionReason`.

    Two enumerations of one vocabulary are how they come to disagree, and this
    codebase has been bitten by exactly that before -- migration 012's
    `esv_field` CHECK was typed from memory and got four of twelve field names
    wrong. Here the cost would be quieter: a fifth reason code with no phrasing
    row would drop its holdings out of the grouped summary while the coverage
    table below still listed them. The screen has a catch-all so nothing
    vanishes, but the catch-all is a net, not a plan -- this is the plan.
    """
    from ramos.api.scenarios import _ABSENCE_PHRASING

    phrased = {code for code, _plural, _singular in _ABSENCE_PHRASING}
    declared = {member.value for member in ExclusionReason}
    assert phrased == declared, (
        f"phrasing and reason codes disagree: "
        f"only in code {sorted(declared - phrased)}, "
        f"only in phrasing {sorted(phrased - declared)}"
    )


def test_a_holding_is_never_dropped_from_the_summary(monkeypatch):
    """The catch-all, exercised. A code with no phrasing row must still print.

    Asserted by feeding a reason code the phrasing table does not know, which is
    what a future enum member without a row would look like.
    """
    from ramos.api import scenarios as screen

    subject = {
        "late_reasons": [
            {"ticker": "AAA", "reason_code": "not_yet_listed"},
            {"ticker": "BBB", "reason_code": "a_code_nobody_phrased"},
        ]
    }
    html = "".join(screen._absence_sentences(subject, ["AAA", "BBB"], ""))
    assert "AAA" in html
    assert "BBB" in html, "a holding with an unknown reason code vanished"


def test_an_unknown_cause_is_not_described_as_unlisted():
    """The fallback must not re-introduce the defect by another route."""
    from ramos.api import scenarios as screen

    # No reasons at all -- an older payload shape.
    html = "".join(screen._absence_sentences({}, ["AAA", "BBB"], ""))
    assert "AAA" in html and "BBB" in html
    assert "had not yet listed" not in html, (
        "the cause-free fallback claims a cause"
    )


# ==================== the stored range, which used to be fetched and ignored


def test_history_that_ends_before_the_window_is_not_called_a_data_gap():
    """A series that stops and a security that stopped look the same from here.

    `delisting_date` is populated far less reliably than `ipo_date`, so a
    security whose last bar predates the window and which carries no delisting
    date would otherwise have been told "this is a gap in Ramos's data" -- the
    same overclaim, one branch over. `last_stored` was already being fetched and
    thrown away.
    """
    got = _why_uncovered(
        listed_on=date(1990, 1, 1),
        delisted_on=None,
        first_stored=date(1990, 1, 2),
        last_stored=date(1999, 6, 30),
        start=GFC_START,
    )
    assert got["reason_code"] is ExclusionReason.HISTORY_ENDS_BEFORE_WINDOW
    assert "1999-06-30" in got["reason"]
    assert "gap in ramos" not in got["reason"].lower(), (
        "it claims a fixable data gap for a series that may have ended because "
        "the security did"
    )


def test_a_real_delisting_still_outranks_the_stored_range():
    """When the security master DOES know, its answer is the one given."""
    got = _why_uncovered(
        listed_on=date(1990, 1, 1),
        delisted_on=date(2001, 6, 1),
        first_stored=date(1990, 1, 2),
        last_stored=date(2001, 5, 31),
        start=GFC_START,
    )
    assert got["reason_code"] is ExclusionReason.DELISTED


@pytest.mark.parametrize(
    "delisted_on,expected",
    [
        (date(2007, 10, 8), ExclusionReason.DELISTED),
        # Delisted ON the day the window opens: it traded that day, so it is not
        # "already gone". Mirrors the listed_on boundary, which treats a security
        # listed on the opening day as present for the window.
        (GFC_START, ExclusionReason.NO_STORED_HISTORY),
    ],
)
def test_the_delisting_boundary_mirrors_the_listing_boundary(delisted_on, expected):
    got = _why_uncovered(
        listed_on=date(1990, 1, 1),
        delisted_on=delisted_on,
        first_stored=date(1990, 1, 2),
        last_stored=None,
        start=GFC_START,
    )
    assert got["reason_code"] is expected

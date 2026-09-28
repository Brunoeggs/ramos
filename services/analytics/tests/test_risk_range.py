"""The PM-assigned Risk Score Range: validation, rendering, and the absence.

**THIS MODULE REPLACES `test_model_band_score.py`, WHICH TESTED A FEATURE THAT
NO LONGER EXISTS.** That module asserted, across forty-two tests, that a
portfolio called "Model 3" displayed 19 / 32 -- the midpoint of the third
strategic model's questionnaire band, resolved from the portfolio's own NAME.
RC15 deletes that resolution outright and replaces it with two integers a
portfolio manager enters and this application stores. The old tests were not
failing because of a regression; their subject was removed on purpose, so they
are removed rather than adjusted to keep passing.

The one test carried over unchanged is
`test_the_measured_score_still_exists_and_still_cannot_see_the_model`. It
guards the OTHER score -- `modelrisk.score()`, the measured calibration-3.0.0
figure -- which is retained as an internal diagnostic and is still the only
thing in the application that can answer "is this book running at the risk its
model claims?". RC15 does not touch it, and the point of keeping its test here
is that the two scores must stay distinguishable.

What the displayed figure is now, stated plainly so nobody reads it as
analysis: a classification a person made. It cannot move with the holdings, it
is not a measurement, and it is not the per-holding Beta, Standard Deviation,
R-Squared or Sharpe Ratio in the advisor sheet's Risk band -- those are
Bloomberg readings of securities.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from ramos.alignment import modelrisk, modelscale
from ramos.alignment.portfolio import ScoreStatus

SRC = Path(__file__).resolve().parents[1] / "src" / "ramos"


# ------------------------------------------------------------- the axis itself


def test_the_range_axis_tops_out_where_the_questionnaire_does():
    """32 is derived from the instrument, not retyped beside it.

    Eight questions scoring one to four apiece. If the questionnaire ever grows
    a question the ceiling follows it, which is the whole reason `RANGE_MAX` is
    computed from `QUESTIONNAIRE_MAX` rather than written as a literal.
    """
    assert modelscale.RANGE_MAX == modelscale.QUESTIONNAIRE_MAX == 32
    assert modelscale.RANGE_MAX == int(modelscale.SCORE_MAX)


def test_the_floor_is_deliberately_below_the_questionnaires_own():
    """0, not 8, and the difference is intentional rather than an oversight.

    A client cannot score below 8 -- eight questions, one point minimum. A
    MODEL can legitimately sit below it: a cash sleeve or a short-duration bill
    fund is less risky than anything the questionnaire can express about a
    person, and forcing a PM to file it as Conservative would be the
    application overruling them.
    """
    assert modelscale.RANGE_MIN == 0
    assert modelscale.RANGE_MIN < modelscale.SCORE_MIN


# ------------------------------------------------------------------ validation


@pytest.mark.parametrize(
    "low, high",
    [(8, 10), (0, 5), (28, 32), (10, 10), (15, 18), (0, 0), (32, 32), (0, 32)],
)
def test_a_valid_range_is_accepted(low, high):
    parsed = modelscale.parse_risk_range(low, high)
    assert (parsed.low, parsed.high) == (low, high)


@pytest.mark.parametrize(
    "low, high",
    [
        (-1, 5),      # below the floor
        (8, 33),      # above the ceiling
        (33, 33),     # both above
        (15, 8),      # inverted
        ("abc", 10),  # not a number
        (10, "x"),    # not a number, other end
        (None, 4),    # missing
        (8, None),    # missing, other end
        ("", 5),      # blank
        (8.5, 10),    # fractional
        (8, 10.25),   # fractional, other end
        (True, 4),    # a bool is an int in Python and must not slip through
    ],
)
def test_an_invalid_range_is_refused(low, high):
    with pytest.raises(modelscale.RiskRangeError):
        modelscale.parse_risk_range(low, high)


def test_every_refusal_names_the_field_and_the_reason():
    """A form that answers "invalid input" teaches the reader to guess.

    Each message has to say WHICH box is wrong and WHAT is wrong with it, or a
    PM who typed 33 into the maximum goes looking at the minimum.
    """
    cases = {
        (33, 33): ("Minimum", "32"),
        (8, 33): ("Maximum", "32"),
        (-1, 4): ("Minimum", "0"),
        (15, 8): ("minimum", "maximum"),
        (8.5, 10): ("Minimum", "whole number"),
        (None, 4): ("Minimum", "required"),
    }
    for (low, high), (field, reason) in cases.items():
        with pytest.raises(modelscale.RiskRangeError) as caught:
            modelscale.parse_risk_range(low, high)
        message = str(caught.value)
        assert field in message, message
        assert reason in message, message


def test_a_whole_float_is_narrowed_but_a_fractional_one_is_refused():
    """`8.0` is what a number input round-trips through JSON as. `8.5` is not.

    Truncating `8.5` to `8` would be answering a different question from the
    one asked, and silently -- the PM would see a range they did not enter.
    """
    assert modelscale.parse_risk_range(8.0, 10.0).low == 8
    with pytest.raises(modelscale.RiskRangeError):
        modelscale.parse_risk_range(8.5, 10.0)


def test_numeric_strings_are_accepted_because_a_form_sends_strings():
    parsed = modelscale.parse_risk_range(" 8 ", "10")
    assert (parsed.low, parsed.high) == (8, 10)


# ------------------------------------------------------- one presentation, fixed


@pytest.mark.parametrize(
    "low, high, expected",
    [(8, 10, "8–10"), (15, 18, "15–18"), (28, 32, "28–32")],
)
def test_a_span_renders_as_a_span(low, high, expected):
    assert modelscale.parse_risk_range(low, high).label == expected


@pytest.mark.parametrize("value", [0, 10, 19, 32])
def test_a_single_point_range_renders_as_the_point_alone(value):
    """`10 / 32`, never `10-10 / 32`. Chosen once and documented.

    The en dash would otherwise imply a width the PM did not enter, and "ten to
    ten" is a sentence a reader has to parse twice.
    """
    parsed = modelscale.parse_risk_range(value, value)
    assert parsed.is_point
    assert parsed.label == str(value)
    assert "–" not in parsed.label


def test_every_surface_asks_the_same_property_for_the_label():
    """The PM list, the advisor list, the cockpit and the workbook all agree.

    Not by three careful implementations -- by all of them reading
    `RiskRange.label`. A grep is the check that matters: a screen formatting
    `f"{low}-{high}"` itself would pass every value test above and still print
    `10-10` on one page and `10` on another.
    """
    from ramos.api import advisor as advisor_ui
    from ramos.api import models as models_ui

    for fn in (models_ui._score_line, advisor_ui._score):
        source = inspect.getsource(fn)
        assert ".label" in source, fn.__qualname__


# --------------------------------------------------------------- the assignment


def test_a_stored_range_becomes_an_available_assignment():
    a = modelrisk.assignment_for_range(8, 10)
    assert a.available
    assert a.status is ScoreStatus.AVAILABLE
    assert a.label == "8–10"
    assert a.assignment_source == modelrisk.ASSIGNMENT_SOURCE_PM


def test_an_unclassified_model_is_an_explicit_absence_not_a_number():
    """NULL is the ordinary state of a model nobody has classified.

    It must not read as zero, as Model 1, or as a failure -- all three would be
    a claim about the model that nobody made.
    """
    a = modelrisk.assignment_for_range(None, None)
    assert not a.available
    assert a.risk_range is None
    assert a.status is ScoreStatus.RISK_UNAVAILABLE
    assert a.assignment_source is None
    assert a.note and "portfolio manager" in a.note


def test_a_half_set_pair_reports_an_absence_rather_than_inventing_an_end():
    """`pf_risk_range` makes this unrepresentable; this is the backstop.

    If a row ever arrives with one bound, the answer is "unclassified" and not
    a range with a guessed other end.
    """
    for pair in ((8, None), (None, 10)):
        assert modelrisk.assignment_for_range(*pair).risk_range is None


def test_the_payload_carries_the_two_bounds_and_no_single_score():
    """`risk_score` is GONE from the wire, and its absence is the contract.

    A range of 8 to 10 has no scalar that is not an invention. A consumer still
    reading `risk_score` must get a `KeyError` rather than a plausible wrong
    number -- silently returning the minimum or a midpoint would let it go on
    displaying a figure nobody assigned.
    """
    payload = modelrisk.assignment_for_range(8, 10).as_dict()
    assert payload["risk_score_min"] == 8
    assert payload["risk_score_max"] == 10
    assert payload["risk_score_label"] == "8–10"
    assert payload["scale"] == "0-32"
    assert payload["scale_min"] == 0
    assert payload["scale_max"] == 32
    assert "risk_score" not in payload
    # A PM range need not sit inside one questionnaire band -- 15 to 18 spans
    # Model 2 and Model 3 -- so naming one would infer a strategic model from a
    # range entered for its own sake.
    assert "band" not in payload


def test_an_unclassified_payload_carries_nulls_rather_than_omitting_the_keys():
    """The shape is the same either way, so a consumer branches on the value.

    A key that disappears when there is no range makes every reader write a
    `.get`, and the one who forgets gets a `KeyError` for an ordinary state.
    """
    payload = modelrisk.assignment_for_range(None, None).as_dict()
    for key in ("risk_score_min", "risk_score_max", "risk_score_label"):
        assert key in payload and payload[key] is None


# ---------------------------------------- the name mapping is gone, provably


def test_the_name_resolver_is_gone_from_the_axis_module():
    for name in ("model_for_name", "normalise_model_name", "MODEL_ASSIGNMENT_SOURCE"):
        assert not hasattr(modelscale, name), name
    assert not hasattr(modelrisk, "score_for_model_name")


def test_a_model_band_no_longer_carries_a_displayable_score():
    """`canonical_score` was the midpoint. Nothing derives a score from a band.

    `low`/`high` stay, because they are the questionnaire's own authoritative
    ranges and `model_for_questionnaire` still classifies against them. What
    went is the step that turned a BAND into a portfolio's SCORE.
    """
    for model in modelscale.MODELS:
        assert not hasattr(model, "canonical_score")
        assert (model.low, model.high) == (model.low, model.high)


#: Every module that could plausibly reach a displayed figure. A name read in
#: any of them is the defect this release removes.
_NO_NAME_LOOKUP = (
    "alignment/modelscale.py",
    "alignment/modelrisk.py",
    "pipeline/modelrisk.py",
)


@pytest.mark.parametrize("relative", _NO_NAME_LOOKUP)
def test_no_executable_line_reaches_a_score_through_a_portfolio_name(relative):
    """Asserted over the SOURCE WITH COMMENTS AND DOCSTRINGS STRIPPED.

    The modules carry long tombstone comments explaining what was deleted and
    why, and those comments name `model_for_name` and quote "Model 1". A plain
    `in` check on the file text would fail on the explanation of the fix. `ast`
    removes docstrings and the tokenizer removes comments, so what is left is
    only what runs.
    """
    tree = ast.parse((SRC / relative).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                node.body = node.body[1:] or [ast.Pass()]
    executable = ast.unparse(tree)

    for forbidden in (
        "model_for_name",
        "normalise_model_name",
        "canonical_score",
        "MODEL_ASSIGNMENT_SOURCE",
        "score_for_model_name",
    ):
        assert forbidden not in executable, f"{relative} still runs {forbidden}"

    # NOT a check that the strings "Model 1".."Model 5" are absent, and the
    # first draft of this test made that mistake. `modelscale.MODELS` carries
    # them legitimately as the LABELS of the questionnaire's own five bands,
    # which `model_for_questionnaire` and `model_for_score` still classify
    # against for the measured score. Asserting their absence would have
    # demanded the deletion of the questionnaire, which is not what RC15 did.
    #
    # What must be absent is the step that used a PORTFOLIO'S name as a KEY.
    # Every one of those identifiers is checked above, and the structural
    # guarantee below is that no function in these modules accepts a name at
    # all -- so there is nothing for such a lookup to be written against.
    tree_again = ast.parse((SRC / relative).read_text(encoding="utf-8"))
    for node in ast.walk(tree_again):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            taken = {a.arg for a in node.args.args} | {a.arg for a in node.args.kwonlyargs}
            assert "name" not in taken, f"{relative}:{node.name} takes a name"


def test_the_displayed_figure_consults_only_the_stored_pair():
    """Its signature is the guarantee: two bounds in, nothing else.

    A test comparing two identical inputs would pass on an implementation that
    read the name from somewhere else, so this asserts the surface rather than
    the behaviour.
    """
    parameters = list(inspect.signature(modelrisk.assignment_for_range).parameters)
    assert parameters == ["low", "high"]


def test_the_batch_pipeline_reads_a_range_and_never_a_number():
    """The client workbook cannot carry a figure the screens do not show.

    `_model_risk_label` returning a float again -- a minimum, or a midpoint --
    is the specific regression this guards: it would put a number in a
    client's spreadsheet that nobody assigned and no screen displays.
    """
    from ramos.pipeline import batch

    assert not hasattr(batch, "_model_risk_band")
    source = inspect.getsource(batch._model_risk_label)
    assert "risk_score_label" in source
    assert "float(" not in source


# --------------------------------------------- the half that is NOT superseded


def test_the_measured_score_still_exists_and_still_cannot_see_the_model():
    """Carried over from `test_model_band_score.py` unchanged.

    `modelrisk.score()` is retained as the internal diagnostic and keeps its
    independence from the assignment -- which is the only thing in the
    application that can still answer "is this book running at its model's
    risk?". Deleting it would remove the ability to ask, and RC15 does not.
    """
    parameters = set(inspect.signature(modelrisk.score).parameters)
    assert parameters == {"risk", "analytics"}
    for forbidden in ("model", "model_number", "name", "band", "target"):
        assert forbidden not in parameters


def test_the_measured_score_and_the_assigned_range_are_different_types():
    """They must never be mistaken for one another in a call site.

    `ModelScore` carries a volatility, a downside, a history state and an
    observation count. `ModelAssignment` has nowhere to put any of them,
    because none of them contributed to it.
    """
    assigned = modelrisk.assignment_for_range(8, 10)
    assert not isinstance(assigned, modelrisk.ModelScore)
    for absent in ("volatility", "downside", "history", "observations", "coverage"):
        assert not hasattr(assigned, absent), absent


# ------------------------------------------------------------------ rendering


def test_the_models_list_renders_the_range_with_its_denominator():
    from ramos.api import models as models_ui

    html = models_ui._score_line(modelrisk.assignment_for_range(8, 10))
    assert "8–10" in html
    assert "/ 32" in html
    assert "of 99" not in html


def test_the_advisor_list_renders_the_same_string_as_the_pm_list():
    """One figure, two audiences, and they must not drift apart.

    An advisor reading 8-10 while a PM reads 9 on the same model is the failure
    a shared `RiskRange.label` exists to make impossible.
    """
    from ramos.api import advisor as advisor_ui
    from ramos.api import models as models_ui

    assignment = modelrisk.assignment_for_range(15, 18)
    pm = models_ui._score_line(assignment)
    advisor = advisor_ui._score(assignment)
    assert "15–18" in pm and "15–18" in advisor
    assert "/ 32" in pm and "/ 32" in advisor


@pytest.mark.parametrize("renderer", ["models", "advisor"])
def test_an_unclassified_model_says_which_absence_it_is(renderer):
    """`Not classified` and never a dash, a zero or `Score failed`.

    A PM who has simply not got to a model must not be sent looking for a
    fault, and a blank cell in a score column reads as "nothing here" rather
    than as "nobody has decided yet".
    """
    from ramos.api import advisor as advisor_ui
    from ramos.api import models as models_ui

    render = models_ui._score_line if renderer == "models" else advisor_ui._score
    html = render(modelrisk.assignment_for_range(None, None))
    assert "Not classified" in html
    assert "Score failed" not in html
    assert ">0<" not in html


def test_a_point_range_renders_without_a_dash_on_every_surface():
    from ramos.api import advisor as advisor_ui
    from ramos.api import models as models_ui

    assignment = modelrisk.assignment_for_range(10, 10)
    for html in (models_ui._score_line(assignment), advisor_ui._score(assignment)):
        assert ">10<" in html
        assert "10–10" not in html


@pytest.mark.parametrize(
    "text", ["inf", "-inf", "Infinity", "nan", "NaN", "1e999", "-1e999", "1e308"]
)
def test_a_non_finite_entry_is_refused_rather_than_raising(text):
    """FOUND IN REVIEW, and it was a 500 on the builder form.

    `float("inf")`, `float("nan")` and `float("1e999")` all parse happily --
    and `int()` on any of them raises `OverflowError` or `ValueError` rather
    than returning something comparable. So the range check never ran and a
    portfolio manager who typed `nan` into the Minimum box got an error page
    instead of a refusal. `math.isfinite` now guards the conversion.

    `1e308` is in the list because it is finite and enormous: it must be
    refused by the RANGE check, not by the finiteness one, and both paths have
    to end in a `RiskRangeError`.
    """
    with pytest.raises(modelscale.RiskRangeError):
        modelscale.parse_risk_range(text, "32")
    with pytest.raises(modelscale.RiskRangeError):
        modelscale.parse_risk_range("0", text)


def test_the_form_layer_turns_every_hostile_entry_into_a_message():
    """No input to these two boxes may reach a traceback.

    The handler renders the returned string beside the field; an exception
    escaping here would replace the builder with an error page and lose the
    holdings edit submitted with it.
    """
    from ramos.api import views

    for text in ("inf", "nan", "1e999", "abc", "8.5", "-1", "33", "<script>"):
        low, high, error = views._risk_bounds(text, "32")
        assert error, text
        assert low is None and high is None


# -------------------------------------------------- the migration's own shape


def test_the_backfill_is_scoped_per_tenant_rather_than_run_once():
    """FOUND IN REVIEW, and it had already passed a dev verification.

    `portfolio` carries FORCE row-level security keyed on `ramos_tenant()`, and
    FORCE binds the table's owner too. `jobs.migrate` applies every file on ONE
    connection, and migration 004 sets `ramos.tenant_id` to the bootstrap
    workspace at SESSION level so its own population statements can see their
    rows. That scope is still in force when 018 runs.

    So a single `UPDATE portfolio SET ...` here does not no-op -- which is what
    made it dangerous. It succeeds for the bootstrap workspace and silently
    skips every other one, and on a single-workspace database it looks
    completely correct. Measured before the fix: a model named "Model 3" in a
    second workspace kept a NULL range while the migration reported success.

    Asserted on the file's text because there is no way to assert it on a
    running database from here without applying migrations mid-suite.
    """
    sql = (
        SRC / "db" / "migrations" / "018_model_risk_range.sql"
    ).read_text(encoding="utf-8")
    body = sql[sql.index("DO $backfill$"):]
    assert "FOR t IN SELECT id FROM tenant" in body, (
        "the backfill no longer loops over workspaces"
    )
    assert "set_config('ramos.tenant_id', t.id::text, true)" in body, (
        "the loop no longer scopes each iteration to its tenant"
    )
    # TRANSACTION-local, so the loop cannot leave the session pinned to the
    # last workspace it touched for any migration that follows.
    assert "t.id::text, false)" not in body


def test_the_backfill_cannot_overwrite_a_decision_somebody_has_since_made():
    """Re-running the migration is running it once.

    The `IS NULL` guard is what makes that true: a portfolio manager who
    widened "Model 1" from 10 to 8-12 must not find it reset to 10 by the next
    deployment.
    """
    sql = (
        SRC / "db" / "migrations" / "018_model_risk_range.sql"
    ).read_text(encoding="utf-8")
    body = sql[sql.index("DO $backfill$"):]
    assert "portfolio.risk_score_min IS NULL" in body
    assert "portfolio.risk_score_max IS NULL" in body


def test_the_backfill_records_that_it_ran_rather_than_inferring_it():
    """CRITICAL, FOUND IN REVIEW. `IS NULL` is not a "never applied" marker.

    `jobs.migrate` keeps no ledger and re-executes every file on every
    deployment -- that is its documented design, and every other migration here
    is written to make it harmless. The `IS NULL` guard looks like it does the
    same, and against "nobody has ever classified this" it does.

    But RC15 ships CLEARING a classification as a supported act: a portfolio
    manager blanks both boxes, `set_risk_range` writes `NULL, NULL`, and the
    row is now in exactly the state that guard reads as "never backfilled". So
    the sequence was: RC15 ships and "Model 1" becomes 10-10; a PM deliberately
    un-classifies it; the next release deploys; `018` re-runs, the NAME still
    matches, and the range is restored FROM THE MODEL'S NAME. The one defect
    this whole release exists to delete, reintroduced on every deployment,
    against the portfolio most likely to be named "Model 1" for real.

    Measured before the fix: cleared, re-ran `jobs.migrate`, and the row came
    back as 10-10. After: it stays cleared.
    """
    sql = (
        SRC / "db" / "migrations" / "018_model_risk_range.sql"
    ).read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS model_risk_backfill" in sql
    body = sql[sql.index("DO $backfill$"):]
    assert "IF EXISTS (SELECT 1 FROM model_risk_backfill)" in body, (
        "the backfill no longer checks whether it has already run"
    )
    assert "INSERT INTO model_risk_backfill" in body, (
        "the backfill no longer records that it ran"
    )
    # The boundary is recorded INSIDE the loop's own transaction, so a partial
    # failure cannot leave it crossed with the work undone.
    assert body.index("INSERT INTO model_risk_backfill") < body.index("RAISE NOTICE 'migration 018: backfilled")


def test_the_backfill_marker_is_global_rather_than_per_tenant():
    """A workspace created after RC15 has nothing to preserve.

    Per-tenant marking would mean a tenant onboarded next year, with a model
    somebody names "Model 1", gets 10 / 32 out of the migration -- which is
    the fabrication this release removes, arriving through the back door.
    """
    sql = (
        SRC / "db" / "migrations" / "018_model_risk_range.sql"
    ).read_text(encoding="utf-8")
    create = sql[sql.index("CREATE TABLE IF NOT EXISTS model_risk_backfill"):]
    create = create[: create.index(");")]
    assert "tenant_id" not in create, "the marker became per-workspace"
    assert "CHECK (once)" in create, "the marker is no longer a singleton"

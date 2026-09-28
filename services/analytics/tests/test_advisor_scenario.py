"""The advisor's two scenario inputs, and the one arithmetic behind them.

No database.

Investment Amount and Advisor Fee are calculator inputs an advisor drives in
front of a client. They change what a rendering of the sheet says and nothing
else: no allocation moves, no version is written, nothing is persisted, and a
reload returns both to their authoritative defaults.

**The risk this file exists for is TWO IMPLEMENTATIONS OF ONE FORMULA.** The
server computes the sheet in `ramos/advisor/modelsheet.py`; the browser
repaints it in `static/js/advisor.js` so the figures move as the advisor
types. A divergence between them would show one number on screen and a
different one in the workbook the same advisor downloads a moment later. The
equivalence block at the foot of this file runs both over the same inputs.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.advisor import modelsheet  # noqa: E402
from ramos.api import advisor as advisor_ui  # noqa: E402
from ramos.pipeline import advisor as advisor_pipeline  # noqa: E402

MODEL = "11111111-2222-3333-4444-555555555555"

JS = (
    Path(modelsheet.__file__).resolve().parents[1]
    / "api" / "static" / "js" / "advisor.js"
)


class _Holding:
    def __init__(self, ticker, **kw):
        self.ticker = ticker
        for field in (
            "name", "sector", "industry", "price", "weight", "target_price",
            "prior_year_return", "ytd_return", "beta", "sharpe", "volatility",
            "r_squared", "next_pay_date", "annual_yield", "dividends_per_share",
            "frequency",
        ):
            setattr(self, field, kw.get(field))


class _Workbook:
    def __init__(self, holdings, *, nav=1_000_000.0):
        self.model_name = "MODEL 3"
        self.nav = nav
        self.nav_source = "measured"
        self.as_of = date(2026, 9, 18)
        self.data_state = "current"
        self.holdings = tuple(holdings)
        self.prior_year = 2025
        self.version_no = 4
        self.warnings = ()


def _holding(ticker="STX", **over):
    base = dict(
        name="SEAGATE", sector="Information Technology", industry="Hardware",
        price=100.0, weight=0.25, target_price=120.0, prior_year_return=0.184,
        ytd_return=0.072, beta=1.14, sharpe=0.91, volatility=0.184,
        r_squared=0.62, next_pay_date=date(2026, 11, 14), annual_yield=0.028,
        dividends_per_share=0.72, frequency="Quarterly",
    )
    base.update(over)
    return _Holding(ticker, **base)


def _sheet(holdings, *, nav=1_000_000.0, investment=None, fee=None):
    workbook = _Workbook(holdings, nav=nav)
    plan = modelsheet.Scenario.of(workbook, investment=investment, fee=fee)
    rows = modelsheet.rows_for(workbook, scenario=plan)
    return advisor_pipeline.Sheet(
        model_id=MODEL,
        model_name=workbook.model_name,
        rows=rows,
        summary=modelsheet.summary_for(workbook, rows, plan),
        prior_year=workbook.prior_year,
        provenance=advisor_pipeline.Provenance(),
        scenario=plan,
    )


# ===================================================== resolving the two inputs


def test_the_defaults_are_the_book_s_nav_and_the_template_s_fee():
    plan = modelsheet.Scenario.of(_Workbook([]))
    assert plan.investment == pytest.approx(1_000_000.0)
    assert plan.fee == pytest.approx(modelsheet.TEMPLATE_ADVISOR_FEE)
    assert not plan.investment_is_scenario
    assert not plan.fee_is_scenario


def test_a_typed_amount_wins_and_is_marked_as_the_advisor_s_own():
    plan = modelsheet.Scenario.of(_Workbook([]), investment=250_000.0)
    assert plan.investment == pytest.approx(250_000.0)
    assert plan.investment_is_scenario
    # And the fee it did not touch stays the default, unmarked.
    assert plan.fee == pytest.approx(modelsheet.TEMPLATE_ADVISOR_FEE)
    assert not plan.fee_is_scenario


def test_typing_only_a_fee_keeps_the_book_s_own_amount():
    """The regression the resolution order exists for. Defaulting the amount
    before the book's NAV is known would give a reader who typed only a fee a
    sheet with no dollar figures on it at all."""
    plan = modelsheet.Scenario.of(_Workbook([]), fee=0.0125)
    assert plan.investment == pytest.approx(1_000_000.0)
    assert plan.fee == pytest.approx(0.0125)
    assert plan.fee_is_scenario
    assert not plan.investment_is_scenario


@pytest.mark.parametrize(
    "bad",
    [None, "", "x", float("nan"), float("inf"), float("-inf"), -5.0, 0.0],
)
def test_an_unusable_amount_falls_back_rather_than_raising(bad):
    """These arrive from a hand-editable query string. A page that 500s on a
    stray character is a worse answer than one that ignores it."""
    plan = modelsheet.Scenario.of(_Workbook([]), investment=bad)
    assert plan.investment == pytest.approx(1_000_000.0)
    assert not plan.investment_is_scenario


@pytest.mark.parametrize(
    "bad",
    [None, "", "x", -0.01, 1.0, 1.5, 149.0, float("inf"), float("nan")],
)
def test_an_unusable_fee_falls_back_to_the_default(bad):
    """A fee at or above 100% is a unit error -- somebody typing 149 meaning
    1.49 -- and rendering a net distribution of minus a million would be a
    confident wrong answer."""
    plan = modelsheet.Scenario.of(_Workbook([]), fee=bad)
    assert plan.fee == pytest.approx(modelsheet.TEMPLATE_ADVISOR_FEE)
    assert not plan.fee_is_scenario


def test_a_zero_fee_is_a_real_answer_and_is_kept():
    plan = modelsheet.Scenario.of(_Workbook([]), fee=0.0)
    assert plan.fee == 0.0
    assert plan.fee_is_scenario


# =================================================== what the amount changes


def test_the_amount_changes_market_value_shares_and_income():
    small = _sheet([_holding()], investment=100_000.0).rows[0]
    large = _sheet([_holding()], investment=1_000_000.0).rows[0]

    assert small.market_value == pytest.approx(25_000.0)
    assert large.market_value == pytest.approx(250_000.0)
    assert small.total_shares == pytest.approx(250.0)
    assert large.total_shares == pytest.approx(2_500.0)
    assert small.projected_annual_income == pytest.approx(700.0)
    assert large.projected_annual_income == pytest.approx(7_000.0)


def test_the_amount_changes_the_income_totals():
    small = _sheet([_holding()], investment=100_000.0).summary
    large = _sheet([_holding()], investment=1_000_000.0).summary
    assert small.estimated_annual_income == pytest.approx(700.0)
    assert large.estimated_annual_income == pytest.approx(7_000.0)
    assert small.estimated_monthly_income == pytest.approx(700.0 / 12)
    assert large.estimated_monthly_income == pytest.approx(7_000.0 / 12)


def test_the_amount_never_changes_an_allocation():
    """**THE LINE THIS WHOLE FEATURE SITS BEHIND.** A scenario changes what
    the book would be worth, never how it is divided."""
    for amount in (50_000.0, 250_000.0, 9_000_000.0):
        rows = _sheet([_holding(), _holding("BE", weight=0.75)],
                      investment=amount).rows
        assert [r.allocation for r in rows] == [0.25, 0.75]


def test_the_amount_never_changes_a_bloomberg_figure():
    """Price, target, returns and the four risk figures are facts about the
    security. No amount an advisor types can move one."""
    base = _sheet([_holding()]).rows[0]
    moved = _sheet([_holding()], investment=7_777_777.0).rows[0]
    for field in ("price", "target_price", "prior_year_return", "ytd_return",
                  "beta", "standard_deviation", "r_squared", "sharpe",
                  "annual_yield", "dividend_per_share", "upside"):
        assert getattr(base, field) == getattr(moved, field), field


def test_the_average_dividend_yield_is_scale_free():
    """It is income over the amount, and income is proportional to it -- so a
    correct implementation returns the same yield at every scale. A wrong one
    that mixed the book's NAV into the numerator would not."""
    a = _sheet([_holding()], investment=100_000.0).summary
    b = _sheet([_holding()], investment=5_000_000.0).summary
    assert a.average_dividend_yield == pytest.approx(b.average_dividend_yield)
    # 0.007, not the holding's own 0.028: this book puts a quarter of the
    # amount into a security yielding 2.8%, and the figure is the yield on
    # the WHOLE amount. Asserting 0.028 here would be asserting that the
    # uninvested three quarters also earn it.
    assert a.average_dividend_yield == pytest.approx(0.25 * 0.028)

    # Fully allocated, the two do coincide -- which is what makes the figure
    # readable as "the book's yield" when a book is fully invested.
    whole = _sheet([_holding(weight=1.0)], investment=100_000.0).summary
    assert whole.average_dividend_yield == pytest.approx(0.028)


# ======================================================= the fee, and its chain


def test_the_fee_chain_matches_the_workbook():
    """`U5 = (U3/12)*F3` and `U7 = Q5-U5`, over `Q5 = Q3/12`."""
    s = _sheet([_holding()], investment=1_000_000.0, fee=0.0149).summary
    assert s.advisor_fee_rate == pytest.approx(0.0149)
    assert s.advisor_fee_annual == pytest.approx(1_000_000.0 * 0.0149)
    assert s.advisor_fee_monthly == pytest.approx((0.0149 / 12) * 1_000_000.0)
    assert s.net_distribution_monthly == pytest.approx(
        s.estimated_monthly_income - s.advisor_fee_monthly
    )


def test_the_monthly_fee_divides_before_it_multiplies():
    """The workbook says `(U3/12)*F3`. The other order differs only in the
    last bits of a float -- which is the kind of difference that becomes a
    penny nobody can account for when one surface rounds up and the other
    down."""
    import inspect

    source = inspect.getsource(modelsheet.fee_monthly)
    assert "(rate / 12.0) * amount" in source


def test_the_monthly_fee_agrees_with_the_template_s_own_cached_value():
    """Against the shipped workbook, not against this module's own idea of
    it: `U5`'s cached result was computed by Excel from `U3` and `F3`."""
    from ramos.pipeline import export as export_pipeline

    cells = export_pipeline.template_cells()
    u3 = float(cells["U3"]["v"])
    f3 = float(cells["F3"]["v"])
    assert modelsheet.fee_monthly(f3, u3) == pytest.approx(float(cells["U5"]["v"]))


def test_a_larger_fee_lowers_the_net_distribution():
    cheap = _sheet([_holding()], fee=0.0100).summary
    dear = _sheet([_holding()], fee=0.0200).summary
    assert dear.net_distribution_monthly < cheap.net_distribution_monthly


def test_the_fee_never_changes_income_or_any_holding():
    """It is subtracted at the end. Nothing upstream of it moves."""
    a = _sheet([_holding()], fee=0.0)
    b = _sheet([_holding()], fee=0.02)
    assert a.summary.estimated_annual_income == pytest.approx(
        b.summary.estimated_annual_income
    )
    assert [r.market_value for r in a.rows] == [r.market_value for r in b.rows]


def test_an_absent_income_makes_the_net_distribution_absent_not_negative():
    """**THE WORST SENTENCE THIS SCREEN COULD PRODUCE.** Telling a client
    their distribution is minus the fee, when the truth is that Ramos could
    not total the income, is a confident wrong answer."""
    s = _sheet([_holding(annual_yield=None)], fee=0.0149).summary
    assert s.estimated_monthly_income is None
    assert s.advisor_fee_monthly is not None
    assert s.net_distribution_monthly is None


def test_a_book_with_no_amount_has_no_fee_figures_either():
    s = _sheet([_holding()], nav=None).summary
    assert s.investment_amount is None
    assert s.advisor_fee_annual is None
    assert s.advisor_fee_monthly is None
    assert s.net_distribution_monthly is None
    # And the RATE is still stated, because a fee line with no rate beside it
    # cannot be checked by the person reading it.
    assert s.advisor_fee_rate == pytest.approx(modelsheet.TEMPLATE_ADVISOR_FEE)


# ============================================================ nothing persists


def test_nothing_in_the_scenario_path_writes_anything():
    """Asserted on the executable source of all three modules: no INSERT, no
    UPDATE, no DELETE, no commit, and no call into a store that writes."""
    import ast

    import ramos.advisor.modelsheet as sheet_module
    import ramos.api.advisor as api_module
    import ramos.pipeline.advisor as pipeline_module

    for module in (sheet_module, pipeline_module, api_module):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)):
                continue
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                node.body = body[1:] or [ast.Pass()]
        code = ast.unparse(tree)
        for forbidden in ("INSERT", "UPDATE ", "DELETE", ".commit(",
                          "save_version", "create_portfolio", "set_status"):
            assert forbidden not in code, f"{module.__name__} reaches {forbidden!r}"


def test_the_scenario_reaches_the_page_as_query_parameters_only():
    """A GET, so the sheet works with scripting off and a particular
    illustration is a link somebody can send. A POST would imply a write."""
    import inspect

    from ramos.api import models as models_api

    signature = inspect.signature(models_api.model_overview).parameters
    assert "investment" in signature
    assert "fee" in signature

    band = advisor_ui._summary(_sheet([_holding()]))
    assert 'method="get"' in band
    assert 'method="post"' not in band


# ================================================ client / server equivalence


def _node() -> str | None:
    return shutil.which("node")


_CASES = [
    # nav,        fee,     weight, price,  yield
    (1_000_000.0, 0.0149, 0.25, 100.0, 0.028),
    (250_000.0, 0.0100, 0.6, 37.5, 0.0412),
    (1.0, 0.0, 1.0, 0.01, 0.0),
    (7_777_777.77, 0.0225, 0.0333, 1234.56, 0.1234),
    (100_000.0, 0.005, -0.2, 88.25, 0.031),
]


@pytest.mark.skipif(_node() is None, reason="node is not installed")
@pytest.mark.parametrize("nav,fee,weight,price,rate", _CASES)
def test_the_browser_computes_what_the_server_computes(nav, fee, weight, price, rate):
    """**ONE ARITHMETIC, QUOTED TWICE, AND THIS IS THE PROOF.**

    `static/js/advisor.js` repaints the dependent cells as the advisor types,
    so the figures move without a round trip. If it and `modelsheet.py` ever
    disagreed, the screen would say one thing and the workbook the same
    advisor downloads a moment later would say another. The functions are
    extracted from the shipped file and run under node over the same inputs.
    """
    source = JS.read_text(encoding="utf-8")
    # The five functions under test, lifted from the file that actually ships.
    wanted = ("finite", "marketValue", "totalShares", "projectedIncome",
              "feeMonthly", "feeAnnual", "netDistribution")
    extracted = []
    for name in wanted:
        match = re.search(
            rf"\n  function {name}\(.*?\n  }}\n", source, re.S
        )
        assert match, f"{name} is not in advisor.js in the expected shape"
        extracted.append(match.group(0))

    program = "\n".join(extracted) + f"""
var nav = {nav!r}, fee = {fee!r}, weight = {weight!r};
var price = {price!r}, rate = {rate!r};
var mv = marketValue(nav, weight);
var income = projectedIncome(mv, rate);
var monthly = income === null ? null : income / 12;
var charge = feeMonthly(nav, fee);
console.log(JSON.stringify({{
  market_value: mv,
  total_shares: totalShares(mv, price),
  projected_income: income,
  fee_annual: feeAnnual(nav, fee),
  fee_monthly: charge,
  net: netDistribution(monthly, charge)
}}));
"""
    out = subprocess.run(
        [_node(), "-e", program], capture_output=True, text=True, check=True
    )
    js = json.loads(out.stdout)

    mv = modelsheet.market_value(nav, weight)
    income = modelsheet.projected_annual_income(mv, rate)
    monthly = None if income is None else income / 12
    charge = modelsheet.fee_monthly(nav, fee)
    py = {
        "market_value": mv,
        "total_shares": modelsheet.total_shares(mv, price),
        "projected_income": income,
        "fee_annual": modelsheet.fee_annual(nav, fee),
        "fee_monthly": charge,
        "net": modelsheet.net_distribution_monthly(monthly, charge),
    }

    for key, expected in py.items():
        got = js[key]
        if expected is None:
            assert got is None, f"{key}: js {got!r}, python absent"
        else:
            assert got == pytest.approx(expected, rel=1e-12), key


@pytest.mark.skipif(_node() is None, reason="node is not installed")
def test_the_browser_refuses_the_same_inputs_the_server_refuses():
    """A zero price is an absence on both sides, not an infinity on one."""
    source = JS.read_text(encoding="utf-8")
    block = re.search(r"\n  function finite\(.*?\n  function totalShares\(.*?\n  }\n",
                      source, re.S)
    assert block
    program = block.group(0) + """
console.log(JSON.stringify([totalShares(100, 0), totalShares(null, 5)]));
"""
    out = subprocess.run(
        [_node(), "-e", program], capture_output=True, text=True, check=True
    )
    assert json.loads(out.stdout) == [None, None]
    assert modelsheet.total_shares(100, 0) is None
    assert modelsheet.total_shares(None, 5) is None


def test_the_percent_to_fraction_conversion_has_one_definition_each_side():
    """A fee is typed as `1.49` and computed as `0.0149`. Two places convert;
    a third would be one too many."""
    assert advisor_ui._fee_fraction("1.49") == pytest.approx(0.0149)
    assert advisor_ui._fee_fraction("") is None
    assert advisor_ui._fee_fraction("x") is None

    # A COMMA IS A THOUSANDS SEPARATOR ON BOTH SIDES, and this asserts the
    # real behaviour rather than dodging it. `1,49` is read as `149`, which
    # the fee cap then refuses, so a European decimal comma resolves to the
    # default rather than to 1.49%. Both implementations do this identically,
    # so the two never disagree -- but somebody typing `2,50` gets the
    # default and no error, which is a known limitation and is stated here
    # rather than left for a reader to discover.
    assert advisor_ui._fee_fraction("1,49") == pytest.approx(1.49)
    assert modelsheet.Scenario.of(
        _Workbook([]), fee=advisor_ui._fee_fraction("1,49")
    ).fee == pytest.approx(modelsheet.TEMPLATE_ADVISOR_FEE)

    source = JS.read_text(encoding="utf-8")
    assert "percent / 100" in source, "the browser's conversion moved"


# ================================================ the download does not follow


def test_the_download_says_it_does_not_carry_the_illustration():
    """**A SILENT DISAGREEMENT WOULD BE THE DEFECT.**

    `pipeline.export.export` builds the client workbook from the model's own
    NAV and leaves the template's advisor fee exactly where it is -- Ramos
    does not write `U3` and cannot verify it. So an advisor who has typed an
    illustration and then presses Download Excel gets a file about the MODEL.
    That is the existing architecture's own answer, and `export()`'s docstring
    already says the workbook and the screen are not claimed to agree. What
    was missing was the screen saying it.
    """
    with_scenario = _sheet([_holding()], investment=250_000.0)
    assert "does not carry the amount or the fee" in advisor_ui._controls(
        with_scenario
    )


def test_the_note_is_absent_when_no_illustration_is_in_force():
    """A sentence that is always there is one nobody reads. With both values
    at their authoritative defaults the workbook and the screen agree, and
    there is nothing to disclose."""
    plain = _sheet([_holding()])
    assert "does not carry" not in advisor_ui._controls(plain)


def test_the_export_route_takes_no_scenario_and_was_not_changed():
    """RC14 does not touch the export. Reported rather than attempted: making
    the workbook follow the illustration means writing `U3`, threading an
    amount through a `read`/`build`/`export` chain that `pipeline.batch` also
    calls for every active model at once, and adding a third `nav_source`
    beyond `measured` and `assumed`. That is a change to the shared
    client-workbook pipeline, not a web-sheet improvement."""
    import inspect

    from ramos.pipeline import export as export_pipeline

    parameters = inspect.signature(export_pipeline.export).parameters
    assert "investment" not in parameters
    assert "fee" not in parameters
    # And the exporter still writes no advisor fee.
    from ramos.export import model as cells

    assert not any(c.letter == "U3" for c in cells.COLUMNS)

# ======================================================= the inputs are hostile


HOSTILE = [
    '" onload=alert(1) x="',
    '"><script>alert(1)</script>',
    "1000' --",
    "1e999",
    "NaN",
    "-1",
]


@pytest.mark.parametrize("payload", HOSTILE)
def test_a_hostile_input_never_reaches_the_rendered_attribute(payload):
    """These arrive in a query string anybody can edit, and both are echoed
    back into `value="..."`. Two independent reasons nothing gets through:
    `float()` refuses anything that is not a number, and `_finite` refuses
    the infinities and NaNs that `float()` accepts. What reaches the
    attribute is therefore always a formatted float."""
    plan = modelsheet.Scenario.of(
        _Workbook([]),
        investment=advisor_ui._typed(payload),
        fee=advisor_ui._fee_fraction(payload),
    )
    summary = modelsheet.Summary(
        investment_amount=plan.investment,
        advisor_fee_rate=plan.fee,
        investment_is_scenario=plan.investment_is_scenario,
        fee_is_scenario=plan.fee_is_scenario,
    )
    html = advisor_ui._amount_input(summary) + advisor_ui._fee_input(summary)
    for fragment in ("<script", "onload=", "' --",):
        assert fragment not in html, f"{payload!r} put {fragment!r} in the markup"
    # And the page still shows the book's own figures rather than nothing.
    assert plan.investment == pytest.approx(1_000_000.0)
    assert plan.fee == pytest.approx(modelsheet.TEMPLATE_ADVISOR_FEE)


def test_the_row_attributes_the_script_reads_are_numbers_or_empty():
    """`data-weight`, `data-price` and `data-yield` are parsed by the browser
    and multiplied. A formatted string would parse to the wrong number and an
    unescaped one would be an attribute break-out."""
    rows = modelsheet.rows_for(_Workbook([_holding()]))
    markup = advisor_ui._row_data(rows[0])
    import re as _re

    for name in ("data-weight", "data-price", "data-yield"):
        found = _re.search(rf'{name}="([^"]*)"', markup)
        assert found, name
        raw = found.group(1)
        assert raw == "" or float(raw) == float(raw), f"{name}={raw!r}"
        assert "," not in raw, f"{name} is formatted, not a number"


def test_an_absent_row_input_is_an_empty_attribute_not_a_zero():
    """The script reads an empty attribute as `null` and leaves the cell's
    marked gap alone. A `0` would make it compute a confident nothing."""
    rows = modelsheet.rows_for(_Workbook([_holding(price=None, annual_yield=None)]))
    markup = advisor_ui._row_data(rows[0])
    assert 'data-price=""' in markup
    assert 'data-yield=""' in markup


# ====================== the browser resolves the way the server resolves
#
# **THE SIX FORMULAS ARE ONLY HALF THE CONTRACT.** `Scenario.of` also decides
# what a typed value MEANS: an amount must be positive or the book's own NAV
# is used, a fee must be under the cap or the template's rate is. A live
# calculator that mirrors the arithmetic and not the rules shows one answer
# while the page it submits to shows another -- and the input that triggers
# it, `149` meaning `1.49`, is the exact human error the cap exists for.


RESOLUTION_CASES = [
    # typed amount, typed fee percent, what it means
    ("250000", "1.49", "both accepted"),
    ("149", "149", "the unit error the cap exists for"),
    ("250000", "-2", "a negative fee would RAISE the distribution"),
    ("0", "1.49", "a zero amount is not an illustration"),
    ("-5000", "1.49", "a negative amount"),
    ("", "1.49", "mid-edit: the amount field is blank"),
    ("250000", "", "mid-edit: the fee field is blank"),
    ("abc", "xyz", "neither parses"),
    ("1e999", "1e999", "both overflow to infinity"),
    ("250000", "0", "a zero fee is a real answer and is kept"),
    ("250000", "100", "a fee of exactly the cap is refused"),
]

#: The resolution half of the calculator, lifted from the shipped file.
_RESOLVERS = ("attrNumber", "typed", "finite", "resolveAmount", "resolveFee")


def _lift(*names: str) -> str:
    """The named functions, out of the JavaScript that actually ships."""
    source = JS.read_text(encoding="utf-8")
    out = []
    for name in names:
        pattern = "\n  function " + name + r"\(.*?\n  \}\n"
        match = re.search(pattern, source, re.S)
        assert match, f"{name} is not in advisor.js in the expected shape"
        out.append(match.group(0))
    return "\n".join(out)


def _constants() -> str:
    return (
        f"var DEFAULT_AMOUNT = {1_000_000.0!r};\n"
        f"var DEFAULT_FEE = {float(modelsheet.TEMPLATE_ADVISOR_FEE)!r};\n"
        f"var MAX_FEE = {float(modelsheet.MAX_ADVISOR_FEE)!r};\n"
    )


@pytest.mark.skipif(_node() is None, reason="node is not installed")
@pytest.mark.parametrize("amount,fee,why", RESOLUTION_CASES)
def test_the_browser_resolves_an_input_the_way_the_server_does(amount, fee, why):
    """Runs the shipped `resolveAmount`/`resolveFee` against `Scenario.of`.

    This is the test the equivalence block did not have: it exercises the
    RULES rather than the formulas, over the inputs a person actually
    mistypes. A failure here means the figures on screen and the figures on
    the page one click later disagree.
    """
    program = (
        _lift(*_RESOLVERS)
        + _constants()
        + f"var amountEl = {{ value: {amount!r} }};\n"
        + f"var feeEl = {{ value: {fee!r} }};\n"
        + "console.log(JSON.stringify("
        "{ amount: resolveAmount(amountEl), fee: resolveFee(feeEl) }));\n"
    )
    out = subprocess.run(
        [_node(), "-e", program], capture_output=True, text=True, check=True
    )
    js = json.loads(out.stdout)

    plan = modelsheet.Scenario.of(
        _Workbook([], nav=1_000_000.0),
        investment=advisor_ui._typed(amount),
        fee=advisor_ui._fee_fraction(fee),
    )
    assert js["amount"] == pytest.approx(plan.investment), f"{why}: amount"
    assert js["fee"] == pytest.approx(plan.fee), f"{why}: fee"


@pytest.mark.skipif(_node() is None, reason="node is not installed")
def test_the_unit_error_does_not_reach_the_client_facing_figures():
    """`149` meaning `1.49`, followed all the way to Net Distribution.

    Without the cap in the browser this painted a fee of a hundred and
    forty-nine per cent of the investment and a deeply negative monthly
    distribution, live, while the page it submits to showed the correct
    figures. The whole point of the cap is that this input is the likeliest
    one to be typed.
    """
    program = (
        _lift("attrNumber", "typed", "finite", "resolveFee", "feeMonthly",
              "netDistribution")
        + _constants()
        + 'var fee = resolveFee({ value: "149" });\n'
        + "var charge = feeMonthly(1000000, fee);\n"
        + "console.log(JSON.stringify({ fee: fee, charge: charge, "
        "net: netDistribution(15091.29, charge) }));\n"
    )
    out = subprocess.run(
        [_node(), "-e", program], capture_output=True, text=True, check=True
    )
    js = json.loads(out.stdout)

    assert js["fee"] == pytest.approx(modelsheet.TEMPLATE_ADVISOR_FEE)
    assert js["charge"] == pytest.approx(
        modelsheet.fee_monthly(1_000_000.0, modelsheet.TEMPLATE_ADVISOR_FEE)
    )
    assert js["net"] > 0, "the distribution went negative on a rejected fee"


def test_the_form_publishes_the_fallbacks_the_browser_needs():
    """The browser cannot resolve without them, and hard-coding them in the
    JavaScript would be a third statement of two numbers the server owns."""
    band = advisor_ui._summary(_sheet([_holding()], investment=250_000.0))
    assert 'data-default-amount="1000000.0"' in band
    assert f'data-default-fee="{float(modelsheet.TEMPLATE_ADVISOR_FEE)!r}"' in band
    assert f'data-max-fee="{float(modelsheet.MAX_ADVISOR_FEE)!r}"' in band

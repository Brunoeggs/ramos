"""Every active model, priced together, in one workbook.

An advisor sitting with a client who asks "what if I want more dividends?" needs
to compare models, not to open one file per model and reconcile them by hand. So
this builds one `.xlsx`: a comparison summary, then one sheet per model — each of
them `template.xlsx`'s own worksheet — then the export's provenance.

The rule that matters here
--------------------------

**One refresh, one snapshot, every model.** The union of every active model's
securities is deduplicated and fetched **once**, and then nothing calls a vendor
again. Every model is evaluated against what that single fetch left behind.

The alternative — refreshing and building model by model — is the failure this
module exists to prevent, and it is invisible in the finished file. Four models
built in sequence over two minutes are priced at four different moments; the
comparison sheet then puts those four side by side under one heading, and no
reader can tell. A workbook whose entire purpose is comparison must not compare
figures measured at different times.

It is also what makes the export affordable. One refresh of K securities is
`6K + 2F` outbound requests, and a firm's active models mostly hold the same
names: four models of eight holdings each with heavy overlap union to eleven
securities, so the batch costs 66 requests where four separate refreshes would
cost 192. Deduplication here is not an optimisation, it is the difference between
a feature and a rate limit.

Four more things worth knowing before editing.

**Every model's version is pinned before the refresh starts.** The pin is taken
for all of them up front and held through the whole batch, so a version somebody
saves while the vendor is answering cannot land in the middle of the workbook.
`export.read` takes that pin and passes it to every engine.

**A model that cannot be exported is named, not dropped.** Nineteen holdings is
the template's capacity and a twentieth is a refusal; a book that cannot be
valued is a refusal too. Either way the batch keeps going and the workbook says
which model is missing and why — on the comparison sheet, as a row, and on the
details tab. A silently absent model in a file called "all active models" is the
worst outcome available.

**The comparison sheet recomputes nothing.** Every figure on it is quoted from
the same `export.Reading` that built that model's own sheet. Where the model
sheet also carries the figure, the comparison cell is not computed again — it is
*read from that sheet's own resolved cell*. Beta is `L3`, annual yield is `Q7`,
projected income is `Q3`, so the comparison's figure and the model sheet's figure
are one number written into two cells rather than two implementations that
currently agree.

That equality includes the absences, and it is the part that was wrong first.
`#N/A` propagates through `SUMPRODUCT`, so one holding with no beta makes the
model sheet's `L3` an `#N/A` rather than a smaller number — and the comparison
cell now inherits that absence from the same place instead of restating the rule.
The earlier version had its own weighted sum, `_weighted`, which agreed by
careful construction; careful construction is what a review has to re-verify
every time either side moves.

**The workbook is bounded, and says when it hit the bound.** `MAX_MODELS` and
the union cap in `pipeline.refresh` are both real: this is a single synchronous
process with no worker queue, and an unbounded batch is a request that never
returns. Hitting either is reported, never truncated silently.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any

from ramos.db import portfolios as portfolio_store
from ramos.db import refresh as refresh_store
from ramos.deliverables import format as fmt
from ramos.export import formulas
from ramos.export import model as cells
from ramos.export import ooxml
from ramos.export import sheets as authored
from ramos.pipeline import export as export_pipeline
from ramos.pipeline import refresh as refresh_pipeline
from ramos.portfolio.types import PortfolioStatus

log = logging.getLogger(__name__)

#: The most models one batch will put in a workbook. A ceiling on the request,
#: not on the firm: each model is around 900 ms of engine work, so twenty-five is
#: already most of half a minute on top of the refresh. Past this the export is
#: refused with the count rather than quietly truncated to the first twenty-five,
#: because a workbook called "all active models" that holds some of them is worse
#: than one that did not open.
MAX_MODELS = 25

#: The authored provenance tab, reserved so no model can take its name.
_DETAILS_TAB = "Export Details"

#: What to refresh for the benchmark when the registry cannot be read. A
#: fallback, not the answer: `benchmark_tickers` resolves it from the same
#: registry the risk engine uses, so the two cannot drift.
BENCHMARK_FALLBACK = ("SPY",)


class BatchUnavailable(RuntimeError):
    """No workbook can be built, with a sentence saying why."""


@dataclass(frozen=True, slots=True)
class ModelOutcome:
    """What happened to one model in the batch.

    `error` and `workbook` are mutually exclusive: a model either has a sheet or
    a reason it has none. Both are carried to the end so the workbook can report
    the second as plainly as it shows the first.
    """

    model_id: str
    name: str
    version_no: int | None = None
    sheet: str = ""
    workbook: cells.Workbook | None = None
    row: authored.Row | None = None
    absences: tuple[str, ...] = ()
    error: str = ""
    build_ms: float = 0.0

    @property
    def exported(self) -> bool:
        return self.workbook is not None


@dataclass(frozen=True, slots=True)
class Batch:
    """One finished multi-model workbook and the account of how it was made."""

    batch_id: str
    data: bytes
    filename: str
    provenance: export_pipeline.Provenance
    models: tuple[ModelOutcome, ...] = ()
    sheets: tuple[str, ...] = ()
    #: The deduplicated universe the one refresh covered.
    universe: tuple[str, ...] = ()
    #: What N separate per-model refreshes would have fetched. Reported so the
    #: saving is a measured number rather than a claim.
    requests_saved: int = 0
    #: A hash of the exact stored bars every model in this batch read. The
    #: batch's central promise is that they all read the same ones, and this is
    #: what makes that checkable instead of merely stated: two workbooks with
    #: the same fingerprint were built from identical data, and two with
    #: different fingerprints were not, whatever their timestamps say.
    #:
    #: Empty when it could not be computed, which is an absence and not a
    #: match — a blank fingerprint must never read as "the same as".
    data_fingerprint: str = ""
    refresh_ms: float = 0.0
    build_ms: float = 0.0
    render_ms: float = 0.0
    refresh_status: str = ""

    @property
    def exported(self) -> tuple[ModelOutcome, ...]:
        return tuple(m for m in self.models if m.exported)

    @property
    def failed(self) -> tuple[ModelOutcome, ...]:
        return tuple(m for m in self.models if not m.exported)


# ------------------------------------------------------------ the ticker union


def benchmark_tickers(conn: Any) -> tuple[str, ...]:
    """The securities the risk engine measures every model against.

    Resolved from the same registry `pipeline.risk` resolves it from, keyed on
    the same `DEFAULT_BENCHMARK`, rather than from a second list here. A copy
    would agree until the day somebody changed the default, and then this would
    go on refreshing the old index while every β and R² in the workbook was
    computed against the new one — with nothing to show the two had parted.

    Falls back to the shipped default if the registry cannot be read, because
    refreshing the wrong index is still better than refreshing none.
    """
    try:
        from ramos.db import benchmarks as benchmark_store
        from ramos.pipeline.risk import DEFAULT_BENCHMARK

        for definition in benchmark_store.list_benchmarks(conn):
            if definition.key == DEFAULT_BENCHMARK and definition.is_valid:
                return tuple(t.upper() for t in definition.tickers)
    except Exception as exc:  # noqa: BLE001 - a fallback, and it says so
        log.warning("batch export: benchmark registry unreadable: %s", exc)
    return BENCHMARK_FALLBACK


def universe_for(
    conn: Any, models: Mapping[str, int | None] | Sequence[str]
) -> dict[str, list[str]]:
    """`{model id: the tickers that model's export depends on}`.

    A model's own holdings **at the version this batch pinned**, plus the
    benchmark.

    The version matters and it was wrong first. `securities_for` read
    `pv.is_current`, so a version saved between the pin and this call gave the
    refresh the *new* version's holdings while every sheet was then built from
    the *old* pinned one — a holding the pinned version needs could go
    unrefreshed, with only a generic staleness note to show it. This connection
    runs at READ COMMITTED, so that window is real. Passing the pin closes it.

    The benchmark is the other part worth stating: `securities_for` walks a
    model's positions, so nothing in the existing refresh path ever fetches the
    index a book is measured against unless the book happens to hold it. Column
    M (`β`) and column P (`R²`) of every model sheet are computed against that
    index, so refreshing the holdings and not the yardstick would leave half of
    the risk columns measured against stale data.
    """
    bench = benchmark_tickers(conn)
    pins: Mapping[str, int | None] = (
        models
        if isinstance(models, Mapping)
        else {str(m): None for m in models}
    )
    out: dict[str, list[str]] = {}
    for model_id, version_no in pins.items():
        own = [
            t.upper()
            for t in refresh_store.securities_for(
                conn, str(model_id), version_no=version_no
            )
        ]
        if not own:
            out[str(model_id)] = []
            continue
        out[str(model_id)] = sorted({*own, *bench})
    return out


def _requests_for(count: int, funds: int) -> int:
    """Outbound requests one refresh of `count` securities implies.

    Six per security — daily bars, splits, dividends, info, realized volatility,
    volatility statistics — plus two more for each fund's composition and fee.
    Measured against `pipeline.securities.load_security` and
    `pipeline.riskdata`, not guessed, and used only to report the saving.
    """
    return 6 * count + 2 * funds


# ---------------------------------------------------------- the comparison row


def _model_risk_label(bundle: Any) -> str:
    """The model's PM-assigned risk range as words, or `""`.

    Reads `bundle.model_risk` -- the dict `alignment.modelrisk.ModelAssignment`
    serialized, which is the SAME object the model page, the Models list, the
    advisor's own sheet and `/api/portfolios/{id}/model-risk` all render. There
    is no arithmetic in this module and no second path into the workbook: a
    client's spreadsheet and the advisor's screen cannot disagree about a
    model's risk classification, because only one thing ever produced it.

    `""` when the model carries no classification, which the sheet writes as a
    real `#N/A` rather than a blank -- for the reason every other figure here
    does. A blank is zero to Excel; an unclassified model is not a zero-risk
    one.

    **Never a number.** RC15's figure is a range, and the previous version of
    this function returned `float | None` for a single score. Returning the
    minimum, or a midpoint, would put a figure in a client's workbook that no
    screen displays and no portfolio manager chose.
    """
    payload = getattr(bundle, "model_risk", None)
    if not isinstance(payload, dict):
        return ""
    label = payload.get("risk_score_label")
    return str(label) if label else ""


def _model_risk_basis(bundle: Any) -> str:
    """Where the range came from, or `""` when there is none.

    Empty rather than "Unknown": an unclassified model has no basis, and
    inventing a word for that is how a reader comes to believe one was
    determined. Empty here and empty in `_model_risk_label` travel together, so
    columns F and O of the sheet always agree with each other about whether
    this model has been classified.
    """
    payload = getattr(bundle, "model_risk", None)
    if not isinstance(payload, dict):
        return ""
    if not payload.get("risk_score_label"):
        return ""
    # One word, unconditionally. An earlier version branched on
    # `assignment_source` and fell back to a bare "Assigned" -- a branch
    # review showed to be unreachable, because `assignment_for_range` sets the
    # source and the label together or sets neither. An unreachable fallback
    # in a client-facing workbook is worse than no fallback: if a second
    # assignment source is ever added, it would print a basis word that names
    # the wrong one rather than failing a test.
    return "Assigned by portfolio manager"


#: The one reading key this module must never reach through `_reading`.
#:
#: `Cockpit` carries BOTH `readings["risk_score"]` -- the legacy 1-99 figure --
#: and `model_risk["risk_score"]` -- the 8-32 one -- under the same field name,
#: on the same object, distinguished only by which attribute you ask. So
#: `_reading(bundle, "risk_score")` is a valid call that silently returns a
#: number on the wrong axis into the "Ramos Portfolio Risk Score" column, with
#: no type error and nothing to notice it but one value-comparison test.
#:
#: That is the shape of defect this codebase keeps finding the hard way, so it
#: is closed here rather than left to vigilance: the key is refused at the
#: accessor, and the refusal names the function to call instead.
_LEGACY_SCORE_KEY = "risk_score"


def _reading(bundle: Any, key: str) -> float | None:
    """One cockpit reading's value, or `None` when it says it has none.

    Goes through the bundle's own readings rather than the payloads underneath,
    so a figure on the comparison sheet is the figure the model's cockpit screen
    shows. A reading with no value contributes nothing and says so — it is never
    read as a zero.

    **`Reading.available`, not `status == "available"`.** That literal string
    comparison was a real defect: `ReadingStatus.PARTIAL` is a *measured* figure
    with stated coverage, and `Reading.available` is true for it — so the model's
    own cockpit screen showed a fund expense of 2.8bp over 93% of the book's fund
    weight while this sheet, quoting "the figure the cockpit shows", printed
    `#N/A` beside it. Two surfaces disagreeing about whether the same reading
    exists, with nothing on either to say so.
    """
    if key == _LEGACY_SCORE_KEY:
        raise AssertionError(
            "`_reading(bundle, 'risk_score')` returns the LEGACY 1-99 score. "
            "The comparison sheet is on the 8-32 questionnaire axis -- call "
            "`_model_risk_label(bundle)` instead."
        )
    reading = (getattr(bundle, "readings", None) or {}).get(key)
    if reading is None:
        return None
    value = getattr(reading, "value", None)
    if not getattr(reading, "available", False) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _payload_value(payload: Any, *path: str) -> float | None:
    """A `{value, status}` block from a Phase 2-7 payload, if it is available."""
    node: Any = payload
    for step in path:
        if not isinstance(node, Mapping):
            return None
        node = node.get(step)
    if not isinstance(node, Mapping):
        return None
    if node.get("status") not in (None, "available"):
        return None
    value = node.get("value")
    return float(value) if isinstance(value, (int, float)) else None


def _window_start(bundle: Any) -> date | None:
    window = (getattr(bundle, "analytics", None) or {}).get("window") or {}
    raw = window.get("start")
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def resolved_cells(
    workbook: cells.Workbook, template: Mapping[str, Mapping[str, object]]
) -> dict[str, formulas.Value]:
    """What every formula on this model's own sheet evaluates to.

    The same two calls `build_edits` makes internally, over the same edits, so
    the comparison row and the model sheet cannot hold different numbers for the
    same quantity.

    `template` is threaded in rather than fetched: `export_pipeline.template_cells`
    unzips and parses eighty kilobytes of XML on every call, and a batch of
    twenty-five models would have paid for that twice per model to read three
    figures.
    """
    edits, _ = cells.build_edits(workbook, template)
    return formulas.values(formulas.resolve(edits, template))


def _figure(resolved: Mapping[str, formulas.Value], ref: str) -> float | None:
    """One resolved cell as a number, or `None` where the sheet says `#N/A`.

    A text result is `None` too: the template's guards leave `""` in a cell whose
    row is unused, and an empty string is not a figure for a comparison column.
    """
    value = resolved.get(ref)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def comparison_row(
    reading: export_pipeline.Reading,
    *,
    sheet: str,
    resolved: Mapping[str, formulas.Value],
) -> authored.Row:
    """One line of the comparison sheet, quoted from one model's own reading."""
    workbook = reading.workbook
    bundle = reading.bundle

    # Not recomputed -- *read* from the model sheet's own resolved cells. `L3` is
    # its portfolio beta, `Q7` its weighted yield, `Q3` its projected annual
    # income, and those are the three figures this row repeats. Two
    # implementations agreeing by careful construction is a thing a review has to
    # re-verify whenever either side moves; one number written into two cells is
    # not.
    #
    # `#N/A` on the model sheet becomes `None` here, which the authored sheet
    # writes as its own `#N/A`. That is the same all-or-nothing rule arriving from
    # the same place rather than being restated: one unmeasured beta makes both
    # cells unavailable, never the average of the measured ones.
    # A book with no holdings is refused rather than reported as zero, and that
    # is not the same question as what the cell says. `SUMPRODUCT` over nineteen
    # blank rows is genuinely 0.0 in Excel, so the model sheet's own `L3` reads
    # 0.00 and is right to -- but a portfolio beta of exactly zero in a table
    # comparing real models is a number nobody measured. The previous
    # implementation refused it explicitly and that behaviour is kept.
    empty = not workbook.holdings
    beta = None if empty else _figure(resolved, "L3")
    yield_weighted = None if empty else _figure(resolved, "Q7")
    income = None if empty else _figure(resolved, "Q3")

    return authored.Row(
        name=workbook.model_name or "unnamed",
        since=_window_start(bundle),
        score=_model_risk_label(bundle),
        band=_model_risk_basis(bundle),
        modeled_volatility=_payload_value(
            getattr(bundle, "risk", None), "decomposition", "volatility"
        ),
        realized_volatility=_reading(bundle, "realized_volatility"),
        max_drawdown=_reading(bundle, "max_drawdown"),
        beta=beta,
        annualized_return=_reading(bundle, "annualized_return"),
        annual_income=income,
        annual_yield=yield_weighted,
        fund_expense=_reading(bundle, "expense"),
        sheet=sheet,
    )


# ------------------------------------------------------------------- the batch


def active_models(conn: Any) -> list[Mapping[str, Any]]:
    """Every active, unarchived model in this workspace, in name order.

    `db.portfolios.list_portfolios` with the filters it already has, rather than
    new SQL. Tenant scoping is the connection's, so this returns one workspace's
    models and a caller cannot widen it.
    """
    rows = list(
        portfolio_store.list_portfolios(
            conn, include_archived=False, status=PortfolioStatus.ACTIVE.value
        )
    )
    # By name, not by `updated_at` — which is what `list_portfolios` returns and
    # what the Models screen shows. The screen is right to lead with the most
    # recently touched model; a workbook is not. Tabs that reorder between two
    # exports because somebody edited one model make a comparison document
    # harder to compare, and an advisor who prints Tuesday's and Thursday's side
    # by side is doing exactly that. Alphabetical is stable and predictable.
    return sorted(rows, key=lambda r: str(r.get("name") or "").casefold())


def export_all(
    conn: Any,
    *,
    user_id: str | None = None,
    when: datetime | None = None,
    refresh: bool = True,
    batch_id: str | None = None,
    master_read: bool = True,
) -> Batch:
    """Re-read the master, refresh the union once, then build every model.

    `master_read=False` and `refresh=False` exist for the same kind of caller: a
    test that has arranged the stored state itself and must not have it replaced.
    Nothing in the browser passes either.
    """
    requested = when or datetime.now(timezone.utc)
    batch = batch_id or uuid.uuid4().hex[:12]

    rows = active_models(conn)
    if not rows:
        raise BatchUnavailable(
            "there are no active models in this workspace to export"
        )
    if len(rows) > MAX_MODELS:
        raise BatchUnavailable(
            f"this workspace has {len(rows)} active models and one workbook "
            f"covers up to {MAX_MODELS}. Exporting them individually, or "
            f"archiving the models no longer in use, keeps the download inside "
            f"one request."
        )

    order = [str(r["id"]) for r in rows]
    names = {str(r["id"]): str(r.get("name") or "unnamed") for r in rows}

    # The saved master Bloomberg workbook, re-read once for the whole batch and
    # before any version is pinned. Once, not per model: the reference columns
    # all come from one file, so importing it between two models could only make
    # one sheet's industry or beta newer than another's for no reason a reader
    # could see. Same shape as the one shared vendor refresh below, and for the
    # same reason.
    #
    # After the two refusals above rather than before them, and only for cost:
    # a workspace with nothing to export should not pay for a read whose values
    # nothing will quote. It is no longer a correctness question --
    # `read_master_for_export` commits in its own transaction, so a
    # `BatchUnavailable` propagating out of the route's `session()` no longer
    # discards it. That was the first arrangement here and it was wrong twice
    # over: the values went with the rollback, and so did the run-log row this
    # comment used to claim would survive.
    master = (
        export_pipeline.read_master_for_export(conn, user_id=user_id)
        if master_read
        else None
    )

    # Pinned for all of them before anything else happens, and held to the end.
    #
    # A pin that cannot be read is fatal *for that model*, and this is the one
    # place where that is true. `_current_version` returns `None` on a database
    # error and the single-model export treats that as "use the current
    # version", which is fine when nothing else depends on the pin holding. Here
    # everything does: an unpinned model in a pinned batch is exactly the
    # mid-refresh version change the batch exists to exclude, and it would be
    # invisible in the finished file. So it is named instead.
    pinned: dict[str, int | None] = {}
    refused: dict[str, str] = {}
    for model_id in order:
        version = export_pipeline.current_version(conn, model_id)
        pinned[model_id] = version
        if version is None:
            refused[model_id] = (
                "this model's version could not be pinned, so it was left out "
                "rather than read at a version that might change mid-export"
            )

    # A model already refused — its version could not be pinned — is left out
    # of the universe too. Fetching securities for a model that will not get a
    # sheet spends vendor quota on nothing.
    needs = universe_for(
        conn, {k: v for k, v in pinned.items() if k not in refused}
    )
    union = sorted({t for tickers in needs.values() for t in tickers})

    refresh_ms = 0.0
    run: refresh_pipeline.UniverseRefresh | None = None
    if refresh:
        clock = time.perf_counter()
        run = refresh_pipeline.run_universe(
            conn, needs, user_id=user_id, batch=batch
        )
        refresh_ms = (time.perf_counter() - clock) * 1000.0

        # A model the refresh could not include — because a refresh of it was
        # already running — has no place on a comparison sheet. Gating the
        # "shared snapshot" sentence was not enough: the sheet itself would
        # still be there, built from data this batch did not fetch, with its
        # Ramos Risk Score and beta on the summary row beside models that were
        # refreshed together. Nothing in the file could tell them apart, and a
        # comparison of figures measured at different moments is the one thing
        # this workbook must not contain.
        #
        # So it is refused by name, exactly as an over-capacity model is. Losing
        # a model from the batch is a visible cost; a silently stale row on a
        # comparison sheet is not.
        for locked in run.locked_out:
            refused[str(locked)] = (
                "a refresh of this model was already running, so this batch "
                "could not include it in the one shared refresh — and a sheet "
                "priced at a different moment does not belong in a comparison"
            )

    funds = len(refresh_store.funds_among(conn, union)) if union else 0
    together = _requests_for(len(union), funds)
    apart = sum(
        _requests_for(
            len(tickers), len(refresh_store.funds_among(conn, list(tickers)))
        )
        for tickers in needs.values()
        if tickers
    )

    # --- every model, from the one refreshed spine -------------------------
    # Taken after the refresh and before the first model is read, which is the
    # only moment at which it describes what every model is about to see.
    fingerprint = _fingerprint(conn, union)

    # Once per run. `template_cells` unzips and parses the whole worksheet, and
    # every model needs the same answer from it.
    template_cells = export_pipeline.template_cells()
    build_started = time.perf_counter()
    outcomes: list[ModelOutcome] = []
    # Both authored tabs are reserved before any model can claim a name. The
    # details tab used to be appended without ever entering this list, so a
    # model called `Export Details` collided with it and `assemble` raised a
    # bare `ValueError` that no handler caught — a 500 for the whole batch,
    # where every other per-model problem is a named refusal.
    taken: list[str] = [authored.TITLE.title(), _DETAILS_TAB]
    for model_id in order:
        if model_id in refused:
            outcomes.append(
                ModelOutcome(
                    model_id=model_id,
                    name=names[model_id],
                    error=refused[model_id],
                )
            )
            continue
        clock = time.perf_counter()
        try:
            reading = export_pipeline.read(
                conn, model_id, version_no=pinned[model_id]
            )
        except export_pipeline.ExportUnavailable as exc:
            outcomes.append(
                ModelOutcome(
                    model_id=model_id,
                    name=names[model_id],
                    version_no=pinned[model_id],
                    error=str(exc),
                    build_ms=(time.perf_counter() - clock) * 1000.0,
                )
            )
            continue
        except Exception as exc:  # noqa: BLE001 - one model must not end the batch
            log.exception("batch export: %s could not be read", model_id)
            outcomes.append(
                ModelOutcome(
                    model_id=model_id,
                    name=names[model_id],
                    version_no=pinned[model_id],
                    error=f"this model could not be read ({type(exc).__name__})",
                    build_ms=(time.perf_counter() - clock) * 1000.0,
                )
            )
            continue

        tab = ooxml.sheet_name(reading.workbook.model_name or names[model_id],
                               taken=taken)
        taken.append(tab)
        try:
            resolved = resolved_cells(reading.workbook, template_cells)
        except Exception as exc:  # noqa: BLE001 - one model must not end the batch
            # `resolved_cells` lays this model's cells out, which is the same
            # work `_render` does later and can refuse for the same reasons -- a
            # book over the template's capacity, most obviously. It happens here
            # now because the comparison row reads the model sheet's own resolved
            # cells rather than recomputing them, so the refusal has to be
            # handled here too: named, not exported, with its reason, exactly as
            # the render-time path already did.
            log.exception("batch export: %s could not be laid out", model_id)
            outcomes.append(
                ModelOutcome(
                    model_id=model_id,
                    name=reading.workbook.model_name or names[model_id],
                    version_no=reading.workbook.version_no,
                    error=str(exc) or f"this model could not be laid out "
                    f"({type(exc).__name__})",
                    build_ms=(time.perf_counter() - clock) * 1000.0,
                )
            )
            taken.remove(tab)
            continue
        outcomes.append(
            ModelOutcome(
                model_id=model_id,
                name=reading.workbook.model_name or names[model_id],
                version_no=reading.workbook.version_no,
                sheet=tab,
                workbook=reading.workbook,
                row=comparison_row(reading, sheet=tab, resolved=resolved),
                build_ms=(time.perf_counter() - clock) * 1000.0,
            )
        )
    build_ms = (time.perf_counter() - build_started) * 1000.0

    if not any(m.exported for m in outcomes):
        raise BatchUnavailable(
            "none of the active models could be exported: "
            + "; ".join(f"{m.name} — {m.error}" for m in outcomes[:4])
        )

    provenance = export_pipeline.Provenance(
        requested_at=requested,
        refresh_started_at=getattr(run, "started_at", None),
        refresh_finished_at=getattr(run, "finished_at", None),
        market_as_of=_earliest_as_of(outcomes),
        refresh_status=getattr(getattr(run, "status", None), "value", ""),
        refresh_summary=run.summary() if run is not None
        else "Not refreshed — this export used the data already stored",
        unrefreshed=getattr(run, "failed_tickers", ()),
        master=master,
        batch=batch,
        # Named here as well as refused above, because the details tab reads
        # the provenance for the market-data section and the outcomes for the
        # per-model section, and a reader should find this fact in both.
        skipped=tuple(
            names.get(str(m), str(m)) for m in getattr(run, "locked_out", ()) or ()
        ),
    )

    # Stamped once, here, and used by both authored sheets. `_render` used to
    # fall back to the clock when this was empty, which made two identical
    # batches differ and printed an em dash on the details tab for the one
    # timestamp that says when the file was written.
    provenance = replace(
        provenance, generated_at=when or datetime.now(timezone.utc)
    )

    render_started = time.perf_counter()
    data, sheets, absences, outcomes = _render(
        conn, outcomes, provenance, fingerprint
    )
    render_ms = (time.perf_counter() - render_started) * 1000.0

    result = Batch(
        batch_id=batch,
        data=data,
        filename=_filename(requested),
        provenance=provenance,
        models=tuple(outcomes),
        sheets=sheets,
        universe=tuple(union),
        requests_saved=max(apart - together, 0),
        data_fingerprint=fingerprint,
        refresh_ms=refresh_ms,
        build_ms=build_ms,
        render_ms=render_ms,
        refresh_status=provenance.refresh_status,
    )
    _log(conn, result, absences, user_id=user_id)
    return result


def _fingerprint(conn: Any, universe: Sequence[str]) -> str:
    """A hash of the stored bars this batch's models are about to read.

    Phase 7's own `data_fingerprint`, over the batch's whole union and the whole
    stored history. Not reimplemented: it is what already detects a same-window
    price revision that no configuration hash can see, and a second one would be
    a second opinion about whether the data changed.

    Never raises. A fingerprint is evidence for a claim the workbook makes
    anyway; failing to compute one must not cost the advisor the workbook. It
    comes back empty, and an empty fingerprint is an absence — the details tab
    omits the line rather than printing a blank that could read as a match.
    """
    if not universe:
        return ""
    try:
        from ramos.pipeline.deliverables import data_fingerprint

        return data_fingerprint(conn, list(universe), start=None, end=None)
    except Exception as exc:  # noqa: BLE001 - evidence, not a gate
        log.warning("batch export: could not fingerprint the data: %s", exc)
        return ""


def _earliest_as_of(outcomes: Sequence[ModelOutcome]) -> date | None:
    """The narrowest honest claim across every exported model.

    The minimum, not the maximum. One model whose data reaches yesterday makes
    the *workbook* as of yesterday, whatever the others reach — a comparison of
    figures is only as current as its least current side.
    """
    days = [
        m.workbook.as_of
        for m in outcomes
        if m.workbook is not None and m.workbook.as_of is not None
    ]
    return min(days) if days else None


def _filename(when: datetime) -> str:
    return f"Ramos_Active_Models_{when:%Y-%m-%d_%H%M%S}.xlsx"


def _refused(outcome: ModelOutcome, why: str) -> ModelOutcome:
    """The same model, recorded as not exported. Drops the workbook and the row.

    Both have to go: `ModelOutcome.exported` is `workbook is not None`, so a
    refusal that kept the workbook would still count as a success everywhere
    downstream.
    """
    return ModelOutcome(
        model_id=outcome.model_id,
        name=outcome.name,
        version_no=outcome.version_no,
        error=why,
        build_ms=outcome.build_ms,
    )


def _render(
    conn: Any,
    outcomes: Sequence[ModelOutcome],
    provenance: export_pipeline.Provenance,
    fingerprint: str = "",
) -> tuple[bytes, tuple[str, ...], tuple[str, ...], tuple[ModelOutcome, ...]]:
    """Assemble the comparison sheet, every model sheet, and the details tab.

    Returns the outcomes it settled on as well as the bytes: a model can fail
    here, and the caller's copy has to learn about it or the workbook will
    describe a sheet it does not have.
    """
    template = export_pipeline.template_bytes()
    template_cells = export_pipeline.template_cells()
    disclosure = export_pipeline.disclosure_text(template_cells)

    plans: list[ooxml.SheetPlan] = []
    rows: list[authored.Row] = []
    absences: list[str] = []
    # A *new* list, and that is the whole point. The first version of this
    # rebound the loop variable on failure — `outcome = ModelOutcome(...)` — and
    # nothing else, so a model that failed here lost its sheet and its
    # comparison row while `Batch.exported`, the details tab and the activity
    # feed all went on reporting it as exported, naming a tab the workbook did
    # not contain. The comment claimed it was recorded. Rebinding a loop
    # variable records nothing.
    settled: list[ModelOutcome] = []

    for outcome in outcomes:
        if outcome.workbook is None or outcome.row is None:
            settled.append(outcome)
            continue
        try:
            edits, missing = cells.build_edits(outcome.workbook, template_cells)
        # `Exception`, like every other guard in this module, whose stated
        # invariant is that one model must not end the batch. This one caught
        # only the capacity refusal while its own comment claimed to cover "any
        # other reason" -- and `formulas.as_edits` can raise a `ValueError` that
        # would have aborted the whole workbook for every model because of one.
        except Exception as exc:  # noqa: BLE001 - one model, never the batch
            log.exception("batch export: %s could not be laid out", outcome.name)
            settled.append(_refused(outcome, str(exc) or type(exc).__name__))
            continue
        rows.append(outcome.row)
        absences.extend(f"{outcome.name}: {line}" for line in missing)
        plans.append(ooxml.SheetPlan(name=outcome.sheet, edits=tuple(edits)))
        settled.append(outcome)

    comparison = authored.sheet_xml(
        rows,
        masthead=authored.masthead_lines(
            requested=fmt.instant(provenance.requested_at),
            as_of=(
                f"{fmt.long_day(provenance.market_as_of)} (close)"
                if provenance.market_as_of is not None
                else "no stored prices"
            ),
            generated=fmt.instant(provenance.generated_at),
            refresh=provenance.refresh_summary,
            batch=provenance.batch,
            models=len(rows),
        ),
        disclosure=disclosure,
    )

    ordered = [
        ooxml.SheetPlan(name=authored.TITLE.title(), xml=comparison),
        *plans,
        ooxml.SheetPlan(
            name=_DETAILS_TAB,
            # `settled`, not `outcomes`: a model refused in the loop above must
            # read as refused on this tab, and the caller's list has not been
            # replaced yet.
            xml=authored.details_xml(
                _batch_details(settled, provenance, absences, fingerprint),
                disclosure=disclosure,
            ),
        ),
    ]
    out = ooxml.assemble(template, cells.SHEET_PART, ordered)

    # The same guard the single-model export has, and for a stronger reason: a
    # cell this export failed to write keeps whatever the template had in it,
    # and in this template that is a live `_xll.BDP(...)` call. It would reach
    # the client as `#NAME?` or as a stale cached number — not as an absence.
    # One template serves every sheet, so a drift affects all of them at once.
    missed = {
        name: refs
        for (name, _), refs in zip(out.sheets, out.cells_missed)
        if refs
    }
    if missed:
        raise BatchUnavailable(
            "the workbook template does not have the cells this export writes "
            + "; ".join(
                f"{name}: {', '.join(refs[:4])}" for name, refs in missed.items()
            )
            + ". It has been replaced with a different workbook."
        )

    # Both downloads, one rule: nothing ships with a formula and no result. This
    # is the workbook where an uncached formula would be least likely to be
    # noticed -- eight model sheets, and the reader looks at the comparison tab
    # first -- so it is checked over the finished bytes, every worksheet part.
    #
    # After the missing-cells check, for the reason `pipeline.export` records: a
    # replaced template is the case where a cell cannot be written, so its
    # formula has no result, and this guard would otherwise report the symptom
    # while the sentence naming the cause never ran.
    ooxml.verify_cached(out.data)

    return (
        out.data,
        tuple(name for name, _ in out.sheets),
        tuple(absences),
        tuple(settled),
    )


def _batch_details(
    outcomes: Sequence[ModelOutcome],
    provenance: export_pipeline.Provenance,
    absences: Sequence[str],
    fingerprint: str = "",
) -> tuple[authored.Detail, ...]:
    """The details tab for a batch: the shared snapshot, then every model."""
    D = authored.Detail
    out: list[authored.Detail] = [D("Provenance", "", heading=True)]
    out.append(D("Export requested:", fmt.instant(provenance.requested_at)))
    if provenance.refresh_started_at is not None:
        out.append(D("Refresh started:", fmt.instant(provenance.refresh_started_at)))
    if provenance.refresh_finished_at is not None:
        out.append(D("Refresh finished:", fmt.instant(provenance.refresh_finished_at)))
    out.append(D("Workbook generated:", fmt.instant(provenance.generated_at)))
    out.append(D("Export batch:", provenance.batch))

    out.append(D("Market data", "", heading=True))
    out.append(
        D(
            "Market data as of:",
            f"{fmt.long_day(provenance.market_as_of)} "
            f"(earliest close reached by any model in this workbook)"
            if provenance.market_as_of is not None
            else "no stored prices",
        )
    )
    out.append(D("Refresh outcome:", provenance.refresh_summary, wrap=True))
    if fingerprint:
        out.append(D("Data fingerprint:", fingerprint))
    # One implementation, shared with the single-model tab. See
    # `export.master_detail_lines`.
    out.extend(export_pipeline.master_detail_lines(provenance.master))
    # The claim the whole batch rests on, written down where a reader can see
    # it — and qualified when it is not the whole truth. The unqualified
    # sentence used to be printed unconditionally, one line above
    # `Left out of the refresh:`, so the document contradicted itself in
    # consecutive rows: "no sheet was priced at a different moment", then the
    # name of a sheet that was.
    if provenance.skipped:
        out.append(
            D(
                "Shared snapshot:",
                "every model refreshed in this batch was evaluated against one "
                "refresh; the models named below were excluded from it and read "
                "from data already stored",
                            wrap=True,
            )
        )
    elif not provenance.refreshed:
        out.append(
            D(
                "Shared snapshot:",
                "no refresh ran for this export; every model was read from data "
                "already stored, at one moment",
                            wrap=True,
            )
        )
    else:
        out.append(
            D(
                "Shared snapshot:",
                "every model in this workbook was evaluated against one refresh; "
                "no sheet was priced at a different moment",
                            wrap=True,
            )
        )
    if provenance.unrefreshed:
        out.append(
            D("Not refreshed:", ", ".join(provenance.unrefreshed), wrap=True)
        )
    if provenance.skipped:
        out.append(
            D(
                "Left out of the refresh:",
                ", ".join(provenance.skipped),
                wrap=True,
            )
        )

    out.append(D("Models", "", heading=True))
    for outcome in outcomes:
        if outcome.exported:
            version = (
                f" · version {outcome.version_no}"
                if outcome.version_no is not None
                else ""
            )
            out.append(
                D(
                    f"{outcome.name}:",
                    f"sheet “{outcome.sheet}”{version} · "
                    f"{len(outcome.workbook.holdings)} holdings",
                    wrap=True,
                )
            )
            # Each model's own caveats, under the model they belong to.
            #
            # This tab is a second implementation of `export.detail_lines`, and it
            # had inherited the provenance block and the absence list but not the
            # `Notes` block -- so a model whose analysis is refused outright
            # arrived here as a sheet of `#N/A` with nothing saying why, while a
            # single-model export of the same book explained it in a sentence. The
            # per-model prefix is what a shared tab needs and the single-model tab
            # does not: eight models' caveats in one list are unattributable
            # without it.
            for warning in outcome.workbook.warnings:
                out.append(D("", f"{outcome.name} — {warning}", wrap=True))
        else:
            # Named, never dropped. A model missing from a workbook called "all
            # active models" with no explanation is the worst available outcome.
            out.append(
                D(f"{outcome.name}:", f"NOT EXPORTED — {outcome.error}", wrap=True)
            )

    if absences:
        out.append(D("Figures Ramos does not hold", "", heading=True))
        for line in absences[:12]:
            out.append(D("", line, wrap=True))
        if len(absences) > 12:
            out.append(
                D(
                    "",
                    f"... and {len(absences) - 12} more; see the #N/A cells",
                    wrap=True,
                )
            )
    return tuple(out)


def _log(
    conn: Any, result: Batch, absences: Sequence[str], *, user_id: str | None
) -> None:
    """One activity row per model exported, plus the batch's own identity.

    Per model rather than one row for the batch, because the activity feed is
    read per model: an advisor asking "when did this model last leave the
    building?" must get an answer whether it left alone or in company. The batch
    id on every row is what ties them back together.
    """
    from ramos.db import deliverables as dstore
    from ramos.deliverables.types import ActivityEvent, ActivityKind

    for outcome in result.models:
        if not outcome.exported:
            continue
        try:
            dstore.record_activity(
                conn,
                ActivityEvent(
                    kind=ActivityKind.WORKBOOK_EXPORTED,
                    summary=(
                        f"Client workbook exported in a batch of "
                        f"{len(result.exported)}: {result.filename}"
                    ),
                    occurred_at=datetime.now(timezone.utc).isoformat(),
                    portfolio_id=outcome.model_id,
                    ref_type="workbook",
                    detail={
                        "filename": result.filename,
                        "batch": result.batch_id,
                        "sheet": outcome.sheet,
                        "models_in_batch": len(result.exported),
                        "models_refused": [
                            {"model": m.name, "reason": m.error}
                            for m in result.failed
                        ],
                        "version_no": outcome.version_no,
                        "holdings": len(outcome.workbook.holdings),
                        "refresh_status": result.refresh_status,
                        "universe": len(result.universe),
                        "requests_saved": result.requests_saved,
                        "data_fingerprint": result.data_fingerprint,
                        "unavailable": list(absences[:40]),
                        "as_of": (
                            result.provenance.market_as_of.isoformat()
                            if result.provenance.market_as_of
                            else None
                        ),
                    },
                ),
                user_id=user_id,
            )
        except Exception as exc:  # noqa: BLE001 - the workbook is already built
            log.warning("could not record batch export activity: %s", exc)

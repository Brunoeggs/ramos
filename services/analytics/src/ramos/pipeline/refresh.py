"""On-demand vendor refresh for one model.

The browser asks Ramos; Ramos asks Unusual Whales through the boundary that has
always existed. There is no second client, no new vendor method and no request
from the page to anything but this application — `UWClient` stays the only thing
in the system that knows the vendor's URL shape, `pipeline.onboard.onboard_ticker`
stays the only fetch-normalize-repair-persist sequence for a security, and
`pipeline.riskdata` stays the only one for fund holdings and volatility. This
module contributes orchestration and a run record, which is what `pipeline/` is
for.

Four decisions worth reading before editing.

**Scope is the model, not the universe.** `db.refresh.securities_for` returns the
tickers of the open model's current version, and `with_references` adds the
securities of every registered benchmark -- without them a comparison stops at
the benchmark's last stored day however current the holdings are.
Nothing else is touched. A refresh
that walked the `security` table would cost the same on a two-holding model as on
the whole spine, and would grow without bound as the spine did.

**The price window is bounded, and history is not rewritten.** `TIMEFRAME` is one
year rather than the ingest's twenty. `upsert_price_bars` is keyed on
`(security_id, day, session)`, so a year's fetch corrects any revision inside that
year and leaves every older bar exactly as it was verified. Refetching two decades
on a button click would re-transmit ~15,000 rows per security to overwrite them
with themselves, and the one thing it would buy — a revision older than a year —
is not what somebody clicking "refresh" is asking about.

**A decided adjustment basis is not revisited.** This is the important one. A
basis decided from a one-year window is not the basis decided from twenty, and
`record_classification` is append-only, so the newest row wins. A refresh that
re-decided would therefore be able to silently re-base nineteen years of return
from three seasons of prints. `onboard_ticker(classify=False)` is passed for every
security whose basis the classifier actually settled.

**An undecided one is retried.** `unknown` is not a basis; it is the classifier
saying it could not choose, and Phase 2 refuses to analyse any portfolio holding
such a security. This predicate used to ask whether a *row* existed, so the
quarantine row answered "already classified" and the retry never came: a book
holding one undecidable security was permanently unanalysable and no amount of
clicking Refresh could change it. `db.refresh.with_usable_basis` now asks whether
the newest row carries a basis Phase 2 can use, and a retry gets the same twenty
years a first attempt would -- classifying a retry from one year would reintroduce
exactly the harm the paragraph above exists to prevent. The retry may well conclude
`unknown` again; that is a legitimate answer and it stays visible rather than
becoming permanent.

**Nothing stored is invalidated.** Phase 7's snapshots and reports are pinned to
their own data fingerprints and this function does not touch them, by not
importing them. A figure quoted in March still reads the same in September, which
is the guarantee Phase 7 exists for; a refresh that reached back into it would
destroy the guarantee for the sake of a fresher number nobody asked to have
retrofitted. A reader who wants a report on refreshed data creates a new one.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Mapping

from ramos.db import refresh as store
from ramos.deliverables.types import ActivityEvent, ActivityKind
from ramos.marketdata.types import AdjustmentBasis
from ramos.pipeline.onboard import onboard_ticker
from ramos.pipeline.riskdata import refresh_fund_holdings, refresh_volatility
from ramos.uw import UWClient, UWError

log = logging.getLogger(__name__)

#: The price window one refresh fetches. See the module docstring: bounded so a
#: refresh cannot rewrite verified history, and a year rather than a quarter so the
#: shortest market-assumption window on the cockpit is fully current after one.
TIMEFRAME = "1Y"

#: The window used for a security that has never been classified, which is the
#: only case where a refresh writes an adjustment basis.
#:
#: Review found the sharper version of the risk the short window was already
#: guarded against. `classify_adjustment_basis` reads "no distributions inside the
#: fetched bars" as evidence for price-only at moderate confidence — and over one
#: year that reading is *produced* by an annual payer whose single distribution
#: happens to fall outside the trailing twelve months. The basis is append-only
#: and newest-wins, so that wrong reading would be permanent and would silently
#: re-base every total-return figure for the security.
#:
#: So the two windows are separated: prices come from `TIMEFRAME` and a first
#: classification comes from `CLASSIFY_TIMEFRAME`, the same twenty years the
#: ingest job uses. It costs one extra long fetch for a security nobody has ever
#: ingested, which is exactly the case where it is worth paying.
CLASSIFY_TIMEFRAME = "20Y"

#: Above this many securities a refresh is refused rather than attempted. One
#: request per security per endpoint, synchronously, inside one HTTP request: at
#: forty holdings that is well past any reasonable browser timeout, and a refusal
#: naming the number is more use than a request that dies half-way with the run
#: record unwritten. Not a vendor limit — a request-duration limit.
MAX_SECURITIES = 40

#: The stored `basis` that means "the classifier could not choose". Compared
#: against `SecurityOutcome.basis`, which is the string `onboard_ticker` recorded.
_UNDECIDED_BASIS = AdjustmentBasis.UNKNOWN.value

#: Seconds a model must wait between refreshes.
#:
#: Review's finding, and it was the sharpest one in the set. `MAX_SECURITIES`
#: bounds one run, and nothing bounded the *rate*: each security costs four or
#: more vendor calls, each retried up to four times with exponential backoff, so
#: one click is on the order of a hundred and fifty outbound requests and can run
#: for minutes. The vendor key is one shared credential for the whole deployment
#: and this application is a single process with no worker queue — so a reader
#: holding write permission on nothing but their own model could exhaust the
#: quota for every tenant and occupy the process while doing it.
#:
#: Ninety seconds is chosen against what a refresh is *for*: the provider
#: publishes daily bars, so two refreshes inside a minute and a half cannot
#: return different data, and the second one is always a wasted round trip. It is
#: a floor on pointless work rather than a punishment, and the message says so.
COOLDOWN_SECONDS = 90


class RefreshStatus(str, Enum):
    """What a run amounts to.

    `NOTHING` never reaches the database — the `data_refresh` CHECK allows the
    other three and only those, because a stored run with nothing requested is not
    a fact about the vendor. It exists so the route can tell a reader "this model
    holds no securities" instead of reporting a failure the vendor did not cause.
    """

    UPDATED = "updated"
    PARTIAL = "partial"
    FAILED = "failed"
    NOTHING = "nothing"
    REFUSED = "refused"


@dataclass(frozen=True, slots=True)
class SecurityOutcome:
    """What happened to one ticker. Never collapsed into a count."""

    ticker: str
    ok: bool
    bars: int = 0
    actions: int = 0
    error: str = ""
    notes: tuple[str, ...] = ()
    #: The basis this fetch recorded, empty when it did not classify. Carried as
    #: a field rather than left to be recognised in `notes`, because the one
    #: thing that must not depend on matching a sentence is whether the run
    #: mentions a security Phase 2 will still refuse to analyse.
    basis: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "ok": self.ok,
            "bars": self.bars,
            "actions": self.actions,
            "error": self.error,
            "notes": list(self.notes),
            "basis": self.basis,
        }


@dataclass(frozen=True, slots=True)
class RefreshRun:
    """One refresh, reported in full.

    `price_through` is read back from `price_bar` after the writes rather than
    inferred from the vendor's response. A vendor that answers 200 on a Sunday with
    Friday's last bar leaves it unmoved, and that is the fact the control must be
    able to show: the request worked and the data did not advance. Reporting the
    request's success as the data's currency is the specific dishonesty §4 forbids.
    """

    status: RefreshStatus
    securities: tuple[SecurityOutcome, ...] = ()
    funds_requested: tuple[str, ...] = ()
    funds_updated: tuple[str, ...] = ()
    volatility_updated: tuple[str, ...] = ()
    price_through: date | None = None
    price_through_before: date | None = None
    bars_written: int = 0
    actions_written: int = 0
    duration_ms: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    run_id: str = ""
    message: str = ""
    notes: tuple[str, ...] = field(default_factory=tuple)
    #: The batch this run was part of, empty for an ordinary single-model
    #: refresh. It reaches `data_refresh.detail` only when set, which is what
    #: `db.refresh.batch_started_within` keys the batch cooldown on: a table
    #: whose rows are per model has nowhere else to record that a run covered
    #: many of them at once.
    batch: str = ""

    @property
    def requested(self) -> int:
        return len(self.securities)

    @property
    def succeeded(self) -> int:
        return sum(1 for s in self.securities if s.ok)

    @property
    def failed(self) -> int:
        return sum(1 for s in self.securities if not s.ok)

    @property
    def advanced(self) -> bool:
        """Whether stored prices actually moved forward.

        Distinct from success on purpose. `False` after a successful run is the
        ordinary weekend case and must read as "already current", never as a
        failure — and never as an advance that did not happen.
        """
        if self.price_through is None:
            return False
        if self.price_through_before is None:
            return True
        return self.price_through > self.price_through_before

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status.value,
            "requested": self.requested,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "securities": [s.as_dict() for s in self.securities],
            "funds_requested": list(self.funds_requested),
            "funds_updated": list(self.funds_updated),
            "volatility_updated": list(self.volatility_updated),
            "price_through": self.price_through.isoformat() if self.price_through else None,
            "price_through_before": (
                self.price_through_before.isoformat()
                if self.price_through_before
                else None
            ),
            "advanced": self.advanced,
            "bars_written": self.bars_written,
            "actions_written": self.actions_written,
            "duration_ms": self.duration_ms,
            "timeframe": TIMEFRAME,
            "message": self.message,
            "notes": list(self.notes),
        }
        if self.batch:
            # Present only for a batch run, because the batch cooldown
            # asks `detail ? 'batch'`. An always-present empty string
            # would make every single-model refresh look like a batch.
            out["batch"] = self.batch
        return out


def _explain(exc: Exception) -> str:
    """A vendor failure in words a reader can act on."""
    if isinstance(exc, UWError):
        return "The market-data provider could not be reached."
    return "The refresh failed before it finished."



@dataclass(frozen=True, slots=True)
class Fetched:
    """One pass over the vendor for a set of tickers, and what came back.

    Extracted from `run` so that a batch over several models can make this pass
    **once** over the union of what they hold. Calling `run` per model instead
    would refetch every shared holding: four models holding NVDA is four times
    six requests for one security whose bars are identical, against a single
    shared credential.

    `fatal` is set only when the client could not be constructed at all — a
    missing or rotated key. It is deliberately not an exception: the caller has
    a run record to write either way, and a raise here is how a refresh comes to
    leave no trace of having been attempted.
    """

    outcomes: tuple[SecurityOutcome, ...] = ()
    funds_requested: tuple[str, ...] = ()
    funds_updated: tuple[str, ...] = ()
    volatility_updated: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    bars: int = 0
    actions: int = 0
    fatal: str = ""

    def for_tickers(self, wanted: Sequence[str]) -> Fetched:
        """The slice of this pass covering `wanted`, and nothing else.

        A batch fetches the union and then records one run per model. Each of
        those records has to describe *that model's* securities — "eight of
        eight" for a book of eight — not the union's count. A model whose own
        holdings all succeeded is not partial because another model's did not.
        """
        keep = {t.upper() for t in wanted}
        mine = tuple(o for o in self.outcomes if o.ticker.upper() in keep)
        funds = tuple(t for t in self.funds_requested if t.upper() in keep)
        return Fetched(
            outcomes=mine,
            funds_requested=funds,
            funds_updated=tuple(t for t in self.funds_updated if t.upper() in keep),
            volatility_updated=tuple(
                t for t in self.volatility_updated if t.upper() in keep
            ),
            # Scoped, and the reason is that `status_for` downgrades to
            # PARTIAL on any note. Carried across unfiltered, one model's fund
            # failing marked *every* model in the batch partial — including a
            # book of two equities that refreshed perfectly — which then
            # persisted as a wrong status in `data_refresh`, showed as
            # `degraded` on that model's topbar, and printed as "Partial" in the
            # workbook. The original comment said notes are batch-level
            # statements about the provider, which is true of the text and not
            # of what it should decide.
            #
            # A note is this model's business if it names one of this model's
            # tickers, or if it names no ticker at all — a blanket failure like
            # "volatility data could not be refreshed" affects every holding.
            notes=tuple(
                note
                for note in self.notes
                if any(t in note for t in keep)
                or not any(o.ticker in note for o in self.outcomes)
            ),
            bars=sum(o.bars for o in mine),
            actions=sum(o.actions for o in mine),
            fatal=self.fatal,
        )


def fetch(conn: Any, tickers: Sequence[str], *, timeframe: str = TIMEFRAME) -> Fetched:
    """Fetch prices, actions, fund composition and volatility for `tickers`.

    The one vendor loop in this module. `run` calls it for a model's own
    holdings; `run_universe` calls it once for the union across many models.
    Neither one has a second copy of the retry, per-security-failure or
    fund-versus-equity reasoning, which is the point.
    """
    tickers = list(dict.fromkeys(tickers))
    settled = store.with_usable_basis(conn, tickers)
    funds = store.funds_among(conn, tickers)

    outcomes: list[SecurityOutcome] = []
    fund_ok: tuple[str, ...] = ()
    vol_ok: tuple[str, ...] = ()
    notes: list[str] = []
    bars = 0
    actions = 0

    try:
        with UWClient() as client:
            for ticker in tickers:
                # One security's vendor failure must not end the batch: seven of
                # eight refreshed is a partial result worth having and worth
                # naming, and it is what the reader gets told.
                # No *usable* basis on record, which is not the same as no row.
                # A security the classifier could not decide holds an `unknown`
                # row, and reading that as an established basis is what made a
                # quarantine permanent: the row that blocks Phase 2 also
                # suppressed the retry that could clear it.
                needs_basis = ticker not in settled
                try:
                    res = onboard_ticker(
                        conn,
                        client,
                        ticker,
                        # A classification is decided from the full history or not
                        # at all -- a retry no less than a first attempt. See
                        # `CLASSIFY_TIMEFRAME`.
                        timeframe=CLASSIFY_TIMEFRAME if needs_basis else timeframe,
                        classify=needs_basis,
                    )
                except Exception as exc:  # noqa: BLE001 - reported, never swallowed
                    log.warning("refresh %s failed: %s", ticker, exc)
                    outcomes.append(
                        SecurityOutcome(ticker=ticker, ok=False, error=_explain(exc))
                    )
                    continue
                bars += res.bars
                actions += res.actions
                outcomes.append(
                    SecurityOutcome(
                        ticker=ticker,
                        ok=res.ok,
                        bars=res.bars,
                        actions=res.actions,
                        error=res.error or "",
                        notes=tuple(res.notes),
                        basis=res.basis or "",
                    )
                )

            # Fund composition and the fee, for the funds only. Asking for the
            # constituents of a common stock is a guaranteed 404 that would turn
            # every equity in the book into a reported failure.
            if funds:
                try:
                    fund_ok = tuple(refresh_fund_holdings(conn, client, funds))
                except Exception as exc:  # noqa: BLE001
                    log.warning("refresh fund holdings failed: %s", exc)
                    notes.append(
                        "Fund composition and fees could not be refreshed; the "
                        "stored composition is unchanged."
                    )
                # `refresh_fund_holdings` catches its own per-fund failures and
                # simply omits that fund from what it returns, so the absence is
                # the only signal there is. Review found that this never reached
                # the status: every ETF in a book could fail its composition and
                # fee refresh while the prices all succeeded, and the control
                # showed plain "current". Comparing what was asked for against
                # what came back is what turns that back into a partial.
                missed = [t for t in funds if t not in fund_ok]
                if missed:
                    notes.append(
                        "Fund composition and fees are unchanged for "
                        + ", ".join(missed)
                        + "; the provider did not answer for them."
                    )

            # The two enrichment fields the vendor answers, and the ingest
            # used to drop: `analyst_target_price` from the company profile and
            # `next_dividend_date` from the screener. Fetched here so a client
            # workbook's 12M Target Price comes from the vendor Ramos already
            # pays for rather than from the Bloomberg workbook -- which is the
            # gap-filling rule, and which is only true if this actually runs.
            #
            # Cost: one bulk request per twenty-five tickers, plus one profile
            # request per security. Measured against a nineteen-holding book that
            # is twenty requests on top of about a hundred and fourteen.
            try:
                from ramos.pipeline import enrichment as enrichment_pipeline

                enriched = enrichment_pipeline.fetch_vendor(conn, client, tickers)
                if enriched.get("errors"):
                    notes.append(
                        "Some reference fields could not be refreshed from the "
                        "vendor; the stored values are unchanged."
                    )
            except Exception as exc:  # noqa: BLE001 - two columns, never the refresh
                # A 404 for an ETF's company profile is the normal case, not a
                # fault, and neither it nor a real outage may turn a successful
                # price refresh into a failed one.
                log.warning("refresh: vendor enrichment failed: %s", exc)
                notes.append(
                    "Reference fields (target price, next dividend date) could "
                    "not be refreshed; the stored values are unchanged."
                )

            # Implied and realized volatility. Available for any listed name, so
            # every ticker is offered; the vendor decides which it can answer and
            # `refresh_volatility` returns only those it wrote.
            try:
                vol_ok = tuple(refresh_volatility(conn, client, tickers))
            except Exception as exc:  # noqa: BLE001
                log.warning("refresh volatility failed: %s", exc)
                notes.append(
                    "Volatility data could not be refreshed; the stored series is "
                    "unchanged."
                )
    except Exception as exc:  # noqa: BLE001 - client construction, credentials
        log.warning("refresh could not start: %s", exc)
        return Fetched(
            outcomes=tuple(
                SecurityOutcome(ticker=t, ok=False, error=_explain(exc))
                for t in tickers
            ),
            funds_requested=tuple(funds),
            fatal=_explain(exc),
        )

    return Fetched(
        outcomes=tuple(outcomes),
        funds_requested=tuple(funds),
        funds_updated=fund_ok,
        volatility_updated=vol_ok,
        notes=tuple(notes),
        bars=bars,
        actions=actions,
    )


def unclassified(got: Fetched) -> tuple[str, ...]:
    """One note naming every security this fetch retried and still could not decide.

    Reachable only because the refresh now retries an undecided basis. Before
    that, a quarantined security took the no-classify path forever and the refresh
    had no opinion to report; now it forms one, and a retry that concludes
    `unknown` again is a real outcome of the click rather than a non-event.

    Named securities, not a count: the reader's next question is which one, and a
    count cannot be acted on.
    """
    stuck = sorted(o.ticker for o in got.outcomes if o.basis == _UNDECIDED_BASIS)
    if not stuck:
        return ()
    return (
        f"Adjustment basis still undecided for {', '.join(stuck)}; "
        f"{'they remain' if len(stuck) > 1 else 'it remains'} excluded from "
        f"total-return analytics and any model holding "
        f"{'them' if len(stuck) > 1 else 'it'} cannot be analysed.",
    )


def status_for(got: Fetched) -> RefreshStatus:
    """The status a fetch earns, by the rule `run` has always used."""
    ok_count = sum(1 for o in got.outcomes if o.ok)
    if not got.outcomes:
        return RefreshStatus.NOTHING
    if ok_count == 0:
        return RefreshStatus.FAILED
    if ok_count < len(got.outcomes):
        return RefreshStatus.PARTIAL
    if got.notes:
        # Every price came back and something else did not. `notes` holds only
        # the fund-composition and volatility shortfalls, each of which leaves
        # part of what the screens read older than the provider has — so this is
        # a partial refresh and must not report as a complete one.
        return RefreshStatus.PARTIAL
    # A security whose basis came back `unknown` is deliberately **not** a
    # partial refresh, and the reason is that this status feeds
    # `Freshness.state()`, where `partial` means `degraded` — "some prices here
    # may be older than the date the workbook reports". That claim would be
    # false: every price came back, and the basis is a data-quality fact rather
    # than a freshness one. Reporting it as staleness would put a wrong sentence
    # under the topbar chip to avoid an incomplete one next to it.
    #
    # It is not left silent either. `unclassified` names those securities on the
    # run, and the model they belong to carries the blocked-analysis warning on
    # its own screen and in its workbook for as long as it stands.
    return RefreshStatus.UPDATED


def with_references(conn: Any, holdings: Sequence[str]) -> list[str]:
    """A model's holdings plus every benchmark security it can be compared with.

    Two sources, in this order:

    1. `pipeline.batch.benchmark_tickers` -- the default benchmark the risk
       engine measures every model against, and the set Download All Active
       Models already adds to its universe. Read through the module rather than
       copied, so there is one definition of the yardstick and its fallback.
       Imported here, not at the top: `batch` imports this module.
    2. Every valid benchmark in the registry, because the Benchmarks screen
       offers all of them and a comparison against any of them stops at that
       benchmark's last stored day. The registry is written only by
       `db.benchmarks.ensure_system_benchmarks`, so this is the shipped set --
       today SPY, QQQ and IWM, the blends being combinations of those -- and it
       is bounded by what is seeded rather than by anything a request can add.

    The registry read is inside a savepoint and degrades to the default alone:
    a refresh must not fail, or leave its transaction aborted, because the
    optional half of its universe could not be listed.

    Deduplicated case-insensitively, holdings first, so a model that holds SPY
    fetches it once and a reference never displaces a holding.
    """
    from ramos.db import benchmarks as benchmark_store
    from ramos.pipeline import batch

    references = list(batch.benchmark_tickers(conn))
    try:
        with conn.transaction():
            registry = benchmark_store.list_benchmarks(conn)
    except Exception as exc:  # noqa: BLE001 - the default is still refreshed, and said so
        log.warning(
            "refresh: benchmark registry unreadable, refreshing the default "
            "benchmark only: %s",
            exc,
        )
        registry = []
    for definition in registry:
        if definition.is_valid:
            references.extend(definition.tickers)

    out = list(dict.fromkeys(holdings))
    held = {t.upper() for t in out}
    for ticker in references:
        if ticker.upper() not in held:
            held.add(ticker.upper())
            out.append(ticker.upper())
    return out


def run(
    conn: Any,
    portfolio_id: str,
    *,
    user_id: str | None = None,
    timeframe: str = TIMEFRAME,
) -> RefreshRun:
    """Refresh the open model's securities, and record what happened.

    Never raises for a vendor problem. A refresh that raised would give the reader
    a framework error page in place of the one thing they need — which security
    failed and whether the rest got through — and would leave no run record, so the
    next page load would show the previous timestamp as though nothing had been
    attempted.
    """
    started = datetime.now(timezone.utc)
    clock = time.perf_counter()

    # Two guards before anything is fetched, in this order. The lock is taken
    # first because it is the one that must not be raced: two clicks a second
    # apart would both see an empty cooldown window and both proceed.
    if not store.claim(conn, portfolio_id):
        return RefreshRun(
            status=RefreshStatus.REFUSED,
            started_at=started,
            finished_at=started,
            message=(
                "A refresh of this model is already running. Nothing was fetched "
                "twice; the one in progress will finish."
            ),
        )
    if store.started_within(conn, portfolio_id, COOLDOWN_SECONDS):
        return _finish(
            conn,
            portfolio_id,
            RefreshRun(
                status=RefreshStatus.REFUSED,
                started_at=started,
                finished_at=datetime.now(timezone.utc),
                price_through=store.price_through(
                    conn, store.securities_for(conn, portfolio_id)
                ),
                message=(
                    f"This model was refreshed in the last "
                    f"{COOLDOWN_SECONDS} seconds. The provider publishes daily "
                    f"bars, so a second fetch inside that window cannot return "
                    f"anything new."
                ),
            ),
            user_id=user_id,
        )

    tickers = store.securities_for(conn, portfolio_id)
    if not tickers:
        return _finish(
            conn,
            portfolio_id,
            RefreshRun(
                status=RefreshStatus.NOTHING,
                started_at=started,
                finished_at=datetime.now(timezone.utc),
                message=(
                    "This model holds no securities, so there is nothing to refresh."
                ),
            ),
            user_id=user_id,
        )
    if len(tickers) > MAX_SECURITIES:
        return _finish(
            conn,
            portfolio_id,
            RefreshRun(
                status=RefreshStatus.REFUSED,
                started_at=started,
                finished_at=datetime.now(timezone.utc),
                price_through=store.price_through(conn, tickers),
                message=(
                    f"This model holds {len(tickers)} securities. On-demand "
                    f"refresh covers up to {MAX_SECURITIES}; beyond that it "
                    f"would outlast the request. Use the ingest job for a book "
                    f"this size."
                ),
            ),
            user_id=user_id,
        )

    # The holdings, plus every benchmark security it can be compared with. Without
    # the second half a Refresh left the benchmark exactly where it was, and
    # every comparison -- whose shared window ends at the oldest series it
    # depends on -- stopped at the benchmark's last stored day however current
    # the holdings were. `price_through` below stays over the holdings alone, so
    # the topbar's "prices through" means what it always has.
    fetched = with_references(conn, tickers)
    before = store.price_through(conn, tickers)
    got = fetch(conn, fetched, timeframe=timeframe)

    if got.fatal:
        # The client could not be built at all — most plausibly a missing or
        # rotated `UW_API_KEY`, which raises from `settings.require_api_key()`.
        # This used to return without writing, and review caught what that
        # meant: the reader is redirected to a page whose control looks exactly
        # as it did before they clicked. A refresh that failed for a
        # configuration reason is the one a reader most needs told about, and it
        # was the one case that told them nothing.
        return _finish(
            conn,
            portfolio_id,
            RefreshRun(
                status=RefreshStatus.FAILED,
                securities=got.outcomes,
                price_through=before,
                price_through_before=before,
                duration_ms=int((time.perf_counter() - clock) * 1000),
                started_at=started,
                finished_at=datetime.now(timezone.utc),
                message=got.fatal,
            ),
            user_id=user_id,
        )

    result = RefreshRun(
        status=status_for(got),
        securities=got.outcomes,
        funds_requested=got.funds_requested,
        funds_updated=got.funds_updated,
        volatility_updated=got.volatility_updated,
        # Read back from `price_bar` rather than assumed from the response: a
        # vendor that answers 200 with nothing new leaves this unmoved, and that
        # is the fact worth showing.
        price_through=store.price_through(conn, tickers),
        price_through_before=before,
        bars_written=got.bars,
        actions_written=got.actions,
        duration_ms=int((time.perf_counter() - clock) * 1000),
        started_at=started,
        finished_at=datetime.now(timezone.utc),
        # After `status_for`, deliberately: this note must reach the reader
        # without turning a complete refresh into a reported-partial one. See
        # the comment at the foot of `status_for`.
        notes=got.notes + unclassified(got),
    )

    return _finish(conn, portfolio_id, result, user_id=user_id)



#: How long a batch export must wait before another may fetch. Five times the
#: single-model cooldown, and for a different reason: a single model's cooldown
#: exists because the provider publishes daily bars and a second fetch cannot
#: return anything new. A batch's exists because it is the largest thing this
#: process does — the union of every active model, on one shared credential, in
#: one request with no worker queue behind it.
BATCH_COOLDOWN_SECONDS = 300

#: The most securities one batch will fetch. `MAX_SECURITIES` bounds one model
#: at 40; this bounds the union across all of them. It is not 40 × the number of
#: models, because the union of a firm's active models is mostly the same names:
#: measured against the shipped registry, twelve models of twenty holdings each
#: unions to well under this. A batch over more than this is refused with the
#: count, rather than truncated to a workbook that silently omits securities.
MAX_UNION_SECURITIES = 150


@dataclass(frozen=True, slots=True)
class UniverseRefresh:
    """One batch refresh: the union fetched once, recorded per model.

    `per_model` is the run each model would have had if it had been refreshed on
    its own, sliced out of the one pass — so each model's topbar, freshness and
    cooldown behave afterwards exactly as they would have. What does *not*
    happen is a second fetch of any ticker two models share.
    """

    batch: str
    status: RefreshStatus
    tickers: tuple[str, ...] = ()
    fetched: Fetched = field(default_factory=Fetched)
    per_model: Mapping[str, RefreshRun] = field(default_factory=dict)
    #: Models excluded before the fetch because a refresh of them was already
    #: running. Named, never silently dropped.
    locked_out: tuple[str, ...] = ()
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int = 0
    message: str = ""

    @property
    def refreshed(self) -> bool:
        """Whether the vendor was actually called."""
        return self.status in (
            RefreshStatus.UPDATED,
            RefreshStatus.PARTIAL,
            RefreshStatus.FAILED,
        )

    @property
    def failed_tickers(self) -> tuple[str, ...]:
        return tuple(o.ticker for o in self.fetched.outcomes if not o.ok)

    def summary(self) -> str:
        """One line a workbook can print, and it must not overstate."""
        n = len(self.fetched.outcomes)
        if self.status is RefreshStatus.UPDATED:
            return f"Updated — {n} of {n} securities"
        if self.status is RefreshStatus.PARTIAL:
            bad = self.failed_tickers
            if bad:
                return (
                    f"Partial — {n - len(bad)} of {n} securities; "
                    f"{', '.join(bad)} unavailable"
                )
            return f"Partial — {n} securities priced, other vendor data unchanged"
        if self.status is RefreshStatus.FAILED:
            return f"Failed — none of {n} securities could be refreshed"
        if self.message:
            # `NOTHING` used to fall through to the generic line and discard
            # this, so a batch in which every model was already being refreshed
            # individually reported "nothing to fetch" — which reads as "these
            # models hold no securities", not as the true reason.
            return f"Not refreshed — {self.message}"
        return "Not refreshed — nothing to fetch"


def run_universe(
    conn: Any,
    models: Mapping[str, Sequence[str]],
    *,
    user_id: str | None = None,
    timeframe: str = TIMEFRAME,
    batch: str,
) -> UniverseRefresh:
    """Refresh the union of `models`' securities once, then record one run each.

    `models` maps a model id to the tickers that model needs. The union is
    deduplicated here, so a ticker four models hold is fetched once.

    Never raises for a vendor problem, for the same reason `run` does not: the
    caller has a workbook to build and a state to disclose either way, and a
    raise is how a refresh comes to leave no trace of having been attempted.

    The whole union or none of it. Refreshing part of it — skipping the models
    whose own cooldown had not elapsed — would produce a workbook whose sheets
    were priced at different moments, which is the one thing a comparison
    workbook must not be.
    """
    started = datetime.now(timezone.utc)
    clock = time.perf_counter()

    def done(status: RefreshStatus, *, message: str = "", **kw: Any) -> UniverseRefresh:
        return UniverseRefresh(
            batch=batch,
            status=status,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            duration_ms=int((time.perf_counter() - clock) * 1000),
            message=message,
            **kw,
        )

    if not store.claim_scope(conn, store.BATCH_SCOPE):
        return done(
            RefreshStatus.REFUSED,
            message=(
                "another batch export is already refreshing market data; "
                "this one used the data already stored"
            ),
        )

    if store.batch_started_within(conn, BATCH_COOLDOWN_SECONDS):
        return done(
            RefreshStatus.REFUSED,
            message=(
                f"a batch refresh ran in the last {BATCH_COOLDOWN_SECONDS // 60} "
                f"minutes; the provider publishes daily bars, so this export "
                f"used the data that refresh left"
            ),
        )

    # A model already being refreshed on its own is left out rather than waited
    # for: its prices are being written by that run and taking its lock here
    # would either block the request or double-fetch its holdings.
    included: dict[str, Sequence[str]] = {}
    locked: list[str] = []
    for model_id, tickers in models.items():
        if store.claim(conn, str(model_id)):
            included[str(model_id)] = tickers
        else:
            locked.append(str(model_id))

    universe = sorted({t.upper() for ts in included.values() for t in ts})
    if not universe:
        return done(
            RefreshStatus.NOTHING,
            locked_out=tuple(locked),
            message="no securities to refresh across these models",
        )
    if len(universe) > MAX_UNION_SECURITIES:
        return done(
            RefreshStatus.REFUSED,
            tickers=tuple(universe),
            locked_out=tuple(locked),
            message=(
                f"these models hold {len(universe)} distinct securities and a "
                f"batch refresh covers up to {MAX_UNION_SECURITIES}; the export "
                f"used the data already stored"
            ),
        )

    before = {
        model_id: store.price_through(conn, list(tickers))
        for model_id, tickers in included.items()
    }
    got = fetch(conn, universe, timeframe=timeframe)
    finished = datetime.now(timezone.utc)
    elapsed = int((time.perf_counter() - clock) * 1000)

    per_model: dict[str, RefreshRun] = {}
    for model_id, tickers in included.items():
        mine = got.for_tickers(list(tickers))
        run_for_model = RefreshRun(
            status=RefreshStatus.FAILED if got.fatal else status_for(mine),
            securities=mine.outcomes,
            funds_requested=mine.funds_requested,
            funds_updated=mine.funds_updated,
            volatility_updated=mine.volatility_updated,
            price_through=store.price_through(conn, list(tickers)),
            price_through_before=before[model_id],
            bars_written=mine.bars,
            actions_written=mine.actions,
            duration_ms=elapsed,
            started_at=started,
            finished_at=finished,
            message=got.fatal,
            # `mine`, not `got`: a batch fetches the union, and a model is told
            # about the securities *it* holds. The same reasoning as the
            # single-model path, and it has to be repeated here because this run
            # record is assembled separately -- `for_tickers` already narrows the
            # notes for exactly this reason.
            notes=mine.notes + unclassified(mine),
            batch=batch,
        )
        per_model[model_id] = _finish(
            conn, model_id, run_for_model, user_id=user_id
        )

    return UniverseRefresh(
        batch=batch,
        status=RefreshStatus.FAILED if got.fatal else status_for(got),
        tickers=tuple(universe),
        fetched=got,
        per_model=per_model,
        locked_out=tuple(locked),
        started_at=started,
        finished_at=finished,
        duration_ms=elapsed,
        message=got.fatal,
    )

def _finish(
    conn: Any, portfolio_id: str, result: RefreshRun, *, user_id: str | None
) -> RefreshRun:
    """Write the run record and the activity event, then hand the result back.

    The single exit from `run()`, so every status is recorded through one path
    rather than three of five being recorded and two returning silently.

    Both writes are guarded, and the reason is not tidiness. `db.engine.session`
    commits the whole block or rolls it back, and by this point the block has
    already upserted a year of price bars and every corporate action for every
    ticker in the batch. An exception raised *here* — a statement timeout after a
    slow vendor loop, a dropped connection — would roll all of that back and hand
    the reader a bare 500 with no trace that the fetch happened and was thrown
    away. Losing the bookkeeping is the cheaper failure than losing the data, so
    the bookkeeping is what gets sacrificed.
    """
    run_id = ""
    try:
        run_id = store.record(
            conn,
            portfolio_id=portfolio_id,
            user_id=user_id,
            status=result.status.value,
            requested=result.requested,
            succeeded=result.succeeded,
            failed=result.failed,
            price_through_day=result.price_through,
            bars_written=result.bars_written,
            actions_written=result.actions_written,
            duration_ms=result.duration_ms,
            detail=result.as_dict(),
            started_at=result.started_at,
        )
    except Exception:  # noqa: BLE001 - see the docstring
        log.exception("could not record the refresh run for %s", portfolio_id)

    _log_activity(conn, portfolio_id, result, user_id=user_id)
    return RefreshRun(**{**_fields(result), "run_id": run_id})


def _fields(result: RefreshRun) -> Mapping[str, Any]:
    return {
        "status": result.status,
        "securities": result.securities,
        "funds_requested": result.funds_requested,
        "funds_updated": result.funds_updated,
        "volatility_updated": result.volatility_updated,
        "price_through": result.price_through,
        "price_through_before": result.price_through_before,
        "bars_written": result.bars_written,
        "actions_written": result.actions_written,
        "duration_ms": result.duration_ms,
        "started_at": result.started_at,
        "finished_at": result.finished_at,
        "message": result.message,
        "notes": result.notes,
        "batch": result.batch,
    }


def _log_activity(
    conn: Any, portfolio_id: str, result: RefreshRun, *, user_id: str | None
) -> None:
    """Record the act in the one feed that already carries every other act.

    Best-effort: a feed write that failed must not turn a successful refresh into
    a reported failure. The `data_refresh` row is the control's own state and is
    already committed by this point.
    """
    from ramos.db import deliverables as dstore

    if result.status is RefreshStatus.UPDATED:
        summary = (
            f"Refreshed {result.succeeded} securities from the market-data provider"
        )
    elif result.status is RefreshStatus.PARTIAL:
        summary = (
            f"Refreshed {result.succeeded} of {result.requested} securities, "
            "with some data unchanged"
        )
    elif result.status is RefreshStatus.NOTHING:
        summary = "Refresh requested for a model that holds no securities"
    elif result.status is RefreshStatus.REFUSED:
        summary = (
            f"Refresh refused: {result.requested or 'too many'} securities is "
            f"more than one request can fetch"
        )
    else:
        summary = f"Refresh failed for all {result.requested} securities"

    try:
        dstore.record_activity(
            conn,
            ActivityEvent(
                kind=ActivityKind.DATA_REFRESHED,
                summary=summary,
                occurred_at=(result.finished_at or datetime.now(timezone.utc)).isoformat(),
                portfolio_id=portfolio_id,
                ref_type="data_refresh",
                detail={
                    "status": result.status.value,
                    "timeframe": TIMEFRAME,
                    "price_through": (
                        result.price_through.isoformat()
                        if result.price_through
                        else None
                    ),
                    "advanced": result.advanced,
                    "failed": [s.ticker for s in result.securities if not s.ok],
                },
            ),
            user_id=user_id,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("could not record refresh activity: %s", exc)


# ============================================================ the shell's reading


@dataclass(frozen=True, slots=True)
class Freshness:
    """What the topbar control knows, resolved once per workspace request.

    Two facts, kept apart because they are different claims. `price_through` is
    how current the data is, read from the spine and true whether or not anybody
    has ever clicked refresh. `last_*` describes the most recent act. A control
    that showed only the second would report "refreshed 4 minutes ago" over a
    price series that stopped last Tuesday.
    """

    price_through: date | None = None
    last_status: str = ""
    last_at: datetime | None = None
    last_success_at: datetime | None = None
    last_failed: tuple[str, ...] = ()
    securities: int = 0

    @property
    def ever(self) -> bool:
        return self.last_at is not None

    @property
    def degraded(self) -> bool:
        return self.last_status in ("partial", "failed")

    def state(self, today: date | None = None) -> str:
        """One word for the control: `current`, `stale`, `degraded` or `unknown`.

        `degraded` wins over everything. A partial or failed refresh is the single
        most important thing this control can say, and letting a fresh
        `price_through` paint it green would be the exact dishonesty of showing
        old data as though the refresh had worked.

        `STALE_DAYS` is a heuristic and is labelled as one on the screen. This
        system has a trading calendar but it is an input to the analytics
        conventions, not a market-hours service, and it cannot say whether *today*
        is a session. Four days covers a weekend plus a holiday, so a Tuesday
        morning after a long weekend reads as current, which is what it is.
        """
        if self.degraded:
            return "degraded"
        if self.price_through is None:
            return "unknown"
        reference = today or date.today()
        return "current" if (reference - self.price_through).days <= STALE_DAYS else "stale"


#: Calendar days of price age still described as current. See `Freshness.state`.
STALE_DAYS = 4


def freshness(conn: Any, portfolio_id: str) -> Freshness:
    """One cheap read per workspace request. Three indexed queries, no engine."""
    tickers = store.securities_for(conn, portfolio_id)
    through = store.price_through(conn, tickers) if tickers else None
    last = store.latest(conn, portfolio_id)
    success = store.last_success(conn, portfolio_id)
    failed: tuple[str, ...] = ()
    if last:
        detail = last.get("detail") or {}
        rows = detail.get("securities") if isinstance(detail, dict) else None
        if isinstance(rows, list):
            failed = tuple(
                str(r.get("ticker"))
                for r in rows
                if isinstance(r, dict) and not r.get("ok")
            )
    return Freshness(
        price_through=through,
        last_status=str(last["status"]) if last else "",
        last_at=last["finished_at"] if last else None,
        last_success_at=success["finished_at"] if success else None,
        last_failed=failed,
        securities=len(tickers),
    )

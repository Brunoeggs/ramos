"""Detection and repair of provably bad price bars.

Discovered while verifying Phase 0 against live data: UW's NVDA history contains
artifacts that silently destroy analytics.

    2006-12-29  close=6.1683     <- ~10x too high; the split-adjusted price was ~0.60
    2007-01-03  close=0.5999     <- so the second bar "falls" 90%

    2014-09-01  +892%            <- a spike and its immediate reversal:
    2014-09-02  -90%                one bar roughly 10x too high

Consequences if left alone:
  * The bogus leading bar multiplies NVDA's whole cumulative return by ~0.097,
    turning a real ~36% CAGR into 20.7%.
  * The spike pair nearly cancels in cumulative return but utterly dominates
    volatility, VaR and drawdown, because two +/-90% days swamp 4,900 normal ones.

The general principle stays "flag, never silently smooth" — quietly erasing a real
crash would be worse than reporting it. So repair is limited to patterns that are
*provably* impossible as prices rather than merely large:

  1. SPIKE-REVERSAL: a large move immediately undone, where the price two bars later
     is back near where it started. Real prices do not round-trip 90% in two days.
  2. LEADING OUTLIER: the first bar disagrees with the robust level of the bars that
     follow, while those bars are internally consistent.

Genuine large moves - NVDA -31% (Jul 2008), +30% (Nov 2016), +24% (May 2023) - are
left untouched, because nothing reverses them.

  3. OHLC INCONSISTENT: a bar whose open or close lies outside its own low/high
     range, or that carries a non-finite or non-positive price. No trade can print
     outside the session's own extremes, so the bar is impossible as a record --
     and nothing can say WHICH of its four fields is the wrong one, so none of them
     may be kept, corrected or clamped.

The third was found in production, and the order in which it surfaced is the
lesson. The invariant used to be checked in exactly one place: on bars
`reconcile_splits` had just REBASED. A malformed bar that no split touched was
never checked at all and was persisted as it came. WDC carries a 1.323 split
record (2025-02-24) that its vendor history does not reflect, so every earlier bar
is rebased -- and the first one rebased that is malformed at source, 2007-03-06
(`open 18.15 < low 18.17`), raised and took the whole onboarding request down with
it. MS has a malformed bar on the same date, and MS and ORLY each have more, and
both onboarded "cleanly" only because none of their bars was rebased. The defect
was the incomplete rule, not the rebasing.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import Enum
from statistics import median

from .types import PriceBar, Split

#: A move must exceed this to be a repair candidate at all.
SPIKE_THRESHOLD = 0.50
#: How close the round-trip must return to the starting level to prove the spike false.
REVERSAL_TOLERANCE = 0.20
#: Deviation from the following bars' median that condemns a leading bar.
LEADING_OUTLIER_RATIO = 0.40
#: Bars used to establish the robust opening level.
LEADING_WINDOW = 15

#: The anomaly kind for a bar that is internally inconsistent. Recorded as
#: `bad_bar_removed:ohlc_inconsistent`, beside the two older kinds.
OHLC_INCONSISTENT = "ohlc_inconsistent"
#: Malformed bars are removed as isolated bad prints only while they ARE isolated.
#: Above this share of a series the source itself is suspect: dropping that many
#: sessions stops being a repair and becomes reshaping the history, with every
#: return across each hole read as a one-day move. So the series is refused.
#:
#: A judgement, stated as one. The worst series observed when this was written was
#: WDC at 21 of 5,030 bars (0.42%), so the ceiling sits about five times above it.
MAX_MALFORMED_SHARE = 0.02
#: Bars that are always removable whatever the share, so one bad print in a short
#: refresh window (one bar of three is 33%) is repaired rather than refused.
MALFORMED_ALLOWANCE = 1


class BarIntegrityError(ValueError):
    """A price series failed an integrity check and must not be persisted.

    A `ValueError` subclass so every existing caller that expects one still gets
    one, and a TYPE so a caller can catch exactly this -- an expected, reportable
    fact about a vendor's data -- without also catching the `ValueError` a
    programming error raises. Catching bare `ValueError` around a fetch would hide
    both.

    `reason` is written for a person and carries no URL, query string or
    credential: it names a date, the fields that disagree and their values.
    """

    def __init__(self, reason: str, *, day: date | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.day = day


@dataclass(frozen=True, slots=True)
class BarAnomaly:
    index: int
    day: date
    close: float
    kind: str
    detail: str


def find_spike_reversals(
    bars: Sequence[PriceBar],
    spike: float = SPIKE_THRESHOLD,
    tolerance: float = REVERSAL_TOLERANCE,
) -> list[BarAnomaly]:
    """Find single bars whose value is contradicted by an immediate reversal.

    Requires the move in and the move out to be large, opposite in sign, and to leave
    the price near its pre-spike level. All three conditions together make a genuine
    price move implausible.
    """
    out: list[BarAnomaly] = []
    for i in range(1, len(bars) - 1):
        prev_c, cur_c, next_c = bars[i - 1].close, bars[i].close, bars[i + 1].close
        if prev_c <= 0 or cur_c <= 0 or next_c <= 0:
            continue

        r_in = cur_c / prev_c - 1.0
        r_out = next_c / cur_c - 1.0
        if abs(r_in) < spike or abs(r_out) < spike:
            continue
        if (r_in > 0) == (r_out > 0):
            continue  # same direction: a real trend, not a spike

        round_trip = abs(next_c / prev_c - 1.0)
        if round_trip <= tolerance:
            out.append(
                BarAnomaly(
                    index=i,
                    day=bars[i].day,
                    close=cur_c,
                    kind="spike_reversal",
                    detail=(
                        f"{r_in:+.1%} then {r_out:+.1%}; round-trip {round_trip:+.1%} "
                        f"vs {prev_c:.4f}"
                    ),
                )
            )
    return out


def find_leading_outlier(
    bars: Sequence[PriceBar],
    ratio: float = LEADING_OUTLIER_RATIO,
    window: int = LEADING_WINDOW,
) -> list[BarAnomaly]:
    """Condemn the first bar when it disagrees with the level that follows.

    A spike-reversal cannot catch this: there is no preceding bar to reverse against.
    We compare the first close with the median of the next `window` closes and require
    those to be internally tight, so a genuinely volatile opening is not mistaken for
    a bad print.
    """
    if len(bars) < window + 2:
        return []

    following = [b.close for b in bars[1 : window + 1]]
    level = median(following)
    if level <= 0:
        return []

    first = bars[0].close
    deviation = abs(first / level - 1.0)
    if deviation <= ratio:
        return []

    # Only blame the first bar if the following window is itself coherent.
    spread = (max(following) - min(following)) / level
    if spread > ratio:
        return []

    return [
        BarAnomaly(
            index=0,
            day=bars[0].day,
            close=first,
            kind="leading_outlier",
            detail=(
                f"first close {first:.4f} deviates {deviation:.1%} from the "
                f"following {window}-bar median {level:.4f} (spread {spread:.1%})"
            ),
        )
    ]


def ohlc_defect(bar: PriceBar) -> str | None:
    """Why this bar cannot be a real session, or `None` if it can.

    The invariant is `low <= min(open, close) <= max(open, close) <= high` with
    every price finite and positive. The comparison is exact: the vendor publishes
    prices to the cent, so a disagreement of one cent is a disagreement and not
    float noise. Rebasing cannot create one either -- scaling by a positive
    constant is monotone, and so is IEEE rounding -- which is why a bar that fails
    after rebasing was always a bar that failed before it.
    """
    prices = {"open": bar.open, "high": bar.high, "low": bar.low, "close": bar.close}
    for name, value in prices.items():
        if not math.isfinite(value) or value <= 0.0:
            return f"{name} {value!r} is not a positive finite price"
    problems = []
    for name in ("open", "close"):
        value = prices[name]
        if value < bar.low:
            problems.append(f"{name} {value:g} is below low {bar.low:g}")
        if value > bar.high:
            problems.append(f"{name} {value:g} is above high {bar.high:g}")
    if bar.low > bar.high:
        problems.append(f"low {bar.low:g} is above high {bar.high:g}")
    return "; ".join(problems) or None


def find_ohlc_violations(bars: Sequence[PriceBar]) -> list[BarAnomaly]:
    """Bars that are internally inconsistent, and so impossible as records."""
    out: list[BarAnomaly] = []
    for i, bar in enumerate(bars):
        defect = ohlc_defect(bar)
        if defect is not None:
            out.append(
                BarAnomaly(
                    index=i, day=bar.day, close=bar.close,
                    kind=OHLC_INCONSISTENT, detail=defect,
                )
            )
    return out


def find_bad_bars(bars: Sequence[PriceBar]) -> list[BarAnomaly]:
    """All provably bad bars, ordered by index, one anomaly per bar.

    A bar can be both inconsistent and a spike. It is reported once, as the
    inconsistency: that is the stronger statement -- the record cannot exist,
    rather than the price being implausible -- and one removed bar must count as
    one, or `OnboardResult.anomalies` would overstate how many sessions were lost.
    """
    by_index: dict[int, BarAnomaly] = {}
    for anomaly in (
        find_ohlc_violations(bars) + find_leading_outlier(bars) + find_spike_reversals(bars)
    ):
        by_index.setdefault(anomaly.index, anomaly)
    return [by_index[i] for i in sorted(by_index)]


def repair_bars(bars: Sequence[PriceBar]) -> tuple[list[PriceBar], list[BarAnomaly]]:
    """Remove provably bad bars, or refuse a series too damaged to repair.

    Dropping rather than interpolating is deliberate: a removed bar leaves a one-day
    gap in the calendar, which alignment already handles, whereas an interpolated bar
    invents a price that never traded and understates realized volatility. For an
    inconsistent bar it is also the only honest option -- clamping the open into
    the range, or trusting the close because the close is what analytics read,
    would each be a guess about which field the vendor got wrong.

    Raises `BarIntegrityError` when inconsistent bars exceed
    `MAX_MALFORMED_SHARE` of the series (beyond `MALFORMED_ALLOWANCE`). That is
    the fail-closed case: removal is a repair for an isolated print and not for a
    feed whose bars are broken in bulk.
    """
    anomalies = find_bad_bars(bars)
    if not anomalies:
        return list(bars), []
    malformed = [a for a in anomalies if a.kind == OHLC_INCONSISTENT]
    ceiling = max(MALFORMED_ALLOWANCE, MAX_MALFORMED_SHARE * len(bars))
    if len(malformed) > ceiling:
        first = malformed[0]
        raise BarIntegrityError(
            f"{len(malformed)} of {len(bars)} price bars are internally "
            f"inconsistent (first: {first.day}, {first.detail}), more than can be "
            "removed as isolated bad prints",
            day=first.day,
        )
    bad = {a.index for a in anomalies}
    return [bar for i, bar in enumerate(bars) if i not in bad], anomalies


# ===================================================== split reconciliation
#
# A third pathology, and a different shape from the two above.
#
# `find_spike_reversals` needs the move undone within two bars; `find_leading_
# outlier` only inspects the first bar. A vendor that fails to split-adjust a
# history produces neither: a PERMANENT level shift in the middle of a series,
# where both segments are internally perfect. CLIP's 4:1 reverse split of
# 2024-06-17 sat in exactly that blind spot and reported 173% annualized
# volatility for a Treasury-bill fund.
#
# The correction is not guesswork, because the split record states the answer.
# `corporate_actions.cumulative_split_factor` documents the orientation: a price
# quoted on day `d` is DIVIDED by the product of the factors effective strictly
# after `d` to reach today's share basis. So for a split of factor `f` at `e`:
#
#     vendor already adjusted   ->  close[after] / close[before] ~ 1
#     vendor did not adjust     ->  close[after] / close[before] ~ 1 / f
#
# Measured on CLIP: 25.0800 / 0.25 = 100.3200 against an actual 100.2800 on the
# effective date -- agreement to 0.04%, one session of drift.
#
# THE TWO HYPOTHESES ARE COMPARED IN LOG SPACE, so a forward split and a reverse
# split are the same test, and the decision band is a FRACTION of the separation
# rather than a fixed tolerance: the hypotheses sit |ln f| apart, which runs from
# 0.405 for a 3:2 to 3.0 for a 20:1. A fixed tolerance would be too loose for the
# small ones and pointlessly tight for the large. The 30% of the separation that
# neither hypothesis claims is the fail-closed corridor, and TSLA is why it has
# to exist: it really did move +12.6% on its own split date.

#: Below this separation the two hypotheses are too close to tell apart at all.
SPLIT_MIN_SEPARATION = math.log(1.20)
#: How much of the log separation each hypothesis may claim. The remaining 30% is
#: deliberately unclaimed, so an ambiguous ratio quarantines rather than guesses.
SPLIT_CLAIM_FRACTION = 0.35
#: A wider hole around the effective date could hide a real move, so the check
#: refuses rather than reading a ratio across it.
#:
#: CALENDAR DAYS, not bars, and that distinction was a defect caught by its own
#: test. The bracketing bars are by construction ADJACENT IN THE LIST -- the last
#: before the date and the first on or after it -- so an index distance is always
#: exactly 1 and a bar-counted guard can never fire. Measuring `after.day -
#: before.day` is what actually sees a hole. Seven days clears a holiday weekend
#: (Friday to Tuesday is four) without admitting a week-long closure.
SPLIT_MAX_GAP_DAYS = 7
#: Bumped when any threshold or rule above changes. Stamped on every provenance row.
SPLIT_RECONCILER_VERSION = "2026.1"


class SplitVerdict(str, Enum):
    """What the price series says about one split record."""

    #: The vendor already rebased the history. Leave every bar alone.
    ADJUSTED = "adjusted"
    #: The series changes basis at the effective date. Repairable, exactly.
    UNADJUSTED = "unadjusted"
    #: Neither hypothesis fits, or the evidence is missing. Never repaired.
    INDETERMINATE = "indeterminate"
    #: The effective date lies outside the stored series. Nothing to check.
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True, slots=True)
class SplitCheck:
    """One split record, judged against the bars around it."""

    effective_date: date
    factor: float
    verdict: SplitVerdict
    detail: str
    observed_ratio: float | None = None
    before_day: date | None = None
    after_day: date | None = None

    @property
    def repairable(self) -> bool:
        return self.verdict is SplitVerdict.UNADJUSTED

    @property
    def blocks_analytics(self) -> bool:
        """An indeterminate split means the series may be on two bases and
        nothing here can prove which. That is a quarantine, not a repair."""
        return self.verdict is SplitVerdict.INDETERMINATE

    def as_detail(self) -> dict:
        """The provenance payload: everything needed to re-derive the verdict."""
        return {
            "effective_date": self.effective_date.isoformat(),
            "split_factor": self.factor,
            "observed_ratio": self.observed_ratio,
            "expected_if_unadjusted": (1.0 / self.factor) if self.factor else None,
            "verdict": self.verdict.value,
            "detail": self.detail,
            "before_day": self.before_day.isoformat() if self.before_day else None,
            "after_day": self.after_day.isoformat() if self.after_day else None,
            "reconciler_version": SPLIT_RECONCILER_VERSION,
        }


def _distinct_splits(splits: Sequence[Split]) -> list[Split]:
    """Drop exactly-duplicated records, then compose same-day factors.

    A vendor payload can repeat a row. Two DISTINCT splits on one calendar day is
    not a thing that happens, but if it ever did the cumulative contract says the
    factors compose, so that is what this does -- while an exact repeat of the
    same (date, factor) is treated as the duplicate record it is rather than
    being squared.
    """
    seen: set[tuple[date, float]] = set()
    by_day: dict[date, float] = {}
    for split in splits:
        key = (split.effective_date, float(split.factor))
        if key in seen:
            continue
        seen.add(key)
        by_day[split.effective_date] = (
            by_day.get(split.effective_date, 1.0) * float(split.factor)
        )
    return [Split(effective_date=d, factor=f) for d, f in sorted(by_day.items())]


def classify_split(
    bars: Sequence[PriceBar], split: Split, *, others: Sequence[Split] = ()
) -> SplitCheck:
    """Judge one split against the bars bracketing its effective date.

    Every refusal below is deliberate and none may be relaxed into a guess: this
    function decides whether financial history gets rewritten.
    """
    eff = split.effective_date
    factor = float(split.factor)

    if not math.isfinite(factor) or factor <= 0.0:
        return SplitCheck(
            eff, factor, SplitVerdict.INDETERMINATE, "malformed split factor"
        )

    ordered = sorted(bars, key=lambda b: b.day)
    if not ordered:
        return SplitCheck(eff, factor, SplitVerdict.NOT_APPLICABLE, "no bars")

    before_i = max((i for i, b in enumerate(ordered) if b.day < eff), default=None)
    after_i = next((i for i, b in enumerate(ordered) if b.day >= eff), None)
    if before_i is None or after_i is None:
        return SplitCheck(
            eff,
            factor,
            SplitVerdict.NOT_APPLICABLE,
            "the effective date is outside the stored series",
        )

    before, after = ordered[before_i], ordered[after_i]
    if before.close <= 0.0 or after.close <= 0.0:
        return SplitCheck(
            eff, factor, SplitVerdict.INDETERMINATE,
            "non-positive price at the boundary",
            None, before.day, after.day,
        )

    gap = (after.day - before.day).days
    if gap > SPLIT_MAX_GAP_DAYS:
        return SplitCheck(
            eff, factor, SplitVerdict.INDETERMINATE,
            f"{gap}-day gap around the effective date",
            after.close / before.close, before.day, after.day,
        )

    # Another split landing inside the same bracket contaminates the ratio, so
    # neither of them can be judged from it.
    crowded = [
        s for s in others
        if s.effective_date != eff and before.day < s.effective_date <= after.day
    ]
    if crowded:
        return SplitCheck(
            eff, factor, SplitVerdict.INDETERMINATE,
            "another split falls inside the same bar bracket",
            after.close / before.close, before.day, after.day,
        )

    separation = abs(math.log(1.0 / factor))
    ratio = after.close / before.close
    if separation < SPLIT_MIN_SEPARATION:
        return SplitCheck(
            eff, factor, SplitVerdict.INDETERMINATE,
            f"factor {factor:g} is too near 1 to discriminate",
            ratio, before.day, after.day,
        )

    moved = math.log(ratio)
    d_adjusted = abs(moved)
    d_unadjusted = abs(moved - math.log(1.0 / factor))
    band = SPLIT_CLAIM_FRACTION * separation

    if d_adjusted <= band and d_adjusted < d_unadjusted:
        return SplitCheck(
            eff, factor, SplitVerdict.ADJUSTED,
            f"ratio {ratio:.4f} is consistent with an adjusted series",
            ratio, before.day, after.day,
        )
    if d_unadjusted <= band and d_unadjusted < d_adjusted:
        return SplitCheck(
            eff, factor, SplitVerdict.UNADJUSTED,
            f"ratio {ratio:.4f} matches 1/f = {1.0 / factor:.4f}",
            ratio, before.day, after.day,
        )
    return SplitCheck(
        eff, factor, SplitVerdict.INDETERMINATE,
        f"ratio {ratio:.4f} matches neither hypothesis",
        ratio, before.day, after.day,
    )


def check_splits(bars: Sequence[PriceBar], splits: Sequence[Split]) -> list[SplitCheck]:
    """Judge every split record against the series, oldest first."""
    distinct = _distinct_splits(splits)
    return [classify_split(bars, s, others=distinct) for s in distinct]


def reconcile_splits(
    bars: Sequence[PriceBar], splits: Sequence[Split]
) -> tuple[list[PriceBar], list[SplitCheck]]:
    """Rebase bars the vendor failed to adjust. Returns bars and every verdict.

    ONLY the splits judged `UNADJUSTED` enter the cumulative factor, and that is
    what makes several splits safe: a history the vendor adjusted for one split
    and not another is corrected for the second alone, and a fully adjusted
    history comes back untouched rather than divided by a product of ones.

    Order-independent by construction -- a bar's correction is a product over the
    splits effective after it, and multiplication commutes.

    Idempotent by construction -- this runs on the payload the vendor just sent,
    never on stored rows, so a second ingest of the same payload performs the
    same single correction and persists the same canonical result.
    """
    checks = check_splits(bars, splits)
    repairable = [
        Split(effective_date=c.effective_date, factor=c.factor)
        for c in checks
        if c.repairable
    ]
    if not repairable:
        return list(bars), checks

    out: list[PriceBar] = []
    for bar in bars:
        # The documented contract: divide by the product of the factors effective
        # strictly after this bar's day. `cumulative_split_factor` expresses the
        # same rule and a test asserts these two agree; it is not imported here
        # because `corporate_actions` imports from `normalize`, and this module is
        # upstream of both.
        cumulative = 1.0
        for split in repairable:
            if split.effective_date > bar.day:
                cumulative *= split.factor
        if cumulative == 1.0:
            out.append(bar)
            continue
        scale = 1.0 / cumulative
        rebased = PriceBar(
            day=bar.day,
            open=bar.open * scale,
            high=bar.high * scale,
            low=bar.low * scale,
            close=bar.close * scale,
            # Volume is NOT rescaled. Nothing in this system consumes bar volume
            # analytically -- `security.avg30_volume` comes from the vendor's
            # profile rather than from bars -- and the vendor documents no
            # convention for share counts across a split. Transforming it would
            # assert a convention that cannot be verified, for no consumer.
            volume=bar.volume,
            session=bar.session,
        )
        # Scaling by a positive constant is monotone, so the invariant survives
        # any well-formed input. Checked anyway: a violation here means the SOURCE
        # bar was malformed, and that is worth failing on rather than persisting.
        #
        # Since `repair_bars` removes inconsistent bars upstream, this no longer
        # fires on the ingest path; it remains for a caller that reconciles bars
        # nobody repaired. It raises the typed error so such a caller can report
        # it per security rather than crash -- the bare `ValueError` this used to
        # raise is what reached the builder as an HTTP 500.
        if ohlc_defect(rebased) is not None:
            raise BarIntegrityError(
                f"bar {bar.day} violates the OHLC invariant after rebasing; "
                f"the source bar is malformed ({ohlc_defect(bar) or 'rebased'})",
                day=bar.day,
            )
        out.append(rebased)
    return out, checks


# ------------------------------------------------------- reference-build gate
#
# The normalization reference universe converts every portfolio's raw components
# into percentiles, so a corrupted reference series would not produce a visibly
# wrong number -- it would silently move the yardstick every future score is read
# against. CLIP is the proof that a split can arrive unreconciled, and SHY is that
# universe's cash-equivalent anchor.
#
# So the gate is a REFUSAL, not a filter. Quietly dropping a suspect asset would
# build the artifact from a different universe than the one that was approved,
# which is the same class of error as dropping a holding from a portfolio and
# scoring the remainder.


@dataclass(frozen=True, slots=True)
class IntegrityFailure:
    """One reason a reference asset may not enter the artifact."""

    ticker: str
    reason: str
    check: SplitCheck | None = None


def unresolved_splits(bars: Sequence[PriceBar], splits: Sequence[Split]) -> list[SplitCheck]:
    """Splits this series cannot be reconciled against, in either direction.

    An `UNADJUSTED` verdict is NOT unresolved -- it is repairable, and
    `reconcile_splits` repairs it. Only `INDETERMINATE` leaves a series whose
    basis cannot be established.
    """
    return [c for c in check_splits(bars, splits) if c.blocks_analytics]


def reference_integrity_failures(
    series: Mapping[str, tuple[Sequence[PriceBar], Sequence[Split]]],
    required: Sequence[str],
    *,
    minimum_bars: int,
) -> list[IntegrityFailure]:
    """Every reason the reference artifact must not be built. Empty means proceed.

    Fails on a missing asset, on too little history, and on any split the
    reconciler could not resolve. It deliberately does not fail on an `UNADJUSTED`
    verdict: by the time a caller holds these bars they have been through
    `reconcile_splits`, so a repairable split is already repaired and its verdict
    is recorded in `data_quality_flag`.
    """
    failures: list[IntegrityFailure] = []
    for ticker in required:
        entry = series.get(ticker)
        if entry is None:
            failures.append(IntegrityFailure(ticker, "absent from the security master"))
            continue
        bars, splits = entry
        if len(bars) < minimum_bars:
            failures.append(
                IntegrityFailure(
                    ticker,
                    f"{len(bars)} bars, {minimum_bars} required",
                )
            )
        for check in unresolved_splits(bars, splits):
            failures.append(
                IntegrityFailure(
                    ticker,
                    f"unresolved split on {check.effective_date}: {check.detail}",
                    check,
                )
            )
    return failures

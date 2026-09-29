"""Whether a security currently distributes, reconciled across its sources.

Pure and I/O-free. Nothing here opens a connection, reads a store or calls a
vendor: it takes readings the delivery path has already resolved and returns a
verdict with the provenance to explain it.

**WHY THIS EXISTS.** Three sources can speak to the same question and they were
never compared. `security.has_dividend` is an Unusual Whales boolean captured
**once, at onboarding** -- `upsert_security` has one caller, `onboard_missing`
skips a ticker that already exists, and no refresh path touches it -- so it is
whatever the vendor said the day the ticker was first added, permanently. The
Bloomberg master's `DVD_FREQ` answers the same question, is re-read every time
an operator refreshes the workbook, and already reaches the delivery path. And
Ramos's own `corporate_action` history is the record of money that actually
moved.

Left unreconciled, a stale `True` beside a current Bloomberg `None` and an empty
payment history blocks a client's entire income total -- four figures absent on
a book whose income is genuinely zero.

**THE ORDER IS A FINANCIAL JUDGEMENT, NOT A PREFERENCE.**

1. **Actual distributions win.** Money that moved is stronger evidence than any
   classification, and a flag must never erase it. A source claiming non-payer
   against real payments is a disagreement to report, never a reason to zero a
   client's income.
2. **Bloomberg's current schedule decides when there are no payments.** It is
   re-read; the legacy flag is not.
3. **The legacy flag is the fallback**, for the securities Bloomberg does not
   cover -- a workspace's master holds its active models' universe and nothing
   else.

**WHAT IS DELIBERATELY NOT CONSULTED.** `DVD_SH_LAST` -- the last dividend per
share -- is **not** an input and must not become one. It is historical: a
security that paid once and stopped carries a non-zero last dividend forever, so
reading it as current status would classify every former payer as a payer. The
two fields have different temporal meanings and only one of them answers "does
this security distribute *now*". `next_pay_date` is excluded for the same
reason: it is the most recently *declared* pay date, not a forward schedule.

`test_distribution_status.py` asserts the absence of both from the signature.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from ramos.enrichment import etf
from ramos.enrichment import types as et


class DistributionStatus(str, Enum):
    """What this security does, as far as every source together can say."""

    #: It distributes. Either money moved, or a source names a live schedule.
    PAYER = "payer"
    #: It distributes nothing. A source stated so; this is a MEASUREMENT, and
    #: it is what makes a zero yield a zero rather than a gap.
    NON_PAYER = "non_payer"
    #: Nobody could say. NEVER a zero -- an unknown blocks, exactly as before.
    UNKNOWN = "unknown"


#: Bloomberg's own word for a security with no schedule at all.
NO_SCHEDULE = "None"

#: Every canonical word that names a real, live schedule. DERIVED from the
#: validator that produces them rather than retyped beside it: migration 012
#: records what a retyped parallel vocabulary costs -- four of twelve field
#: names wrong, every one silently rejected at write time.
SCHEDULES: frozenset[str] = et.CANONICAL_FREQUENCIES - {NO_SCHEDULE}


@dataclass(frozen=True, slots=True)
class DistributionResolution:
    """One security's resolved status, and why.

    `conflict` is empty when the sources agree. It is a developer and audit
    sentence, not a client one: the advisor sheet deliberately prints no
    provenance, and `pipeline.export` carries this onto the workbook's own
    `Export Details` tab where the rest of the provenance already lives.
    """

    status: DistributionStatus
    reason: str
    conflict: str = ""
    legacy_has_dividend: bool | None = None
    bloomberg_frequency_status: str | None = None
    bloomberg_frequency_value: str | None = None

    @property
    def conflicted(self) -> bool:
        return bool(self.conflict)

    @property
    def pays_nothing(self) -> bool:
        """Whether a zero contribution is a measurement for this security."""
        return self.status is DistributionStatus.NON_PAYER


def _bloomberg(
    frequency: Any, asset_type: str | None
) -> tuple[DistributionStatus, str]:
    """What the master's `DVD_FREQ` reading says, on its own.

    Only PROVEN states are interpreted. Unrecognised text is UNKNOWN rather
    than PAYER: `normalize_frequency` passes an unfamiliar word through
    unchanged precisely so provenance survives, so arbitrary text reaching here
    means "a schedule nobody has seen before", and inferring a live schedule
    from it would be reading a parse failure as a fact.
    """
    if frequency is None:
        # TRUE WHETHER THE FIELD IS ABSENT OR THE READ FAILED. `enriched` is
        # empty for every ticker when the enrichment read raised, so those two
        # arrive here identically -- and a reason naming a data finding for
        # what was a system failure is the defect this codebase calls an
        # absence whose stated reason is not the true reason. Saying only that
        # there is no reading covers both without asserting which.
        return (
            DistributionStatus.UNKNOWN,
            "the master has no reading for it on this run",
        )

    status = getattr(frequency, "status", None)

    if status is et.Status.UNAVAILABLE:
        # `#N/A Field Not Applicable` -- Bloomberg holds the field and this
        # security has none. `definitive_absence` is deliberately narrow, so
        # this is an answer rather than a failed lookup.
        #
        # `is_fund_candidate` rather than a set of two words, and the wider set
        # is the point: it includes `other`, which is what a security nothing
        # authoritative has typed carries. Migration 016 exists because a
        # missing vendor type was being read as a confident `equity`, and
        # writing `{"etf", "fund"}` here would reintroduce exactly that for the
        # funds that motivated the repair -- a confident "pays nothing" for a
        # fund whose type simply has not been confirmed yet.
        if etf.is_fund_candidate(asset_type):
            return (
                DistributionStatus.UNKNOWN,
                "the master reports no schedule, but what that means for a fund "
                "is not established here",
            )
        return (
            DistributionStatus.NON_PAYER,
            "the master states this security has no dividend schedule",
        )

    if status is None or not getattr(status, "quotable", False):
        return DistributionStatus.UNKNOWN, "the master's schedule could not be read"

    text = str(getattr(frequency, "value", "") or "").strip()
    if not text:
        return DistributionStatus.UNKNOWN, "the master's schedule is blank"

    try:
        canonical = et.normalize_frequency(text)
    except et.Rejected:
        return DistributionStatus.UNKNOWN, "the master's schedule could not be read"

    if canonical == NO_SCHEDULE:
        return (
            DistributionStatus.NON_PAYER,
            "the master reports no current dividend schedule",
        )
    if canonical in SCHEDULES:
        return DistributionStatus.PAYER, f"the master reports a {canonical} schedule"
    return (
        DistributionStatus.UNKNOWN,
        "the master reports a schedule this system does not recognise",
    )


def resolve(
    *,
    payments: int,
    legacy_has_dividend: bool | None,
    frequency: et.Value | None = None,
    asset_type: str | None = None,
) -> DistributionResolution:
    """One security's distribution status, from every source that can speak.

    `payments` is the count of real distributions over the income engine's own
    trailing window -- money that moved, not a flag.

    `frequency` is the resolved `enrichment.Value` for `DIVIDEND_FREQUENCY`, or
    `None` where the master holds none. It arrives already resolved by the
    delivery path, so this function neither chooses a store nor knows one
    exists.

    THERE IS NO `last_dividend` PARAMETER AND THERE MUST NOT BE. See the module
    docstring: a non-zero last dividend is a fact about the past.
    """
    bb_status, bb_reason = _bloomberg(frequency, asset_type)
    bb_value = None if frequency is None else getattr(frequency, "value", None)
    bb_state = (
        None
        if frequency is None
        else getattr(getattr(frequency, "status", None), "value", None)
    )

    def built(
        status: DistributionStatus, reason: str, conflict: str = ""
    ) -> DistributionResolution:
        return DistributionResolution(
            status=status,
            reason=reason,
            conflict=conflict,
            legacy_has_dividend=legacy_has_dividend,
            bloomberg_frequency_status=bb_state,
            bloomberg_frequency_value=None if bb_value is None else str(bb_value),
        )

    # 1. MONEY THAT MOVED OUTRANKS EVERY CLASSIFICATION.
    if payments > 0:
        conflict = ""
        if legacy_has_dividend is False:
            # The stale flag against money that demonstrably moved. Reported
            # for the same reason as the Bloomberg disagreement below: the
            # figure is right either way, and the system should not be the last
            # to know that a stored classification is wrong.
            conflict = (
                f"{payments} distribution(s) are recorded over the window while "
                "the vendor flag captured when this security was first added "
                "reports that it pays nothing"
            )
        if bb_status is DistributionStatus.NON_PAYER:
            # Reported, never acted on. Zeroing here would delete income a
            # client actually received because a reference field disagrees.
            conflict = (
                f"{payments} distribution(s) are recorded over the window while "
                "the master reports no schedule; the recorded distributions are "
                "used and the disagreement is not resolved here"
            )
        return built(
            DistributionStatus.PAYER,
            f"{payments} distribution(s) recorded over the window",
            conflict,
        )

    # 2. NO MONEY MOVED. The master's CURRENT reading decides, where it has one.
    if bb_status is not DistributionStatus.UNKNOWN:
        conflict = ""
        if bb_status is DistributionStatus.NON_PAYER and legacy_has_dividend is True:
            conflict = (
                "the vendor flag captured when this security was first added "
                "reports that it pays; the master reports no current schedule "
                "and no distributions are recorded"
            )
        elif bb_status is DistributionStatus.PAYER and legacy_has_dividend is False:
            conflict = (
                "the vendor flag captured when this security was first added "
                "reports that it pays nothing, and the master names a schedule"
            )
        return built(bb_status, bb_reason, conflict)

    # 3. THE MASTER CANNOT ANSWER. The legacy flag is the fallback, which is
    #    exactly the behaviour every security had before this existed.
    if legacy_has_dividend is False:
        return built(
            DistributionStatus.NON_PAYER,
            "the vendor states this security pays nothing",
        )
    if legacy_has_dividend is True:
        return built(
            DistributionStatus.PAYER,
            "the vendor states this security pays",
        )
    return built(
        DistributionStatus.UNKNOWN,
        "no source states whether this security distributes",
    )

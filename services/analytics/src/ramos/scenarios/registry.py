"""The shipped historical scenarios, and why each window is what it is.

**Every date here was measured, not remembered.** The boundaries come from the
stored SPY closes in this project's own spine, located by finding the maximum and
minimum close inside a generous search range and reading off the days. The
alternative — typing in the dates everyone quotes — would have let a scenario's
boundaries be set by folklore while the result claimed to be measured, and the
brief is explicit (§6) that frontend prose must not define scenario boundaries.

**Windows are the decline phase: peak to trough.** That is the standard way these
events are dated, and it is a *documented event definition* rather than outcome
mining (§63). The consequence is stated on every window: the recovery falls
outside it, and `recovery_note` says when the level was regained so a reader is
never left to infer that a −56% replay is the whole story. One window,
`covid_round_trip_2020`, deliberately spans peak to full recovery, both because
the round trip is the more useful question for a fast event and because it is the
only shipped window in which recovery-inside-the-window can be exercised at all.

**What is deliberately absent.** The dot-com collapse, 1987 and the 1998 LTCM
episode are not here. This project's price vendor reaches back roughly twenty
years — the spine starts 2006-08-17 — so those events cannot be replayed from
measured data, and offering them would mean either fabricating history or
quietly substituting a model for it. They are a data gap, recorded in
`docs/uw-api-findings.md`, not a scenario the registry chose to omit.

Bumping any window's dates or adding a scenario is a change of meaning and takes
`REGISTRY_VERSION` with it, because the dates are the scenario's mathematical
identity and the name is only a label.
"""

from __future__ import annotations

from datetime import date

from ramos.scenarios.types import (
    REGISTRY_VERSION,
    HistoricalWindow,
    PropagationModel,
    ScenarioDefinition,
    ScenarioKind,
)

#: The earliest session in this project's price spine. Anything before it is
#: unmeasurable here, and a window that reached past it would be describing a
#: shorter period than it claimed.
SPINE_FLOOR = date(2006, 8, 17)


HISTORICAL_WINDOWS: tuple[HistoricalWindow, ...] = (
    HistoricalWindow(
        key="gfc_2008",
        name="Global financial crisis",
        start=date(2007, 10, 9),
        end=date(2009, 3, 9),
        rationale=(
            "The S&P 500's own peak and trough in this project's stored history: "
            "SPY closed at 156.48 on 9 October 2007 and at 68.11 on 9 March 2009, "
            "a fall of 56.5% over 357 sessions. Both dates were located by reading "
            "the stored closes rather than by quoting the conventional ones."
        ),
        description=(
            "The long decline through the credit crisis. Nearly a year and a half "
            "of falling, which is a different kind of stress from a fast crash: "
            "there was time to sell at every level on the way down."
        ),
        recovery_note=(
            "The level was not regained until 14 March 2013, four years beyond the "
            "end of this window."
        ),
    ),
    HistoricalWindow(
        key="covid_crash_2020",
        name="COVID crash",
        start=date(2020, 2, 19),
        end=date(2020, 3, 23),
        rationale=(
            "SPY's peak close of 338.34 on 19 February 2020 to its trough of 222.95 "
            "on 23 March, a fall of 34.1% in 24 sessions — the fastest decline of "
            "that size in the stored history."
        ),
        description=(
            "A month. The value of replaying this one is not the depth but the "
            "speed: there was no orderly opportunity to act between the two dates."
        ),
        recovery_note=(
            "The level was regained on 18 August 2020, about five months after the "
            "trough and outside this window. See the round-trip scenario for the "
            "whole shape."
        ),
    ),
    HistoricalWindow(
        key="covid_round_trip_2020",
        name="COVID crash and recovery",
        start=date(2020, 2, 19),
        end=date(2020, 8, 18),
        rationale=(
            "The same peak, extended to 18 August 2020 — the first session on which "
            "SPY closed back at or above its pre-crash level. The end date is the "
            "recovery itself rather than a round number of months."
        ),
        description=(
            "The full round trip. A portfolio's terminal return over this window is "
            "close to zero almost by construction; what it shows is the path — how "
            "far down, and how differently holdings came back."
        ),
        recovery_note="Recovery falls inside this window, which is the point of it.",
    ),
    HistoricalWindow(
        key="inflation_rates_2022",
        name="2022 rate repricing",
        start=date(2022, 1, 3),
        end=date(2022, 10, 12),
        rationale=(
            "SPY's peak close of 477.71 on 3 January 2022 — the first session of the "
            "year, which is coincidence rather than design — to its trough of 356.56 "
            "on 12 October, a fall of 25.4% over 196 sessions."
        ),
        description=(
            "A decline driven by rates rather than by credit or by a shock, which "
            "is why long-duration growth fell much further than the index. This is "
            "an equity replay through a rate-driven period: it measures what "
            "happened, and it is not a model of rate sensitivity."
        ),
        recovery_note=(
            "The level was regained on 19 January 2024, well outside this window."
        ),
    ),
)



#: **Recent market windows, and why they exist.**
#:
#: The four windows above are the canonical dislocations and are unchanged. They
#: are also unusable for a book of recently-listed funds: measured on this
#: deployment, MODEL 1 has 28% gross coverage over each of them and MODEL 2 has
#: 36%, against the 50% floor, because CLIP listed in June 2023, NVDY in May 2023
#: and the three EGG funds in December 2024. The engine correctly refuses all
#: eight combinations. That is an honest limitation of the holdings, not of the
#: engine, and **nothing here weakens the floor, proxies a missing history or
#: substitutes an index for a holding that had not listed.**
#:
#: So these four are added *alongside* the canonical ones. Every date below was
#: located the same way the 2008 window's was -- by reading this project's own
#: stored closes for SPY, QQQ and IWM and taking a real peak and a real trough.
#: None is invented, none is rounded to a month boundary, and each one's lead
#: index is named because the same market event has a different depth in each.
#:
#: Both models replay at **100% gross coverage** over all four, verified through
#: `pipeline.scenarios.replay` rather than asserted.
RECENT_WINDOWS: tuple[HistoricalWindow, ...] = (
    HistoricalWindow(
        key="smallcap_pullback_2025",
        name="Small-cap pullback and recovery",
        category="recent",
        start=date(2025, 10, 15),
        end=date(2025, 12, 4),
        rationale=(
            "IWM's own peak, trough and recovery in this project's stored history: "
            "it closed at 250.33 on 15 October 2025, fell to 229.11 on 20 November "
            "(-8.48%) and first closed back above the peak on 4 December at 251.82. "
            "The decline was concentrated in small caps -- SPY fell 5.07% over its "
            "own peak-to-trough and the Nasdaq 100 less still -- so the window is "
            "named for the index that actually moved."
        ),
        description=(
            "A short, shallow, fully recovered pullback led by smaller companies. "
            "Useful precisely because it is mild: it shows how much of a book's "
            "movement is small-cap beta rather than a crisis response."
        ),
        recovery_note=(
            "Recovery falls inside this window, measured on IWM's own closes."
        ),
    ),
    HistoricalWindow(
        key="tech_decline_2026",
        name="Technology-led decline",
        category="recent",
        start=date(2025, 10, 29),
        end=date(2026, 3, 30),
        rationale=(
            "The deepest decline in this project's recent stored history, and it "
            "was a technology decline: QQQ closed at 635.77 on 29 October 2025 and "
            "at 558.28 on 30 March 2026, a fall of 12.19% over 103 sessions. The "
            "same five months cost SPY 8.06% and IWM only 2.93%, which is the point "
            "of replaying it -- the spread between the three is the scenario."
        ),
        description=(
            "Five months of falling, concentrated in large-cap technology. Long "
            "enough that there was time to sell at every level, and uneven enough "
            "that a book's exposure to one sector shows up plainly."
        ),
        recovery_note=(
            "The Nasdaq 100 regained the level on 15 April 2026, sixteen sessions "
            "beyond the end of this window. Technology decline and recovery is "
            "the same decline with the recovery included."
        ),
    ),
    HistoricalWindow(
        key="tech_recovery_2026",
        name="Technology decline and recovery",
        category="recent",
        start=date(2025, 10, 29),
        end=date(2026, 4, 15),
        rationale=(
            "The same start as the technology-led decline -- QQQ's peak at 635.77 on 29 "
            "October 2025 -- carried to 15 April 2026, the first session on which "
            "it closed back above that level at 637.40. 114 sessions. The pair "
            "exists for the same reason the two COVID windows do: the fall and the "
            "round trip are different questions, and a book that fell less does not "
            "always recover faster."
        ),
        description=(
            "The technology decline with its recovery included. Read beside the "
            "decline on its own: the difference between the two is what the "
            "rebound was worth to this composition."
        ),
        recovery_note=(
            "Recovery falls inside this window, measured on the Nasdaq 100's own "
            "closes."
        ),
    ),
    HistoricalWindow(
        key="summer_tech_2026",
        name="Summer technology selloff",
        category="recent",
        start=date(2026, 6, 2),
        end=date(2026, 7, 29),
        rationale=(
            "QQQ's most recent completed decline in stored history: 746.16 on 2 "
            "June 2026 down to 661.73 on 29 July, a fall of 11.32% over 39 "
            "sessions. Sharper than the winter decline and far more concentrated -- "
            "SPY fell 3.96% and IWM 1.06% over the same window."
        ),
        description=(
            "A fast, narrow selloff. The most recent stress in this project's data, "
            "and the one whose composition most resembles the market a current "
            "book is actually exposed to."
        ),
        recovery_note=(
            "The level had not been regained by the end of this window. No recovery "
            "date is claimed."
        ),
    ),
)


#: Every shipped window, canonical first. `HISTORICAL_WINDOWS` is deliberately
#: left holding exactly the four it always held, so nothing that reads it by name
#: sees a different set than it did before.
ALL_WINDOWS: tuple[HistoricalWindow, ...] = HISTORICAL_WINDOWS + RECENT_WINDOWS


def historical_scenarios() -> tuple[ScenarioDefinition, ...]:
    """The shipped historical replays, as scenario definitions."""
    return tuple(
        ScenarioDefinition(
            key=w.key,
            name=w.name,
            kind=ScenarioKind.HISTORICAL_REPLAY,
            description=w.description,
            window=w,
            propagation=PropagationModel.NONE,
            version=REGISTRY_VERSION,
            is_system=True,
        )
        for w in ALL_WINDOWS
    )


def window(key: str) -> HistoricalWindow | None:
    """One shipped window by key, or `None`."""
    return next((w for w in ALL_WINDOWS if w.key == key), None)


def scenario(key: str) -> ScenarioDefinition | None:
    """One shipped scenario by key, or `None`."""
    return next((s for s in historical_scenarios() if s.key == key), None)


def definition() -> dict[str, object]:
    """The registry as data, for the API and the screen."""
    return {
        "registry_version": REGISTRY_VERSION,
        "spine_floor": SPINE_FLOOR.isoformat(),
        "unavailable_events": [
            {
                "name": "Dot-com collapse (2000-2002)",
                "reason": (
                    "The price history this project holds begins in August 2006, so "
                    "this period cannot be replayed from measured data."
                ),
            },
            {
                "name": "1987 and the 1998 LTCM episode",
                "reason": (
                    "Both fall decades before the earliest stored session. Offering "
                    "them would mean modelling history rather than replaying it."
                ),
            },
        ],
        "scenarios": [s.as_dict() for s in historical_scenarios()],
    }

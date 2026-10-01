"""Score a risk questionnaire and find the model it points at. Nothing is saved.

**This module writes nothing, and that is the feature rather than an omission.**
It issues one SELECT and returns a frozen value. There is no INSERT anywhere
below, no client record, no stored answer set, no stored score -- the advisor's
questionnaire exists for the length of one request and then does not exist. The
screen says so to the reader; `test_risk_profile_boundary.py` says so to the
suite by counting rows either side of a completed questionnaire.

A NAME IS READ HERE, AND THAT IS NOT THE THING RC15 DELETED.

RC15 removed `model_for_name` under the heading "a name is not a risk
assessment", and `test_risk_range.py` asserts no code path reads a portfolio's
name to reach a SCORE. This module reads names, so the distinction has to be
stated rather than left for somebody to trip over.

What RC15 deleted turned a name into a *figure about a book*: a portfolio called
"Model 3" was given the risk score 19, which is an assertion about that
portfolio's risk that nobody measured. What happens here is the opposite
direction and carries no figure at all. The score is already final before any
name is looked at -- it came from eight answers through `modelscale` -- and the
name is used only to find which row in this workspace to LINK to. A wrong match
sends an advisor to the wrong screen, where every number is still that
portfolio's own; it cannot mislabel a portfolio's risk, because nothing is
written and no score is attached to anything.

The resolver also fails closed where RC15's resolver guessed: no match and
several matches are both refusals, and `MODEL 3-ALT` is not `MODEL 3`.

Two things it deliberately does not do.

**It does not score.** `rcgquestions.parse_answers` validates and
`modelscale.questionnaire_score` adds up, exactly as they do for every other
caller. This module hands the first's output to the second and keeps no opinion
of its own about what an answer is worth.

**It does not guess at a model.** `resolve` fails closed in both directions: no
match and several matches are both an absence, with the count carried so the
screen can tell a missing model from a misconfigured workspace. A resolver that
picked the first of two would send an advisor to a portfolio chosen by
`ORDER BY updated_at DESC`, which is not a choice.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from ramos.alignment import modelscale, rcgquestions
from ramos.db import portfolios as portfolio_store


class Availability(str, Enum):
    """Whether the suggested model can actually be opened in this workspace."""

    #: Exactly one active, unarchived portfolio carries an accepted name.
    RESOLVED = "resolved"
    #: None does. The suggestion stands; the link does not.
    ABSENT = "absent"
    #: Several do. Refused rather than picked between.
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True, slots=True)
class ModelLink:
    """Where the suggested model lives, or why it cannot be reached."""

    model: modelscale.Model
    availability: Availability
    #: Set only when RESOLVED. There is no field a half-resolved id could sit in.
    portfolio_id: str | None = None
    #: How many active portfolios carried an accepted name. 0, 1, or more.
    matches: int = 0

    @property
    def resolved(self) -> bool:
        return self.availability is Availability.RESOLVED

    @property
    def href(self) -> str | None:
        """The model's own screen, or None. Never a fabricated path."""
        return f"/models/{self.portfolio_id}" if self.resolved else None


@dataclass(frozen=True, slots=True)
class Assessment:
    """One questionnaire, scored. Not a record of anything -- nothing stores it."""

    total: int
    model: modelscale.Model
    link: ModelLink

    @property
    def profile(self) -> str:
        return self.model.profile

    @property
    def band(self) -> str:
        """The band as the source document prints it, with an en dash."""
        return f"{self.model.low}–{self.model.high}"


def resolve(conn: Any, model: modelscale.Model) -> ModelLink:
    """Find the one active portfolio that IS this model, in this workspace.

    **Tenant safety is inherited rather than re-stated.** The query is
    `db.portfolios.list_portfolios`, whose rows are already filtered by the
    row-level policy on `portfolio` keyed on the connection's tenant scope. A
    portfolio in another workspace is not merely skipped here -- it is not in the
    result set at all, which is a stronger guarantee than a predicate this module
    could remember to write.

    Matching is exact equality against `accepted_portfolio_names`, so `MODEL
    1-ALT` cannot answer for `MODEL 1`. Archived and draft portfolios are
    excluded at the query: a draft is not something to send an advisor to in
    front of a prospective client.
    """
    rows = portfolio_store.list_portfolios(
        conn, None, include_archived=False, status="active"
    )
    # Through `model_for_portfolio_name`, so the name rule has exactly one
    # implementation. Comparing against `accepted_portfolio_names` here as well
    # would be a second copy of the matcher, and the two would eventually
    # disagree about an edge the tests only cover on one of them.
    hits = [
        row
        for row in rows
        if rcgquestions.model_for_portfolio_name(row.get("name") or "") is model
    ]
    if len(hits) == 1:
        return ModelLink(
            model=model,
            availability=Availability.RESOLVED,
            portfolio_id=str(hits[0]["id"]),
            matches=1,
        )
    if not hits:
        return ModelLink(model=model, availability=Availability.ABSENT, matches=0)
    return ModelLink(
        model=model, availability=Availability.AMBIGUOUS, matches=len(hits)
    )


def assess(conn: Any, answers: Mapping[str, str]) -> Assessment:
    """Validated answers to a score, a band and a link. Raises on a bad set.

    The caller passes the submitted option ids. It does not pass a score, and
    there is no parameter it could pass one through: the browser's arithmetic is
    not an input to this function, so a request claiming `score=32` changes
    nothing about what comes back.
    """
    total = rcgquestions.score(answers)
    model = rcgquestions.suggest(total)
    return Assessment(total=total, model=model, link=resolve(conn, model))

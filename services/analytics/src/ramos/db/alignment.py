"""Questionnaire responses: the one thing Phase 5 persists.

The Phase 0 schema declared `risk_profile` for exactly this, with a comment saying so
— *"Investor risk tolerance (Phase 5). Present now so the alignment loop that the
brief was missing has somewhere to live."* No DDL is added; this is the writer it was
waiting for.

**Only the answers are stored.** Everything else Phase 5 produces — the tolerance
score, the portfolio score, the alignment — is a pure function of the answers, the
portfolio version, and the model versions, all of which are either stored elsewhere
or stamped in code. Persisting a derived score as well would create a second thing to
keep correct and a way for the two to disagree, and §30 of the brief prefers on-demand
calculation where reproducibility survives it. It does here: keep the answers and the
portfolio version and any historical assessment can be rebuilt exactly.

`tolerance_score` **is** written, but as a record of what the model said at save time
rather than as the source of truth. It is never read back for scoring — it exists so
that a later model change is detectable by comparing the stored figure against a fresh
computation, which is the only way to notice that a stored assessment has quietly
stopped matching the code.

Append-only, which is how the versioning works
---------------------------------------------------------------------------
Every save inserts a new row. Nothing is updated and nothing is deleted, so a response
set's identity is simply its row id and the history of what an investor answered — and
when — survives. An assessment pinned to a response-set id remains reproducible even
after the investor changes their mind, which is precisely what §26 requires and what an
`UPDATE` would destroy.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

log = logging.getLogger(__name__)

#: What `risk_profile.subject_type` accepts, per its own CHECK constraint. Phase 5
#: only ever writes `user`: `client` and `household` exist in the schema but have no
#: route, no store and no UI, and both are gated behind the authentication work in
#: Phase 8. The column is left able to carry them so that phase does not need a
#: migration.
SUBJECT_TYPES = ("user", "client", "household")
DEFAULT_SUBJECT_TYPE = "user"


@dataclass(frozen=True, slots=True)
class StoredResponses:
    """One saved response set, as it came out of the database."""

    id: str
    subject_type: str
    subject_id: str
    questionnaire_version: str
    answers: dict[str, str]
    #: What the model scored these answers at when they were saved. Kept for drift
    #: detection, never used as an input.
    tolerance_score_at_save: float | None
    computed_at: datetime | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "subject_type": self.subject_type,
            "subject_id": self.subject_id,
            "questionnaire_version": self.questionnaire_version,
            "answers": dict(self.answers),
            "tolerance_score_at_save": self.tolerance_score_at_save,
            "computed_at": (
                self.computed_at.isoformat() if self.computed_at else None
            ),
        }


def save_responses(
    conn: Any,
    *,
    subject_id: UUID | str,
    questionnaire_version: str,
    answers: dict[str, str],
    tolerance_score: float | None = None,
    subject_type: str = DEFAULT_SUBJECT_TYPE,
) -> str:
    """Insert a new response set and return its id.

    Refuses a subject type the schema's own CHECK constraint would reject, rather
    than letting the database raise — the error message is then about the value
    rather than about a constraint name.

    **`answers` is not validated here, deliberately.** Checking it against the
    questionnaire would mean this module importing the scoring domain, which is the
    dependency this layer exists to avoid; `pipeline.alignment.save_questionnaire` is
    the validating entry point and the only one the API uses. A caller reaching past
    it — a script, a future admin tool — can write an arbitrary object, so the read
    side is built to fail safe rather than to trust: `_row_to_responses` coerces keys
    and values to strings, and `parse_responses` then classifies anything the current
    questionnaire does not recognise as an unreadable answer, which withholds the
    score entirely rather than scoring whatever happened to match.

    Worth being explicit that this is a fail-safe, not a guarantee of validity: rows
    written past the pipeline are readable, not meaningful.
    """
    if subject_type not in SUBJECT_TYPES:
        raise ValueError(
            f"{subject_type!r} is not a subject a risk profile can attach to; "
            f"expected one of {', '.join(SUBJECT_TYPES)}"
        )

    row = conn.execute(
        """
        INSERT INTO risk_profile (
            subject_type, subject_id, questionnaire_version, responses,
            tolerance_score
        )
        VALUES (%s, %s, %s, %s::jsonb, %s)
        RETURNING id
        """,
        (
            subject_type,
            str(subject_id),
            questionnaire_version,
            json.dumps(answers, sort_keys=True),
            tolerance_score,
        ),
    ).fetchone()
    return str(row[0])


def latest_responses(
    conn: Any,
    *,
    subject_id: UUID | str,
    subject_type: str = DEFAULT_SUBJECT_TYPE,
) -> StoredResponses | None:
    """The most recent response set for a subject, or `None` if never answered.

    `None` means "this investor has not answered", which is not the same as "this
    investor has no risk tolerance" — the scoring layer is written to keep those
    apart and this is where the distinction starts.
    """
    row = conn.execute(
        """
        SELECT id, subject_type, subject_id, questionnaire_version, responses,
               tolerance_score, computed_at
        FROM risk_profile
        WHERE subject_type = %s AND subject_id = %s
        ORDER BY computed_at DESC, id DESC
        LIMIT 1
        """,
        (subject_type, str(subject_id)),
    ).fetchone()
    return _row_to_responses(row) if row is not None else None


def responses_by_id(
    conn: Any,
    response_id: UUID | str,
    *,
    subject_id: UUID | str | None = None,
    subject_type: str | None = None,
) -> StoredResponses | None:
    """One specific response set, for reproducing a historical assessment.

    `subject_id`/`subject_type` scope the lookup when the caller knows whose answers
    it expects. A row-level accessor keyed on nothing but a primary key has no notion
    of ownership, which pushes the check onto every call site — and the call sites
    reachable from `/api/alignment?response=<uuid>` did not make it. Passing the
    expected owner turns a cross-subject id into "not found" here, rather than into a
    payload labelled with one investor and scored from another's answers.
    """
    clauses = ["id = %s"]
    params: list[Any] = [str(response_id)]
    if subject_id is not None:
        clauses.append("subject_id = %s")
        params.append(str(subject_id))
    if subject_type is not None:
        clauses.append("subject_type = %s")
        params.append(subject_type)

    row = conn.execute(
        f"""
        SELECT id, subject_type, subject_id, questionnaire_version, responses,
               tolerance_score, computed_at
        FROM risk_profile
        WHERE {" AND ".join(clauses)}
        """,
        tuple(params),
    ).fetchone()
    return _row_to_responses(row) if row is not None else None


def response_history(
    conn: Any,
    *,
    subject_id: UUID | str,
    subject_type: str = DEFAULT_SUBJECT_TYPE,
    limit: int = 20,
) -> list[StoredResponses]:
    """Every response set for a subject, newest first.

    The screen shows this so an investor's answers can be reviewed rather than only
    their current score — an assessment nobody can look behind is one nobody can
    disagree with.
    """
    rows = conn.execute(
        """
        SELECT id, subject_type, subject_id, questionnaire_version, responses,
               tolerance_score, computed_at
        FROM risk_profile
        WHERE subject_type = %s AND subject_id = %s
        ORDER BY computed_at DESC, id DESC
        LIMIT %s
        """,
        (subject_type, str(subject_id), limit),
    ).fetchall()
    return [r for r in (_row_to_responses(row) for row in rows) if r is not None]


def _row_to_responses(row: Any) -> StoredResponses | None:
    if row is None:
        return None
    raw = row[4]
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            log.error("risk_profile %s holds unreadable responses", row[0])
            raw = {}
    if not isinstance(raw, dict):
        log.error("risk_profile %s holds responses that are not an object", row[0])
        raw = {}

    # Coerced to strings on the way out. A `jsonb` column will hand back whatever was
    # put in, and an answer that arrived as a number would then fail an option lookup
    # for a reason that had nothing to do with the answer.
    answers = {str(k): str(v) for k, v in raw.items()}

    return StoredResponses(
        id=str(row[0]),
        subject_type=str(row[1]),
        subject_id=str(row[2]),
        questionnaire_version=str(row[3]),
        answers=answers,
        tolerance_score_at_save=float(row[5]) if row[5] is not None else None,
        computed_at=row[6],
    )

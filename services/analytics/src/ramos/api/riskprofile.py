"""The stateless RCG risk questionnaire: eight questions, a score, a model.

**Nothing here is saved, and the screen says so where a reader will see it.**
There is no client record, no name field, no identifier of any kind, and no row
written anywhere. An advisor sits with a prospective client, answers eight
questions, and is shown which RCG model the score lands in with a link to that
model's existing screen. Close the tab and the questionnaire is gone.

THE FLOW IS A POST, AND THAT IS A PRIVACY DECISION RATHER THAN A STYLE ONE.

One question is shown at a time, and the answers already given travel forward in
hidden fields. They travel in the POST *body* rather than in a query string
because a query string is written into access logs, and a server log containing
somebody's eight answers is exactly the persistence this feature exists not to
have. For the same reason there is no redirect-after-post here, which is this
application's usual pattern: a redirect would have to carry the answers in the
URL to survive, and the thing being protected is the URL.

The cost of that choice, stated: a browser reload on the result page re-posts.
It is idempotent -- the request computes a score and writes nothing -- so the
worst case is the same answer rendered twice.

WHAT THE BROWSER IS NOT TRUSTED WITH.

It submits option ids. It does not submit a score, and this module reads none:
`_answers` builds its dictionary by walking the questionnaire's own question
ids, so a field named `score`, `model` or `total` is not ignored by a check that
could be forgotten -- it is never looked at. The score is computed server-side
from the ids, by `modelscale`, every time.
"""

from __future__ import annotations

from typing import Any, Mapping

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from ramos.alignment import rcgquestions as rq
from ramos.api import design as d
from ramos.api.design import esc
from ramos.db.engine import session
from ramos.pipeline import riskprofile

router = APIRouter(tags=["risk-profile"])

TITLE = "Risk Profile Questionnaire"

#: The one sentence that has to be true and has to be read. It sits under the
#: heading on every step and again on the result, because a reader who arrives
#: at the result from a colleague's screen has not seen step 1.
NO_RECORD = (
    "No client information is collected and no answers are saved. "
    "This questionnaire creates no client record."
)

FIRST_STEP = 1
LAST_STEP = len(rq.QUESTIONS)


def _step(raw: object) -> int:
    """A step number from the form, clamped into the questionnaire.

    A non-integer or an out-of-range value becomes the first step rather than
    raising: the step is navigation state, not an answer, and the honest
    response to a mangled one is to show the questionnaire from the top.
    """
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        return FIRST_STEP
    return max(FIRST_STEP, min(LAST_STEP, value))


def _answers(form: Any) -> dict[str, str]:
    """The submitted option ids, read by question id and nothing else.

    **Built by walking `rq.QUESTIONS`, not by copying the form.** That is what
    keeps a submitted `score=32` out of the domain: there is no key in the result
    that did not come from the questionnaire's own list, so tampering with the
    arithmetic is not something this screen has to detect.

    A question appearing twice in one submission is dropped rather than resolved.
    It cannot happen through the rendered form -- the current question's radio and
    the carried hidden fields are disjoint by construction -- so two values mean
    a hand-built request, and picking one of them would be choosing an answer on
    the client's behalf.
    """
    multi = hasattr(form, "getlist")
    answers: dict[str, str] = {}
    for question in rq.QUESTIONS:
        if multi:
            values = [v for v in form.getlist(question.id) if str(v).strip()]
        else:
            single = form.get(question.id)
            values = [single] if single and str(single).strip() else []
        if len(values) != 1:
            continue
        # Validated HERE as well as in `parse_answers`, so an id that is not an
        # option never counts as an answer. Without this a bogus value satisfied
        # "this question has been answered", the progress line counted it, the
        # reader walked to the end, and the refusal arrived eight steps later.
        chosen = str(values[0]).strip()
        if question.option(chosen) is not None:
            answers[question.id] = chosen
    return answers


def _progress(step: int, answers: Mapping[str, str]) -> str:
    """Eight steps, numbered, with each one's real state named for a reader.

    **`done` is read off the answers, not off the step number**, and that is a
    correction rather than a detail. Deriving it from `number < step` made Back
    lie: walking to question 5 and stepping back to 3 left 4 and 5 announced as
    "not yet reached" while their answers were sitting in the hidden fields and
    the sentence above said four were answered. The page contradicted itself,
    and the spoken version contradicted it in the same place.

    State is never carried by colour alone: every pip is its own numeral, each
    one says what it is in a visually-hidden phrase, and the sentence before the
    list states the position outright for anyone who does not see the row.
    """
    pips = ""
    for question in rq.QUESTIONS:
        answered_here = question.id in answers
        if question.number == step:
            state = "now"
            label = f"Question {question.number}, current"
            if answered_here:
                label += ", answered"
        elif answered_here:
            state, label = "done", f"Question {question.number}, answered"
        else:
            state, label = "todo", f"Question {question.number}, not answered"
        current = ' aria-current="step"' if question.number == step else ""
        pips += (
            f'<li class="rp-pip" data-state="{state}"{current}>'
            f'<span class="u-sr">{esc(label)}</span>'
            f'<span aria-hidden="true">{question.number}</span></li>'
        )
    return (
        f'<p class="rp-count">Question {step} of {LAST_STEP}'
        f"<span class='u-sr'>. {len(answers)} of {LAST_STEP} answered.</span></p>"
        # `role="list"` restores list semantics that `list-style: none` removes
        # in Safari with VoiceOver, where the eight items would otherwise lose
        # their structure entirely.
        f'<ol class="rp-pips" role="list" aria-label="Questionnaire progress">'
        f"{pips}</ol>"
    )


def _question_form(
    step: int, answers: Mapping[str, str], *, error: str = ""
) -> str:
    """One question, the carried answers, and the two controls."""
    question = rq.QUESTIONS[step - 1]
    chosen = answers.get(question.id)

    options = ""
    for option in question.options:
        checked = " checked" if chosen == option.id else ""
        options += (
            '<label class="qopt">'
            f'<input type="radio" name="{esc(question.id)}" '
            f'value="{esc(option.id)}"{checked} required>'
            f'<span class="qopt-t">{esc(option.text)}</span>'
            "</label>"
        )

    # Every answer EXCEPT this question's. The current question is represented by
    # its radios; emitting a hidden field for it as well would post the name
    # twice and `_answers` would then refuse the pair.
    carried = "".join(
        f'<input type="hidden" name="{esc(qid)}" value="{esc(value)}">'
        for qid, value in answers.items()
        if qid != question.id
    )

    # The refusal carries `autofocus` and is focusable, which is what actually
    # gets it announced. `role="alert"` is a live region, and a live region that
    # is already in the document when it loads is read inconsistently or not at
    # all -- which is precisely the case here, because every step is a fresh
    # document. Focusing it is the mechanism that does not depend on JavaScript.
    alert_id = f"rp-error-{question.id}"
    alert = (
        f'<div id="{alert_id}" class="callout warn rp-error" role="alert" '
        f'tabindex="-1" autofocus>{d.icon("alert")}'
        f'<div class="body">{esc(error)}</div></div>'
        if error
        else ""
    )
    described = f' aria-describedby="{alert_id}"' if error else ""
    invalid = ' aria-invalid="true"' if error else ""

    # **Continue is first in the DOM, and that is the fix for a real defect.**
    # Implicit submission -- pressing Enter with a radio focused, which is how a
    # keyboard user confirms an answer -- fires the form's FIRST submit button.
    # With Back first that silently went backwards and dropped the answer just
    # given, on every step but the first. The visual order is restored by
    # `.rp-back { order: -1 }`, because changing only the CSS would have left
    # the DOM order deciding the default.
    #
    # `formnovalidate` on Back is the second half: the radios are `required`, so
    # without it the browser refused to go back until the current question was
    # answered -- trapping a reader who stepped forward by mistake.
    back = (
        '<button class="btn rp-back" type="submit" name="action" value="back" '
        "formnovalidate>Back</button>"
        if step > FIRST_STEP
        else ""
    )
    forward = "See the suggested model" if step == LAST_STEP else "Continue"

    return (
        '<form method="post" action="/risk-profile" class="rp-form">'
        f'<input type="hidden" name="step" value="{step}">'
        f"{carried}"
        f"{alert}"
        f'<fieldset class="qset"{described}{invalid}>'
        f'<legend><span class="u-sr">Question {question.number} of '
        f"{LAST_STEP}: </span>{esc(question.title)}</legend>"
        f'<div class="qopts">{options}</div>'
        "</fieldset>"
        '<div class="rp-actions">'
        f'<button class="btn primary" type="submit" name="action" value="continue">'
        f"{esc(forward)}</button>{back}</div>"
        "</form>"
    )


def _link_block(link: riskprofile.ModelLink) -> str:
    """The way into the suggested model, or an honest account of why there is none.

    Three states, and two of them are absences that say which absence they are. A
    workspace that does not carry the model and a workspace that carries it twice
    are different problems for different people, and a single "unavailable" would
    send both to the wrong one.
    """
    name = link.model.label.upper()
    if link.resolved:
        return (
            f'<a class="btn primary" href="{esc(link.href)}">'
            f"Review {esc(name)}"
            f'<span class="u-sr"> — open this model</span>'
            f"{d.icon('chevron-right')}</a>"
        )
    if link.availability is riskprofile.Availability.AMBIGUOUS:
        return d.callout(
            f"<b>{esc(name)} cannot be opened from here.</b> "
            f"This workspace has {d.count(link.matches)} active models carrying "
            f"that name, so there is no single one to send you to. The suggested "
            f"alignment above is unaffected.",
            tone="warn",
            icon_name="alert",
        )
    return d.callout(
        f"<b>{esc(name)} is not currently available in this workspace.</b> "
        "The score-based alignment above still stands; there is simply no active "
        "model with that name to open.",
        icon_name="info",
    )


def _result(assessment: riskprofile.Assessment) -> str:
    """The suggested alignment. Restrained on purpose.

    It says *suggested* and *score-based* throughout. The source document is
    explicit that the score is "a foundational guide" and that final alignment
    rests on the client's complete financial profile, so a screen that announced
    a recommendation would be claiming more than the instrument it implements.
    """
    model = assessment.model
    figures = (
        '<dl class="rp-figures">'
        f"<div><dt>Risk score</dt><dd>{d.count(assessment.total)} / "
        f"{rq.modelscale.QUESTIONNAIRE_MAX}</dd></div>"
        f"<div><dt>Score range</dt><dd>{esc(assessment.band)}</dd></div>"
        f"<div><dt>Risk profile</dt><dd>{esc(model.profile)}</dd></div>"
        "</dl>"
    )
    headline = (
        '<p class="rp-eyebrow">Suggested alignment</p>'
        f'<p class="rp-model">{esc(model.label.upper())}</p>'
        f'<p class="rp-profile">{esc(model.profile)}</p>'
    )
    body = (
        f'<div class="rp-result">{headline}{figures}</div>'
        f"<p>Based on the RCG Risk Score Profile Model Alignment System, this "
        f"score falls within the {esc(model.label.upper())} range "
        f"({esc(assessment.band)}).</p>"
        f'<div class="rp-actions">{_link_block(assessment.link)}'
        '<form method="post" action="/risk-profile">'
        '<button class="btn" type="submit" name="action" value="restart">'
        "Start a new questionnaire</button></form></div>"
    )
    return d.section(
        body,
        heading="Suggested alignment",
        note=(
            f"{NO_RECORD} This is a score-based model alignment and not a final "
            "investment determination: the source system treats the score as a "
            "foundational guide, with final alignment resting on the client's "
            "complete financial profile, including income needs, liquidity "
            "requirements, investment experience and overall objectives."
        ),
    )


def _screen(body: str, *, where: str = "") -> HTMLResponse:
    """The shell, and a title that says which step this is.

    Every step is a fresh document and focus returns to the top of it, so the
    `<title>` is the first thing a screen reader announces and the only thing
    that distinguishes one load from the next. Eight identical titles told a
    reader nothing had happened.
    """
    label = f"{where} · {TITLE}" if where else TITLE
    return HTMLResponse(
        d.page(
            d.page_head(TITLE, sub=f'<p class="page-sub-text">{esc(NO_RECORD)}</p>')
            + body,
            title=f"{label} · Ramos",
            section="risk-profile",
        ),
        # **The last persistence channel, closed.** Steps 2-8 carry the earlier
        # answers in hidden fields, so a cached page is a copy of somebody's
        # questionnaire sitting in a browser's history -- reachable with the Back
        # button on a shared advisor machine long after the tab was closed. The
        # module's claim that nothing persists is only true client-side with
        # this header, which is the same one the workbook download already sets.
        headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
    )


def _questionnaire_screen(
    step: int, answers: Mapping[str, str], *, error: str = ""
) -> HTMLResponse:
    return _screen(
        d.section(
            _progress(step, answers) + _question_form(step, answers, error=error),
            heading="Risk score questionnaire",
            meta=esc(rq.QUESTIONNAIRE_SOURCE),
            note=(
                "One answer per question, and nothing is pre-selected: an "
                "unanswered question stays unanswered rather than acquiring a "
                "default nobody chose."
            ),
        ),
        where=f"Question {step} of {LAST_STEP}",
    )


@router.get("/risk-profile", response_class=HTMLResponse)
def risk_profile() -> HTMLResponse:
    """A clean questionnaire, every time.

    There is nothing to restore: no answer is stored server-side, in a cookie or
    in browser storage, so arriving here is always the first question with
    nothing selected.
    """
    return _questionnaire_screen(FIRST_STEP, {})


@router.post("/risk-profile", response_class=HTMLResponse)
async def risk_profile_step(request: Request) -> HTMLResponse:
    """Advance, go back, restart, or score.

    The whole state machine. It persists nothing and reads nothing persisted --
    `step` and the carried option ids are the entire state, and they live in the
    request that carries them.
    """
    form = await request.form()
    action = str(form.get("action") or "continue")
    step = _step(form.get("step"))
    answers = _answers(form)

    if action == "restart":
        # Deliberately drops the answers rather than redirecting with them. A new
        # questionnaire begins empty, which is the whole of the guarantee.
        return _questionnaire_screen(FIRST_STEP, {})

    if action == "back":
        return _questionnaire_screen(max(FIRST_STEP, step - 1), answers)

    current = rq.QUESTIONS[step - 1]
    if current.id not in answers:
        return _questionnaire_screen(
            step,
            answers,
            # Names the question by NUMBER rather than by its full title: the
            # message is focused and read aloud, and the title can be a long
            # phrase that buries the instruction at the end of it.
            error=(
                f"Question {current.number} has not been answered. "
                "Choose one answer to continue."
            ),
        )

    if step < LAST_STEP:
        return _questionnaire_screen(step + 1, answers)

    try:
        with session() as conn:
            assessment = riskprofile.assess(conn, answers)
    except rq.AnswerError as refusal:
        # The set did not survive validation. Send the reader to the question at
        # fault rather than to a generic failure, and never to a score.
        target = FIRST_STEP
        for question in rq.QUESTIONS:
            if question.id == refusal.question_id:
                target = question.number
                break
        return _questionnaire_screen(target, answers, error=str(refusal))

    return _screen(_result(assessment), where="Suggested alignment")

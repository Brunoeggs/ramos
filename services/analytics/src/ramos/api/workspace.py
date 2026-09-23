"""The selected model, and the navigation that belongs to one.

Phase 9. This module holds two things and deliberately nothing else: the ambient
"which model is open" state, and the *data* describing the workspace navigation.
Rendering lives in `api/design.py`, which owns all shell markup — keeping the data
here and the markup there is what lets `design.page()` draw the workspace without
`design.py` importing a screen module or a screen module importing the shell twice.

**The ambient workspace is presentation. It authorizes nothing.**

That sentence is the whole contract. `Workspace` carries a name, an id and a
section key so the rail can draw a heading and mark a row. It is set by a
`/models/{model_id}/...` route *after* the middleware has already decided the
caller, and the model behind it was read through the ordinary tenant-scoped
connection. A forged id in a URL does not become trusted by being written here:
the row-level policy on `portfolio` returns nothing for another tenant's id, so
the route 404s before a workspace is ever entered. Nothing downstream may treat
`active()` as evidence that the caller is entitled to anything — the route
inventory in `ramos.platform.routes` decides that, per request, as it always did.

The `ContextVar` shape mirrors `ramos.platform.context`, on purpose. There is
already one ambient-per-request idiom in this codebase and a second one with
different reset semantics would be a trap.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import NamedTuple


class WorkspaceItem(NamedTuple):
    """One destination inside an open model.

    `suffix` is appended to `/models/{model_id}`; the empty string is the
    Overview. `needs` is the permission the corresponding route requires, repeated
    here so a viewer is not shown four rows that will all refuse them. It is a
    convenience and never a control — `platform.routes.ACCESS` refuses the path
    whether or not this row was drawn.
    """

    key: str
    label: str
    suffix: str
    icon: str
    needs: str = ""


class WorkspaceGroup(NamedTuple):
    label: str
    items: tuple[WorkspaceItem, ...]


#: The workspace navigation, and the only place a model-level section is declared.
#:
#: Fifteen destinations, grouped into five. Grouped rather than flat because a flat
#: column of fifteen equally-weighted rows is the same failure the root navigation
#: had before Phase 9, only re-parented — and because the groups carry real
#: information: what the model *is*, what it *did*, what it *might do*, what is
#: being *run* on it, and what only some books need at all.
#:
#: Labels are the words each screen already puts in its own `<h1>`, checked one by
#: one rather than chosen here. A nav row reading "Performance" above a heading
#: reading "Analytics" makes a reader wonder whether they arrived somewhere else,
#: and it is the cheapest inconsistency in a redesign to introduce and the hardest
#: to notice afterwards. Note that two module names never matched their route:
#: `comparison.py` has always served `/benchmarks` and `optimizer.py` `/strategies`.
#:
#: Four decisions in this list, all of them arguable and all of them made rather
#: than defaulted.
#:
#: **Stats leads Analysis.** It is the gateway to Phases 2-4 rather than a
#: sixteenth peer of them, and it is what a reader opens when the question is "what
#: are this book's numbers" rather than a specific one of them. Putting it behind a
#: "More" menu, which was the alternative, would have hidden the widest screen in
#: the product behind the narrowest affordance.
#:
#: **"More" is a fifth group, not an overflow menu.** Options and Activity are the
#: two destinations most books never need — a portfolio with no option position and
#: no edit history has nothing on either — so they are grouped under a heading that
#: says as much, and the four groups above it get shorter. A collapsed menu would
#: have hidden them behind an interaction; a heading de-emphasises them in place,
#: which is the honest version of the same intent. Nothing was removed to achieve
#: it: every one of the fifteen rows is still one click from the model.
#:
#: **"Goal projection" is now "Projections".** The screen models a distribution of
#: outcomes, and the plural is what the reader is looking at: percentile bands, not
#: one path. `api/projection.py`'s own `<h1>` moved with it, because the label rule
#: above is not optional. The route did not move — `/projection` still answers, and
#: so does the legacy path.
#:
#: **Holdings is still called Holdings.** The obvious alternative was "Allocations",
#: with a second row for the builder. But that screen *is* the builder, its `<h1>`
#: says Holdings, and two rows pointing at one screen under two words is how a
#: reader comes to believe there are two screens.
WORKSPACE_NAV: tuple[WorkspaceGroup, ...] = (
    WorkspaceGroup(
        "",  # unheaded: the model itself, not a category of work on it
        (
            WorkspaceItem("overview", "Overview", "", "gauge", "portfolio.read"),
            WorkspaceItem("holdings", "Holdings", "/holdings", "layers", "model.workspace"),
        ),
    ),
    WorkspaceGroup(
        "Analysis",
        (
            WorkspaceItem("stats", "Stats", "/stats", "table", "model.workspace"),
            WorkspaceItem("analytics", "Analytics", "/analytics", "chart", "model.workspace"),
            WorkspaceItem("benchmarks", "Benchmarks", "/benchmarks", "scale", "model.workspace"),
            WorkspaceItem("risk", "Risk", "/risk", "shield", "model.workspace"),
        ),
    ),
    WorkspaceGroup(
        "Planning",
        (
            WorkspaceItem("alignment", "Alignment", "/alignment", "align", "model.workspace"),
            WorkspaceItem("projection", "Projections", "/projection", "target", "model.workspace"),
            WorkspaceItem("scenarios", "Scenarios", "/scenarios", "compass", "scenario.run"),
            WorkspaceItem("strategies", "Strategies", "/strategies", "settings", "optimizer.run"),
        ),
    ),
    WorkspaceGroup(
        "Operations",
        (
            WorkspaceItem("monitoring", "Monitoring", "/monitoring", "pulse", "model.workspace"),
            WorkspaceItem("transition", "Transition", "/transition", "refresh", "model.workspace"),
            WorkspaceItem("reports", "Reports", "/reports", "doc", "model.workspace"),
        ),
    ),
    WorkspaceGroup(
        "More",
        (
            WorkspaceItem("options", "Options", "/options", "branch", "model.workspace"),
            WorkspaceItem("activity", "Activity", "/activity", "clock", "model.workspace"),
        ),
    ),
)


def item(key: str) -> WorkspaceItem | None:
    for group in WORKSPACE_NAV:
        for it in group.items:
            if it.key == key:
                return it
    return None


def href(model_id: str, suffix: str) -> str:
    return f"/models/{model_id}{suffix}"


def after_post(model_id: str, suffix: str, legacy: str, query: str = "") -> str:
    """Where a POST handler should send the browser next.

    Phase 9 gave every model-scoped screen a canonical URL, and a write that
    redirects back to the pre-Phase-9 path walks the reader out of the workspace
    they submitted the form from: the rail loses the model and their next click
    starts from the root of the product. These handlers are not workspace routes —
    `/monitoring/rules` is not `/models/{id}/monitoring` — so `active()` is `None`
    inside them and the model has to come from the form, which is where it already
    was.

    An empty `model_id` falls back to `legacy`. That is not a hypothetical: a
    monitoring rule can be created against no portfolio, and building
    `/models//monitoring` from an empty id would turn a recoverable form error into
    a 404 with the reader's input gone.
    """
    base = href(model_id, suffix) if model_id else legacy
    if not query:
        return base
    return f"{base}?{query}"


@dataclass(frozen=True, slots=True)
class Workspace:
    """The model a request is about, as far as the shell is concerned.

    Frozen because a half-request that changes which model it is drawing is a
    class of bug worth making unrepresentable rather than merely unlikely.
    """

    model_id: str
    name: str
    section: str
    description: str = ""
    status: str = "active"

    #: How current this model's vendor data is, and what the last refresh did.
    #:
    #: Carried on the workspace rather than fetched by the shell, because
    #: `design.py` owns markup and owns no connection — a topbar that queried
    #: would put a database read inside the one function every screen in the
    #: product renders through. `models._open` resolves it once per workspace
    #: request, beside the read that already resolves the model's name.
    #:
    #: `price_through` is a date the spine can answer whether or not anybody has
    #: ever clicked refresh. `refresh_status` describes the last *act*. They are
    #: separate fields because a control showing only the second would say
    #: "refreshed 4 minutes ago" over prices that stopped last Tuesday.
    price_through: str = ""
    #: `current` | `stale` | `degraded` | `unknown`, from
    #: `pipeline.refresh.Freshness.state`. A word rather than a boolean because
    #: there are four states and three of them are not "fine".
    data_state: str = ""
    refresh_status: str = ""
    refreshed_at: str = ""
    refresh_failed: tuple[str, ...] = ()
    securities: int = 0

    @property
    def is_draft(self) -> bool:
        return self.status == "draft"

    @property
    def data_degraded(self) -> bool:
        return self.refresh_status in ("partial", "failed")


_CURRENT: ContextVar[Workspace | None] = ContextVar("ramos_workspace", default=None)


def active() -> Workspace | None:
    """The open model, or `None` outside a workspace route.

    Screens call this to suppress their own portfolio picker. `None` is the honest
    answer on a legacy route, on the Models list, and anywhere else — it means
    "nobody said", never "any model".
    """
    return _CURRENT.get()


def enter(ws: Workspace) -> Token:
    return _CURRENT.set(ws)


def leave(token: Token) -> None:
    _CURRENT.reset(token)

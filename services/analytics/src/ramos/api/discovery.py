"""Discovery: the security research surface.

Phase 9, and deliberately a shell rather than a build-out. Discovery is one of the
four top-level destinations because that is where security and fund research
belongs in the product's shape — not beside Risk, and not inside a model, because
the question "what is this ETF" is asked before a model exists.

What it does today is real, not a placeholder: it searches the stored security
universe and it links into `/securities/{ticker}`, the Phase 0 detail screen that
has always existed and is unchanged. What it does not do yet — screeners, fund
comparison, research notes — is stated rather than mocked.

No new data, no new query shape: `db.portfolios.search_securities` is the same
function the builder's ticker autocomplete has used since Phase 1, and the counts
come from the same `repository` reads the data spine renders.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from ramos.api import design as d
from ramos.api.design import esc
from ramos.api.security import require_principal
from ramos.db import portfolios as portfolio_store
from ramos.db.engine import DatabaseNotConfigured, session

router = APIRouter(tags=["screens"])


def _results(rows: list[dict]) -> str:
    out = []
    for r in rows:
        sector = d.sector_cell(r.get("sector"), r.get("ticker"))
        out.append(
            f'<a class="link-row" href="/securities/{esc(r["ticker"])}">'
            f'<span class="link-main">'
            f'<b class="mono">{esc(r["ticker"])}</b>'
            f'<span>{esc(r.get("name") or d.DASH)}</span></span>'
            f'<span class="model-meta"><span>{sector}</span>'
            f'<span class="u-sep" aria-hidden="true"></span>'
            f'<span>{d.count(r.get("bars"))} bars</span></span>'
            f'{d.icon("chevron-right", cls="go")}</a>'
        )
    return f'<div class="link-rows">{"".join(out)}</div>'


@router.get("/discovery", response_class=HTMLResponse)
def discovery_screen(request: Request, q: str = Query(default="")) -> str:
    require_principal(request)
    query = (q or "").strip()

    search = f"""
<form method="get" action="/discovery" class="discover-form" role="search">
  <div class="field">
    <label for="dq">Ticker or name</label>
    <input id="dq" name="q" type="search" value="{esc(query)}" autocomplete="off"
           placeholder="SPY, Vanguard, semiconductor" spellcheck="false">
  </div>
  <button class="btn primary" type="submit">{d.icon("search")}Search</button>
</form>
"""

    try:
        with session() as conn:
            rows = (
                portfolio_store.search_securities(conn, query, limit=30)
                if query
                else []
            )
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Discovery", section_key="discovery")

    if not query:
        body = d.empty(
            "Search the stored universe",
            "<p>Every security with stored price history is searchable by symbol "
            "or by name. Opening one shows its classification, its coverage and "
            "the adjustment basis its returns are computed on.</p>",
        )
    elif not rows:
        body = d.empty(
            "Nothing matches",
            f"<p>No stored security matches <b>{esc(query)}</b>. Only securities "
            "with price history are offered, because a symbol with no bars cannot "
            "be analysed and offering it would be a dead end.</p>",
            actions='<a class="btn" href="/data-spine">See stored coverage</a>',
        )
    else:
        body = d.section(
            _results(rows),
            heading="Matches",
            meta=f"{d.count(len(rows))} shown",
        )

    later = d.callout(
        "<p>Screening, fund comparison and research notes are not built. This "
        "surface searches what is stored and opens one security at a time.</p>",
        icon_name="info",
    )

    head = d.page_head(
        "Discovery",
        sub="Securities and funds, before they are in a model.",
    )
    return d.page(
        head + search + body + later,
        title="Discovery",
        section="discovery",
        crumb=d.crumbs([], "Discovery"),
    )

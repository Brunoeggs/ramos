"""The fund drill-down: what an ETF a model holds actually contains.

Presentation only. Every figure is quoted from `pipeline.funds.fund_detail`,
which computes nothing `enrichment/etf.py` has not already defined -- there is
no second exposure taxonomy on this screen and no second weight convention.

**A destination, not a modal.** Phase 9's rule is that depth is revealed by
entering an object rather than by listing it, and this screen is that rule
applied one level down: a fund inside a model. It is also the only shape that
survives this codebase's other standing rule -- pages must work with JavaScript
off -- because the classification chip in the holdings table is an ordinary
link, and a link works with scripting disabled, with a middle click, and in a
new tab. A drawer built on `fetch` would do none of those and would have needed
a no-JS fallback that is this page anyway.

**The three absences it has to be able to state.** A fund Bloomberg has not been
asked about yet, a fund whose composition is older than today, and weight the
fund itself does not classify. Each gets a sentence rather than an omission: a
reader who finds nothing cannot tell whether they missed it, the product lacks
it, or this fund has none.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

from ramos.api import charts
from ramos.api import design as d
from ramos.db.engine import session
from ramos.deliverables import classification
from ramos.enrichment.etf import Exposure, is_confirmed_fund
from ramos.pipeline.funds import fund_detail

router = APIRouter()

#: The exposure buckets, in the order a reader should meet them. `Unclassified`
#: is last and is always drawn when it is non-zero -- §17's rule, and the one a
#: tidy table quietly breaks.
_BUCKET_ORDER = {bucket.value: i for i, bucket in enumerate(Exposure)}


def href(model_id: Any, ticker: str) -> str:
    """The fund-detail path for one ticker.

    The ticker is PERCENT-ENCODED, because it is one path segment and nothing
    constrains a `security.ticker` to characters that are safe in one. `esc()`
    is HTML escaping and does not help here: a `/` splits the segment and the
    single-segment route stops matching, a `?` truncates it into a query
    string, and a `#` is never sent to the server at all -- so the link
    silently reaches `/models/{id}/funds/<prefix>`, which is a DIFFERENT fund
    or none. A wrong destination reached quietly is worse than a refusal.

    `safe=""` because no character in a ticker is a path delimiter here.
    Starlette percent-decodes the route parameter, so `fund_screen` still
    receives the ticker exactly as written.
    """
    return f"/models/{model_id}/funds/{quote(ticker.upper(), safe='')}"


def classification_cell(
    ticker: str,
    *,
    role: str | None,
    sector: str | None,
    model_id: Any = None,
    asset_type: str | None = None,
    is_fund: bool = False,
) -> str:
    """The PM-facing classification column, for one holding.

    Four states, and they are different claims:

    - a product label the firm has set, which is a LINK into the fund;
    - a confirmed fund with no label, which is the vendor's own word for it --
      usually none at all -- and still a LINK into the fund;
    - a vendor sector, rendered exactly as `sector_cell` always has;
    - neither, which is `sector_cell`'s own marked gap.

    The role is shown INSTEAD OF the sector for a fund, and never merged with
    it. 'High Growth' is not a sector and a column that sometimes holds one and
    sometimes the other -- under one heading, feeding one `SUMPRODUCT`-shaped
    mental model -- is how a marketing decision comes to be aggregated as an
    industry.

    **WHETHER A DESTINATION EXISTS IS A FACT ABOUT THE SECURITY, NOT ABOUT THE
    FIRM'S LABELLING OF IT.** This function used to gate the link on `role`,
    which conflated the two: a confirmed ETF that nobody had labelled fell
    through to its sector, and a fund's sector is `Unclassified` almost by
    definition -- the vendor taxonomy classifies issuers, and a fund has no
    issuer to classify. So the holdings table rendered the one kind of security
    that HAS a composition worth opening as flat, unclickable text, and the
    fund-detail screen it already served was unreachable from the table that
    named it.

    `asset_type` is the fix and `is_confirmed_fund` is the test. Not
    `is_fund_candidate`: `'other'` means nothing authoritative has typed this
    security, and offering a fund-detail link on that basis would assert what
    the classification declines to say.

    `is_fund` is the caller's own STRUCTURAL verdict, OR'd with that test
    rather than replacing it, and it exists because `asset_type` cannot
    answer for a security no vendor ever typed. The firm's EGG* funds are
    exactly that case: `'other'`, with a full Bloomberg composition stored
    against them. `pipeline.funds.fund_identities_for` is what a caller
    should pass; a caller that passes nothing behaves as it always did.

    **A LABEL IS NEVER ELIGIBILITY.** `role` decides which WORD the cell
    shows and nothing else. It used to decide the link too, which meant the
    five securities `deliverables.classification` names were drillable
    because somebody had named them -- so the advisor sheet, which asks the
    structural question, showed them as flat text while the manager's tables
    showed them as links. One rule, applied above every branch, is what
    stops the two surfaces answering differently about one security.

    `model_id` is still required for the link, because the destination is
    scoped by the model -- `/models/{id}/funds/{ticker}` -- and that scoping is
    what authorizes it. With no model there is no destination, and a href
    nobody can follow is worse than plain text.
    """
    # THE FIRM'S OWN CLASSIFICATION OUTRANKS THE STORED ROLE, and the order
    # is the whole point. `security_portfolio_role` is tenant-scoped and set by
    # an operator job, so a workspace that has never had that job run carries
    # nothing and a workspace that had an older run carries an older word --
    # and this screen and the Analytics screen next door would then print two
    # different names for one fund, which is exactly the inconsistency the
    # product owner asked to be removed. The stored role keeps its place as the
    # fallback below, is read and never written, and nothing about it changed.
    role = classification.classification_for(ticker) or role
    # ONE ELIGIBILITY TEST, ABOVE ALL FOUR BRANCHES, AND IT NEVER READS A
    # LABEL. It used to be computed twice with two different answers: the
    # role branch below asked only whether a model id had been passed, and
    # the unlabelled branch asked `is_confirmed_fund`. So a security the firm
    # had NAMED linked without any structural evidence that it was a fund,
    # while the same security unnamed did not -- and `classification_for`
    # names five funds unconditionally, which is what made the two disagree
    # in production rather than in theory.
    #
    # `is_fund` is the caller's structural verdict --
    # `pipeline.funds.fund_identities_for`, which is a stored composition --
    # and `is_confirmed_fund` is the vendor's. Either is sufficient; neither
    # is a word a person typed. A caller that passes neither keeps exactly
    # the behaviour it had.
    opens = model_id is not None and (is_fund or is_confirmed_fund(asset_type))
    if role and opens:
        # The same visually-hidden prefix the unlabelled branch below uses.
        # Without it every "High Growth" holding is a link called "High
        # Growth", indistinguishable in a screen reader's links list -- the
        # row rescues it in table order and nothing rescues it out of one.
        # The VISIBLE text is untouched, so the role still replaces the sector
        # and is still never merged with it.
        return (
            f'<a class="tag role" href="{d.esc(href(model_id, ticker))}">'
            f'<span class="u-sr">Fund detail for {d.esc(ticker.upper())}: </span>'
            f"{d.esc(role)}</a>"
        )
    if role:
        # Named, but with nothing to open: the label still shows, because it
        # is the firm's answer to "what is this" and that answer is true
        # whether or not Ramos holds a composition. It is not a link, because
        # there is nothing at the other end -- see the comment above.
        return f'<span class="tag role">{d.esc(role)}</span>'
    if opens:
        # `sector_word` rather than `sector_cell`: the latter wraps an absent
        # sector in `absent()`, whose visually-hidden sentence would be read as
        # part of THIS link's accessible name. The hidden prefix below replaces
        # it with something a link can be named by.
        #
        # A fund with a vendor sector keeps showing it. A fund WITHOUT one --
        # which is almost every fund, because the taxonomy classifies issuers
        # and a fund has none -- says a word rather than `unclassified`, which
        # was accurate about `security.sector_canonical` and useless as a
        # destination: the reader saw a dead word where Ramos in fact holds
        # the whole Bloomberg composition.
        #
        # **WHICH WORD DEPENDS ON WHAT IS ACTUALLY KNOWN, and the first
        # version of this branch did not.** It said `Fund` whenever the cell
        # opened, including when it opened on the strength of a stored
        # composition alone -- so evidence about what Ramos HOLDS became a
        # claim about what the security IS. Those are different questions and
        # this cell is answering the second one out loud.
        #
        # `Fund` requires the vendor to have said so. Composition-only
        # eligibility gets `Composition`, which names the DESTINATION and
        # asserts no taxonomy: it is true exactly when the link is offered,
        # because the link is offered exactly when there is one to open.
        # Nothing is invented either way and `sector_canonical` is untouched.
        if d.has_sector(sector):
            word = d.sector_word(sector, ticker)
        elif is_confirmed_fund(asset_type):
            word = "Fund"
        else:
            word = "Composition"
        return (
            f'<a href="{d.esc(href(model_id, ticker))}">'
            f'<span class="u-sr">Fund detail for {d.esc(ticker.upper())}: </span>'
            f"{word}</a>"
        )
    return d.sector_cell(sector)


@router.get("/models/{model_id}/funds/{ticker}", response_class=HTMLResponse)
def fund_screen(model_id: UUID, ticker: str, as_of: date | None = None) -> str:
    """One fund a model holds.

    The authorization is the model, resolved through the ordinary tenant-scoped
    connection, and `fund_detail` refuses a ticker the model does not hold --
    so a forged ticker 404s exactly as a forged model id already did. See
    `pipeline.funds` for why the ticker is not the anchor.
    """
    from ramos.api import models as models_api

    return models_api.in_workspace(
        model_id, "holdings", lambda: _render(model_id, ticker, as_of)
    )


def _render(model_id: UUID, ticker: str, as_of: date | None) -> str:
    # `session()` with no argument takes the tenant from the ContextVar the
    # security middleware installed for this request -- the same call every
    # other screen makes. Passing one explicitly would bypass that and is how
    # `read_master_for_export` came to skip its import on every non-request
    # caller.
    try:
        with session() as conn:
            detail = fund_detail(conn, str(model_id), ticker, as_of=as_of)
    except Exception as exc:  # noqa: BLE001 - one screen, a readable page
        return d.database_down(str(exc), title="Fund", section_key="models")

    if detail is None:
        # One answer for "not yours", "no such model" and "that model does not
        # hold that fund". Distinguishing them would make the screen an oracle
        # for which funds exist in other workspaces.
        raise HTTPException(404, "Not found.")

    title = detail["name"] or detail["ticker"]
    body = (
        d.page_head(
            title,
            qualifier=detail["ticker"],
            sub=_subtitle(detail),
            strip=_strip(detail),
        )
        + _what_it_is(detail)
        + _allocation(detail)
        + _composition(detail)
        + _exposure(detail)
        + _fee(detail)
        + _provenance(detail)
    )
    # `js/funds.js` is emphasis only -- it pairs a legend row with its arc on
    # hover and focus. Every figure it can highlight is already in the
    # document as text, so the screen is complete before it loads and
    # unchanged if it never does.
    return d.page(
        body,
        title=f"{title} - Ramos",
        section="models",
        scripts=("js/funds.js",),
    )


def _subtitle(detail: dict[str, Any]) -> str:
    # Same precedence as the holdings cell, for the same reason: a reader who
    # follows the link from a row showing the firm's own name for a fund must
    # not land on a page calling that same fund something else.
    role = classification.classification_for(detail.get("ticker")) or detail.get(
        "portfolio_role"
    )
    if role:
        return (
            f'<span class="tag role">{d.esc(role)}</span> '
            "&mdash; this firm's own classification for the fund, not a "
            "market sector."
        )
    return "No product classification has been set for this fund."


def _strip(detail: dict[str, Any]) -> str:
    pairs = [("Type", d.humanize(detail["asset_type"] or "unknown"))]
    if detail["holdings_as_of"]:
        pairs.append(("Holdings as of", d.day(detail["holdings_as_of"])))
    if detail["expense_ratio"] is not None:
        pairs.append(("Expense ratio", d.pct(detail["expense_ratio"], 2)))
    return d.state_strip(pairs)


def _what_it_is(detail: dict[str, Any]) -> str:
    profile = detail["profile"]
    if not profile:
        return d.section(
            d.empty(
                "No fund record yet",
                "Bloomberg has not been asked about this fund, or the refreshed "
                "workbook has not been imported. It is included in the master "
                "workbook; the next Refresh All and Import will fill this in.",
            ),
            heading="What this fund is",
        )
    labels = {
        "fund_type": "Fund type",
        "asset_class_focus": "Asset class focus",
        "strategy": "Strategy",
        "inception_date": "Inception",
        "currency": "Currency",
        "exchange": "Exchange",
        "total_assets": "Total assets",
        "id_bb_unique": "Bloomberg unique ID",
    }
    rows = ""
    for key, label in labels.items():
        value = profile.get(key)
        if value is None:
            continue
        if key == "inception_date":
            shown = d.day(value)
        elif key == "total_assets":
            shown = d.money(value)
        else:
            shown = d.esc(value)
        rows += f"<tr><th>{d.esc(label)}</th><td>{shown}</td></tr>"
    return d.section(
        d.table("", rows, kv=True, caption="Fund reference data"),
        heading="What this fund is",
    )


def _constituent_sector(holding: dict) -> str:
    """One constituent's classification: GICS, else BICS, else a stated gap.

    **GICS first, and BICS named when it answers.** GICS is the primary equity
    taxonomy and the one the client workbook's own column uses, so it wins
    wherever Bloomberg supplies it. BICS is a DIFFERENT taxonomy sitting beside
    it, and the fallback exists for the case that made it necessary: a
    Treasury-bill fund's constituents have no equity sector at all, and
    Bloomberg answers `Government` on BICS for twenty-three of CLIP's
    twenty-five rows. Reporting those as unclassified would call a correct
    import a failed one.

    Which taxonomy answered is SAID, not hidden. A column that silently holds
    GICS on some rows and BICS on others is a column nobody can aggregate --
    which is exactly why `Constituent.sector` still refuses to fall through to
    BICS for the look-through. This is presentation, and it labels itself.

    Neither: an explicit gap. A constituent Bloomberg classified nowhere is a
    real state and has to read as one rather than vanish.

    **AND THE FIRM'S OWN NAME OUTRANKS BOTH**, which is the one addition. A
    fund can be a constituent of another fund, and when it is, this cell is a
    per-security classification like any other -- so a security the firm has
    named must not read `unclassified` here while reading the firm's word
    everywhere else. It does not weaken the taxonomy labelling below it:
    Bloomberg's GICS and BICS values are untouched and still say which of them
    answered, and `Constituent.sector` -- the field the look-through actually
    AGGREGATES -- is a different field this function does not write and still
    refuses to fall through to BICS.
    """
    label = classification.classification_for(holding.get("ticker"))
    if label:
        return f'<span class="tag role">{d.esc(label)}</span>'

    def _word(key: str) -> str:
        # `str()` before `.strip()`. Every real path funnels through
        # `etf._clean`, which yields `str | None` -- but this renders vendor
        # data on a client-facing screen, and a number arriving here would
        # raise `AttributeError` and blank the whole fund page rather than one
        # cell. Coercing costs nothing and removes the class.
        value = holding.get(key)
        return "" if value is None else str(value).strip()

    gics = _word("gics_sector")
    if gics:
        return d.esc(gics)
    bics = _word("bics_sector")
    if bics:
        return (
            f'<span title="Bloomberg BICS, not GICS">{d.esc(bics)}</span>'
            '<span class="u-sr"> (BICS classification)</span>'
        )
    return d.absent(
        "Bloomberg published neither a GICS nor a BICS classification for "
        "this constituent.",
        word="unclassified",
    )


def _allocation(detail: dict[str, Any]) -> str:
    """The composition as a ring, above the table listing the very same rows.

    `detail["allocation"]` is built in `pipeline.funds` from the one
    `HoldingRow` list the table below is also built from, so the two cannot
    describe different compositions -- not because both were written
    carefully, but because there is one list and one ranking function and they
    are shared. See the comment beside `allocation` in that module.

    Nothing here is drawn without being said in words as well. The ring is
    `aria-hidden`; the legend beside it is ordinary text carrying every label
    and every percentage; the table below carries them a third time with the
    identifier, sector, exposure and maturity the ring has no room for. A
    reader with no scripting, no colour vision or no sight loses the picture
    and keeps all of the data.
    """
    allocation = detail["allocation"]
    if not allocation.available:
        # Deliberately nothing. `_composition` below already renders the
        # "No composition stored" empty state carrying the reason, and a
        # second empty panel saying the same thing in a different shape reads
        # as two faults where there is one absence.
        return ""

    notes = ""
    if allocation.shortfall > 0.001:
        # NOT a warning, and not a defect. A fund publishing part of itself is
        # ordinary -- IWM discloses 250 of 1,941 holdings -- and the empty arc
        # is the honest drawing of it. Worded as a fact so a reader does not
        # read a complete ring as the only healthy one.
        #
        # QUOTES WHAT THE RING DRAWS, NOT `coverage`, and the difference is a
        # review finding. `coverage` is the snapshot's NET total; the arcs are
        # the POSITIVE weights, because a negative has no arc. On an ordinary
        # long-only fund the two are the same number. On a fund carrying a
        # large short they are not, and quoting the net put "this snapshot
        # accounts for 0.00% of the fund" beside a ring that visibly covered
        # almost all of it. `shortfall` is measured against `drawn`, so
        # quoting `drawn` makes the sentence and the picture the same
        # statement by construction.
        notes += d.callout(
            f"<p>The ring accounts for <strong>{d.pct(allocation.drawn, 2)}"
            "</strong> of the fund. The remainder is left empty rather than "
            "filled: scaling these weights to close it would assert that "
            "whatever the fund has not published resembles what it has.</p>"
            + (
                # Said only when the two figures actually diverge, so an
                # ordinary fund is not handed a sentence about shorts.
                "<p>Its published weights total "
                f"<strong>{d.pct(allocation.coverage, 2)}</strong> net of the "
                "negative lines below, which have no arc.</p>"
                if allocation.negative
                else ""
            )
        )
    if allocation.overflow > 0.001:
        notes += d.callout(
            "<p>The weights that can be drawn total "
            f"<strong>{d.pct(allocation.denominator, 2)}</strong>, more than a "
            "whole. The ring is drawn against that total so no slice is "
            "shrunk below its published share; every percentage beside it is "
            "the published one.</p>"
        )
    if allocation.excluded:
        items = "; ".join(
            f"{d.esc(label)} ({d.esc(why)})" for label, why in allocation.excluded
        )
        notes += d.callout(
            f"<p><strong>{d.count(len(allocation.excluded))} constituent(s) "
            "have no arc.</strong> A negative weight is an offsetting or short "
            "line and an absent one is a holding Ramos could not size; neither "
            "is a sector of a circle. Taking the size of a negative would draw "
            f"a hedge as a second long position. {items}.</p>"
        )

    shown = allocation.named
    total = detail["holdings_count"]
    meta = (
        f"The largest {d.count(shown)} of {d.count(total)} constituents at "
        "their published weights"
    )
    if allocation.has_other:
        meta += ", with the rest of the snapshot as one slice"
    return d.section(
        charts.donut_chart(
            detail["allocation"],
            label=f"Allocation of {detail['ticker']} by constituent weight",
        )
        + notes,
        heading="Allocation",
        meta=meta,
    )


def _composition(detail: dict[str, Any]) -> str:
    holdings = detail["top_holdings"]
    if not holdings:
        return d.section(
            d.empty("No composition stored", d.esc(detail["note"] or "")),
            heading="Top holdings",
        )

    head = (
        "<tr><th>Holding</th><th>Identifier</th><th>Sector</th>"
        "<th>Exposure</th><th>Maturity</th><th class='num'>Weight</th></tr>"
    )
    rows = ""
    for holding in holdings:
        identifier = holding["ticker"] or holding["id_bb"] or holding["key"]
        maturity = (
            d.day(holding["maturity"]) if holding["maturity"] else d.absent(
                "Not a dated instrument.", word=""
            )
        )
        rows += (
            f"<tr><td>{d.esc(holding['name'] or holding['key'])}</td>"
            f"<td class='mono'>{d.esc(identifier)}</td>"
            f"<td>{_constituent_sector(holding)}</td>"
            f"<td>{d.esc(holding['exposure'])}</td>"
            f"<td>{maturity}</td>"
            f"<td class='num'>{d.pct(holding['weight'], 2)}</td></tr>"
        )

    total = detail["holdings_count"]
    shown = len(holdings)
    meta = (
        f"{d.count(shown)} of {d.count(total)} constituents, "
        f"ranked over the complete snapshot"
    )
    note = ""
    problems = detail.get("weight_problems") or []
    if problems:
        # Reported, never repaired. Renormalising to 100% would assert that
        # whatever is missing resembles what is present.
        note = d.callout(
            "<p><strong>The published weights do not reconcile.</strong></p><p>"
            + "</p><p>".join(d.esc(p) for p in problems)
            + "</p><p>Ramos stores and shows them as published. Scaling them to "
            "100% would assert that whatever is missing resembles what is "
            "present.</p>",
            tone="warn",
        )
    return d.section(
        d.table(head, rows, caption="Top holdings by weight") + note,
        heading="Top holdings",
        meta=meta,
    )


def _exposure(detail: dict[str, Any]) -> str:
    exposures = detail["exposures"]
    if not exposures:
        return ""
    ordered = sorted(exposures, key=lambda e: _BUCKET_ORDER.get(e["bucket"], 99))
    rows = d.bars(
        [(e["bucket"], e["weight"], d.pct(e["weight"], 2)) for e in ordered]
    )
    note = ""
    unclassified = detail["unclassified_weight"]
    if unclassified:
        note = d.callout(
            f"<p><strong>{d.pct(unclassified, 2)} of this fund is "
            "unclassified.</strong> Those constituents' asset class and "
            "instrument type were not supplied. The weight is shown rather "
            "than dropped: a table that omitted it would add up to whatever "
            "happened to be classifiable, under a heading that reads as the "
            "whole fund.</p>"
        )
    return d.section(
        rows + note,
        heading="Exposure",
        meta="By asset class first, then instrument type. A Treasury bill has "
        "no equity sector, so this is not a sector breakdown.",
    )


def _fee(detail: dict[str, Any]) -> str:
    if detail["expense_ratio"] is None:
        return d.section(
            d.empty(
                "No expense ratio",
                "Neither the market-data vendor nor the Bloomberg master holds "
                "a published expense ratio for this fund.",
            ),
            heading="Expense ratio",
        )
    source = detail["expense_ratio_source"] or "unusual_whales"
    field = detail["expense_ratio_field"]
    provenance = f"Source: {d.humanize(source)}"
    if field:
        provenance += f", field <code>{d.esc(field)}</code>"
    if detail["expense_ratio_imported_at"]:
        provenance += f", imported {d.when(detail['expense_ratio_imported_at'])}"
    return d.section(
        d.figures([d.figure("Published expense ratio", d.pct(detail["expense_ratio"], 3))])
        # NOT labelled gross or net. Bloomberg does not publish a confirmed
        # separate gross and net ratio through the tested fields, and choosing
        # one of the two words would be an assertion nobody verified.
        + f'<p class="meta">{provenance}. Published as the fund states it; '
        "Ramos does not label it gross or net, because the source does not.</p>",
        heading="Expense ratio",
    )


def _provenance(detail: dict[str, Any]) -> str:
    rows = ""
    if detail["holdings_source"]:
        rows += (
            f"<tr><th>Composition source</th><td>"
            f"{d.humanize(detail['holdings_source'])}</td></tr>"
            f"<tr><th>Report date</th><td>{d.day(detail['holdings_as_of'])}</td></tr>"
            f"<tr><th>Imported</th>"
            f"<td>{d.when(detail['holdings_imported_at'])}</td></tr>"
        )
    if detail["profile_source"]:
        rows += (
            f"<tr><th>Fund record source</th><td>"
            f"{d.humanize(detail['profile_source'])}</td></tr>"
        )
    available = detail["available_as_of"]
    if len(available) > 1:
        links = ", ".join(
            f'<a href="?as_of={s["as_of"]}">{d.day(s["as_of"])}</a>'
            for s in available
        )
        rows += f"<tr><th>Other report dates</th><td>{links}</td></tr>"
    if not rows:
        return ""
    return d.section(
        d.table("", rows, kv=True, caption="Where this came from"),
        heading="Provenance",
        meta="A composition is dated by the fund's own report date, never by "
        "the moment Ramos read it.",
    )

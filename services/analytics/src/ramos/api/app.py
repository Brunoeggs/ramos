"""Development server: data-spine status page and the API skeleton.

Deliberately modest. Phase 1's product UI is a Next.js app that does not exist yet, so
this is not it. What this gives you today is a browser view of what the data spine
actually contains, plus the JSON endpoints the web app will consume — which makes it the
skeleton Phase 1 grows into rather than a throwaway.

Run:  start.bat        (from the repo root)
      python -m uvicorn ramos.api.app:app --reload
"""

from __future__ import annotations

import html
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from ramos.config import DOCS_DIR, ENGINE_VERSION, settings

app = FastAPI(
    title="Ramos Analytics",
    version=ENGINE_VERSION,
    description="Portfolio construction and risk analytics engine — Phase 0 data spine.",
)


# --------------------------------------------------------------------- helpers


def _query(sql: str, params: tuple = ()) -> list[tuple]:
    from ramos.db.engine import session

    with session() as conn:
        return conn.execute(sql, params).fetchall()


def _db_ok() -> tuple[bool, str]:
    try:
        _query("SELECT 1")
        return True, "connected"
    except Exception as exc:
        return False, str(exc).split("\n")[0][:160]


# ------------------------------------------------------------------ JSON API


@app.get("/api/health")
def health() -> dict[str, Any]:
    ok, detail = _db_ok()
    return {
        "engine_version": ENGINE_VERSION,
        "database": {"ok": ok, "detail": detail},
        "uw_api_key_configured": bool(settings.uw_api_key),
        "conventions": settings.conventions.fingerprint(),
    }


@app.get("/api/securities")
def securities() -> list[dict[str, Any]]:
    rows = _query(
        """
        SELECT s.ticker, s.name, s.asset_type, s.sector_canonical,
               count(b.day)  AS bars,
               min(b.day)    AS first_day,
               max(b.day)    AS last_day,
               c.basis, c.confidence, c.annual_yield_impact
        FROM security s
        LEFT JOIN price_bar b ON b.security_id = s.id AND b.session = 'r'
        LEFT JOIN LATERAL (
            SELECT basis, confidence, annual_yield_impact
            FROM adjustment_classification
            WHERE security_id = s.id
            ORDER BY computed_at DESC LIMIT 1
        ) c ON true
        GROUP BY s.ticker, s.name, s.asset_type, s.sector_canonical,
                 c.basis, c.confidence, c.annual_yield_impact
        ORDER BY s.ticker
        """
    )
    return [
        {
            "ticker": r[0],
            "name": r[1],
            "asset_type": r[2],
            "sector": r[3],
            "bars": r[4],
            "first_day": r[5].isoformat() if r[5] else None,
            "last_day": r[6].isoformat() if r[6] else None,
            "adjustment_basis": r[7],
            "confidence": r[8],
            "annual_yield_impact": float(r[9]) if r[9] is not None else None,
        }
        for r in rows
    ]


@app.get("/api/securities/{ticker}/classification")
def classification(ticker: str) -> list[dict[str, Any]]:
    rows = _query(
        """
        SELECT c.basis, c.confidence, c.events_used, c.mean_dividend_yield,
               c.observed_shift, c.z_if_price_return, c.z_if_total_return,
               c.annual_yield_impact, c.notes, c.engine_version, c.computed_at
        FROM adjustment_classification c
        JOIN security s ON s.id = c.security_id
        WHERE s.ticker = %s
        ORDER BY c.computed_at DESC
        """,
        (ticker.upper(),),
    )
    if not rows:
        raise HTTPException(404, f"no classification for {ticker.upper()}")
    return [
        {
            "basis": r[0],
            "confidence": r[1],
            "events_used": r[2],
            "mean_dividend_yield": float(r[3]) if r[3] is not None else None,
            "observed_shift": float(r[4]) if r[4] is not None else None,
            "z_if_price_return": float(r[5]) if r[5] is not None else None,
            "z_if_total_return": float(r[6]) if r[6] is not None else None,
            "annual_yield_impact": float(r[7]) if r[7] is not None else None,
            "notes": r[8],
            "engine_version": r[9],
            "computed_at": r[10].isoformat(),
        }
        for r in rows
    ]


@app.get("/api/data-quality")
def data_quality() -> list[dict[str, Any]]:
    rows = _query(
        """
        SELECT s.ticker, f.issue, f.severity, f.day_from, f.detail,
               f.detected_at, f.last_seen_at
        FROM data_quality_flag f
        LEFT JOIN security s ON s.id = f.security_id
        WHERE f.resolved_at IS NULL
        ORDER BY f.severity DESC, s.ticker, f.day_from
        """
    )
    return [
        {
            "ticker": r[0],
            "issue": r[1],
            "severity": r[2],
            "day": r[3].isoformat() if r[3] else None,
            "detail": r[4],
            "detected_at": r[5].isoformat(),
            "last_seen_at": r[6].isoformat(),
        }
        for r in rows
    ]


# ----------------------------------------------------------------- status page

_STYLE = """
:root{
  --ground:#F4F6F5;--surface:#FFFFFF;--surface-2:#EDF1F0;--ink:#101D1F;--ink-2:#2C3C3C;
  --muted:#5C6E6D;--rule:#D5DDDB;--accent:#0D5D57;--accent-soft:#E2EEEC;
  --ok:#1F6F4A;--ok-soft:#E4F0E9;--warn:#8E6210;--warn-soft:#F6EEDC;
  --crit:#973026;--crit-soft:#F7E6E3;
  --sans:"Segoe UI Variable Display","Segoe UI",system-ui,sans-serif;
  --mono:ui-monospace,"Cascadia Mono",Consolas,monospace;
}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){
  --ground:#0B1213;--surface:#111B1C;--surface-2:#162223;--ink:#E7EEEC;--ink-2:#C6D3D1;
  --muted:#93A3A2;--rule:#23312F;--accent:#4FB0A4;--accent-soft:#16302D;
  --ok:#5FB98A;--ok-soft:#14291F;--warn:#D2A34C;--warn-soft:#2A2214;
  --crit:#D97F72;--crit-soft:#2C1917;
}}
*{box-sizing:border-box}
body{margin:0;background:var(--ground);color:var(--ink);font-family:var(--sans);
  font-size:14px;line-height:1.55}
.wrap{max-width:1120px;margin:0 auto;padding:36px 28px 80px}
.eyebrow{font-family:var(--mono);font-size:10.5px;letter-spacing:.16em;
  text-transform:uppercase;color:var(--accent)}
h1{font-size:28px;font-weight:680;letter-spacing:-.02em;margin:8px 0 6px}
.sub{color:var(--muted);margin:0 0 24px}
h2{font-size:15px;font-weight:660;letter-spacing:-.008em;margin:32px 0 10px;
  padding-top:14px;border-top:2px solid var(--ink)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;
  margin-bottom:8px}
.tile{border:1px solid var(--rule);background:var(--surface);padding:12px 14px}
.tile .k{font-family:var(--mono);font-size:9.5px;letter-spacing:.1em;
  text-transform:uppercase;color:var(--muted)}
.tile .v{font-family:var(--mono);font-size:22px;font-variant-numeric:tabular-nums;
  margin-top:4px;color:var(--ink)}
.tw{overflow-x:auto;border:1px solid var(--rule);background:var(--surface);margin:10px 0 4px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:7px 11px;border-bottom:1px solid var(--rule);
  white-space:nowrap}
th{font-family:var(--mono);font-size:9.5px;letter-spacing:.1em;text-transform:uppercase;
  color:var(--muted);background:var(--surface-2)}
tbody tr:last-child td{border-bottom:none}
td.m{font-family:var(--mono);font-size:11.8px;font-variant-numeric:tabular-nums}
.pill{display:inline-block;font-family:var(--mono);font-size:9.5px;letter-spacing:.08em;
  text-transform:uppercase;padding:2px 6px;border-radius:2px;font-weight:600}
.p-ok{background:var(--ok-soft);color:var(--ok)}
.p-warn{background:var(--warn-soft);color:var(--warn)}
.p-crit{background:var(--crit-soft);color:var(--crit)}
.p-acc{background:var(--accent-soft);color:var(--accent)}
a{color:var(--accent)}
.links{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.links a{font-family:var(--mono);font-size:11.5px;text-decoration:none;
  border:1px solid var(--rule);padding:5px 10px;background:var(--surface)}
.links a:hover{border-color:var(--accent)}
.note{color:var(--muted);font-size:12.5px;max-width:70ch;margin:8px 0 0}
"""


def _pill(text: str, kind: str) -> str:
    return f'<span class="pill p-{kind}">{html.escape(text)}</span>'


def _basis_pill(basis: str | None) -> str:
    if basis == "total_return":
        return _pill("total-return", "acc")
    if basis == "price_return":
        return _pill("price-only", "ok")
    return _pill("unknown", "crit")


@app.get("/", response_class=HTMLResponse)
def status_page() -> str:
    ok, detail = _db_ok()
    conv = settings.conventions

    if not ok:
        body = f"""
        <h2>Database unavailable</h2>
        <p class="note">{html.escape(detail)}</p>
        <p class="note">Check <code>DATABASE_URL</code> in <code>.env</code> and that the
        PostgreSQL service is running, then reload.</p>"""
        return _page(body)

    counts = _query(
        """
        SELECT (SELECT count(*) FROM security),
               (SELECT count(*) FROM price_bar),
               (SELECT count(*) FROM corporate_action),
               (SELECT count(*) FROM adjustment_classification),
               (SELECT count(*) FROM risk_free_rate),
               (SELECT count(*) FROM data_quality_flag WHERE resolved_at IS NULL),
               (SELECT count(*) FROM portfolio)
        """
    )[0]

    tiles = "".join(
        f'<div class="tile"><div class="k">{k}</div><div class="v">{v:,}</div></div>'
        for k, v in [
            ("securities", counts[0]),
            ("price bars", counts[1]),
            ("corporate actions", counts[2]),
            ("classifications", counts[3]),
            ("rate obs", counts[4]),
            ("open dq flags", counts[5]),
            ("portfolios", counts[6]),
        ]
    )

    sec_rows = []
    for s in securities():
        impact = s["annual_yield_impact"]
        impact_cell = (
            f'<td class="m">{impact * 100:.3f}%</td>'
            if impact is not None
            else '<td class="m">-</td>'
        )
        ticker = html.escape(s["ticker"])
        sec_rows.append(
            "<tr>"
            f'<td class="m"><a href="/api/securities/{ticker}/classification">{ticker}</a></td>'
            f'<td>{html.escape(s["name"] or "-")}</td>'
            f'<td>{html.escape(s["sector"] or "-")}</td>'
            f'<td class="m">{s["bars"]:,}</td>'
            f'<td class="m">{s["first_day"] or "-"} &rarr; {s["last_day"] or "-"}</td>'
            f'<td>{_basis_pill(s["adjustment_basis"])}</td>'
            f'<td class="m">{html.escape(s["confidence"] or "-")}</td>'
            f"{impact_cell}"
            "</tr>"
        )

    dq = data_quality()
    if dq:
        dq_rows = "".join(
            "<tr>"
            f'<td class="m">{html.escape(f["ticker"] or "-")}</td>'
            f'<td class="m">{html.escape(f["issue"])}</td>'
            f'<td>{_pill(f["severity"], "crit" if f["severity"] == "critical" else "warn")}</td>'
            f'<td class="m">{f["day"] or "-"}</td>'
            f'<td class="m">{html.escape(str(f["detail"] or "")[:90])}</td>'
            "</tr>"
            for f in dq
        )
        dq_table = f"""<div class="tw"><table>
          <thead><tr><th>ticker</th><th>issue</th><th>severity</th><th>day</th>
          <th>detail</th></tr></thead><tbody>{dq_rows}</tbody></table></div>
          <p class="note">Open flags are unique per security/issue/day — re-detection
          refreshes them rather than adding duplicates, so this count reflects real
          problems.</p>"""
    else:
        dq_table = '<p class="note">No open data-quality flags.</p>'

    body = f"""
    <h2>Stored state</h2>
    <div class="tiles">{tiles}</div>

    <h2>Securities</h2>
    <div class="tw"><table>
      <thead><tr><th>ticker</th><th>name</th><th>sector</th><th>bars</th>
      <th>coverage</th><th>adjustment basis</th><th>conf</th><th>yield impact</th></tr></thead>
      <tbody>{"".join(sec_rows) or '<tr><td colspan="8">none ingested yet</td></tr>'}</tbody>
    </table></div>
    <p class="note">Adjustment basis is classified per security, not assumed — the vendor
    embeds dividends for some tickers and not others. Click a ticker for the evidence.</p>

    <h2>Data quality</h2>
    {dq_table}

    <h2>Conventions</h2>
    <div class="tw"><table><tbody>
      <tr><th>engine version</th><td class="m">{ENGINE_VERSION}</td></tr>
      <tr><th>return basis</th><td class="m">{conv.return_basis}</td></tr>
      <tr><th>trading days/yr</th><td class="m">{conv.trading_days_per_year}</td></tr>
      <tr><th>risk-free tenor</th><td class="m">{conv.risk_free_tenor} ({conv.risk_free_interpolation})</td></tr>
      <tr><th>database</th><td class="m">{_pill("connected", "ok")}</td></tr>
      <tr><th>UW api key</th><td class="m">{_pill("configured" if settings.uw_api_key else "missing",
        "ok" if settings.uw_api_key else "crit")}</td></tr>
    </tbody></table></div>
    <p class="note">These are stamped onto every stored result; changing one invalidates
    cached analytics by design.</p>

    <h2>Links</h2>
    <div class="links">
      <a href="/architecture">Architecture document</a>
      <a href="/docs">API docs (Swagger)</a>
      <a href="/api/health">/api/health</a>
      <a href="/api/securities">/api/securities</a>
      <a href="/api/data-quality">/api/data-quality</a>
    </div>
    """
    return _page(body)


def _page(body: str) -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ramos — Data Spine</title><style>{_STYLE}</style></head><body><div class="wrap">
<div class="eyebrow">Ramos · Phase 0 · development server</div>
<h1>Data spine status</h1>
<p class="sub">What the engine currently holds. The Phase 1 portfolio builder is not built yet.</p>
{body}
</div></body></html>"""


@app.get("/architecture", response_class=HTMLResponse)
def architecture_doc() -> FileResponse:
    path = DOCS_DIR / "architecture.html"
    if not path.is_file():
        raise HTTPException(404, "docs/architecture.html not found")
    return FileResponse(path)


@app.get("/uw-api-findings.md")
def findings_doc() -> FileResponse:
    """Served so the architecture document's relative link resolves."""
    path = DOCS_DIR / "uw-api-findings.md"
    if not path.is_file():
        raise HTTPException(404, "docs/uw-api-findings.md not found")
    return FileResponse(path, media_type="text/plain; charset=utf-8")

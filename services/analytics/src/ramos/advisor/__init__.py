"""The advisor (VIEWER-role) read-only model surface.

Pure and I/O-free, like `analytics`, `risk` and `comparison`. Orchestration is
`pipeline/advisor.py`; the screens are `api/advisor.py`.

**This package adds no engine, no formula and no methodology.** Every figure it
carries is a quotation of `pipeline.export.read`'s own `cells.Workbook` -- the
very object the client Excel workbook is built from -- and the four derived
columns reproduce `export/formulas.py`'s definitions rather than inventing a
second arithmetic. The advisor's web sheet and the advisor's spreadsheet
therefore agree by construction, which is the only reason they can be offered
side by side.
"""

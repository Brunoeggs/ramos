"""Apply the firm's own classification of its funds. Data, not a branch.

    venv/Scripts/python.exe -m ramos.jobs.portfolio_roles --tenant <uuid>
    venv/Scripts/python.exe -m ramos.jobs.portfolio_roles --tenant <uuid> --show
    venv/Scripts/python.exe -m ramos.jobs.portfolio_roles --tenant <uuid> \
        --file roles.json

**Why this is allowed to name tickers when nothing else in this feature is.**

There are two classifications in play and they are different kinds of fact.
`asset_type` says what an instrument *is*, and deciding that from a ticker list
is the defect this whole layout exists to remove -- it is a question with an
authoritative answer, and Bloomberg is where the answer comes from.

A portfolio role says what the firm *calls* one of its own sleeves. "EGGQ is
our High Growth fund" has no vendor, no field and no authority outside the
firm; it is a product decision, and the product owner is the only possible
source for it. There is nothing to derive it from and nothing to be wrong
about.

So the four mappings are carried as DATA -- a table this file declares and an
operator can replace with `--file` -- and never as a branch. Nothing anywhere
reads `if ticker == ...`; this job writes rows, and every consumer reads the
rows. Changing the firm's product taxonomy is an operator action, not a
release.

**And it is stored apart from both financial classifications**, in
`security_portfolio_role`, which is tenant-scoped. A second firm holding EGGQ
labels it whatever it likes, or not at all. Putting it in `asset_type` would
make a marketing decision decide whether a look-through runs; putting it in
`sector_canonical` would make the first screen that aggregates by sector report
'High Growth' as an industry.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ramos.db import funds as funds_store
from ramos.db.engine import DatabaseNotConfigured, reset_tenant_scope, session, set_tenant_scope

#: The product owner's own classification of the firm's funds, as supplied.
#:
#: Editable here or replaced wholesale with `--file`. It is deliberately a flat
#: mapping with no logic in it: the moment this needs a condition, it has
#: stopped being a product label and has become a classification, and it
#: belongs somewhere an authoritative source can answer.
DEFAULT_ROLES: dict[str, str] = {
    "EGGQ": "High Growth",
    "EGGY": "High Yield",
    "EGGS": "Balance",
    "CLIP": "T Bills",
}


def load(path: Path | None) -> dict[str, str]:
    if path is None:
        return dict(DEFAULT_ROLES)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must hold an object of ticker -> role")
    return {str(k).upper(): str(v) for k, v in raw.items()}


def apply(conn, tenant_id: str, roles: dict[str, str]) -> list[tuple[str, str, bool]]:
    """Set each role. Returns `(ticker, role, applied)` for every one.

    A ticker with no security is reported rather than raising: an operator
    editing the table should get a line saying which name was not found, not a
    traceback and three roles unset.
    """
    out: list[tuple[str, str, bool]] = []
    for ticker, role in sorted(roles.items()):
        applied = funds_store.set_portfolio_role(conn, tenant_id, ticker, role)
        out.append((ticker, role, applied))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant", required=True, help="workspace uuid")
    parser.add_argument("--file", type=Path, help="JSON of ticker -> role")
    parser.add_argument(
        "--show", action="store_true", help="print what is stored and change nothing"
    )
    args = parser.parse_args(argv)

    try:
        token = set_tenant_scope(args.tenant)
    except Exception as exc:  # pragma: no cover - a malformed uuid
        print(f"bad tenant: {exc}", file=sys.stderr)
        return 2

    try:
        roles = load(args.file)
        with session() as conn:
            if args.show:
                stored = funds_store.portfolio_roles(conn, list(roles))
                for ticker in sorted(roles):
                    record = stored.get(ticker)
                    print(
                        f"  {ticker:<8}{record['role'] if record else '-':<16}"
                        f"{'set ' + str(record['set_at'])[:19] if record else 'not set'}"
                    )
                return 0
            results = apply(conn, args.tenant, roles)
        for ticker, role, applied in results:
            mark = "ok" if applied else "NO SUCH SECURITY"
            print(f"  {ticker:<8}{role:<16}{mark}")
        missing = [t for t, _, applied in results if not applied]
        return 1 if missing else 0
    except DatabaseNotConfigured as exc:
        print(f"database not configured: {exc}", file=sys.stderr)
        return 2
    finally:
        reset_tenant_scope(token)


if __name__ == "__main__":
    raise SystemExit(main())

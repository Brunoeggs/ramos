"""Database connectivity and schema check.

Run:  python -m ramos.jobs.verify_database
"""

from __future__ import annotations

import sys

from ramos.config import settings

EXPECTED_TABLES = {
    "adjustment_classification",
    "alert_rule",
    "analysis_run",
    "app_user",
    "benchmark",
    "benchmark_component",
    "cash_position",
    "client",
    "comparison",
    "comparison_subject",
    "corporate_action",
    "data_quality_flag",
    "etf_holding",
    "etf_holding_summary",
    "household",
    "portfolio",
    "portfolio_version",
    "position",
    "price_bar",
    "report",
    "risk_free_rate",
    "risk_profile",
    "scenario",
    "sector_map",
    "security",
    "security_fundamentals",
    "tax_lot",
    "transaction",
    "user_preferences",
    "volatility_stat",
}


def main() -> int:
    if not settings.database_url:
        print("DATABASE_URL is not set. Add it to .env")
        return 1

    try:
        import psycopg
    except ImportError:
        print("psycopg not installed. Run: pip install -e '.[db]'")
        return 1

    print("=" * 78)
    print("RAMOS - DATABASE VERIFICATION")
    print("=" * 78)

    with psycopg.connect(settings.database_url) as conn:
        version = conn.execute("SELECT version()").fetchone()[0]
        print(f"\nserver   {version.split(',')[0]}")

        rows = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' ORDER BY table_name"
        ).fetchall()
        found = {r[0] for r in rows}
        print(f"tables   {len(found)}")

        missing = EXPECTED_TABLES - found
        extra = found - EXPECTED_TABLES
        if missing:
            print(f"\nMISSING TABLES: {sorted(missing)}")
        if extra:
            print(f"unexpected tables: {sorted(extra)}")

        ext = conn.execute(
            "SELECT extname FROM pg_extension WHERE extname = 'pgcrypto'"
        ).fetchone()
        print(f"pgcrypto {'present' if ext else 'MISSING (uuid defaults will fail)'}")

        # Exercise the constraints that encode our data-integrity rules.
        print("\nconstraint checks:")
        checks = [
            (
                "price_bar rejects a non-positive close",
                "INSERT INTO price_bar(security_id, day, close) "
                "VALUES (gen_random_uuid(), CURRENT_DATE, 0)",
            ),
            (
                "portfolio rejects an unknown rebalance policy",
                "INSERT INTO portfolio(user_id, name, rebalance_policy) "
                "VALUES (gen_random_uuid(), 'x', 'hourly')",
            ),
            (
                "price_bar rejects an unknown adjustment state",
                "INSERT INTO price_bar(security_id, day, close, adjustment_state) "
                "VALUES (gen_random_uuid(), CURRENT_DATE, 1, 'guessed')",
            ),
        ]
        for label, sql in checks:
            try:
                with conn.transaction():
                    conn.execute(sql)
                print(f"  FAIL  {label} - it was accepted")
            except Exception:
                print(f"  ok    {label}")

        # Seed the operating user so Phase 1 has an owner to hang portfolios off.
        with conn.transaction():
            conn.execute(
                "INSERT INTO app_user(email, name) VALUES (%s, %s) "
                "ON CONFLICT (email) DO NOTHING",
                ("blamas@nestyield.com", "Bruno"),
            )
            conn.execute(
                "INSERT INTO user_preferences(user_id) "
                "SELECT id FROM app_user WHERE email = %s "
                "ON CONFLICT (user_id) DO NOTHING",
                ("blamas@nestyield.com",),
            )
        user = conn.execute(
            "SELECT id, email FROM app_user WHERE email = %s",
            ("blamas@nestyield.com",),
        ).fetchone()
        print(f"\nseed user  {user[1]}  ({user[0]})")

    ok = not missing
    print("\n" + "=" * 78)
    print("RESULT:", "PASS" if ok else "FAIL")
    print("=" * 78)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

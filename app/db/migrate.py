import asyncio
import os
from pathlib import Path
import sys

from dotenv import load_dotenv
import psycopg

from app.db.pool import connect_direct

DEFAULT_MIGRATIONS_DIR = Path(__file__).parent / "migrations"


async def run_migrations(
    conn: psycopg.AsyncConnection,
    migrations_dir: Path = DEFAULT_MIGRATIONS_DIR,
) -> list[str]:
    """Apply unapplied SQL migrations in filename order and return applied versions."""
    migration_files = sorted(migrations_dir.glob("*.sql"))
    applied: list[str] = []

    async with conn.transaction():
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur = await conn.execute("SELECT version FROM schema_migrations")
        rows = await cur.fetchall()
        existing = {row["version"] for row in rows}

    for sql_file in migration_files:
        version = sql_file.name
        if version in existing:
            continue
        sql = sql_file.read_text(encoding="utf-8")
        async with conn.transaction():
            await conn.execute(sql)
            await conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)",
                (version,),
            )
        applied.append(version)

    return applied


async def _main() -> None:
    load_dotenv()
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise SystemExit("DATABASE_URL must be set in environment or .env")

    async with await connect_direct(database_url) as conn:
        applied = await run_migrations(conn)

    if applied:
        print(f"Applied migrations: {', '.join(applied)}")
    else:
        print("Database schema is up to date (0 new migrations).")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(_main())

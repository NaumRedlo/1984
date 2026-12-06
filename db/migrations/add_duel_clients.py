from sqlalchemy import text

from db.migrations._utils import existing_columns, table_exists


async def run_duel_clients_migration(engine) -> None:
    async with engine.begin() as conn:
        for table in ("duel_series", "duel_queue"):
            if await table_exists(conn, table) and "client" not in await existing_columns(conn, table):
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN client VARCHAR(16) NOT NULL DEFAULT 'stable'"))

import logging

from sqlalchemy import text

from db.migrations._utils import existing_columns, table_exists
from db.models.player_snapshot import PlayerSnapshot

logger = logging.getLogger(__name__)


async def run_player_snapshots_migration(engine):
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: PlayerSnapshot.__table__.create(sync_conn, checkfirst=True)
        )
        if await table_exists(conn, "players") and "country_rank" not in await existing_columns(conn, "players"):
            await conn.execute(text("ALTER TABLE players ADD COLUMN country_rank INTEGER"))
            logger.info("Migration: added column players.country_rank")
        logger.debug("Migration: ensured table player_snapshots exists")

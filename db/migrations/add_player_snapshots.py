import logging

from db.models.player_snapshot import PlayerSnapshot

logger = logging.getLogger(__name__)


async def run_player_snapshots_migration(engine):
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: PlayerSnapshot.__table__.create(sync_conn, checkfirst=True)
        )
        logger.debug("Migration: ensured table player_snapshots exists")

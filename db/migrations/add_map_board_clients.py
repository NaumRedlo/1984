from db.migrations._utils import add_column, table_exists
from db.models.map_attempt import UserMapAttempt
from db.models.player import Player


async def run_map_board_clients_migration(engine) -> None:
    async with engine.begin() as conn:
        if await table_exists(conn, UserMapAttempt.__tablename__):
            await add_column(conn, UserMapAttempt.__table__.c.score_client)
            await add_column(conn, UserMapAttempt.__table__.c.client_score)
        if await table_exists(conn, Player.__tablename__):
            await add_column(conn, Player.__table__.c.map_board_client)

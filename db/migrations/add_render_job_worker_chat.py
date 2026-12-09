from db.migrations._utils import add_column, table_exists
from db.models.render_job import RenderJob


async def run_render_job_worker_chat_migration(engine) -> None:
    async with engine.begin() as conn:
        if await table_exists(conn, RenderJob.__tablename__):
            await add_column(conn, RenderJob.__table__.c.worker_chat_id)

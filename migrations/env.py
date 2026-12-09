import asyncio

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.settings import Settings


def migrate(conn: Connection) -> None:
    context.configure(connection=conn)
    with context.begin_transaction():
        context.run_migrations()


async def run() -> None:
    options = context.get_x_argument(as_dictionary=True)
    if options and options != {"test": "1"}:
        raise ValueError("для тестовой базы используй -x test=1")
    url = Settings().database(testing=bool(options))
    engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.connect() as conn:
            await conn.run_sync(migrate)
    finally:
        await engine.dispose()


asyncio.run(run())

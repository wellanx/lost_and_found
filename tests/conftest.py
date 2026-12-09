from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.settings import Settings


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    db = create_async_engine(Settings().database(testing=True), hide_parameters=True)
    try:
        yield db
    finally:
        await db.dispose()

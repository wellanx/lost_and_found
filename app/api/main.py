from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.adapters import time
from app.adapters.time_buttons import Buttons, Click
from app.core.settings import Settings
from app.services.dispatch import dispatch
from app.services.photos import Photos


def create_app(settings: Settings, engine: AsyncEngine | None = None) -> FastAPI:
    buttons = Buttons.configured(settings)
    db = engine

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal db
        if buttons and engine is None:
            db = create_async_engine(settings.database(), pool_pre_ping=True, hide_parameters=True)
        try:
            yield
        finally:
            if db is not None and engine is None:
                await db.dispose()

    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @api.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    if buttons:

        @api.post("/time/actions")
        async def callback(click: Click) -> dict[str, object]:
            assert buttons is not None and db is not None
            event = buttons.parse(click)
            if event is None:
                raise HTTPException(403, "кнопка недоступна")
            try:
                async with time.client(settings) as api_client:
                    photos = Photos.configured(
                        settings, lambda file: time.download(api_client, file)
                    )
                    screen = await dispatch(db, event, photos)
                    if screen and screen.image:
                        await time.reply(api_client, event, screen, buttons)
                        return {"ephemeral_text": "фото в новом сообщении."}
            except (SQLAlchemyError, OSError, TimeoutError, httpx.HTTPError):
                raise HTTPException(503, "не удалось проверить действие") from None
            if screen is None:
                return {"ephemeral_text": "эта кнопка уже недоступна. напиши «меню»."}
            return {"update": {"message": screen.numbered(), "props": buttons.props(event, screen)}}

    return api


app = create_app(Settings())

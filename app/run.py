import argparse
import asyncio
import logging
from uuid import uuid4

import httpx
import structlog
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from websockets.exceptions import WebSocketException

from app.adapters import telegram, time
from app.adapters.time_buttons import Buttons
from app.core.settings import Platform, Settings
from app.domain.events import Button, Event, Screen
from app.services.dispatch import dispatch
from app.services.photos import Photos

log = structlog.get_logger()


def failure(platform: Platform, error: Exception) -> None:
    log.warning("ошибка", operation=uuid4().hex, platform=platform, error=type(error).__name__)


async def handle(engine: AsyncEngine, event: Event, photos: Photos | None = None) -> Screen | None:
    try:
        return await dispatch(engine, event, photos)
    except (SQLAlchemyError, OSError, TimeoutError) as error:
        failure(event.platform, error)
        return Screen(
            "пока не удалось проверить публикацию. открой свои объявления.",
            (Button("проверить ещё раз", "mine", "повторить"),),
        )


async def poll(settings: Settings, engine: AsyncEngine) -> None:
    async with Bot(settings.telegram_bot_token.get_secret_value()) as bot:
        photos = Photos.configured(settings, lambda file: telegram.download(bot, file))
        offset = None
        while True:
            try:
                updates = await bot.get_updates(
                    offset=offset, timeout=25, allowed_updates=["message", "callback_query"]
                )
                for update in updates:
                    event = telegram.parse(update, bot.id)
                    if event:
                        await telegram.acknowledge(bot, update)
                        screen = await handle(engine, event, photos)
                        if screen:
                            await telegram.reply(bot, event, update, screen)
                    offset = update.update_id + 1
            except (TelegramAPIError, TimeoutError) as error:
                failure("telegram", error)
                await asyncio.sleep(5)


async def listen(settings: Settings, engine: AsyncEngine) -> None:
    buttons = Buttons.configured(settings)
    async with time.client(settings) as api:
        photos = Photos.configured(settings, lambda file: time.download(api, file))
        delay = 1
        while True:
            try:
                bot_id = await time.identity(api)
                async with time.socket(api) as ws:
                    async for raw in ws:
                        delay = 1
                        event = time.parse(raw, bot_id)
                        if event and (screen := await handle(engine, event, photos)):
                            try:
                                await time.reply(api, event, screen, buttons)
                            except httpx.HTTPError as error:
                                failure("time", error)
            except (httpx.HTTPError, WebSocketException, OSError, ValueError) as error:
                failure("time", error)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


async def run(platform: Platform) -> None:
    settings = Settings()
    token = settings.time_bot_token if platform == "time" else settings.telegram_bot_token
    if not token:
        raise SystemExit("укажи токен выбранного бота в .env")
    engine = create_async_engine(settings.database(), pool_pre_ping=True, hide_parameters=True)
    try:
        runner = listen if platform == "time" else poll
        await runner(settings, engine)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("platform", choices=("time", "telegram"))
    logging.disable(logging.CRITICAL)
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ]
    )
    try:
        asyncio.run(run(parser.parse_args().platform))
    except KeyboardInterrupt:
        pass

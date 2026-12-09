"""проверка доступа без чтения переписки и отправки сообщений."""

import asyncio
import logging
import sys

import httpx
from aiogram import Bot

from app.adapters import time
from app.core.settings import Settings


async def probe(settings: Settings) -> bool:
    configured = False
    ok = True
    if settings.time_bot_token:
        configured = True
        try:
            async with time.client(settings) as api:
                await time.identity(api)
                print("time · доступ к аккаунту бота подтверждён")
                for attempt in range(2):
                    async with time.socket(api):
                        print(f"time · подключение {attempt + 1}, получено hello")
        except httpx.HTTPStatusError as error:
            print("time · ответ сервера", error.response.status_code)
            ok = False
        except Exception as error:  # noqa: BLE001 — скрываем данные ответа и адрес с токеном
            print("time · ошибка проверки", type(error).__name__)
            ok = False
    if settings.telegram_bot_token:
        configured = True
        try:
            async with Bot(settings.telegram_bot_token.get_secret_value()) as bot:
                await bot.get_me()
                print("telegram · доступ к аккаунту бота подтверждён")
        except Exception as error:  # noqa: BLE001 — скрываем данные ответа и адрес с токеном
            print("telegram · ошибка проверки", type(error).__name__)
            ok = False
    if not configured:
        print("укажи токен бота в .env")
    return configured and ok


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    sys.exit(0 if asyncio.run(probe(Settings())) else 1)

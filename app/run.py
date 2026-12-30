import argparse
import asyncio
import inspect
import logging
from collections.abc import Coroutine
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from uuid import uuid4

import httpx
import structlog
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import WebSocketException

from app.adapters import telegram, time
from app.adapters.time_buttons import Buttons
from app.core.settings import Platform, Settings
from app.domain.events import Button, Event, Screen
from app.services.browse import confirm_catalog_delivery, rollback_batch
from app.services.dispatch import (
    PendingVisualQuery,
    begin_dispatch,
    dispatch,
    finish_visual_dispatch,
    is_replayed_event,
)
from app.services.ops import record_heartbeat
from app.services.photos import Photos, cleanup_loop
from app.services.visual_search import VisualSearch

log = structlog.get_logger()


def failure(platform: Platform, error: Exception) -> None:
    log.warning("ошибка", operation=uuid4().hex, platform=platform, error=type(error).__name__)


def _rollback_handler(engine: AsyncEngine, event: Event) -> telegram.StreamFailureHandler:
    async def on_failure(token: str, undelivered: list[int], seq: int) -> None:
        await rollback_batch(engine, event.platform, event.actor, token, undelivered, seq)

    return on_failure


def _delivery_handler(engine: AsyncEngine, event: Event) -> telegram.DeliveryConfirmHandler:
    async def on_delivered(delivered: list[int], baseline: tuple[datetime, int] | None) -> None:
        await confirm_catalog_delivery(engine, event.platform, event.actor, delivered, baseline)

    return on_delivered


def _db_error_screen() -> Screen:
    return Screen(
        "пока не удалось проверить публикацию. открой свои объявления.",
        (Button("проверить ещё раз", "mine", "повторить"),),
    )


async def handle(
    engine: AsyncEngine,
    event: Event,
    photos: Photos | None = None,
    visual: VisualSearch | None = None,
) -> Screen | None:
    try:
        return await dispatch(engine, event, photos, visual)
    except (SQLAlchemyError, OSError, TimeoutError) as error:
        failure(event.platform, error)
        return _db_error_screen()


async def _begin_handle(
    engine: AsyncEngine,
    event: Event,
    photos: Photos | None = None,
    visual: VisualSearch | None = None,
) -> tuple[Screen | PendingVisualQuery | None, bool]:
    try:
        outcome = await begin_dispatch(engine, event, photos, visual)
        return outcome, outcome is not None
    except (SQLAlchemyError, OSError, TimeoutError) as error:
        failure(event.platform, error)
        return _db_error_screen(), False


async def _is_replayed(engine: AsyncEngine, event: Event) -> bool:
    try:
        return await is_replayed_event(engine, event)
    except (SQLAlchemyError, OSError, TimeoutError):
        return False


async def _finish_handle(
    engine: AsyncEngine,
    platform: Platform,
    pending: PendingVisualQuery,
    photos: Photos | None = None,
    visual: VisualSearch | None = None,
) -> Screen | None:
    try:
        return await finish_visual_dispatch(engine, pending, photos, visual)
    except (SQLAlchemyError, OSError, TimeoutError) as error:
        failure(platform, error)
        return _db_error_screen()


async def _yield_once() -> None:
    """отдаёт один тик циклу событий без вызова asyncio.sleep."""
    fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(fut.set_result, None)
    await fut


class _VisualJobs:
    """ведёт фоновые задачи визуального поиска по одной на аккаунт, отменяя устаревшие."""

    def __init__(self) -> None:
        self._active: dict[str, tuple[asyncio.Task[None], str]] = {}
        self._cancelled: set[asyncio.Task[None]] = set()

    def has_active(self, actor: str) -> bool:
        entry = self._active.get(actor)
        return entry is not None and not entry[0].done()

    def cancel_actor(self, actor: str, *, incoming_album: str | None = None) -> None:
        entry = self._active.get(actor)
        if entry is None:
            return
        task, active_album = entry
        if incoming_album and active_album and incoming_album == active_album:
            return
        self._active.pop(actor, None)
        if not task.done():
            self._cancelled.add(task)
            task.add_done_callback(self._cancelled.discard)
            task.cancel()

    async def start(
        self,
        actor: str,
        album: str,
        coro: Coroutine[object, object, None],
    ) -> None:
        self.cancel_actor(actor)
        task = asyncio.create_task(coro)
        self._active[actor] = (task, album)

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            cur = self._active.get(actor)
            if cur is not None and cur[0] is done_task:
                self._active.pop(actor, None)

        task.add_done_callback(_cleanup)
        await _yield_once()

    async def drain(self) -> None:
        cur = asyncio.current_task()
        externally_cancelled = cur is not None and cur.cancelling() > 0
        pending = [task for task, _ in self._active.values() if not task.done()]
        cancelled = [task for task in self._cancelled if not task.done()]
        if externally_cancelled:
            for task in pending:
                task.cancel()
        to_wait = pending + cancelled
        if to_wait:
            await asyncio.gather(*to_wait, return_exceptions=True)
        self._active.clear()
        self._cancelled.clear()


async def heartbeat(
    engine: AsyncEngine, service: Platform, *, status: str = "ok", err: str = ""
) -> None:
    try:
        async with engine.begin() as conn:
            await record_heartbeat(conn, service, status=status, last_error=err)
    except (SQLAlchemyError, OSError):
        pass


def start_cleanup(tasks: asyncio.TaskGroup, photos: Photos | None, engine: AsyncEngine) -> None:
    if photos:
        tasks.create_task(cleanup_loop(photos.store, engine))


async def _send_telegram_screen(
    bot: Bot,
    engine: AsyncEngine,
    event: Event,
    update: Update,
    screen: Screen | None,
) -> None:
    toast: str | None = None
    if screen and screen.messages:
        await telegram.acknowledge(bot, update)
        await telegram.reply(
            bot,
            event,
            update,
            screen,
            on_stream_failure=_rollback_handler(engine, event),
            on_stream_delivered=_delivery_handler(engine, event),
        )
    elif screen:
        try:
            toast = await telegram.reply(
                bot,
                event,
                update,
                screen,
                on_stream_failure=_rollback_handler(engine, event),
                on_stream_delivered=_delivery_handler(engine, event),
            )
        finally:
            await telegram.acknowledge(bot, update, text=toast)
    else:
        await telegram.acknowledge(bot, update)


async def _finish_telegram_visual(
    bot: Bot,
    engine: AsyncEngine,
    event: Event,
    update: Update,
    pending: PendingVisualQuery,
    photos: Photos | None,
    visual: VisualSearch | None,
) -> None:
    try:
        screen = await _finish_handle(engine, "telegram", pending, photos, visual)
        if screen is not None:
            await _send_telegram_screen(bot, engine, event, update, screen)
    except (TelegramAPIError, TimeoutError, OSError) as error:
        failure("telegram", error)


async def _deliver_telegram_event(
    bot: Bot,
    engine: AsyncEngine,
    event: Event,
    update: Update,
    photos: Photos | None,
    visual: VisualSearch | None,
    jobs: _VisualJobs,
) -> None:
    outcome, accepted = await _begin_handle(engine, event, photos, visual)
    if isinstance(outcome, PendingVisualQuery):
        await jobs.start(
            event.actor,
            event.album or "",
            _finish_telegram_visual(bot, engine, event, update, outcome, photos, visual),
        )
        return
    if accepted:
        jobs.cancel_actor(event.actor, incoming_album=event.album)
    await _send_telegram_screen(bot, engine, event, update, outcome)


async def poll(
    settings: Settings,
    engine: AsyncEngine,
    *,
    group_debounce: float = 0.6,
    group_max_wait: float = 2.0,
) -> None:
    async with (
        Bot(settings.telegram_bot_token.get_secret_value()) as bot,
        asyncio.TaskGroup() as tasks,
    ):
        photos = Photos.configured(settings, lambda file: telegram.download(bot, file))
        visual = VisualSearch.configured(settings)
        collector = telegram.MediaGroupCollector(debounce=group_debounce, max_wait=group_max_wait)
        jobs = _VisualJobs()
        start_cleanup(tasks, photos, engine)
        offset = None
        try:
            while True:
                try:
                    if collector.has_pending:
                        for ready_ev, ready_upd in collector.flush_due():
                            await _deliver_telegram_event(
                                bot, engine, ready_ev, ready_upd, photos, visual, jobs
                            )
                    poll_timeout = 0 if collector.has_pending else 25
                    updates = await bot.get_updates(
                        offset=offset,
                        timeout=poll_timeout,
                        allowed_updates=["message", "callback_query"],
                    )
                    if not collector.has_pending:
                        await heartbeat(engine, "telegram")
                    for update in updates:
                        event = telegram.parse(update, bot.id)
                        if event:
                            has_job = jobs.has_active(event.actor)
                            if (has_job or collector.has_pending) and await _is_replayed(
                                engine, event
                            ):
                                await telegram.acknowledge(bot, update)
                                offset = update.update_id + 1
                                continue
                            if has_job and collector.is_groupable(event):
                                jobs.cancel_actor(event.actor, incoming_album=event.album)
                            for ready_ev, ready_upd in collector.push(event, update):
                                await _deliver_telegram_event(
                                    bot, engine, ready_ev, ready_upd, photos, visual, jobs
                                )
                        offset = update.update_id + 1
                    if collector.has_pending:
                        for ready_ev, ready_upd in collector.flush_due():
                            await _deliver_telegram_event(
                                bot, engine, ready_ev, ready_upd, photos, visual, jobs
                            )
                        if not updates and (wait := collector.next_deadline()) is not None:
                            await asyncio.sleep(min(wait, 0.1))
                except (TelegramAPIError, TimeoutError) as error:
                    failure("telegram", error)
                    await heartbeat(engine, "telegram", status="error", err=type(error).__name__)
                    await asyncio.sleep(5)
        finally:
            await jobs.drain()


async def _keep_time_heartbeat(
    ws: ClientConnection, engine: AsyncEngine, *, interval: float = 30.0
) -> None:
    """периодически проверяет живой websocket time через ping/pong и обновляет heartbeat."""
    ping_fn = getattr(ws, "ping", None)
    if not inspect.iscoroutinefunction(ping_fn):
        return
    try:
        while True:
            await asyncio.sleep(interval)
            pong = await ping_fn()
            if inspect.isawaitable(pong):
                await asyncio.wait_for(pong, timeout=10.0)
            await heartbeat(engine, "time")
    except (WebSocketException, OSError, TimeoutError):
        close_fn = getattr(ws, "close", None)
        if inspect.iscoroutinefunction(close_fn):
            with suppress(WebSocketException, OSError, TimeoutError):
                await close_fn()


async def _finish_time_visual(
    api: httpx.AsyncClient,
    engine: AsyncEngine,
    event: Event,
    pending: PendingVisualQuery,
    buttons: Buttons | None,
    bot_id: str,
    photos: Photos | None,
    visual: VisualSearch | None,
) -> None:
    screen = await _finish_handle(engine, "time", pending, photos, visual)
    if screen is None:
        return
    try:
        await time.reply(
            api,
            event,
            screen,
            buttons,
            on_stream_failure=_rollback_handler(engine, event),
            on_stream_delivered=_delivery_handler(engine, event),
            bot_id=bot_id,
        )
    except httpx.HTTPError as error:
        failure("time", error)


async def listen(settings: Settings, engine: AsyncEngine) -> None:
    buttons = Buttons.configured(settings)
    async with time.client(settings) as api, asyncio.TaskGroup() as tasks:
        photos = Photos.configured(settings, lambda file: time.download(api, file))
        visual = VisualSearch.configured(settings)
        jobs = _VisualJobs()
        start_cleanup(tasks, photos, engine)
        delay = 1
        handles: dict[str, str] = {}
        try:
            while True:
                try:
                    bot_id = await time.identity(api)
                    async with time.socket(api) as ws:
                        await heartbeat(engine, "time")
                        hb_task = asyncio.create_task(_keep_time_heartbeat(ws, engine))
                        try:
                            async for raw in ws:
                                delay = 1
                                event = time.parse(raw, bot_id)
                                if event and buttons is not None:
                                    event = replace(event, interactive=True)
                                if event and not event.handle:
                                    if event.actor not in handles:
                                        handles[event.actor] = await time.username(api, event.actor)
                                    if handles[event.actor]:
                                        event = replace(event, handle=handles[event.actor])
                                if not event:
                                    continue
                                outcome, accepted = await _begin_handle(
                                    engine, event, photos, visual
                                )
                                if isinstance(outcome, PendingVisualQuery):
                                    await jobs.start(
                                        event.actor,
                                        event.album or "",
                                        _finish_time_visual(
                                            api,
                                            engine,
                                            event,
                                            outcome,
                                            buttons,
                                            bot_id,
                                            photos,
                                            visual,
                                        ),
                                    )
                                else:
                                    if accepted:
                                        jobs.cancel_actor(event.actor, incoming_album=event.album)
                                    if outcome is not None:
                                        try:
                                            await time.reply(
                                                api,
                                                event,
                                                outcome,
                                                buttons,
                                                on_stream_failure=_rollback_handler(engine, event),
                                                on_stream_delivered=_delivery_handler(
                                                    engine, event
                                                ),
                                                bot_id=bot_id,
                                            )
                                        except httpx.HTTPError as error:
                                            failure("time", error)
                        finally:
                            hb_task.cancel()
                            with suppress(asyncio.CancelledError):
                                await hb_task
                except (httpx.HTTPError, WebSocketException, OSError, ValueError) as error:
                    failure("time", error)
                    await heartbeat(engine, "time", status="error", err=type(error).__name__)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
        finally:
            await jobs.drain()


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

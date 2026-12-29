"""отдельный фоновый процесс worker: обработка outbox, совпадения, доставка и напоминания."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
import structlog
from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.adapters import telegram, time
from app.adapters.time_buttons import Buttons
from app.core.settings import Platform, Settings
from app.domain.events import Event, Screen
from app.domain.storage import MOSCOW
from app.infrastructure.photos import S3
from app.services.channels import (
    ChannelDeliveryStats,
    ChannelPostPayload,
    ChannelSender,
    deliver_channel_posts,
    enqueue_channel_posts,
    resolve_telegram_target,
)
from app.services.matching import match_for_listing
from app.services.notifications import (
    DeliveryStats,
    PermanentDeliveryError,
    Sender,
    TransientDeliveryError,
    UnknownDeliveryError,
    deliver_due,
    send_daily_digests,
)
from app.services.photos import Store
from app.services.reminders import MaintenanceStats, run_maintenance
from app.services.visual_search import (
    VisualSearch,
    VisualSearchUnavailableError,
    index_missing_embeddings,
)

log = structlog.get_logger()


@dataclass(frozen=True)
class WorkerCycle:
    outbox_processed: int = 0
    matches_created: int = 0
    delivery: DeliveryStats = field(default_factory=DeliveryStats)
    digest: DeliveryStats = field(default_factory=DeliveryStats)
    maintenance: MaintenanceStats = field(default_factory=MaintenanceStats)
    channel_posts: ChannelDeliveryStats = field(default_factory=ChannelDeliveryStats)
    embeddings_indexed: int = 0
    paused: bool = False


async def process_outbox(
    engine: AsyncEngine,
    *,
    now: datetime | None = None,
    digest_hour: int = 19,
    limit: int = 200,
    settings: Settings | None = None,
) -> tuple[int, int]:
    now_ts = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    processed = matches_created = 0
    while True:
        batch_count = 0
        async with engine.begin() as conn:
            rows = (
                await conn.execute(
                    text("""
                SELECT id, listing_id, kind FROM outbox
                WHERE processed_at IS NULL AND next_attempt_at <= :now
                ORDER BY id LIMIT :limit
                FOR UPDATE SKIP LOCKED
            """),
                    {"now": now_ts, "limit": limit},
                )
            ).all()
            batch_count = len(rows)
            for r in rows:
                try:
                    if r.kind in ("published", "updated", "restored"):
                        matches_created += await match_for_listing(
                            conn, int(r.listing_id), now=now_ts, digest_hour=digest_hour
                        )
                    if r.kind == "published" and settings is not None:
                        await enqueue_channel_posts(conn, int(r.listing_id), settings, now=now_ts)
                    await conn.execute(
                        text("UPDATE outbox SET processed_at=:now, last_error='' WHERE id=:id"),
                        {"id": r.id, "now": now_ts},
                    )
                    processed += 1
                except Exception as err:  # noqa: BLE001
                    await conn.execute(
                        text("""
                        UPDATE outbox SET attempts=attempts+1, last_error=:err,
                            next_attempt_at=:due
                        WHERE id=:id
                    """),
                        {
                            "id": r.id,
                            "err": type(err).__name__,
                            "due": now_ts + timedelta(minutes=2),
                        },
                    )
        if batch_count < limit:
            break
    return processed, matches_created


async def _notifications_paused(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        has_flags = await conn.scalar(text("SELECT to_regclass('public.system_flags') IS NOT NULL"))
        if not has_flags:
            return False
        return bool(
            await conn.scalar(
                text("SELECT enabled FROM system_flags WHERE key='pause_notifications'")
            )
        )


async def run_once(
    engine: AsyncEngine,
    sender: Sender,
    settings: Settings,
    *,
    now: datetime | None = None,
    run_maint: bool = True,
    channel_sender: ChannelSender | None = None,
    photo_store: Store | None = None,
    bot_usernames: dict[Platform, str] | None = None,
    visual: VisualSearch | None = None,
) -> WorkerCycle:
    now_ts = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    if await _notifications_paused(engine):
        return WorkerCycle(paused=True)
    processed, matches = await process_outbox(
        engine, now=now_ts, digest_hour=settings.digest_hour_msk, settings=settings
    )
    maint = MaintenanceStats()
    if run_maint:
        async with engine.begin() as conn:
            maint = await run_maintenance(conn, settings, now=now_ts)
    total_delivery = DeliveryStats()
    while True:
        batch = await deliver_due(
            engine, sender, now=now_ts, dry_run=settings.dry_run_delivery, limit=100
        )
        total_delivery = DeliveryStats(
            sent=total_delivery.sent + batch.sent,
            cancelled=total_delivery.cancelled + batch.cancelled,
            retried=total_delivery.retried + batch.retried,
            failed=total_delivery.failed + batch.failed,
            unknown=total_delivery.unknown + batch.unknown,
        )
        if batch.sent + batch.cancelled + batch.retried + batch.failed + batch.unknown < 100:
            break
    digest = await send_daily_digests(engine, sender, now=now_ts, dry_run=settings.dry_run_delivery)
    channel_stats = ChannelDeliveryStats()
    if channel_sender is not None:
        channel_stats = await deliver_channel_posts(
            engine,
            channel_sender,
            photo_store=photo_store,
            now=now_ts,
            dry_run=settings.dry_run_delivery,
            bot_usernames=bot_usernames,
        )
    embeddings_indexed = 0
    if photo_store is not None and visual is not None:
        try:
            embeddings_indexed = await index_missing_embeddings(
                engine,
                photo_store,
                visual.embedder,
                limit=20,
                detector=visual.detector,
                max_catalog_regions=visual.max_catalog_regions,
            )
        except VisualSearchUnavailableError:
            pass
    async with engine.begin() as conn:
        from app.services.ops import record_heartbeat

        await record_heartbeat(conn, "worker", status="ok")
    return WorkerCycle(
        outbox_processed=processed,
        matches_created=matches,
        delivery=total_delivery,
        digest=digest,
        maintenance=maint,
        channel_posts=channel_stats,
        embeddings_indexed=embeddings_indexed,
    )


def build_sender(
    settings: Settings,
    tg_bot: Bot | None,
    time_api: httpx.AsyncClient | None,
    time_buttons: Buttons | None,
) -> Sender:
    async def send(platform: Platform, chat_id: str, screen: Screen) -> None:
        if platform == "telegram":
            if tg_bot is None:
                raise TransientDeliveryError("telegram adapter disabled")
            try:
                await tg_bot.send_message(
                    int(chat_id),
                    telegram.render_html(screen.text),
                    parse_mode="HTML",
                    reply_markup=telegram.keyboard(screen) if screen.buttons else None,
                )
            except (TelegramForbiddenError, TelegramBadRequest) as err:
                raise PermanentDeliveryError(type(err).__name__) from None
            except (TelegramRetryAfter, TelegramNetworkError) as err:
                raise TransientDeliveryError(type(err).__name__) from None
            except TelegramAPIError as err:
                raise TransientDeliveryError(type(err).__name__) from None
        else:
            if time_api is None:
                raise TransientDeliveryError("time adapter disabled")
            actor_id = getattr(chat_id, "actor", "") or "worker"
            fake_event = Event("time", actor_id, str(chat_id), "notify")
            try:
                await time.reply(time_api, fake_event, screen, time_buttons)
            except httpx.ReadTimeout:
                raise UnknownDeliveryError("ReadTimeout") from None
            except httpx.HTTPStatusError as err:
                code = err.response.status_code
                if 400 <= code < 500 and code != 429:
                    raise PermanentDeliveryError(f"HTTP{code}") from None
                raise TransientDeliveryError(f"HTTP{code}") from None
            except httpx.HTTPError as err:
                raise TransientDeliveryError(type(err).__name__) from None

    return send


def build_channel_sender(
    engine: AsyncEngine,
    tg_bot: Bot | None,
    time_api: httpx.AsyncClient | None,
    bot_usernames: dict[Platform, str],
) -> ChannelSender:
    time_bot_id: list[str] = []
    time_channels: dict[str, str] = {}

    async def send_channel(platform: Platform, target: str, payload: ChannelPostPayload) -> str:
        if platform == "telegram":
            if tg_bot is None:
                raise TransientDeliveryError("telegram adapter disabled")
            if "telegram" not in bot_usernames:
                try:
                    me = await tg_bot.get_me()
                    if me.username:
                        bot_usernames["telegram"] = me.username
                except (TelegramAPIError, OSError, TimeoutError):
                    pass
            async with engine.connect() as conn:
                chat_id = await resolve_telegram_target(conn, target)
            tg_user = bot_usernames.get("telegram", "")
            url_btn = (
                (
                    f"открыть №{payload.listing_id} в боте",
                    f"https://t.me/{tg_user}?start=item_{payload.listing_id}",
                )
                if tg_user
                else None
            )
            try:
                return await telegram.post_to_channel(
                    tg_bot,
                    chat_id,
                    payload.text,
                    image=payload.image,
                    url_button=url_btn,
                )
            except (TelegramForbiddenError, TelegramBadRequest) as err:
                raise PermanentDeliveryError(type(err).__name__) from None
            except (TelegramRetryAfter, TelegramNetworkError, TelegramAPIError) as err:
                raise TransientDeliveryError(type(err).__name__) from None
        else:
            if time_api is None:
                raise TransientDeliveryError("time adapter disabled")
            try:
                if not time_bot_id:
                    bid, handle = await time.bot_profile(time_api)
                    time_bot_id.append(bid)
                    if handle:
                        bot_usernames["time"] = handle
                channel_id = time_channels.get(target)
                if not channel_id:
                    channel_id = await time.resolve_channel(time_api, target, time_bot_id[0])
                    time_channels[target] = channel_id
                return await time.post_to_channel(
                    time_api, channel_id, payload.text, image=payload.image
                )
            except httpx.HTTPStatusError as err:
                code = err.response.status_code
                if 400 <= code < 500 and code != 429:
                    raise PermanentDeliveryError(f"HTTP{code}") from None
                raise TransientDeliveryError(f"HTTP{code}") from None
            except (httpx.HTTPError, ValueError, KeyError) as err:
                raise TransientDeliveryError(type(err).__name__) from None

    return send_channel


async def run_worker(settings: Settings) -> None:
    engine = create_async_engine(settings.database(), pool_pre_ping=True, hide_parameters=True)
    buttons = Buttons.configured(settings)
    tg_bot = (
        Bot(settings.telegram_bot_token.get_secret_value()) if settings.telegram_bot_token else None
    )
    time_api = time.client(settings) if settings.time_bot_token else None
    photo_store = S3(settings) if settings.s3_endpoint else None
    visual = VisualSearch.configured(settings)
    bot_usernames: dict[Platform, str] = {}
    if tg_bot is not None:
        try:
            me = await tg_bot.get_me()
            if me.username:
                bot_usernames["telegram"] = me.username
        except (TelegramAPIError, OSError, TimeoutError):
            pass
    if time_api is not None:
        try:
            _, handle = await time.bot_profile(time_api)
            if handle:
                bot_usernames["time"] = handle
        except (httpx.HTTPError, ValueError, OSError, TimeoutError):
            pass
    sender = build_sender(settings, tg_bot, time_api, buttons)
    channel_sender = build_channel_sender(engine, tg_bot, time_api, bot_usernames)
    try:
        while True:
            try:
                await run_once(
                    engine,
                    sender,
                    settings,
                    channel_sender=channel_sender,
                    photo_store=photo_store,
                    bot_usernames=bot_usernames,
                    visual=visual,
                )
            except (SQLAlchemyError, OSError, TimeoutError) as err:
                log.warning("worker_error", error=type(err).__name__)
            await asyncio.sleep(0.5)
    finally:
        if tg_bot:
            await tg_bot.session.close()
        if time_api:
            await time_api.aclose()
        await engine.dispose()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ]
    )
    try:
        asyncio.run(run_worker(Settings()))
    except KeyboardInterrupt:
        pass

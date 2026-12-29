"""кросспостинг новых публикаций («нашёл» и «ищу») в настроенные каналы time и telegram."""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.settings import Platform, Settings
from app.dialogs.cards import description
from app.domain.items import Item
from app.domain.photos import allowed
from app.domain.storage import MOSCOW, public_title
from app.infrastructure.photos import STORAGE_ERRORS
from app.services.notifications import (
    RETRY_DELAYS_SEC,
    PermanentDeliveryError,
    TransientDeliveryError,
)
from app.services.photos import Store


@dataclass(frozen=True)
class ChannelPostPayload:
    listing_id: int
    kind: str
    text: str
    image: bytes | None = None


@dataclass(frozen=True)
class ChannelDeliveryStats:
    sent: int = 0
    cancelled: int = 0
    retried: int = 0
    failed: int = 0


type ChannelSender = Callable[[Platform, str, ChannelPostPayload], Awaitable[str]]


def render_channel_post(item: Item, *, bot_username: str = "") -> str:
    """формирует публичный пост для канала (без приватных полей, фото и реквизитов документов)."""
    title = public_title(item)
    if item.kind == "lost":
        header = f"**🔴 ищут вещь · №{item.id} · {title}**"
        prompt = "видел или нашёл?"
    else:
        header = f"**🟢 новая находка · №{item.id} · {title}**"
        prompt = "нашёл своё?"
    body = description(item)
    handle = bot_username.strip().lstrip("@")
    if handle:
        footer = f"{prompt} напиши боту @{handle} номер **№{item.id}**"
    else:
        footer = f"{prompt} открой бота и отправь **№{item.id}**"
    parts = [header]
    if body:
        parts.append(body)
    parts.append(footer)
    return "\n\n".join(parts)


async def enqueue_channel_posts(
    conn: AsyncConnection,
    listing_id: int,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> int:
    """ставит в очередь отправку новой публикации в настроенные каналы time и telegram."""
    targets: list[tuple[Platform, str]] = []
    if t := settings.time_feed_channel.strip():
        targets.append(("time", t))
    if tg := settings.telegram_feed_channel.strip():
        targets.append(("telegram", tg))
    if not targets:
        return 0
    has_tbl = await conn.scalar(text("SELECT to_regclass('public.channel_posts') IS NOT NULL"))
    if not has_tbl:
        return 0
    due = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    created = 0
    for platform, target in targets:
        inserted = await conn.scalar(
            text("""
            INSERT INTO channel_posts(listing_id, platform, target, next_attempt_at)
            VALUES (:lid, :platform, :target, :due)
            ON CONFLICT (listing_id, platform) DO NOTHING
            RETURNING id
        """),
            {"lid": listing_id, "platform": platform, "target": target, "due": due},
        )
        if inserted:
            created += 1
    return created


async def resolve_telegram_target(conn: AsyncConnection, target: str) -> int | str:
    """определяет chat_id для telegram: числовой id, @username из user_accounts или публичный @канал."""
    clean = target.strip()
    if re.fullmatch(r"-?\d+", clean):
        return int(clean)
    if clean.startswith("@"):
        handle = clean.lstrip("@")
        chat_id = await conn.scalar(
            text("""
            SELECT chat_id FROM user_accounts
            WHERE platform='telegram' AND lower(handle)=lower(:h) AND chat_id <> ''
            ORDER BY id DESC LIMIT 1
        """),
            {"h": handle},
        )
        if chat_id and re.fullmatch(r"-?\d+", str(chat_id)):
            return int(chat_id)
    return clean


async def _load_active_item(
    conn: AsyncConnection, listing_id: int
) -> tuple[Item | None, tuple[str, str] | None]:
    row = (
        (
            await conn.execute(
                text("""
        SELECT id, author_id, title, place, storage, version, status, found_on, inventoried_on,
               features, published_at, kind, resolution, staff_confirmed, needs_check, merged_into_id,
               storage_info-'question' AS storage_info,
               (SELECT count(*) FROM listing_photos WHERE listing_id=listings.id AND state='approved') AS photo_count
        FROM listings WHERE id=:id
    """),
                {"id": listing_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return None, None
    item = Item(**row)
    if item.status != "active":
        return None, None
    photo_ref: tuple[str, str] | None = None
    if item.photo_count and allowed(item):
        prow = (
            await conn.execute(
                text("""
            SELECT object_key, digest FROM listing_photos
            WHERE listing_id=:id AND position=1 AND state='approved'
        """),
                {"id": listing_id},
            )
        ).one_or_none()
        if prow:
            photo_ref = (str(prow.object_key), str(prow.digest))
    return item, photo_ref


async def deliver_channel_posts(
    engine: AsyncEngine,
    sender: ChannelSender,
    *,
    photo_store: Store | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    limit: int = 50,
    bot_usernames: dict[Platform, str] | None = None,
) -> ChannelDeliveryStats:
    """доставляет ожидающие кросспосты в каналы с проверкой актуальности и повторами."""
    now_ts = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    async with engine.begin() as conn:
        has_tbl = await conn.scalar(text("SELECT to_regclass('public.channel_posts') IS NOT NULL"))
        if not has_tbl:
            return ChannelDeliveryStats()
        rows = (
            await conn.execute(
                text("""
            SELECT id, listing_id, platform, target, attempts, max_attempts
            FROM channel_posts
            WHERE status='pending' AND next_attempt_at <= :now
            ORDER BY next_attempt_at, id
            LIMIT :limit
            FOR UPDATE SKIP LOCKED
        """),
                {"now": now_ts, "limit": limit},
            )
        ).all()
        batch: list[tuple[int, Platform, str, int, int, Item, tuple[str, str] | None]] = []
        cancelled = 0
        for r in rows:
            item, photo_ref = await _load_active_item(conn, int(r.listing_id))
            if item is None:
                await conn.execute(
                    text("UPDATE channel_posts SET status='cancelled' WHERE id=:id"),
                    {"id": r.id},
                )
                cancelled += 1
                continue
            await conn.execute(
                text("UPDATE channel_posts SET next_attempt_at=:hold WHERE id=:id"),
                {"id": r.id, "hold": now_ts + timedelta(minutes=2)},
            )
            batch.append(
                (
                    int(r.id),
                    r.platform,
                    str(r.target),
                    int(r.attempts),
                    int(r.max_attempts),
                    item,
                    photo_ref,
                )
            )

    sent = retried = failed = 0
    names = bot_usernames or {}
    for row_id, platform, target, attempts, max_attempts, item, photo_ref in batch:
        image: bytes | None = None
        if photo_ref and photo_store is not None:
            try:
                image = await photo_store.get(photo_ref[0], False, photo_ref[1])
            except (*STORAGE_ERRORS, KeyError):
                image = None
        payload = ChannelPostPayload(
            listing_id=item.id,
            kind=item.kind,
            text=render_channel_post(item, bot_username=names.get(platform, "")),
            image=image,
        )
        try:
            ext_id = ""
            if not dry_run:
                ext_id = await sender(platform, target, payload)
        except PermanentDeliveryError as err:
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    UPDATE channel_posts
                    SET status='failed', attempts=attempts+1, last_error=:err
                    WHERE id=:id
                """),
                    {"id": row_id, "err": type(err).__name__},
                )
            failed += 1
        except (TransientDeliveryError, OSError, TimeoutError) as err:
            next_attempt = attempts + 1
            if next_attempt >= max_attempts:
                async with engine.begin() as conn:
                    await conn.execute(
                        text("""
                        UPDATE channel_posts
                        SET status='failed', attempts=:att, last_error=:err
                        WHERE id=:id
                    """),
                        {"id": row_id, "att": next_attempt, "err": type(err).__name__},
                    )
                failed += 1
            else:
                delay_sec = RETRY_DELAYS_SEC[min(next_attempt - 1, len(RETRY_DELAYS_SEC) - 1)]
                backoff = timedelta(seconds=delay_sec)
                async with engine.begin() as conn:
                    await conn.execute(
                        text("""
                        UPDATE channel_posts
                        SET attempts=:att, last_error=:err, next_attempt_at=:due
                        WHERE id=:id
                    """),
                        {
                            "id": row_id,
                            "att": next_attempt,
                            "err": type(err).__name__,
                            "due": now_ts + backoff,
                        },
                    )
                retried += 1
        else:
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    UPDATE channel_posts
                    SET status='sent', external_post_id=:ext, sent_at=:now, last_error=''
                    WHERE id=:id
                """),
                    {"id": row_id, "ext": ext_id[:128], "now": now_ts},
                )
            sent += 1
    return ChannelDeliveryStats(sent=sent, cancelled=cancelled, retried=retried, failed=failed)

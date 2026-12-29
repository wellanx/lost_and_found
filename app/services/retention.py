"""очистка временных и истёкших личных данных и самоуправление данными пользователя."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.settings import Settings
from app.domain.storage import MOSCOW


@dataclass(frozen=True)
class RetentionStats:
    processed_events_deleted: int = 0
    messages_cleaned: int = 0
    deleted_listings_scrubbed: int = 0
    stale_albums_deleted: int = 0


async def purge_account_data(conn: AsyncConnection, account_id: int) -> int:
    """удаление личных данных по запросу пользователя (настройки → управление данными)."""
    affected = 0
    # 1. снимаем/удаляем активные и архивные объявления автора (триггер очистит фото в s3)
    await conn.execute(
        text(
            "DELETE FROM listing_photos WHERE listing_id IN (SELECT id FROM listings WHERE author_id=:a)"
        ),
        {"a": account_id},
    )
    res_l = await conn.execute(
        text("""
        UPDATE listings SET status='deleted', private_note='', storage_flow='{}', version=version+1
        WHERE author_id=:a AND status NOT IN ('hidden','deleted')
    """),
        {"a": account_id},
    )
    affected += int(res_l.rowcount or 0)
    # 2. удаляем незавершённые черновики (триггер очистит фото)
    res_d = await conn.execute(
        text("""
        DELETE FROM drafts WHERE author_id=:a
          AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=drafts.id)
    """),
        {"a": account_id},
    )
    affected += int(res_d.rowcount or 0)
    # 3. удаляем подписки, закладки, ожидания и черновики ответов
    res_s = await conn.execute(
        text(
            "UPDATE subscriptions SET status='deleted', updated_at=now() WHERE account_id=:a AND status<>'deleted'"
        ),
        {"a": account_id},
    )
    affected += int(res_s.rowcount or 0)
    await conn.execute(text("DELETE FROM favorites WHERE account_id=:a"), {"a": account_id})
    await conn.execute(text("DELETE FROM claim_waitlist WHERE account_id=:a"), {"a": account_id})
    if await conn.scalar(text("SELECT to_regclass('public.catalog_seen_items') IS NOT NULL")):
        await conn.execute(
            text("DELETE FROM catalog_seen_items WHERE account_id=:a"), {"a": account_id}
        )
        await conn.execute(
            text("DELETE FROM catalog_seen_state WHERE account_id=:a"), {"a": account_id}
        )
    await conn.execute(
        text(
            "UPDATE user_accounts SET pending_reply='{}', handle='', step='home', actions='[]' "
            "WHERE id=:a"
        ),
        {"a": account_id},
    )
    # 4. закрываем активные диалоги, очищаем контакты лс и отменяем ожидающие уведомления
    await conn.execute(
        text("""
        UPDATE conversations
        SET finder_dm_contact = CASE WHEN finder_id=:a THEN '' ELSE finder_dm_contact END,
            owner_dm_contact = CASE WHEN owner_id=:a THEN '' ELSE owner_dm_contact END
        WHERE finder_id=:a OR owner_id=:a
    """),
        {"a": account_id},
    )
    conv_ids = (
        await conn.scalars(
            text("""
        UPDATE conversations SET status='closed', closed_at=now()
        WHERE (finder_id=:a OR owner_id=:a) AND status='open' RETURNING id
    """),
            {"a": account_id},
        )
    ).all()
    affected += len(conv_ids)
    await conn.execute(
        text("""
        UPDATE notifications SET status='cancelled'
        WHERE (account_id=:a OR conversation_id = ANY(:cids))
          AND status IN ('pending','deferred')
    """),
        {"a": account_id, "cids": [int(c) for c in conv_ids] or [-1]},
    )
    return affected


async def run_retention(
    conn: AsyncConnection, settings: Settings, *, now: datetime | None = None
) -> RetentionStats:
    """фоновая очистка устаревших служебных записей и закрытых переписок."""
    now_ts = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    # 1. старые ключи обработанных событий (старше 30 дней)
    ev_res = await conn.execute(
        text("DELETE FROM processed_events WHERE processed_at < :cut"),
        {"cut": now_ts - timedelta(days=30)},
    )
    # 2. закрытые сообщения старше message_retention_days (кроме прикреплённых к открытым жалобам)
    msg_res = await conn.execute(
        text("""
        DELETE FROM messages m
        USING conversations c
        WHERE m.conversation_id = c.id
          AND c.status IN ('closed','blocked')
          AND c.closed_at IS NOT NULL
          AND c.closed_at < :cut
          AND NOT EXISTS (
              SELECT 1 FROM reports r
              WHERE (r.message_id = m.id OR r.conversation_id = c.id) AND r.status = 'open'
          )
    """),
        {"cut": now_ts - timedelta(days=settings.message_retention_days)},
    )
    # 3. зачистка личных полей в удалённых объявлениях старше deleted_retention_days
    scrub_res = await conn.execute(
        text("""
        UPDATE listings SET private_note='', storage_info='{}', storage_flow='{}'
        WHERE status='deleted' AND published_at < :cut
          AND (private_note <> '' OR storage_info <> '{}'::jsonb)
    """),
        {"cut": now_ts - timedelta(days=settings.deleted_retention_days)},
    )
    # 4. отвязанные альбомы
    alb_res = await conn.execute(text("DELETE FROM draft_albums WHERE draft_id IS NULL"))
    return RetentionStats(
        processed_events_deleted=int(ev_res.rowcount or 0),
        messages_cleaned=int(msg_res.rowcount or 0),
        deleted_listings_scrubbed=int(scrub_res.rowcount or 0),
        stale_albums_deleted=int(alb_res.rowcount or 0),
    )

"""напоминания о черновиках, актуальности объявлений и автоматическое архивирование."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.settings import Settings
from app.domain.storage import MOSCOW
from app.services.matching import next_allowed_time
from app.services.notifications import enqueue
from app.services.profile import get_settings


@dataclass(frozen=True)
class MaintenanceStats:
    drafts_reminded: int = 0
    drafts_expired: int = 0
    here_reminded: int = 0
    here_archived: int = 0
    listings_reminded: int = 0
    listings_archived: int = 0
    subscriptions_expired: int = 0


async def _mark_reminded(
    conn: AsyncConnection, entity_type: str, entity_id: int, kind: str
) -> bool:
    inserted = await conn.scalar(
        text("""
        INSERT INTO reminders_sent(entity_type, entity_id, reminder_kind)
        VALUES (:etype, :eid, :kind)
        ON CONFLICT DO NOTHING RETURNING true
    """),
        {"etype": entity_type, "eid": entity_id, "kind": kind},
    )
    return bool(inserted)


async def run_maintenance(
    conn: AsyncConnection, settings: Settings, *, now: datetime | None = None
) -> MaintenanceStats:
    now_ts = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    drafts_reminded = drafts_expired = 0
    here_reminded = here_archived = 0
    listings_reminded = listings_archived = 0
    subs_expired = 0

    # 1. просроченные подписки
    res = await conn.execute(
        text("""
        UPDATE subscriptions SET status='expired', updated_at=:now
        WHERE status='active' AND expires_at <= :now
    """),
        {"now": now_ts},
    )
    subs_expired = int(res.rowcount or 0)

    # 2. тихая фоновая очистка незавершённых форм старше draft_expire_hours (без напоминаний)
    expire_cut = now_ts - timedelta(hours=settings.draft_expire_hours)
    del_res = await conn.execute(
        text("""
        DELETE FROM drafts
        WHERE updated_at <= :cut
          AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id = drafts.id)
    """),
        {"cut": expire_cut},
    )
    drafts_expired = int(del_res.rowcount or 0)

    # 3. вещи «оставил на месте»: 2ч напоминание, 24ч архив (без записей сотрудника)
    here_arch_cut = now_ts - timedelta(hours=settings.here_archive_hours)
    arch_here = await conn.execute(
        text("""
        UPDATE listings SET status='archived', resolution='expired', version=version+1
        WHERE status='active' AND kind='found' AND storage='here'
          AND staff_confirmed = false AND inventoried_on IS NULL
          AND refreshed_at <= :cut
    """),
        {"cut": here_arch_cut},
    )
    here_archived = int(arch_here.rowcount or 0)

    here_rem_cut = now_ts - timedelta(hours=settings.here_remind_hours)
    here_rows = (
        await conn.execute(
            text("""
        SELECT id, author_id FROM listings
        WHERE status='active' AND kind='found' AND storage='here'
          AND staff_confirmed = false AND inventoried_on IS NULL
          AND refreshed_at <= :cut
          AND NOT EXISTS (
              SELECT 1 FROM reminders_sent
              WHERE entity_type='listing' AND entity_id=listings.id AND reminder_kind='here_2h'
          )
    """),
            {"cut": here_rem_cut},
        )
    ).all()
    for row in here_rows:
        cfg = await get_settings(conn, int(row.author_id))
        if not cfg.notify_reminders:
            continue
        if await _mark_reminded(conn, "listing", int(row.id), "here_2h"):
            due = next_allowed_time(now_ts, cfg.quiet_start, cfg.quiet_end)
            await enqueue(
                conn,
                account_id=int(row.author_id),
                kind="reminder",
                dedup_key=f"rem:here:{row.id}:2h",
                listing_id=int(row.id),
                payload={"reminder_kind": "here_2h", "listing_id": int(row.id)},
                next_attempt_at=due,
            )
            here_reminded += 1

    # 5. обычные активные объявления: 14 дней -> вопрос, ещё 7 дней -> архив
    # записи цу (inventoried_on) и подтверждения сотрудников (staff_confirmed) не закрываем по возрасту
    reg_arch_cut = now_ts - timedelta(
        days=settings.listing_remind_days + settings.listing_archive_grace_days
    )
    reg_arch = await conn.execute(
        text("""
        UPDATE listings SET status='archived', resolution='expired', version=version+1
        WHERE status='active' AND COALESCE(storage, '') <> 'here'
          AND staff_confirmed = false AND inventoried_on IS NULL
          AND refreshed_at <= :cut
    """),
        {"cut": reg_arch_cut},
    )
    listings_archived = int(reg_arch.rowcount or 0)

    reg_rem_cut = now_ts - timedelta(days=settings.listing_remind_days)
    reg_rows = (
        await conn.execute(
            text("""
        SELECT id, author_id FROM listings
        WHERE status='active' AND COALESCE(storage, '') <> 'here'
          AND staff_confirmed = false AND inventoried_on IS NULL
          AND refreshed_at <= :cut
          AND NOT EXISTS (
              SELECT 1 FROM reminders_sent
              WHERE entity_type='listing' AND entity_id=listings.id AND reminder_kind='fresh_14d'
          )
    """),
            {"cut": reg_rem_cut},
        )
    ).all()
    for row in reg_rows:
        cfg = await get_settings(conn, int(row.author_id))
        if not cfg.notify_reminders:
            continue
        if await _mark_reminded(conn, "listing", int(row.id), "fresh_14d"):
            due = next_allowed_time(now_ts, cfg.quiet_start, cfg.quiet_end)
            await enqueue(
                conn,
                account_id=int(row.author_id),
                kind="reminder",
                dedup_key=f"rem:fresh:{row.id}:14d",
                listing_id=int(row.id),
                payload={"reminder_kind": "fresh_14d", "listing_id": int(row.id)},
                next_attempt_at=due,
            )
            listings_reminded += 1

    # 6. напоминание через сутки об отсутствии ответа на возврат (не закрывает вещь!)
    from app.services.claims import remind_pending_returns

    await remind_pending_returns(conn, now=now_ts)

    # 7. очистка временных и истёкших данных (если таблицы этапа 8 применены)
    if await conn.scalar(text("SELECT to_regclass('public.reports') IS NOT NULL")):
        from app.services.retention import run_retention

        await run_retention(conn, settings, now=now_ts)

    return MaintenanceStats(
        drafts_reminded=drafts_reminded,
        drafts_expired=drafts_expired,
        here_reminded=here_reminded,
        here_archived=here_archived,
        listings_reminded=listings_reminded,
        listings_archived=listings_archived,
        subscriptions_expired=subs_expired,
    )

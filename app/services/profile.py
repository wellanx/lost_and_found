"""личные настройки аккаунта, закладки и сводка раздела «мои объявления»."""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.items import Item

VALID_CAMPUSES = ("", "dukat", "ct", "hotel")
VALID_NOTIFY_MATCHES = ("immediate", "daily", "off")


@dataclass(frozen=True)
class AccountSettings:
    catalog_mode: str = "cards"
    preferred_campus: str = ""
    notify_matches: str = "immediate"
    notify_claims: bool = True
    notify_meetings: bool = True
    notify_reminders: bool = True
    quiet_start: int | None = None
    quiet_end: int | None = None


@dataclass(frozen=True)
class CabinetSummary:
    active_found: int = 0
    active_lost: int = 0
    drafts: int = 0
    favorites: int = 0
    archive: int = 0
    subscriptions: int = 0
    claims: int = 0
    dialogs: int = 0


async def get_settings(conn: AsyncConnection, account_id: int) -> AccountSettings:
    row = (
        await conn.execute(
            text("""
        SELECT COALESCE(v.mode, 'cards') AS catalog_mode,
               COALESCE(s.preferred_campus, '') AS preferred_campus,
               COALESCE(s.notify_matches, 'immediate') AS notify_matches,
               COALESCE(s.notify_claims, true) AS notify_claims,
               COALESCE(s.notify_meetings, true) AS notify_meetings,
               COALESCE(s.notify_reminders, true) AS notify_reminders,
               s.quiet_start,
               s.quiet_end
        FROM user_accounts a
        LEFT JOIN catalog_views v ON v.account_id = a.id
        LEFT JOIN account_settings s ON s.account_id = a.id
        WHERE a.id = :id
    """),
            {"id": account_id},
        )
    ).one_or_none()
    if not row:
        return AccountSettings()
    return AccountSettings(
        catalog_mode=row.catalog_mode,
        preferred_campus=row.preferred_campus,
        notify_matches=row.notify_matches,
        notify_claims=bool(row.notify_claims),
        notify_meetings=bool(row.notify_meetings),
        notify_reminders=bool(row.notify_reminders),
        quiet_start=row.quiet_start,
        quiet_end=row.quiet_end,
    )


async def update_settings(
    conn: AsyncConnection,
    account_id: int,
    *,
    catalog_mode: str | None = None,
    preferred_campus: str | None = None,
    notify_matches: str | None = None,
    notify_claims: bool | None = None,
    notify_meetings: bool | None = None,
    notify_reminders: bool | None = None,
    quiet_hours: tuple[int | None, int | None] | None = None,
) -> AccountSettings:
    current = await get_settings(conn, account_id)
    campus = current.preferred_campus if preferred_campus is None else preferred_campus
    if campus not in VALID_CAMPUSES:
        raise ValueError("неверная площадка")
    matches = current.notify_matches if notify_matches is None else notify_matches
    if matches not in VALID_NOTIFY_MATCHES:
        raise ValueError("неверный режим уведомлений")
    claims = current.notify_claims if notify_claims is None else notify_claims
    meetings = current.notify_meetings if notify_meetings is None else notify_meetings
    reminders = current.notify_reminders if notify_reminders is None else notify_reminders
    q_start, q_end = (
        (current.quiet_start, current.quiet_end) if quiet_hours is None else quiet_hours
    )
    if (q_start is None) != (q_end is None):
        raise ValueError("укажи начало и конец тихих часов")
    if q_start is not None and not (0 <= q_start <= 23 and 0 <= (q_end or 0) <= 23):
        raise ValueError("проверь диапазон тихих часов")
    await conn.execute(
        text("""
        INSERT INTO account_settings(
            account_id, preferred_campus, notify_matches, notify_claims,
            notify_meetings, notify_reminders, quiet_start, quiet_end
        )
        VALUES (:id, :campus, :matches, :claims, :meetings, :reminders, :qs, :qe)
        ON CONFLICT (account_id) DO UPDATE SET
            preferred_campus = excluded.preferred_campus,
            notify_matches = excluded.notify_matches,
            notify_claims = excluded.notify_claims,
            notify_meetings = excluded.notify_meetings,
            notify_reminders = excluded.notify_reminders,
            quiet_start = excluded.quiet_start,
            quiet_end = excluded.quiet_end
    """),
        {
            "id": account_id,
            "campus": campus,
            "matches": matches,
            "claims": claims,
            "meetings": meetings,
            "reminders": reminders,
            "qs": q_start,
            "qe": q_end,
        },
    )
    if catalog_mode in ("cards", "list"):
        await conn.execute(
            text("""
            INSERT INTO catalog_views(account_id, mode, token, listing_ids)
            VALUES (:id, :mode, 'init00000000', '{}')
            ON CONFLICT (account_id) DO UPDATE SET mode = excluded.mode
        """),
            {"id": account_id, "mode": catalog_mode},
        )
    return await get_settings(conn, account_id)


async def is_favorite(conn: AsyncConnection, account_id: int, listing_id: int) -> bool:
    return bool(
        await conn.scalar(
            text("SELECT true FROM favorites WHERE account_id=:actor AND listing_id=:listing"),
            {"actor": account_id, "listing": listing_id},
        )
    )


async def toggle_favorite(conn: AsyncConnection, account_id: int, listing_id: int) -> bool:
    exists = await is_favorite(conn, account_id, listing_id)
    if exists:
        await conn.execute(
            text("DELETE FROM favorites WHERE account_id=:actor AND listing_id=:listing"),
            {"actor": account_id, "listing": listing_id},
        )
        return False
    active = await conn.scalar(
        text("SELECT true FROM listings WHERE id=:listing AND status='active'"),
        {"listing": listing_id},
    )
    if not active:
        return False
    await conn.execute(
        text("""
        INSERT INTO favorites(account_id, listing_id) VALUES (:actor, :listing)
        ON CONFLICT DO NOTHING
    """),
        {"actor": account_id, "listing": listing_id},
    )
    return True


async def list_favorites(conn: AsyncConnection, account_id: int, offset: int = 0) -> list[Item]:
    rows = await conn.execute(
        text("""
        SELECT l.id, l.author_id, l.title, l.place, l.storage, l.version, l.status,
               l.found_on, l.inventoried_on, l.features, l.published_at, l.kind,
               l.resolution, l.staff_confirmed, l.needs_check, l.merged_into_id,
               l.storage_info-'question' AS storage_info
        FROM favorites f
        JOIN listings l ON l.id = f.listing_id
        WHERE f.account_id = :actor
        ORDER BY f.created_at DESC, l.id DESC
        LIMIT 6 OFFSET :offset
    """),
        {"actor": account_id, "offset": offset},
    )
    return [Item(**row) for row in rows.mappings()]


async def summary(conn: AsyncConnection, account_id: int) -> CabinetSummary:
    row = (
        await conn.execute(
            text("""
        SELECT
            (SELECT count(*) FROM listings
             WHERE author_id=:actor AND kind='found' AND status IN ('active','agreed','pending_confirm')) AS active_found,
            (SELECT count(*) FROM listings
             WHERE author_id=:actor AND kind='lost' AND status IN ('active','agreed','pending_confirm')) AS active_lost,
            (SELECT count(*) FROM drafts d
             WHERE d.author_id=:actor AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=d.id)) AS drafts,
            (SELECT count(*) FROM favorites WHERE account_id=:actor) AS favorites,
            (SELECT count(*) FROM listings
             WHERE author_id=:actor AND status IN ('archived','returned')) AS archive,
            (SELECT count(*) FROM subscriptions
             WHERE account_id=:actor AND status IN ('active','paused')) AS subscriptions
    """),
            {"actor": account_id},
        )
    ).one()
    return CabinetSummary(
        active_found=int(row.active_found),
        active_lost=int(row.active_lost),
        drafts=int(row.drafts),
        favorites=int(row.favorites),
        archive=int(row.archive),
        subscriptions=int(row.subscriptions),
    )

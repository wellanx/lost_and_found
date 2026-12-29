"""личные подписки на совпадения и управление их сроком и статусом."""

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.filters import Filters
from app.domain.storage import MOSCOW

DURATIONS = (3, 7, 14, 30)
MEANINGFUL_KEYS = frozenset(
    {"category", "kind", "campus", "place", "zone", "words", "color", "size", "brand"}
)


@dataclass(frozen=True)
class Subscription:
    id: int
    account_id: int
    listing_id: int | None
    filters: Filters
    loss_date: date | None
    duration_days: int
    status: str
    expires_at: datetime


def normalize_sub_filters(
    raw: Filters, *, today: date | None = None
) -> tuple[Filters, date | None]:
    """превращает период поиска в устойчивые условия будущей подписки."""
    now_day = today or datetime.now(MOSCOW).date()
    cleaned: Filters = {}
    loss_day: date | None = None
    for k, v in raw.items():
        if k in ("type", "exact", "storage", "inventory"):
            continue
        if k == "loss":
            try:
                loss_day = date.fromisoformat(v)
            except ValueError:
                loss_day = now_day
            cleaned["loss"] = loss_day.isoformat()
            cleaned["window"] = "open"
        elif k == "date":
            # подписка не должна искать только прошлый день; преобразуем в дату потери
            first = v.split("/")[0]
            try:
                loss_day = date.fromisoformat(first)
                cleaned["loss"] = loss_day.isoformat()
                cleaned["window"] = "open"
            except ValueError:
                pass
        elif v:
            cleaned[k] = v
    return cleaned, loss_day


def has_criteria(filters: Filters) -> bool:
    return bool(MEANINGFUL_KEYS.intersection(filters))


async def create_subscription(
    conn: AsyncConnection,
    account_id: int,
    raw_filters: Filters,
    *,
    duration_days: int = 14,
    listing_id: int | None = None,
    now: datetime | None = None,
) -> Subscription | None:
    if duration_days not in DURATIONS:
        return None
    now_ts = now or datetime.now(MOSCOW)
    filters, loss_day = normalize_sub_filters(raw_filters, today=now_ts.date())
    if not has_criteria(filters):
        return None
    expires = now_ts + timedelta(days=duration_days)
    row = (
        (
            await conn.execute(
                text("""
        INSERT INTO subscriptions(account_id, listing_id, filters, loss_date, duration_days, expires_at)
        VALUES (:actor, :listing, CAST(:filters AS jsonb), :loss, :days, :expires)
        RETURNING id, account_id, listing_id, filters, loss_date, duration_days, status, expires_at
    """),
                {
                    "actor": account_id,
                    "listing": listing_id,
                    "filters": json.dumps(filters),
                    "loss": loss_day,
                    "days": duration_days,
                    "expires": expires,
                },
            )
        )
        .mappings()
        .one()
    )
    return Subscription(**row)


async def list_subscriptions(
    conn: AsyncConnection, account_id: int, offset: int = 0
) -> list[Subscription]:
    rows = await conn.execute(
        text("""
        SELECT id, account_id, listing_id, filters, loss_date, duration_days, status, expires_at
        FROM subscriptions
        WHERE account_id = :actor AND status IN ('active', 'paused')
        ORDER BY id DESC LIMIT 6 OFFSET :offset
    """),
        {"actor": account_id, "offset": offset},
    )
    return [Subscription(**r) for r in rows.mappings()]


async def get_subscription(
    conn: AsyncConnection, account_id: int, sub_id: int
) -> Subscription | None:
    row = (
        (
            await conn.execute(
                text("""
        SELECT id, account_id, listing_id, filters, loss_date, duration_days, status, expires_at
        FROM subscriptions
        WHERE id = :id AND account_id = :actor AND status <> 'deleted'
    """),
                {"id": sub_id, "actor": account_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    return Subscription(**row) if row else None


async def set_status(
    conn: AsyncConnection, account_id: int, sub_id: int, status: str
) -> Subscription | None:
    if status not in ("active", "paused", "deleted"):
        return None
    row = (
        (
            await conn.execute(
                text("""
        UPDATE subscriptions SET status=:status, updated_at=now()
        WHERE id=:id AND account_id=:actor AND status <> 'deleted'
        RETURNING id, account_id, listing_id, filters, loss_date, duration_days, status, expires_at
    """),
                {"id": sub_id, "actor": account_id, "status": status},
            )
        )
        .mappings()
        .one_or_none()
    )
    return Subscription(**row) if row else None


async def extend_subscription(
    conn: AsyncConnection,
    account_id: int,
    sub_id: int,
    days: int = 14,
    *,
    now: datetime | None = None,
) -> Subscription | None:
    if days not in DURATIONS:
        return None
    now_ts = now or datetime.now(MOSCOW)
    row = (
        (
            await conn.execute(
                text("""
        UPDATE subscriptions
        SET expires_at = GREATEST(expires_at, :now) + make_interval(days => :days),
            status = CASE WHEN status='expired' THEN 'active' ELSE status END,
            updated_at = now()
        WHERE id=:id AND account_id=:actor AND status <> 'deleted'
        RETURNING id, account_id, listing_id, filters, loss_date, duration_days, status, expires_at
    """),
                {"id": sub_id, "actor": account_id, "days": days, "now": now_ts},
            )
        )
        .mappings()
        .one_or_none()
    )
    return Subscription(**row) if row else None


async def disable_for_listing(conn: AsyncConnection, listing_id: int) -> int:
    res = await conn.execute(
        text("""
        UPDATE subscriptions SET status='paused', updated_at=now()
        WHERE listing_id=:listing AND status='active'
    """),
        {"listing": listing_id},
    )
    return int(res.rowcount or 0)


async def link_subscription(
    conn: AsyncConnection, account_id: int, sub_id: int, listing_id: int
) -> Subscription | None:
    row = (
        (
            await conn.execute(
                text("""
        UPDATE subscriptions SET listing_id=:listing, updated_at=now()
        WHERE id=:id AND account_id=:actor AND status IN ('active','paused')
        RETURNING id, account_id, listing_id, filters, loss_date, duration_days, status, expires_at
    """),
                {"id": sub_id, "actor": account_id, "listing": listing_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    return Subscription(**row) if row else None


async def dismiss_match(conn: AsyncConnection, account_id: int, source_listing_id: int) -> bool:
    updated = await conn.scalar(
        text("""
        UPDATE matches SET state='dismissed'
        WHERE account_id=:actor AND source_listing_id=:listing
        RETURNING true
    """),
        {"actor": account_id, "listing": source_listing_id},
    )
    return bool(updated)

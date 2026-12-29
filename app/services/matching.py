"""двусторонний подбор совпадений и планирование доставки уведомлений."""

import json
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.filters import Filters, match_reason, matches
from app.domain.items import Item
from app.domain.storage import MOSCOW, public_title
from app.services.profile import get_settings
from app.services.search import ranked


def is_in_quiet_hours(now_msk: datetime, start: int | None, end: int | None) -> bool:
    if start is None or end is None:
        return False
    hour = now_msk.hour
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def next_allowed_time(now_msk: datetime, start: int | None, end: int | None) -> datetime:
    if not is_in_quiet_hours(now_msk, start, end) or end is None:
        return now_msk
    target = now_msk.replace(hour=end, minute=0, second=0, microsecond=0)
    if target <= now_msk:
        target += timedelta(days=1)
    return target


def next_digest_time(now_msk: datetime, digest_hour: int = 19) -> datetime:
    target = now_msk.replace(hour=digest_hour, minute=0, second=0, microsecond=0)
    if target <= now_msk:
        target += timedelta(days=1)
    return target


def listing_to_criteria(lost: Item) -> Filters:
    """формирует условия поиска находок из опубликованной пропажи."""
    criteria: Filters = {"type": "found"}
    data = lost.features
    if cat := data.get("category"):
        criteria["category"] = cat
    if kind := data.get("kind"):
        criteria["kind"] = kind
    elif lost.title:
        criteria["words"] = lost.title
    if (site := data.get("campus")) and site not in ("skip", "other"):
        criteria["campus"] = site
    if lost.place:
        criteria["place"] = lost.place
    if zone := data.get("zone"):
        criteria["zone"] = zone
    for field in ("color", "size", "brand"):
        if val := data.get(field):
            criteria[field] = val
    if lost.found_on:
        criteria["loss"] = lost.found_on.isoformat()
    return criteria


async def _item_matches(conn: AsyncConnection, candidate: Item, criteria: Filters) -> bool:
    if not matches(candidate, criteria):
        return False
    if words := criteria.get("words"):
        return bool(await ranked(conn, [candidate], words))
    return True


async def _schedule_match(
    conn: AsyncConnection,
    *,
    recipient_id: int,
    source: Item,
    target_listing_id: int | None,
    subscription_id: int | None,
    reason: str,
    now_msk: datetime,
    digest_hour: int = 19,
) -> bool:
    if recipient_id == source.author_id:
        return False
    inserted = await conn.scalar(
        text("""
        INSERT INTO matches(account_id, source_listing_id, target_listing_id, subscription_id, reason)
        VALUES (:actor, :source, :target, :sub, :reason)
        ON CONFLICT (account_id, source_listing_id) DO NOTHING
        RETURNING id
    """),
        {
            "actor": recipient_id,
            "source": source.id,
            "target": target_listing_id,
            "sub": subscription_id,
            "reason": reason,
        },
    )
    if not inserted:
        return False
    cfg = await get_settings(conn, recipient_id)
    if cfg.notify_matches == "off":
        return True
    acct = (
        await conn.execute(
            text("""
        SELECT a.platform, a.chat_id, u.blocked
        FROM user_accounts a JOIN users u ON u.id = a.user_id
        WHERE a.id = :id
    """),
            {"id": recipient_id},
        )
    ).one_or_none()
    if not acct or acct.blocked or not acct.chat_id:
        return True
    if cfg.notify_matches == "daily":
        status = "deferred"
        kind = "digest"
        due = next_digest_time(now_msk, digest_hour)
    else:
        status = "pending"
        kind = "match"
        due = next_allowed_time(now_msk, cfg.quiet_start, cfg.quiet_end)
    payload = {
        "listing_id": source.id,
        "listing_kind": source.kind,
        "title": public_title(source),
        "reason": reason,
        "subscription_id": subscription_id,
        "target_listing_id": target_listing_id,
    }
    await conn.execute(
        text("""
        INSERT INTO notifications(
            account_id, platform, chat_id, kind, dedup_key,
            listing_id, subscription_id, payload, status, next_attempt_at
        )
        VALUES (
            :actor, :platform, :chat, :kind, :dedup,
            :listing, :sub, CAST(:payload AS jsonb), :status, :due
        )
        ON CONFLICT (dedup_key) DO NOTHING
    """),
        {
            "actor": recipient_id,
            "platform": acct.platform,
            "chat": acct.chat_id,
            "kind": kind,
            "dedup": f"match:{recipient_id}:{source.id}",
            "listing": source.id,
            "sub": subscription_id,
            "payload": json.dumps(payload, ensure_ascii=False),
            "status": status,
            "due": due,
        },
    )
    return True


async def _load_listing(conn: AsyncConnection, listing_id: int) -> Item | None:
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
    return Item(**row) if row else None


async def match_for_listing(
    conn: AsyncConnection,
    listing_id: int,
    *,
    now: datetime | None = None,
    digest_hour: int = 19,
) -> int:
    """подбирает совпадения в обе стороны для активной находки или пропажи."""
    now_msk = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    source = await _load_listing(conn, listing_id)
    if not source or source.status != "active":
        return 0
    created = 0
    if source.kind == "found":
        # 1. проверяем личные подписки других аккаунтов
        subs = (
            await conn.execute(
                text("""
            SELECT id, account_id, listing_id, filters
            FROM subscriptions
            WHERE status='active' AND expires_at > :now AND account_id <> :author
        """),
                {"now": now_msk, "author": source.author_id},
            )
        ).all()
        for sub in subs:
            criteria: Filters = {**sub.filters, "type": "found"}
            if await _item_matches(conn, source, criteria):
                reason = match_reason(source, criteria)
                if await _schedule_match(
                    conn,
                    recipient_id=int(sub.account_id),
                    source=source,
                    target_listing_id=sub.listing_id,
                    subscription_id=int(sub.id),
                    reason=reason,
                    now_msk=now_msk,
                    digest_hour=digest_hour,
                ):
                    created += 1
        # 2. проверяем активные пропажи других аккаунтов
        lost_rows = (
            await conn.execute(
                text("""
            SELECT id, author_id, title, place, storage, version, status, found_on, inventoried_on,
                   features, published_at, kind, resolution, staff_confirmed, needs_check, merged_into_id,
                   storage_info-'question' AS storage_info
            FROM listings
            WHERE status='active' AND kind='lost' AND author_id <> :author
        """),
                {"author": source.author_id},
            )
        ).mappings()
        for row in lost_rows:
            lost = Item(**row)
            criteria = listing_to_criteria(lost)
            if await _item_matches(conn, source, criteria):
                reason = match_reason(source, criteria)
                if await _schedule_match(
                    conn,
                    recipient_id=lost.author_id,
                    source=source,
                    target_listing_id=lost.id,
                    subscription_id=None,
                    reason=reason,
                    now_msk=now_msk,
                    digest_hour=digest_hour,
                ):
                    created += 1
    else:
        # новая пропажа -> ищем подходящие активные находки других аккаунтов
        criteria = listing_to_criteria(source)
        found_rows = (
            await conn.execute(
                text("""
            SELECT id, author_id, title, place, storage, version, status, found_on, inventoried_on,
                   features, published_at, kind, resolution, staff_confirmed, needs_check, merged_into_id,
                   storage_info-'question' AS storage_info,
                   (SELECT count(*) FROM listing_photos WHERE listing_id=listings.id AND state='approved') AS photo_count
            FROM listings
            WHERE status='active' AND kind='found' AND author_id <> :author
            ORDER BY id DESC LIMIT 100
        """),
                {"author": source.author_id},
            )
        ).mappings()
        for row in found_rows:
            candidate = Item(**row)
            if await _item_matches(conn, candidate, criteria):
                reason = match_reason(candidate, criteria)
                if await _schedule_match(
                    conn,
                    recipient_id=source.author_id,
                    source=candidate,
                    target_listing_id=source.id,
                    subscription_id=None,
                    reason=reason,
                    now_msk=now_msk,
                    digest_hour=digest_hour,
                ):
                    created += 1
    return created

"""на один аккаунт сохраняем один порядок номеров и доставленные порции выдачи."""

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from secrets import token_hex

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.settings import Platform
from app.domain.filters import Filters, matches, proximity
from app.domain.items import Item
from app.domain.photos import allowed
from app.services.catalog import Catalog
from app.services.search import ranked


@dataclass(frozen=True)
class View:
    token: str
    mode: str
    ids: list[int]
    filters: Filters = field(default_factory=dict)
    new_count: int = 0


@dataclass(frozen=True)
class Batch:
    view: View
    items: list[Item]
    shown_before: int
    remaining: int
    seq: int
    already_shown: bool = False
    delivered_days: frozenset[date | None] = frozenset()


def _newest_day_key(item: Item) -> tuple[int, int]:
    if item.found_on is None:
        return (1, 0)
    return (0, -item.found_on.toordinal())


async def matching_ids(catalog: Catalog, filters: Filters) -> list[int]:
    if filters.get("visual") == "1":
        ordered = [int(part) for part in filters.get("visual_ids", "").split(",") if part.isdigit()]
        if not ordered:
            return []
        rows = await catalog.conn.execute(
            text("""
            SELECT id,author_id,title,place,storage,version,status,found_on,inventoried_on,features,published_at,
                   kind,resolution,staff_confirmed,needs_check,merged_into_id,
                   storage_info-'question' AS storage_info,
                   (SELECT count(*) FROM listing_photos WHERE listing_id=listings.id AND state='approved') AS photo_count
            FROM listings
            WHERE id=ANY(:ids) AND status='active' AND kind='found'
        """),
            {"ids": ordered},
        )
        campus_filter: Filters = {"campus": filters["campus"]} if "campus" in filters else {}
        valid: set[int] = set()
        for row in rows.mappings():
            item = Item(**row)
            if item.photo_count <= 0 or not allowed(item):
                continue
            if campus_filter and not matches(item, campus_filter):
                continue
            valid.add(item.id)
        return [number for number in ordered if number in valid]
    if not filters:
        return list(
            await catalog.conn.scalars(
                text(
                    "SELECT id FROM listings WHERE status='active' AND kind='found' "
                    "ORDER BY found_on DESC NULLS LAST, id DESC"
                )
            )
        )
    listing_type = filters.get("type", "found")
    only_new = filters.get("only_new") == "1"
    if only_new:
        listing_type = "found"
    kind_clause = "" if listing_type == "all" else "AND kind=:kind"
    pinned_new_ids = (
        [int(part) for part in filters.get("new_ids", "").split(",") if part.isdigit()]
        if only_new and "new_ids" in filters
        else None
    )
    if pinned_new_ids is not None:
        if not pinned_new_ids:
            return []
        new_clause = "AND listings.id = ANY(:new_ids)"
    elif only_new:
        new_clause = """
        AND EXISTS (
            SELECT 1 FROM catalog_seen_state s
            WHERE s.account_id=:actor
              AND (listings.published_at > s.baseline_at
                   OR (listings.published_at = s.baseline_at AND listings.id > s.baseline_max_id))
        )
        AND NOT EXISTS (
            SELECT 1 FROM catalog_seen_items si
            WHERE si.account_id=:actor AND si.listing_id=listings.id
        )
        """
    else:
        new_clause = ""
    rows = await catalog.conn.execute(
        text(f"""
        SELECT id,author_id,title,place,storage,version,status,found_on,inventoried_on,features,published_at,
               kind,resolution,staff_confirmed,needs_check,merged_into_id,
               storage_info-'question' AS storage_info,
               (SELECT count(*) FROM listing_photos WHERE listing_id=listings.id AND state='approved') AS photo_count
        FROM listings WHERE status='active' {kind_clause} {new_clause} ORDER BY id DESC
    """),
        {"kind": listing_type, "actor": catalog.actor, "new_ids": pinned_new_ids or []},
    )
    items = [item for row in rows.mappings() if matches(item := Item(**row), filters)]
    if "words" in filters:
        items = await ranked(catalog.conn, items, filters["words"])
    if "size" in filters:
        items.sort(key=lambda i: "size" not in i.features)
    if "loss" in filters:
        day = date.fromisoformat(filters["loss"])
        items.sort(key=lambda i: proximity(i, day))
    else:
        items.sort(key=_newest_day_key)
    return [item.id for item in items]


async def start(catalog: Catalog, filters: Filters | None = None) -> View:
    filters = filters or {}
    existing = (
        await catalog.conn.execute(
            text("""
        SELECT mode, token, listing_ids, filters, delivered_ids, batch_seq
        FROM catalog_views WHERE account_id=:actor
        FOR UPDATE
    """),
            {"actor": catalog.actor},
        )
    ).one_or_none()
    if (
        existing
        and existing.batch_seq == 0
        and existing.delivered_ids
        and dict(existing.filters or {}) == filters
    ):
        fresh_ids = await matching_ids(catalog, filters)
        active = set(fresh_ids)
        ids = [number for number in existing.listing_ids if number in active]
        if ids:
            return View(existing.token, existing.mode, ids, filters, len(active) - len(ids))
        ids = fresh_ids
    else:
        ids = await matching_ids(catalog, filters)
    token = token_hex(6)
    row = (
        await catalog.conn.execute(
            text("""
        INSERT INTO catalog_views(account_id,token,listing_ids,filters,delivered_ids,batch_seq)
        VALUES (:actor,:token,:ids,CAST(:filters AS jsonb),'{}',0)
        ON CONFLICT(account_id) DO UPDATE SET token=excluded.token,
            listing_ids=excluded.listing_ids,filters=excluded.filters,
            delivered_ids='{}',batch_seq=0
        RETURNING mode
    """),
            {"actor": catalog.actor, "token": token, "ids": ids, "filters": json.dumps(filters)},
        )
    ).one()
    return View(token, row.mode, ids, filters)


@dataclass(frozen=True)
class StoredView:
    token: str
    mode: str
    ids: list[int]
    filters: Filters
    delivered_ids: list[int]
    batch_seq: int


async def current_view(catalog: Catalog) -> StoredView | None:
    row = (
        await catalog.conn.execute(
            text("""
        SELECT token, mode, listing_ids, filters, delivered_ids, batch_seq
        FROM catalog_views WHERE account_id=:actor
    """),
            {"actor": catalog.actor},
        )
    ).one_or_none()
    if not row:
        return None
    return StoredView(
        str(row.token),
        str(row.mode),
        list(row.listing_ids or ()),
        dict(row.filters or {}),
        list(row.delivered_ids or ()),
        int(row.batch_seq),
    )


async def resume(catalog: Catalog, token: str) -> View | None:
    row = (
        await catalog.conn.execute(
            text("""
        SELECT mode, listing_ids, filters
        FROM catalog_views WHERE account_id=:actor AND token=:token
    """),
            {"actor": catalog.actor, "token": token},
        )
    ).one_or_none()
    if not row:
        return None
    active = set(await matching_ids(catalog, row.filters))
    ids = [number for number in row.listing_ids if number in active]
    return View(token, row.mode, ids, row.filters, len(active) - len(ids))


async def claim_batch(
    catalog: Catalog,
    token: str,
    *,
    expected_seq: int | None = None,
    limit: int = 10,
) -> Batch | None:
    """атомарно выделяет следующую порцию активных карточек без повторов и смещения."""
    row = (
        await catalog.conn.execute(
            text("""
        SELECT mode, listing_ids, filters, delivered_ids, batch_seq
        FROM catalog_views
        WHERE account_id=:actor AND token=:token
        FOR UPDATE
    """),
            {"actor": catalog.actor, "token": token},
        )
    ).one_or_none()
    if not row:
        return None
    active = set(await matching_ids(catalog, row.filters))
    delivered = list(row.delivered_ids or ())
    delivered_set = set(delivered)
    remaining_all = [n for n in row.listing_ids if n in active and n not in delivered_set]
    view_ids = [n for n in row.listing_ids if n in active]
    view = View(token, row.mode, view_ids, row.filters, len(active) - len(view_ids))
    if expected_seq is not None and expected_seq != row.batch_seq:
        return Batch(
            view, [], len(delivered), len(remaining_all), row.batch_seq, already_shown=True
        )
    batch_ids = remaining_all[:limit]
    left_after = len(remaining_all) - len(batch_ids)
    if not batch_ids:
        final_seq = row.batch_seq + 1 if delivered else row.batch_seq
        if final_seq != row.batch_seq:
            await catalog.conn.execute(
                text("""
                UPDATE catalog_views SET batch_seq=:seq
                WHERE account_id=:actor AND token=:token
            """),
                {"actor": catalog.actor, "token": token, "seq": final_seq},
            )
        return Batch(view, [], len(delivered), 0, final_seq, already_shown=False)
    new_seq = row.batch_seq + 1
    new_delivered = [*delivered, *batch_ids]
    await catalog.conn.execute(
        text("""
        UPDATE catalog_views
        SET delivered_ids=:delivered, batch_seq=:seq
        WHERE account_id=:actor AND token=:token
    """),
        {"actor": catalog.actor, "token": token, "delivered": new_delivered, "seq": new_seq},
    )
    delivered_days: frozenset[date | None] = frozenset()
    if delivered:
        day_rows = await catalog.conn.scalars(
            text("SELECT DISTINCT found_on FROM listings WHERE id=ANY(:ids)"),
            {"ids": delivered},
        )
        delivered_days = frozenset(day_rows.all())
    items = await entries(catalog, batch_ids)
    return Batch(
        view,
        items,
        len(delivered),
        left_after,
        new_seq,
        already_shown=False,
        delivered_days=delivered_days,
    )


async def finish_interrupted(catalog: Catalog) -> None:
    """завершает прерванную первую порцию при явном возврате в главное меню."""
    await catalog.conn.execute(
        text("""
        UPDATE catalog_views
        SET batch_seq = GREATEST(batch_seq, 1)
        WHERE account_id = :actor
          AND batch_seq = 0
          AND cardinality(delivered_ids) > 0
    """),
        {"actor": catalog.actor},
    )


async def rollback_batch(
    engine: AsyncEngine,
    platform: Platform,
    actor_external_id: str,
    token: str,
    undelivered_ids: Sequence[int],
    failed_seq: int,
) -> None:
    """возвращает в очередь неотправленные карточки и сбрасывает номер порции при сбое."""
    async with engine.begin() as conn:
        await conn.execute(
            text("""
            UPDATE catalog_views v
            SET delivered_ids = COALESCE(
                    ARRAY(
                        SELECT x FROM unnest(v.delivered_ids) WITH ORDINALITY AS t(x, ord)
                        WHERE NOT (x = ANY(CAST(:undelivered AS bigint[])))
                        ORDER BY ord
                    ),
                    '{}'::bigint[]
                ),
                batch_seq = CASE
                    WHEN v.batch_seq = :seq THEN GREATEST(v.batch_seq - 1, 0)
                    ELSE v.batch_seq
                END
            FROM user_accounts a
            WHERE v.account_id = a.id
              AND a.platform = :platform
              AND a.external_id = :actor
              AND v.token = :token
        """),
            {
                "platform": platform,
                "actor": actor_external_id,
                "token": token,
                "undelivered": list(undelivered_ids),
                "seq": failed_seq,
            },
        )


async def prefer(catalog: Catalog, view: View, mode: str) -> None:
    if view.mode != mode:
        await catalog.conn.execute(
            text("UPDATE catalog_views SET mode=:mode WHERE account_id=:actor AND token=:token"),
            {"actor": catalog.actor, "mode": mode, "token": view.token},
        )


async def capture_seen_baseline(conn: AsyncConnection) -> tuple[datetime, int]:
    """фиксирует границу уже существовавших публикаций на начало первого просмотра каталога."""
    row = (
        await conn.execute(
            text("""
        SELECT COALESCE(MAX(published_at), now()) AS ts,
               COALESCE(MAX(id), 0) AS max_id
        FROM listings
    """)
        )
    ).one()
    return (row.ts, int(row.max_id))


async def count_new_findings(conn: AsyncConnection, account_id: int) -> tuple[bool, int, int]:
    """возвращает (есть_история, число_новых_активных_находок, всего_активных_объявлений)."""
    state = (
        await conn.execute(
            text("""
        SELECT baseline_at, baseline_max_id
        FROM catalog_seen_state
        WHERE account_id=:actor
    """),
            {"actor": account_id},
        )
    ).one_or_none()
    total_all = int(
        await conn.scalar(text("SELECT count(*) FROM listings WHERE status='active'")) or 0
    )
    if not state:
        return (False, 0, total_all)
    new_count = int(
        await conn.scalar(
            text("""
        SELECT count(*) FROM listings l
        WHERE l.status='active'
          AND l.kind='found'
          AND (l.published_at > :ts OR (l.published_at = :ts AND l.id > :max_id))
          AND NOT EXISTS (
              SELECT 1 FROM catalog_seen_items si
              WHERE si.account_id=:actor AND si.listing_id=l.id
          )
    """),
            {"actor": account_id, "ts": state.baseline_at, "max_id": int(state.baseline_max_id)},
        )
        or 0
    )
    return (True, new_count, total_all)


async def confirm_catalog_delivery(
    engine: AsyncEngine,
    platform: Platform,
    actor_external_id: str,
    delivered_ids: Sequence[int],
    baseline: tuple[datetime, int] | None = None,
) -> None:
    """записывает в историю просмотров только реально доставленные ботом карточки и границу первого входа."""
    if not delivered_ids and baseline is None:
        return
    async with engine.begin() as conn:
        account_id = await conn.scalar(
            text("SELECT id FROM user_accounts WHERE platform=:p AND external_id=:e"),
            {"p": platform, "e": actor_external_id},
        )
        if account_id is None:
            return
        if baseline is not None:
            await conn.execute(
                text("""
                INSERT INTO catalog_seen_state(account_id, baseline_at, baseline_max_id)
                VALUES (:actor, :ts, :max_id)
                ON CONFLICT (account_id) DO NOTHING
            """),
                {"actor": account_id, "ts": baseline[0], "max_id": baseline[1]},
            )
        if delivered_ids:
            await conn.execute(
                text("""
                INSERT INTO catalog_seen_items(account_id, listing_id)
                SELECT :actor, l.id
                FROM listings l
                WHERE l.id = ANY(CAST(:ids AS bigint[])) AND l.kind = 'found'
                ON CONFLICT (account_id, listing_id) DO NOTHING
            """),
                {"actor": account_id, "ids": list(delivered_ids)},
            )


async def entries(catalog: Catalog, ids: list[int]) -> list[Item]:
    if not ids:
        return []
    rows = await catalog.conn.execute(
        text("""
        SELECT id,author_id,title,place,storage,version,status,found_on,inventoried_on,features,published_at,
               kind,resolution,staff_confirmed,needs_check,merged_into_id,
               storage_info-'question' AS storage_info,
               (SELECT count(*) FROM listing_photos WHERE listing_id=listings.id AND state='approved') AS photo_count,
               COALESCE(
                   ARRAY(
                       SELECT position FROM listing_photos
                       WHERE listing_id=listings.id AND state='approved'
                       ORDER BY position
                   ),
                   '{}'::integer[]
               ) AS photo_positions
        FROM listings WHERE id=ANY(:ids) AND status='active'
        ORDER BY array_position(CAST(:ids AS bigint[]), id)
    """),
        {"ids": ids},
    )
    return [Item(**row) for row in rows.mappings()]

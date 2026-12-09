from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.items import ROOM, STORAGE, Item, description


@dataclass
class Catalog:
    conn: AsyncConnection
    actor: int

    async def _one(self, sql: str, **params: object) -> Item | None:
        row = (
            (await self.conn.execute(text(sql), {"actor": self.actor, **params}))
            .mappings()
            .one_or_none()
        )
        return Item(**row) if row else None

    async def draft(self, value: str) -> Item | None:
        fields = description(value)
        if not fields:
            return None
        return await self._one(
            """
            INSERT INTO drafts(author_id,title,place) VALUES (:actor,:title,:place)
            RETURNING id,author_id,title,place,storage,version
        """,
            title=fields[0],
            place=fields[1],
        )

    async def choose(self, number: int, version: int, storage: str) -> Item | None:
        if storage not in STORAGE:
            return None
        return await self._one(
            """
            UPDATE drafts SET storage=:storage,version=version+1
            WHERE id=:id AND author_id=:actor AND version=:v
              AND (:storage='finder' OR place<>'')
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
            RETURNING id,author_id,title,place,storage,version
        """,
            id=number,
            v=version,
            storage=storage,
        )

    async def publish(self, number: int, version: int) -> Item | None:
        item = await self._one(
            """
            INSERT INTO listings(draft_id,author_id,title,place,storage)
            SELECT id,author_id,title,place,storage FROM drafts
            WHERE id=:id AND author_id=:actor AND version=:v AND storage IS NOT NULL
            ON CONFLICT(draft_id) DO NOTHING
            RETURNING id,author_id,title,place,storage,version,status
        """,
            id=number,
            v=version,
        )
        if item:
            await self._record(item, "published")
            return item
        return await self._one(
            """
            SELECT id,author_id,title,place,storage,version,status FROM listings
            WHERE draft_id=:id AND author_id=:actor
        """,
            id=number,
        )

    async def _record(self, item: Item, kind: str) -> None:
        await self.conn.execute(
            text("""
            WITH changed AS (
                INSERT INTO listing_history(listing_id,version,actor_id,snapshot)
                SELECT id,version,:actor,jsonb_build_object('title',title,'place',place,
                    'storage',storage,'status',status) FROM listings WHERE id=:id
                RETURNING listing_id,version
            )
            INSERT INTO outbox(listing_id,version,kind)
            SELECT listing_id,version,:kind FROM changed
        """),
            {"actor": self.actor, "id": item.id, "kind": kind},
        )

    async def change(
        self,
        number: int,
        version: int,
        *,
        place: str | None = None,
        storage: str | None = None,
        archive: bool = False,
    ) -> Item | None:
        if sum((place is not None, storage is not None, archive)) != 1:
            return None
        if place is not None and not ROOM.fullmatch(place):
            return None
        if storage is not None and storage not in STORAGE:
            return None
        item = await self._one(
            """
            UPDATE listings SET place=coalesce(:place,place), storage=coalesce(:storage,storage),
                status=:status,version=version+1
            WHERE id=:id AND version=:v AND author_id=:actor AND status='active'
              AND (coalesce(:storage,storage)='finder' OR coalesce(:place,place)<>'')
            RETURNING id,author_id,title,place,storage,version,status
        """,
            id=number,
            v=version,
            place=place,
            storage=storage,
            status="archived" if archive else "active",
        )
        if item:
            await self._record(item, "archived" if archive else "updated")
        return item

    async def open(self, number: int) -> Item | None:
        return await self._one(
            """
            SELECT id,author_id,title,place,storage,version,status FROM listings WHERE id=:id
        """,
            id=number,
        )

    async def latest(self, *, mine: bool = False) -> list[Item]:
        rows = await self.conn.execute(
            text("""
            SELECT id,author_id,title,place,storage,version,status FROM listings
            WHERE status='active' AND (NOT :mine OR author_id=:actor)
            ORDER BY id DESC LIMIT 5
        """),
            {"mine": mine, "actor": self.actor},
        )
        return [Item(**row) for row in rows.mappings()]

    async def get_draft(self, number: int, version: int) -> Item | None:
        return await self._one(
            """
            SELECT id,author_id,title,place,storage,version FROM drafts
            WHERE id=:id AND author_id=:actor AND version=:v
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
        """,
            id=number,
            v=version,
        )

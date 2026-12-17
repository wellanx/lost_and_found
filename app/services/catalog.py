import json
from dataclasses import dataclass
from secrets import token_hex

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.categories import (
    CATEGORIES,
    PRIVATE,
    ROOM,
    campus,
    describe,
    next_stage,
    normalize_room,
    protected,
)
from app.domain.items import Item
from app.domain.storage import valid_storage

DRAFT_FIELDS = """id,author_id,title,place,storage,version,stage,features,storage_info,storage_flow,
    cardinality(uploads)>0 AS has_uploads,
    (cardinality(uploads)>1 OR EXISTS(
        SELECT 1 FROM draft_albums WHERE draft_id=drafts.id
    )) AS album"""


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
        fields = describe(value)
        if not fields:
            return None
        return await self._one(
            f"""
            INSERT INTO drafts(author_id,title,place,stage,features) VALUES (:actor,:title,:place,:stage,CAST(:features AS jsonb))
            RETURNING {DRAFT_FIELDS}
        """,
            title=fields.title,
            place=fields.room,
            stage=next_stage(fields.features),
            features=json.dumps(fields.features),
        )

    async def save_storage(
        self, item: Item, data: dict[str, str], storage: str | None = None
    ) -> Item | None:
        """пока автор уточняет место, читатели видят последнюю подтверждённую версию."""
        if item.author_id != self.actor:
            return None
        if item.status == "active":
            if storage:
                return await self.change(item.id, item.version, storage=storage, info=data)
            return await self._one(
                """
                UPDATE listings SET storage_flow=CAST(:flow AS jsonb)
                WHERE id=:id AND author_id=:actor AND version=:v AND status='active'
                RETURNING id,author_id,title,place,storage,version,status,features,storage_info,storage_flow
                """,
                id=item.id,
                v=item.version,
                flow=json.dumps({**data, "token": token_hex(4)}),
            )
        if storage and not valid_storage(item, storage, data):
            return None
        if item.status != "draft" or item.stage not in {"storage", "preview"}:
            return None
        return await self._one(
            f"""
            UPDATE drafts SET storage=coalesce(:storage,storage),storage_flow=CAST(:flow AS jsonb),
                storage_info=coalesce(CAST(:info AS jsonb),storage_info),
                version=version+1,stage=:stage,updated_at=now()
            WHERE id=:id AND author_id=:actor AND version=:v AND stage=:previous
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
            RETURNING {DRAFT_FIELDS}
            """,
            id=item.id,
            v=item.version,
            previous=item.stage,
            stage="preview" if storage else "storage",
            flow=json.dumps({} if storage else data),
            storage=storage,
            info=json.dumps(data) if storage else None,
        )

    async def publish(self, number: int, version: int) -> Item | None:
        item = await self._one(
            """
            INSERT INTO listings(draft_id,author_id,title,place,storage,features,storage_info)
            SELECT id,author_id,title,place,storage,features,storage_info FROM drafts
            WHERE id=:id AND author_id=:actor AND version=:v AND stage='preview' AND storage IS NOT NULL
            ON CONFLICT(draft_id) DO NOTHING
            RETURNING id,author_id,title,place,storage,version,status,features,storage_info
        """,
            id=number,
            v=version,
        )
        if item:
            await self.conn.execute(
                text("UPDATE drafts SET uploads='{}' WHERE id=:id AND author_id=:actor"),
                {"id": number, "actor": self.actor},
            )
            await self._record(item, "published")
            return item
        return await self._one(
            """
            SELECT id,author_id,title,place,storage,version,status,features,storage_info FROM listings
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
                    'storage',storage,'storage_info',storage_info,'status',status,'features',features) FROM listings WHERE id=:id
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
        info: dict[str, str] | None = None,
        archive: bool = False,
    ) -> Item | None:
        if sum((place is not None, storage is not None, archive)) != 1:
            return None
        if place is not None and not ROOM.fullmatch(place):
            return None
        original = await self.open(number)
        if not original or original.author_id != self.actor or original.version != version:
            return None
        if storage is not None and not valid_storage(original, storage, info or {}):
            return None
        features = dict(original.features)
        if place:
            if features.get("category") in PRIVATE:
                return None
            place = normalize_room(place)
            features["campus"] = campus(place) or features.get("campus", "skip")
        item = await self._one(
            """
            UPDATE listings SET place=coalesce(:place,place), storage=coalesce(:storage,storage),
                storage_info=CAST(:info AS jsonb), storage_flow='{}',
                status=:status,version=version+1,features=CAST(:features AS jsonb)
            WHERE id=:id AND version=:v AND author_id=:actor AND status='active'
            RETURNING id,author_id,title,place,storage,version,status,features,storage_info
        """,
            id=number,
            v=version,
            place=place,
            storage=storage,
            info=json.dumps(original.storage_info if storage is None else info or {}),
            status="archived" if archive else "active",
            features=json.dumps(features),
        )
        if item:
            await self._record(item, "archived" if archive else "updated")
        return item

    async def open(self, number: int) -> Item | None:
        return await self._one(
            """
            SELECT id,author_id,title,place,storage,version,status,features,
                CASE WHEN author_id=:actor THEN storage_info ELSE storage_info-'question' END AS storage_info,
                CASE WHEN author_id=:actor THEN storage_flow ELSE '{}'::jsonb END AS storage_flow
            FROM listings WHERE id=:id
        """,
            id=number,
        )

    async def latest(self, *, mine: bool = False) -> list[Item]:
        rows = await self.conn.execute(
            text("""
            SELECT id,author_id,title,place,storage,version,status,features,storage_info-'question' AS storage_info
            FROM listings WHERE status='active' AND (NOT :mine OR author_id=:actor)
            ORDER BY id DESC LIMIT 5
        """),
            {"mine": mine, "actor": self.actor},
        )
        return [Item(**row) for row in rows.mappings()]

    async def get_draft(self, number: int, version: int) -> Item | None:
        return await self._one(
            f"""
            SELECT {DRAFT_FIELDS} FROM drafts
            WHERE id=:id AND author_id=:actor AND version=:v
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
        """,
            id=number,
            v=version,
        )

    async def unfinished(self, offset: int = 0) -> list[Item]:
        rows = await self.conn.execute(
            text(f"""
            SELECT {DRAFT_FIELDS} FROM drafts
            WHERE author_id=:actor AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=drafts.id)
            ORDER BY updated_at DESC,id DESC LIMIT 6 OFFSET :offset
        """),
            {"actor": self.actor, "offset": offset},
        )
        return [Item(**row) for row in rows.mappings()]

    async def move_draft(
        self, number: int, version: int, stage: str, *, value: str | None = None
    ) -> Item | None:
        if stage not in ("storage", "describe", "caption"):
            return None
        item = await self.get_draft(number, version)
        if not item:
            return None
        if value is not None:
            parsed = describe(value)
            if not parsed or item.features.get("category") in PRIVATE:
                return None
            features = parsed.features
            if "campus" not in features and not parsed.room and "campus" in item.features:
                features["campus"] = item.features["campus"]
            return await self.save_form(
                item, next_stage(features), features, parsed.title, parsed.room
            )
        if item.stage in ("intent", "caption") and stage != "caption":
            return None
        if stage == "storage":
            stage = next_stage(item.features)
        return await self.save_form(item, stage, item.features, item.title, item.place)

    async def by_category(self, category: str) -> Item | None:
        if category not in CATEGORIES:
            return None
        return await self._one(
            f"""
            INSERT INTO drafts(author_id,title,place,stage,features)
            VALUES(:actor,:title,'',:stage,CAST(:features AS jsonb))
            RETURNING {DRAFT_FIELDS}
        """,
            title=CATEGORIES[category].title,
            stage="tech" if category == "tech" else "kind",
            features=json.dumps({"category": category, "generated": "yes"}),
        )

    async def save_form(
        self, item: Item, stage: str, features: dict[str, str], title: str, place: str
    ) -> Item | None:
        private = features.get("category") in PRIVATE
        if private:
            place = ""
            title = features.get("kind") or CATEGORIES[features["category"]].title
        if stage == "storage" and not features.get("category"):
            stage = "category"
        return await self._one(
            f"""
            UPDATE drafts SET stage=:stage,version=version+1,updated_at=now(),
                title=:title,place=:place,features=CAST(:features AS jsonb),
                uploads=CASE WHEN :private THEN '{{}}'::text[] ELSE uploads END,
                storage_flow='{{}}',storage=CASE WHEN :clear THEN NULL ELSE storage END,
                storage_info=CASE WHEN :clear THEN '{{}}'::jsonb ELSE storage_info END
            WHERE id=:id AND author_id=:actor AND version=:v
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
            RETURNING {DRAFT_FIELDS}
        """,
            id=item.id,
            v=item.version,
            stage=stage,
            title=title,
            place=place,
            features=json.dumps(features),
            private=private,
            clear=(item.storage == "here" and protected(features))
            or (
                item.storage == "finder"
                and item.features.get("category") != features.get("category")
            ),
        )

    async def delete_draft(self, number: int, version: int) -> bool:
        deleted = await self.conn.scalar(
            text("""
            DELETE FROM drafts WHERE id=:id AND author_id=:actor AND version=:v
            AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id) RETURNING true
        """),
            {"id": number, "actor": self.actor, "v": version},
        )
        return bool(deleted)

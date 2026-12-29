import json
from dataclasses import dataclass
from datetime import date, datetime
from secrets import token_hex

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.categories import (
    CATEGORIES,
    campus,
    describe,
    doc_kind,
    is_document_like,
    normalize_room,
)
from app.domain.items import Item
from app.domain.photos import photo_required
from app.domain.storage import MOSCOW, is_document, sanitize_storage_info, valid_storage


def _sanitize_doc(
    title: str, place: str, features: dict[str, str]
) -> tuple[str, str, dict[str, str], bool]:
    """убирает номер, фамилию и точную аудиторию у документов до сохранения в бд."""
    if not is_document_like(title, features.get("category", ""), features.get("kind", "")):
        return title, place, features, False
    clean = dict(features)
    kind = doc_kind(title, clean)
    clean["kind"] = kind
    if site := (clean.get("campus") or campus(place)):
        clean["campus"] = site
    clean.setdefault("category", "docs")
    return kind, "", clean, True


DRAFT_FIELDS = """id,author_id,title,place,storage,version,stage,found_on,features,storage_info,storage_flow,
    kind,private_note,
    cardinality(uploads)>0 AS has_uploads, cardinality(uploads) AS photo_count,
    (SELECT CASE WHEN count(*)<>cardinality(drafts.uploads) OR count(*)=0 THEN ''
        WHEN bool_or(state='rejected') THEN 'rejected'
        WHEN bool_and(state='approved') THEN 'approved'
        WHEN bool_or(state='pending') THEN 'pending' ELSE 'review' END
        FROM listing_photos WHERE draft_id=drafts.id AND listing_id IS NULL) AS photo_state,
    (cardinality(uploads)>1 OR EXISTS(
        SELECT 1 FROM draft_albums WHERE draft_id=drafts.id
    )) AS album"""

LISTING_FIELDS = """id,author_id,title,place,storage,version,status,found_on,inventoried_on,
    features,published_at,kind,resolution,staff_confirmed,needs_check,merged_into_id,
    (SELECT count(*) FROM listing_photos WHERE listing_id=listings.id AND state='approved') AS photo_count,
    COALESCE(
        ARRAY(
            SELECT position FROM listing_photos
            WHERE listing_id=listings.id AND state='approved'
            ORDER BY position
        ),
        '{}'::integer[]
    ) AS photo_positions,
    CASE WHEN author_id=:actor THEN storage_info ELSE storage_info-'question' END AS storage_info,
    CASE WHEN author_id=:actor THEN storage_flow ELSE '{}'::jsonb END AS storage_flow,
    CASE WHEN author_id=:actor THEN private_note ELSE '' END AS private_note"""

_UNSET = object()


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

    async def clear_unfinished(self) -> None:
        """удаляет незавершённую форму при выходе в меню или начале нового сценария."""
        await self.conn.execute(
            text("""
            DELETE FROM drafts
            WHERE author_id=:actor
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=drafts.id)
        """),
            {"actor": self.actor},
        )

    async def start_found(self, category: str) -> Item | None:
        """шаг 1 → шаг 2 (дата находки)."""
        if category not in CATEGORIES:
            return None
        await self.clear_unfinished()
        return await self._one(
            f"""
            INSERT INTO drafts(author_id,title,place,stage,features,kind)
            VALUES (:actor,:title,'','founddate',CAST(:features AS jsonb),'found')
            RETURNING {DRAFT_FIELDS}
        """,
            title=CATEGORIES[category].title,
            features=json.dumps({"category": category}),
        )

    async def start_lost(
        self,
        *,
        category: str = "",
        loss_day: date | None = None,
        title: str = "",
        place: str = "",
        features: dict[str, str] | None = None,
    ) -> Item | None:
        """начинает публикацию поста «ищу» из выбранной категории и даты."""
        await self.clear_unfinished()
        data = dict(features or {})
        if category in CATEGORIES:
            data["category"] = category
        fallback = CATEGORIES[category].title if category in CATEGORIES else "потерянная вещь"
        return await self._one(
            f"""
            INSERT INTO drafts(author_id,title,place,stage,found_on,features,kind)
            VALUES (:actor,:title,:place,'describe',:day,CAST(:features AS jsonb),'lost')
            RETURNING {DRAFT_FIELDS}
        """,
            title=(title or fallback)[:100],
            place=place[:80],
            day=loss_day,
            features=json.dumps(data),
        )

    async def draft(self, value: str) -> Item | None:
        """быстрое создание формы находки из фразы «нашёл термос, B528»."""
        fields = describe(value)
        if not fields:
            return None
        await self.clear_unfinished()
        title, place, features, _ = _sanitize_doc(fields.title, fields.room, fields.features)
        stage = "founddate" if features.get("category") else "category"
        return await self._one(
            f"""
            INSERT INTO drafts(author_id,title,place,stage,features,kind)
            VALUES (:actor,:title,:place,:stage,CAST(:features AS jsonb),'found')
            RETURNING {DRAFT_FIELDS}
        """,
            title=title,
            place=place,
            stage=stage,
            features=json.dumps(features),
        )

    async def set_category(self, item: Item, category: str) -> Item | None:
        if category not in CATEGORIES or item.author_id != self.actor:
            return None
        features = {**item.features, "category": category}
        raw_title = (
            CATEGORIES[category].title if item.title in ("", "фото без описания") else item.title
        )
        title, place, features, is_doc = _sanitize_doc(raw_title, item.place, features)
        if is_doc:
            await self.conn.execute(
                text("DELETE FROM listing_photos WHERE draft_id=:id AND listing_id IS NULL"),
                {"id": item.id},
            )
        return await self._one(
            f"""
            UPDATE drafts SET stage='founddate', title=:title, place=:place,
                uploads=CASE WHEN :is_doc THEN '{{}}'::text[] ELSE uploads END,
                features=CAST(:features AS jsonb), version=version+1, updated_at=now()
            WHERE id=:id AND author_id=:actor AND version=:v
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
            RETURNING {DRAFT_FIELDS}
        """,
            id=item.id,
            v=item.version,
            title=title,
            place=place,
            is_doc=is_doc,
            features=json.dumps(features),
        )

    async def set_found_date(self, item: Item, day: date | None) -> Item | None:
        if item.author_id != self.actor:
            return None
        if day and day > datetime.now(MOSCOW).date():
            return None
        # на шаг 4 сразу переходим, только если уже есть описание и (есть фото или это docs)
        already_described = bool(item.place) or (
            item.title not in ("", "фото без описания")
            and item.title not in {c.title for c in CATEGORIES.values()}
        )
        needs_photo = photo_required(item) and not item.has_uploads
        next_st = "storage" if already_described and not needs_photo else "describe"
        return await self._one(
            f"""
            UPDATE drafts SET found_on=:day, stage=:stage, version=version+1, updated_at=now()
            WHERE id=:id AND author_id=:actor AND version=:v
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
            RETURNING {DRAFT_FIELDS}
        """,
            id=item.id,
            v=item.version,
            day=day,
            stage=next_st,
        )

    async def set_found_description(self, item: Item, raw_text: str) -> Item | None:
        if item.author_id != self.actor:
            return None
        parsed = describe(raw_text)
        if not parsed:
            return None
        features = dict(item.features)
        for k, v in parsed.features.items():
            if k == "category" and "category" in features:
                continue
            features[k] = v
        title, place, features, is_doc = _sanitize_doc(parsed.title, parsed.room, features)
        if is_doc:
            await self.conn.execute(
                text("DELETE FROM listing_photos WHERE draft_id=:id AND listing_id IS NULL"),
                {"id": item.id},
            )
        # для обычной находки без фото сохраняем текст, но оставляем на шаге describe до отправки фото
        next_st = "storage" if (item.has_uploads or is_doc) else "describe"
        return await self._one(
            f"""
            UPDATE drafts SET title=:title, place=:place, features=CAST(:features AS jsonb),
                uploads=CASE WHEN :is_doc THEN '{{}}'::text[] ELSE uploads END,
                stage=:stage, storage_flow='{{}}', version=version+1, updated_at=now()
            WHERE id=:id AND author_id=:actor AND version=:v
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
            RETURNING {DRAFT_FIELDS}
        """,
            id=item.id,
            v=item.version,
            title=title,
            place=place,
            is_doc=is_doc,
            features=json.dumps(features),
            stage=next_st,
        )

    async def reset_uploads(self, item: Item) -> Item | None:
        """сбрасывает битые вложения и возвращает на шаг отправки фото, сохраняя текст."""
        if item.author_id != self.actor:
            return None
        return await self._one(
            f"""
            UPDATE drafts SET uploads='{{}}', stage='describe', storage_flow='{{}}',
                version=version+1, updated_at=now()
            WHERE id=:id AND author_id=:actor AND version=:v
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
            RETURNING {DRAFT_FIELDS}
        """,
            id=item.id,
            v=item.version,
        )

    async def set_draft_step(
        self, item: Item, stage: str, *, flow: dict[str, str] | None = None
    ) -> Item | None:
        if item.author_id != self.actor:
            return None
        return await self._one(
            f"""
            UPDATE drafts SET stage=:stage, storage_flow=CAST(:flow AS jsonb),
                version=version+1, updated_at=now()
            WHERE id=:id AND author_id=:actor AND version=:v
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
            RETURNING {DRAFT_FIELDS}
        """,
            id=item.id,
            v=item.version,
            stage=stage,
            flow=json.dumps(flow or {}),
        )

    async def publish_now(
        self, number: int, version: int, *, storage: str, info: dict[str, str] | None = None
    ) -> Item | None:
        """сразу публикует находку на шаге 4 без отдельного экрана предпросмотра."""
        from app.services.ops import is_flag_enabled

        if await is_flag_enabled(self.conn, "pause_publications"):
            return None
        draft = await self.get_draft(number, version)
        if not draft:
            # идемпотентность при двойном нажатии кнопки публикации
            return await self._one(
                f"SELECT {LISTING_FIELDS} FROM listings WHERE draft_id=:id AND author_id=:actor",
                id=number,
            )
        storage_data = sanitize_storage_info(draft, storage, info or {})
        if not valid_storage(draft, storage, storage_data):
            return None
        if photo_required(draft) and not draft.has_uploads:
            return None
        if draft.found_on and draft.found_on > datetime.now(MOSCOW).date():
            return None
        await self.conn.execute(
            text("""
            UPDATE drafts SET storage=:storage, storage_info=CAST(:info AS jsonb),
                storage_flow='{}', stage='preview'
            WHERE id=:id AND author_id=:actor AND version=:v
        """),
            {
                "id": number,
                "actor": self.actor,
                "v": version,
                "storage": storage,
                "info": json.dumps(storage_data),
            },
        )
        item = await self._one(
            """
            INSERT INTO listings(draft_id,author_id,title,place,storage,found_on,features,storage_info,kind)
            SELECT id,author_id,title,place,storage,found_on,features,storage_info,'found'
            FROM drafts
            WHERE id=:id AND author_id=:actor AND version=:v AND storage IS NOT NULL
            ON CONFLICT(draft_id) DO NOTHING
            RETURNING id,author_id,title,place,storage,version,status,found_on,inventoried_on,features,storage_info,kind
        """,
            id=number,
            v=version,
        )
        if item:
            if is_document(draft):
                await self.conn.execute(
                    text("DELETE FROM listing_photos WHERE draft_id=:id AND listing_id IS NULL"),
                    {"id": number},
                )
            else:
                # привязываем уже обработанные фото (если успели скачаться на шаге 3→4)
                await self.conn.execute(
                    text("""
                    UPDATE listing_photos SET listing_id=:listing
                    WHERE draft_id=:id AND state='approved' AND listing_id IS NULL
                """),
                    {"id": number, "listing": item.id},
                )
            await self.conn.execute(
                text("UPDATE drafts SET uploads='{}' WHERE id=:id AND author_id=:actor"),
                {"id": number, "actor": self.actor},
            )
            await self._record(item, "published")
            return await self.open(item.id)
        return await self._one(
            f"SELECT {LISTING_FIELDS} FROM listings WHERE draft_id=:id AND author_id=:actor",
            id=number,
        )

    async def set_lost_description(
        self, item: Item, raw_text: str, *, stage: str = "lost_confirm"
    ) -> Item | None:
        if item.author_id != self.actor or item.kind != "lost":
            return None
        parsed = describe(raw_text)
        if not parsed:
            return None
        features = dict(item.features)
        for k, v in parsed.features.items():
            if k == "category" and "category" in features:
                continue
            features[k] = v
        title, place, features, is_doc = _sanitize_doc(
            parsed.title, parsed.room or item.place, features
        )
        if is_doc:
            await self.conn.execute(
                text("DELETE FROM listing_photos WHERE draft_id=:id AND listing_id IS NULL"),
                {"id": item.id},
            )
        return await self._one(
            f"""
            UPDATE drafts SET title=:title, place=:place, features=CAST(:features AS jsonb),
                uploads=CASE WHEN :is_doc THEN '{{}}'::text[] ELSE uploads END,
                stage=:stage, version=version+1, updated_at=now()
            WHERE id=:id AND author_id=:actor AND version=:v AND kind='lost'
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id)
            RETURNING {DRAFT_FIELDS}
        """,
            id=item.id,
            v=item.version,
            title=title,
            place=place,
            is_doc=is_doc,
            features=json.dumps(features),
            stage=stage,
        )

    async def publish_lost_now(self, number: int, version: int) -> Item | None:
        """сразу публикует пост «ищу» (kind='lost', storage=NULL) в общий каталог."""
        from app.services.ops import is_flag_enabled

        if await is_flag_enabled(self.conn, "pause_publications"):
            return None
        form = await self.get_draft(number, version)
        if not form:
            return await self._one(
                f"SELECT {LISTING_FIELDS} FROM listings WHERE draft_id=:id AND author_id=:actor",
                id=number,
            )
        if form.kind != "lost":
            return None
        item = await self._one(
            """
            INSERT INTO listings(draft_id,author_id,title,place,storage,found_on,features,storage_info,kind)
            SELECT id,author_id,title,place,NULL,found_on,features,'{}'::jsonb,'lost'
            FROM drafts
            WHERE id=:id AND author_id=:actor AND version=:v AND kind='lost'
            ON CONFLICT(draft_id) DO NOTHING
            RETURNING id,author_id,title,place,storage,version,status,found_on,inventoried_on,features,storage_info,kind
        """,
            id=number,
            v=version,
        )
        if item:
            if is_document(form):
                await self.conn.execute(
                    text("DELETE FROM listing_photos WHERE draft_id=:id AND listing_id IS NULL"),
                    {"id": number},
                )
            else:
                await self.conn.execute(
                    text("""
                    UPDATE listing_photos SET listing_id=:listing
                    WHERE draft_id=:id AND state='approved' AND listing_id IS NULL
                """),
                    {"id": number, "listing": item.id},
                )
            await self.conn.execute(
                text("UPDATE drafts SET uploads='{}' WHERE id=:id AND author_id=:actor"),
                {"id": number, "actor": self.actor},
            )
            await self._record(item, "published")
            return await self.open(item.id)
        return await self._one(
            f"SELECT {LISTING_FIELDS} FROM listings WHERE draft_id=:id AND author_id=:actor",
            id=number,
        )

    async def save_storage(
        self, item: Item, data: dict[str, str], storage: str | None = None
    ) -> Item | None:
        """смена места хранения у опубликованной находки."""
        if item.author_id != self.actor or item.status != "active" or item.kind != "found":
            return None
        if storage:
            return await self.change(item.id, item.version, storage=storage, info=data)
        return await self._one(
            f"""
            UPDATE listings SET storage_flow=CAST(:flow AS jsonb)
            WHERE id=:id AND author_id=:actor AND version=:v AND status='active' AND kind='found'
            RETURNING {LISTING_FIELDS}
            """,
            id=item.id,
            v=item.version,
            flow=json.dumps({**data, "token": token_hex(4)}),
        )

    async def _record(self, item: Item, kind: str) -> None:
        await self.conn.execute(
            text("""
            WITH changed AS (
                INSERT INTO listing_history(listing_id,version,actor_id,snapshot)
                SELECT id,version,:actor,jsonb_build_object('title',title,'place',place,'kind',kind,
                    'found_on',found_on,'inventoried_on',inventoried_on,'storage',storage,
                    'storage_info',storage_info-'question','status',status,'features',features,
                    'resolution',resolution)
                FROM listings WHERE id=:id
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
        original = await self.open(number)
        if not original or original.author_id != self.actor or original.version != version:
            return None
        clean_info = (
            sanitize_storage_info(original, storage, info or {})
            if storage is not None
            else original.storage_info
        )
        if storage is not None and (
            original.kind != "found" or not valid_storage(original, storage, clean_info)
        ):
            return None
        features = dict(original.features)
        if place is not None:
            raw_place = (
                normalize_room(place.strip()) if len(place.strip()) <= 6 else place.strip()[:80]
            )
            if site := campus(raw_place):
                features["campus"] = site
            place = "" if is_document(original) else raw_place
        item = await self._one(
            """
            UPDATE listings SET place=coalesce(:place,place), storage=coalesce(:storage,storage),
                storage_info=CAST(:info AS jsonb), storage_flow='{}',
                status=:status,version=version+1,features=CAST(:features AS jsonb)
            WHERE id=:id AND version=:v AND author_id=:actor AND status='active'
            RETURNING id,author_id,title,place,storage,version,status,found_on,inventoried_on,features,storage_info,kind
        """,
            id=number,
            v=version,
            place=place,
            storage=storage,
            info=json.dumps(clean_info),
            status="archived" if archive else "active",
            features=json.dumps(features),
        )
        if item:
            event_kind = (
                "archived" if archive else ("storage_changed" if storage is not None else "updated")
            )
            await self._record(item, event_kind)
            opened = await self.open(item.id)
            if storage is not None and opened:
                from app.domain.storage import storage_text
                from app.services.chat import notify_storage_participants

                await notify_storage_participants(self.conn, opened.id, storage_text(opened))
                if await self.conn.scalar(
                    text("SELECT to_regclass('public.listing_movements') IS NOT NULL")
                ):
                    from app.services.guide import record_movement

                    await record_movement(
                        self.conn,
                        listing_id=opened.id,
                        actor_id=self.actor,
                        point_code=None,
                        note=storage_text(opened),
                    )
            return opened
        return None

    async def open(self, number: int) -> Item | None:
        return await self._one(
            f"SELECT {LISTING_FIELDS} FROM listings WHERE id=:id",
            id=number,
        )

    async def my_listings(
        self, *, kind: str | None = None, archived: bool = False, offset: int = 0
    ) -> list[Item]:
        status_clause = (
            "status IN ('archived','returned')"
            if archived
            else "status IN ('active','agreed','pending_confirm')"
        )
        kind_clause = "AND kind=:kind" if kind else ""
        rows = await self.conn.execute(
            text(f"""
            SELECT {LISTING_FIELDS}
            FROM listings
            WHERE author_id=:actor AND {status_clause} {kind_clause}
            ORDER BY id DESC LIMIT 6 OFFSET :offset
        """),
            {"actor": self.actor, "kind": kind, "offset": offset},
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

    async def delete_draft(self, number: int, version: int) -> bool:
        deleted = await self.conn.scalar(
            text("""
            DELETE FROM drafts WHERE id=:id AND author_id=:actor AND version=:v
            AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id) RETURNING true
        """),
            {"id": number, "actor": self.actor, "v": version},
        )
        return bool(deleted)

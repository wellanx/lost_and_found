"""скачивание только для предпросмотра, без открытой транзакции во время сети."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from secrets import token_hex
from typing import Protocol

from PIL import Image
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Settings
from app.domain.events import Screen
from app.domain.photos import Photo, allowed, prepare
from app.infrastructure.photos import S3, STORAGE_ERRORS
from app.services.catalog import Catalog

FILE_ERRORS = (
    *STORAGE_ERRORS,
    Image.DecompressionBombError,
    SyntaxError,
    EOFError,
)


class Store(Protocol):
    async def put(self, key: str, photo: Photo) -> None: ...
    async def get(self, key: str, thumb: bool, digest: str) -> bytes: ...
    async def delete(self, key: str) -> None: ...


type Fetch = Callable[[str], Awaitable[bytes]]


@dataclass
class Photos:
    store: Store
    fetch: Fetch
    approved: frozenset[str] = frozenset()

    @classmethod
    def configured(cls, settings: Settings, fetch: Fetch) -> "Photos | None":
        if not settings.s3_endpoint:
            return None
        return cls(S3(settings), fetch, frozenset(settings.photo_approved_hashes.split()))

    async def stage(self, engine: AsyncEngine, actor: int, number: int, version: int) -> None:
        params = {"id": number, "actor": actor, "version": version}
        async with engine.begin() as conn:
            item = await Catalog(conn, actor).get_draft(number, version)
            if (
                not item
                or not item.has_uploads
                or item.photo_state
                or item.stage != "preview"
                or not allowed(item)
            ):
                return
            uploads = await conn.scalar(
                text(
                    "SELECT uploads FROM drafts WHERE id=:id AND author_id=:actor AND version=:version"
                ),
                params,
            )
            if not uploads:
                return
            keys = [token_hex(16) for _ in uploads]
            # если процесс завершится между записью файла и фиксацией в базе, объект не потеряется
            await conn.execute(
                text(
                    "INSERT INTO photo_cleanup(object_key,due_at) VALUES (:key,now()+interval '1 hour')"
                ),
                [{"key": k} for k in keys],
            )
        try:
            rows = []
            async with asyncio.timeout(90):
                for i, (key, file) in enumerate(zip(keys, uploads, strict=True), 1):
                    photo = await asyncio.to_thread(prepare, await self.fetch(file))
                    await self.store.put(key, photo)
                    rows.append(
                        {
                            "key": key,
                            "id": number,
                            "position": i,
                            "digest": photo.digest,
                            "thumb": sha256(photo.thumb).hexdigest(),
                            "state": "approved" if photo.digest in self.approved else "pending",
                        }
                    )
            async with engine.begin() as conn:
                current = await conn.scalar(
                    text("""
                    SELECT uploads FROM drafts WHERE id=:id AND author_id=:actor AND version=:version
                    AND stage='preview' AND NOT EXISTS(SELECT 1 FROM listings WHERE draft_id=:id)
                    FOR UPDATE
                """),
                    params,
                )
                if current != uploads or await conn.scalar(
                    text("SELECT EXISTS(SELECT 1 FROM listing_photos WHERE draft_id=:id)"), params
                ):
                    return
                await conn.execute(
                    text("""
                    INSERT INTO listing_photos(object_key,draft_id,position,digest,thumb_digest,state)
                    VALUES (:key,:id,:position,:digest,:thumb,:state)
                """),
                    rows,
                )
                await conn.execute(
                    text("DELETE FROM photo_cleanup WHERE object_key=ANY(:keys)"), {"keys": keys}
                )
        finally:
            async with engine.begin() as conn:
                await conn.execute(
                    text("UPDATE photo_cleanup SET due_at=now() WHERE object_key=ANY(:keys)"),
                    {"keys": keys},
                )

    async def render(self, engine: AsyncEngine, actor: int, screen: Screen) -> Screen:
        from app.dialogs.catalog import STALE, card, draft_screen

        preview = screen.step.startswith("preview:")
        if preview:
            _, num, ver = screen.step.split(":")
            number, version = int(num), int(ver)
            if not any(b.action.startswith(("publish:", "withphotos:")) for b in screen.buttons):
                return screen
            try:
                await self.stage(engine, actor, number, version)
            except FILE_ERRORS:
                return replace(
                    screen,
                    text=screen.text
                    + "\nне удалось обработать фото. проверь формат и размер или повтори позже.",
                )
            async with engine.connect() as conn:
                item = await Catalog(conn, actor).get_draft(number, version)
            if not item:
                return STALE
            screen = draft_screen(item)
            if item.photo_state != "approved" or not allowed(item):
                return screen
            index = 1
        elif screen.photo_ref:
            number, version, index = screen.photo_ref
        else:
            return screen

        async def lookup() -> tuple[str, str] | None:
            async with engine.connect() as conn:
                catalog = Catalog(conn, actor)
                current = (
                    await catalog.get_draft(number, version)
                    if preview
                    else await catalog.open(number)
                )
                if not current or current.version != version or not allowed(current):
                    return None
                if preview:
                    if current.stage != "preview" or current.photo_state != "approved":
                        return None
                    condition = "draft_id=:id AND listing_id IS NULL"
                else:
                    if current.status != "active":
                        return None
                    condition = "listing_id=:id"
                row = (
                    await conn.execute(
                        text(f"""
                    SELECT object_key,digest,thumb_digest FROM listing_photos
                    WHERE {condition} AND position=:position AND state='approved'
                """),
                        {"id": number, "position": index},
                    )
                ).one_or_none()
                return (
                    (row.object_key, row.thumb_digest if preview else row.digest) if row else None
                )

        ref = await lookup()
        if ref:
            try:
                data = await self.store.get(ref[0], preview, ref[1])
            except STORAGE_ERRORS:
                return replace(screen, text="фото временно недоступно.\n" + screen.text)
            if ref == await lookup():
                return replace(screen, image=data)
        if preview:
            return STALE
        async with engine.connect() as conn:
            return card(await Catalog(conn, actor).open(number), actor, "карточка изменилась.\n")


async def collect(store: Store, engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        keys = (
            await conn.scalars(
                text("""
            SELECT object_key FROM photo_cleanup WHERE due_at<=now() ORDER BY due_at LIMIT 20
        """)
            )
        ).all()
    for key in keys:
        try:
            await store.delete(key)
        except STORAGE_ERRORS:
            # при отказе хранилища очередь остаётся в базе
            break
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM photo_cleanup WHERE object_key=:key"), {"key": key}
            )

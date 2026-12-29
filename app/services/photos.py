"""обработка и хранение фото в закрытом s3 без лишних шагов подтверждения."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from secrets import token_hex
from typing import Protocol

from PIL import Image
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Settings
from app.domain.events import Screen
from app.domain.photos import Photo, allowed, photo_required, prepare
from app.infrastructure.photos import S3, STORAGE_ERRORS
from app.services.catalog import Catalog

FILE_ERRORS = (*STORAGE_ERRORS, Image.DecompressionBombError, SyntaxError, EOFError)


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
        """скачивает, очищает exif, сжимает и кладёт фото черновика в закрытый s3."""
        params = {"id": number, "actor": actor, "version": version}
        async with engine.begin() as conn:
            item = await Catalog(conn, actor).get_draft(number, version)
            if not item or not item.has_uploads or item.photo_state or not allowed(item):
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
                            "state": "approved",
                        }
                    )
            async with engine.begin() as conn:
                current = await conn.scalar(
                    text("""
                    SELECT uploads FROM drafts WHERE id=:id AND author_id=:actor AND version=:version
                    AND NOT EXISTS(SELECT 1 FROM listings WHERE draft_id=:id)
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

    async def _resolve_photo(
        self,
        engine: AsyncEngine,
        actor: int,
        screen: Screen,
        *,
        in_stream: bool = False,
        allow_fallback: bool = True,
    ) -> Screen:
        from app.dialogs.cards import card

        if not screen.photo_ref:
            return screen
        number, version, index = screen.photo_ref

        async def lookup() -> tuple[str, str] | None:
            async with engine.connect() as conn:
                current = await Catalog(conn, actor).open(number)
                if (
                    not current
                    or current.status != "active"
                    or current.version != version
                    or not allowed(current)
                ):
                    return None
                row = (
                    await conn.execute(
                        text("""
                    SELECT object_key,digest FROM listing_photos
                    WHERE listing_id=:id AND position=:position AND state='approved'
                """),
                        {"id": number, "position": index},
                    )
                ).one_or_none()
                return (row.object_key, row.digest) if row else None

        ref = await lookup()
        if ref:
            try:
                data = await self.store.get(ref[0], False, ref[1])
            except (*STORAGE_ERRORS, KeyError):
                return replace(
                    screen, text="фото временно недоступно.\n" + screen.text, photo_ref=None
                )
            if ref == await lookup():
                return replace(screen, image=data)
        if in_stream:
            async with engine.connect() as conn:
                current = await Catalog(conn, actor).open(number)
            if (
                allow_fallback
                and current
                and current.status == "active"
                and allowed(current)
                and current.photo_count > 0
            ):
                fallback = card(
                    current,
                    actor,
                    include_home=False,
                    in_place=True,
                    cover_photo=index,
                )
                if fallback.photo_ref and fallback.photo_ref != screen.photo_ref:
                    return await self._resolve_photo(
                        engine, actor, fallback, in_stream=True, allow_fallback=False
                    )
            return replace(screen, photo_ref=None)
        async with engine.connect() as conn:
            current = await Catalog(conn, actor).open(number)
            notice = "" if (current and current.status != "active") else "карточка изменилась.\n"
            fallback = card(current, actor, notice, in_place=screen.in_place, cover_photo=index)
            fallback = replace(
                fallback,
                target_message_id=screen.target_message_id,
                target_has_photo=screen.target_has_photo,
            )
        if allow_fallback and fallback.photo_ref and fallback.photo_ref != screen.photo_ref:
            return await self._resolve_photo(
                engine, actor, fallback, in_stream=False, allow_fallback=False
            )
        return fallback

    async def render(self, engine: AsyncEngine, actor: int, screen: Screen) -> Screen:
        # подготавливаем фото в s3 перед публикацией (шаг 4 находки или фото к «ищу»)
        if screen.step.startswith(("fwhere:", "ldesc:", "lpub:")):
            _, num, ver = screen.step.split(":")
            number, version = int(num), int(ver)
            try:
                await self.stage(engine, actor, number, version)
            except FILE_ERRORS:
                if screen.step.startswith("fwhere:"):
                    from app.dialogs.found import found_draft_screen

                    async with engine.begin() as conn:
                        cat = Catalog(conn, actor)
                        item = await cat.get_draft(number, version)
                        if item and photo_required(item):
                            reset = await cat.reset_uploads(item)
                            if reset:
                                retry_screen = found_draft_screen(reset)
                                return replace(
                                    retry_screen,
                                    text="⚠️ **не удалось обработать фото**\nпришли другой снимок (jpeg, png, webp, heic и др.).\n\n"
                                    + retry_screen.text,
                                )
                return replace(
                    screen,
                    text=screen.text
                    + "\n\n⚠️ не удалось обработать фото — можно продолжить без него.",
                )
            return screen

        if screen.messages:
            rendered = [
                await self._resolve_photo(engine, actor, sub, in_stream=True)
                for sub in screen.messages
            ]
            return replace(screen, messages=tuple(rendered))

        return await self._resolve_photo(engine, actor, screen)


async def collect(store: Store, engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        keys = (
            await conn.scalars(
                text("""
            UPDATE photo_cleanup SET due_at=now()+interval '1 minute'
            WHERE object_key IN (
                SELECT object_key FROM photo_cleanup WHERE due_at<=now()
                ORDER BY due_at LIMIT 20 FOR UPDATE SKIP LOCKED
            ) RETURNING object_key
        """)
            )
        ).all()
    for key in keys:
        try:
            await store.delete(key)
        except STORAGE_ERRORS:
            break
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM photo_cleanup WHERE object_key=:key"), {"key": key}
            )


async def cleanup_loop(store: Store, engine: AsyncEngine) -> None:
    while True:
        try:
            await collect(store, engine)
        except (SQLAlchemyError, OSError, TimeoutError):
            pass
        await asyncio.sleep(60)

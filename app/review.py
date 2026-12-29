"""локальная проверка снимков в очереди review (если включена вручную)."""

import asyncio
import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.settings import Settings
from app.infrastructure.photos import S3
from app.services.photos import Store


async def decide(engine: AsyncEngine, key: str, approved: bool) -> bool:
    async with engine.begin() as conn:
        return bool(
            await conn.scalar(
                text("""
            UPDATE listing_photos SET state=:state
            WHERE object_key=:key AND state='review' AND listing_id IS NULL RETURNING true
        """),
                {"key": key, "state": "approved" if approved else "rejected"},
            )
        )


async def awaiting_review(engine: AsyncEngine, key: str) -> bool:
    async with engine.connect() as conn:
        return bool(
            await conn.scalar(
                text("""
            SELECT true FROM listing_photos WHERE object_key=:key AND state='review' AND listing_id IS NULL
        """),
                {"key": key},
            )
        )


async def review(engine: AsyncEngine, store: Store) -> None:
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text("""
            SELECT object_key,digest FROM listing_photos
            WHERE state='review' AND listing_id IS NULL ORDER BY draft_id,position LIMIT 20
        """)
            )
        ).all()
    if not rows:
        print("нет фото на проверке.")
    for key, digest in rows:
        if not await awaiting_review(engine, key):
            continue
        data = await store.get(key, False, digest)
        if not await awaiting_review(engine, key):
            continue
        with TemporaryDirectory() as directory:
            file = Path(directory) / "item.jpg"
            file.write_bytes(data)
            print("открой локальную копию", file)
            answer = await asyncio.to_thread(
                input, "разрешить показ в двух ботах? да / нет / выход "
            )
        if answer not in ("да", "нет"):
            break
        if not await decide(engine, key, answer == "да"):
            print("этот снимок уже недоступен.")


async def main() -> None:
    settings = Settings()
    engine = create_async_engine(settings.database(), hide_parameters=True)
    try:
        await review(engine, S3(settings))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, EOFError):
        pass
    except Exception as error:  # noqa: BLE001 — скрываем адреса и ключи в ответах хранилища
        raise SystemExit("проверка прервана · " + type(error).__name__) from None

"""локальная проверка только тех снимков, которые автор разрешил показать."""

import asyncio
import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.settings import Settings
from app.domain.categories import CATEGORIES, next_stage, private_fields
from app.infrastructure.photos import S3
from app.services.catalog import Catalog
from app.services.photos import Store, collect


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


async def flag_document(engine: AsyncEngine, store: Store, key: str) -> bool:
    """согласие на один кадр не разрешает публиковать остальные снимки документа."""
    async with engine.begin() as conn:
        row = (
            await conn.execute(
                text("""
            SELECT d.id,d.author_id,d.version FROM listing_photos p JOIN drafts d ON d.id=p.draft_id
            WHERE p.object_key=:key AND p.state='review' AND p.listing_id IS NULL
            AND NOT EXISTS(SELECT 1 FROM listings WHERE draft_id=d.id) FOR UPDATE OF d
        """),
                {"key": key},
            )
        ).one_or_none()
        if not row:
            return False
        catalog = Catalog(conn, row.author_id)
        draft = await catalog.get_draft(row.id, row.version)
        if not draft:
            return False
        data = private_fields("docs", "", draft.features.get("campus", ""))
        changed = await catalog.save_form(
            draft, next_stage(data), data, CATEGORIES["docs"].title, ""
        )
    await collect(store, engine)
    return bool(changed)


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
        print("нет фото с согласием на проверку.")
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
            print(
                "для карты или документа выбери «документ». отклони ключи, лица, личные данные и сомнительные снимки."
            )
            answer = await asyncio.to_thread(
                input, "разрешить показ в двух ботах? да / нет / документ / выход "
            )
        if answer == "документ":
            if not await flag_document(engine, store, key):
                print("этот снимок уже недоступен.")
            continue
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

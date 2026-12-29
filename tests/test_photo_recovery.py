"""проверки восстановления после сбоя загрузки, неподдерживаемых файлов и фоновой очистки S3."""

import asyncio
import os
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError  # type: ignore[import-untyped]
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform
from app.domain.events import Event
from app.infrastructure.photos import S3
from app.services.dispatch import dispatch
from app.services.photos import Photos, cleanup_loop, collect
from tests.helpers import DIRECTIONS, key, listing_id
from tests.samples import THERMOS
from tests.test_photos import MemoryStore, isolated_settings, picture, send
from tests.test_uploads import uploads


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_second_photo_timeout_cleans_up_and_publishes(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    store = MemoryStore()
    data = picture()
    fetch = AsyncMock(side_effect=[data, TimeoutError(), data])
    photos = Photos(store, fetch)
    event = Event(source, uuid4().hex, "private", "first", THERMOS, files=("first", "second"))
    s_date = await dispatch(engine, event, photos)
    assert s_date
    failed = await send(engine, photos, event, action=key(s_date, "сегодня"))
    assert "не удалось обработать фото" in failed.text and not store.objects
    assert failed.step.startswith("fdesc:") and "чёрный термос" in failed.text
    assert await uploads(engine, event.actor) == [[]]
    await engine.dispose()
    retry_where = await dispatch(
        engine, replace(event, key=uuid4().hex, text="", files=("good",)), photos
    )
    assert retry_where and retry_where.step.startswith("fwhere:")
    published = await send(engine, photos, event, action=key(retry_where, "у меня"))
    assert "готово" in published.text and published.image is not None
    assert await uploads(engine, event.actor) == [[]]
    lid = listing_id(published)
    public = await send(engine, photos, replace(event, platform=target), f"№{lid}")
    assert "термос" in public.text and "B528" in public.text and public.image is not None


@pytest.mark.parametrize("platform", ["time", "telegram"])
async def test_unsupported_keeps_step(engine: AsyncEngine, platform: Platform) -> None:
    data = picture()
    photos = Photos(MemoryStore(), AsyncMock(return_value=data))
    event = Event(platform, uuid4().hex, "private", "first")
    s1 = await send(engine, photos, event, "нашёл")
    s2 = await send(engine, photos, event, action=key(s1, "💧 термосы"))
    s3 = await send(engine, photos, event, action=key(s2, "сегодня"))
    wrong = await dispatch(engine, replace(event, key="wrong", unsupported=True), photos)
    assert wrong and "jpeg" in wrong.text and wrong.buttons == s3.buttons and wrong.step == s3.step
    # после ошибки можно нормально прислать фото с подписью и опубликовать
    s4 = await dispatch(engine, replace(event, key="ok", text=THERMOS, files=("img1",)), photos)
    assert s4 and s4.step.startswith("fwhere:")
    pub = await send(engine, photos, event, action=key(s4, "у меня"))
    assert pub.image is not None


async def test_failed_delete_retried_without_messages(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = S3(isolated_settings()) if os.getenv("PHOTO_TEST_ENV") else MemoryStore()
    data = picture()
    photos = Photos(store, AsyncMock(return_value=data))
    event = Event("time", uuid4().hex, "private", "first", THERMOS, files=("first",))
    s_date = await dispatch(engine, event, photos)
    assert s_date
    s_where = await send(engine, photos, event, action=key(s_date, "сегодня"))
    draft_id = int(s_where.step.split(":")[1])
    async with engine.connect() as conn:
        obj = await conn.scalar(
            text("SELECT object_key FROM listing_photos WHERE draft_id=:id"), {"id": draft_id}
        )
        assert isinstance(obj, str)
    if isinstance(store, S3):
        for thumb in (True, False):
            assert await asyncio.to_thread(store._read, obj, thumb)
    # выход «в меню» сразу удаляет незавершённую форму (никаких черновиков) и ставит фото в photo_cleanup
    with monkeypatch.context() as patch:
        patch.setattr(store, "delete", AsyncMock(side_effect=OSError()))
        home_screen = await send(engine, photos, event, "меню")
        assert home_screen.step == "home"
    async with engine.begin() as conn:
        assert await conn.scalar(
            text("UPDATE photo_cleanup SET due_at=now() WHERE object_key=:key RETURNING true"),
            {"key": obj},
        )
    done = asyncio.Event()
    original = store.delete

    async def delete(key_arg: str) -> None:
        await original(key_arg)
        done.set()

    callback = AsyncMock(side_effect=delete)
    monkeypatch.setattr(store, "delete", callback)
    task = asyncio.create_task(cleanup_loop(store, engine))
    try:
        await asyncio.wait_for(done.wait(), timeout=3)
        async with asyncio.timeout(3):
            while True:
                async with engine.connect() as conn:
                    if not await conn.scalar(
                        text("SELECT true FROM photo_cleanup WHERE object_key=:key"), {"key": obj}
                    ):
                        break
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await collect(store, engine)
    callback.assert_awaited_once_with(obj)
    if isinstance(store, S3):
        for thumb in (True, False):
            with pytest.raises(ClientError) as missing:
                await asyncio.to_thread(store._read, obj, thumb)
            assert missing.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404
    else:
        assert not store.objects

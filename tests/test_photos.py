import json
import os
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from aiogram import Bot
from PIL import Image
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters import telegram, time
from app.core.settings import Platform, Settings
from app.domain.events import Event, Screen
from app.domain.photos import MAX_FILE, LimitedBuffer, Photo, prepare
from app.infrastructure.photos import S3
from app.review import decide
from app.services.dispatch import dispatch
from app.services.photos import Photos, collect
from tests.samples import THERMOS
from tests.test_adapters import tg_update
from tests.test_categories import key


def picture(color: str = "green", fmt: str = "JPEG") -> bytes:
    image = Image.new("RGB", (1800, 900), color)
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "sample metadata"
    buf = BytesIO()
    image.save(buf, format=fmt, exif=exif, icc_profile=b"test profile")
    return buf.getvalue()


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_normalized(fmt: str) -> None:
    original = picture(fmt=fmt)
    photo = prepare(original)
    # одноцветные png и webp могут быть меньше jpeg с тем же содержимым
    assert len(photo.thumb) < len(photo.full) <= 2 * 1024 * 1024
    if fmt == "JPEG":
        assert len(photo.full) < len(original)
    for data, edge in ((photo.full, 1600), (photo.thumb, 320)):
        with Image.open(BytesIO(data)) as decoded:
            assert decoded.format == "JPEG" and decoded.size == (edge // 2, edge)
            assert not decoded.getexif() and "icc_profile" not in decoded.info
            assert b"sample metadata" not in data


def test_reject_bad_images(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = LimitedBuffer()
    buf.write(b"x" * MAX_FILE)
    with pytest.raises(ValueError):
        buf.write(b"x")
    for blob in (b"", b"not an image", b"x" * (MAX_FILE + 1), picture()[:100]):
        with pytest.raises((ValueError, OSError)):
            prepare(blob)
    animated = BytesIO()
    Image.new("RGB", (16, 16), "red").save(
        animated, format="PNG", save_all=True, append_images=[Image.new("RGB", (16, 16), "blue")]
    )
    with pytest.raises(ValueError):
        prepare(animated.getvalue())
    monkeypatch.setattr("app.domain.photos.MAX_PIXELS", 100)
    with pytest.raises(ValueError):
        prepare(picture())


class MemoryStore:
    def __init__(self) -> None:
        self.objects: dict[str, Photo] = {}

    async def put(self, key: str, photo: Photo) -> None:
        self.objects[key] = photo

    async def get(self, key: str, thumb: bool, digest: str) -> bytes:
        photo = self.objects[key]
        data = photo.thumb if thumb else photo.full
        assert sha256(data).hexdigest() == digest
        return data

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)


async def send(
    engine: AsyncEngine, photos: Photos, event: Event, value: str = "", action: str = ""
) -> Screen:
    screen = await dispatch(
        engine, replace(event, key=uuid4().hex, text=value, action=action, files=()), photos
    )
    assert screen
    for b in screen.buttons:
        assert len(b.action.encode("ascii")) <= 64
    return screen


@pytest.mark.parametrize(("source", "target"), [("time", "telegram"), ("telegram", "time")])
async def test_photo_transfer(engine: AsyncEngine, source: Platform, target: Platform) -> None:
    files = {name: picture(name) for name in ("red", "green", "blue")}
    images = [prepare(data) for data in files.values()]
    user = uuid4().hex
    author = Event(source, user, "101", "first", THERMOS, files=tuple(files))
    reader = Event(target, user, "101", "reader")
    bot = MagicMock(spec=Bot)
    bot.get_file = AsyncMock(
        side_effect=lambda name: MagicMock(file_size=len(files[name]), file_path=name)
    )

    async def tg_download(path: str, destination: LimitedBuffer, **kwargs: object) -> None:
        destination.write(files[path])

    bot.download_file = AsyncMock(side_effect=tg_download)
    bot.send_photo = AsyncMock()
    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, content=files[request.url.path.split("/")[-1]])
        if request.url.path.endswith("/files"):
            assert images[0].full in request.content and b"101" in request.content
            return httpx.Response(201, json={"file_infos": [{"id": "time-copy"}]})
        sent.append(json.loads(request.content))
        return httpx.Response(201)

    store = S3(isolated_settings()) if os.getenv("PHOTO_TEST_ENV") else MemoryStore()
    async with httpx.AsyncClient(
        base_url="https://test.invalid/api/v4/", transport=httpx.MockTransport(respond)
    ) as api:

        async def fetch(name: str) -> bytes:
            return await (
                time.download(api, name) if source == "time" else telegram.download(bot, name)
            )

        photos = Photos(store, fetch, frozenset(photo.digest for photo in images))
        assert await dispatch(engine, author, photos)
        preview = await send(engine, photos, author, "1")
        assert preview.image == images[0].thumb and "фото 1 из 3" in preview.text
        publish = key(preview, "✅ опубликовать с фото")
        assert "недоступен" in (await send(engine, photos, reader, action=publish)).text
        posted = await send(engine, photos, author, action=publish)
        assert await send(engine, photos, author, action=publish) == posted
        await engine.dispose()
        recipient = Photos(store, AsyncMock(side_effect=AssertionError))
        public = await send(engine, recipient, reader, action=key(posted, "обновить"))
        view = key(public, "открыть фото · 3")
        first = await send(engine, recipient, reader, action=view)
        assert first.image == images[0].full
        if target == "time":
            await time.reply(api, reader, first)
            assert sent[0]["file_ids"] == ["time-copy"]
        else:
            await telegram.reply(bot, reader, tg_update(), first)
            assert bot.send_photo.call_args.args[1].data == images[0].full
        second = await send(engine, recipient, reader, action=key(first, "ещё фото"))
        assert second.image == images[1].full
        third = await send(engine, recipient, reader, action=key(second, "ещё фото"))
        assert third.image == images[2].full
        await send(engine, photos, author, action=key(posted, "исправить аудиторию"))
        revised = await send(engine, photos, author, "B526")
        stale = await send(engine, recipient, reader, action=view)
        assert stale.image is None and "B526" in stale.text
        await send(engine, photos, author, action=key(revised, "снять с публикации"))
        await send(engine, photos, author, "1")
        closed = await send(engine, recipient, reader, action=key(stale, "открыть фото · 3"))
        assert closed.image is None and "снято" in closed.text
        if isinstance(store, S3):
            async with engine.begin() as conn:
                await conn.execute(
                    text("DELETE FROM listing_photos WHERE listing_id=:id"),
                    {"id": int(view.split(":")[1])},
                )
            await collect(photos.store, engine)


def isolated_settings() -> Settings:
    from dotenv import dotenv_values

    env = dotenv_values(Path(os.environ["PHOTO_TEST_ENV"]))
    settings = Settings.model_validate({k.lower(): v for k, v in env.items()})
    assert settings.s3_bucket.endswith("-test") and settings.s3_endpoint.startswith(
        "http://127.0.0.1:"
    )
    return settings


async def test_consent_and_no_photo(engine: AsyncEngine) -> None:
    store = MemoryStore()
    photos = Photos(store, AsyncMock(return_value=picture()))
    author = Event("time", uuid4().hex, "private", "first", THERMOS, files=("first",))
    await dispatch(engine, author, photos)
    preview = await send(engine, photos, author, "1")
    assert preview.image is None and len(store.objects) == 1
    obj = next(iter(store.objects))
    assert not await decide(engine, obj, True)
    forged = preview.buttons[0].action.replace("publish", "withphotos")
    assert "недоступен" in (await send(engine, photos, author, action=forged)).text
    wait = await send(engine, photos, author, action=key(preview, "разрешить проверку фото"))
    assert wait.image is None and await decide(engine, obj, True)
    ready = await send(engine, photos, author, action=key(wait, "проверить статус"))
    assert ready.image == prepare(picture()).thumb
    result = await send(engine, photos, author, action=key(ready, "опубликовать без фото"))
    assert "открыть фото" not in result.numbered() and not store.objects
    assert (await send(engine, photos, author, action=forged)).image is None


async def test_photo_failure_and_private_category(engine: AsyncEngine) -> None:
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=[picture(), b"bad", picture()]))
    author = Event("time", uuid4().hex, "private", "first", THERMOS, files=("a", "b"))
    await dispatch(engine, author, photos)
    fail = await send(engine, photos, author, "1")
    assert "не удалось обработать" in fail.text and "B528" in fail.text and not store.objects
    await send(engine, photos, author, action=key(fail, "заменить фото"))
    preview = await dispatch(engine, replace(author, key="new", text="", files=("c",)), photos)
    assert preview and len(store.objects) == 1
    attrs = await send(engine, photos, author, action=key(preview, "добавить детали"))
    categories = await send(engine, photos, author, action=key(attrs, "категория"))
    docs = await send(engine, photos, author, action=key(categories, "🪪 карты и документы"))
    assert not store.objects and docs.image is None
    assert (
        "недоступен"
        in (await send(engine, photos, author, action=key(preview, "разрешить проверку фото"))).text
    )


async def test_reject_image_and_delete(engine: AsyncEngine) -> None:
    store = MemoryStore()
    photos = Photos(store, AsyncMock(return_value=picture()))
    author = Event("telegram", uuid4().hex, "private", "first", THERMOS, files=("first",))
    await dispatch(engine, author, photos)
    preview = await send(engine, photos, author, "1")
    waiter = await send(engine, photos, author, action=key(preview, "разрешить проверку фото"))
    obj = next(iter(store.objects))
    assert await decide(engine, obj, False)
    assert not await decide(engine, obj, True)
    rejected = await send(engine, photos, author, action=key(waiter, "проверить статус"))
    assert rejected.image is None and "не прошёл" in rejected.text
    await send(engine, photos, author, "удалить черновик")
    await send(engine, photos, author, "1")
    assert not store.objects


async def test_adapter_limits() -> None:
    bot = MagicMock(spec=Bot)
    bot.get_file = AsyncMock(return_value=MagicMock(file_size=MAX_FILE + 1, file_path="test"))
    with pytest.raises(ValueError):
        await telegram.download(bot, "image")
    bot.download_file.assert_not_called()
    async with httpx.AsyncClient(
        base_url="https://test.invalid/api/v4/",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={"content-length": str(MAX_FILE + 1)})
        ),
    ) as api:
        with pytest.raises(ValueError):
            await time.download(api, "image")
        with pytest.raises(ValueError):
            await time.download(api, "../invalid")


async def test_private_before_download(engine: AsyncEngine) -> None:
    fetch = AsyncMock(side_effect=AssertionError)
    photos = Photos(MemoryStore(), fetch)
    author = Event("time", uuid4().hex, "private", "first", "телефон, B528", files=("first",))
    await dispatch(engine, author, photos)
    preview = await send(engine, photos, author, "1")
    assert not preview.image and "с фото" not in preview.numbered()
    fetch.assert_not_awaited()


async def test_cable_from_uncaptioned_photo(engine: AsyncEngine) -> None:
    data = picture()
    photos = Photos(MemoryStore(), AsyncMock(return_value=data), frozenset({prepare(data).digest}))
    author = Event("telegram", uuid4().hex, "private", "first", files=("first",))
    await dispatch(engine, author, photos)
    await send(engine, photos, author, "1")
    await send(engine, photos, author, "техника")
    await send(engine, photos, author, "зарядка или кабель")
    await send(engine, photos, author, "кабель")
    await send(engine, photos, author, "дукат")
    preview = await send(engine, photos, author, "пока у меня")
    assert preview.image and "с фото" in preview.numbered()

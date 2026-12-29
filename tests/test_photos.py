"""проверки очистки EXIF, лимитов файлов и кросс-платформенной передачи фото через закрытый S3."""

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
from app.services.dispatch import dispatch
from app.services.photos import Photos, collect
from tests.helpers import DIRECTIONS, key, listing_id
from tests.samples import THERMOS
from tests.test_adapters import tg_update


def picture(color: str = "green", fmt: str = "JPEG") -> bytes:
    image = Image.new("RGB", (1800, 900), color)
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "sample metadata"
    buf = BytesIO()
    if fmt in ("JPEG", "PNG", "WEBP", "HEIF", "TIFF"):
        image.save(buf, format=fmt, exif=exif, icc_profile=b"test profile")
    elif fmt == "AVIF":
        image.save(buf, format=fmt, exif=exif)
    else:
        image.save(buf, format=fmt)
    return buf.getvalue()


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "HEIF", "AVIF", "BMP", "TIFF", "GIF"])
def test_normalized(fmt: str) -> None:
    original = picture(fmt=fmt)
    photo = prepare(original)
    assert len(photo.thumb) < len(photo.full) <= 2 * 1024 * 1024
    if fmt == "JPEG":
        assert len(photo.full) < len(original)
    for data, edge in ((photo.full, 1600), (photo.thumb, 320)):
        with Image.open(BytesIO(data)) as decoded:
            assert decoded.format == "JPEG"
            if fmt in ("JPEG", "PNG", "WEBP"):
                assert decoded.size == (edge // 2, edge)
            else:
                assert sorted(decoded.size) == [edge // 2, edge]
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


def isolated_settings() -> Settings:
    from dotenv import dotenv_values

    env = dotenv_values(Path(os.environ["PHOTO_TEST_ENV"]))
    settings = Settings.model_validate({k.lower(): v for k, v in env.items()})
    assert settings.s3_bucket.endswith("-test") and settings.s3_endpoint.startswith(
        "http://127.0.0.1:"
    )
    return settings


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_photo_transfer_4_step(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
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
    sent: list[dict[str, object]] = []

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

        photos = Photos(store, fetch)
        s_date = await dispatch(engine, author, photos)
        assert s_date and s_date.step.startswith("fdate:")
        # переход на шаг 4 сразу загружает и чистит EXIF всех 3 фото в закрытый S3
        s_where = await send(engine, photos, author, action=key(s_date, "сегодня"))
        assert s_where.step.startswith("fwhere:")
        pub_action = key(s_where, "у меня")
        assert "устарел" in (await send(engine, photos, reader, action=pub_action)).text
        posted = await send(engine, photos, author, action=pub_action)
        assert await send(engine, photos, author, action=pub_action) == posted
        lid = listing_id(posted)
        await engine.dispose()

        # во втором мессенджере открываем карточку: фото 1 показывается сразу, остальные по «ещё фото» (без fetch!)
        recipient = Photos(store, AsyncMock(side_effect=AssertionError))
        public = await send(engine, recipient, reader, f"№{lid}")
        assert public.image == images[0].full
        if target == "time":
            await time.reply(api, reader, public)
            assert sent[0]["file_ids"] == ["time-copy"]
        else:
            await telegram.reply(bot, reader, tg_update(), public)
            assert bot.send_photo.call_args.args[1].data == images[0].full
        view2 = key(public, "ещё фото · 3")
        second = await send(engine, recipient, reader, action=view2)
        assert second.image == images[1].full
        third = await send(engine, recipient, reader, action=key(second, "ещё фото"))
        assert third.image == images[2].full

        # после снятия с публикации старая кнопка фото больше не отдаёт картинку
        rem = await send(engine, photos, author, action=key(posted, "снять"))
        await send(engine, photos, author, action=key(rem, "да, снять"))
        closed = await send(engine, recipient, reader, action=view2)
        assert closed.image is None and "снято" in closed.text

        if isinstance(store, S3):
            async with engine.begin() as conn:
                await conn.execute(
                    text("DELETE FROM listing_photos WHERE listing_id=:id"), {"id": lid}
                )
            await collect(photos.store, engine)


async def test_photo_failure_requests_new_photo_for_found(engine: AsyncEngine) -> None:
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=[picture(), b"bad", picture("blue")]))
    author = Event("time", uuid4().hex, "private", "first", THERMOS, files=("a", "b"))
    s_date = await dispatch(engine, author, photos)
    assert s_date
    fail = await send(engine, photos, author, action=key(s_date, "сегодня"))
    assert "не удалось обработать фото" in fail.text and not store.objects
    assert fail.step.startswith("fdesc:") and "чёрный термос" in fail.text
    # после отправки корректного фото сразу переходим на шаг 4 и публикуем с фото
    s_where = await dispatch(
        engine, replace(author, key=uuid4().hex, text="", files=("good",)), photos
    )
    assert s_where and s_where.step.startswith("fwhere:")
    posted = await send(engine, photos, author, action=key(s_where, "у меня"))
    assert "готово" in posted.text and posted.image is not None


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_heic_converted_to_jpeg_cross_platform(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """фото .heic с iphone автоматически конвертируется в чистый jpeg и открывается в другом боте."""
    heic_bytes = picture("teal", fmt="HEIF")
    expected = prepare(heic_bytes).full
    store = MemoryStore()
    photos = Photos(store, AsyncMock(return_value=heic_bytes))
    author = Event(source, uuid4().hex, "101", "first", THERMOS, files=("iphone.heic",))
    reader = Event(target, uuid4().hex, "202", "reader")

    s_date = await dispatch(engine, author, photos)
    assert s_date
    s_where = await send(engine, photos, author, action=key(s_date, "сегодня"))
    posted = await send(engine, photos, author, action=key(s_where, "у меня"))
    lid = listing_id(posted)

    public = await send(
        engine, Photos(store, AsyncMock(side_effect=AssertionError)), reader, f"№{lid}"
    )
    assert public.image == expected
    with Image.open(BytesIO(public.image)) as decoded:
        assert decoded.format == "JPEG" and not decoded.getexif()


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

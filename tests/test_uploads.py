"""проверки загрузки фото и альбомов на шаге описания и с главного экрана."""

from dataclasses import replace
from uuid import uuid4

import pytest
from aiogram.types import Update
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters import telegram, time
from app.core.settings import Platform
from app.domain.events import Event
from app.services.dispatch import dispatch
from tests.helpers import Session, key
from tests.samples import THERMOS
from tests.test_adapters import tg_update


def test_image_document_and_album() -> None:
    import json

    raw = tg_update().model_dump(by_alias=True)
    msg = raw["message"]
    msg["media_group_id"] = "album"
    del msg["photo"]
    msg["document"] = {"file_id": "attachment", "file_unique_id": "test", "mime_type": "image/jpeg"}
    event = telegram.parse(Update.model_validate(raw), 88)
    assert event and event.album == "album" and event.files == ("attachment",)
    # iphone .heic документом (как image/heic, так и application/octet-stream с расширением .HEIC)
    msg["document"] = {
        "file_id": "heic1",
        "file_unique_id": "t2",
        "mime_type": "image/heic",
        "file_name": "IMG_1234.HEIC",
    }
    heic_ev = telegram.parse(Update.model_validate(raw), 88)
    assert heic_ev and not heic_ev.unsupported and heic_ev.files == ("heic1",)
    msg["document"] = {
        "file_id": "heic2",
        "file_unique_id": "t3",
        "mime_type": "application/octet-stream",
        "file_name": "IMG_5678.HEIC",
    }
    heic_oct = telegram.parse(Update.model_validate(raw), 88)
    assert heic_oct and not heic_oct.unsupported and heic_oct.files == ("heic2",)
    # pdf и не-изображения по-прежнему отклоняются
    msg["document"] = {
        "file_id": "doc1",
        "file_unique_id": "t4",
        "mime_type": "application/pdf",
        "file_name": "scan.pdf",
    }
    event = telegram.parse(Update.model_validate(raw), 88)
    assert event and event.unsupported and not event.files

    # time: .heic как image/heic и как application/octet-stream по имени файла
    for mime, name, expect_bad in (
        ("image/heic", "IMG_1.HEIC", False),
        ("application/octet-stream", "IMG_2.heif", False),
        ("application/pdf", "file.pdf", True),
    ):
        post = {
            "id": "p1",
            "user_id": "101",
            "channel_id": "ch1",
            "message": "термос",
            "file_ids": ["f1"],
            "metadata": {"files": [{"id": "f1", "mime_type": mime, "name": name}]},
        }
        payload = json.dumps(
            {"event": "posted", "data": {"channel_type": "D", "post": json.dumps(post)}}
        )
        t_ev = time.parse(payload, "88")
        assert t_ev and t_ev.unsupported is expect_bad


async def uploads(engine: AsyncEngine, actor: str) -> list[list[str]]:
    async with engine.connect() as conn:
        return list(
            (
                await conn.scalars(
                    text("""SELECT d.uploads FROM drafts d
            JOIN user_accounts a ON d.author_id=a.id WHERE a.external_id=:actor"""),
                    {"actor": actor},
                )
            ).all()
        )


@pytest.mark.parametrize("platform", ["time", "telegram"])
async def test_album_from_home_and_publish(engine: AsyncEngine, platform: Platform) -> None:
    actor = uuid4().hex
    user = Session(engine, platform, actor, chat="private")
    ids = ("img-a", "img-b", "img-c")
    event = Event(
        platform,
        actor,
        "private",
        "a",
        THERMOS,
        files=ids if platform == "time" else ids[:1],
        album=None if platform == "time" else "album",
    )
    first = await dispatch(engine, event)
    assert first and first.step.startswith("fdate:")
    if platform == "telegram":
        for name in ids[1:]:
            assert await dispatch(engine, replace(event, key=name, text="", files=(name,))) is None
    assert await dispatch(engine, event) is None
    assert await uploads(engine, actor) == [list(ids)]
    where = await user.send(action=key(first, "сегодня"))
    assert where.step.startswith("fwhere:") and "B528" in where.text
    published = await user.send(action=key(where, "у меня"))
    assert "готово" in published.text
    assert await uploads(engine, actor) == [[]]


async def test_photo_attached_at_step_3_describe(engine: AsyncEngine) -> None:
    actor = uuid4().hex
    user = Session(engine, "telegram", actor, chat="private")
    s1 = await user.send("нашёл")
    s2 = await user.send(action=key(s1, "💧 термосы"))
    s3 = await user.send(action=key(s2, "сегодня"))
    assert s3.step.startswith("fdesc:")

    # фото без подписи прикрепляется к этому черновику и добавляет кнопку «дальше»
    no_cap = await dispatch(engine, Event("telegram", actor, "private", "p1", files=("a",)))
    assert no_cap and no_cap.step == s3.step and "фото прикреплено · 1" in no_cap.text
    assert await uploads(engine, actor) == [["a"]]

    # следом текст описания переводит на шаг 4 с сохранённым фото
    s4 = await user.send(THERMOS)
    assert s4.step.startswith("fwhere:") and "фото · 1" in s4.text and "B528" in s4.text
    done = await user.send(action=key(s4, "у меня"))
    assert "готово" in done.text


async def test_unlabelled_photo_from_home(engine: AsyncEngine) -> None:
    user = Session(engine, "time", uuid4().hex, chat="private")
    event = Event(user.platform, user.actor, "private", "pic", files=("a",))
    cat_step = await dispatch(engine, event)
    assert cat_step and cat_step.step.startswith("fcat:") and "фото прикреплено" in cat_step.text
    d_step = await user.send(action=key(cat_step, "📦 другое"))
    desc_step = await user.send(action=key(d_step, "сегодня"))
    assert desc_step.step.startswith("fdesc:") and "дальше" in desc_step.numbered()
    assert await uploads(engine, user.actor) == [["a"]]
    s4 = await user.send(action=key(desc_step, "дальше"))
    assert s4.step.startswith("fwhere:")
    pub = await user.send(action=key(s4, "у меня"))
    assert "готово" in pub.text


async def test_ordinary_album_on_step_3_stages_all_photos(engine: AsyncEngine) -> None:
    """альбом из двух обычных фото, отправленный на шаге 3, сохраняет оба фото в s3 и карточке."""
    from unittest.mock import AsyncMock

    from app.domain.photos import prepare
    from app.services.photos import Photos
    from tests.helpers import listing_id
    from tests.test_channel_posts import PhotoSession
    from tests.test_photos import MemoryStore, picture

    imgs = {"thermos": picture("blue"), "charger": picture("green")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))
    author = PhotoSession(engine, "telegram", str(uuid4().int % 10**14 + 1000), photos)
    reader = PhotoSession(engine, "time", uuid4().hex, photos)

    s1 = await author.send("нашёл")
    s2 = await author.send(action=key(s1, "💧 термосы"))
    await author.send(action=key(s2, "сегодня"))

    group = uuid4().hex
    first = await dispatch(
        engine,
        Event(
            "telegram",
            author.actor,
            author.chat,
            uuid4().hex,
            "термос, F301",
            files=("thermos",),
            album=group,
            interactive=True,
        ),
        photos,
    )
    assert first is not None and first.step.startswith("fwhere:")
    second = await dispatch(
        engine,
        Event(
            "telegram",
            author.actor,
            author.chat,
            uuid4().hex,
            "",
            files=("charger",),
            album=group,
            interactive=True,
        ),
        photos,
    )
    assert second is None
    post = await author.send(action=key(first, "у меня"))
    lid = listing_id(post)

    card = await reader.send(f"№{lid}")
    assert card.image == prepare(imgs["thermos"]).full
    more = await reader.send(action=key(card, "ещё фото · 2"))
    assert more.image == prepare(imgs["charger"]).full


@pytest.mark.parametrize("start_at", ["menu", "📦 другое", "🪪 документы"])
@pytest.mark.parametrize("caption_on", [1, 2])
async def test_doc_album_on_step_3_never_leaks_second_frame(
    engine: AsyncEngine, start_at: str, caption_on: int
) -> None:
    """альбом документа с подписью на 1-м или 2-м кадре не публикует второй снимок ни с какого шага."""
    from unittest.mock import AsyncMock

    from app.services.photos import Photos
    from tests.helpers import listing_id
    from tests.test_channel_posts import PhotoSession
    from tests.test_photos import MemoryStore, picture

    imgs = {"pass": picture("red"), "back": picture("red")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))
    author = PhotoSession(engine, "telegram", str(uuid4().int % 10**14 + 1000), photos)
    reader = PhotoSession(engine, "time", uuid4().hex, photos)

    if start_at != "menu":
        s1 = await author.send("нашёл")
        s2 = await author.send(action=key(s1, start_at))
        await author.send(action=key(s2, "сегодня"))

    group = uuid4().hex
    doc = "пропуск цу макет 987654, B528"
    screen = None
    for ref, cap in (
        ("pass", doc if caption_on == 1 else ""),
        ("back", doc if caption_on == 2 else ""),
    ):
        res = await dispatch(
            engine,
            Event(
                "telegram",
                author.actor,
                author.chat,
                uuid4().hex,
                cap,
                files=(ref,),
                album=group,
                interactive=True,
            ),
            photos,
        )
        if res is not None:
            screen = res
    assert screen is not None
    for label in ("📦 другое", "сегодня", "дальше"):
        if any(b.caption == label for b in screen.buttons):
            screen = await author.send(action=key(screen, label))
    post = await author.send(action=key(screen, "у меня"))
    card = await reader.send(f"№{listing_id(post)}")
    assert card.image is None
    assert "пропуск" in card.text and "987654" not in card.text and "B528" not in card.text
    assert not store.objects

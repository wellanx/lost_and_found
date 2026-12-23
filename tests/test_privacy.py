import json
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError  # type: ignore[import-untyped]
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform
from app.dialogs.catalog import card
from app.domain.categories import describe
from app.domain.events import Event, Screen
from app.domain.items import Item
from app.domain.photos import allowed, prepare
from app.domain.storage import public_title
from app.infrastructure.photos import S3
from app.review import decide, flag_document
from app.services.dispatch import dispatch
from app.services.photos import Photos
from tests.samples import THERMOS, samples
from tests.test_categories import key
from tests.test_photos import MemoryStore, isolated_settings, picture, send
from tests.test_uploads import uploads

DIRECTIONS = [("time", "telegram"), ("telegram", "time")]


def safe(screen: Screen, *extra: str) -> None:
    assert screen.image is None and screen.photo_ref is None
    for value in ("макет", "987654", "B528", "подоконник", "@ник", *extra):
        assert value not in screen.numbered()
        assert all(value not in b.caption for b in screen.buttons)
    assert not any(
        b.action.startswith(("view:", "withphotos:", "review:", "replace:")) for b in screen.buttons
    )


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("термос и ПАСПОРТ макет", "паспорт"),
        ("студенческий билет макет", "пропуск цу"),
        ("карта москвича макет", "карта москвича"),
        ("банковская карта макет", "банковская карта"),
        ("ID макет", "карты и документы"),
        ("ключи макет", "ключи"),
        ("кошелек макет", "кошелёк"),
        ("кольцо макет", "украшение"),
        ("банкнота 100 рублей", "деньги"),
    ],
)
def test_private_description(title: str, expected: str) -> None:
    result = describe(title + " 987654, B528")
    assert result and result.title == expected and result.room == ""
    assert result.features.get("campus") == "dukat" and "макет" not in str(result)


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_card_caption_and_handoff(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    fetch = AsyncMock(side_effect=AssertionError)
    photos = Photos(MemoryStore(), fetch)
    e = Event(
        source,
        uuid4().hex,
        "private",
        "first",
        "банковская карта макет 987654 @ник, B528",
        files=("mock",),
    )
    reader = Event(target, e.actor, "private", "other")
    draft = await dispatch(engine, e, photos)
    assert draft and "банковская карта" in draft.text and "дукат" in draft.text
    safe(draft)
    repeated = await dispatch(engine, replace(e, key="second", text=""), photos)
    assert repeated == draft
    assert await uploads(engine, e.actor) == [[]]
    await send(engine, photos, e, "передал сотруднику")
    await send(engine, photos, e, "ресепшен")
    bad = await send(engine, photos, e, "макет 987654")
    assert "проверь" in bad.text
    safe(bad)
    check = await send(engine, photos, e, "вход №2")
    assert "реестра" not in check.numbered()
    preview = await send(engine, photos, e, "к предпросмотру")
    safe(preview)
    back = await send(engine, photos, e, "назад")
    safe(back)
    assert "вход №2" in back.text
    await send(engine, photos, e, "передал сотруднику")
    await send(engine, photos, e, "ресепшен")
    await send(engine, photos, e, "вход №2")
    preview = await send(engine, photos, e, "к предпросмотру")
    action = preview.buttons[0].action
    assert (
        "недоступен"
        in (await send(engine, photos, e, action=action.replace("publish", "withphotos"))).text
    )
    posted = await send(engine, photos, e, action=action)
    assert "готово" in posted.text and "опубликовано" in posted.text
    assert await send(engine, photos, e, action=action) == posted
    public = await send(engine, photos, reader, action=key(posted, "обновить"))
    where = await send(engine, photos, reader, action=key(public, "где забрать"))
    for screen in (posted, public, where):
        safe(screen)
        assert "вход №2" in screen.text and "банковская карта" in screen.text
    assert "своим банком" in public.text
    safe(await send(engine, photos, reader, "все потеряшки"))
    ref = key(posted, "обновить").split(":")[1]
    safe(await send(engine, photos, reader, action=f"view:{ref}:1:1"))
    safe(await send(engine, photos, e, action=f"room:{ref}:1"))
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("""
            SELECT l.place,l.title,h.snapshot,d.features,d.uploads FROM listings l
            JOIN drafts d ON d.id=l.draft_id JOIN listing_history h ON h.listing_id=l.id
            WHERE l.id=:id
        """),
                {"id": int(ref)},
            )
        ).one()
        assert row.place == "" and row.uploads == []
        for value in ("B528", "макет", "987654", "@ник"):
            assert value not in json.dumps(list(row), ensure_ascii=False)
    fetch.assert_not_awaited()


@pytest.mark.parametrize("change", ["text", "category", "late", "replace", "review", "field"])
async def test_protect_existing_album(engine: AsyncEngine, change: str) -> None:
    store = MemoryStore()
    data = picture()
    photos = Photos(
        store,
        AsyncMock(return_value=data),
        frozenset() if change == "review" else frozenset({prepare(data).digest}),
    )
    e = Event(
        "telegram",
        uuid4().hex,
        "private",
        "first",
        THERMOS,
        files=("first", "second"),
        album="group",
    )
    await dispatch(engine, e, photos)
    preview = await send(engine, photos, e, "1")
    assert len(store.objects) == 2
    old = preview.buttons[0].action
    if change == "text":
        await send(engine, photos, e, "назад")
        await send(engine, photos, e, "назад")
        protected = await send(engine, photos, e, "паспорт макет 987654, B528")
    elif change == "category":
        await send(engine, photos, e, "детали")
        await send(engine, photos, e, "категория")
        await send(engine, photos, e, "документы")
        protected = await send(engine, photos, e, "паспорт")
    elif change == "field":
        await send(engine, photos, e, "детали")
        await send(engine, photos, e, "бренд")
        protected = await send(engine, photos, e, "паспорт макет")
    elif change == "review":
        obj = next(iter(store.objects))
        assert not await flag_document(engine, store, obj)
        await send(engine, photos, e, "разрешить проверку фото")
        assert await flag_document(engine, store, obj)
        assert not await decide(engine, obj, True)
        await send(engine, photos, e, "нашёл вещь")
        protected = await send(engine, photos, e, "продолжить")
    else:
        if change == "replace":
            await send(engine, photos, e, "заменить")
        response = await dispatch(
            engine,
            replace(
                e,
                key="new",
                album="group" if change == "late" else None,
                text="паспорт макет 987654, B528",
                files=("third",),
            ),
            photos,
        )
        assert response
        protected = response
    assert not store.objects
    safe(protected, "термос")
    assert await uploads(engine, e.actor) == [[]]
    assert "недоступен" in (await send(engine, photos, e, action=old)).text
    assert await dispatch(engine, replace(e, key="late", text="", files=("late",)), photos) is None
    assert await uploads(engine, e.actor) == [[]]
    await send(engine, photos, e, "нашёл вещь")
    resumed = await send(engine, photos, e, "продолжить")
    safe(resumed, "термос")
    published = await send(engine, photos, e, "пока у меня")
    safe(published, "термос")
    posted = await send(engine, photos, e, "1")
    assert "готово" in posted.text
    safe(posted, "термос")


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
@pytest.mark.parametrize(
    "title",
    [
        "кошелёк макет 987654",
        "ключи макет",
        "деньги 987654",
        "кольцо",
        "планшет",
        "телефон",
        "ноутбук",
    ],
)
async def test_no_exact_location(
    engine: AsyncEngine, source: Platform, target: Platform, title: str
) -> None:
    e = Event(source, uuid4().hex, "private", "first", f"нашёл {title}, B528")
    reader = Event(target, e.actor, "private", "reader")
    photos = Photos(MemoryStore(), AsyncMock(side_effect=AssertionError))
    storage = await dispatch(engine, e, photos)
    assert storage and "уже ушёл" in storage.numbered()
    await send(engine, photos, e, "уже ушёл")
    preview = await send(engine, photos, e, "20.12.2025 15:37")
    posted = await send(engine, photos, e, "1")
    public = await send(engine, photos, reader, action=key(posted, "обновить"))
    how = await send(engine, photos, reader, action=key(public, "как вернуть"))
    for screen in (preview, posted, public, how):
        safe(screen, "15:37")
        assert "около 15" in screen.text
    assert "дукат" in public.text and "/mayak" in how.text


def test_old_misclassified_record() -> None:
    item = Item(
        1,
        2,
        "паспорт макет 987654",
        "B528",
        "desk",
        1,
        status="active",
        features={"category": "other", "brand": "макет", "campus": "dukat"},
        storage_info={"point": "security", "detail": "подоконник", "inventory": "987654"},
        photo_count=1,
    )
    assert not allowed(item) and public_title(item) == "паспорт"
    safe(card(item, 3))


@pytest.mark.parametrize("source", ["time", "telegram"])
async def test_pass_sample_cleanup(engine: AsyncEngine, source: Platform, tmp_path: Path) -> None:
    samples(tmp_path)
    sample = (tmp_path / "pass.jpg").read_bytes()
    store = S3(isolated_settings()) if os.getenv("PHOTO_TEST_ENV") else MemoryStore()
    photos = Photos(store, AsyncMock(return_value=sample))
    e = Event(source, uuid4().hex, "private", "first", "книга макет, B528", files=("mock",))
    await dispatch(engine, e, photos)
    preview = await send(engine, photos, e, "1")
    assert preview.image is None
    draft_id = int(preview.step.split(":")[1])
    async with engine.connect() as conn:
        obj = (
            await conn.execute(
                text("SELECT object_key,digest,thumb_digest FROM listing_photos WHERE draft_id=:d"),
                {"d": draft_id},
            )
        ).one()
    assert await store.get(obj.object_key, False, obj.digest)
    assert await store.get(obj.object_key, True, obj.thumb_digest)
    await send(engine, photos, e, "разрешить проверку фото")
    assert await flag_document(engine, store, obj.object_key)
    async with engine.connect() as conn:
        assert not await conn.scalar(
            text("SELECT true FROM photo_cleanup WHERE object_key=:key"), {"key": obj.object_key}
        )
        assert not await conn.scalar(
            text("SELECT true FROM listing_photos WHERE draft_id=:d"), {"d": draft_id}
        )
    if isinstance(store, S3):
        for thumb in (True, False):
            with pytest.raises(ClientError) as err:
                await store.get(obj.object_key, thumb, obj.thumb_digest if thumb else obj.digest)
            assert err.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404
    else:
        assert not store.objects
    await send(engine, photos, e, "нашёл вещь")
    resumed = await send(engine, photos, e, "продолжить")
    safe(resumed, "книга")
    assert "документы" in resumed.text


async def test_no_return_after_reclassification(engine: AsyncEngine) -> None:
    store = MemoryStore()
    photos = Photos(store, AsyncMock(return_value=picture()))
    event = Event(
        "telegram",
        uuid4().hex,
        "private",
        "first",
        "термос макет, B528",
        files=("one",),
        album="album",
    )
    await dispatch(engine, event, photos)
    await send(engine, photos, event, "детали")
    await send(engine, photos, event, "категория")
    await send(engine, photos, event, "документы")
    await send(engine, photos, event, "назад")
    await send(engine, photos, event, "другое")
    ordinary = await send(engine, photos, event, "книга")
    assert "книга" in ordinary.text
    safe(ordinary, "термос")
    assert (
        await dispatch(engine, replace(event, key="late", text="", files=("two",)), photos) is None
    )
    assert await uploads(engine, event.actor) == [[]]
    safe(await send(engine, photos, event, "пока у меня"))

from dataclasses import replace
from uuid import uuid4

import pytest
from aiogram.types import Update
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters import telegram
from app.core.settings import Platform
from app.domain.events import Event
from app.services.dispatch import dispatch
from tests.samples import THERMOS
from tests.test_adapters import tg_update
from tests.test_catalog import Session


def test_image_document_and_album() -> None:
    raw = tg_update().model_dump(by_alias=True)
    msg = raw["message"]
    msg["media_group_id"] = "album"
    del msg["photo"]
    msg["document"] = {"file_id": "attachment", "file_unique_id": "test", "mime_type": "image/jpeg"}
    event = telegram.parse(Update.model_validate(raw), 88)
    assert event and event.album == "album" and event.files == ("attachment",)
    msg["document"]["mime_type"] = "application/pdf"
    event = telegram.parse(Update.model_validate(raw), 88)
    assert event and event.unsupported and not event.files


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
async def test_album(engine: AsyncEngine, platform: Platform) -> None:
    actor = uuid4().hex
    user = Session(engine, platform, actor)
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
    assert first and "B528" in first.text and "термос" in first.text
    if platform == "telegram":
        for name in ids[1:]:
            assert await dispatch(engine, replace(event, key=name, text="", files=(name,))) is None
    assert await dispatch(engine, event) is None
    assert await uploads(engine, actor) == [list(ids)]
    preview = await user.send("1")
    assert preview.buttons[0].label == "опубликовать без фото"
    published = await user.send("1")
    assert "готово" in published.text
    assert await uploads(engine, actor) == [[]]
    if platform == "telegram":
        assert await dispatch(engine, replace(event, key="late")) is None
        assert await uploads(engine, actor) == [[]]


async def test_album_late_caption(engine: AsyncEngine) -> None:
    actor = uuid4().hex
    e = Event("telegram", actor, "private", "first", files=("a",), album="album")
    intent = await dispatch(engine, e)
    assert intent and "ищешь" in intent.text
    result = await dispatch(engine, replace(e, key="second", text=THERMOS, files=("b",)))
    assert result and "термос" in result.text
    assert await uploads(engine, actor) == [["a", "b"]]
    other = replace(e, actor=uuid4().hex)
    assert await dispatch(engine, other) is not None
    assert await uploads(engine, other.actor) == [["a"]]


async def test_unlabelled_photo(engine: AsyncEngine) -> None:
    user = Session(engine, "time", uuid4().hex)
    event = Event(user.platform, user.actor, "private", "pic", files=("a",))
    prompt = await dispatch(engine, event)
    assert prompt and "ищешь" in prompt.text
    assert "напиши" in (await user.send("1")).text
    await user.send("меню")
    await user.send("нашёл вещь")
    assert (await user.send("1")).step.startswith("caption:")
    assert "B528" in (await user.send(THERMOS)).text
    assert await uploads(engine, user.actor) == [["a"]]


async def test_private_album(engine: AsyncEngine) -> None:
    e = Event(
        "telegram",
        uuid4().hex,
        "private",
        "first",
        "пропуск тест",
        files=("private",),
        album="album",
    )
    answer = await dispatch(engine, e)
    assert answer and "пропуск цу" in answer.text and "тест" not in answer.text
    assert await dispatch(engine, replace(e, key="next", text="")) is None
    assert await uploads(engine, e.actor) == [[]]


@pytest.mark.parametrize("platform", ["time", "telegram"])
async def test_split(engine: AsyncEngine, platform: Platform) -> None:
    user = Session(engine, platform, uuid4().hex)
    e = Event(
        platform,
        user.actor,
        "private",
        "a",
        THERMOS,
        files=("first",) if platform == "telegram" else ("first", "second"),
        album="group" if platform == "telegram" else None,
    )
    screen = await dispatch(engine, e)
    assert screen
    if e.album:
        assert await dispatch(engine, replace(e, key="b", files=("second",), text="")) is None
    split = next(b.action for b in screen.buttons if b.label == "разделить")
    stranger = Session(engine, platform, uuid4().hex)
    assert "недоступен" in (await stranger.send(action=split)).text
    assert "после разделения" in (await user.send(action=split)).text
    assert "недоступен" in (await user.send(action=split)).text
    assert sorted(await uploads(engine, user.actor)) == [["first"], ["second"]]

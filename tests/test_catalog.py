import asyncio
import re
from dataclasses import dataclass
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform
from app.dialogs.menu import HOME_SCREEN
from app.domain.events import Event, Screen
from app.services.dispatch import dispatch
from tests.samples import THERMOS


@dataclass
class Session:
    db: AsyncEngine
    platform: Platform
    actor: str

    async def send(self, value: str = "", *, action: str = "") -> Screen:
        event = Event(self.platform, self.actor, "private", uuid4().hex, value, action)
        screen = await dispatch(self.db, event)
        assert screen
        for button in screen.buttons:
            assert len(button.action.encode("ascii")) <= 64
        return screen


@pytest.mark.parametrize(("source", "target"), [("time", "telegram"), ("telegram", "time")])
async def test_catalog(engine: AsyncEngine, source: Platform, target: Platform) -> None:
    same_id = uuid4().hex
    author = Session(engine, source, same_id)
    reader = Session(engine, target, same_id)
    stranger = Session(engine, source, uuid4().hex)
    assert await author.send("/start") == HOME_SCREEN
    assert (await author.send("1")).step == "describe"
    draft = await author.send(THERMOS)
    assert "B528" in draft.text
    preview = await author.send("1")
    assert "у нашедшего" in preview.text
    publish = preview.buttons[0].action
    assert publish.startswith("publish:")
    assert "недоступен" in (await reader.send(action=publish)).text
    first, second = await asyncio.gather(author.send(action=publish), author.send(action=publish))
    assert first == second
    match = re.search(r"№(\d+)", first.text)
    assert match
    number = int(match[1])
    old = first.buttons[0].action
    assert old == f"open:{number}"
    listings = await reader.send("все потеряшки")
    assert old in [b.action for b in listings.buttons]
    assert old not in [b.action for b in (await reader.send("мои объявления")).buttons]
    public = await reader.send(f"№{number}")
    assert "B528" in public.text and "чёрный термос" in public.text
    assert same_id not in public.text
    assert not any(b.action.startswith("edit:") for b in public.buttons)
    for other in (reader, stranger):
        for cmd in ("edit", "archive", "move"):
            assert "только автор" in (await other.send(action=f"{cmd}:{number}:1")).text
    await author.send(action=first.buttons[1].action)
    edited = await author.send("B526")
    assert "B526" in edited.text
    assert "B526" in (await reader.send(action=old)).text
    outdated = await author.send(action=f"archive:{number}:1")
    assert "изменилась" in outdated.text
    await author.send(action=edited.buttons[2].action)
    await author.send("3")
    await author.send("ресепшен")
    await author.send("не помню точнее")
    at_desk = await author.send("1")
    assert "ресепшен" in at_desk.text and "B526" in at_desk.text
    assert old in [b.action for b in (await reader.send("все потеряшки")).buttons]
    await author.send(action=at_desk.buttons[3].action)
    archived = await author.send("1")
    assert "снято" in archived.text
    assert await reader.send(action=old) == archived
    assert await author.send(action=publish) == archived
    assert old not in [b.action for b in (await reader.send("все потеряшки")).buttons]
    async with engine.connect() as conn:
        for table, count in (("listings", 1), ("listing_history", 4), ("outbox", 4)):
            key = "id" if table == "listings" else "listing_id"
            assert (
                await conn.scalar(
                    text(f"SELECT count(*) FROM {table} WHERE {key}=:id"), {"id": number}
                )
                == count
            )


async def test_no_private_content(engine: AsyncEngine) -> None:
    session = Session(engine, "time", uuid4().hex)
    await session.send("нашёл вещь")
    invalid = await session.send("тест @контакт")
    assert invalid.step == "describe" and "@контакт" not in invalid.text
    for value in ("паспорт, B528", "пропуск тест", "карта 0000", "ключи"):
        result = await session.send("нашёл " + value)
        assert result.step.startswith(("campus:", "storage:"))
        assert all(raw not in result.text for raw in ("B528", "тест", "0000"))
        assert "фото" in result.text
    upload = Event("time", session.actor, "private", "a", "пропуск тест", files=("mock",))
    reply = await dispatch(engine, upload)
    assert reply and "пропуск цу" in reply.text and "тест" not in reply.text
    assert await dispatch(engine, upload) is None
    assert await session.send("меню") == HOME_SCREEN


async def test_changed_draft(engine: AsyncEngine) -> None:
    user = Session(engine, "telegram", uuid4().hex)
    await user.send("нашёл " + THERMOS)
    preview = await user.send("1")
    await user.send("2")
    await user.send("2")
    await user.send("использовать B528")
    newer = await user.send("только что")
    assert "оставлено на месте" in newer.text
    assert "недоступен" in (await user.send(action=preview.buttons[0].action)).text
    assert "готово" in (await user.send(action=newer.buttons[0].action)).text


async def test_rollback_on_queue_error(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.items import Item
    from app.services.catalog import Catalog

    user = Session(engine, "telegram", uuid4().hex)
    await user.send("нашёл " + THERMOS)
    publish = (await user.send("1")).buttons[0].action
    event = Event(user.platform, user.actor, "private", uuid4().hex, action=publish)
    original = Catalog._record

    async def fail(self: Catalog, item: Item, kind: str) -> None:
        await original(self, item, kind)
        raise RuntimeError("тестовый сбой")

    with monkeypatch.context() as patch:
        patch.setattr(Catalog, "_record", fail)
        with pytest.raises(RuntimeError, match="тестовый сбой"):
            await dispatch(engine, event)
    async with engine.connect() as conn:
        assert not await conn.scalar(
            text("SELECT count(*) FROM listings WHERE draft_id=:id"),
            {"id": int(publish.split(":")[1])},
        )
    screen = await dispatch(engine, event)
    assert screen and "готово" in screen.text
    assert await dispatch(engine, event) is None

from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform
from app.domain.storage import DEFAULT_QUESTION
from tests.samples import THERMOS
from tests.test_catalog import Session
from tests.test_categories import key


@pytest.mark.parametrize(("source", "target"), [("time", "telegram"), ("telegram", "time")])
async def test_storage_changes(engine: AsyncEngine, source: Platform, target: Platform) -> None:
    author = Session(engine, source, uuid4().hex)
    reader = Session(engine, target, author.actor)
    await author.send("нашёл " + THERMOS)
    await author.send("оставил на месте")
    await author.send("уточнить")
    await author.send("на подоконнике справа от двери")
    assert "проверь" in (await author.send("30.02.2025 15:07")).text
    assert "проверь" in (await author.send("01.01.2999 15:07")).text
    preview = await author.send("20.12.2025 15:07")
    assert "B528" in preview.text and "20.12.2025 15:07 мск" in preview.text
    published = await author.send("1")
    ref = key(published, "обновить")
    number = int(ref.split(":")[1])
    first = await reader.send(action=ref)
    assert "подоконнике" in first.text and "могли переложить" in first.text
    old = key(first, "где видели")
    assert "15:07" in (await reader.send(action=old)).text
    menu = await author.send(action=key(published, "изменить место хранения"))
    help_screen = await author.send(action=key(menu, "куда отнести?"))
    assert "/mayak" in help_screen.text and "4F" not in help_screen.text
    await author.send("назад")
    points = await author.send("передал сотруднику")
    assert "библиотекарь" in points.numbered() and "4F" not in points.numbered()
    await author.send("другая площадка")
    ct = await author.send("цт")
    assert "сотрудник зала" not in ct.numbered()
    await author.send("охрана")
    for bad in ("@тест", "пост 123456789", "приём подтверждён"):
        assert "проверь" in (await author.send(bad)).text
    check = await author.send("пост у входа №2")
    old_save = key(check, "сохранить")
    await author.send("добавить номер реестра")
    assert "проверь" in (await author.send("№12345678")).text
    ready = await author.send("№42")
    save = key(ready, "сохранить")
    assert save != old_save
    assert "только автор" in (await reader.send(action=save)).text
    assert await reader.send(action=ref) == first
    moved = await author.send(action=save)
    assert "нашли · дукат, B528" in moved.text
    assert "по словам автора, передано охране, цт, пост у входа №2" in moved.text
    assert "номер в реестре цу · №42" in moved.text and "подоконнике" not in moved.text
    assert key(moved, "обновить") == ref
    for stale in (old_save, save):
        assert "изменилась" in (await author.send(action=stale)).text
    updated = await reader.send(action=old)
    assert "изменилась" in updated.text and "входа №2" in updated.text
    location = await reader.send(action=key(updated, "где забрать"))
    assert "решение о выдаче" in location.text and "№42" in location.text
    async with engine.connect() as conn:
        versions = (
            (
                await conn.execute(
                    text("""
            SELECT snapshot FROM listing_history WHERE listing_id=:id ORDER BY version
        """),
                    {"id": number},
                )
            )
            .scalars()
            .all()
        )
        assert len(versions) == 2 and all(v["place"] == "B528" for v in versions)
        assert versions[1]["storage_info"]["campus"] == "ct"
        assert versions[1]["status"] == "active"
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM outbox WHERE listing_id=:id"), {"id": number}
            )
            == 2
        )
    await author.send(action=key(moved, "исправить аудиторию"))
    correction = await author.send("S312")
    assert "цт, S312" in correction.text and "пост у входа №2" in correction.text
    await author.send(action=key(correction, "изменить место хранения"))
    finder = await author.send("пока у меня")
    assert "у нашедшего" in finder.text and "пост" not in finder.text and "№42" not in finder.text


async def test_handoff_draft(engine: AsyncEngine) -> None:
    author = Session(engine, "time", uuid4().hex)
    await author.send("нашёл зонт")
    await author.send("пропустить")
    await author.send("передал сотруднику")
    await author.send("пропустить")
    point = await author.send("ресепшен")
    assert "не помню точнее" not in point.numbered()
    await author.send("назад")
    cancel = await author.send("пока не передал")
    assert "передано" not in cancel.text
    await author.send("передал сотруднику")
    await author.send("дукат")
    other = await author.send("другое место")
    assert "не помню точнее" not in other.numbered()
    ready = await author.send("стойка у лифта")
    await author.send("меню")
    await engine.dispose()
    await author.send("нашёл вещь")
    assert await author.send("продолжить") == ready
    back = await author.send("назад")
    await author.send(action=key(back, "оставить · стойка у лифта"))
    preview = await author.send("к предпросмотру")
    assert "место не указано" in preview.text and "дукат, стойка у лифта" in preview.text
    posted = await author.send("1")
    assert "стойка у лифта" in posted.text


async def test_no_landmark(engine: AsyncEngine) -> None:
    author = Session(engine, "telegram", uuid4().hex)
    await author.send("нашёл зонт в цт")
    await author.send("оставил на месте")
    await author.send("только сообщить, что видел")
    preview = await author.send("только что")
    assert "видели, место не уточнено" in preview.text and "мск" in preview.text
    posted = await author.send("1")
    await author.send(action=key(posted, "изменить место хранения"))
    await author.send("оставил на месте")
    updated = await author.send("я забрал вещь")
    assert "у нашедшего" in updated.text and "могли переложить" not in updated.text


@pytest.mark.parametrize(("source", "target"), [("time", "telegram"), ("telegram", "time")])
async def test_unattended_device(engine: AsyncEngine, source: Platform, target: Platform) -> None:
    author = Session(engine, source, uuid4().hex)
    reader = Session(engine, target, author.actor)
    draft = await author.send("нашёл телефон, B528")
    assert "оставил на месте" not in draft.numbered()
    await author.send("уже ушёл")
    help_screen = await author.send("сообщить в «маяк»")
    assert "/mayak" in help_screen.text
    await author.send("назад")
    preview = await author.send("20.12.2025 15:37")
    posted = await author.send("1")
    found = await reader.send(action=key(posted, "обновить"))
    advice = await reader.send(action=key(found, "как вернуть"))
    for screen in (preview, posted, found, advice):
        assert "телефон" in screen.text and "около 15" in screen.text
        assert "B528" not in screen.numbered() and "15:37" not in screen.text
    assert "дукат" in found.text and "/mayak" in advice.text
    assert "B528" not in (await reader.send("все потеряшки")).numbered()
    await author.send(action=key(posted, "исправить аудиторию"))
    assert "B526" not in (await author.send("B526")).text


async def test_private_question(engine: AsyncEngine) -> None:
    author = Session(engine, "telegram", uuid4().hex)
    reader = Session(engine, "time", author.actor)
    await author.send("нашёл ноутбук, B528")
    preview = await author.send("пока у меня")
    assert DEFAULT_QUESTION in preview.text
    await author.send("вопрос владельцу")
    custom = "что на наклейке?"
    updated = await author.send(custom)
    assert custom in updated.text
    posted = await author.send("1")
    public = await reader.send(action=key(posted, "обновить"))
    assert custom not in public.text and custom not in posted.text
    assert "у нашедшего" in public.text

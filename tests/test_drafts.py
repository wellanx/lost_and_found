from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform
from tests.samples import CHARGER, THERMOS
from tests.test_catalog import Session


@pytest.mark.parametrize("platform", ["time", "telegram"])
async def test_resume_after_reconnect(engine: AsyncEngine, platform: Platform) -> None:
    user = Session(engine, platform, uuid4().hex)
    await user.send("нашёл вещь")
    original = await user.send(THERMOS)
    await user.send("в меню")
    await engine.dispose()
    user = Session(engine, platform, user.actor)
    assert "термос" in (await user.send("нашёл вещь")).text
    assert await user.send("продолжить") == original
    preview = await user.send("1")
    await user.send("меню")
    await user.send("нашел вещь")
    assert await user.send("1") == preview
    storage = await user.send("назад")
    assert "у нашедшего" in storage.text
    edit = await user.send("назад")
    assert "B528" in edit.text and edit.step.startswith("revise:")
    await user.send("в меню")
    await user.send("нашёл вещь")
    assert await user.send("1") == edit
    assert "B528" in (await user.send("тест @контакт")).text
    changed = await user.send("чёрный термос, B526")
    assert "B526" in changed.text and "у нашедшего" in changed.text
    assert "недоступен" in (await user.send(action=preview.buttons[0].action)).text
    await user.send("нашёл вещь")
    await user.send("1")
    await user.send("1")
    assert "готово" in (await user.send("1")).text
    assert (await user.send("нашёл вещь")).step == "describe"


async def test_delete_is_private_and_confirmed(engine: AsyncEngine) -> None:
    user = Session(engine, "time", uuid4().hex)
    other = Session(engine, "telegram", user.actor)
    item = await user.send("нашёл " + THERMOS)
    preview = await user.send("1")
    prompt = await user.send("удалить черновик")
    delete = prompt.buttons[0].action
    assert "удалить" in prompt.text
    assert "недоступен" in (await other.send(action=delete)).text
    assert "недоступен" in (await other.send(action=prompt.buttons[1].action)).text
    assert await user.send("отмена") == preview
    assert "недоступен" in (await user.send(action=delete)).text
    await user.send("нашёл вещь")
    await user.send("удалить черновик")
    assert "удалён" in (await user.send("1")).text
    for button in (item.buttons[0], preview.buttons[0], prompt.buttons[1]):
        assert "недоступен" in (await user.send(action=button.action)).text


async def test_start_new_preserves_both(engine: AsyncEngine) -> None:
    user = Session(engine, "telegram", uuid4().hex)
    first = await user.send("нашёл " + THERMOS)
    await user.send("меню")
    await user.send("нашёл вещь")
    assert (await user.send("начать заново")).step == "describe"
    await user.send(CHARGER)
    await user.send("мои объявления")
    drafts = await user.send("черновики")
    assert "зарядка" in drafts.buttons[0].label
    assert "термос" in drafts.buttons[1].label
    assert await user.send("2") == first

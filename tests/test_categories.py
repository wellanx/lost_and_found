from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.domain.categories import CATEGORIES, describe
from app.domain.events import Event, Screen
from app.services.dispatch import dispatch
from tests.test_catalog import Session
from tests.test_uploads import uploads


def key(screen: Screen, label: str) -> str:
    return next(b.action for b in screen.buttons if b.label == label)


@pytest.mark.parametrize(
    ("title", "category", "kind", "site"),
    [
        ("кроссы в В528", "shoes", "кроссовки", "dukat"),
        ("толстовка, N301", "clothes", "худи", "ct"),
        ("кабель лайтнинг в цт", "tech", "кабель", "ct"),
        ("зарядка для айфона, F301", "tech", "зарядка", "dukat"),
        ("кейс от наушников в дукате", "tech", "кейс", "dukat"),
        ("зонт, дукат, B528", "bags", "зонт", "dukat"),
        ("книга в кампус-отеле", "other", "книга", "hotel"),
        ("бутылка в S123", "bottles", "бутылка", "ct"),
    ],
)
def test_hint(title: str, category: str, kind: str, site: str) -> None:
    result = describe(title)
    assert result
    assert (result.features["category"], result.features["kind"], result.features["campus"]) == (
        category,
        kind,
        site,
    )


@pytest.mark.parametrize("index", range(8))
async def test_all_categories(engine: AsyncEngine, index: int) -> None:
    user = Session(engine, "time", uuid4().hex)
    screen = await user.send("нашёл вещь")
    assert [b.label for b in screen.buttons[:8]] == [cat.label for cat in CATEGORIES.values()]
    kind = await user.send(str(index + 1))
    if index == 2:
        assert "зарядка или кабель" in kind.numbered()
        kind = await user.send("1")
    site = await user.send("1")
    assert site.step.startswith("campus:")
    assert [b.label for b in site.buttons[:5]] == [
        "дукат",
        "цт",
        "кампус-отель",
        "другое",
        "пропустить",
    ]
    storage = await user.send("2")
    label = screen.buttons[index].label
    assert label in storage.text and "цт" in storage.text
    preview = await user.send("1")
    assert label in preview.text
    published = await user.send("1")
    reader = Session(engine, "telegram", user.actor)
    public = await reader.send(action=published.buttons[0].action)
    assert label in public.text and "цт" in public.text
    assert "снять" not in public.numbered()


async def test_optional_details(engine: AsyncEngine) -> None:
    user = Session(engine, "telegram", uuid4().hex)
    screen = await user.send("нашёл кроссовки в B528")
    attrs = await user.send(action=key(screen, "добавить детали"))
    for name, value in (
        ("размер", "42"),
        ("бренд", "nike"),
        ("цвет", "белый"),
        ("аудитория", "S312"),
    ):
        await user.send(action=key(attrs, name))
        if name == "размер":
            assert "проверь" in (await user.send("000000")).text
        attrs = await user.send(value)
        assert attrs.step.startswith("attributes:")
    await user.send(action=key(attrs, "комплект"))
    attrs = await user.send("1")
    screen = await user.send("назад")
    for value in ("размер · 42", "бренд · nike", "цвет · белый", "комплект · пара", "цт, S312"):
        assert value in screen.text
    await user.send("1")
    posted = await user.send("1")
    assert "размер · 42" in posted.text
    async with engine.connect() as conn:
        data = await conn.scalar(
            text(
                "SELECT snapshot->'features' FROM listing_history WHERE listing_id=:n AND version=1"
            ),
            {"n": int(posted.buttons[0].action.split(":")[1])},
        )
        assert data["size"] == "42" and data["campus"] == "ct"


async def test_edit_hint_and_skip(engine: AsyncEngine) -> None:
    user = Session(engine, "telegram", uuid4().hex)
    picture = Event(
        user.platform, user.actor, "private", "a", "кабель lightning, B528", files=("mock",)
    )
    storage = await dispatch(engine, picture)
    assert storage and "разъём · lightning" in storage.text and "дукат, B528" in storage.text
    attrs = await user.send(action=key(storage, "добавить детали"))
    choice = await user.send(action=key(attrs, "категория"))
    change = key(choice, "🎒 аксессуары")
    stranger = Session(engine, user.platform, uuid4().hex)
    assert "недоступен" in (await stranger.send(action=change)).text
    kinds = await user.send(action=change)
    storage = await user.send(action=key(kinds, "сумка"))
    assert "аксессуары" in storage.text and "разъём" not in storage.text
    assert "недоступен" in (await user.send(action=change)).text
    prompt = await user.send("нашёл зонт")
    assert prompt.step.startswith("campus:")
    storage = await user.send(action=key(prompt, "пропустить"))
    assert "место не указано" in storage.text and "оставил на месте" in storage.numbered()


async def test_document_from_photo(engine: AsyncEngine) -> None:
    user = Session(engine, "time", uuid4().hex)
    await user.send("нашёл вещь")
    choice = await dispatch(engine, Event("time", user.actor, "private", "pic", files=("hidden",)))
    assert choice and len(choice.buttons) >= 8
    types = await user.send(action=key(choice, "🪪 карты и документы"))
    assert await uploads(engine, user.actor) == [[]]
    await user.send(action=key(types, "пропуск цу"))
    screen = await user.send("1")
    assert "пропуск цу" in screen.text and "фото без описания" not in screen.text
    assert "оставил на месте" not in screen.numbered()
    attrs = await user.send(action=key(screen, "добавить детали"))
    assert "аудитория" not in attrs.numbered() and "бренд" not in attrs.numbered()
    await user.send("назад")
    await user.send("2")
    await user.send("ресепшен")
    await user.send("не помню точнее")
    await user.send("к предпросмотру")
    posted = await user.send("1")
    assert "пропуск цу" in posted.text and "ресепшен" in posted.text


async def test_unrecognised_title(engine: AsyncEngine) -> None:
    user = Session(engine, "time", uuid4().hex)
    choice = await user.send("нашёл фрисби, B528")
    assert choice.step.startswith("category:")
    await user.send("8")
    keep = await user.send("3")
    assert "фрисби" in keep.text and "спортинвентарь" in keep.text and "B528" in keep.text


async def test_typed_choices_and_restart(engine: AsyncEngine) -> None:
    user = Session(engine, "time", uuid4().hex)
    screen = await user.send("нашёл белые кроссовки 42")
    assert screen.step.startswith("campus:")
    stored = await user.send("пропустить")
    assert "размер · 42" in stored.text and "белые" in stored.text
    await user.send("добавить детали")
    await user.send("цвет")
    await user.send("красный")
    await user.send("меню")
    await engine.dispose()
    await user.send("нашёл вещь")
    resumed = await user.send("продолжить")
    assert "красный" in resumed.text
    result = await user.send("назад")
    assert "белые" not in result.text and "размер · 42" in result.text


async def test_tech_safety(engine: AsyncEngine) -> None:
    user = Session(engine, "time", uuid4().hex)
    await user.send("нашёл вещь")
    await user.send("3")
    await user.send("не уверен")
    item = await user.send("B312")
    assert "оставил на месте" not in item.numbered()
    action = key(item, "пока у меня").replace("finder", "here")
    assert "недоступен" in (await user.send(action=action)).text
    attrs = await user.send(action=key(item, "добавить детали"))
    assert "разъём" not in attrs.numbered()

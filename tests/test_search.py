"""проверки поиска по словам, опечаткам и разбора запроса."""

from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform
from app.domain.items import Item
from app.domain.search import parse_query
from app.services.search import ranked
from tests.helpers import DIRECTIONS, Session, listing_id, publish_found


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("термос", [1, 2]),
        ("термсо", [1, 2]),
        ("наушнки", [3]),
        ("эйрподсы", [3]),
        ("кейс", [4]),
        ("зарядник", [5]),
        ("толстовка", [6]),
        ("кросы", [7]),
        ("термостакан", [8]),
        ("невидимка", []),
    ],
)
async def test_word_order(engine: AsyncEngine, query: str, expected: list[int]) -> None:
    names = [
        "термос",
        "серый термос",
        "наушники",
        "кейс от наушников",
        "зарядка",
        "худи",
        "кроссовки",
        "термостакан",
    ]
    items = [
        Item(i, 1, name, "B528", "finder", 1, status="active") for i, name in enumerate(names, 1)
    ]
    async with engine.connect() as conn:
        assert [x.id for x in await ranked(conn, items, query)] == expected


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_query_on_both_clients(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    author = Session(engine, source, uuid4().hex)
    user = Session(engine, target, author.actor)
    posted = await publish_found(
        author,
        category="👟 обувь",
        date_choice="сегодня",
        description="белые кроссовки 42, B745",
        storage="у меня",
    )
    lid = listing_id(posted)
    await user.send("каталог")
    result = await user.send("белые кросы 42 в В745")
    assert f"№{lid}" in result.text
    cards = result.messages[1:-1]
    assert any(f"№{lid}" in c.text and "B745" in c.text and "кроссовки" in c.text for c in cards)
    assert "пока нет активных" in (await user.send("мои вещи")).text


def test_query_safety() -> None:
    assert parse_query("пропуск макет 987654") == {"category": "docs", "kind": "пропуск цу"}
    assert parse_query("реестр №42") == {"inventory": "42"}
    assert parse_query("зарядка, В528") == {"words": "зарядка", "place": "B528"}
    assert parse_query("кроссы 42,5") == {"words": "кроссы", "size": "42.5"}
    assert parse_query("@ник") is None

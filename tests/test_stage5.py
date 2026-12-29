"""проверки этапа 5: приватный поиск, компактные «мои вещи» и независимые настройки аккаунтов."""

from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform
from app.services.profile import get_settings, update_settings
from tests.helpers import DIRECTIONS, Session, key, listing_id, publish_found


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_personal_search_stays_private(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    finder = Session(engine, source, uuid4().hex)
    seeker = Session(engine, target, uuid4().hex)
    posted = await publish_found(
        finder,
        category="👟 обувь",
        date_choice="сегодня",
        description="белые кроссовки 42, B528",
        storage="у меня",
    )
    found_id = listing_id(posted)

    before = await _listing_count(engine)
    # поиск по категории и дате остаётся личным и не создаёт публикаций
    l1 = await seeker.send("ищу")
    assert l1.step == "lcat"
    l2 = await seeker.send(action=key(l1, "👟 обувь"))
    res = await seeker.send(action=key(l2, "сегодня"))
    assert f"№{found_id}" in res.text
    assert await _listing_count(engine) == before

    # свободный ввод с главного экрана («забыл ...») тоже ищет приватно
    await seeker.send("меню")
    res2 = await seeker.send("забыл белые кроссы 42 в дукате")
    assert f"№{found_id}" in res2.text
    assert await _listing_count(engine) == before


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_compact_my_items_and_account_isolation(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    same_id = uuid4().hex
    author = Session(engine, source, same_id)
    other = Session(engine, target, same_id)

    # пустой раздел «мои вещи» содержит максимум 3 кнопки
    empty_mine = await author.send("мои вещи")
    assert "пока нет активных" in empty_mine.text and len(empty_mine.buttons) == 3

    posted = await publish_found(
        author,
        category="💧 термосы",
        date_choice="сегодня",
        description="зелёный термос, B528",
        storage="у меня",
    )
    found_id = listing_id(posted)

    # «мои вещи» сразу показывает активное объявление без лишних папок
    mine = await author.send("мои вещи")
    assert f"№{found_id}" in mine.text and len(mine.buttons) <= 3
    opened = await author.send(action=key(mine, f"№{found_id}"))
    assert "зелёный термос" in opened.text

    # у второго аккаунта на другой платформе свой независимый список и настройки
    assert "пока нет активных" in (await other.send("мои вещи")).text

    # проверка отсутствия черновиков: выход «в меню» сразу удаляет незавершённую форму
    s1 = await author.send("нашёл")
    await author.send(action=key(s1, "💧 термосы"))
    await author.send("меню")
    async with engine.connect() as conn:
        leftover = await conn.scalar(
            text("""
            SELECT count(*) FROM drafts d
            JOIN user_accounts a ON a.id = d.author_id
            WHERE a.external_id = :e AND a.platform = :p
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id = d.id)
        """),
            {"e": same_id, "p": source},
        )
        assert leftover == 0

    async with engine.begin() as conn:
        a1 = int(
            await conn.scalar(
                text("SELECT id FROM user_accounts WHERE external_id=:e AND platform=:p"),
                {"e": same_id, "p": source},
            )
            or 0
        )
        a2 = int(
            await conn.scalar(
                text("SELECT id FROM user_accounts WHERE external_id=:e AND platform=:p"),
                {"e": same_id, "p": target},
            )
            or 0
        )
        await update_settings(conn, a1, notify_matches="daily", quiet_hours=(23, 8))
        cfg1 = await get_settings(conn, a1)
        cfg2 = await get_settings(conn, a2)
        assert cfg1.notify_matches == "daily" and cfg1.quiet_start == 23
        assert cfg2.notify_matches == "immediate" and cfg2.quiet_start is None


async def _listing_count(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return int(await conn.scalar(text("SELECT count(*) FROM listings")) or 0)

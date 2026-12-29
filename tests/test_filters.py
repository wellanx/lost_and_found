"""проверки зеркального поиска «ищу»: отсев старых постов по дате, публикация «ищу» и 1-клик подписка."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform
from app.domain.filters import matches, proximity
from app.domain.items import Item
from app.domain.storage import MOSCOW
from tests.helpers import DIRECTIONS, Session, key, listing_id, publish_found, unique_word


def test_loss_date_filters_out_too_old_posts() -> None:
    loss = date(2025, 2, 10)
    item = Item(1, 1, "термос", "B723", "finder", 1, status="active")
    items = [
        replace(item, id=idx, found_on=date.fromisoformat(d))
        for idx, d in enumerate(
            (
                "2025-02-01",  # слишком старый -> отсекается!
                "2025-02-07",  # -3 дня -> отсекается!
                "2025-02-08",  # -2 дня -> входит
                "2025-02-09",  # -1 день -> входит
                "2025-02-10",  # 0 дней -> первый в выдаче
                "2025-02-11",  # +1 день -> входит
                "2025-02-12",  # +2 дня -> входит
                "2025-02-15",  # найден позже потери -> тоже входит (свежее!)
            ),
            1,
        )
    ]
    criteria = {"loss": loss.isoformat()}
    selected = sorted([i for i in items if matches(i, criteria)], key=lambda i: proximity(i, loss))
    assert [i.found_on.day for i in selected if i.found_on] == [10, 11, 9, 12, 8, 15]


def test_filter_fields() -> None:
    item = Item(
        1,
        1,
        "термос",
        "B723",
        "finder",
        1,
        status="active",
        found_on=date(2025, 12, 10),
        features={"category": "bottles", "kind": "термос", "campus": "dukat", "color": "синий"},
        photo_count=1,
    )
    assert matches(item, {"place": "7 этаж", "photo": "yes", "date": "2025-12-10/2025-12-12"})
    assert matches(item, {"place": "B", "color": "синяя"})
    assert not matches(item, {"place": "S"})
    assert not matches(replace(item, status="archived"), {})
    assert not matches(replace(item, found_on=None), {"date": "2025-12-10/2025-12-12"})


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_two_step_search_filters_old_posts_and_publishes_lost(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    finder = Session(engine, source, uuid4().hex)
    seeker = Session(engine, target, uuid4().hex)
    today = datetime.now(MOSCOW).date()
    d_old = (today - timedelta(days=400)).strftime("%d.%m.%Y")
    d_fresh = (today - timedelta(days=1)).strftime("%d.%m.%Y")
    tag = unique_word("учебник")

    # публикуем старую и свежую находки в категории «другое»
    s1 = await finder.send("нашёл")
    await finder.send(action=key(s1, "📦 другое"))
    await finder.send(d_old)
    s4 = await finder.send(f"старый {tag}, B528", files=("p1",))
    old_id = listing_id(await finder.send(action=key(s4, "у меня")))

    s1 = await finder.send("нашёл")
    await finder.send(action=key(s1, "📦 другое"))
    await finder.send(d_fresh)
    s4 = await finder.send(f"свежий {tag}, F301", files=("p2",))
    fresh_id = listing_id(await finder.send(action=key(s4, "у меня")))

    # шаг 1: «ищу» -> «другое», шаг 2: «вчера» -> свежая есть, старая отсечена!
    l1 = await seeker.send("ищу")
    assert l1.step == "lcat"
    l2 = await seeker.send(action=key(l1, "📦 другое"))
    assert l2.step == "ldate:other" and len(l2.buttons) == 6
    res = await seeker.send(action=key(l2, "вчера"))
    assert f"№{fresh_id}" in res.text
    assert f"№{old_id}" not in res.text

    # «не помню» дату показывает все находки (включая старую, если по слову)
    await seeker.send("ищу")
    all_by_word = await seeker.send(tag)
    assert f"№{old_id}" in all_by_word.text and f"№{fresh_id}" in all_by_word.text

    # пустой поиск -> кнопки «выложить ищу», «🔔 подписаться», «в меню» (<= 4 кнопки!)
    miss = unique_word("флейта")
    await seeker.send("ищу")
    empty = await seeker.send(miss)
    assert "пока похожих находок нет" in empty.text
    assert "docs.google.com" in empty.text and "@mayak_support" in empty.text
    assert len(empty.buttons) <= 4
    # 1-клик подписка
    sub = await seeker.send(action=key(empty, "🔔 подписаться"))
    assert "подписка включена" in sub.text

    # публикация поста «ищу» в обратную сторону (категория и дата переносятся автоматически!)
    await seeker.send("ищу")
    empty2 = await seeker.send(f"сегодня {miss}")
    desc_step = await seeker.send(action=key(empty2, "выложить ищу"))
    assert desc_step.step.startswith("ldesc:")
    lost_card = await seeker.send(f"потерянная {miss}, B528")
    assert "готово!" in lost_card.text and "🔴 ищут" in lost_card.text
    lost_id = listing_id(lost_card)

    # пост «ищу» виден в «все потеряшки» во втором мессенджере с кнопкой «я нашёл это»!
    all_feed = await finder.send("все потеряшки")
    assert f"🔴 ищу · №{lost_id}" in all_feed.text
    public_lost = await finder.send(f"№{lost_id}")
    assert "🔴 ищут" in public_lost.text
    assert any(b.caption == "я нашёл это" for b in public_lost.buttons)


async def test_today_and_three_days_quick_buttons(engine: AsyncEngine) -> None:
    user = Session(engine, "telegram", uuid4().hex)
    posted = await publish_found(
        user,
        category="🎧 техника",
        date_choice="сегодня",
        description="белая зарядка usb-c, F301",
        storage="у меня",
    )
    lid = listing_id(posted)
    l1 = await user.send("ищу")
    l2 = await user.send(action=key(l1, "🎧 техника"))
    res_today = await user.send(action=key(l2, "сегодня"))
    assert f"№{lid}" in res_today.text
    l1 = await user.send("ищу")
    l2 = await user.send(action=key(l1, "🎧 техника"))
    res_3d = await user.send(action=key(l2, "за 3 дня"))
    assert f"№{lid}" in res_3d.text

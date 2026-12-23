from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters.telegram import keyboard
from app.adapters.time_buttons import Buttons
from app.core.settings import Platform
from app.dialogs.catalog import START, card, draft_screen
from app.dialogs.menu import HOME_SCREEN, command
from app.domain.categories import CATEGORIES
from app.domain.events import Event, Screen
from app.domain.items import Item
from tests.test_catalog import Session
from tests.test_time_buttons import config

ITEM = Item(
    17, 1, "термос", "B528", "finder", 4, features={"category": "bottles", "campus": "dukat"}
)


def layouts() -> list[Screen]:
    screens = [
        HOME_SCREEN,
        START,
        draft_screen(ITEM),
        card(replace(ITEM, status="active", photo_count=10), 1),
    ]
    for category in CATEGORIES:
        for stage in ("category", "kind", "campus", "attributes", "tech"):
            screens.append(
                draft_screen(replace(ITEM, stage=stage, features={"category": category}))
            )
    for state in ("", "pending", "review", "approved", "rejected"):
        screens.append(
            draft_screen(
                replace(ITEM, stage="preview", has_uploads=True, photo_count=10, photo_state=state)
            )
        )
    for page in ("desk", "detail", "deskcheck", "here", "zone", "time", "question"):
        data = {
            "page": page,
            "campus": "dukat",
            "point": "security",
            "custom": "yes",
            "detail": "у стойки справа от входа на первом этаже",
        }
        screens.append(draft_screen(replace(ITEM, storage_flow=data)))
    return screens


def test_layouts_preserve_action_order() -> None:
    time_buttons = Buttons.configured(config())
    assert time_buttons
    event = Event("time", "101", "private", "test")
    for screen in layouts():
        rows = keyboard(screen).inline_keyboard
        assert all(1 <= len(row) <= 2 for row in rows)
        assert all(len(key.text) <= (12 if len(row) == 2 else 18) for row in rows for key in row)
        keys = [key for row in rows for key in row]
        assert [key.callback_data for key in keys] == [b.action for b in screen.buttons]
        assert len({key.text for key in keys}) == len(keys)
        attachments = time_buttons.props(event, screen)["attachments"]
        assert isinstance(attachments, list)
        actions = attachments[0]["actions"]
        assert [a["name"] for a in actions] == [key.text for key in keys]
        assert [a["integration"]["context"]["action"] for a in actions] == [
            b.action for b in screen.buttons
        ]


def test_categories_and_publication() -> None:
    assert [len(row) for row in keyboard(HOME_SCREEN).inline_keyboard] == [2, 2]
    assert [len(row) for row in keyboard(START).inline_keyboard[:4]] == [2, 2, 2, 2]
    assert "карты и документы" in START.numbered() and "ключи и ценности" in START.numbered()
    preview = draft_screen(
        replace(ITEM, stage="preview", has_uploads=True, photo_count=1, photo_state="approved")
    )
    rows = keyboard(preview).inline_keyboard
    assert [[b.text for b in row] for row in rows[:2]] == [
        ["выложить с фото"],
        ["выложить без фото"],
    ]
    assert command("каталог", []) == command("все потеряшки", []) == "latest"


@pytest.mark.parametrize("platform", ["time", "telegram"])
async def test_user_text_stays_in_message(engine: AsyncEngine, platform: Platform) -> None:
    author = Session(engine, platform, uuid4().hex)
    title = "длинный зелёный термос с большой деревянной ручкой"
    await author.send("нашёл " + title + ", B528")
    await author.send("мои объявления")
    drafts = await author.send("черновики")
    assert title in drafts.numbered() and drafts.buttons[0].caption == "черновик 1"
    await author.send("1")
    await author.send("у сотрудника")
    await author.send("охрана")
    landmark = "первый пост справа от входа у дальнего гардероба"
    await author.send(landmark)
    detail = await author.send("назад")
    assert landmark in detail.numbered() and detail.buttons[0].caption == "оставить"
    await author.send("оставить")
    await author.send("предпросмотр")
    posted = await author.send("1")
    assert landmark in posted.text
    listing = await author.send("все потеряшки")
    assert title in listing.numbered() and listing.buttons[0].caption == "открыть 1"
    assert listing.buttons[0].action == posted.buttons[0].action
    assert title in (await author.send("1")).text

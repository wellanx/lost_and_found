"""проверка раскладки кнопок (telegram + time), порядка главного меню и отсутствия черновиков."""

from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters.telegram import keyboard
from app.adapters.time_buttons import Buttons
from app.core.settings import Platform
from app.dialogs.browse import empty_results, latest_choice_screen
from app.dialogs.cards import card
from app.dialogs.found import FOUND_START, found_draft_screen, move_storage_screen
from app.dialogs.guide import guide_home_screen
from app.dialogs.lost import (
    LOST_START,
    date_step_screen,
    lost_form_screen,
    pass_lost_screen,
    photo_search_prompt,
    visual_doc_blocked_screen,
    visual_read_error_screen,
    visual_too_many_photos_screen,
    visual_unavailable_screen,
)
from app.dialogs.menu import HOME_SCREEN, command
from app.domain.events import Event, Screen
from app.domain.items import Item
from app.services.browse import View
from tests.helpers import Session, listing_id, publish_found
from tests.test_time_buttons import config

ITEM = Item(
    17, 1, "чёрный термос", "B528", "finder", 4, features={"category": "bottles", "campus": "dukat"}
)


def layouts() -> list[Screen]:
    lost_item = replace(ITEM, kind="lost", storage=None)
    return [
        HOME_SCREEN,
        FOUND_START,
        LOST_START,
        photo_search_prompt(),
        visual_doc_blocked_screen(),
        visual_doc_blocked_screen(is_pass=True),
        visual_unavailable_screen(),
        visual_read_error_screen(),
        visual_too_many_photos_screen(4),
        pass_lost_screen(),
        guide_home_screen(),
        date_step_screen("bottles"),
        date_step_screen("docs"),
        date_step_screen("other"),
        date_step_screen("all"),
        found_draft_screen(replace(ITEM, stage="category")),
        found_draft_screen(replace(ITEM, stage="founddate")),
        found_draft_screen(replace(ITEM, stage="describe")),
        found_draft_screen(replace(ITEM, stage="describe", title="чёрный термос", place="B528")),
        found_draft_screen(replace(ITEM, stage="describe", has_uploads=True, photo_count=2)),
        found_draft_screen(replace(ITEM, stage="storage")),
        found_draft_screen(replace(ITEM, stage="storage", storage_flow={"page": "here"})),
        found_draft_screen(replace(ITEM, stage="storage", storage_flow={"page": "desk"})),
        lost_form_screen(replace(lost_item, stage="describe")),
        lost_form_screen(replace(lost_item, stage="describe", has_uploads=True, photo_count=1)),
        lost_form_screen(replace(lost_item, stage="lost_confirm", has_uploads=True, photo_count=1)),
        move_storage_screen(ITEM),
        move_storage_screen(ITEM, "here"),
        move_storage_screen(ITEM, "desk"),
        move_storage_screen(ITEM, in_place=True),
        move_storage_screen(ITEM, "here", in_place=True),
        move_storage_screen(ITEM, "desk", in_place=True),
        card(replace(ITEM, status="active", photo_count=3), 1),
        card(replace(ITEM, status="active", photo_count=3), 1, in_place=True),
        card(replace(ITEM, status="active", photo_count=3), 1, in_place=True, cover_photo=3),
        card(replace(ITEM, status="active", photo_count=1), 2),
        card(replace(ITEM, status="active", photo_count=2), 2),
        card(replace(ITEM, status="active", photo_count=2), 2, in_place=True),
        card(replace(ITEM, status="active", photo_count=2), 2, in_place=True, cover_photo=2),
        card(replace(ITEM, status="active", storage="desk"), 2),
        card(replace(ITEM, status="active", storage="here"), 2),
        card(replace(lost_item, status="active", photo_count=1), 1),
        card(replace(lost_item, status="active", photo_count=1), 2),
        card(replace(ITEM, status="agreed"), 2),
        card(replace(ITEM, status="archived"), 2),
        empty_results(View("123456abcdef", "list", [], {"type": "all"})),
        empty_results(View("123456abcdef", "list", [], {"type": "all", "campus": "ct"})),
        empty_results(View("123456abcdef", "list", [], {"type": "found", "only_new": "1"})),
        empty_results(
            View("123456abcdef", "list", [], {"type": "found", "only_new": "1", "campus": "dukat"})
        ),
        latest_choice_screen(1, 31),
        latest_choice_screen(5, 35),
        latest_choice_screen(12, 120),
        empty_results(View("123456abcdef", "list", [], {"visual": "1"})),
        empty_results(View("123456abcdef", "list", [], {"visual": "1", "campus": "dukat"})),
        empty_results(View("123456abcdef", "list", [], {})),
        empty_results(
            View("123456abcdef", "list", [], {"category": "bottles", "loss": "2026-12-27"})
        ),
        empty_results(
            View(
                "123456abcdef",
                "list",
                [],
                {"category": "bottles", "loss": "2026-12-27", "campus": "dukat"},
            )
        ),
    ]


def test_layouts_preserve_action_order_and_minimalism() -> None:
    time_buttons = Buttons.configured(config())
    assert time_buttons
    event = Event("time", "101", "private", "test")
    for screen in layouts():
        assert "черновик" not in screen.numbered().casefold()
        rows = keyboard(screen).inline_keyboard
        assert all(1 <= len(row) <= 2 for row in rows)
        assert all(
            len(key_btn.text) <= (12 if len(row) == 2 else 18) for row in rows for key_btn in row
        )
        keys = [key_btn for row in rows for key_btn in row]
        assert [key_btn.callback_data for key_btn in keys] == [b.action for b in screen.buttons]
        assert len({key_btn.text for key_btn in keys}) == len(keys)
        attachments = time_buttons.props(event, screen)["attachments"]
        assert isinstance(attachments, list)
        actions = attachments[0]["actions"]
        assert [a["name"] for a in actions] == [key_btn.text for key_btn in keys]
        assert [a["integration"]["context"]["action"] for a in actions] == [
            b.action for b in screen.buttons
        ]
        # минимализм: рабочие экраны (кроме выбора 8 категорий, справочника и подвала выдачи) <= 6 кнопок
        max_buttons = 7 if screen.step.startswith("browse:") else 6
        if screen.step not in ("fcat", "lcat", "guide") and not screen.step.startswith("fcat:"):
            assert len(screen.buttons) <= max_buttons, (
                f"слишком много кнопок ({len(screen.buttons)}) на экране {screen.step}: "
                f"{[b.caption for b in screen.buttons]}"
            )


def test_minimalist_menus_and_card_budgets() -> None:
    # «все потеряшки» стоит последней в главном меню
    assert [b.action for b in HOME_SCREEN.buttons] == ["found", "lost", "mine", "latest"]
    assert HOME_SCREEN.buttons[-1].label == "📋 все потеряшки"
    assert [len(row) for row in keyboard(FOUND_START).inline_keyboard[:4]] == [2, 2, 2, 2]
    assert "📦 другое" in FOUND_START.numbered()
    assert "📦 другое" in LOST_START.numbered()
    # карточки содержат максимум 4 кнопки
    assert len(card(replace(ITEM, status="active", photo_count=3), 1).buttons) <= 4
    assert len(card(replace(ITEM, status="active", photo_count=3), 2).buttons) <= 4
    assert len(card(replace(ITEM, status="active", kind="lost", storage=None), 2).buttons) <= 2
    assert len(card(replace(ITEM, status="active", storage="desk"), 2).buttons) <= 4
    assert len(card(replace(ITEM, status="active", storage="here"), 2).buttons) <= 4
    # фото №1 показывается сразу на карточке; кнопка «ещё фото» появляется только при >1 фото
    one_photo = card(replace(ITEM, status="active", photo_count=1), 2)
    assert one_photo.photo_ref == (ITEM.id, ITEM.version, 1)
    assert not any("фото" in b.caption for b in one_photo.buttons)
    three_photos = card(replace(ITEM, status="active", photo_count=3), 2)
    assert three_photos.photo_ref == (ITEM.id, ITEM.version, 1)
    assert any(b.caption == "ещё фото · 3" for b in three_photos.buttons)
    docs_card = card(
        replace(ITEM, status="active", photo_count=1, features={"category": "docs"}), 2
    )
    assert docs_card.photo_ref is None
    assert command("каталог", []) == command("все потеряшки", []) == "latest"


@pytest.mark.parametrize("platform", ["time", "telegram"])
async def test_user_text_stays_in_message(engine: AsyncEngine, platform: Platform) -> None:
    author = Session(engine, platform, uuid4().hex)
    title = "длинный зелёный термос с деревянной ручкой"
    posted = await publish_found(
        author,
        category="💧 термосы",
        date_choice="сегодня",
        description=title + ", B528",
        storage="сотруднику",
        storage_detail="охрана",
    )
    lid = listing_id(posted)
    assert title in posted.text and "охране" in posted.text
    listing = await author.send("все потеряшки")
    assert title in listing.text
    card_msg = next(m for m in listing.messages if m.listing_id == lid)
    assert title in card_msg.text and "B528" in card_msg.text
    assert "📍 дукат, B528" in card_msg.text and "📦 передано охране" in card_msg.text
    assert any(b.caption == "где вещь" for b in card_msg.buttons)
    opened = await author.send(f"№{lid}")
    assert title in opened.text and "B528" in opened.text
    assert "категория ·" in opened.text

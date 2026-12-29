"""проверки компактного каталога, листания страниц и просмотра альбома."""

from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageMedia
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters import telegram
from app.core.settings import Platform
from app.dialogs.catalog import route
from app.domain.events import Event, Screen
from app.domain.photos import prepare
from app.infrastructure.accounts import accept
from app.services.catalog import Catalog
from app.services.dispatch import dispatch
from app.services.photos import Photos
from tests.helpers import DIRECTIONS, Session, key, listing_id, publish_found
from tests.test_adapters import tg_update
from tests.test_photos import MemoryStore, picture, send


def stream_card_ids(screen: Screen) -> list[int]:
    return list(screen.stream.card_ids) if screen.stream else []


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_stable_pages_and_pick_back(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    author = Session(engine, source, uuid4().hex)
    user = Session(engine, target, author.actor)
    numbers = [
        listing_id(
            await publish_found(
                author,
                category="💧 термосы",
                date_choice="сегодня",
                description=f"термос, B{room}",
                storage="у меня",
            )
        )
        for room in range(501, 513)
    ]
    first = await user.send("каталог")
    assert first.stream is not None
    first_cards = [m for m in first.messages if m.listing_id is not None]
    assert len(first_cards) == 10
    assert stream_card_ids(first) == list(reversed(numbers[2:]))
    assert any(b.caption.startswith("показать ещё") for b in first.buttons)

    more_btn = next(b.action for b in first.buttons if b.caption.startswith("показать ещё"))
    second = await user.send(action=more_btn)
    assert second.stream is not None
    assert len(second.messages) >= 4
    assert numbers[1] in stream_card_ids(second) and numbers[0] in stream_card_ids(second)
    await engine.dispose()

    # прямое действие на карточке после снятия автором показывает «снято»
    first_card = first_cards[0]
    claim_action = key(first_card, "это моя вещь")
    own = await author.send(f"№{numbers[-1]}")
    rem = await author.send(action=key(own, "снять"))
    await author.send(action=key(rem, "да, снять"))
    stale = await user.send(action=claim_action)
    assert "снято" in stale.text and "термос" not in stale.text


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_album_view_inside_card(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    author = Event(source, uuid4().hex, "101", "first", "термос, B501", files=("a", "b"))
    reader = replace(author, platform=target, actor=uuid4().hex, chat="101")
    store = MemoryStore()
    data = [picture("red"), picture("blue")]
    images = [prepare(blob) for blob in data]
    photos = Photos(store, AsyncMock(side_effect=data))

    # шаг 2 (дата) -> шаг 4 (где сейчас -> staging фото!) -> публикация
    s_date = await dispatch(engine, author, photos)
    assert s_date and s_date.step.startswith("fdate:")
    s_where = await send(engine, photos, author, action=key(s_date, "сегодня"))
    assert s_where.step.startswith("fwhere:")
    posted = await send(engine, photos, author, action=key(s_where, "у меня"))
    lid = listing_id(posted)

    pub = await send(engine, photos, reader, f"№{lid}")
    assert pub.image == images[0].full
    more = key(pub, "ещё фото · 2")
    second = await send(engine, photos, reader, action=more)
    assert second.image == images[1].full and "фото 2 из 2" in second.text
    first = await send(engine, photos, reader, action=key(second, "← фото"))
    assert first.image == images[0].full and "фото 1 из 2" in first.text

    if target == "telegram":
        update = tg_update(callback=True)
        bot = AsyncMock()
        await telegram.reply(bot, reader, update, second)
        bot.edit_message_media.assert_awaited_once()
        bot.send_photo.assert_not_called()
        bot.edit_message_media.side_effect = TelegramBadRequest(
            method=EditMessageMedia(media=bot.edit_message_media.call_args.kwargs["media"]),
            message="cannot edit",
        )
        await telegram.reply(bot, reader, update, second)
        assert bot.send_photo.call_args.kwargs["caption"] == telegram.render_html(second.text)
        assert bot.send_photo.call_args.kwargs["parse_mode"] == "HTML"

    rem = await send(engine, photos, author, action=key(posted, "снять"))
    await send(engine, photos, author, action=key(rem, "да, снять"))
    stale = await send(engine, photos, reader, action=more)
    assert not stale.image and "снято" in stale.text and "B501" not in stale.text


async def test_empty_and_last_page(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        account = await accept(conn, Event("time", uuid4().hex, "private", "start"))
        assert account
        catalog = Catalog(conn, account[0])
        await conn.execute(
            text(
                "CREATE TEMP TABLE listings (LIKE public.listings INCLUDING DEFAULTS) ON COMMIT DROP"
            )
        )
        empty = await route(catalog, "latest", "home", "")
        assert "нет активных" in empty.text and len(empty.buttons) == 3 and not empty.messages

        for total, expected_batches in ((1, [1]), (10, [10]), (11, [10, 1]), (23, [10, 10, 3])):
            await conn.execute(text("TRUNCATE listings"))
            await conn.execute(
                text("""INSERT INTO listings(id,draft_id,author_id,title,place,storage)
                SELECT n,n,:author,'термос','B50'||n,'finder' FROM generate_series(1,:total) n"""),
                {"author": account[0], "total": total},
            )
            screen = await route(catalog, "latest", "home", "")
            seen: list[int] = []
            batches: list[int] = []
            while True:
                assert screen.stream is not None
                cards = [m for m in screen.messages if m.listing_id is not None]
                batches.append(len(cards))
                seen.extend(screen.stream.card_ids)
                more = [b for b in screen.buttons if b.caption.startswith("показать ещё")]
                if not more:
                    break
                next_expected = min(10, total - len(seen))
                assert more[0].caption == f"показать ещё {next_expected}"
                screen = await route(catalog, more[0].action, screen.step, "")
            assert batches == expected_batches
            assert seen == list(range(total, 0, -1))
            assert not any(b.caption.startswith("показать ещё") for b in screen.buttons)

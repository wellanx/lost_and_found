"""проверки задачи 4.8: выдача поиска и «всех потеряшек» отдельными сообщениями в telegram и time."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendMessage, SendPhoto
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters import telegram, time
from app.adapters.time_buttons import Buttons
from app.api.main import create_app
from app.core.settings import Platform
from app.domain.events import Event
from app.domain.photos import prepare
from app.services.browse import rollback_batch
from app.services.dispatch import dispatch
from app.services.photos import Photos
from tests.helpers import DIRECTIONS, Session, key, listing_id, publish_found, unique_word
from tests.test_adapters import tg_update
from tests.test_channel_posts import PhotoSession
from tests.test_photos import MemoryStore, picture
from tests.test_time_buttons import config as time_buttons_config


async def _publish_photo(
    session: PhotoSession,
    *,
    category: str,
    description: str,
    file_id: str,
    storage: str = "у меня",
) -> int:
    s1 = await session.send("нашёл")
    s2 = await session.send(action=key(s1, category))
    await session.send(action=key(s2, "сегодня"))
    s4 = await session.send(description, files=(file_id,))
    return listing_id(await session.send(action=key(s4, storage)))


async def _publish_many(
    author: Session, *, count: int, tag: str, category: str = "📦 другое"
) -> list[int]:
    ids: list[int] = []
    for i in range(1, count + 1):
        posted = await publish_found(
            author,
            category=category,
            date_choice="сегодня",
            description=f"{tag} номер {i}, B528",
            storage="у меня",
        )
        ids.append(listing_id(posted))
    async with author.db.begin() as conn:
        await conn.execute(
            text("UPDATE outbox SET processed_at=now() WHERE listing_id=ANY(:ids)"),
            {"ids": ids},
        )
    return ids


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_search_stream_counts_order_and_pagination_23(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """на 0, 1, 10, 11 и 23 совпадениях проверяем число сообщений, порядок и исчезновение кнопки."""
    author = Session(engine, source, uuid4().hex)
    seeker = Session(engine, target, uuid4().hex)

    # 0 совпадений -> один экран без потока
    miss = unique_word("маркер")
    await seeker.send("ищу")
    empty = await seeker.send(miss)
    assert not empty.messages and "пока похожих находок нет" in empty.text
    assert any(b.caption == "изменить параметры" for b in empty.buttons)

    # 23 совпадения -> 10 + 10 + 3 отдельные карточки в порядке без дублей
    tag = unique_word("тетрадь")
    created = await _publish_many(author, count=23, tag=tag)
    try:
        await seeker.send("ищу")
        batch1 = await seeker.send(tag)
        assert batch1.stream is not None
        assert len(batch1.messages) == 13  # заголовок + разделитель дня + 10 карточек + подвал
        assert "найдено 23 находки · показаны 1–10" in batch1.messages[0].text
        assert batch1.messages[1].text == "**сегодня · 10 находок**"
        assert any(b.caption == "показать ещё 10" for b in batch1.messages[-1].buttons)

        batch2 = await seeker.send(action=key(batch1, "показать ещё 10"))
        assert batch2.stream is not None
        assert len(batch2.messages) == 13
        assert "показаны 11–20" in batch2.messages[0].text
        assert batch2.messages[1].text == "**сегодня · ещё 10 находок**"
        assert any(b.caption == "показать ещё 3" for b in batch2.messages[-1].buttons)

        batch3 = await seeker.send(action=key(batch2, "показать ещё 3"))
        assert batch3.stream is not None
        assert len(batch3.messages) == 6  # заголовок + разделитель дня + 3 карточки + подвал
        assert "показаны 21–23" in batch3.messages[0].text
        assert batch3.messages[1].text == "**сегодня · ещё 3 находки**"
        assert not any(b.caption.startswith("показать ещё") for b in batch3.messages[-1].buttons)

        delivered = [*batch1.stream.card_ids, *batch2.stream.card_ids, *batch3.stream.card_ids]
        assert delivered == list(reversed(created))
        assert len(set(delivered)) == 23
    finally:
        await _archive_ids(engine, created)


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_stream_card_actions_photos_docs_and_stale_buttons(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """проверяем кнопки первой карточки, ещё фото, свои посты, пропажи, документы и прямой ввод №."""
    imgs = {"a": picture("red"), "b": picture("blue"), "c": picture("green"), "p": picture("gray")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))
    author1 = PhotoSession(engine, source, uuid4().hex, photos)
    author2 = PhotoSession(engine, source, uuid4().hex, photos)
    seeker = PhotoSession(engine, target, uuid4().hex, photos)
    tag = unique_word("фляга")

    # находка 1 (автор 1, 2 фото)
    s_date = await dispatch(
        engine,
        Event(
            source,
            author1.actor,
            author1.chat,
            uuid4().hex,
            f"чёрный термос {tag}, B528",
            files=("a", "b"),
            interactive=True,
        ),
        photos,
    )
    assert s_date is not None
    s_where = await author1.send(action=key(s_date, "сегодня"))
    lid1 = listing_id(await author1.send(action=key(s_where, "у меня")))

    # находка 2 (автор 2, 1 фото)
    lid2 = await _publish_photo(
        author2, category="💧 термосы", description=f"синий термос {tag}, F301", file_id="c"
    )

    # своя находка искателя (1 фото)
    own_lid = await _publish_photo(
        seeker, category="💧 термосы", description=f"мой термос {tag}, F302", file_id="c"
    )

    # документ (пропуск с номером, аудиторией и фото -> в выдаче без фото и реквизитов!)
    doc_lid = await _publish_photo(
        author1,
        category="🪪 документы",
        description="пропуск цу макет 987654, B528",
        file_id="p",
    )

    # чужая пропажа (🔴 ищут) -> в «все потеряшки» с кнопкой «я нашёл это»
    miss_word = unique_word("зонт")
    await author2.send("ищу")
    emp = await author2.send(f"сегодня {miss_word}")
    await author2.send(action=key(emp, "выложить ищу"))
    lost_lid = listing_id(await author2.send(f"синий {miss_word}, B528"))

    # поиск через «ищу» -> категория -> дата («за 3 дня»)
    l1 = await seeker.send("ищу")
    l2 = await seeker.send(action=key(l1, "💧 термосы"))
    res = await seeker.send(action=key(l2, "за 3 дня"))
    assert res.messages and "за 3 дня" in res.messages[0].text
    cards = {listing_id(msg): msg for msg in res.messages[1:-1] if "№" in msg.text}
    assert {lid1, lid2, own_lid} <= cards.keys()
    assert cards[lid1].image == prepare(imgs["a"]).full
    assert cards[lid2].image == prepare(imgs["c"]).full
    # на чужой карточке с 2 фото есть «это моя вещь», «забрал находку», «ещё фото · 2», нет «в меню»
    btn_caps_1 = [b.caption for b in cards[lid1].buttons]
    assert "это моя вещь" in btn_caps_1 and "забрал находку" in btn_caps_1
    assert "ещё фото · 2" in btn_caps_1 and "в меню" not in btn_caps_1
    # на своей карточке — кнопки автора
    assert "где вещь" in [b.caption for b in cards[own_lid].buttons]

    # нажимаем «это моя вещь» на карточке lid1 -> отклик получает именно author1 (не author2!)
    claimed = await seeker.send(action=key(cards[lid1], "это моя вещь"))
    assert f"запрос по №{lid1} отправлен" in claimed.text
    async with engine.connect() as conn:
        claim_owner = await conn.scalar(
            text("""
                SELECT a.external_id FROM claims c
                JOIN listings l ON l.id = c.listing_id
                JOIN user_accounts a ON a.id = l.author_id
                WHERE c.listing_id = :lid
            """),
            {"lid": lid1},
        )
        claims_on_2 = await conn.scalar(
            text("SELECT count(*) FROM claims WHERE listing_id=:lid"), {"lid": lid2}
        )
    assert claim_owner == author1.actor and claims_on_2 == 0

    # «ещё фото · 2» открывает 2-е фото именно lid1
    second_photo = await seeker.send(action=key(cards[lid1], "ещё фото · 2"))
    assert second_photo.image == prepare(imgs["b"]).full and "фото 2 из 2" in second_photo.text

    # прямой ввод номера по-прежнему открывает одну карточку без потока
    direct = await seeker.send(f"№{lid2}")
    assert not direct.messages and direct.image == prepare(imgs["c"]).full

    # «все потеряшки» показывает пропажу с «я нашёл это» и документ без фото и реквизитов
    feed = await seeker.send("все потеряшки")
    feed_cards = {msg.listing_id: msg for msg in feed.messages if msg.listing_id is not None}
    assert lost_lid in feed_cards and doc_lid in feed_cards
    assert any(b.caption == "я нашёл это" for b in feed_cards[lost_lid].buttons)
    assert feed_cards[doc_lid].image is None
    assert "987654" not in feed_cards[doc_lid].text and "B528" not in feed_cards[doc_lid].text

    # устаревшая кнопка на карточке после снятия автором
    own2 = await author2.send(f"№{lid2}")
    rem = await author2.send(action=key(own2, "снять"))
    await author2.send(action=key(rem, "да, снять"))
    stale = await seeker.send(action=key(cards[lid2], "это моя вещь"))
    assert "снято" in stale.text


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_stream_mutations_idempotent_more_and_mid_batch_rollback(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """снятие/добавление между порциями, повторное «показать ещё» и сбой в середине порции."""
    author = Session(engine, source, uuid4().hex)
    seeker = Session(engine, target, uuid4().hex)
    tag = unique_word("блокнот")
    created_all: list[int] = []
    try:
        ids = await _publish_many(author, count=14, tag=tag)
        created_all.extend(ids)
        # свежие первыми: ids[13]..ids[4] в первой порции, ids[3]..ids[0] во второй
        await seeker.send("ищу")
        b1 = await seeker.send(tag)
        assert b1.stream is not None
        shown_1 = list(b1.stream.card_ids)
        assert shown_1 == list(reversed(ids[4:]))
        more_action = key(b1, "показать ещё 4")

        # между порциями: снимаем первую вещь второй порции (ids[3]) и добавляем новую вещь!
        rem_card = await author.send(f"№{ids[3]}")
        rem_confirm = await author.send(action=key(rem_card, "снять"))
        await author.send(action=key(rem_confirm, "да, снять"))
        extra = await publish_found(
            author,
            category="📦 другое",
            date_choice="сегодня",
            description=f"{tag} новая вещь, B528",
            storage="у меня",
        )
        created_all.append(listing_id(extra))

        # вторая порция: снятой ids[3] нет, показанных из b1 нет, пришли ровно [ids[2], ids[1], ids[0]]
        b2 = await seeker.send(action=more_action)
        assert b2.stream is not None
        assert list(b2.stream.card_ids) == [ids[2], ids[1], ids[0]]
        assert ids[3] not in b2.stream.card_ids
        assert not (set(shown_1) & set(b2.stream.card_ids))

        # повторное нажатие той же кнопки «показать ещё» НЕ дублирует выдачу
        dup = await seeker.send(action=more_action)
        assert not dup.messages and "уже показана" in dup.text

        # сбой в середине порции откатывает только неотправленные карточки (без дублей уже ушедших!)
        tag2 = unique_word("пенал")
        ids2 = await _publish_many(author, count=14, tag=tag2)
        created_all.extend(ids2)
        await seeker.send("ищу")
        p1 = await seeker.send(tag2)
        assert p1.stream is not None
        more2 = key(p1, "показать ещё 4")
        p2 = await seeker.send(action=more2)
        assert p2.stream is not None and list(p2.stream.card_ids) == [
            ids2[3],
            ids2[2],
            ids2[1],
            ids2[0],
        ]

        if target == "telegram":
            bot = AsyncMock()
            calls = 0

            async def flaky_send(*args: object, **kwargs: object) -> None:
                nonlocal calls
                calls += 1
                if calls == 5:  # header(1), divider(2), card1(3), card2(4) ушли; card3(5) падает!
                    raise TelegramNetworkError(
                        method=SendMessage(chat_id=1, text="x"), message="net"
                    )

            bot.send_message.side_effect = flaky_send
            ev = Event("telegram", seeker.actor, "101", uuid4().hex, action=more2, interactive=True)
            with pytest.raises(TelegramNetworkError):
                await telegram.reply(
                    bot,
                    ev,
                    tg_update(callback=True, with_photo=False),
                    p2,
                    on_stream_failure=lambda tok, u, seq: rollback_batch(
                        engine, "telegram", seeker.actor, tok, u, seq
                    ),
                )
        else:
            sent_count = 0

            def flaky_time(request: httpx.Request) -> httpx.Response:
                nonlocal sent_count
                sent_count += 1
                if (
                    sent_count == 5
                ):  # header(1), divider(2), card1(3), card2(4) ушли; card3(5) падает!
                    raise httpx.ConnectError("net", request=request)
                return httpx.Response(201)

            ev = Event("time", seeker.actor, "dm", uuid4().hex, action=more2, interactive=True)
            async with httpx.AsyncClient(
                base_url="https://test.invalid/api/v4/", transport=httpx.MockTransport(flaky_time)
            ) as api:
                with pytest.raises(httpx.ConnectError):
                    await time.reply(
                        api,
                        ev,
                        p2,
                        Buttons.configured(time_buttons_config()),
                        on_stream_failure=lambda tok, u, seq: rollback_batch(
                            engine, "time", seeker.actor, tok, u, seq
                        ),
                    )

        # повторное нажатие «показать ещё» досылает ТОЛЬКО [ids2[1], ids2[0]], не повторяя [ids2[3], ids2[2]]
        resumed = await seeker.send(action=more2)
        assert resumed.stream is not None
        assert list(resumed.stream.card_ids) == [ids2[1], ids2[0]]
    finally:
        await _archive_ids(engine, created_all)


async def test_telegram_adapter_stream_no_edits_silent_and_photo_fallback(
    engine: AsyncEngine,
) -> None:
    """в telegram выбор даты шлёт отдельные беззвучные сообщения без edit и терпит сбой одного фото."""
    imgs = {"p1": picture("red"), "p2": picture("blue")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))
    author = PhotoSession(engine, "time", uuid4().hex, photos)
    seeker = PhotoSession(engine, "telegram", "101", photos)
    tag = unique_word("кружка")

    lid1 = await _publish_photo(
        author, category="💧 термосы", description=f"первая {tag}, B528", file_id="p1"
    )
    lid2 = await _publish_photo(
        author, category="💧 термосы", description=f"вторая {tag}, F301", file_id="p2"
    )
    await seeker.send("ищу")
    res = await seeker.send(tag)
    assert res.stream is not None and set(res.stream.card_ids) == {lid1, lid2}

    # эмулируем сбой send_photo только на 1-й карточке: она уходит текстом, 2-я уходит с фото
    bot = AsyncMock()
    photo_calls = 0

    async def photo_fail_once(*args: object, **kwargs: object) -> None:
        nonlocal photo_calls
        photo_calls += 1
        if photo_calls == 1:
            raise TelegramBadRequest(method=SendPhoto(chat_id=101, photo="x"), message="bad photo")

    bot.send_photo.side_effect = photo_fail_once
    update = tg_update(callback=True, with_photo=False)
    ev = Event("telegram", seeker.actor, "101", uuid4().hex, action="l:day:bottles:three")
    await telegram.reply(bot, ev, update, res)

    bot.edit_message_text.assert_not_called()
    bot.edit_message_media.assert_not_called()
    # 1 заголовок + 1 текстовый откат для сломанного фото + 1 подвал = 3 send_message; 2 попытки send_photo
    assert bot.send_message.await_count == 3
    assert bot.send_photo.await_count == 2
    assert all(
        c.kwargs.get("disable_notification") is True for c in bot.send_message.await_args_list
    )
    assert all(c.kwargs.get("disable_notification") is True for c in bot.send_photo.await_args_list)
    assert "не удалось отправить фото." in bot.send_message.await_args_list[1].args[1]

    # также проверяем сбой чтения из s3: карточка с битым фото становится текстовой, вторая с фото
    bad_store = MemoryStore()
    bad_store.objects = {k: v for k, v in store.objects.items()}
    first_key = next(iter(bad_store.objects))
    del bad_store.objects[first_key]
    flaky_photos = Photos(bad_store, AsyncMock(side_effect=lambda ref: imgs[ref]))
    seeker_flaky = PhotoSession(engine, "telegram", uuid4().hex, flaky_photos)
    await seeker_flaky.send("ищу")
    res_s3 = await seeker_flaky.send(tag)
    card_msgs = res_s3.messages[1:-1]
    assert len(card_msgs) == 2
    assert sum(1 for m in card_msgs if m.image is not None) == 1
    assert any("фото временно недоступно." in m.text for m in card_msgs)


async def test_time_adapter_stream_buttons_webhook_and_text_fallback(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """в time проверяем отдельные посты с фото/кнопками, /time/actions и текстовый режим с №."""
    imgs = {"p1": picture("red"), "p2": picture("blue")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))
    author = PhotoSession(engine, "telegram", uuid4().hex, photos)
    tag = unique_word("сумка")

    lid1 = await _publish_photo(
        author, category="🎒 сумки", description=f"чёрная {tag}, B528", file_id="p1"
    )
    lid2 = await _publish_photo(
        author, category="🎒 сумки", description=f"синяя {tag}, F301", file_id="p2"
    )

    # 1) time без кнопок (текстовый режим): у карточек подсказка «напиши №...» без 1..N, нумерация только в подвале
    text_user = PhotoSession(engine, "time", uuid4().hex, photos)
    await text_user.send("ищу")
    res = await text_user.send(tag)
    assert res.stream is not None and len(res.messages) == 4
    posted_text: list[dict[str, object]] = []

    def respond_text(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/files"):
            return httpx.Response(201, json={"file_infos": [{"id": "file-1"}]})
        posted_text.append(json.loads(request.content))
        return httpx.Response(201)

    ev_text = Event("time", text_user.actor, "dm-text", uuid4().hex, tag, interactive=False)
    async with httpx.AsyncClient(
        base_url="https://test.invalid/api/v4/", transport=httpx.MockTransport(respond_text)
    ) as api:
        await time.reply(api, ev_text, res, buttons=None)

    assert len(posted_text) == 4
    assert "1. " not in str(posted_text[0]["message"])
    for card_post in posted_text[1:3]:
        msg = str(card_post["message"])
        assert "напиши №" in msg and "\n1. " not in msg
        assert card_post.get("file_ids") == ["file-1"]
    assert "\n1. " in str(posted_text[-1]["message"])
    # цифровой ответ «3» выбирает 3-ю кнопку подвала («🔔 подписаться», после «🏢 дукат» и «🏢 цт»)
    after_three = await text_user.send("3")
    assert "подписка включена" in after_three.text

    # 2) time с кнопками + /time/actions webhook при нажатии даты
    settings = time_buttons_config()
    buttons = Buttons.configured(settings)
    assert buttons is not None
    btn_user_id = uuid4().hex
    posted_btn: list[dict[str, object]] = []

    def respond_btn(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/files"):
            return httpx.Response(201, json={"file_infos": [{"id": "file-btn"}]})
        posted_btn.append(json.loads(request.content))
        return httpx.Response(201)

    mock_time_client = httpx.AsyncClient(
        base_url="https://test.invalid/api/v4/", transport=httpx.MockTransport(respond_btn)
    )
    monkeypatch.setattr(time, "client", lambda _: mock_time_client)
    monkeypatch.setattr(Photos, "configured", classmethod(lambda cls, s, f: photos))

    date_screen = await dispatch(
        engine, Event("time", btn_user_id, "dm-btn", uuid4().hex, action="l:cat:bags")
    )
    assert date_screen is not None
    ev_btn = Event("time", btn_user_id, "dm-btn", uuid4().hex)
    props = buttons.props(ev_btn, date_screen)
    attachments = props["attachments"]
    assert isinstance(attachments, list)
    three_btn = next(a for a in attachments[0]["actions"] if a["name"] == "за 3 дня")
    click = {
        "user_id": btn_user_id,
        "channel_id": "dm-btn",
        "context": three_btn["integration"]["context"],
    }

    web = create_app(settings, engine)
    async with httpx.AsyncClient(
        base_url="https://test.invalid", transport=httpx.ASGITransport(app=web)
    ) as api:
        resp = await api.post("/time/actions", json=click)
        assert resp.status_code == 200 and resp.json() == {}
        # даём фоновой задаче отправить поток постов
        for _ in range(40):
            if len(posted_btn) >= 4:
                break
            await asyncio.sleep(0.02)
    await mock_time_client.aclose()

    assert len(posted_btn) >= 4
    assert "props" not in posted_btn[0]
    card_posts = [
        p
        for p in posted_btn[1:-1]
        if f"№{lid1}" in str(p["message"]) or f"№{lid2}" in str(p["message"])
    ]
    assert len(card_posts) == 2
    for cp in card_posts:
        assert cp.get("file_ids") == ["file-btn"]
        cp_props = cp.get("props")
        assert isinstance(cp_props, dict) and "attachments" in cp_props
    footer_props = posted_btn[-1].get("props")
    assert isinstance(footer_props, dict) and "attachments" in footer_props
    # проверяем, что при нажатии на 1-ю кнопку первой карточки (это моя вещь) подпись валидна
    first_card_props = card_posts[0]["props"]
    assert isinstance(first_card_props, dict)
    card_atts = first_card_props["attachments"]
    assert isinstance(card_atts, list)
    card_actions = card_atts[0]["actions"]
    assert any(a["name"] == "это моя вещь" for a in card_actions)
    assert replace(res, messages=()).messages == ()


async def _archive_ids(engine: AsyncEngine, ids: list[int]) -> None:
    if not ids:
        return
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE listings SET status='archived' WHERE id=ANY(:ids)"),
            {"ids": ids},
        )


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
@pytest.mark.parametrize("count", [0, 2])
async def test_no_category_no_date_preserves_search_actions(
    engine: AsyncEngine, source: Platform, target: Platform, count: int
) -> None:
    """«все вещи» → «не помню» сохраняет действия поиска при 0 и 2 находках, даже если есть пропажи."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import AsyncConnection

    class _Isolated:
        def __init__(self, conn: AsyncConnection) -> None:
            self.conn = conn

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[AsyncConnection]:
            async with self.conn.begin_nested():
                yield self.conn

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            seeker = Session(db, target, uuid4().hex)
            # добавляем активную пропажу, чтобы при 0 находок не писало «нет активных объявлений»
            await author.send("ищу")
            empty_pre = await author.send(unique_word("шарф"))
            await author.send(action=key(empty_pre, "выложить ищу"))
            await author.send("красный шарф, B528")
            for i in range(count):
                await publish_found(author, description=f"термос {i}, F301")

            s1 = await seeker.send("ищу")
            s2 = await seeker.send(action=key(s1, "все вещи"))
            res = await seeker.send(action=key(s2, "не помню"))
            captions = {b.caption for b in res.buttons}
            assert {"выложить ищу", "изменить параметры"} <= captions
            if count == 0:
                assert not res.messages and "похожих находок нет" in res.text
            else:
                assert len(res.messages) == 4 and "найдено 2 находки" in res.messages[0].text
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_first_batch_interrupted_retry_resumes_without_duplicates(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """после обрыва первой порции повторное нажатие даты продолжает с неотправленных карточек."""
    from unittest.mock import Mock

    author = Session(engine, source, uuid4().hex)
    seeker = Session(engine, target, uuid4().hex)
    tag = unique_word("чехол")
    created = await _publish_many(author, count=11, tag=tag, category="💧 термосы")
    try:
        s1 = await seeker.send("ищу")
        s2 = await seeker.send(action=key(s1, "💧 термосы"))
        choice = key(s2, "за 3 дня")
        ev = Event(target, seeker.actor, "123", uuid4().hex, action=choice, interactive=True)
        first = await dispatch(engine, ev)
        assert first is not None and first.stream is not None
        assert len(first.stream.card_ids) == 10

        sent: list[int] = []

        async def flaky(*args: object, **kwargs: object) -> Mock:
            if len(sent) == 4:  # заголовок + разделитель + 2 карточки ушли, 3-я падает по таймауту
                raise TimeoutError
            sent.append(1)
            return Mock()

        async def undo(tok: str, ids: list[int], seq: int) -> None:
            await rollback_batch(engine, target, seeker.actor, tok, ids, seq)

        with pytest.raises(TimeoutError):
            api = AsyncMock()
            if target == "telegram":
                api.send_message.side_effect = flaky
                await telegram.reply(
                    api,
                    ev,
                    tg_update(callback=True, with_photo=False),
                    first,
                    on_stream_failure=undo,
                )
            else:
                api.post.side_effect = flaky
                await time.reply(api, ev, first, None, on_stream_failure=undo)

        assert len(sent) == 4
        assert await dispatch(engine, ev) is None
        retry = await seeker.send(action=choice)
        assert retry.stream is not None
        assert not (set(first.stream.card_ids[:2]) & set(retry.stream.card_ids))
    finally:
        await _archive_ids(engine, created)


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_fresh_search_sees_new_items_after_removed_remainder(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """если после обрыва снять последнюю недоставленную вещь, новый поиск видит свежие находки."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import AsyncConnection

    class _Isolated:
        def __init__(self, conn: AsyncConnection) -> None:
            self.conn = conn

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[AsyncConnection]:
            async with self.conn.begin_nested():
                yield self.conn

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            user = Session(db, target, uuid4().hex)
            older = listing_id(await publish_found(author, description="термос 1, F301"))
            newest = listing_id(await publish_found(author, description="термос 2, F301"))

            s1 = await user.send("ищу")
            s2 = await user.send(action=key(s1, "все вещи"))
            action = key(s2, "не помню")
            screen = await user.send(action=action)
            assert screen.stream is not None
            assert list(screen.stream.card_ids) == [newest, older]

            await rollback_batch(
                db, target, user.actor, screen.stream.token, [older], screen.stream.seq
            )
            rem_card = await author.send(f"№{older}")
            rem_confirm = await author.send(action=key(rem_card, "снять"))
            await author.send(action=key(rem_confirm, "да, снять"))

            resumed = await user.send(action=action)
            assert not resumed.stream or older not in resumed.stream.card_ids

            added = listing_id(await publish_found(author, description="термос 3, F301"))
            await user.send("меню")
            s1 = await user.send("ищу")
            s2 = await user.send(action=key(s1, "все вещи"))
            fresh = await user.send(action=key(s2, "не помню"))
            assert fresh.stream is not None and added in fresh.stream.card_ids
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
@pytest.mark.parametrize("sent_count", [0, 9, 10])
async def test_first_batch_failure_at_boundaries_including_footer_no_duplicates(
    engine: AsyncEngine, source: Platform, target: Platform, sent_count: int
) -> None:
    """обрыв на 0, 9 или 10 карточках (потеря подвала с «показать ещё») досылает остаток без дублей."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager
    from unittest.mock import Mock

    from sqlalchemy.ext.asyncio import AsyncConnection

    class _Isolated:
        def __init__(self, conn: AsyncConnection) -> None:
            self.conn = conn

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[AsyncConnection]:
            async with self.conn.begin_nested():
                yield self.conn

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            user = Session(db, target, uuid4().hex)
            expected = [
                listing_id(await publish_found(author, description=f"термос {i}, F301"))
                for i in range(11)
            ][::-1]

            s1 = await user.send("ищу")
            s2 = await user.send(action=key(s1, "все вещи"))
            action = key(s2, "не помню")
            ev = Event(target, user.actor, "123", uuid4().hex, action=action, interactive=True)
            screen = await dispatch(db, ev)
            assert screen is not None and screen.stream is not None
            assert list(screen.stream.card_ids) == expected[:10]

            sent: list[int] = []

            async def flaky(*args: object, **kwargs: object) -> Mock:
                if len(sent) == sent_count + 2:  # header + divider + sent_count карточек
                    raise TimeoutError
                sent.append(1)
                return Mock()

            async def undo(tok: str, ids: list[int], seq: int) -> None:
                await rollback_batch(db, target, user.actor, tok, ids, seq)

            api = AsyncMock()
            with pytest.raises(TimeoutError):
                if target == "telegram":
                    api.send_message.side_effect = flaky
                    await telegram.reply(
                        api,
                        ev,
                        tg_update(callback=True, with_photo=False),
                        screen,
                        on_stream_failure=undo,
                    )
                else:
                    api.post.side_effect = flaky
                    await time.reply(api, ev, screen, None, on_stream_failure=undo)

            assert await dispatch(db, ev) is None
            again = await user.send(action=action)
            rest: list[int] = []
            for _ in range(3):
                rest.extend(c.listing_id for c in again.messages if c.listing_id is not None)
                more = [b.action for b in again.buttons if b.caption.startswith("показать ещё")]
                if not more:
                    break
                again = await user.send(action=more[0])
            assert expected[:sent_count] + rest == expected
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_fresh_search_sees_new_items_when_all_interrupted_items_removed(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """если после обрыва сняты все карточки прежней выборки, повтор и «изменить параметры» видят новые."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import AsyncConnection

    class _Isolated:
        def __init__(self, conn: AsyncConnection) -> None:
            self.conn = conn

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[AsyncConnection]:
            async with self.conn.begin_nested():
                yield self.conn

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            user = Session(db, target, uuid4().hex)
            older = listing_id(await publish_found(author, description="термос 1, F301"))
            newest = listing_id(await publish_found(author, description="термос 2, F301"))

            s1 = await user.send("ищу")
            s2 = await user.send(action=key(s1, "все вещи"))
            action = key(s2, "не помню")
            screen = await user.send(action=action)
            assert screen.stream is not None
            assert list(screen.stream.card_ids) == [newest, older]

            await rollback_batch(
                db, target, user.actor, screen.stream.token, [older], screen.stream.seq
            )
            for lid in (older, newest):
                rem_card = await author.send(f"№{lid}")
                rem_confirm = await author.send(action=key(rem_card, "снять"))
                await author.send(action=key(rem_confirm, "да, снять"))

            # сначала пустой повтор без возврата в меню, затем публикация новой находки
            empty_retry = await user.send(action=action)
            assert not empty_retry.messages and "похожих находок нет" in empty_retry.text

            added = listing_id(await publish_found(author, description="термос 3, F301"))
            s1 = await user.send(action=key(empty_retry, "изменить параметры"))
            s2 = await user.send(action=key(s1, "все вещи"))
            fresh = await user.send(action=key(s2, "не помню"))
            assert fresh.stream is not None and list(fresh.stream.card_ids) == [added]
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_compact_9_today_2_yesterday_split_day_and_continuation(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """4.10: 9 сегодняшних и 2 вчерашние — разделители не смещают номера, «показать ещё 1» подписывает продолжение."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import AsyncConnection

    class _Isolated:
        def __init__(self, conn: AsyncConnection) -> None:
            self.conn = conn

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[AsyncConnection]:
            async with self.conn.begin_nested():
                yield self.conn

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            seeker = Session(db, target, uuid4().hex)

            yest_ids = [
                listing_id(
                    await publish_found(
                        author,
                        category="💧 термосы",
                        date_choice="вчера",
                        description=f"вчерашний термос {i}, B30{i}",
                        storage="у меня",
                    )
                )
                for i in range(1, 3)
            ]
            today_ids = [
                listing_id(
                    await publish_found(
                        author,
                        category="💧 термосы",
                        date_choice="сегодня",
                        description=f"сегодняшний термос {i}, B52{i}",
                        storage="у меня",
                    )
                )
                for i in range(1, 10)
            ]

            s1 = await seeker.send("ищу")
            s2 = await seeker.send(action=key(s1, "💧 термосы"))
            b1 = await seeker.send(action=key(s2, "за 3 дня"))
            assert b1.stream is not None
            # 1 заголовок + 1 разделитель сегодня + 9 карточек + 1 разделитель вчера + 1 карточка + 1 подвал = 14
            assert len(b1.messages) == 14
            assert "найдено 11 находок · показаны 1–10" in b1.messages[0].text
            assert b1.messages[1].text == "**сегодня · 9 находок**"
            assert b1.messages[1].listing_id is None and b1.messages[1].buttons == ()
            assert b1.messages[11].text == "**вчера · 1 находка**"
            assert b1.messages[11].listing_id is None and b1.messages[11].buttons == ()

            b1_cards = [m for m in b1.messages if m.listing_id is not None]
            assert len(b1_cards) == 10
            assert [c.listing_id for c in b1_cards] == list(b1.stream.card_ids)
            assert [c.listing_id for c in b1_cards] == [*reversed(today_ids), yest_ids[1]]
            for card_msg in b1_cards:
                assert f"· №{card_msg.listing_id}" in card_msg.text
                assert "🏢 дукат," in card_msg.text
                assert "📅 " in card_msg.text
                assert "📦 у нашедшего" in card_msg.text
                assert "категория ·" not in card_msg.text
            assert "сегодня" in b1_cards[0].text
            assert "вчера" in b1_cards[-1].text
            assert any(b.caption == "показать ещё 1" for b in b1.messages[-1].buttons)

            # вторая порция: «вчера · ещё 1 находка» и последняя вчерашняя вещь, общий счётчик 11
            b2 = await seeker.send(action=key(b1, "показать ещё 1"))
            assert b2.stream is not None
            assert (
                len(b2.messages) == 4
            )  # заголовок + разделитель продолжения + 1 карточка + подвал
            assert "найдено 11 находок · 11 из 11" in b2.messages[0].text
            assert b2.messages[1].text == "**вчера · ещё 1 находка**"
            assert b2.messages[1].listing_id is None and b2.messages[1].buttons == ()
            assert b2.messages[2].listing_id == yest_ids[0]
            assert f"· №{yest_ids[0]}" in b2.messages[2].text and "вчера" in b2.messages[2].text
            assert list(b2.stream.card_ids) == [yest_ids[0]]
            assert not any(b.caption.startswith("показать ещё") for b in b2.messages[-1].buttons)
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_compact_counts_single_day_multi_day_23_and_mixed_declensions(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """4.10: 0, 1, 10 (один и два дня), 11 (стык дней), 23 (10+10+3) и склонения смешанного каталога."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager
    from datetime import timedelta

    from sqlalchemy.ext.asyncio import AsyncConnection

    from app.domain.dates import format_day_label, moscow_today

    class _Isolated:
        def __init__(self, conn: AsyncConnection) -> None:
            self.conn = conn

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[AsyncConnection]:
            async with self.conn.begin_nested():
                yield self.conn

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            seeker = Session(db, target, uuid4().hex)
            today = moscow_today()
            two_days_ago = today - timedelta(days=2)

            # 0 результатов -> прежний одиночный экран
            s0 = await seeker.send("все потеряшки")
            assert not s0.messages and "пока нет активных объявлений" in s0.text

            # 1 вещь сегодня -> один день в одну порцию: день в общем заголовке без отдельного разделителя
            id1 = listing_id(
                await publish_found(author, date_choice="сегодня", description="термос 1, B501")
            )
            l1 = await seeker.send("ищу")
            l2 = await seeker.send(action=key(l1, "все вещи"))
            r1 = await seeker.send(action=key(l2, "не помню"))
            assert len(r1.messages) == 3  # заголовок с днём + 1 карточка + подвал
            assert "найдена 1 находка · сегодня" in r1.messages[0].text
            assert r1.messages[1].listing_id == id1
            feed1 = await seeker.send("все потеряшки")
            assert len(feed1.messages) == 3
            assert "все потеряшки · 1 объявление · сегодня" in feed1.messages[0].text

            # 10 вещей в один день -> всё ещё один день в одну порцию, без лишнего разделителя
            for i in range(2, 11):
                await publish_found(author, date_choice="сегодня", description=f"термос {i}, B502")
            l1 = await seeker.send("ищу")
            l2 = await seeker.send(action=key(l1, "все вещи"))
            r10 = await seeker.send(action=key(l2, "не помню"))
            assert len(r10.messages) == 12
            assert "найдено 10 находок · сегодня" in r10.messages[0].text
            assert not any(b.caption.startswith("показать ещё") for b in r10.buttons)

            # 11 вещей: 10 сегодня + 1 вчера -> во второй порции «вчера · 1 находка» (БЕЗ «ещё»!)
            await publish_found(author, date_choice="вчера", description="термос вчера 1, B503")
            l1 = await seeker.send("ищу")
            l2 = await seeker.send(action=key(l1, "все вещи"))
            r11_1 = await seeker.send(action=key(l2, "не помню"))
            assert len(r11_1.messages) == 13
            assert r11_1.messages[1].text == "**сегодня · 10 находок**"
            r11_2 = await seeker.send(action=key(r11_1, "показать ещё 1"))
            assert len(r11_2.messages) == 4
            assert r11_2.messages[1].text == "**вчера · 1 находка**"

            # добираем до 23 вещей: 12 сегодня + 8 вчера + 3 позавчера -> 10 + 10 + 3 без повторов
            for i in range(11, 13):
                await publish_found(author, date_choice="сегодня", description=f"термос {i}, B504")
            for i in range(2, 9):
                await publish_found(
                    author, date_choice="вчера", description=f"термос вчера {i}, B505"
                )
            d2_str = two_days_ago.strftime("%d.%m.%Y")
            for i in range(1, 4):
                s_f = await author.send("нашёл")
                await author.send(action=key(s_f, "💧 термосы"))
                await author.send(d2_str)
                s_st = await author.send(f"термос позавчера {i}, B506", files=("m",))
                await author.send(action=key(s_st, "у меня"))

            l1 = await seeker.send("ищу")
            l2 = await seeker.send(action=key(l1, "все вещи"))
            b1 = await seeker.send(action=key(l2, "не помню"))
            assert b1.stream is not None
            assert b1.messages[1].text == "**сегодня · 10 находок**"
            assert any(b.caption == "показать ещё 10" for b in b1.buttons)

            b2 = await seeker.send(action=key(b1, "показать ещё 10"))
            assert b2.stream is not None
            dividers_b2 = [m.text for m in b2.messages[1:-1] if m.listing_id is None]
            assert dividers_b2 == ["**сегодня · ещё 2 находки**", "**вчера · 8 находок**"]
            assert any(b.caption == "показать ещё 3" for b in b2.buttons)

            b3 = await seeker.send(action=key(b2, "показать ещё 3"))
            assert b3.stream is not None
            expected_d2 = format_day_label(two_days_ago, today=today)
            assert b3.messages[1].text == f"**{expected_d2} · 3 находки**"
            assert not any(b.caption.startswith("показать ещё") for b in b3.buttons)

            all_delivered = [*b1.stream.card_ids, *b2.stream.card_ids, *b3.stream.card_ids]
            assert len(all_delivered) == 23 and len(set(all_delivered)) == 23

            # смешанный каталог («все потеряшки») использует «объявление/объявления/объявлений»
            m1 = await seeker.send("все потеряшки")
            assert m1.messages[1].text == "**сегодня · 10 объявлений**"
            m2 = await seeker.send(action=key(m1, "показать ещё 10"))
            dividers_m2 = [m.text for m in m2.messages[1:-1] if m.listing_id is None]
            assert dividers_m2 == ["**сегодня · ещё 2 объявления**", "**вчера · 8 объявлений**"]
            m3 = await seeker.send(action=key(m2, "показать ещё 3"))
            assert m3.messages[1].text == f"**{expected_d2} · 3 объявления**"
        finally:
            await tx.rollback()


async def test_approx_date_midnight_year_unknown_and_delayed_publish(
    engine: AsyncEngine,
) -> None:
    """4.10: примерная дата (28→29→27), полночь мск, смена года, неизвестная дата и публикация спустя 2 дня."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager
    from datetime import UTC, date, datetime, timedelta

    from sqlalchemy.ext.asyncio import AsyncConnection

    from app.dialogs.cards import card
    from app.domain.dates import format_day_label, format_event_date, moscow_today
    from app.domain.items import Item

    # 1) переход через полночь по москве (23:59 MSK vs 00:00 MSK) и смена года
    before_midnight_utc = datetime(2026, 12, 29, 20, 59, tzinfo=UTC)
    after_midnight_utc = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)
    day_before = moscow_today(before_midnight_utc)
    day_after = moscow_today(after_midnight_utc)
    assert day_before == date(2026, 12, 29) and day_after == date(2026, 12, 30)
    assert format_day_label(date(2026, 12, 29), today=day_before) == "сегодня"
    assert format_day_label(date(2026, 12, 29), today=day_after) == "вчера"
    assert format_event_date(date(2026, 12, 29), today=day_before) == "29 декабря, сегодня"
    assert format_event_date(date(2026, 12, 29), today=day_after) == "29 декабря, вчера"
    assert format_event_date(date(2026, 12, 28), today=day_after) == "28 декабря"

    new_year_day = moscow_today(datetime(2026, 12, 31, 21, 0, tzinfo=UTC))
    assert new_year_day == date(2027, 1, 1)
    assert format_day_label(date(2027, 1, 1), today=new_year_day) == "сегодня"
    assert format_day_label(date(2026, 12, 31), today=new_year_day) == "вчера"
    assert format_day_label(date(2026, 12, 30), today=new_year_day) == "30 декабря 2026"
    assert format_event_date(date(2026, 12, 31), today=new_year_day) == "31 декабря 2026, вчера"
    assert format_event_date(date(2025, 12, 27), today=date(2026, 12, 29)) == "27 декабря 2025"

    # 2) примерная дата, неизвестная дата и вещь, опубликованная через 2 дня после находки
    class _Isolated:
        def __init__(self, conn: AsyncConnection) -> None:
            self.conn = conn

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[AsyncConnection]:
            async with self.conn.begin_nested():
                yield self.conn

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, "telegram", uuid4().hex)
            seeker = Session(db, "time", uuid4().hex)
            today = moscow_today()
            two_ago = today - timedelta(days=2)

            # сначала публикуем вещь за сегодня (меньший id), потом за вчера, потом без даты,
            # и САМОЙ ПОСЛЕДНЕЙ (самый большой id и свежее published_at!) — вещь, найденную 2 дня назад
            id_today = listing_id(
                await publish_found(
                    author, date_choice="сегодня", description="термос сегодня, B501"
                )
            )
            id_yest = listing_id(
                await publish_found(author, date_choice="вчера", description="термос вчера, B502")
            )
            id_unknown = listing_id(
                await publish_found(
                    author, date_choice="не помню", description="термос без даты, B503"
                )
            )
            s1 = await author.send("нашёл")
            await author.send(action=key(s1, "💧 термосы"))
            await author.send(two_ago.strftime("%d.%m.%Y"))
            s4 = await author.send("термос поздно выложен, B504", files=("m",))
            id_delayed = listing_id(await author.send(action=key(s4, "у меня")))
            # проставим inventoried_on=today на вещь без даты и на отложенную — они не должны подменять found_on!
            await conn.execute(
                text("UPDATE listings SET inventoried_on=:d WHERE id=ANY(:ids)"),
                {"d": today, "ids": [id_unknown, id_delayed]},
            )

            # выбор примерной даты «вчера» (напр. 28 дек при сегодня 29 дек): порядок 28 → 29 → 27 → неизвестна
            l1 = await seeker.send("ищу")
            l2 = await seeker.send(action=key(l1, "💧 термосы"))
            approx = await seeker.send(action=key(l2, "вчера"))
            assert approx.stream is not None
            assert list(approx.stream.card_ids) == [id_yest, id_today, id_delayed, id_unknown]
            dividers = [m.text for m in approx.messages[1:-1] if m.listing_id is None]
            assert dividers == [
                "**вчера · 1 находка**",
                "**сегодня · 1 находка**",
                f"**{format_day_label(two_ago, today=today)} · 1 находка**",
                "**дата неизвестна · 1 находка**",
            ]
            cards_by_id = {m.listing_id: m for m in approx.messages if m.listing_id is not None}
            assert f"📅 {format_event_date(two_ago, today=today)}" in cards_by_id[id_delayed].text
            assert "сегодня" not in cards_by_id[id_delayed].text
            assert "📅 дата находки неизвестна" in cards_by_id[id_unknown].text

            # для «не помню» и «все потеряшки» порядок строго от свежих событий к старым, без даты в конце
            l1 = await seeker.send("ищу")
            l2 = await seeker.send(action=key(l1, "💧 термосы"))
            newest = await seeker.send(action=key(l2, "не помню"))
            assert newest.stream is not None
            assert list(newest.stream.card_ids) == [id_today, id_yest, id_delayed, id_unknown]
            assert newest.messages[1].text == "**сегодня · 1 находка**"
            assert "**дата неизвестна · 1 находка**" in [
                m.text for m in newest.messages[1:-1] if m.listing_id is None
            ]

            # чужая пропажа без даты в «все потеряшки» тоже уходит в «дата неизвестна» с кнопкой «я нашёл это»
            await author.send("ищу")
            emp_lost = await author.send(unique_word("рюкзак"))
            await author.send(action=key(emp_lost, "выложить ищу"))
            lost_nodate = listing_id(await author.send("серый рюкзак, холл"))
            mixed_feed = await seeker.send("все потеряшки")
            assert mixed_feed.stream is not None
            assert list(mixed_feed.stream.card_ids) == [
                id_today,
                id_yest,
                id_delayed,
                lost_nodate,
                id_unknown,
            ]
            mixed_dividers = [m.text for m in mixed_feed.messages[1:-1] if m.listing_id is None]
            assert mixed_dividers[-1] == "**дата неизвестна · 2 объявления**"
            lost_card_msg = next(m for m in mixed_feed.messages if m.listing_id == lost_nodate)
            assert "📅 дата потери неизвестна" in lost_card_msg.text
            assert "📦" not in lost_card_msg.text
            assert [b.caption for b in lost_card_msg.buttons] == ["я нашёл это"]

            # компактная карточка для другого года
            old_item = Item(
                777,
                1,
                "синий термос",
                "B528",
                "finder",
                1,
                status="active",
                found_on=date(2025, 12, 27),
                features={"category": "bottles", "campus": "dukat"},
            )
            old_card = card(old_item, 2, in_place=True, today=date(2026, 12, 29))
            assert "📅 27 декабря 2025" in old_card.text
        finally:
            await tx.rollback()


def test_compact_card_formatting_variants_privacy_and_full_view_preserved() -> None:
    """4.10: формат 4 строк, пропажа без даты/хранения, длинный текст, пустое имя, документ, полный просмотр."""
    from datetime import date

    from app.dialogs.cards import card
    from app.domain.items import Item

    today = date(2026, 12, 29)
    yesterday = date(2026, 12, 28)

    # 1) обычная находка: ровно 4 строки до кнопок, номер справа от жирного названия, без строки «категория»
    found_item = Item(
        124,
        1,
        "чёрный термос",
        "B528",
        "finder",
        1,
        status="active",
        found_on=today,
        features={"category": "bottles", "campus": "dukat"},
        photo_count=1,
    )
    c_found = card(found_item, 2, include_home=False, in_place=True, today=today)
    assert c_found.text.splitlines() == [
        "🟢 **чёрный термос** · №124",
        "🏢 дукат, B528",
        "📅 29 декабря, сегодня",
        "📦 у нашедшего",
    ]
    assert c_found.listing_id == 124
    assert [b.caption for b in c_found.buttons] == ["это моя вещь", "забрал находку"]

    # 2) нашли в аудитории и передали охране + предупреждение needs_check
    desk_item = Item(
        123,
        1,
        "синий термос с ручкой",
        "холл",
        "desk",
        1,
        status="active",
        found_on=today,
        features={"category": "bottles", "campus": "dukat"},
        storage_info={"point": "security"},
        needs_check=True,
    )
    c_desk = card(desk_item, 2, include_home=False, in_place=True, today=today)
    assert c_desk.text.splitlines() == [
        "🟢 **синий термос с ручкой** · №123",
        "🏢 дукат, холл",
        "📅 29 декабря, сегодня",
        "📦 передано охране",
        "решение о выдаче принимает сотрудник.",
        "⚠️ место требует уточнения.",
    ]

    # 3) своя вещь вчера с альбомом (2 фото)
    own_item = Item(
        122,
        1,
        "белая термокружка",
        "B305",
        "finder",
        1,
        status="active",
        found_on=yesterday,
        features={"category": "bottles", "campus": "dukat"},
        photo_count=2,
    )
    c_own = card(own_item, 1, include_home=False, in_place=True, today=today)
    assert c_own.text.splitlines() == [
        "🟢 **белая термокружка** · №122",
        "🏢 дукат, B305",
        "📅 28 декабря, вчера",
        "📦 у нашедшего",
    ]
    assert c_own.photo_ref == (122, 1, 1)
    assert [b.caption for b in c_own.buttons] == ["где вещь", "снять", "ещё фото · 2"]

    # 4) чужая пропажа без фото и без даты (нет строки хранения)
    lost_item = Item(
        121,
        1,
        "серый рюкзак",
        "холл",
        None,
        1,
        status="active",
        kind="lost",
        found_on=None,
        features={"category": "bags", "campus": "dukat"},
        photo_count=0,
    )
    c_lost = card(lost_item, 2, include_home=False, in_place=True, today=today)
    assert c_lost.text.splitlines() == [
        "🔴 **ищут · серый рюкзак** · №121",
        "🏢 потеряли · дукат, холл",
        "📅 дата потери неизвестна",
    ]
    assert c_lost.photo_ref is None
    assert [b.caption for b in c_lost.buttons] == ["я нашёл это"]

    # 5) длинное описание не обрезается; пустое/шаблонное название берёт безопасное название категории; без места пропускает 🏢
    long_title = "чёрный термос с белой наклейкой кота на дне и помятой металлической крышкой"
    long_item = replace(found_item, title=long_title)
    assert long_title in card(long_item, 2, in_place=True, today=today).text

    no_title_no_place = Item(
        130,
        1,
        "фото без описания",
        "",
        "finder",
        1,
        status="active",
        found_on=today,
        features={"category": "bottles"},
    )
    c_fallback = card(no_title_no_place, 2, include_home=False, in_place=True, today=today)
    assert c_fallback.text.splitlines() == [
        "🟢 **бутылки и термосы** · №130",
        "📅 29 декабря, сегодня",
        "📦 у нашедшего",
    ]

    # 6) документ: безопасное название, без фото, без реквизитов и без точной аудитории
    doc_item = Item(
        131,
        1,
        "пропуск цу иванов 987654",
        "B528",
        "desk",
        1,
        status="active",
        found_on=today,
        features={"category": "other", "campus": "dukat"},
        storage_info={"point": "security", "detail": "у B528 паспорт 987654"},
        photo_count=2,
    )
    c_doc = card(doc_item, 2, include_home=False, in_place=True, today=today)
    assert c_doc.photo_ref is None and c_doc.strip_photo is True
    assert "пропуск цу" in c_doc.text and "🏢 дукат" in c_doc.text
    assert "987654" not in c_doc.text and "B528" not in c_doc.text and "иванов" not in c_doc.text
    assert not any("фото" in b.caption for b in c_doc.buttons)

    # 7) полный просмотр по номеру (in_place=False) остаётся без изменений
    c_full = card(found_item, 2)
    assert c_full.text.startswith("**🟢 №124 · чёрный термос**")
    assert "категория ·" in c_full.text and "сейчас · у нашедшего" in c_full.text
    assert any(b.action == "home" for b in c_full.buttons)


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
@pytest.mark.parametrize("fail_on", ["divider_first", "divider_second", "card_after_divider"])
async def test_stream_interruption_on_divider_and_next_card_plus_time_text_hints(
    engine: AsyncEngine, source: Platform, target: Platform, fail_on: str
) -> None:
    """4.10: обрыв на разделителе и на следующей карточке без потерь/дублей + сверка подсказок № в time без кнопок."""
    import re
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager
    from unittest.mock import Mock

    from sqlalchemy.ext.asyncio import AsyncConnection

    class _Isolated:
        def __init__(self, conn: AsyncConnection) -> None:
            self.conn = conn

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[AsyncConnection]:
            async with self.conn.begin_nested():
                yield self.conn

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            user = Session(db, target, uuid4().hex)

            # 9 сегодняшних + 2 вчерашние = 11 находок
            yest_ids = [
                listing_id(
                    await publish_found(
                        author, date_choice="вчера", description=f"термос вчера {i}, B30{i}"
                    )
                )
                for i in range(1, 3)
            ]
            today_ids = [
                listing_id(
                    await publish_found(
                        author, date_choice="сегодня", description=f"термос сегодня {i}, B50{i}"
                    )
                )
                for i in range(1, 10)
            ]
            expected_all = [*reversed(today_ids), *reversed(yest_ids)]

            s1 = await user.send("ищу")
            s2 = await user.send(action=key(s1, "все вещи"))
            action = key(s2, "не помню")
            ev = Event(target, user.actor, "123", uuid4().hex, action=action, interactive=True)
            first = await dispatch(db, ev)
            assert first is not None and first.stream is not None
            # [0]=header, [1]=div_today, [2..10]=9 today cards, [11]=div_yest, [12]=yest card, [13]=footer
            assert len(first.messages) == 14
            fail_idx = {"divider_first": 1, "divider_second": 11, "card_after_divider": 12}[fail_on]
            expected_sent_cards = 0 if fail_on == "divider_first" else 9

            sent_payloads: list[str] = []

            async def flaky(*args: object, **kwargs: object) -> Mock:
                if len(sent_payloads) == fail_idx:
                    raise TimeoutError
                if target == "telegram":
                    msg_text = str(args[1])
                else:
                    payload = kwargs["json"]
                    assert isinstance(payload, dict)
                    msg_text = str(payload["message"])
                sent_payloads.append(msg_text)
                return Mock()

            async def undo(tok: str, ids: list[int], seq: int) -> None:
                await rollback_batch(db, target, user.actor, tok, ids, seq)

            api = AsyncMock()
            with pytest.raises(TimeoutError):
                if target == "telegram":
                    api.send_message.side_effect = flaky
                    await telegram.reply(
                        api,
                        ev,
                        tg_update(callback=True, with_photo=False),
                        first,
                        on_stream_failure=undo,
                    )
                else:
                    api.post.side_effect = flaky
                    await time.reply(api, ev, first, None, on_stream_failure=undo)

            # в time без кнопок проверяем, что разделители без «напиши №» и каждая подсказка совпадает с номером в подписи
            if target == "time":
                for sent_idx, text_out in enumerate(sent_payloads):
                    sub = first.messages[sent_idx]
                    if sub.listing_id is not None:
                        assert f"· №{sub.listing_id}" in text_out
                        assert f"напиши №{sub.listing_id}" in text_out
                        assert "\n1. " not in text_out
                    else:
                        assert "напиши №" not in text_out
                        assert "\n1. " not in text_out

            # повтор доставки: ни одна вещь не пропущена и ни одна доставленная карточка не продублирована
            again = await user.send(action=action)
            rest_ids: list[int] = []
            for _ in range(3):
                if again.stream:
                    rest_ids.extend(again.stream.card_ids)
                more = [b.action for b in again.buttons if b.caption.startswith("показать ещё")]
                if not more:
                    break
                again = await user.send(action=more[0])
            assert expected_all[:expected_sent_cards] + rest_ids == expected_all
            assert len(set(expected_all[:expected_sent_cards]) & set(rest_ids)) == 0

            # полная проверка time без кнопок на обеих порциях (9 сегодня + 2 вчера)
            if target == "time" and fail_on == "divider_second":
                reader2 = Session(db, "time", uuid4().hex)
                p1_s1 = await reader2.send("ищу")
                p1_s2 = await reader2.send(action=key(p1_s1, "все вещи"))
                batch1 = await reader2.send(action=key(p1_s2, "не помню"))
                batch2 = await reader2.send(action=key(batch1, "показать ещё 1"))
                for batch_screen in (batch1, batch2):
                    posted: list[str] = []

                    def capture_post(
                        request: httpx.Request, out: list[str] = posted
                    ) -> httpx.Response:
                        out.append(str(json.loads(request.content)["message"]))
                        return httpx.Response(201)

                    ev_t = Event("time", reader2.actor, "dm-t", uuid4().hex, interactive=False)
                    async with httpx.AsyncClient(
                        base_url="https://test.invalid/api/v4/",
                        transport=httpx.MockTransport(capture_post),
                    ) as client_t:
                        await time.reply(client_t, ev_t, batch_screen, buttons=None)
                    assert len(posted) == len(batch_screen.messages)
                    for idx_m, (sub, msg_body) in enumerate(
                        zip(batch_screen.messages, posted, strict=True)
                    ):
                        if sub.listing_id is not None:
                            header_num = re.search(r"· №(\d+)", msg_body)
                            hint_num = re.search(r"напиши №(\d+)", msg_body)
                            assert header_num and hint_num
                            assert int(header_num[1]) == int(hint_num[1]) == sub.listing_id
                            assert "\n1. " not in msg_body
                        elif idx_m == len(batch_screen.messages) - 1:
                            assert "\n1. " in msg_body and "напиши №" not in msg_body
                        else:
                            assert "напиши №" not in msg_body and "\n1. " not in msg_body
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_410_header_agreement_and_split_loss_vs_found_date(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """4.10: согласование «найдена 1/21 находка» и разделение «потеряли вчера · нашли сегодня / дата неизвестна»."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import AsyncConnection

    class _Isolated:
        def __init__(self, conn: AsyncConnection) -> None:
            self.conn = conn

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[AsyncConnection]:
            async with self.conn.begin_nested():
                yield self.conn

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            user = Session(db, target, uuid4().hex)

            for event_day, expected_tail in (
                ("вчера", "· вчера**"),
                ("сегодня", "· потеряли вчера · нашли сегодня**"),
                ("не помню", "· потеряли вчера · дата неизвестна**"),
            ):
                await conn.execute(
                    text("UPDATE listings SET status='archived' WHERE status='active'")
                )
                await publish_found(
                    author,
                    category="💧 термосы",
                    date_choice=event_day,
                    description=f"термос {event_day}, B528",
                )
                s1 = await user.send("ищу")
                s2 = await user.send(action=key(s1, "💧 термосы"))
                res = await user.send(action=key(s2, "вчера"))
                assert len(res.messages) == 3
                head = res.messages[0].text
                assert "найдена 1 находка" in head
                assert head.endswith(expected_tail), head
                assert "· вчера · сегодня" not in head and "· вчера · дата неизвестна" not in head

            # проверяем согласование для 11 («найдено 11 находок») и 21 («найдена 21 находка»)
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            for i in range(11):
                await publish_found(
                    author,
                    category="💧 термосы",
                    date_choice="сегодня",
                    description=f"термос счёт {i}, B528",
                )
            s1 = await user.send("ищу")
            s2 = await user.send(action=key(s1, "💧 термосы"))
            r11 = await user.send(action=key(s2, "за 3 дня"))
            assert "найдено 11 находок" in r11.messages[0].text

            for i in range(11, 21):
                await publish_found(
                    author,
                    category="💧 термосы",
                    date_choice="сегодня",
                    description=f"термос счёт {i}, B528",
                )
            s1 = await user.send("ищу")
            s2 = await user.send(action=key(s1, "💧 термосы"))
            r21 = await user.send(action=key(s2, "за 3 дня"))
            assert "найдена 21 находка" in r21.messages[0].text
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_411_campus_filter_14_items_storage_move_empty_reset_and_idempotency(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """4.11: 14 вещей (6 дукат, 5 цт, 3 прочие), перенос хранения в другой корпус, пустой сброс и повтор."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import AsyncConnection

    from app.adapters.telegram import keyboard

    class _Isolated:
        def __init__(self, conn: AsyncConnection) -> None:
            self.conn = conn

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[AsyncConnection]:
            async with self.conn.begin_nested():
                yield self.conn

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            user = Session(db, target, uuid4().hex)

            # 1) ставим одну из 6 вещей дуката за вчера (она окажется за пределами первой десятки!)
            dukat_outside = listing_id(
                await publish_found(
                    author,
                    category="🎧 техника",
                    date_choice="вчера",
                    description="наушники дукат за десяткой, B528",
                    storage="у меня",
                )
            )
            # 2) ещё 5 в дукате сегодня, 5 в цт сегодня, 3 на других/неизвестных площадках сегодня
            dukat_ids = [dukat_outside]
            for i in range(1, 6):
                dukat_ids.append(
                    listing_id(
                        await publish_found(
                            author,
                            category="🎧 техника",
                            date_choice="сегодня",
                            description=f"наушники дукат {i}, B50{i}",
                            storage="у меня",
                        )
                    )
                )
            ct_ids: list[int] = []
            for i in range(1, 6):
                ct_ids.append(
                    listing_id(
                        await publish_found(
                            author,
                            category="🎧 техника",
                            date_choice="сегодня",
                            description=f"наушники цт {i}, N30{i}",
                            storage="у меня",
                        )
                    )
                )
            other_descs = (
                "наушники отель, кампус-отель",
                "наушники двор, без корпуса",
                "наушники неизвестно",
            )
            other_ids = [
                listing_id(
                    await publish_found(
                        author,
                        category="🎧 техника",
                        date_choice="сегодня",
                        description=desc,
                        storage="у меня",
                    )
                )
                for desc in other_descs
            ]

            # переносим одну вещь из дуката на хранение в другое здание (цт) — она должна остаться в дукате!
            moved_id = dukat_ids[1]
            own_card = await author.send(f"№{moved_id}")
            mv1 = await author.send(action=key(own_card, "где вещь"))
            await author.send(action=key(mv1, "сотруднику"))
            await author.send("ресепшен цт, N101")
            await conn.execute(
                text(
                    "UPDATE listings SET storage_info = jsonb_set(storage_info, '{campus}', '\"ct\"') "
                    "WHERE id=:id"
                ),
                {"id": moved_id},
            )

            # «ищу» -> «техника» -> «за 3 дня»: 14 находок, dukat_outside за пределами первой десятки
            l1 = await user.send("ищу")
            l2 = await user.send(action=key(l1, "🎧 техника"))
            all_14 = await user.send(action=key(l2, "за 3 дня"))
            assert all_14.stream is not None
            assert "найдено 14 находок · показаны 1–10" in all_14.messages[0].text
            assert dukat_outside not in all_14.stream.card_ids
            # кнопки [🏢 дукат] [🏢 цт] стоят одной строкой в telegram сразу после «показать ещё 4»
            rows = keyboard(all_14.messages[-1]).inline_keyboard
            assert [b.text for b in rows[0]] == ["показать ещё 4"]
            assert [b.text for b in rows[1]] == ["🏢 дукат", "🏢 цт"]

            # 1) нажали «🏢 дукат» -> ровно 6 находок, включая dukat_outside и moved_id (хранится в цт!)
            dukat_action = key(all_14, "🏢 дукат")
            only_dukat = await user.send(action=dukat_action)
            assert only_dukat.stream is not None
            assert set(only_dukat.stream.card_ids) == set(dukat_ids)
            assert len(only_dukat.stream.card_ids) == 6
            assert dukat_outside in only_dukat.stream.card_ids
            assert moved_id in only_dukat.stream.card_ids
            assert "найдено 6 находок" in only_dukat.messages[0].text
            assert "дукат" in only_dukat.messages[0].text
            assert not any(b.caption.startswith("показать ещё") for b in only_dukat.buttons)
            dukat_rows = keyboard(only_dukat.messages[-1]).inline_keyboard
            assert [b.text for b in dukat_rows[0]] == ["🏢 цт", "все корпуса"]
            assert any(b.caption == "🔔 подписаться" for b in only_dukat.buttons)
            assert any(b.caption == "выложить ищу" for b in only_dukat.buttons)

            # повторное нажатие той же старой кнопки «🏢 дукат» не присылает вторую копию выдачи
            dup_dukat = await user.send(action=dukat_action)
            assert not dup_dukat.messages and dup_dukat.new_message is True
            assert "уже применён" in dup_dukat.text

            # 2) нажали «🏢 цт» -> заменяет дукат на цт: ровно 5 находок (moved_id туда не попал!)
            only_ct = await user.send(action=key(only_dukat, "🏢 цт"))
            assert only_ct.stream is not None
            assert set(only_ct.stream.card_ids) == set(ct_ids)
            assert moved_id not in only_ct.stream.card_ids
            assert "найдено 5 находок" in only_ct.messages[0].text
            assert "цт" in only_ct.messages[0].text
            ct_rows = keyboard(only_ct.messages[-1]).inline_keyboard
            assert [b.text for b in ct_rows[0]] == ["🏢 дукат", "все корпуса"]

            # 3) нажали «все корпуса» -> снова все 14 (10 + показать ещё 4), включая отель и неизвестные
            back_all = await user.send(action=key(only_ct, "все корпуса"))
            assert back_all.stream is not None
            assert "найдено 14 находок · показаны 1–10" in back_all.messages[0].text
            back_rest = await user.send(action=key(back_all, "показать ещё 4"))
            assert back_rest.stream is not None
            all_seen = set(back_all.stream.card_ids) | set(back_rest.stream.card_ids)
            assert all_seen == set(dukat_ids) | set(ct_ids) | set(other_ids)

            # 4) «все потеряшки» с пропажей на нескольких площадках (dukat,ct) сохраняет оба типа объявлений
            await author.send("ищу")
            emp_l = await author.send(f"сегодня {unique_word('портфель')}")
            await author.send(action=key(emp_l, "выложить ищу"))
            multi_lost = listing_id(await author.send("чёрный портфель"))
            await conn.execute(
                text(
                    "UPDATE listings SET features = jsonb_set(features, '{campuses}', '\"dukat,ct\"') "
                    "WHERE id=:id"
                ),
                {"id": multi_lost},
            )
            cat_all = await user.send("все потеряшки")
            cat_dukat = await user.send(action=key(cat_all, "🏢 дукат"))
            assert cat_dukat.stream is not None
            assert "все потеряшки · дукат · 7 объявлений" in cat_dukat.messages[0].text
            assert multi_lost in cat_dukat.stream.card_ids
            cat_ct = await user.send(action=key(cat_dukat, "🏢 цт"))
            assert cat_ct.stream is not None
            assert "все потеряшки · цт · 6 объявлений" in cat_ct.messages[0].text
            assert multi_lost in cat_ct.stream.card_ids
            assert any(b.caption == "🔎 поиск" for b in cat_ct.buttons)

            # 5) пустой результат после выбора корпуса -> новый экран с «🏢 дукат» и «все корпуса» -> сброс
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id=ANY(:ids)"),
                {"ids": [*ct_ids, multi_lost]},
            )
            s1 = await user.send("ищу")
            s2 = await user.send(action=key(s1, "🎧 техника"))
            start_no_ct = await user.send(action=key(s2, "за 3 дня"))
            empty_ct = await user.send(action=key(start_no_ct, "🏢 цт"))
            assert not empty_ct.messages and empty_ct.new_message is True
            assert "пока похожих находок нет" in empty_ct.text
            assert any(b.caption == "🏢 дукат" for b in empty_ct.buttons)
            if target == "telegram":
                bot_check = AsyncMock()
                await telegram.reply(
                    bot_check,
                    Event(
                        "telegram",
                        user.actor,
                        "101",
                        uuid4().hex,
                        action="b:000000000000:campus:ct",
                    ),
                    tg_update(callback=True, with_photo=False),
                    empty_ct,
                )
                bot_check.edit_message_text.assert_not_called()
                bot_check.send_message.assert_awaited_once()
            reset_from_empty = await user.send(action=key(empty_ct, "все корпуса"))
            assert reset_from_empty.stream is not None
            assert len(reset_from_empty.stream.card_ids) == 9  # 6 дукат + 3 прочие
        finally:
            await tx.rollback()

"""тесты кросспостинга новых публикаций («нашёл» и «ищу») в каналы time и telegram."""

import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters import time as time_adapter
from app.core.settings import Platform, Settings
from app.dialogs.menu import command
from app.domain.events import Event, Screen
from app.domain.storage import MOSCOW
from app.services.channels import (
    ChannelPostPayload,
    resolve_telegram_target,
)
from app.services.dispatch import dispatch
from app.services.notifications import PermanentDeliveryError, TransientDeliveryError
from app.services.photos import Photos
from app.workers.main import build_channel_sender, run_once
from tests.helpers import DIRECTIONS, key, listing_id
from tests.test_photos import MemoryStore, picture


class PhotoSession:
    def __init__(self, db: AsyncEngine, platform: Platform, actor: str, photos: Photos) -> None:
        self.db = db
        self.platform = platform
        self.actor = actor
        self.chat = "chat-" + actor
        self.photos = photos

    async def send(
        self, value: str = "", *, action: str = "", files: tuple[str, ...] = ()
    ) -> Screen:
        screen = await dispatch(
            self.db,
            Event(self.platform, self.actor, self.chat, uuid4().hex, value, action, files),
            self.photos,
        )
        assert screen
        return screen


async def _publish_found_with_photo(
    session: PhotoSession,
    *,
    category: str = "💧 термосы",
    description: str = "чёрный термос, B528",
    storage: str = "у меня",
    photo_file: str | None = "photo-1",
) -> Screen:
    s1 = await session.send("нашёл")
    s2 = await session.send(action=key(s1, category))
    await session.send(action=key(s2, "сегодня"))
    s4 = await session.send(description, files=(photo_file,) if photo_file else ())
    return await session.send(action=key(s4, storage))


async def _drain_queues(engine: AsyncEngine) -> None:
    """изолирует тест от необработанных outbox/channel_posts из предыдущих тестов в общей бд."""
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE outbox SET processed_at=now() WHERE processed_at IS NULL"))
        await conn.execute(
            text("UPDATE channel_posts SET status='cancelled' WHERE status='pending'")
        )


@pytest.mark.parametrize(("origin_platform", "other_platform"), DIRECTIONS)
async def test_found_and_lost_crosspost_both_platforms_with_photo_and_dedup(
    engine: AsyncEngine, origin_platform: Platform, other_platform: Platform
) -> None:
    await _drain_queues(engine)
    store = MemoryStore()
    img = picture("blue")
    photos = Photos(store, AsyncMock(return_value=img))

    # публикация находки с фото
    finder = PhotoSession(engine, origin_platform, uuid4().hex, photos)
    found_screen = await _publish_found_with_photo(
        finder,
        category="💧 термосы",
        description="чёрный термос, B528",
        storage="у меня",
        photo_file="f_crosspost",
    )
    found_id = listing_id(found_screen)

    # публикация поиска («ищу») с другой платформы
    seeker = PhotoSession(engine, other_platform, uuid4().hex, photos)
    s_l1 = await seeker.send("🔎 ищу")
    s_l2 = await seeker.send(action=key(s_l1, "🎒 сумки"))
    s_l3 = await seeker.send(action=key(s_l2, "сегодня"))
    await seeker.send(action=key(s_l3, "выложить ищу"))
    lost_screen = await seeker.send("синий рюкзак в коворкинге дуката")
    lost_id = listing_id(lost_screen)

    cfg = Settings(
        time_feed_channel="@test_feed_time",
        telegram_feed_channel="@test_feed_tg",
    )
    sent: list[tuple[Platform, str, ChannelPostPayload]] = []

    async def fake_channel_sender(
        platform: Platform, target: str, payload: ChannelPostPayload
    ) -> str:
        sent.append((platform, target, payload))
        return f"post_{platform}_{payload.listing_id}"

    async def noop_sender(platform: Platform, chat_id: str, screen: object) -> None:
        return None

    now = datetime.now(MOSCOW) + timedelta(seconds=5)
    cycle = await run_once(
        engine,
        noop_sender,
        cfg,
        now=now,
        run_maint=False,
        channel_sender=fake_channel_sender,
        photo_store=store,
        bot_usernames={"time": "cu_lost_bot", "telegram": "cu_lost_tg_bot"},
    )
    assert cycle.channel_posts.sent == 4

    by_key = {(p, payload.listing_id): (t, payload) for p, t, payload in sent}
    assert set(by_key) == {
        ("time", found_id),
        ("telegram", found_id),
        ("time", lost_id),
        ("telegram", lost_id),
    }

    targets: tuple[tuple[Platform, str], ...] = (
        ("time", "@test_feed_time"),
        ("telegram", "@test_feed_tg"),
    )
    for platform, target in targets:
        t_f, p_f = by_key[(platform, found_id)]
        assert t_f == target
        assert p_f.kind == "found"
        assert f"новая находка · №{found_id}" in p_f.text
        assert "чёрный термос" in p_f.text
        assert p_f.image is not None and len(p_f.image) > 100

        t_l, p_l = by_key[(platform, lost_id)]
        assert t_l == target
        assert p_l.kind == "lost"
        assert f"ищут вещь · №{lost_id}" in p_l.text
        assert "синий рюкзак" in p_l.text
        assert p_l.image is None

    assert "@cu_lost_bot" in by_key[("time", found_id)][1].text
    assert "@cu_lost_tg_bot" in by_key[("telegram", lost_id)][1].text

    # повторный запуск worker не создаёт дублей в каналах
    cycle2 = await run_once(
        engine,
        noop_sender,
        cfg,
        now=now + timedelta(seconds=10),
        run_maint=False,
        channel_sender=fake_channel_sender,
        photo_store=store,
    )
    assert cycle2.channel_posts.sent == 0
    assert len(sent) == 4


async def test_docs_channel_post_never_attaches_photo_or_private_details(
    engine: AsyncEngine,
) -> None:
    await _drain_queues(engine)
    store = MemoryStore()
    photos = Photos(store, AsyncMock(return_value=picture()))
    finder = PhotoSession(engine, "telegram", uuid4().hex, photos)
    screen = await _publish_found_with_photo(
        finder,
        category="🪪 документы",
        description="пропуск цу иванов 123456, B528",
        storage="у меня",
        photo_file=None,
    )
    lid = listing_id(screen)

    cfg = Settings(time_feed_channel="@test_feed_time", telegram_feed_channel="@test_feed_tg")
    sent: list[ChannelPostPayload] = []

    async def capture(platform: Platform, target: str, payload: ChannelPostPayload) -> str:
        sent.append(payload)
        return "ok"

    async def noop(platform: Platform, chat_id: str, scr: object) -> None:
        return None

    await run_once(
        engine,
        noop,
        cfg,
        now=datetime.now(MOSCOW) + timedelta(seconds=5),
        run_maint=False,
        channel_sender=capture,
        photo_store=store,
    )
    assert len(sent) == 2
    for payload in sent:
        assert payload.listing_id == lid
        assert payload.image is None
        assert "123456" not in payload.text
        assert "иванов" not in payload.text.casefold()
        assert "пропуск цу" in payload.text.casefold()


async def test_channel_post_cancellation_retry_isolation_and_dry_run(
    engine: AsyncEngine,
) -> None:
    await _drain_queues(engine)
    store = MemoryStore()
    photos = Photos(store, AsyncMock(return_value=picture()))
    finder = PhotoSession(engine, "time", uuid4().hex, photos)

    # 1. публикация, снятая до отправки воркером -> cancelled
    s1 = await _publish_found_with_photo(
        finder,
        category="💧 термосы",
        description="красный термос",
        storage="у меня",
        photo_file="f_cancel",
    )
    lid_cancel = listing_id(s1)
    s_rm = await finder.send(action=key(s1, "снять"))
    await finder.send(action=key(s_rm, "да, снять"))

    # 2. активная публикация: telegram временно падает 1 раз, time получает permanent error
    s2 = await _publish_found_with_photo(
        finder,
        category="🎧 техника",
        description="чёрный кабель usb-c",
        storage="у меня",
        photo_file="f_ok",
    )
    lid_ok = listing_id(s2)

    cfg = Settings(time_feed_channel="@bad_time", telegram_feed_channel="@ok_tg")
    attempts_tg = 0
    delivered: list[tuple[Platform, int]] = []

    async def flaky_sender(platform: Platform, target: str, payload: ChannelPostPayload) -> str:
        nonlocal attempts_tg
        if platform == "time":
            raise PermanentDeliveryError("HTTP404")
        attempts_tg += 1
        if attempts_tg == 1:
            raise TransientDeliveryError("TelegramNetworkError")
        delivered.append((platform, payload.listing_id))
        return "tg_msg_99"

    async def noop(platform: Platform, chat_id: str, scr: object) -> None:
        return None

    t0 = datetime.now(MOSCOW) + timedelta(seconds=5)
    c1 = await run_once(
        engine,
        noop,
        cfg,
        now=t0,
        run_maint=False,
        channel_sender=flaky_sender,
        photo_store=store,
    )
    assert c1.channel_posts.cancelled == 2
    assert c1.channel_posts.failed == 1
    assert c1.channel_posts.retried == 1
    assert c1.channel_posts.sent == 0

    c2 = await run_once(
        engine,
        noop,
        cfg,
        now=t0 + timedelta(minutes=5),
        run_maint=False,
        channel_sender=flaky_sender,
        photo_store=store,
    )
    assert c2.channel_posts.sent == 1
    assert delivered == [("telegram", lid_ok)]

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT listing_id, platform, status, external_post_id FROM channel_posts "
                    "WHERE listing_id IN (:a, :b)"
                ),
                {"a": lid_cancel, "b": lid_ok},
            )
        ).all()
    state = {
        (int(r.listing_id), str(r.platform)): (str(r.status), str(r.external_post_id)) for r in rows
    }
    assert state[(lid_cancel, "time")][0] == "cancelled"
    assert state[(lid_cancel, "telegram")][0] == "cancelled"
    assert state[(lid_ok, "time")][0] == "failed"
    assert state[(lid_ok, "telegram")] == ("sent", "tg_msg_99")

    # 3. dry_run_delivery=True не вызывает sender
    s3 = await _publish_found_with_photo(
        finder,
        category="👟 обувь",
        description="белые кроссовки 42",
        storage="у меня",
        photo_file="f_dry",
    )
    assert listing_id(s3) > 0
    called_dry = False

    async def forbidden_sender(platform: Platform, target: str, payload: ChannelPostPayload) -> str:
        nonlocal called_dry
        called_dry = True
        return "nope"

    dry_cfg = Settings(
        time_feed_channel="@test_time",
        telegram_feed_channel="@test_tg",
        dry_run_delivery=True,
    )
    c_dry = await run_once(
        engine,
        noop,
        dry_cfg,
        now=t0 + timedelta(minutes=10),
        run_maint=False,
        channel_sender=forbidden_sender,
        photo_store=store,
    )
    assert c_dry.channel_posts.sent == 2
    assert not called_dry


async def test_target_resolution_adapters_and_telegram_deeplink(engine: AsyncEngine) -> None:
    # 1. telegram target resolution: numeric, @username в user_accounts, публичный @канал
    tg_actor = str(900_000_000 + int(uuid4().int % 10_000_000))
    test_handle = f"testfeed_{uuid4().hex[:8]}"
    await dispatch(
        engine,
        Event("telegram", tg_actor, tg_actor, uuid4().hex, "меню", handle=test_handle),
    )
    async with engine.connect() as conn:
        assert await resolve_telegram_target(conn, "-1001234567890") == -1001234567890
        assert await resolve_telegram_target(conn, f"@{test_handle}") == int(tg_actor)
        assert await resolve_telegram_target(conn, "@public_cu_channel") == "@public_cu_channel"

    # 2. time target resolution (@username, team/channel, raw channel_id) + post_to_channel
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v4/")
        body = (
            json.loads(request.content.decode())
            if request.headers.get("content-type", "").startswith("application/json")
            and request.content
            else None
        )
        calls.append((request.method, path, body))
        if path == "users/me":
            return httpx.Response(
                200, json={"id": "bot_1", "username": "lost_time_bot", "is_bot": True}
            )
        if path == "users/username/test_student":
            return httpx.Response(200, json={"id": "usr_42"})
        if path == "channels/direct":
            assert body == ["bot_1", "usr_42"]
            return httpx.Response(200, json={"id": "dm_chan_42"})
        if path == "teams/name/cu-team/channels/name/lost-found":
            return httpx.Response(200, json={"id": "chan_cu_99"})
        if path == "files":
            return httpx.Response(200, json={"file_infos": [{"id": "file_abc"}]})
        if path == "posts":
            return httpx.Response(201, json={"id": "mm_post_77"})
        raise AssertionError(f"unexpected path: {path}")

    async with httpx.AsyncClient(
        base_url="https://time.cu.ru/api/v4/",
        transport=httpx.MockTransport(handler),
    ) as api:
        bot_id, bot_handle = await time_adapter.bot_profile(api)
        assert (bot_id, bot_handle) == ("bot_1", "lost_time_bot")
        assert await time_adapter.resolve_channel(api, "@test_student", bot_id) == "dm_chan_42"
        assert await time_adapter.resolve_channel(api, "cu-team/lost-found", bot_id) == "chan_cu_99"
        assert (
            await time_adapter.resolve_channel(api, "raw_chan_id_123", bot_id) == "raw_chan_id_123"
        )

        # 3. build_channel_sender: time + telegram (mocked Bot)
        tg_bot = AsyncMock()
        tg_bot.get_me = AsyncMock(return_value=type("Me", (), {"username": "lost_tg_bot"})())
        tg_bot.send_photo = AsyncMock(return_value=type("Msg", (), {"message_id": 555})())
        usernames: dict[Platform, str] = {}
        sender = build_channel_sender(engine, tg_bot, api, usernames)

        payload = ChannelPostPayload(
            listing_id=77,
            kind="found",
            text="**🟢 новая находка · №77 · термос**",
            image=picture(),
        )
        mm_id = await sender("time", "@test_student", payload)
        assert mm_id == "mm_post_77"
        assert any(
            m == "POST" and p == "posts" and b and b.get("file_ids") == ["file_abc"]
            for m, p, b in calls
        )

        tg_id = await sender("telegram", f"@{test_handle}", payload)
        assert tg_id == "555"
        tg_bot.send_photo.assert_awaited_once()
        args, kwargs = tg_bot.send_photo.call_args
        assert args[0] == int(tg_actor)
        markup = kwargs["reply_markup"]
        assert markup.inline_keyboard[0][0].url == "https://t.me/lost_tg_bot?start=item_77"

    # 4. deep-link /start item_<id> открывает карточку напрямую
    assert command("/start item_77", [], "home") == "open:77"
    store = MemoryStore()
    photos = Photos(store, AsyncMock(return_value=picture()))
    finder = PhotoSession(engine, "time", uuid4().hex, photos)
    pub = await _publish_found_with_photo(
        finder,
        category="💧 термосы",
        description="зелёный термос",
        storage="у меня",
        photo_file="f_deep",
    )
    lid = listing_id(pub)
    viewer = PhotoSession(engine, "telegram", uuid4().hex, photos)
    opened = await viewer.send(f"/start item_{lid}")
    assert f"№{lid}" in opened.text
    assert "зелёный термос" in opened.text
    assert opened.image is not None

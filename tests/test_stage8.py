"""проверки этапа 8: справочник цу, пропуска, жалобы, модерация, дубли, права и очистка данных."""

import re
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform, Settings
from app.domain.events import Event, Screen
from app.domain.storage import MOSCOW
from app.services.dispatch import dispatch
from app.services.guide import (
    BOOKS_URL,
    MAYAK_URL,
    MOS_CARD_URL,
    REGISTRY_URL,
    list_points,
    listing_movement_history,
    record_movement,
    update_point,
)
from app.services.moderation import (
    account_role,
    flag_duplicate_candidate,
    moderate_account,
    set_role,
)
from app.services.notifications import deliver_due, enqueue
from app.services.photos import Photos
from app.services.retention import purge_account_data, run_retention
from tests.helpers import DIRECTIONS, Session, key, listing_id, publish_found
from tests.test_photos import MemoryStore, picture, send


async def _account_id(engine: AsyncEngine, session: Session) -> int:
    async with engine.connect() as conn:
        aid = await conn.scalar(
            text("SELECT id FROM user_accounts WHERE external_id=:e AND platform=:p"),
            {"e": session.actor, "p": session.platform},
        )
        assert aid is not None
        return int(aid)


async def test_directory_points_4f_history_and_guides(engine: AsyncEngine) -> None:
    user = Session(engine, "time", uuid4().hex)
    admin = Session(engine, "telegram", uuid4().hex)
    await user.send("меню")
    await admin.send("меню")
    user_id = await _account_id(engine, user)
    admin_id = await _account_id(engine, admin)

    async with engine.begin() as conn:
        active_points = await list_points(conn, campus="dukat", only_active=True)
        assert all(p.code != "dukat_4f" for p in active_points)
        confirmed = await list_points(conn, only_confirmed=True)
        assert all(p.code != "dukat_4f" for p in confirmed)
        assert await update_point(conn, moderator_id=user_id, code="dukat_4f", active=True) is None
        assert await set_role(
            conn,
            admin_account_id=None,
            target_account_id=admin_id,
            new_role="admin",
            allow_bootstrap=True,
        )
        updated = await update_point(
            conn,
            moderator_id=admin_id,
            code="ct_reception",
            hours="08:00–22:00",
            verified_at=date(2026, 12, 27),
        )
        assert updated and updated.hours == "08:00–22:00"

    lid = listing_id(
        await publish_found(
            user,
            category="🎒 сумки",
            date_choice="сегодня",
            description="зелёный зонт, B528",
            storage="у меня",
        )
    )
    async with engine.begin() as conn:
        await record_movement(
            conn, listing_id=lid, actor_id=user_id, point_code="dukat_4f", note="архивная передача"
        )
        hist = await listing_movement_history(conn, lid)
        assert (
            len(hist) == 1
            and hist[0]["point_code"] == "dukat_4f"
            and hist[0]["point_active"] is False
        )

    guide = await user.send("где потеряшки?")
    for btn_label, expected_bits in (
        ("дукат", ("гашека", REGISTRY_URL, MAYAK_URL)),
        ("центральный телеграф", ("тверская", MAYAK_URL)),
        ("кампус-отель", ("понедельникам", "прачечная", MAYAK_URL)),
        ("спортзал и библиотека", ("администратора зала", BOOKS_URL, "F301", "library@cu.ru")),
        ("пропуск и карты", (MOS_CARD_URL, "банком", "пропуск")),
        ("реестр цу и «маяк»", (REGISTRY_URL, MAYAK_URL, "/mayak")),
    ):
        scr = await user.send(action=key(guide, btn_label))
        for bit in expected_bits:
            assert bit in scr.text
        assert "reception-campus" not in scr.text


async def test_lost_pass_and_docs_warning(engine: AsyncEngine) -> None:
    seeker = Session(engine, "telegram", uuid4().hex)
    finder = Session(engine, "time", uuid4().hex)

    lost_pass = await seeker.send("потерял пропуск")
    assert "заблокируй" in lost_pass.text and "@mayak_support" in lost_pass.text

    s1 = await finder.send("нашёл")
    s2 = await finder.send(action=key(s1, "🪪 документы"))
    assert "не присылай фото паспортов" in s2.text and "@mayak_support" in s2.text


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_moderation_hiding_security_and_duplicates(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    author = Session(engine, source, uuid4().hex)
    reader = Session(engine, target, uuid4().hex)
    mod = Session(engine, target, uuid4().hex)
    await author.send("меню")
    await reader.send("меню")
    await mod.send("меню")
    author_id = await _account_id(engine, author)
    reader_id = await _account_id(engine, reader)
    mod_id = await _account_id(engine, mod)

    async with engine.begin() as conn:
        assert not await set_role(
            conn, admin_account_id=reader_id, target_account_id=reader_id, new_role="admin"
        )
        assert await account_role(conn, reader_id) == "user"
    assert "только для уполномоченных" in (await reader.send(action="mod:queue:0")).text

    async with engine.begin() as conn:
        assert await set_role(
            conn,
            admin_account_id=None,
            target_account_id=mod_id,
            new_role="moderator",
            allow_bootstrap=True,
        )

    # автор публикует находку с фото
    store = MemoryStore()
    img = picture("red")
    photos = Photos(store, AsyncMock(return_value=img))
    ev = Event(
        source,
        author.actor,
        author.chat,
        uuid4().hex,
        "красный термос, B528",
        files=("f1",),
    )
    s_date = await dispatch(engine, ev, photos)
    assert s_date
    s_where = await send(engine, photos, ev, action=key(s_date, "сегодня"))
    posted = await send(engine, photos, ev, action=key(s_where, "у меня"))
    lid = listing_id(posted)

    reader_ev = Event(target, reader.actor, reader.chat, uuid4().hex)
    pub = await send(engine, photos, reader_ev, f"№{lid}")
    assert pub.image is not None
    photo_btn = f"view:{lid}:1:1"

    # жалоба «спам» -> модератор скрывает на обеих платформах
    rep_menu = await send(engine, photos, reader_ev, action=f"g:rep:listing:{lid}")
    rep_done = await send(engine, photos, reader_ev, action=key(rep_menu, "спам"))
    assert "принята" in rep_done.text
    rep_id = int(re.search(r"№(\d+)", rep_done.text).group(1))  # type: ignore[union-attr]

    queue = await mod.send(action="mod:queue:0")
    assert "очередь жалоб" in queue.text
    rep_card = await mod.send(action=f"mod:open:{rep_id}")
    assert f"№{lid}" in rep_card.text
    hid = await mod.send(action=key(rep_card, "скрыть объявление"))
    assert "скрыто на обеих платформах" in hid.text

    hidden_view = await send(engine, photos, reader_ev, f"№{lid}")
    assert (
        hidden_view.image is None
        and "скрыто" in hidden_view.text
        and "термос" not in hidden_view.text
    )
    stale_photo = await send(engine, photos, reader_ev, action=photo_btn)
    assert stale_photo.image is None and "термос" not in stale_photo.text
    assert "скрыто" in (await author.send(f"№{lid}")).text

    # жалоба на личные данные скрывает карточку сразу
    lid2 = listing_id(
        await publish_found(
            author,
            category="💧 термосы",
            date_choice="сегодня",
            description="чёрная кружка, B529",
            storage="у меня",
        )
    )
    rm2 = await reader.send(action=f"g:rep:listing:{lid2}")
    r2 = await reader.send(action=key(rm2, "чужие личные данные"))
    assert "временно скрыто" in r2.text
    assert "скрыто" in (await reader.send(f"№{lid2}")).text

    # ручной разбор дублей
    t1 = listing_id(
        await publish_found(
            author,
            category="💧 термосы",
            date_choice="сегодня",
            description="чёрный термос, F301",
            storage="у меня",
        )
    )
    t2 = listing_id(
        await publish_found(
            author,
            category="💧 термосы",
            date_choice="сегодня",
            description="чёрный термос, F302",
            storage="у меня",
        )
    )
    async with engine.begin() as conn:
        cand_id = await flag_duplicate_candidate(conn, t1, t2)
        assert cand_id is not None
    dups = await mod.send(action="mod:dups")
    assert f"№{t1}" in dups.text and f"№{t2}" in dups.text
    assert "связан" in (await mod.send(action=f"mod:merge:{cand_id}")).text
    redir = await reader.send(f"№{t2}")
    assert f"№{t1}" in redir.text and "объединено" in redir.text

    # блокировка аккаунта отменяет доставку и ответы
    async with engine.begin() as conn:
        await enqueue(
            conn,
            account_id=author_id,
            kind="reminder",
            dedup_key=f"ban-test:{uuid4().hex}",
            payload={"text": "не должно дойти"},
        )
        assert await moderate_account(
            conn, moderator_id=mod_id, target_account_id=author_id, block=True
        )
    assert (
        await dispatch(engine, Event(source, author.actor, "private", uuid4().hex, "меню")) is None
    )
    delivered: list[tuple[Platform, str, Screen]] = []

    async def cap(p: Platform, chat: str, screen: Screen) -> None:
        delivered.append((p, chat, screen))

    await deliver_due(engine, cap, now=datetime.now(MOSCOW) + timedelta(seconds=5))
    assert not any("не должно дойти" in x[2].text for x in delivered)


async def test_data_purge_and_retention_cleanup(engine: AsyncEngine) -> None:
    user = Session(engine, "telegram", uuid4().hex)
    lid = listing_id(
        await publish_found(
            user,
            category="🎒 сумки",
            date_choice="сегодня",
            description="синий шоппер, B528",
            storage="у меня",
        )
    )
    await user.send("нашёл белый зонт, F301")
    await user.send("меню")
    uid = await _account_id(engine, user)
    async with engine.begin() as conn:
        purged = await purge_account_data(conn, uid)
        assert purged >= 1
    assert "удалено" in (await user.send(f"№{lid}")).text

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE processed_events SET processed_at = now() - interval '40 days' "
                "WHERE event_id = (SELECT event_id FROM processed_events LIMIT 1)"
            )
        )
        rstats = await run_retention(conn, Settings(), now=datetime.now(MOSCOW))
        assert rstats.processed_events_deleted >= 1


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
@pytest.mark.parametrize(("category", "code"), [("🪪 документы", "docs"), ("📦 другое", "other")])
async def test_document_privacy_end_to_end_both_categories_and_directions(
    engine: AsyncEngine, source: Platform, target: Platform, category: str, code: str
) -> None:
    """номер пропуска, точная аудитория и фото не сохраняются и не утекают ни при какой категории."""
    from unittest.mock import AsyncMock

    from app.services.channels import ChannelPostPayload
    from app.services.photos import Photos
    from app.services.subscriptions import create_subscription
    from app.workers.main import run_once
    from tests.test_channel_posts import PhotoSession, _drain_queues, _publish_found_with_photo
    from tests.test_photos import MemoryStore, picture

    await _drain_queues(engine)
    store = MemoryStore()
    photos = Photos(store, AsyncMock(return_value=picture("gray")))
    author = PhotoSession(engine, source, uuid4().hex, photos)
    reader = PhotoSession(engine, target, uuid4().hex, photos)
    await reader.send("меню")
    async with engine.begin() as conn:
        reader_id = int(
            await conn.scalar(
                text("SELECT id FROM user_accounts WHERE external_id=:id"), {"id": reader.actor}
            )
            or 0
        )
        await create_subscription(conn, reader_id, {"category": code})

    post = await _publish_found_with_photo(
        author, category=category, description="пропуск цу макет 987654, B528"
    )
    lid = listing_id(post)

    # в самой бд и в s3 нет ни номера, ни аудитории, ни сохранённого фото документа
    async with engine.connect() as conn:
        row = (
            await conn.execute(text("SELECT title, place FROM listings WHERE id=:id"), {"id": lid})
        ).one()
        photo_cnt = await conn.scalar(
            text("SELECT count(*) FROM listing_photos WHERE listing_id=:id"), {"id": lid}
        )
    assert "987654" not in row.title and "B528" not in row.place
    assert photo_cnt == 0 and not store.objects

    card_screen = await reader.send(f"№{lid}")
    catalog_screen = await reader.send("все потеряшки")
    list_line = next(line for line in catalog_screen.text.splitlines() if f"№{lid}" in line)
    outputs: dict[str, Screen | ChannelPostPayload] = {
        "card": card_screen,
        "list": Screen(list_line),
    }

    async def notify(p: Platform, chat: str, scr: Screen) -> None:
        if chat == reader.chat and f"№{lid}" in scr.text:
            outputs["sub"] = scr

    async def feed(p: Platform, chat: str, payload: ChannelPostPayload) -> str:
        if payload.listing_id == lid:
            outputs[p] = payload
        return "ok"

    await run_once(
        engine,
        notify,
        Settings(time_feed_channel="@demo", telegram_feed_channel="@demo"),
        now=datetime.now(MOSCOW) + timedelta(seconds=5),
        run_maint=False,
        channel_sender=feed,
        photo_store=store,
    )
    assert set(outputs) == {"card", "list", "sub", "time", "telegram"}
    for out in outputs.values():
        assert "987654" not in out.text
        assert "B528" not in out.text
        assert out.image is None

    # фото с подписью документа с главного экрана и схема «сначала фото, потом текст» тоже очищают снимок
    s_home = await author.send("пропуск цу макет 987654, B528", files=("pass_home",))
    assert "987654" not in s_home.text and not store.objects
    await author.send("меню")
    s1 = await author.send("нашёл")
    s2 = await author.send(action=key(s1, "📦 другое"))
    await author.send(action=key(s2, "сегодня"))
    await author.send("", files=("pass_first",))
    s_after = await author.send("пропуск цу макет 987654, B528")
    assert s_after.step.startswith("fwhere:")
    assert not store.objects
    await author.send("меню")


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
@pytest.mark.parametrize("stage", ["publication", "move"])
async def test_document_custom_desk_detail_sanitized(
    engine: AsyncEngine, source: Platform, target: Platform, stage: str
) -> None:
    """свободный текст в «сотруднику» при публикации и смене хранения не сохраняет номер и аудиторию."""
    from unittest.mock import AsyncMock

    from app.services.channels import ChannelPostPayload
    from app.services.photos import Photos
    from app.workers.main import run_once
    from tests.test_channel_posts import PhotoSession, _drain_queues
    from tests.test_photos import MemoryStore, picture

    await _drain_queues(engine)
    store = MemoryStore()
    photos = Photos(store, AsyncMock(return_value=picture("gray")))
    author = PhotoSession(engine, source, uuid4().hex, photos)
    reader = PhotoSession(engine, target, uuid4().hex, photos)

    s1 = await author.send("нашёл")
    s2 = await author.send(action=key(s1, "🪪 документы"))
    await author.send(action=key(s2, "сегодня"))
    s4 = await author.send("пропуск цу")
    if stage == "move":
        s4 = await author.send(action=key(s4, "у меня"))
        s4 = await author.send(action=key(s4, "где вещь"))
    await author.send(action=key(s4, "сотруднику"))
    post = await author.send("охрана, пропуск 987654, B528")
    lid = listing_id(post)

    card_screen = await reader.send(f"№{lid}")
    outputs = {"card": card_screen.text}

    async def notify(p: Platform, chat: str, scr: Screen) -> None:
        return None

    async def feed(p: Platform, chat: str, payload: ChannelPostPayload) -> str:
        if payload.listing_id == lid:
            outputs[p] = payload.text
        return "ok"

    await run_once(
        engine,
        notify,
        Settings(time_feed_channel="@demo", telegram_feed_channel="@demo"),
        now=datetime.now(MOSCOW) + timedelta(seconds=5),
        run_maint=False,
        channel_sender=feed,
        photo_store=store,
    )
    async with engine.connect() as conn:
        outputs["db"] = str(
            await conn.scalar(
                text("SELECT storage_info::text FROM listings WHERE id=:id"), {"id": lid}
            )
        )
    if stage == "publication":
        assert {"telegram", "time"} <= outputs.keys()
    for text_val in outputs.values():
        assert "987654" not in text_val
        assert "B528" not in text_val
    assert "охране" in card_screen.text


async def test_album_second_document_caption_never_leaks_photo(engine: AsyncEngine) -> None:
    """второе фото альбома с подписью документа не попадает в карточку и s3."""
    from unittest.mock import AsyncMock

    from app.domain.photos import prepare
    from app.services.photos import Photos
    from tests.test_channel_posts import PhotoSession
    from tests.test_photos import MemoryStore, picture

    imgs = {"thermos": picture("blue"), "pass": picture("red")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))
    author = PhotoSession(engine, "telegram", uuid4().hex, photos)
    reader = PhotoSession(engine, "time", uuid4().hex, photos)

    # случай 1: первое фото — термос с подписью, второе — пропуск с подписью
    album1 = uuid4().hex
    first = await dispatch(
        engine,
        Event(
            "telegram",
            author.actor,
            author.chat,
            uuid4().hex,
            "термос, F301",
            files=("thermos",),
            album=album1,
            interactive=True,
        ),
        photos,
    )
    assert first is not None
    second = await dispatch(
        engine,
        Event(
            "telegram",
            author.actor,
            author.chat,
            uuid4().hex,
            "пропуск цу макет 987654, B528",
            files=("pass",),
            album=album1,
            interactive=True,
        ),
        photos,
    )
    where = await author.send(action=key(second or first, "сегодня"))
    post = await author.send(action=key(where, "у меня"))
    card_screen = await reader.send(f"№{listing_id(post)}")
    assert not any(b.action.startswith("view:") for b in card_screen.buttons)
    assert card_screen.image != prepare(imgs["pass"]).full
    assert card_screen.image == prepare(imgs["thermos"]).full

    # случай 2: первое фото без подписи, второе с подписью пропуска -> весь альбом очищается от фото
    store2 = MemoryStore()
    photos2 = Photos(store2, AsyncMock(side_effect=lambda ref: imgs[ref]))
    author2 = PhotoSession(engine, "telegram", uuid4().hex, photos2)
    album2 = uuid4().hex
    p1 = await dispatch(
        engine,
        Event(
            "telegram",
            author2.actor,
            author2.chat,
            uuid4().hex,
            "",
            files=("pass",),
            album=album2,
            interactive=True,
        ),
        photos2,
    )
    assert p1 is not None
    p2 = await dispatch(
        engine,
        Event(
            "telegram",
            author2.actor,
            author2.chat,
            uuid4().hex,
            "пропуск цу макет 987654, B528",
            files=("pass",),
            album=album2,
            interactive=True,
        ),
        photos2,
    )
    assert p2 is not None and not store2.objects
    await author2.send("меню")

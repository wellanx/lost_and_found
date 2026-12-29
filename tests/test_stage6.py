"""проверки этапа 6: 1-клик подписки, фоновый worker, повторы, тихие часы, сводка и напоминания."""

from datetime import date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform, Settings
from app.domain.events import Screen
from app.domain.storage import MOSCOW
from app.services.notifications import (
    PermanentDeliveryError,
    TransientDeliveryError,
    UnknownDeliveryError,
    deliver_due,
    enqueue,
    failed_deliveries,
)
from app.services.profile import update_settings
from app.services.reminders import run_maintenance
from app.workers.main import run_once
from tests.helpers import DIRECTIONS, Session, key, listing_id, publish_found, unique_word


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_subscription_offline_worker_and_freshness(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    seeker = Session(engine, target, uuid4().hex)
    finder = Session(engine, source, uuid4().hex)

    # 1. пустой поиск -> 1-клик подписка
    tag = unique_word("термос")
    await seeker.send("ищу")
    empty = await seeker.send(f"{tag} в дукате")
    sub_screen = await seeker.send(action=key(empty, "🔔 подписаться"))
    assert "подписка включена" in sub_screen.text

    # подписка видна в «мои вещи» -> «подписки · 1»
    mine = await seeker.send("мои вещи")
    assert any(b.action == "s:list:0" for b in mine.buttons)

    # 2. worker выключен; нашедший публикует термос в другом боте
    posted = await publish_found(
        finder,
        category="💧 термосы",
        date_choice="сегодня",
        description=f"чёрный {tag}, B528",
        storage="у меня",
    )
    lid = listing_id(posted)

    # до запуска worker карточка уже доступна в другом боте
    assert tag in (await seeker.send(f"№{lid}")).text

    # 3. запуск worker -> ровно одно уведомление с причиной совпадения
    sent: list[tuple[Platform, str, Screen]] = []

    async def fake_sender(p: Platform, chat: str, screen: Screen) -> None:
        sent.append((p, chat, screen))

    now = datetime.now(MOSCOW) + timedelta(seconds=5)
    cycle = await run_once(engine, fake_sender, Settings(), now=now, run_maint=False)
    assert cycle.delivery.sent >= 1
    mine_notifs = [
        s for s in sent if s[1] == seeker.chat and f"№{lid}" in s[2].text and s[0] == target
    ]
    assert len(mine_notifs) == 1
    assert "совпали" in mine_notifs[0][2].text

    # 4. смена места хранения не шлёт дубль совпадения
    mv = await finder.send(action=key(posted, "где вещь"))
    mv_desk = await finder.send(action=key(mv, "сотруднику"))
    await finder.send(action=key(mv_desk, "ресепшен"))
    sent.clear()
    await run_once(engine, fake_sender, Settings(), now=now, run_maint=False)
    assert not [s for s in sent if s[1] == seeker.chat and f"№{lid}" in s[2].text]

    # 5. «не моё» скрывает совпадение, но подписка продолжает работать
    dismissed = await seeker.send(action=key(mine_notifs[0][2], "не моё"))
    assert "подписка продолжает работать" in dismissed.text

    # 6. снятая до запуска worker вещь не рассылается
    posted2 = await publish_found(
        finder,
        category="💧 термосы",
        date_choice="сегодня",
        description=f"чёрный {tag}, B529",
        storage="у меня",
    )
    lid2 = listing_id(posted2)
    rem = await finder.send(action=key(posted2, "снять"))
    await finder.send(action=key(rem, "да, снять"))
    sent.clear()
    await run_once(engine, fake_sender, Settings(), now=now, run_maint=False)
    assert not [s for s in sent if s[1] == seeker.chat and f"№{lid2}" in s[2].text]


async def test_delivery_errors_classification(engine: AsyncEngine) -> None:
    seeker = Session(engine, "telegram", uuid4().hex)
    finder = Session(engine, "time", uuid4().hex)
    tag = unique_word("зонт")
    await seeker.send("ищу")
    empty = await seeker.send(tag)
    await seeker.send(action=key(empty, "🔔 подписаться"))

    posted = await publish_found(
        finder,
        category="🎒 сумки",
        date_choice="сегодня",
        description=f"{tag}, F302",
        storage="у меня",
    )
    lid = listing_id(posted)

    delivered: list[tuple[Platform, str, Screen]] = []
    mode = {"behavior": "transient"}

    async def flaky_sender(p: Platform, chat: str, screen: Screen) -> None:
        if mode["behavior"] == "transient":
            raise TransientDeliveryError("429")
        if mode["behavior"] == "permanent":
            raise PermanentDeliveryError("blocked")
        if mode["behavior"] == "unknown":
            raise UnknownDeliveryError("timeout after send")
        delivered.append((p, chat, screen))

    t0 = datetime.now(MOSCOW) + timedelta(seconds=5)
    c1 = await run_once(engine, flaky_sender, Settings(), now=t0, run_maint=False)
    assert c1.delivery.retried >= 1 and not delivered

    mode["behavior"] = "ok"
    t1 = t0 + timedelta(minutes=10)
    await run_once(engine, flaky_sender, Settings(), now=t1, run_maint=False)
    assert any(f"№{lid}" in s[2].text for s in delivered)

    async with engine.begin() as conn:
        owner_id = int(
            await conn.scalar(
                text("SELECT id FROM user_accounts WHERE external_id=:e AND platform='telegram'"),
                {"e": seeker.actor},
            )
            or 0
        )
        await enqueue(
            conn,
            account_id=owner_id,
            kind="reminder",
            dedup_key=f"perm:{uuid4().hex}",
            payload={"text": "test perm"},
            next_attempt_at=t1,
        )
    mode["behavior"] = "permanent"
    assert (await deliver_due(engine, flaky_sender, now=t1)).failed >= 1

    async with engine.begin() as conn:
        await enqueue(
            conn,
            account_id=owner_id,
            kind="reminder",
            dedup_key=f"unk:{uuid4().hex}",
            payload={"text": "test unk"},
            next_attempt_at=t1,
        )
    mode["behavior"] = "unknown"
    assert (await deliver_due(engine, flaky_sender, now=t1)).unknown >= 1

    async with engine.connect() as conn:
        kinds = {e["error_kind"] for e in await failed_deliveries(conn)}
        assert "permanent" in kinds and "unknown" in kinds


async def test_quiet_hours_daily_digest_and_reminders(engine: AsyncEngine) -> None:
    seeker = Session(engine, "telegram", uuid4().hex)
    finder = Session(engine, "time", uuid4().hex)

    # подписка + включаем тихие часы и дневную сводку на уровне аккаунта
    tag = unique_word("зонт")
    await seeker.send("ищу")
    empty = await seeker.send(f"{tag} в дукате")
    await seeker.send(action=key(empty, "🔔 подписаться"))
    async with engine.begin() as conn:
        sid = int(
            await conn.scalar(
                text("SELECT id FROM user_accounts WHERE external_id=:e AND platform='telegram'"),
                {"e": seeker.actor},
            )
            or 0
        )
        await update_settings(conn, sid, notify_matches="daily", quiet_hours=(23, 8))

    posted = await publish_found(
        finder,
        category="🎒 сумки",
        date_choice="сегодня",
        description=f"{tag}, B528",
        storage="у меня",
    )
    lid = listing_id(posted)

    sent: list[tuple[Platform, str, Screen]] = []

    async def capture(p: Platform, chat: str, screen: Screen) -> None:
        sent.append((p, chat, screen))

    tomorrow = datetime.now(MOSCOW).date() + timedelta(days=1)
    night = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 1, 0, tzinfo=MOSCOW)
    await run_once(engine, capture, Settings(), now=night, run_maint=False)
    assert not [x for x in sent if x[1] == seeker.chat and f"№{lid}" in x[2].text]

    evening = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 19, 5, tzinfo=MOSCOW)
    await run_once(engine, capture, Settings(), now=evening, run_maint=False)
    assert any(
        x[1] == seeker.chat and "дневная сводка" in x[2].text and f"№{lid}" in x[2].text
        for x in sent
    )

    # незавершённая форма (если закрыли приложение, не нажав «в меню»), «оставил на месте», обычная запись и запись ЦУ
    here_id = listing_id(
        await publish_found(
            finder,
            category="🧥 одежда",
            date_choice="сегодня",
            description="серая шапка, F302",
            storage="на месте",
            storage_detail="там же",
        )
    )
    reg_id = listing_id(
        await publish_found(
            finder,
            category="🧥 одежда",
            date_choice="сегодня",
            description="жёлтая шапка, F303",
            storage="у меня",
        )
    )
    cu_id = listing_id(
        await publish_found(
            finder,
            category="🧥 одежда",
            date_choice="сегодня",
            description="белая шапка, F304",
            storage="у меня",
        )
    )
    # бросаем форму посреди ввода (не нажимая «в меню») — напоминаний о черновиках быть не должно!
    await finder.send("нашёл синяя бутылка, F301")

    async with engine.begin() as conn:
        await conn.execute(
            text("""
            UPDATE drafts SET updated_at = :t
            WHERE author_id = (SELECT id FROM user_accounts WHERE external_id=:e AND platform='time')
              AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=drafts.id)
        """),
            {"t": evening - timedelta(minutes=30), "e": finder.actor},
        )
        await conn.execute(
            text("UPDATE listings SET refreshed_at = :t WHERE id = :id"),
            {"t": evening - timedelta(hours=3), "id": here_id},
        )
        await conn.execute(
            text("UPDATE listings SET refreshed_at = :t WHERE id = :id"),
            {"t": evening - timedelta(days=15), "id": reg_id},
        )
        await conn.execute(
            text(
                "UPDATE listings SET refreshed_at = :t, inventoried_on = :inv, staff_confirmed = true WHERE id = :id"
            ),
            {"t": evening - timedelta(days=40), "inv": date(2026, 6, 21), "id": cu_id},
        )
        stats1 = await run_maintenance(conn, Settings(), now=evening)
        assert stats1.drafts_reminded == 0
        assert stats1.here_reminded >= 1
        assert stats1.listings_reminded >= 1
        assert (
            await conn.scalar(text("SELECT status FROM listings WHERE id=:id"), {"id": cu_id})
            == "active"
        )

        later = evening + timedelta(days=10)
        stats2 = await run_maintenance(conn, Settings(), now=later)
        assert (
            stats2.drafts_expired >= 1
            and stats2.here_archived >= 1
            and stats2.listings_archived >= 1
        )
        assert (
            await conn.scalar(text("SELECT status FROM listings WHERE id=:id"), {"id": here_id})
            == "archived"
        )
        assert (
            await conn.scalar(text("SELECT status FROM listings WHERE id=:id"), {"id": reg_id})
            == "archived"
        )
        assert (
            await conn.scalar(text("SELECT status FROM listings WHERE id=:id"), {"id": cu_id})
            == "active"
        )

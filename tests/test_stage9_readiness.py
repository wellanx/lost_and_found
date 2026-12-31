"""проверки этапа 9: мониторинг, kill-switches, отказоустойчивость, бэкап/восстановление и 3 задания."""

import os
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.api.main import create_app
from app.backup import export_snapshot, restore_snapshot
from app.core.settings import Platform, Settings
from app.domain.events import Event, Screen
from app.domain.photos import prepare
from app.domain.storage import MOSCOW
from app.run import handle
from app.services.dispatch import dispatch
from app.services.notifications import TransientDeliveryError
from app.services.ops import (
    collect_health,
    emergency_hide_photo,
    record_heartbeat,
    set_flag,
)
from app.services.photos import Photos
from app.workers.main import run_once
from tests.helpers import Session, key, listing_id, publish_found, unique_word
from tests.samples import samples
from tests.test_photos import MemoryStore, picture, send


async def test_monitoring_status_endpoint_and_kill_switches(engine: AsyncEngine) -> None:
    author = Session(engine, "time", uuid4().hex)
    reader = Session(engine, "telegram", uuid4().hex)
    await author.send("меню")
    await reader.send("меню")

    async with engine.begin() as conn:
        await record_heartbeat(conn, "telegram", status="ok")
        await record_heartbeat(conn, "time", status="ok")
        await record_heartbeat(conn, "worker", status="ok")
        report = await collect_health(conn)
        assert report.db_ok and report.disk_free_gb > 0 and "worker" in report.heartbeats

    settings = Settings(metrics_token=SecretStr("secret-metrics-token-12345"))
    app = create_app(settings, engine)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test.invalid"
    ) as client:
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/status")).status_code == 403
        ok_resp = await client.get(
            "/status", headers={"X-Metrics-Token": "secret-metrics-token-12345"}
        )
        assert ok_resp.status_code == 200
        body = ok_resp.json()
        assert body["db_ok"] is True and "heartbeats" in body

    # пауза публикаций блокирует шаг 4, но каталог остаётся доступен для чтения
    s1 = await author.send("нашёл")
    s2 = await author.send(action=key(s1, "💧 термосы"))
    await author.send(action=key(s2, "сегодня"))
    s4 = await author.send("красный термос, B528", files=("pic1",))
    pub_action = key(s4, "у меня")
    async with engine.begin() as conn:
        await set_flag(conn, "pause_publications", True, "инцидент")
    try:
        paused = await author.send(action=pub_action)
        assert "приостановлена" in paused.text
        assert "все потеряшки" in (await reader.send("меню")).numbered()
        await reader.send("все потеряшки")
    finally:
        async with engine.begin() as conn:
            await set_flag(conn, "pause_publications", False)

    posted = await author.send(action=pub_action)
    assert "готово" in posted.text

    # пауза рассылки
    async with engine.begin() as conn:
        await set_flag(conn, "pause_notifications", True, "пауза рассылки")
    try:
        delivered: list[object] = []

        async def noop(p: Platform, chat: str, screen: Screen) -> None:
            delivered.append((p, chat, screen))

        cyc = await run_once(
            engine, noop, Settings(), now=datetime.now(MOSCOW) + timedelta(seconds=5)
        )
        assert cyc.paused is True and not delivered
    finally:
        async with engine.begin() as conn:
            await set_flag(conn, "pause_notifications", False)

    # аварийное скрытие фото
    store = MemoryStore()
    img = picture("green")
    photos = Photos(store, AsyncMock(return_value=img))
    ev = Event(
        "time",
        author.actor,
        author.chat,
        uuid4().hex,
        "зелёный термос, F301",
        files=("p1",),
    )
    sd = await dispatch(engine, ev, photos)
    assert sd
    sw = await send(engine, photos, ev, action=key(sd, "сегодня"))
    pub = await send(engine, photos, ev, action=key(sw, "у меня"))
    lid = listing_id(pub)
    async with engine.begin() as conn:
        obj_key = await conn.scalar(
            text("SELECT object_key FROM listing_photos WHERE listing_id=:id"), {"id": lid}
        )
        assert obj_key
        assert await emergency_hide_photo(conn, str(obj_key))
        queued = await conn.scalar(
            text("SELECT true FROM photo_cleanup WHERE object_key=:k"), {"k": obj_key}
        )
        assert queued is True
    r_ev = Event("telegram", reader.actor, reader.chat, uuid4().hex)
    card_after = await send(engine, photos, r_ev, f"№{lid}")
    assert card_after.image is None and "фото ·" not in card_after.numbered()


async def test_platform_and_db_outage_resilience(engine: AsyncEngine) -> None:
    tg_user = Session(engine, "telegram", uuid4().hex)
    time_user = Session(engine, "time", uuid4().hex)
    tag = unique_word("зонт")
    await time_user.send("ищу")
    empty = await time_user.send(f"{tag} в дукате")
    await time_user.send(action=key(empty, "🔔 подписаться"))

    lid = listing_id(
        await publish_found(
            tg_user,
            category="🎒 сумки",
            date_choice="сегодня",
            description=f"{tag}, B528",
            storage="у меня",
        )
    )

    time_up = {"ok": False}
    sent: list[tuple[Platform, str, Screen]] = []

    async def selective_sender(p: Platform, chat: str, screen: Screen) -> None:
        if p == "time" and not time_up["ok"]:
            raise TransientDeliveryError("time outage")
        sent.append((p, chat, screen))

    t0 = datetime.now(MOSCOW) + timedelta(seconds=5)
    c1 = await run_once(engine, selective_sender, Settings(), now=t0, run_maint=False)
    assert c1.delivery.retried >= 1
    assert not any(x[1] == time_user.chat for x in sent)

    time_up["ok"] = True
    await run_once(
        engine, selective_sender, Settings(), now=t0 + timedelta(minutes=10), run_maint=False
    )
    assert any(x[1] == time_user.chat and f"№{lid}" in x[2].text for x in sent)

    broken_engine = create_async_engine("postgresql+asyncpg://lost@127.0.0.1:1/bad_test")
    try:
        err_screen = await handle(broken_engine, Event("telegram", "u1", "c1", "k1", "меню"))
        assert err_screen and "не удалось проверить" in err_screen.text
    finally:
        await broken_engine.dispose()


async def test_backup_and_restore_in_clean_database_without_sending(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    img = picture("blue")
    restore_url = os.environ.get("RESTORE_TEST_DATABASE_URL")
    if not restore_url:
        host_dir = Path(os.getcwd()) / ".local" / "data"
        if not (host_dir / ".s.PGSQL.55433").exists():
            pytest.skip("restore59_test не настроена")
        restore_url = f"postgresql+asyncpg://lost@/restore59_test?host={host_dir}&port=55433"
    restore_engine = create_async_engine(restore_url, hide_parameters=True)
    try:
        async with restore_engine.connect() as conn:
            has_listings = await conn.scalar(
                text("SELECT to_regclass('public.listings') IS NOT NULL")
            )
        if not has_listings:
            pytest.skip("restore59_test ещё не мигрирована")

        async with restore_engine.begin() as conn:
            await conn.execute(text("TRUNCATE users RESTART IDENTITY CASCADE"))
        store_a = MemoryStore()
        photos_a = Photos(store_a, AsyncMock(return_value=img))
        ev_a = Event(
            "time", uuid4().hex, "chat-a", uuid4().hex, "синий термос, B528", files=("f1",)
        )
        sd_a = await dispatch(restore_engine, ev_a, photos_a)
        assert sd_a
        sw_a = await send(restore_engine, photos_a, ev_a, action=key(sd_a, "сегодня"))
        pub_a = await send(restore_engine, photos_a, ev_a, action=key(sw_a, "у меня"))
        id_a = listing_id(pub_a)

        snap_dir = tmp_path / "snapshot"
        exported = await export_snapshot(restore_engine, store_a, snap_dir)
        assert exported["listings"] == 1 and exported["photos_files"] == 1

        store_b = MemoryStore()
        restored = await restore_snapshot(restore_engine, store_b, snap_dir)
        assert restored["listings"] == 1 and restored["photos_files"] == 1

        reader_b = Event("telegram", uuid4().hex, "chat-b", uuid4().hex)
        photos_b = Photos(store_b, AsyncMock(side_effect=AssertionError))
        card_b = await send(restore_engine, photos_b, reader_b, f"№{id_a}")
        assert "синий термос" in card_b.text and "B528" in card_b.text
        assert card_b.image == prepare(img).full

        outbound: list[object] = []

        async def fail_if_called(p: Platform, chat: str, screen: Screen) -> None:
            outbound.append((p, chat, screen))
            raise AssertionError("реальная отправка запрещена в dry-run")

        await run_once(
            restore_engine,
            fail_if_called,
            Settings(dry_run_delivery=True),
            now=datetime.now(MOSCOW) + timedelta(seconds=5),
        )
        assert not outbound
    finally:
        await restore_engine.dispose()


async def test_three_student_usability_scenarios_minimalist(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    """автопрогон трёх заданий 9.7 в минималистичном UX (4 шага находки, 2 шага поиска, 1 клик отклика)."""
    samples(tmp_path)

    # задание 1: зарядка у сотрудника (4 шага -> сразу опубликовано)
    s1 = Session(engine, "telegram", uuid4().hex)
    p1 = await publish_found(
        s1,
        category="🎧 техника",
        date_choice="сегодня",
        description="белая зарядка, F301",
        storage="сотруднику",
        storage_detail="ресепшен",
    )
    assert "готово" in p1.text and "ресепшен" in p1.text

    # задание 2: пропуск -> инструкция блокировки и текстовое предупреждение при добавлении
    s2 = Session(engine, "time", uuid4().hex)
    blk = await s2.send("потерял пропуск")
    assert "заблокируй" in blk.text and "@mayak_support" in blk.text
    d1 = await s2.send("нашёл")
    d2 = await s2.send(action=key(d1, "🪪 документы"))
    assert "не присылай фото паспортов" in d2.text

    # задание 3: чёрный термос -> 2 шага поиска -> 1-клик отклик -> чат -> возврат
    seeker = Session(engine, "telegram", uuid4().hex)
    finder = Session(engine, "time", uuid4().hex)
    f_card = await publish_found(
        finder,
        category="💧 термосы",
        date_choice="сегодня",
        description="чёрный термос, B528",
        storage="у меня",
    )
    f_id = listing_id(f_card)
    l1 = await seeker.send("ищу")
    l2 = await seeker.send(action=key(l1, "💧 термосы"))
    res = await seeker.send(action=key(l2, "сегодня"))
    assert f"№{f_id}" in res.text
    card_msg = next(m for m in res.messages[1:-1] if f"№{f_id}" in m.text)
    claimed = await seeker.send(action=key(card_msg, "это моя вещь"))
    assert "отправлен нашедшему" in claimed.text
    async with engine.connect() as conn:
        crow = (
            await conn.execute(
                text("SELECT id, version FROM claims WHERE listing_id=:lid"), {"lid": f_id}
            )
        ).one()
    await finder.send(action=f"c:ok:{crow.id}:{crow.version}")
    await finder.send(action=f"c:ret:{crow.id}")
    await seeker.send(action=f"c:retok:{crow.id}")
    assert "возвращено" in (await seeker.send(f"№{f_id}")).text
    assert "возвращено" in (await finder.send(f"№{f_id}")).text


async def test_time_websocket_periodic_heartbeat_and_ping_disconnect(engine: AsyncEngine) -> None:
    """длительное соединение time периодически обновляет heartbeat и закрывается при потере pong."""
    import asyncio

    from app.run import _keep_time_heartbeat

    class FakeWS:
        def __init__(self) -> None:
            self.pings = 0
            self.closed = False

        async def ping(self) -> asyncio.Future[None]:
            self.pings += 1
            if self.pings >= 2:
                raise TimeoutError("pong lost")
            fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            fut.set_result(None)
            return fut

        async def close(self) -> None:
            self.closed = True

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO bot_heartbeats(service, status, last_seen_at, last_error) "
                "VALUES ('time', 'ok', now() - interval '15 minutes', '') "
                "ON CONFLICT (service) DO UPDATE SET last_seen_at = now() - interval '15 minutes'"
            )
        )

    ws = FakeWS()
    await _keep_time_heartbeat(ws, engine, interval=0.01)  # type: ignore[arg-type]
    assert ws.pings == 2
    assert ws.closed is True

    async with engine.connect() as conn:
        report = await collect_health(conn)
    assert report.heartbeats["time"]["status"] == "ok"
    assert float(str(report.heartbeats["time"]["age_sec"])) < 10.0

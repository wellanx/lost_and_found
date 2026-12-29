"""проверки задачи 4.12: просмотр только новых находок отдельно для каждого аккаунта."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.adapters import telegram, time
from app.core.settings import Platform
from app.domain.dates import format_day_label, moscow_today
from app.domain.events import Event, Screen
from app.services.browse import confirm_catalog_delivery, rollback_batch
from tests.helpers import DIRECTIONS, Session, key, listing_id, publish_found, unique_word
from tests.test_adapters import tg_update


class _Isolated:
    def __init__(self, conn: AsyncConnection) -> None:
        self.conn = conn

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncConnection]:
        async with self.conn.begin_nested():
            yield self.conn


async def _deliver(
    db: AsyncEngine,
    platform: Platform,
    actor: str,
    screen: Screen,
    *,
    fail_after_cards: int | None = None,
) -> list[int]:
    """проводит экран через реальный адаптер telegram/time с подтверждением доставки."""
    ev = Event(platform, actor, "101" if platform == "telegram" else "dm-1", uuid4().hex)
    delivered_recorded: list[int] = []

    async def on_delivered(ids: list[int], baseline: tuple[datetime, int] | None) -> None:
        delivered_recorded.extend(ids)
        await confirm_catalog_delivery(db, platform, actor, ids, baseline)

    async def on_fail(tok: str, undelivered: list[int], seq: int) -> None:
        await rollback_batch(db, platform, actor, tok, undelivered, seq)

    # считаем, сколько сообщений должно уйти до обрыва (учитывая заголовок и разделители дней)
    fail_call_index: int | None = None
    if fail_after_cards is not None and screen.messages:
        seen_cards = 0
        for idx, sub in enumerate(screen.messages):
            if sub.listing_id is not None:
                if seen_cards == fail_after_cards:
                    fail_call_index = idx
                    break
                seen_cards += 1

    calls = 0

    async def maybe_fail(*args: object, **kwargs: object) -> Mock:
        nonlocal calls
        if fail_call_index is not None and calls == fail_call_index:
            raise TimeoutError
        calls += 1
        return Mock()

    if platform == "telegram":
        bot = AsyncMock()
        bot.send_message.side_effect = maybe_fail
        bot.send_photo.side_effect = maybe_fail
        await telegram.reply(
            bot,
            ev,
            tg_update(callback=False, with_photo=False),
            screen,
            on_stream_failure=on_fail,
            on_stream_delivered=on_delivered,
        )
    else:
        api = AsyncMock()
        api.post.side_effect = maybe_fail
        await time.reply(
            api,
            ev,
            screen,
            buttons=None,
            on_stream_failure=on_fail,
            on_stream_delivered=on_delivered,
        )
    return delivered_recorded


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_412_first_visit_reentry_leave_search_edit_restore_and_backdated_found_on(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """первый вход, пустой каталог, повторный вход, выход без выбора, поиск «ищу», правки и дата находки."""
    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            reader = Session(db, target, uuid4().hex)

            # 0) первый вход при пустом каталоге запоминает момент показа пустого экрана (но только после доставки!)
            empty_reader = Session(db, target, uuid4().hex)
            old_archived = listing_id(
                await publish_found(author, description="старый архивный термос, B528")
            )
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id=:id"), {"id": old_archived}
            )
            emp_screen = await empty_reader.send("все потеряшки")
            assert not emp_screen.messages and emp_screen.seen_baseline is not None
            # до доставки граница не сохранена
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM catalog_seen_state s "
                        "JOIN user_accounts a ON a.id=s.account_id WHERE a.external_id=:e"
                    ),
                    {"e": empty_reader.actor},
                )
                == 0
            )
            await _deliver(db, target, empty_reader.actor, emp_screen)
            # восстановление старой архивной записи не делает её новой!
            await conn.execute(
                text("UPDATE listings SET status='active' WHERE id=:id"), {"id": old_archived}
            )
            after_restore = await empty_reader.send("все потеряшки")
            assert after_restore.step != "latest_choice" and after_restore.stream is not None
            # а новая публикация после пустого экрана даёт выбор с «1 находка»
            fresh_one = listing_id(await publish_found(author, description="свежий зонт, B528"))
            choice_one = await empty_reader.send("все потеряшки")
            assert choice_one.step == "latest_choice"
            assert "появилась 1 находка" in choice_one.text
            assert any(b.action == "latest:new" for b in choice_one.buttons)
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id=ANY(:ids)"),
                {"ids": [old_archived, fresh_one]},
            )

            # 1) первый вход в каталог с 14 объявлениями: сразу обычный каталог, 4 старых со 2-й страницы НЕ новинки
            initial_ids = [
                listing_id(await publish_found(author, description=f"начальная вещь {i}, B528"))
                for i in range(14)
            ]
            # резервирование порции НЕ считается доставкой
            first_visit = await reader.send("все потеряшки")
            assert first_visit.step != "latest_choice" and first_visit.stream is not None
            assert first_visit.stream.seen_baseline is not None
            # при обрыве первой порции на первом входе граница ещё не фиксируется
            with pytest.raises(TimeoutError):
                await _deliver(db, target, reader.actor, first_visit, fail_after_cards=3)
            still_first = await reader.send("все потеряшки")
            assert still_first.step != "latest_choice" and still_first.stream is not None
            assert still_first.stream.seen_baseline is not None
            # успешный показ первой порции фиксирует границу
            await _deliver(db, target, reader.actor, still_first)

            # повторный вход без новых находок -> сразу обычный каталог
            no_new = await reader.send("все потеряшки")
            assert no_new.step != "latest_choice" and no_new.stream is not None

            # правка описания, смена хранения и восстановление старой вещи НЕ делают её новой
            await conn.execute(
                text("UPDATE listings SET title='изменённая вещь', version=version+1 WHERE id=:id"),
                {"id": initial_ids[0]},
            )
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id=:id"), {"id": initial_ids[1]}
            )
            await conn.execute(
                text("UPDATE listings SET status='active' WHERE id=:id"), {"id": initial_ids[1]}
            )
            still_no_new = await reader.send("все потеряшки")
            assert still_no_new.step != "latest_choice"

            # 2) публикуем 5 новых находок (одна найдена 4 дня назад!) и 1 пропажу (не входит в «новые находки»)
            four_days_ago = moscow_today() - timedelta(days=4)
            s1 = await author.send("нашёл")
            await author.send(action=key(s1, "💧 термосы"))
            await author.send(four_days_ago.strftime("%d.%m.%Y"))
            s4 = await author.send("термос с понедельника, B528", files=("m",))
            backdated_new = listing_id(await author.send(action=key(s4, "у меня")))

            new_today = [
                listing_id(await publish_found(author, description=f"новая находка {i}, B528"))
                for i in range(4)
            ]
            # добавляем пропажу: она входит в «показать все», но НЕ в счётчик «новых находок»
            await author.send("ищу")
            emp_l = await author.send(f"сегодня {unique_word('шапка')}")
            await author.send(action=key(emp_l, "выложить ищу"))
            new_lost = listing_id(await author.send("синяя шапка, B528"))

            choice = await reader.send("все потеряшки")
            assert choice.step == "latest_choice"
            assert "появилось 5 находок" in choice.text
            assert any(b.label == "показать новые · 5" for b in choice.buttons)
            assert any(b.label == f"показать все · {14 + 5 + 1}" for b in choice.buttons)

            # открытие выбора, выход в меню и поиск через «ищу» НЕ сбрасывают счётчик!
            await reader.send("меню")
            l1 = await reader.send("ищу")
            l2 = await reader.send(action=key(l1, "все вещи"))
            search_res = await reader.send(action=key(l2, "не помню"))
            assert search_res.stream is not None and search_res.stream.track_seen is False
            await _deliver(db, target, reader.actor, search_res)
            choice_again = await reader.send("все потеряшки")
            assert (
                choice_again.step == "latest_choice" and "появилось 5 находок" in choice_again.text
            )

            # выбор «показать новые · 5» (в time без кнопок проверим и цифровой ввод «1»!)
            new_stream = (
                await reader.send("1")
                if target == "time"
                else await reader.send(action=key(choice_again, "показать новые · 5"))
            )
            assert new_stream.stream is not None
            assert set(new_stream.stream.card_ids) == {backdated_new, *new_today}
            assert new_lost not in new_stream.stream.card_ids
            # вещь, найденная 4 дня назад, остаётся в своей группе дня!
            dividers = [m.text for m in new_stream.messages[1:-1] if m.listing_id is None]
            assert f"**{format_day_label(four_days_ago)} · 1 находка**" in dividers
            await _deliver(db, target, reader.actor, new_stream)

            # после доставки всех 5 новых находок счётчик = 0 -> сразу обычный каталог
            after_seen = await reader.send("все потеряшки")
            assert after_seen.step != "latest_choice"
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_412_12_new_stop_after_10_mid_batch_failure_campus_same_ts_and_two_accounts(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """12 новых со стопом на 10-й, обрыв на 3-й, корпус, одинаковое published_at, снятие и два аккаунта."""
    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            acc_a = Session(db, target, uuid4().hex)
            acc_b = Session(db, source, uuid4().hex)

            # стартовая запись -> оба аккаунта проходят первый вход
            await publish_found(author, description="базовая вещь, B528")
            await _deliver(db, target, acc_a.actor, await acc_a.send("все потеряшки"))
            await _deliver(db, source, acc_b.actor, await acc_b.send("все потеряшки"))

            # 1) 12 новых находок с одинаковым published_at (внутри одной транзакции now() совпадает!)
            # 5 в дукате и 7 в цт
            dukat_new = [
                listing_id(await publish_found(author, description=f"новый дукат {i}, B50{i}"))
                for i in range(1, 6)
            ]
            ct_new = [
                listing_id(await publish_found(author, description=f"новый цт {i}, N30{i}"))
                for i in range(1, 8)
            ]

            c1 = await acc_a.send("все потеряшки")
            assert c1.step == "latest_choice" and "появилось 12 находок" in c1.text

            # 2) обрыв после 3-й карточки в «показать новые» -> убираются только 3 доставленные, остаётся 9!
            batch_fail = await acc_a.send(action=key(c1, "показать новые · 12"))
            assert batch_fail.stream is not None
            with pytest.raises(TimeoutError):
                await _deliver(db, target, acc_a.actor, batch_fail, fail_after_cards=3)

            c_after_3 = await acc_a.send("все потеряшки")
            assert c_after_3.step == "latest_choice" and "появилось 9 находок" in c_after_3.text

            # 3) на аккаунте B проверяем остановку после 10 из 12 -> остаётся 2; ещё +1 публикация -> станет 3;
            # снятие одной из оставшихся -> станет 2!
            cb1 = await acc_b.send("все потеряшки")
            assert cb1.step == "latest_choice" and "появилось 12 находок" in cb1.text
            b_batch1 = await acc_b.send(action=key(cb1, "показать новые · 12"))
            assert b_batch1.stream is not None and len(b_batch1.stream.card_ids) == 10
            await _deliver(db, source, acc_b.actor, b_batch1)
            # остановились после 10-й, не нажимаем «показать ещё 2»
            cb2 = await acc_b.send("все потеряшки")
            assert cb2.step == "latest_choice" and "появилось 2 находки" in cb2.text
            # во время просмотра опубликовали ещё одну -> стало 3
            extra_new = listing_id(
                await publish_found(author, description="внезапная находка, B599")
            )
            cb3 = await acc_b.send("все потеряшки")
            assert cb3.step == "latest_choice" and "появилось 3 находки" in cb3.text
            # сняли одну из непоказанных -> стало 2
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id=:id"), {"id": extra_new}
            )
            cb4 = await acc_b.send("все потеряшки")
            assert cb4.step == "latest_choice" and "появилось 2 находки" in cb4.text

            # 4) фильтр по корпусу сохраняет непоказанные находки других площадок!
            # добавим ещё 1 новый аккаунт C после базового состояния, чтобы все 5 дукат и 7 цт были новыми
            acc_c = Session(db, target, uuid4().hex)
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id=ANY(:ids)"),
                {"ids": [*dukat_new, *ct_new]},
            )
            await _deliver(db, target, acc_c.actor, await acc_c.send("все потеряшки"))
            await conn.execute(
                text("UPDATE listings SET status='active' WHERE id=ANY(:ids)"),
                {"ids": [*dukat_new, *ct_new]},
            )
            # создадим свежие 4 дукат и 4 цт после baseline acc_c
            c_dukat = [
                listing_id(await publish_found(author, description=f"дукат корпус {i}, B51{i}"))
                for i in range(1, 5)
            ]
            c_ct = [
                listing_id(await publish_found(author, description=f"цт корпус {i}, N31{i}"))
                for i in range(1, 5)
            ]
            # acc_c заходит в «показать все», но резервирует batch 1 из старых 10 (если бы они были) или
            # нажимает фильтр «📍 дукат» на пустой/первой выдаче — проверяем напрямую через «показать все» + «📍 дукат»:
            # добавим 10 старых вещей (помеченных раньше baseline acc_c, чтобы они заняли batch 1 «показать все»)
            old_ts = await conn.scalar(
                text(
                    "SELECT baseline_at - interval '1 hour' FROM catalog_seen_state s "
                    "JOIN user_accounts a ON a.id=s.account_id WHERE a.external_id=:e"
                ),
                {"e": acc_c.actor},
            )
            old_pad_ids = [
                listing_id(await publish_found(author, description=f"старый фон {i}, F301"))
                for i in range(10)
            ]
            await conn.execute(
                text("UPDATE listings SET found_on=found_on - 1 WHERE id=ANY(:ids)"),
                {"ids": [*c_dukat, *c_ct]},
            )
            await conn.execute(
                text("UPDATE listings SET published_at=:ts WHERE id=ANY(:ids)"),
                {"ts": old_ts, "ids": old_pad_ids},
            )
            # теперь на 1-й странице «показать все» только 10 старых (сегодня), а 4 дукат + 4 цт — новые (вчера)
            cc_choice = await acc_c.send("все потеряшки")
            assert cc_choice.step == "latest_choice" and "появилось 8 находок" in cc_choice.text
            all_action = next(b.action for b in cc_choice.buttons if b.action == "latest:all")
            cc_all = await acc_c.send(action=all_action)
            await _deliver(db, target, acc_c.actor, cc_all)
            # выбираем корпус «📍 дукат»: показываются и отмечаются просмотренными только находки дуката (4 шт.)
            cc_dukat = await acc_c.send(action=key(cc_all, "📍 дукат"))
            assert cc_dukat.stream is not None
            await _deliver(db, target, acc_c.actor, cc_dukat)
            # если 4 новых дуката попали на 2-ю страницу дуката, долистаем дукат до конца
            more_d = [b.action for b in cc_dukat.buttons if b.caption.startswith("показать ещё")]
            if more_d:
                cc_dukat_2 = await acc_c.send(action=more_d[0])
                await _deliver(db, target, acc_c.actor, cc_dukat_2)

            # проверяем: 4 новых дуката ушли из новых, а 4 новых цт СОХРАНИЛИСЬ!
            cc_after_dukat = await acc_c.send("все потеряшки")
            assert (
                cc_after_dukat.step == "latest_choice"
                and "появилось 4 находки" in cc_after_dukat.text
            )
            cc_only_ct = await acc_c.send(action=key(cc_after_dukat, "показать новые · 4"))
            assert cc_only_ct.stream is not None and set(cc_only_ct.stream.card_ids) == set(c_ct)
            assert not (set(cc_only_ct.stream.card_ids) & set(c_dukat))

            # 5) изоляция двух аккаунтов: просмотры acc_c не тронули счётчик acc_b (у него 2 + 8 = 10 новых!)
            cb_final = await acc_b.send("все потеряшки")
            assert cb_final.step == "latest_choice" and "появилось 10 находок" in cb_final.text
        finally:
            await tx.rollback()


async def test_412_time_actions_empty_baseline_and_account_purge(engine: AsyncEngine) -> None:
    """/time/actions сохраняет baseline при пустом каталоге, а purge очищает историю просмотров."""
    import httpx
    from pydantic import SecretStr

    from app.adapters.time_buttons import Buttons
    from app.api.main import create_app
    from app.core.settings import Settings
    from app.dialogs.menu import HOME_SCREEN
    from app.services.retention import purge_account_data

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            settings = Settings(
                time_callback_url="https://test.invalid/time/actions",
                time_callback_secret=SecretStr(uuid4().hex),
            )
            buttons = Buttons.configured(settings)
            assert buttons is not None
            actor = uuid4().hex
            ev = Event("time", actor, "dm-412", uuid4().hex)
            props = buttons.props(ev, HOME_SCREEN)
            attachments = props["attachments"]
            assert isinstance(attachments, list)
            actions = attachments[0]["actions"]
            latest_ctx = next(
                a["integration"]["context"]
                for a in actions
                if a["integration"]["context"]["action"] == "latest"
            )
            async with httpx.AsyncClient(
                base_url="https://test.invalid",
                transport=httpx.ASGITransport(app=create_app(settings, db)),
            ) as client:
                resp = await client.post(
                    "/time/actions",
                    json={"user_id": actor, "channel_id": "dm-412", "context": latest_ctx},
                )
            assert resp.status_code == 200
            body = resp.json()
            assert "update" in body and "пока нет активных объявлений" in body["update"]["message"]
            has_state = await conn.scalar(
                text(
                    "SELECT count(*) FROM catalog_seen_state s "
                    "JOIN user_accounts a ON a.id=s.account_id WHERE a.external_id=:e"
                ),
                {"e": actor},
            )
            assert has_state == 1
            aid = await conn.scalar(
                text("SELECT id FROM user_accounts WHERE external_id=:e"), {"e": actor}
            )
            assert aid is not None
            await purge_account_data(conn, int(aid))
            after_purge = await conn.scalar(
                text("SELECT count(*) FROM catalog_seen_state WHERE account_id=:id"), {"id": aid}
            )
            assert after_purge == 0
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_412_campus_filter_inside_open_new_selection_preserves_items_and_marks_seen(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """4.11 + 4.12: фильтр корпуса уточняет открытую подборку новых (включая показанные), а новый вход их уже не считает."""
    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = Session(db, source, uuid4().hex)
            user = Session(db, target, uuid4().hex)

            # первый вход -> baseline зафиксирован
            await _deliver(db, target, user.actor, await user.send("все потеряшки"))
            ct_one = listing_id(await publish_found(author, description="синий термос, N301"))

            choice = await user.send("все потеряшки")
            assert choice.step == "latest_choice"
            opened = await user.send(action=key(choice, "показать новые · 1"))
            assert opened.stream is not None and opened.stream.card_ids == (ct_one,)
            await _deliver(db, target, user.actor, opened)

            # 1) под этой же выдачей «📍 цт» снова показывает №ct_one (а не «новых находок нет»!)
            only_ct = await user.send(action=key(opened, "📍 цт"))
            assert only_ct.stream is not None and only_ct.stream.card_ids == (ct_one,)
            await _deliver(db, target, user.actor, only_ct)

            # 2) «📍 дукат» -> пусто, затем «все корпуса» -> снова показывает №ct_one
            only_dukat = await user.send(action=key(only_ct, "📍 дукат"))
            assert not only_dukat.messages and "новых находок нет · дукат" in only_dukat.text
            reset_all = await user.send(action=key(only_dukat, "все корпуса"))
            assert reset_all.stream is not None and reset_all.stream.card_ids == (ct_one,)
            await _deliver(db, target, user.actor, reset_all)

            # 3) при снятии вещи она исчезает при следующей смене корпуса в этой же подборке
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id=:id"), {"id": ct_one}
            )
            after_archive = await user.send(action=key(reset_all, "📍 цт"))
            assert not after_archive.messages and "новых находок нет · цт" in after_archive.text

            # 4) при следующем входе в «все потеряшки» доставленная находка уже просмотрена
            await conn.execute(
                text("UPDATE listings SET status='active' WHERE id=:id"), {"id": ct_one}
            )
            reenter = await user.send("все потеряшки")
            assert reenter.step != "latest_choice"

            # 5) 12 новых (6 дукат, 6 цт; 10 в первой порции) -> «📍 цт» показывает все 6 цт,
            #    при этом непоказанная 6-я находка дуката сохраняется как новая при следующем входе!
            dukat_6 = [
                listing_id(await publish_found(author, description=f"дукат новая {i}, B51{i}"))
                for i in range(1, 7)
            ]
            ct_6 = [
                listing_id(await publish_found(author, description=f"цт новая {i}, N31{i}"))
                for i in range(1, 7)
            ]
            # сделаем 1 дукат и 1 цт чуть старше, чтобы они точно оказались за пределами первой десятки
            await conn.execute(
                text("UPDATE listings SET found_on=found_on - 1 WHERE id=ANY(:ids)"),
                {"ids": [dukat_6[0], ct_6[0]]},
            )
            ch12 = await user.send("все потеряшки")
            assert ch12.step == "latest_choice" and "появилось 12 находок" in ch12.text
            batch1 = await user.send(action=key(ch12, "показать новые · 12"))
            assert batch1.stream is not None and len(batch1.stream.card_ids) == 10
            assert (
                dukat_6[0] not in batch1.stream.card_ids and ct_6[0] not in batch1.stream.card_ids
            )
            await _deliver(db, target, user.actor, batch1)

            ct_filtered = await user.send(action=key(batch1, "📍 цт"))
            assert ct_filtered.stream is not None and set(ct_filtered.stream.card_ids) == set(ct_6)
            await _deliver(db, target, user.actor, ct_filtered)

            next_visit = await user.send("все потеряшки")
            assert next_visit.step == "latest_choice" and "появилась 1 находка" in next_visit.text
            tail_one = await user.send(action=key(next_visit, "показать новые · 1"))
            assert tail_one.stream is not None and tail_one.stream.card_ids == (dukat_6[0],)
        finally:
            await tx.rollback()

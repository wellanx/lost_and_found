"""проверки этапа 7: отклик в 1 нажатие (без примет), анонимный чат, блокировки и возврат."""

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform, Settings
from app.domain.events import Screen
from app.domain.storage import MOSCOW
from app.services.claims import approve_claim, remind_pending_returns, request_or_confirm_return
from app.services.notifications import deliver_due
from app.workers.main import run_once
from tests.helpers import DIRECTIONS, Session, key, listing_id, publish_found, unique_word


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_one_tap_claim_anonymous_chat_and_return(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """полный путь в обе стороны: находка -> 1-клик «это моя вещь» -> анонимный чат -> 2-шаговый возврат."""
    finder = Session(engine, source, uuid4().hex)
    owner = Session(engine, target, uuid4().hex)

    found_card = await publish_found(
        finder,
        category="💧 термосы",
        date_choice="сегодня",
        description="чёрный термос, B528",
        storage="у меня",
    )
    found_id = listing_id(found_card)

    # независимая подписка на зонт — должна остаться активной после возврата термоса
    await owner.send("ищу")
    empty = await owner.send(f"{unique_word('зонт')} цт")
    unrel = await owner.send(action=key(empty, "🔔 подписаться"))
    unrel_sub_id = int(unrel.step.split(":")[1])

    # 1-клик «это моя вещь»: СРАЗУ отправляет запрос без требования назвать примету!
    public = await owner.send(f"№{found_id}")
    sent_claim = await owner.send(action=key(public, "это моя вещь"))
    assert "отправлен нашедшему" in sent_claim.text

    sent_notifs: list[tuple[Platform, str, Screen]] = []

    async def capture(p: Platform, chat: str, screen: Screen) -> None:
        sent_notifs.append((p, chat, screen))

    now = datetime.now(MOSCOW) + timedelta(seconds=5)
    await deliver_due(engine, capture, now=now)
    claim_notif = next(
        s[2] for s in sent_notifs if s[1] == finder.chat and f"№{found_id}" in s[2].text
    )
    assert owner.actor not in claim_notif.text
    assert [b.caption for b in claim_notif.buttons] == ["открыть чат", "не то"]

    # нашедший открывает анонимный чат (кнопки: передал, перейти в лс, выйти, в меню — без «в блок»)
    chat_finder = await finder.send(action=key(claim_notif, "открыть чат"))
    assert chat_finder.step.startswith("chat:") and len(chat_finder.buttons) == 4
    assert any(b.caption == "перейти в лс" for b in chat_finder.buttons)
    assert not any("блок" in b.caption for b in chat_finder.buttons)
    conv_id = int(chat_finder.step.split(":")[1])

    # владелец получает уведомление и переписывается без раскрытия профиля
    sent_notifs.clear()
    await deliver_due(engine, capture, now=now)
    owner_chat_notif = next(s[2] for s in sent_notifs if s[1] == owner.chat)
    await owner.send(action=key(owner_chat_notif, "открыть чат"))

    # предупреждение при попытке написать телефон
    warn = await owner.send("позвони +7 999 123-45-67")
    assert "контакты" in warn.text
    await owner.send(action=key(warn, "изменить"))
    await owner.send("подойду в 16:00 к ресепшену")

    sent_notifs.clear()
    await deliver_due(engine, capture, now=now)
    relay = next(s[2] for s in sent_notifs if s[1] == finder.chat)
    assert "подойду в 16:00 к ресепшену" in relay.text
    assert owner.actor not in relay.text

    # выход из чата: следующее сообщение не уйдёт собеседнику
    left = await owner.send(action=key(await owner.send(action=f"c:chat:{conv_id}"), "выйти"))
    assert "не уйдёт собеседнику" in left.text
    await owner.send("обычное сообщение вне чата")
    sent_notifs.clear()
    await deliver_due(engine, capture, now=now)
    assert not any("обычное сообщение вне чата" in s[2].text for s in sent_notifs)

    # двустороннее подтверждение возврата (с защитой от одиночного и двойного закрытия)
    chat_now = await finder.send(action=f"c:chat:{conv_id}")
    ret_btn = key(chat_now, "передал")
    claim_id = int(ret_btn.split(":")[2])
    req = await finder.send(action=ret_btn)
    assert "ждём подтверждения" in req.text
    assert "ждём подтверждения" in (await finder.send(action=ret_btn)).text

    async with engine.begin() as conn:
        owner_id = int(
            await conn.scalar(
                text("SELECT id FROM user_accounts WHERE external_id=:e AND platform=:p"),
                {"e": owner.actor, "p": target},
            )
            or 0
        )

    async def confirm_once() -> str:
        async with engine.begin() as c:
            return (await request_or_confirm_return(c, claim_id, owner_id)).code

    codes = await asyncio.gather(confirm_once(), confirm_once())
    assert set(codes) == {"returned", "already_returned"}

    assert "возвращено" in (await finder.send(f"№{found_id}")).text
    assert "возвращено" in (await owner.send(f"№{found_id}")).text
    assert "закрыт" in (await owner.send(action=f"c:chat:{conv_id}")).text
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT status FROM subscriptions WHERE id=:id"), {"id": unrel_sub_id}
            )
            == "active"
        )


async def test_concurrent_claims_limits_block_and_dispute(engine: AsyncEngine) -> None:
    finder = Session(engine, "time", uuid4().hex)
    claimant_a = Session(engine, "telegram", uuid4().hex)
    claimant_b = Session(engine, "telegram", uuid4().hex)

    # ценная вещь: ноутбук -> конкурентное одобрение пропускает только одну заявку
    posted = await publish_found(
        finder,
        category="🎧 техника",
        date_choice="сегодня",
        description="ноутбук, B528",
        storage="у меня",
    )
    lid = listing_id(posted)
    await claimant_a.send(action=key(await claimant_a.send(f"№{lid}"), "это моя вещь"))
    await claimant_b.send(action=key(await claimant_b.send(f"№{lid}"), "это моя вещь"))

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT id, version, owner_id FROM claims WHERE listing_id=:lid ORDER BY id"),
                {"lid": lid},
            )
        ).all()
        assert len(rows) == 2
        c1, c2 = rows[0], rows[1]

    async def try_approve(cid: int, ver: int, owner_id: int) -> str:
        async with engine.begin() as c:
            return (await approve_claim(c, cid, ver, owner_id)).code

    results = await asyncio.gather(
        try_approve(int(c1.id), int(c1.version), int(c1.owner_id)),
        try_approve(int(c2.id), int(c2.version), int(c2.owner_id)),
    )
    assert results.count("ok") == 1 and results.count("conflict") == 1

    # сервисная блокировка сразу отменяет недоставленные сообщения (кнопки «в блок» в интерфейсе нет)
    from app.services.chat import block_conversation

    async with engine.connect() as conn:
        row_c = (
            await conn.execute(
                text("SELECT id, finder_id FROM conversations WHERE listing_id=:lid"), {"lid": lid}
            )
        ).one()
        conv_id, finder_acc_id = int(row_c.id), int(row_c.finder_id)
    await finder.send(action=f"c:chat:{conv_id}")
    await finder.send("сообщение перед блокировкой")
    async with engine.begin() as conn:
        ok, _ = await block_conversation(conn, conv_id, finder_acc_id)
        assert ok

    sent: list[tuple[Platform, str, Screen]] = []

    async def capture(p: Platform, chat: str, screen: Screen) -> None:
        sent.append((p, chat, screen))

    await deliver_due(engine, capture, now=datetime.now(MOSCOW) + timedelta(seconds=5))
    assert not any("сообщение перед блокировкой" in s[2].text for s in sent)
    await finder.send(action="home")

    # лимит 2 попыток на ценную вещь (телефон)
    phone_id = listing_id(
        await publish_found(
            finder,
            category="🎧 техника",
            date_choice="сегодня",
            description="телефон, F301",
            storage="у меня",
        )
    )
    tester = Session(engine, "telegram", uuid4().hex)
    for _ in (1, 2):
        p = await tester.send(f"№{phone_id}")
        await tester.send(action=key(p, "это моя вещь"))
        async with engine.begin() as conn:
            cid = await conn.scalar(
                text("SELECT id FROM claims WHERE listing_id=:lid ORDER BY id DESC LIMIT 1"),
                {"lid": phone_id},
            )
            await conn.execute(
                text("UPDATE claims SET status='rejected', version=version+1 WHERE id=:id"),
                {"id": cid},
            )
    blocked = await tester.send(action=key(await tester.send(f"№{phone_id}"), "это моя вещь"))
    assert "исчерпан лимит" in blocked.text

    # спор «ещё не передали» + 24ч напоминание (не закрывает вещь само) + уведомление о смене хранения
    mug_card = await publish_found(
        finder,
        category="💧 термосы",
        date_choice="сегодня",
        description="чёрная кружка, B528",
        storage="у меня",
    )
    mug_id = listing_id(mug_card)
    stranger = Session(engine, "telegram", uuid4().hex)
    await stranger.send(action=key(await stranger.send(f"№{mug_id}"), "это моя вещь"))
    async with engine.connect() as conn:
        crow = (
            await conn.execute(
                text("SELECT id, version FROM claims WHERE listing_id=:lid"), {"lid": mug_id}
            )
        ).one()
    # смена места хранения уведомляет заявителя
    mv = await finder.send(action=key(mug_card, "где вещь"))
    mv_d = await finder.send(action=key(mv, "сотруднику"))
    await finder.send(action=key(mv_d, "ресепшен"))
    received: list[tuple[Platform, str, Screen]] = []

    async def cap2(p: Platform, chat: str, screen: Screen) -> None:
        received.append((p, chat, screen))

    await run_once(
        engine, cap2, Settings(), now=datetime.now(MOSCOW) + timedelta(seconds=5), run_maint=False
    )
    assert any(r[1] == stranger.chat and "изменил место хранения" in r[2].text for r in received)

    # спор и 24ч напоминание
    await finder.send(action=f"c:ok:{crow.id}:{crow.version}")
    await finder.send(action=f"c:ret:{crow.id}")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE claims SET return_requested_at = now() - interval '25 hours' WHERE id=:id"
            ),
            {"id": crow.id},
        )
        assert await remind_pending_returns(conn) == 1
    assert "возвращено" not in (await finder.send(f"№{mug_id}")).text
    disp = await stranger.send(action=f"c:retno:{crow.id}")
    assert "возврат не засчитан" in disp.text


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_mirrored_lost_post_and_finder_claim_return(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """зеркальный путь: владелец выкладывает «ищу» -> нашедший жмёт «я нашёл это» -> чат -> возврат."""
    owner = Session(engine, source, uuid4().hex)
    finder = Session(engine, target, uuid4().hex)
    tag = unique_word("наушники")

    await owner.send("ищу")
    empty = await owner.send(tag)
    desc_step = await owner.send(action=key(empty, "выложить ищу"))
    assert desc_step.step.startswith("ldesc:")
    lost_card = await owner.send(f"{tag}, B528")
    assert "🔴 ищут" in lost_card.text
    lost_id = listing_id(lost_card)

    # нашедший открывает пост «ищу» в другом мессенджере и жмёт «я нашёл это» в 1 клик
    pub = await finder.send(f"№{lost_id}")
    sent_claim = await finder.send(action=key(pub, "я нашёл это"))
    assert "отправлен владельцу" in sent_claim.text

    notifs: list[tuple[Platform, str, Screen]] = []

    async def cap(p: Platform, chat: str, screen: Screen) -> None:
        notifs.append((p, chat, screen))

    now = datetime.now(MOSCOW) + timedelta(seconds=5)
    await deliver_due(engine, cap, now=now)
    owner_notif = next(s[2] for s in notifs if s[1] == owner.chat and f"№{lost_id}" in s[2].text)
    assert "отозвался нашедший" in owner_notif.text
    assert [b.caption for b in owner_notif.buttons] == ["открыть чат", "не то"]

    # владелец открывает чат -> оба подтверждают возврат
    chat_owner = await owner.send(action=key(owner_notif, "открыть чат"))
    assert chat_owner.step.startswith("chat:")
    ret_btn = key(chat_owner, "забрал находку")
    claim_id = int(ret_btn.split(":")[2])
    await owner.send(action=ret_btn)
    await finder.send(action=f"c:retok:{claim_id}")
    assert "возвращено" in (await owner.send(f"№{lost_id}")).text
    assert "возвращено" in (await finder.send(f"№{lost_id}")).text


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_mutual_dm_consent_and_decline(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """переход в лс возможен только по обоюдному согласию; при отказе контакты не раскрываются."""
    finder = Session(engine, source, uuid4().hex, handle="finder_cu")
    owner = Session(engine, target, uuid4().hex, handle="")

    lid = listing_id(
        await publish_found(
            finder,
            category="💧 термосы",
            date_choice="сегодня",
            description="чёрный термос, B528",
            storage="у меня",
        )
    )
    await owner.send(action=key(await owner.send(f"№{lid}"), "это моя вещь"))

    sent: list[tuple[Platform, str, Screen]] = []

    async def capture(p: Platform, chat: str, screen: Screen) -> None:
        sent.append((p, chat, screen))

    now = datetime.now(MOSCOW) + timedelta(seconds=5)
    await deliver_due(engine, capture, now=now)
    claim_notif = next(s[2] for s in sent if s[1] == finder.chat and f"№{lid}" in s[2].text)
    chat_f = await finder.send(action=key(claim_notif, "открыть чат"))

    # нашедший предлагает перейти в лс -> его @finder_cu НЕ раскрывается до согласия владельца!
    sent.clear()
    req_dm = await finder.send(action=key(chat_f, "перейти в лс"))
    assert "запрос на переход в лс отправлен" in req_dm.text
    await deliver_due(engine, capture, now=now)
    dm_invite = next(
        s[2] for s in sent if s[1] == owner.chat and "предлагает перейти в лс" in s[2].text
    )
    assert "finder_cu" not in dm_invite.text

    # владелец отказывается («остаться в боте») -> контакты не раскрыты, переписка в боте
    sent.clear()
    declined = await owner.send(action=key(dm_invite, "остаться в боте"))
    assert "остаёмся в анонимном чате" in declined.text and "finder_cu" not in declined.text
    await deliver_due(engine, capture, now=now)
    assert any(s[1] == finder.chat and "остаёмся в чате бота" in s[2].text for s in sent)

    # теперь владелец (без username в профиле) сам предлагает лс -> бот просит ввести контакт
    need_contact = await owner.send(action=key(declined, "перейти в лс"))
    assert need_contact.step.startswith("dmcontact:")
    sent.clear()
    owner_sent = await owner.send("@owner_manual_tg")
    assert "запрос на переход в лс отправлен" in owner_sent.text
    await deliver_due(engine, capture, now=now)
    finder_invite = next(
        s[2] for s in sent if s[1] == finder.chat and "предлагает перейти в лс" in s[2].text
    )
    assert "@owner_manual_tg" not in finder_invite.text

    # нашедший соглашается -> обе стороны получают контакты друг друга!
    sent.clear()
    finder_got = await finder.send(action=key(finder_invite, "согласен, в лс"))
    assert "обе стороны согласны" in finder_got.text and "@owner_manual_tg" in finder_got.text
    await deliver_due(engine, capture, now=now)
    owner_got = next(s[2] for s in sent if s[1] == owner.chat and "тоже согласен" in s[2].text)
    assert "@finder_cu" in owner_got.text


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_took_item_from_card_requires_author_confirmation(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """кнопка «забрал находку» с карточки (включая «на месте»/«у сотрудника») снимает пост только после подтверждения автора."""
    finder = Session(engine, source, uuid4().hex)
    wrong_person = Session(engine, target, uuid4().hex)
    real_owner = Session(engine, target, uuid4().hex)

    lid = listing_id(
        await publish_found(
            finder,
            category="🎒 сумки",
            date_choice="сегодня",
            description="синий зонт, F301",
            storage="на месте",
            storage_detail="там же",
        )
    )

    sent: list[tuple[Platform, str, Screen]] = []

    async def capture(p: Platform, chat: str, screen: Screen) -> None:
        sent.append((p, chat, screen))

    now = datetime.now(MOSCOW) + timedelta(seconds=5)

    # чужой жмёт «забрал находку» -> автору приходит подтверждение, пост ещё НЕ снят!
    card_w = await wrong_person.send(f"№{lid}")
    req_w = await wrong_person.send(action=key(card_w, "забрал находку"))
    assert "запрос" in req_w.text and "отправлен автору" in req_w.text
    await deliver_due(engine, capture, now=now)
    confirm_notif = next(
        s[2] for s in sent if s[1] == finder.chat and "подтверди передачу" in s[2].text
    )
    # автор жмёт «ещё не забрали» -> пост возвращается в активный каталог
    disputed = await finder.send(action=key(confirm_notif, "не забрали"))
    assert "снова активно" in disputed.text
    assert f"№{lid}" in (await real_owner.send("все потеряшки")).text

    # настоящий владелец нажимает «забрал находку» -> автор подтверждает -> пост снят в обоих ботах!
    sent.clear()
    card_r = await real_owner.send(f"№{lid}")
    await real_owner.send(action=key(card_r, "забрал находку"))
    await deliver_due(engine, capture, now=now)
    confirm_notif2 = next(
        s[2] for s in sent if s[1] == finder.chat and "подтверди передачу" in s[2].text
    )
    done = await finder.send(action=key(confirm_notif2, "подтвердить"))
    assert "подтверждён" in done.text
    assert "возвращено" in (await finder.send(f"№{lid}")).text
    assert "возвращено" in (await real_owner.send(f"№{lid}")).text
    assert f"№{lid}" not in (await real_owner.send("все потеряшки")).text


async def test_time_notification_numeric_reply_opens_chat(engine: AsyncEngine) -> None:
    """в time после входящего уведомления с цифрами 1..N ввод «1» открывает чат, а не старое меню."""
    finder = Session(engine, "time", uuid4().hex, handle="finder_time")
    owner = Session(engine, "telegram", uuid4().hex, handle="owner_tg")

    lid = listing_id(
        await publish_found(
            finder,
            category="💧 термосы",
            date_choice="сегодня",
            description="зелёный термос, B528",
            storage="у меня",
        )
    )
    await finder.send("меню")
    await owner.send(action=key(await owner.send(f"№{lid}"), "это моя вещь"))

    sent: list[tuple[Platform, str, Screen]] = []

    async def capture(p: Platform, chat: str, screen: Screen) -> None:
        sent.append((p, chat, screen))

    await deliver_due(engine, capture, now=datetime.now(MOSCOW) + timedelta(seconds=5))
    assert any(s[1] == finder.chat and f"№{lid}" in s[2].text for s in sent)

    # автор в time просто отвечает «1» на уведомление -> открывается чат!
    opened = await finder.send("1")
    assert opened.step.startswith("chat:") and f"№{lid}" in opened.text


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_block_is_scoped_to_single_listing(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """блок в чате действует только на конкретный пост и не мешает откликаться на другие посты."""
    author = Session(engine, source, uuid4().hex, handle="author_blk")
    peer = Session(engine, target, uuid4().hex, handle="peer_blk")
    third = Session(engine, target, uuid4().hex, handle="third_blk")

    lid_a = listing_id(
        await publish_found(
            author,
            category="💧 термосы",
            date_choice="сегодня",
            description="жёлтый термос, B528",
            storage="у меня",
        )
    )
    lid_b = listing_id(
        await publish_found(
            author,
            category="🧥 одежда",
            date_choice="сегодня",
            description="серое худи, F301",
            storage="у меня",
        )
    )

    # peer откликается на пост A -> автор открывает чат (кнопки «в блок» нет) -> сервисный блок по посту A
    from app.services.chat import block_conversation

    await peer.send(action=key(await peer.send(f"№{lid_a}"), "это моя вещь"))
    claims_a = await author.send(action="c:claims:0")
    view_a = await author.send(action=key(claims_a, "отклик 1"))
    chat_a = await author.send(action=key(view_a, "открыть чат"))
    assert chat_a.step.startswith("chat:")
    assert not any("блок" in b.caption for b in chat_a.buttons)
    conv_id = int(chat_a.step.split(":")[1])
    async with engine.begin() as conn:
        author_acc_id = int(
            await conn.scalar(
                text("SELECT id FROM user_accounts WHERE platform=:p AND external_id=:e"),
                {"p": source, "e": author.actor},
            )
            or 0
        )
        ok, blk_msg = await block_conversation(conn, conv_id, author_acc_id)
    assert ok and f"№{lid_a}" in blk_msg and "другим постам" in blk_msg

    # 1. повторный отклик peer на тот же пост A заблокирован
    retry_a = await peer.send(action=key(await peer.send(f"№{lid_a}"), "это моя вещь"))
    assert "недоступен" in retry_a.text

    # 2. пост A снова активен — третий пользователь может откликнуться на него
    third_a = await third.send(action=key(await third.send(f"№{lid_a}"), "это моя вещь"))
    assert f"запрос по №{lid_a} отправлен" in third_a.text

    # 3. тот же peer спокойно откликается на другой пост B того же автора и открывает чат
    claim_b = await peer.send(action=key(await peer.send(f"№{lid_b}"), "это моя вещь"))
    assert f"запрос по №{lid_b} отправлен" in claim_b.text

    # 4. и в обратную сторону: автор спокойно откликается на пост peer
    lid_c = listing_id(
        await publish_found(
            peer,
            category="🔑 ключи",
            date_choice="сегодня",
            description="связка ключей, дукат",
            storage="у меня",
        )
    )
    claim_c = await author.send(action=key(await author.send(f"№{lid_c}"), "это моя вещь"))
    assert f"запрос по №{lid_c} отправлен" in claim_c.text


async def test_fast_initial_retry_and_single_return_confirmation(engine: AsyncEngine) -> None:
    """первый повтор уведомления через 10 с, в запросе из чата есть «открыть чат», подтверждение уходит только собеседнику."""
    from app.services.notifications import TransientDeliveryError, enqueue

    finder = Session(engine, "time", uuid4().hex, handle="f_ret1")
    owner = Session(engine, "telegram", uuid4().hex, handle="o_ret1")
    lid = listing_id(
        await publish_found(
            finder,
            category="💧 термосы",
            date_choice="сегодня",
            description="синий термос, B528",
            storage="у меня",
        )
    )
    await owner.send(action=key(await owner.send(f"№{lid}"), "это моя вещь"))
    claims_s = await finder.send(action="c:claims:0")
    view_s = await finder.send(action=key(claims_s, "отклик 1"))
    chat_s = await finder.send(action=key(view_s, "открыть чат"))
    await finder.send(action=key(chat_s, "передал"))

    sent: list[tuple[Platform, str, Screen]] = []

    async def capture(p: Platform, chat: str, scr: Screen) -> None:
        sent.append((p, chat, scr))

    t0 = datetime.now(MOSCOW) + timedelta(seconds=5)
    await deliver_due(engine, capture, now=t0)
    req_notif = next(s[2] for s in sent if s[1] == owner.chat and "подтверди возврат" in s[2].text)
    assert any(b.caption == "открыть чат" for b in req_notif.buttons)

    # подтверждение возврата владельцем шлёт уведомление только нашедшему (без дубля владельцу)
    sent.clear()
    confirm_screen = await owner.send(action=key(req_notif, "подтвердить"))
    assert "подтверждён" in confirm_screen.text
    await deliver_due(engine, capture, now=t0 + timedelta(seconds=1))
    done_targets = [s[1] for s in sent if f"№{lid}" in s[2].text and "подтверждён" in s[2].text]
    assert done_targets == [finder.chat]

    # первый повтор после временной ошибки происходит через 10 секунд, а не через 120
    async with engine.begin() as conn:
        owner_id = int(
            await conn.scalar(
                text("SELECT id FROM user_accounts WHERE external_id=:e AND platform='telegram'"),
                {"e": owner.actor},
            )
            or 0
        )
        await enqueue(
            conn,
            account_id=owner_id,
            kind="reminder",
            dedup_key=f"fast-retry:{uuid4().hex}",
            payload={"text": "тест быстрого повтора"},
            next_attempt_at=t0,
        )

    async def fail_once(p: Platform, chat: str, scr: Screen) -> None:
        raise TransientDeliveryError("blip")

    await deliver_due(engine, fail_once, now=t0 + timedelta(seconds=2))
    sent.clear()
    await deliver_due(engine, capture, now=t0 + timedelta(seconds=13))
    assert any("тест быстрого повтора" in s[2].text for s in sent)

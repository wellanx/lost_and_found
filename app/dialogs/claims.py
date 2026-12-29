"""отклик в 1 нажатие (без «примечательных особенностей»), анонимный чат и возврат."""

import json

from sqlalchemy import text

from app.dialogs.cards import card, in_place_suffix
from app.dialogs.menu import HOME
from app.domain.events import Button, Screen
from app.services.catalog import Catalog
from app.services.chat import (
    contains_contact,
    decline_dm,
    get_conversation,
    list_conversations,
    request_or_accept_dm,
    send_chat_message,
)
from app.services.claims import (
    Claim,
    add_waitlist,
    approve_claim,
    cancel_agreement,
    claim_and_request_return,
    create_claim,
    dispute_return,
    get_claim,
    list_claims,
    reject_claim,
    request_or_confirm_return,
    withdraw_claim,
)

CLAIM_STATUS_RU = {
    "pending": "ждёт ответа",
    "clarify": "ждёт ответа",
    "approved": "чат открыт",
    "rejected": "отклонено",
    "withdrawn": "отозвано",
    "cancelled": "отменено",
    "returned": "возвращено",
    "disputed": "спор",
}


def _claim_screen(claim: Claim, actor_id: int, notice: str = "") -> Screen:
    key = f"{claim.id}:{claim.version}"
    role = "входящий" if claim.owner_id == actor_id else "отправленный"
    st = CLAIM_STATUS_RU.get(claim.status, claim.status)
    lines = [
        f"{notice}**📩 отклик №{claim.id}** · {role} · {st}",
        f"объявление · №{claim.listing_id}",
    ]
    buttons: list[Button] = []
    waiting_my_confirm = (
        claim.return_requested_by is not None and claim.return_requested_by != actor_id
    )
    if waiting_my_confirm and claim.status in ("pending", "clarify", "approved", "disputed"):
        lines.append("\n⏳ **ждёт твоего подтверждения передачи**")
        buttons.append(Button("подтвердить", f"c:retok:{claim.id}"))
        buttons.append(Button("ещё не передали", f"c:retno:{claim.id}", "не передали"))
    if claim.owner_id == actor_id:
        if claim.status in ("pending", "clarify"):
            buttons.append(Button("открыть чат", f"c:ok:{key}"))
            if not waiting_my_confirm:
                buttons.append(Button("не то", f"c:no:{key}"))
        elif claim.status in ("approved", "disputed"):
            buttons.append(Button("открыть чат", f"c:cby:{claim.id}"))
            if not waiting_my_confirm:
                buttons.append(Button("отменить", f"c:cancel:{key}"))
    else:
        if claim.status in ("pending", "clarify"):
            buttons.append(Button("отозвать", f"c:wd:{key}"))
        elif claim.status in ("approved", "disputed"):
            buttons.append(Button("открыть чат", f"c:cby:{claim.id}"))
    buttons.extend([Button("отклики", "c:claims:0"), HOME])
    return Screen("\n".join(lines), tuple(buttons), f"claim:{claim.id}")


async def _chat_screen(catalog: Catalog, conv_id: int, notice: str = "") -> Screen:
    conv = await get_conversation(catalog.conn, conv_id, catalog.actor)
    if not conv:
        return Screen("чат не найден.", (Button("чаты", "c:chats:0"), HOME))
    if conv.status != "open":
        return Screen(
            f"{notice}чат по №{conv.listing_id} закрыт.",
            (Button("мои вещи", "mine"), HOME),
        )
    msgs = (
        await catalog.conn.execute(
            text("""
        SELECT sender_id, body FROM messages
        WHERE conversation_id=:cid ORDER BY id DESC LIMIT 5
    """),
            {"cid": conv.id},
        )
    ).all()
    is_finder = catalog.actor == conv.finder_id
    peer_role = "владельцем" if is_finder else "нашедшим"
    my_dm = conv.finder_dm_contact if is_finder else conv.owner_dm_contact
    peer_dm = conv.owner_dm_contact if is_finder else conv.finder_dm_contact
    lines = [
        f"{notice}**💬 №{conv.listing_id} · чат с {peer_role}**",
        "пиши сюда — бот передаёт только текст без твоего профиля.",
    ]
    if conv.dm_shared and peer_dm:
        lines.append(f"📩 **лс открыто** · {peer_dm}")
    elif peer_dm and not my_dm:
        lines.append("🔔 **собеседник предлагает перейти в лс** — нажми «согласен, в лс».")
    elif my_dm and not peer_dm:
        lines.append("⏳ ждём согласия собеседника на переход в лс.")
    if msgs:
        lines.append("")
    for m in reversed(msgs):
        who = "ты" if int(m.sender_id) == catalog.actor else "собеседник"
        lines.append(f"{who}: {m.body}")

    ret_label = "передал" if is_finder else "забрал находку"
    buttons: list[Button] = [Button(ret_label, f"c:ret:{conv.claim_id}")]
    if not conv.dm_shared:
        if peer_dm and not my_dm:
            buttons.append(Button("согласен, в лс", f"c:dm:{conv.id}"))
            buttons.append(Button("остаться в боте", f"c:dmno:{conv.id}"))
        elif not my_dm:
            buttons.append(Button("перейти в лс", f"c:dm:{conv.id}"))
    buttons.extend([Button("выйти", f"c:leave:{conv.id}"), HOME])
    return Screen("\n".join(lines), tuple(buttons), f"chat:{conv.id}")


async def _dm_screen_response(catalog: Catalog, conv_id: int, manual_contact: str = "") -> Screen:
    res = await request_or_accept_dm(catalog.conn, conv_id, catalog.actor, manual_contact)
    if res.status == "error" or not res.conv:
        return Screen(res.error or "чат недоступен.", (Button("чаты", "c:chats:0"), HOME))
    conv = res.conv
    if res.status == "need_contact":
        return Screen(
            f"**💬 переход в лс · №{conv.listing_id}**\n\n"
            "у тебя не задан @username в мессенджере — напиши свой контакт "
            "(например @ник в time/telegram или телефон).\n"
            "я передам его собеседнику **только если он тоже согласится** перейти в лс.",
            (Button("назад в чат", f"c:chat:{conv.id}"), HOME),
            f"dmcontact:{conv.id}",
        )
    if res.status in ("requested", "waiting_peer"):
        note = (
            "✅ **запрос на переход в лс отправлен.**\n"
            "твой контакт откроется, только если собеседник тоже согласится.\n\n"
        )
        return await _chat_screen(catalog, conv.id, note)
    ret_label = "передал" if catalog.actor == conv.finder_id else "забрал находку"
    return Screen(
        f"✅ **обе стороны согласны — можно писать в лс!**\n\n"
        f"контакт собеседника · **{res.peer_contact}**\n\n"
        f"после передачи вещи нажми **{ret_label}**, чтобы объявление снялось с публикации.",
        (
            Button(ret_label, f"c:ret:{conv.claim_id}"),
            Button("в чат бота", f"c:chat:{conv.id}"),
            HOME,
        ),
        f"chat:{conv.id}",
    )


async def claims_route(
    catalog: Catalog,
    action: str,
    step: str,
    value: str,
    *,
    in_place: bool = False,
    cover_photo: int = 1,
) -> Screen | None:
    conn = catalog.conn
    actor = catalog.actor

    # ввод контакта для перехода в лс (если в профиле нет @username)
    if not action and value and step.startswith("dmcontact:"):
        conv_id = int(step.split(":")[1])
        return await _dm_screen_response(catalog, conv_id, manual_contact=value)

    # сообщения в активном анонимном чате
    if not action and value and step.startswith("chat:"):
        if value.startswith(("№", "#")) and value[1:].strip().isdecimal():
            return None
        conv_id = int(step.split(":")[1])
        if contains_contact(value):
            await conn.execute(
                text("UPDATE user_accounts SET pending_reply=CAST(:p AS jsonb) WHERE id=:id"),
                {"p": json.dumps({"conv_id": conv_id, "body": value[:1000]}), "id": actor},
            )
            return Screen(
                "в тексте есть телефон, ник или ссылка — собеседник сможет узнать твои контакты.\n"
                "отправить как есть или изменить?",
                (
                    Button("отправить", f"c:sendraw:{conv_id}"),
                    Button("изменить", f"c:chat:{conv_id}"),
                    HOME,
                ),
                f"chatwarn:{conv_id}",
            )
        msg_id, err = await send_chat_message(conn, conv_id, actor, value)
        if not msg_id:
            return Screen(err, (Button("мои вещи", "mine"), HOME))
        return await _chat_screen(catalog, conv_id, "сообщение отправлено.\n")

    if not action.startswith("c:"):
        return None
    parts = action.split(":")
    op = parts[1]

    # 1-tap отклик в обе стороны («это моя вещь» и «я нашёл это») без требования называть приметы!
    if op in ("start", "found") and len(parts) >= 4 and parts[2].isdecimal():
        lid, ver = int(parts[2]), int(parts[3])
        suffix = in_place_suffix(in_place, cover_photo)
        item = await catalog.open(lid)
        if not item:
            return card(None, actor, in_place=in_place, cover_photo=cover_photo)
        if item.status == "agreed":
            agreed_btns: tuple[Button, ...] = (
                (
                    Button("ждать вещь", f"c:wait:{lid}{suffix}"),
                    Button("назад", f"open:{lid}{suffix}"),
                )
                if in_place
                else (Button("ждать вещь", f"c:wait:{lid}"), HOME)
            )
            return Screen(
                "по этой вещи уже договариваются. сообщить, если снова станет доступна?",
                agreed_btns,
                in_place=in_place,
                keep_photo=True,
            )
        if item.status != "active" or item.version != ver:
            notice = "" if item.status != "active" else "карточка изменилась.\n"
            return card(item, actor, notice, in_place=in_place, cover_photo=cover_photo)
        if item.author_id == actor:
            return card(item, actor, in_place=in_place, cover_photo=cover_photo)
        direction = (
            "finder_offers_lost" if op == "found" or item.kind == "lost" else "owner_claims_found"
        )
        res = await create_claim(conn, listing_id=lid, claimant_id=actor, direction=direction)
        if res.code == "agreed":
            agreed_btns = (
                (
                    Button("ждать вещь", f"c:wait:{lid}{suffix}"),
                    Button("назад", f"open:{lid}{suffix}"),
                )
                if in_place
                else (Button("ждать вещь", f"c:wait:{lid}"), HOME)
            )
            return Screen(
                "по этой вещи уже договариваются. сообщить, если снова станет доступна?",
                agreed_btns,
                in_place=in_place,
                keep_photo=True,
            )
        if not res.claim:
            err_btns: tuple[Button, ...] = (
                (Button("назад", f"open:{lid}{suffix}"),)
                if in_place
                else (Button("назад", f"open:{lid}"), HOME)
            )
            return Screen(res.error, err_btns, in_place=in_place, keep_photo=True)
        target_role = "владельцу" if direction == "finder_offers_lost" else "нашедшему"
        ok_btns: tuple[Button, ...] = (
            (Button("назад", f"open:{lid}{suffix}"),)
            if in_place
            else (Button("отклики", "c:claims:0"), HOME)
        )
        return Screen(
            f"✅ **запрос по №{lid} отправлен {target_role}**\n\n"
            "как только он откроет чат, тебе придёт уведомление. "
            "сможете переписываться через бота или перейти в лс по обоюдному согласию.",
            ok_btns,
            in_place=in_place,
            keep_photo=True,
        )

    # кнопка «забрал находку» прямо с карточки -> автору приходит подтверждение, после него пост снимается
    if op == "took" and len(parts) >= 4 and parts[2].isdecimal():
        lid, ver = int(parts[2]), int(parts[3])
        suffix = in_place_suffix(in_place, cover_photo)
        item = await catalog.open(lid)
        if not item:
            return card(None, actor, in_place=in_place, cover_photo=cover_photo)
        if item.author_id == actor:
            return card(item, actor, in_place=in_place, cover_photo=cover_photo)
        if item.status == "agreed":
            agreed_btns = (
                (
                    Button("ждать вещь", f"c:wait:{lid}{suffix}"),
                    Button("назад", f"open:{lid}{suffix}"),
                )
                if in_place
                else (Button("ждать вещь", f"c:wait:{lid}"), HOME)
            )
            return Screen(
                "по этой вещи уже договариваются. сообщить, если снова станет доступна?",
                agreed_btns,
                in_place=in_place,
                keep_photo=True,
            )
        if item.status not in ("active", "pending_confirm"):
            return card(item, actor, in_place=in_place, cover_photo=cover_photo)
        if item.status == "active" and item.version != ver:
            return card(
                item, actor, "карточка изменилась.\n\n", in_place=in_place, cover_photo=cover_photo
            )
        res = await claim_and_request_return(conn, listing_id=lid, claimant_id=actor)
        if res.code == "agreed":
            agreed_btns = (
                (
                    Button("ждать вещь", f"c:wait:{lid}{suffix}"),
                    Button("назад", f"open:{lid}{suffix}"),
                )
                if in_place
                else (Button("ждать вещь", f"c:wait:{lid}"), HOME)
            )
            return Screen(
                "по этой вещи уже договариваются. сообщить, если снова станет доступна?",
                agreed_btns,
                in_place=in_place,
                keep_photo=True,
            )
        if not res.claim:
            err_btns = (
                (Button("назад", f"open:{lid}{suffix}"),)
                if in_place
                else (Button("назад", f"open:{lid}"), HOME)
            )
            return Screen(res.error, err_btns, in_place=in_place, keep_photo=True)
        if res.code == "returned":
            ret_btns: tuple[Button, ...] = () if in_place else (Button("мои вещи", "mine"), HOME)
            return Screen(
                f"✅ **возврат по №{lid} подтверждён!**\n\nобъявление снято с публикации.",
                ret_btns,
                in_place=in_place,
                keep_photo=True,
            )
        took_btns: tuple[Button, ...] = (
            (Button("назад", f"open:{lid}{suffix}"),)
            if in_place
            else (Button("отклики", "c:claims:0"), HOME)
        )
        return Screen(
            f"✅ **запрос по №{lid} отправлен автору поста**\n\n"
            "как только автор подтвердит передачу, объявление снимется с публикации.",
            took_btns,
            in_place=in_place,
            keep_photo=True,
        )

    if op == "wait" and len(parts) >= 3 and parts[2].isdecimal():
        lid = int(parts[2])
        suffix = in_place_suffix(in_place, cover_photo)
        await add_waitlist(conn, lid, actor)
        wait_btns: tuple[Button, ...] = (
            (Button("назад", f"open:{lid}{suffix}"),)
            if in_place
            else (Button("📋 каталог", "latest"), HOME)
        )
        return Screen(
            f"хорошо! если №{lid} снова станет доступно, я напишу.",
            wait_btns,
            in_place=in_place,
            keep_photo=True,
        )

    if op == "claims":
        offset = int(parts[2]) if len(parts) > 2 and parts[2].isdecimal() else 0
        items = await list_claims(conn, actor, offset)
        if not items and offset == 0:
            return Screen("пока нет откликов.", (Button("мои вещи", "mine"), HOME))
        lines = ["**📩 отклики**", ""]
        buttons = []
        for i, c in enumerate(items[:5], 1):
            label = f"№{c.listing_id} · {CLAIM_STATUS_RU.get(c.status, c.status)}"
            lines.append(f"{i}. {label}")
            buttons.append(Button(label, f"c:view:{c.id}", f"отклик {i}"))
        if offset:
            buttons.append(Button("назад", f"c:claims:{max(0, offset - 5)}", "← назад"))
        if len(items) > 5:
            buttons.append(Button("дальше", f"c:claims:{offset + 5}", "дальше →"))
        buttons.extend([Button("мои вещи", "mine"), HOME])
        return Screen("\n".join(lines), tuple(buttons), f"claims:{offset}")

    if op == "view" and len(parts) >= 3 and parts[2].isdecimal():
        claim = await get_claim(conn, int(parts[2]), actor)
        if not claim:
            return Screen("отклик не найден.", (Button("отклики", "c:claims:0"), HOME))
        return _claim_screen(claim, actor)

    if op == "ok" and len(parts) >= 4 and parts[2].isdecimal() and parts[3].isdecimal():
        res = await approve_claim(conn, int(parts[2]), int(parts[3]), actor)
        if not res.claim or not res.conversation_id:
            return Screen(res.error, (Button("отклики", "c:claims:0"), HOME))
        return await _chat_screen(catalog, res.conversation_id, "чат открыт!\n")

    if op == "no" and len(parts) >= 4 and parts[2].isdecimal() and parts[3].isdecimal():
        res = await reject_claim(conn, int(parts[2]), int(parts[3]), actor)
        if not res.claim:
            return Screen(res.error, (Button("отклики", "c:claims:0"), HOME))
        return Screen("отклик отклонён.", (Button("отклики", "c:claims:0"), HOME))

    if op == "wd" and len(parts) >= 4 and parts[2].isdecimal() and parts[3].isdecimal():
        res = await withdraw_claim(conn, int(parts[2]), int(parts[3]), actor)
        if not res.claim:
            return Screen(res.error, (Button("отклики", "c:claims:0"), HOME))
        return Screen("запрос отозван.", (Button("мои вещи", "mine"), HOME))

    if op == "cancel" and len(parts) >= 4 and parts[2].isdecimal() and parts[3].isdecimal():
        res = await cancel_agreement(conn, int(parts[2]), int(parts[3]), actor)
        if not res.claim:
            return Screen(res.error, (Button("отклики", "c:claims:0"), HOME))
        return Screen(
            f"договорённость по №{res.claim.listing_id} отменена. объявление снова в каталоге.",
            (Button(f"№{res.claim.listing_id}", f"open:{res.claim.listing_id}"), HOME),
        )

    if op == "chats":
        offset = int(parts[2]) if len(parts) > 2 and parts[2].isdecimal() else 0
        convs = await list_conversations(conn, actor, offset)
        if not convs and offset == 0:
            return Screen("пока нет активных чатов.", (Button("мои вещи", "mine"), HOME))
        lines = ["**💬 активные чаты**", ""]
        buttons = []
        for i, (conv, last) in enumerate(convs[:5], 1):
            label = f"№{conv.listing_id} · {(last[:24] or 'открыть чат')}"
            lines.append(f"{i}. {label}")
            buttons.append(Button(label, f"c:chat:{conv.id}", f"чат №{conv.listing_id}"))
        buttons.extend([Button("мои вещи", "mine"), HOME])
        return Screen("\n".join(lines), tuple(buttons), f"chats:{offset}")

    if op == "cby" and len(parts) >= 3 and parts[2].isdecimal():
        conv_id = await conn.scalar(
            text("SELECT id FROM conversations WHERE claim_id=:cid"), {"cid": int(parts[2])}
        )
        if not conv_id:
            return Screen("чат не найден.", (Button("мои вещи", "mine"), HOME))
        return await _chat_screen(catalog, int(conv_id))

    if op == "chat" and len(parts) >= 3 and parts[2].isdecimal():
        return await _chat_screen(catalog, int(parts[2]))

    if op == "dm" and len(parts) >= 3 and parts[2].isdecimal():
        return await _dm_screen_response(catalog, int(parts[2]))

    if op == "dmno" and len(parts) >= 3 and parts[2].isdecimal():
        conv_id = int(parts[2])
        _ok, msg = await decline_dm(conn, conv_id, actor)
        return await _chat_screen(catalog, conv_id, msg + "\n\n")

    if op == "sendraw" and len(parts) >= 3 and parts[2].isdecimal():
        conv_id = int(parts[2])
        pending = await conn.scalar(
            text("SELECT pending_reply FROM user_accounts WHERE id=:id"), {"id": actor}
        )
        if not pending or pending.get("conv_id") != conv_id or not pending.get("body"):
            return await _chat_screen(catalog, conv_id)
        body = str(pending["body"])
        await conn.execute(
            text("UPDATE user_accounts SET pending_reply='{}' WHERE id=:id"), {"id": actor}
        )
        msg_id, err = await send_chat_message(conn, conv_id, actor, body)
        if not msg_id:
            return Screen(err, (Button("мои вещи", "mine"), HOME))
        return await _chat_screen(catalog, conv_id, "сообщение отправлено.\n")

    if op == "leave":
        return Screen(
            "чат свёрнут. следующее сообщение не уйдёт собеседнику.",
            (Button("чаты", "c:chats:0"), HOME),
            "home",
        )

    if op in ("ret", "retok") and len(parts) >= 3 and parts[2].isdecimal():
        res = await request_or_confirm_return(conn, int(parts[2]), actor)
        if not res.claim:
            return Screen(res.error, (Button("мои вещи", "mine"), HOME))
        if res.code == "requested":
            return Screen(
                f"отметил передачу №{res.claim.listing_id}. ждём подтверждения собеседника.",
                (Button("мои вещи", "mine"), HOME),
            )
        if res.code == "waiting_peer":
            return Screen(
                f"запрос по №{res.claim.listing_id} уже отправлен. ждём подтверждения второй стороны.",
                (Button("мои вещи", "mine"), HOME),
            )
        return Screen(
            f"возврат по №{res.claim.listing_id} подтверждён! объявление и чат закрыты.",
            (Button("мои вещи", "mine"), HOME),
        )

    if op == "retno" and len(parts) >= 3 and parts[2].isdecimal():
        res = await dispute_return(conn, int(parts[2]), actor)
        if not res.claim:
            return Screen(res.error, (Button("мои вещи", "mine"), HOME))
        if res.code == "disputed_no_chat":
            return Screen(
                f"отметил «ещё не забрали» по №{res.claim.listing_id}. возврат не засчитан, объявление снова активно.",
                (Button(f"№{res.claim.listing_id}", f"open:{res.claim.listing_id}"), HOME),
            )
        key = f"{res.claim.id}:{res.claim.version}"
        return Screen(
            f"отметил «ещё не передали» по №{res.claim.listing_id}. возврат не засчитан.",
            (
                Button("открыть чат", f"c:cby:{res.claim.id}"),
                Button("отменить", f"c:cancel:{key}"),
                HOME,
            ),
        )

    return None

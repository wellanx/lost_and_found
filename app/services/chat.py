"""анонимный прокси-чат между участниками отклика, встречи и блокировка."""

import re
from dataclasses import dataclass
from datetime import datetime
from secrets import token_hex

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.storage import MOSCOW
from app.services.claims import is_blocked_pair
from app.services.notifications import enqueue

TIME_DM_BASE = "https://time.cu.ru/tsentralnyy-universitet/messages/@"

CONTACT_PATTERN = re.compile(
    r"@[a-zA-Z0-9_]{3,}|(?:\+7|8)[\s\-()]?\d{3}[\s\-()]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}"
    r"|[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}|(?:https?://|t\.me/)",
    re.IGNORECASE,
)


def contains_contact(value: str) -> bool:
    return bool(CONTACT_PATTERN.search(value))


@dataclass(frozen=True)
class Conversation:
    id: int
    claim_id: int
    listing_id: int
    finder_id: int
    owner_id: int
    status: str
    blocked_by: int | None
    finder_dm_contact: str = ""
    owner_dm_contact: str = ""
    dm_shared: bool = False


@dataclass(frozen=True)
class DmResult:
    status: str
    conv: Conversation | None = None
    peer_contact: str = ""
    error: str = ""


def format_account_contact(platform: str, handle: str) -> str:
    clean = handle.strip().lstrip("@")
    if not clean:
        return ""
    if platform == "telegram":
        return f"telegram · @{clean} · https://t.me/{clean}"
    return f"time · @{clean} · {TIME_DM_BASE}{clean}"


@dataclass(frozen=True)
class Meeting:
    id: int
    conversation_id: int
    proposer_id: int
    place: str
    meeting_at: datetime
    status: str


async def get_conversation(
    conn: AsyncConnection, conv_id: int, actor_id: int
) -> Conversation | None:
    row = (
        (
            await conn.execute(
                text("""
        SELECT id, claim_id, listing_id, finder_id, owner_id, status, blocked_by,
               finder_dm_contact, owner_dm_contact, dm_shared
        FROM conversations
        WHERE id=:id AND (finder_id=:actor OR owner_id=:actor)
    """),
                {"id": conv_id, "actor": actor_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    return Conversation(**row) if row else None


async def list_conversations(
    conn: AsyncConnection, actor_id: int, offset: int = 0
) -> list[tuple[Conversation, str]]:
    rows = await conn.execute(
        text("""
        SELECT c.id, c.claim_id, c.listing_id, c.finder_id, c.owner_id, c.status, c.blocked_by,
               c.finder_dm_contact, c.owner_dm_contact, c.dm_shared,
               COALESCE((SELECT m.body FROM messages m WHERE m.conversation_id=c.id ORDER BY m.id DESC LIMIT 1), '') AS last_body
        FROM conversations c
        WHERE (c.finder_id=:actor OR c.owner_id=:actor) AND c.status='open'
        ORDER BY c.id DESC LIMIT 6 OFFSET :offset
    """),
        {"actor": actor_id, "offset": offset},
    )
    result: list[tuple[Conversation, str]] = []
    for r in rows.mappings():
        last = str(r["last_body"])
        conv = Conversation(
            id=int(r["id"]),
            claim_id=int(r["claim_id"]),
            listing_id=int(r["listing_id"]),
            finder_id=int(r["finder_id"]),
            owner_id=int(r["owner_id"]),
            status=str(r["status"]),
            blocked_by=r["blocked_by"],
            finder_dm_contact=str(r["finder_dm_contact"]),
            owner_dm_contact=str(r["owner_dm_contact"]),
            dm_shared=bool(r["dm_shared"]),
        )
        result.append((conv, last))
    return result


async def send_chat_message(
    conn: AsyncConnection, conv_id: int, sender_id: int, body: str
) -> tuple[int | None, str]:
    clean = body.strip()[:1000]
    if not clean:
        return None, "напиши текст сообщения."
    conv = await get_conversation(conn, conv_id, sender_id)
    if not conv:
        return None, "диалог не найден."
    if conv.status != "open":
        return None, "диалог уже закрыт и не принимает новые сообщения."
    recipient_id = conv.owner_id if sender_id == conv.finder_id else conv.finder_id
    if await is_blocked_pair(conn, sender_id, recipient_id, conv.listing_id):
        return None, "отправка недоступна: собеседник заблокирован по этому объявлению."
    listing_status = await conn.scalar(
        text("SELECT status FROM listings WHERE id=:id"), {"id": conv.listing_id}
    )
    if listing_status in ("hidden", "deleted"):
        return None, "объявление скрыто или удалено."
    msg_id = await conn.scalar(
        text("""
        INSERT INTO messages(conversation_id, sender_id, recipient_id, body)
        VALUES (:cid, :sender, :recip, :body) RETURNING id
    """),
        {"cid": conv.id, "sender": sender_id, "recip": recipient_id, "body": clean},
    )
    assert msg_id is not None
    role_label = "нашедшего" if sender_id == conv.finder_id else "владельца"
    # без профиля, внешнего id, аватара и имени аккаунта
    await enqueue(
        conn,
        account_id=recipient_id,
        kind="message",
        dedup_key=f"msg:{int(msg_id)}",
        listing_id=conv.listing_id,
        conversation_id=conv.id,
        payload={
            "text": f"**💬 №{conv.listing_id} · от {role_label}**\n\n«{clean}»",
            "buttons": [
                {"label": "ответить", "action": f"c:chat:{conv.id}", "short": "ответить"},
                {
                    "label": "передал" if recipient_id == conv.finder_id else "забрал находку",
                    "action": f"c:ret:{conv.claim_id}",
                    "short": "передал" if recipient_id == conv.finder_id else "забрал находку",
                },
                {"label": "выйти", "action": f"c:leave:{conv.id}", "short": "выйти"},
            ],
        },
    )
    return int(msg_id), ""


async def request_or_accept_dm(
    conn: AsyncConnection, conv_id: int, actor_id: int, manual_contact: str = ""
) -> DmResult:
    """взаимное согласие на переход в лс: контакты раскрываются только после согласия обеих сторон."""
    row = (
        (
            await conn.execute(
                text("""
        SELECT id, claim_id, listing_id, finder_id, owner_id, status, blocked_by,
               finder_dm_contact, owner_dm_contact, dm_shared
        FROM conversations
        WHERE id=:id AND (finder_id=:actor OR owner_id=:actor)
        FOR UPDATE
    """),
                {"id": conv_id, "actor": actor_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return DmResult(status="error", error="чат не найден.")
    conv = Conversation(**row)
    if conv.status != "open":
        return DmResult(status="error", conv=conv, error="чат уже закрыт.")
    is_finder = actor_id == conv.finder_id
    peer_id = conv.owner_id if is_finder else conv.finder_id
    if await is_blocked_pair(conn, actor_id, peer_id, conv.listing_id):
        return DmResult(status="error", conv=conv, error="диалог недоступен.")

    peer_contact = conv.owner_dm_contact if is_finder else conv.finder_dm_contact
    my_existing = conv.finder_dm_contact if is_finder else conv.owner_dm_contact
    if conv.dm_shared:
        return DmResult(status="already_shared", conv=conv, peer_contact=peer_contact)

    if my_existing and not peer_contact:
        return DmResult(status="waiting_peer", conv=conv)

    my_contact = manual_contact.strip()[:160]
    if not my_contact:
        acct = (
            await conn.execute(
                text("SELECT platform, handle FROM user_accounts WHERE id=:id"),
                {"id": actor_id},
            )
        ).one_or_none()
        if acct:
            my_contact = format_account_contact(str(acct.platform), str(acct.handle))
    if len(my_contact) < 2:
        return DmResult(status="need_contact", conv=conv)

    col = "finder_dm_contact" if is_finder else "owner_dm_contact"
    both_agreed = bool(peer_contact)
    updated_row = (
        (
            await conn.execute(
                text(f"""
        UPDATE conversations
        SET {col}=:contact, dm_shared=:shared
        WHERE id=:id
        RETURNING id, claim_id, listing_id, finder_id, owner_id, status, blocked_by,
                  finder_dm_contact, owner_dm_contact, dm_shared
    """),
                {"id": conv.id, "contact": my_contact, "shared": both_agreed},
            )
        )
        .mappings()
        .one()
    )
    updated = Conversation(**updated_row)

    if not both_agreed:
        await enqueue(
            conn,
            account_id=peer_id,
            kind="claim",
            dedup_key=f"dm:req:{conv.id}:{actor_id}:{token_hex(4)}",
            listing_id=conv.listing_id,
            conversation_id=conv.id,
            payload={
                "text": (
                    f"**💬 №{conv.listing_id} · собеседник предлагает перейти в лс**\n\n"
                    "если ты тоже согласен, я обменяю вас контактами.\n"
                    "если удобнее остаться анонимным — можно дальше писать здесь."
                ),
                "buttons": [
                    {
                        "label": "согласен, в лс",
                        "action": f"c:dm:{conv.id}",
                        "short": "согласен, в лс",
                    },
                    {
                        "label": "остаться в боте",
                        "action": f"c:dmno:{conv.id}",
                        "short": "остаться в боте",
                    },
                ],
            },
        )
        return DmResult(status="requested", conv=updated)

    peer_ret_label = "передал" if peer_id == conv.finder_id else "забрал находку"
    await enqueue(
        conn,
        account_id=peer_id,
        kind="claim",
        dedup_key=f"dm:shared:{conv.id}:{peer_id}",
        listing_id=conv.listing_id,
        conversation_id=conv.id,
        payload={
            "text": (
                f"✅ **№{conv.listing_id} · собеседник тоже согласен перейти в лс!**\n\n"
                f"контакт · **{my_contact}**\n\n"
                f"после передачи нажми **{peer_ret_label}**, чтобы объявление снялось с публикации."
            ),
            "buttons": [
                {
                    "label": peer_ret_label,
                    "action": f"c:ret:{conv.claim_id}",
                    "short": peer_ret_label,
                },
                {"label": "открыть чат", "action": f"c:chat:{conv.id}", "short": "открыть чат"},
            ],
        },
    )
    return DmResult(status="shared", conv=updated, peer_contact=peer_contact)


async def decline_dm(conn: AsyncConnection, conv_id: int, actor_id: int) -> tuple[bool, str]:
    """отказ от перехода в лс: сбрасывает нераскрытые контакты, переписка остаётся в боте."""
    row = (
        (
            await conn.execute(
                text("""
        SELECT id, claim_id, listing_id, finder_id, owner_id, status, blocked_by,
               finder_dm_contact, owner_dm_contact, dm_shared
        FROM conversations
        WHERE id=:id AND (finder_id=:actor OR owner_id=:actor)
        FOR UPDATE
    """),
                {"id": conv_id, "actor": actor_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return False, "чат не найден."
    conv = Conversation(**row)
    if conv.status != "open":
        return False, "чат уже закрыт."
    if conv.dm_shared:
        return False, "контакты уже были открыты по обоюдному согласию."
    had_request = bool(conv.finder_dm_contact or conv.owner_dm_contact)
    await conn.execute(
        text("UPDATE conversations SET finder_dm_contact='', owner_dm_contact='' WHERE id=:id"),
        {"id": conv.id},
    )
    if had_request:
        peer_id = conv.owner_id if actor_id == conv.finder_id else conv.finder_id
        await enqueue(
            conn,
            account_id=peer_id,
            kind="claim",
            dedup_key=f"dm:no:{conv.id}:{actor_id}:{token_hex(4)}",
            listing_id=conv.listing_id,
            conversation_id=conv.id,
            payload={
                "text": (
                    f"**💬 №{conv.listing_id} · остаёмся в чате бота**\n\n"
                    "собеседник предпочёл продолжить переписку здесь, через бота."
                ),
                "buttons": [
                    {"label": "открыть чат", "action": f"c:chat:{conv.id}", "short": "открыть чат"}
                ],
            },
        )
    return True, "остаёмся в анонимном чате бота."


async def propose_meeting(
    conn: AsyncConnection,
    conv_id: int,
    proposer_id: int,
    place: str,
    meeting_at: datetime,
) -> tuple[Meeting | None, str]:
    conv = await get_conversation(conn, conv_id, proposer_id)
    if not conv or conv.status != "open":
        return None, "диалог закрыт."
    peer = conv.owner_id if proposer_id == conv.finder_id else conv.finder_id
    if await is_blocked_pair(conn, proposer_id, peer, conv.listing_id):
        return None, "диалог недоступен."
    clean_place = place.strip()[:120]
    if len(clean_place) < 2:
        return None, "укажи место встречи."
    row = (
        (
            await conn.execute(
                text("""
        INSERT INTO meetings(conversation_id, proposer_id, place, meeting_at)
        VALUES (:cid, :prop, :place, :at)
        RETURNING id, conversation_id, proposer_id, place, meeting_at, status
    """),
                {"cid": conv.id, "prop": proposer_id, "place": clean_place, "at": meeting_at},
            )
        )
        .mappings()
        .one()
    )
    meeting = Meeting(**row)
    when_str = meeting.meeting_at.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M мск")
    await enqueue(
        conn,
        account_id=peer,
        kind="meeting",
        dedup_key=f"meet:prop:{meeting.id}",
        listing_id=conv.listing_id,
        conversation_id=conv.id,
        payload={
            "expires_at": meeting.meeting_at.isoformat(),
            "text": (
                f"№{conv.listing_id} · предложение встречи\n"
                f"место · {clean_place}\nвремя · {when_str}\n"
                "назначенная встреча не закрывает объявление."
            ),
            "buttons": [
                {"label": "подходит", "action": f"c:mok:{meeting.id}", "short": "подходит"},
                {
                    "label": "предложить другое время",
                    "action": f"c:meet:{conv.id}",
                    "short": "другое время",
                },
                {"label": "отмена", "action": f"c:mno:{meeting.id}", "short": "отмена"},
            ],
        },
    )
    return meeting, ""


async def respond_meeting(
    conn: AsyncConnection, meeting_id: int, actor_id: int, decision: str
) -> tuple[Meeting | None, str]:
    if decision not in ("accepted", "cancelled"):
        return None, "неизвестное действие."
    row = (
        await conn.execute(
            text("""
        SELECT m.id, m.conversation_id, m.proposer_id, m.place, m.meeting_at, m.status,
               c.listing_id, c.finder_id, c.owner_id, c.status AS conv_status
        FROM meetings m JOIN conversations c ON c.id = m.conversation_id
        WHERE m.id = :id AND (c.finder_id = :actor OR c.owner_id = :actor)
    """),
            {"id": meeting_id, "actor": actor_id},
        )
    ).one_or_none()
    if not row or row.conv_status != "open":
        return None, "встреча недоступна."
    if row.status not in ("proposed", "accepted"):
        return None, "предложение встречи уже закрыто."
    updated = (
        (
            await conn.execute(
                text("""
        UPDATE meetings SET status=:st, updated_at=now()
        WHERE id=:id RETURNING id, conversation_id, proposer_id, place, meeting_at, status
    """),
                {"id": meeting_id, "st": decision},
            )
        )
        .mappings()
        .one()
    )
    meeting = Meeting(**updated)
    peer = row.owner_id if actor_id == row.finder_id else row.finder_id
    when_str = meeting.meeting_at.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M мск")
    label = "подтвердил встречу" if decision == "accepted" else "отменил встречу"
    await enqueue(
        conn,
        account_id=int(peer),
        kind="meeting",
        dedup_key=f"meet:{decision}:{meeting.id}:{actor_id}",
        listing_id=int(row.listing_id),
        conversation_id=int(row.conversation_id),
        payload={
            "text": f"№{row.listing_id} · собеседник {label} ({meeting.place}, {when_str}).",
            "buttons": [
                {
                    "label": "открыть диалог",
                    "action": f"c:chat:{row.conversation_id}",
                    "short": "в диалог",
                }
            ],
        },
    )
    return meeting, ""


async def block_conversation(
    conn: AsyncConnection, conv_id: int, blocker_id: int
) -> tuple[bool, str]:
    conv = await get_conversation(conn, conv_id, blocker_id)
    if not conv:
        return False, "диалог не найден."
    peer = conv.owner_id if blocker_id == conv.finder_id else conv.finder_id
    await conn.execute(
        text("""
        INSERT INTO user_blocks(blocker_id, blocked_id, listing_id)
        VALUES (:blocker, :blocked, :lid) ON CONFLICT DO NOTHING
    """),
        {"blocker": blocker_id, "blocked": peer, "lid": conv.listing_id},
    )
    await conn.execute(
        text("""
        UPDATE conversations SET status='blocked', blocked_by=:blocker, closed_at=now()
        WHERE id=:id
    """),
        {"id": conv.id, "blocker": blocker_id},
    )
    await conn.execute(
        text("""
        UPDATE claims
        SET status='rejected', return_requested_by=NULL, return_requested_at=NULL,
            version=version+1, updated_at=now()
        WHERE id=:cid AND status IN ('pending','clarify','approved','disputed')
    """),
        {"cid": conv.claim_id},
    )
    await conn.execute(
        text("""
        UPDATE listings SET status='active', version=version+1
        WHERE id=:lid AND status IN ('agreed','pending_confirm')
    """),
        {"lid": conv.listing_id},
    )
    await conn.execute(
        text("""
        UPDATE messages SET delivery_status='cancelled'
        WHERE conversation_id=:cid AND delivery_status='pending'
    """),
        {"cid": conv.id},
    )
    await conn.execute(
        text("""
        UPDATE notifications SET status='cancelled'
        WHERE conversation_id=:cid AND status IN ('pending','deferred')
    """),
        {"cid": conv.id},
    )
    return (
        True,
        (
            f"собеседник заблокирован по объявлению №{conv.listing_id}. "
            "переписка остановлена, но по другим постам блокировки нет."
        ),
    )


async def notify_storage_participants(
    conn: AsyncConnection, listing_id: int, storage_summary: str
) -> int:
    """уведомляет участников активных откликов о смене места хранения вещи."""
    rows = (
        await conn.execute(
            text("""
        SELECT id, claimant_id FROM claims
        WHERE listing_id=:lid AND status IN ('pending','clarify','approved')
    """),
            {"lid": listing_id},
        )
    ).all()
    sent = 0
    for r in rows:
        ok = await enqueue(
            conn,
            account_id=int(r.claimant_id),
            kind="storage_change",
            dedup_key=f"storage:{listing_id}:{r.id}:{hash(storage_summary) & 0xFFFFFFFF}",
            listing_id=listing_id,
            payload={
                "text": f"автор №{listing_id} изменил место хранения:\n{storage_summary}",
                "buttons": [
                    {
                        "label": f"открыть №{listing_id}",
                        "action": f"open:{listing_id}",
                        "short": f"№{listing_id}",
                    }
                ],
            },
        )
        if ok:
            sent += 1
    return sent

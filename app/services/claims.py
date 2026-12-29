"""отклики, проверка владельца, лимиты попыток, конкурентные заявки и возврат."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.settings import Settings
from app.domain.items import Item
from app.domain.storage import MOSCOW, public_title, sensitive
from app.services.notifications import enqueue
from app.services.subscriptions import disable_for_listing


@dataclass(frozen=True)
class Claim:
    id: int
    listing_id: int
    linked_listing_id: int | None
    claimant_id: int
    owner_id: int
    direction: str
    offer_mode: str
    answer_text: str
    clarify_question: str
    clarify_answer: str
    status: str
    return_requested_by: int | None
    return_requested_at: datetime | None
    version: int


@dataclass(frozen=True)
class ClaimResult:
    claim: Claim | None = None
    conversation_id: int | None = None
    error: str = ""
    code: str = "ok"


CLAIM_COLS = """id, listing_id, linked_listing_id, claimant_id, owner_id, direction, offer_mode,
    answer_text, clarify_question, clarify_answer, status, return_requested_by, return_requested_at, version"""


async def is_blocked_pair(conn: AsyncConnection, a: int, b: int, listing_id: int) -> bool:
    return bool(
        await conn.scalar(
            text("""
        SELECT true FROM user_blocks
        WHERE listing_id=:lid
          AND ((blocker_id=:a AND blocked_id=:b) OR (blocker_id=:b AND blocked_id=:a))
    """),
            {"lid": listing_id, "a": a, "b": b},
        )
    )


async def _load_item(conn: AsyncConnection, listing_id: int) -> Item | None:
    row = (
        (
            await conn.execute(
                text("""
        SELECT id, author_id, title, place, storage, version, status, found_on, inventoried_on,
               features, published_at, kind, resolution, staff_confirmed, needs_check, merged_into_id,
               storage_info
        FROM listings WHERE id=:id
    """),
                {"id": listing_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    return Item(**row) if row else None


async def get_claim(conn: AsyncConnection, claim_id: int, actor_id: int) -> Claim | None:
    """возвращает отклик только участнику (автору или заявителю)."""
    row = (
        (
            await conn.execute(
                text(f"""
        SELECT {CLAIM_COLS} FROM claims
        WHERE id=:id AND (claimant_id=:actor OR owner_id=:actor)
    """),
                {"id": claim_id, "actor": actor_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    return Claim(**row) if row else None


async def list_claims(conn: AsyncConnection, actor_id: int, offset: int = 0) -> list[Claim]:
    rows = await conn.execute(
        text(f"""
        SELECT {CLAIM_COLS} FROM claims
        WHERE claimant_id=:actor OR owner_id=:actor
        ORDER BY updated_at DESC, id DESC LIMIT 6 OFFSET :offset
    """),
        {"actor": actor_id, "offset": offset},
    )
    return [Claim(**r) for r in rows.mappings()]


async def create_claim(
    conn: AsyncConnection,
    *,
    listing_id: int,
    claimant_id: int,
    answer_text: str = "это моя вещь",
    direction: str = "owner_claims_found",
    offer_mode: str = "",
    linked_listing_id: int | None = None,
    settings: Settings | None = None,
) -> ClaimResult:
    cfg = settings or Settings()
    answer = (answer_text.strip() or "это моя вещь")[:500]
    item = await _load_item(conn, listing_id)
    if not item:
        return ClaimResult(error="объявление не найдено.", code="not_found")
    if item.author_id == claimant_id:
        return ClaimResult(error="это твоё собственное объявление.", code="own")
    if item.status == "agreed":
        return ClaimResult(
            error="по этой вещи уже договариваются. сообщить, если она снова будет доступна?",
            code="agreed",
        )
    if item.status != "active":
        return ClaimResult(error="объявление уже недоступно.", code="closed")
    if await is_blocked_pair(conn, claimant_id, item.author_id, listing_id):
        return ClaimResult(error="отклик по этому объявлению недоступен.", code="blocked")

    # идемпотентность: повторный отклик на ту же вещь возвращает открытую заявку
    existing = (
        (
            await conn.execute(
                text(f"""
        SELECT {CLAIM_COLS} FROM claims
        WHERE listing_id=:lid AND claimant_id=:actor AND status IN ('pending','clarify','approved')
    """),
                {"lid": listing_id, "actor": claimant_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if existing:
        return ClaimResult(claim=Claim(**existing), code="duplicate")

    # лимиты попыток: 2 попытки на ценную вещь и 5 новых заявок за 24 часа
    if sensitive(item):
        attempts = int(
            await conn.scalar(
                text("SELECT count(*) FROM claims WHERE listing_id=:lid AND claimant_id=:actor"),
                {"lid": listing_id, "actor": claimant_id},
            )
            or 0
        )
        if attempts >= cfg.claim_valuable_limit:
            return ClaimResult(
                error="исчерпан лимит попыток по этой ценной вещи.", code="valuable_limit"
            )
    daily = int(
        await conn.scalar(
            text("""
        SELECT count(*) FROM claims
        WHERE claimant_id=:actor AND created_at >= now() - interval '24 hours'
    """),
            {"actor": claimant_id},
        )
        or 0
    )
    if daily >= cfg.claim_daily_limit:
        return ClaimResult(
            error="достигнут суточный лимит новых откликов. попробуй позже.", code="daily_limit"
        )

    if linked_listing_id is not None:
        linked_ok = await conn.scalar(
            text("""
            SELECT true FROM listings
            WHERE id=:id AND author_id=:actor AND status='active'
        """),
            {"id": linked_listing_id, "actor": claimant_id},
        )
        if not linked_ok:
            linked_listing_id = None

    row = (
        (
            await conn.execute(
                text(f"""
        INSERT INTO claims(
            listing_id, linked_listing_id, claimant_id, owner_id,
            direction, offer_mode, answer_text
        )
        VALUES (:lid, :linked, :claimant, :owner, :dir, :mode, :ans)
        RETURNING {CLAIM_COLS}
    """),
                {
                    "lid": listing_id,
                    "linked": linked_listing_id,
                    "claimant": claimant_id,
                    "owner": item.author_id,
                    "dir": direction,
                    "mode": offer_mode,
                    "ans": answer,
                },
            )
        )
        .mappings()
        .one()
    )
    claim = Claim(**row)

    # уведомляем автора объявления без лишних шагов и вопросов
    if direction == "finder_offers_lost":
        header = (
            f"**📩 новый отклик по №{listing_id}**\n\n"
            f"по твоему поиску ({public_title(item)}) отозвался нашедший.\n"
            "открыть чат через бота?"
        )
    else:
        header = (
            f"**📩 новый отклик по №{listing_id}**\n\n"
            f"вещь · **{public_title(item)}**\n"
            "кто-то отметил, что это его вещь. можно пообщаться через бота "
            "(или перейти в лс по обоюдному согласию)."
        )
    key = f"{claim.id}:{claim.version}"
    await enqueue(
        conn,
        account_id=item.author_id,
        kind="claim",
        dedup_key=f"claim:new:{claim.id}",
        listing_id=listing_id,
        payload={
            "text": header,
            "buttons": [
                {"label": "открыть чат", "action": f"c:ok:{key}", "short": "открыть чат"},
                {"label": "не то", "action": f"c:no:{key}", "short": "не то"},
            ],
        },
    )
    return ClaimResult(claim=claim, code="created")


async def claim_and_request_return(
    conn: AsyncConnection,
    *,
    listing_id: int,
    claimant_id: int,
    settings: Settings | None = None,
) -> ClaimResult:
    """кнопка «забрал находку» с карточки: шлёт автору подтверждение передачи для снятия поста."""
    cfg = settings or Settings()
    item = await _load_item(conn, listing_id)
    if not item:
        return ClaimResult(error="объявление не найдено.", code="not_found")
    if item.kind != "found":
        return ClaimResult(error="это действие доступно только для находок.", code="stale")
    if item.author_id == claimant_id:
        return ClaimResult(error="для своего объявления нажми «снять».", code="own")
    if await is_blocked_pair(conn, claimant_id, item.author_id, listing_id):
        return ClaimResult(error="действие по этому объявлению недоступно.", code="blocked")

    existing_row = (
        (
            await conn.execute(
                text(f"""
        SELECT {CLAIM_COLS} FROM claims
        WHERE listing_id=:lid AND claimant_id=:actor
          AND status IN ('pending','clarify','approved','disputed')
        ORDER BY id DESC LIMIT 1
        FOR UPDATE
    """),
                {"lid": listing_id, "actor": claimant_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if existing_row:
        existing = Claim(**existing_row)
        if existing.status in ("approved", "disputed"):
            return await request_or_confirm_return(conn, existing.id, claimant_id)
        if existing.return_requested_by == claimant_id:
            return ClaimResult(claim=existing, code="waiting_peer")
        if item.status not in ("active", "pending_confirm"):
            if item.status == "agreed":
                return ClaimResult(
                    error="по этой вещи уже договариваются. сообщить, если она снова будет доступна?",
                    code="agreed",
                )
            return ClaimResult(error="объявление уже недоступно.", code="closed")
        updated_row = (
            (
                await conn.execute(
                    text(f"""
            UPDATE claims
            SET return_requested_by=:actor, return_requested_at=now(),
                version=version+1, updated_at=now()
            WHERE id=:id RETURNING {CLAIM_COLS}
        """),
                    {"id": existing.id, "actor": claimant_id},
                )
            )
            .mappings()
            .one()
        )
        claim = Claim(**updated_row)
    else:
        if item.status in ("agreed", "pending_confirm"):
            return ClaimResult(
                error="по этой вещи уже договариваются. сообщить, если она снова будет доступна?",
                code="agreed",
            )
        if item.status != "active":
            return ClaimResult(error="объявление уже недоступно.", code="closed")
        if sensitive(item):
            attempts = int(
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM claims WHERE listing_id=:lid AND claimant_id=:actor"
                    ),
                    {"lid": listing_id, "actor": claimant_id},
                )
                or 0
            )
            if attempts >= cfg.claim_valuable_limit:
                return ClaimResult(
                    error="исчерпан лимит попыток по этой ценной вещи.", code="valuable_limit"
                )
        daily = int(
            await conn.scalar(
                text("""
            SELECT count(*) FROM claims
            WHERE claimant_id=:actor AND created_at >= now() - interval '24 hours'
        """),
                {"actor": claimant_id},
            )
            or 0
        )
        if daily >= cfg.claim_daily_limit:
            return ClaimResult(
                error="достигнут суточный лимит новых откликов. попробуй позже.", code="daily_limit"
            )
        inserted_row = (
            (
                await conn.execute(
                    text(f"""
            INSERT INTO claims(
                listing_id, claimant_id, owner_id, direction, answer_text,
                return_requested_by, return_requested_at
            )
            VALUES (:lid, :claimant, :owner, 'owner_claims_found', 'забрал находку',
                    :claimant, now())
            RETURNING {CLAIM_COLS}
        """),
                    {"lid": listing_id, "claimant": claimant_id, "owner": item.author_id},
                )
            )
            .mappings()
            .one()
        )
        claim = Claim(**inserted_row)

    await conn.execute(
        text("""
        UPDATE listings SET status='pending_confirm', version=version+1
        WHERE id=:lid AND status IN ('active','agreed')
    """),
        {"lid": listing_id},
    )
    await enqueue(
        conn,
        account_id=item.author_id,
        kind="return",
        dedup_key=f"ret:took:{claim.id}:{claim.version}",
        listing_id=listing_id,
        payload={
            "text": (
                f"**🔔 подтверди передачу №{listing_id}**\n\n"
                f"вещь · **{public_title(item)}**\n"
                "ищущий нажал **забрал находку**.\n"
                "если вещь действительно передана, нажми **подтвердить** — объявление снимется с публикации."
            ),
            "buttons": [
                {"label": "подтвердить", "action": f"c:retok:{claim.id}", "short": "подтвердить"},
                {
                    "label": "открыть чат",
                    "action": f"c:ok:{claim.id}:{claim.version}",
                    "short": "открыть чат",
                },
                {
                    "label": "ещё не забрали",
                    "action": f"c:retno:{claim.id}",
                    "short": "не забрали",
                },
            ],
        },
    )
    return ClaimResult(claim=claim, code="requested")


async def add_waitlist(conn: AsyncConnection, listing_id: int, account_id: int) -> bool:
    inserted = await conn.scalar(
        text("""
        INSERT INTO claim_waitlist(listing_id, account_id)
        VALUES (:lid, :actor) ON CONFLICT DO NOTHING RETURNING true
    """),
        {"lid": listing_id, "actor": account_id},
    )
    return bool(inserted)


async def clarify_claim(
    conn: AsyncConnection, claim_id: int, version: int, actor_id: int, question: str
) -> ClaimResult:
    q = question.strip()[:300]
    if not q:
        return ClaimResult(error="напиши уточняющий вопрос.", code="empty")
    row = (
        (
            await conn.execute(
                text(f"""
        UPDATE claims
        SET status='clarify', clarify_question=:q, version=version+1, updated_at=now()
        WHERE id=:id AND owner_id=:actor AND version=:v AND status='pending' AND clarify_question=''
        RETURNING {CLAIM_COLS}
    """),
                {"id": claim_id, "actor": actor_id, "v": version, "q": q},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return ClaimResult(error="отклик уже изменился или уточнение уже отправлено.", code="stale")
    claim = Claim(**row)
    await enqueue(
        conn,
        account_id=claim.claimant_id,
        kind="claim",
        dedup_key=f"claim:clarify:{claim.id}:{claim.version}",
        listing_id=claim.listing_id,
        payload={
            "text": f"автор №{claim.listing_id} задал уточняющий вопрос:\n«{q}»",
            "buttons": [
                {
                    "label": "ответить",
                    "action": f"c:ans:{claim.id}:{claim.version}",
                    "short": "ответить",
                },
                {
                    "label": "отозвать заявку",
                    "action": f"c:wd:{claim.id}:{claim.version}",
                    "short": "отозвать",
                },
            ],
        },
    )
    return ClaimResult(claim=claim)


async def answer_clarify(
    conn: AsyncConnection, claim_id: int, version: int, actor_id: int, answer: str
) -> ClaimResult:
    ans = answer.strip()[:500]
    if not ans:
        return ClaimResult(error="напиши ответ.", code="empty")
    row = (
        (
            await conn.execute(
                text(f"""
        UPDATE claims
        SET status='pending', clarify_answer=:ans, version=version+1, updated_at=now()
        WHERE id=:id AND claimant_id=:actor AND version=:v AND status='clarify'
        RETURNING {CLAIM_COLS}
    """),
                {"id": claim_id, "actor": actor_id, "v": version, "ans": ans},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return ClaimResult(error="отклик уже изменился.", code="stale")
    claim = Claim(**row)
    key = f"{claim.id}:{claim.version}"
    await enqueue(
        conn,
        account_id=claim.owner_id,
        kind="claim",
        dedup_key=f"claim:clarify_ans:{claim.id}:{claim.version}",
        listing_id=claim.listing_id,
        payload={
            "text": f"ответ на уточнение по №{claim.listing_id}:\n«{ans}»",
            "buttons": [
                {"label": "совпадает, открыть чат", "action": f"c:ok:{key}", "short": "совпадает"},
                {"label": "не совпадает", "action": f"c:no:{key}", "short": "не то"},
            ],
        },
    )
    return ClaimResult(claim=claim)


async def approve_claim(
    conn: AsyncConnection, claim_id: int, version: int, actor_id: int
) -> ClaimResult:
    """одобрение отклика с блокировкой объявления: не допускает двух договорённостей."""
    claim_row = (
        (
            await conn.execute(
                text(f"SELECT {CLAIM_COLS} FROM claims WHERE id=:id FOR UPDATE"),
                {"id": claim_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not claim_row:
        return ClaimResult(error="отклик не найден.", code="not_found")
    claim = Claim(**claim_row)
    if claim.owner_id != actor_id:
        return ClaimResult(
            error="подтвердить отклик может только автор объявления.", code="forbidden"
        )
    if claim.status == "approved":
        conv_id = await conn.scalar(
            text("SELECT id FROM conversations WHERE claim_id=:cid"), {"cid": claim.id}
        )
        return ClaimResult(
            claim=claim, conversation_id=int(conv_id) if conv_id else None, code="duplicate"
        )
    if claim.version != version or claim.status not in ("pending", "clarify"):
        return ClaimResult(error="отклик уже изменился.", code="stale")

    # блокируем строку объявления FOR UPDATE, чтобы конкурентные одобрения сериализовались
    listing_row = (
        await conn.execute(
            text("SELECT id, kind, status, version FROM listings WHERE id=:id FOR UPDATE"),
            {"id": claim.listing_id},
        )
    ).one_or_none()
    if listing_row is None or not (
        listing_row.status == "active"
        or (listing_row.status == "pending_confirm" and claim.return_requested_by is not None)
    ):
        return ClaimResult(
            error="по этой вещи уже есть активная договорённость или она недоступна.",
            code="conflict",
        )
    if await is_blocked_pair(conn, claim.owner_id, claim.claimant_id, claim.listing_id):
        return ClaimResult(
            error="нельзя открыть диалог с заблокированным пользователем.", code="blocked"
        )

    try:
        async with conn.begin_nested():
            updated_row = (
                (
                    await conn.execute(
                        text(f"""
                UPDATE claims
                SET status='approved', return_requested_by=NULL, return_requested_at=NULL,
                    version=version+1, updated_at=now()
                WHERE id=:id AND version=:v AND status IN ('pending','clarify')
                RETURNING {CLAIM_COLS}
            """),
                        {"id": claim.id, "v": version},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if not updated_row:
                return ClaimResult(error="отклик уже изменился.", code="stale")
            await conn.execute(
                text("UPDATE listings SET status='agreed', version=version+1 WHERE id=:id"),
                {"id": claim.listing_id},
            )
            finder_id = (
                claim.owner_id if claim.direction == "owner_claims_found" else claim.claimant_id
            )
            owner_id = (
                claim.claimant_id if claim.direction == "owner_claims_found" else claim.owner_id
            )
            conv_id = await conn.scalar(
                text("""
                INSERT INTO conversations(claim_id, listing_id, finder_id, owner_id)
                VALUES (:cid, :lid, :finder, :owner) RETURNING id
            """),
                {
                    "cid": claim.id,
                    "lid": claim.listing_id,
                    "finder": finder_id,
                    "owner": owner_id,
                },
            )
    except IntegrityError:
        return ClaimResult(
            error="по этой вещи уже договорились с другим человеком.", code="conflict"
        )

    approved = Claim(**updated_row)
    assert conv_id is not None
    await enqueue(
        conn,
        account_id=approved.claimant_id,
        kind="claim",
        dedup_key=f"claim:approved:{approved.id}",
        listing_id=approved.listing_id,
        conversation_id=int(conv_id),
        payload={
            "text": (
                f"**💬 по №{approved.listing_id} открыт чат через бота!**\n\n"
                "бот не передаёт твой профиль. при желании вы сможете перейти в лс по обоюдному согласию."
            ),
            "buttons": [
                {
                    "label": "открыть чат",
                    "action": f"c:chat:{int(conv_id)}",
                    "short": "открыть чат",
                },
            ],
        },
    )
    return ClaimResult(claim=approved, conversation_id=int(conv_id))


async def reject_claim(
    conn: AsyncConnection, claim_id: int, version: int, actor_id: int
) -> ClaimResult:
    row = (
        (
            await conn.execute(
                text(f"""
        UPDATE claims SET status='rejected', version=version+1, updated_at=now()
        WHERE id=:id AND owner_id=:actor AND version=:v AND status IN ('pending','clarify')
        RETURNING {CLAIM_COLS}
    """),
                {"id": claim_id, "actor": actor_id, "v": version},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return ClaimResult(error="отклик уже изменился или недоступен.", code="stale")
    claim = Claim(**row)
    await enqueue(
        conn,
        account_id=claim.claimant_id,
        kind="claim",
        dedup_key=f"claim:rejected:{claim.id}",
        listing_id=claim.listing_id,
        payload={
            "text": f"автор №{claim.listing_id} отметил, что описание не совпало. попробуй посмотреть другие находки.",
            "buttons": [{"label": "все потеряшки", "action": "latest", "short": "каталог"}],
        },
    )
    return ClaimResult(claim=claim)


async def withdraw_claim(
    conn: AsyncConnection, claim_id: int, version: int, actor_id: int
) -> ClaimResult:
    row = (
        (
            await conn.execute(
                text(f"""
        UPDATE claims SET status='withdrawn', version=version+1, updated_at=now()
        WHERE id=:id AND claimant_id=:actor AND version=:v AND status IN ('pending','clarify')
        RETURNING {CLAIM_COLS}
    """),
                {"id": claim_id, "actor": actor_id, "v": version},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return ClaimResult(error="отклик уже нельзя отозвать.", code="stale")
    return ClaimResult(claim=Claim(**row))


async def cancel_agreement(
    conn: AsyncConnection, claim_id: int, version: int, actor_id: int
) -> ClaimResult:
    """отменяет договорённость, закрывает диалог и возвращает вещь в активный каталог."""
    row = (
        (
            await conn.execute(
                text(f"""
        SELECT {CLAIM_COLS} FROM claims
        WHERE id=:id AND (owner_id=:actor OR claimant_id=:actor) FOR UPDATE
    """),
                {"id": claim_id, "actor": actor_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return ClaimResult(error="отклик не найден.", code="not_found")
    claim = Claim(**row)
    if claim.version != version or claim.status not in ("approved", "disputed"):
        return ClaimResult(error="договорённость уже изменилась.", code="stale")

    updated = (
        (
            await conn.execute(
                text(f"""
        UPDATE claims SET status='cancelled', return_requested_by=NULL,
            return_requested_at=NULL, version=version+1, updated_at=now()
        WHERE id=:id RETURNING {CLAIM_COLS}
    """),
                {"id": claim.id},
            )
        )
        .mappings()
        .one()
    )
    await conn.execute(
        text("""
        UPDATE listings SET status='active', version=version+1
        WHERE id=:lid AND status IN ('agreed','pending_confirm')
    """),
        {"lid": claim.listing_id},
    )
    conv_id = await conn.scalar(
        text("""
        UPDATE conversations SET status='closed', closed_at=now()
        WHERE claim_id=:cid RETURNING id
    """),
        {"cid": claim.id},
    )
    if conv_id is not None:
        await conn.execute(
            text("""
            UPDATE notifications SET status='cancelled'
            WHERE conversation_id=:cid AND status IN ('pending','deferred')
        """),
            {"cid": int(conv_id)},
        )
    peer = claim.claimant_id if actor_id == claim.owner_id else claim.owner_id
    await enqueue(
        conn,
        account_id=peer,
        kind="return",
        dedup_key=f"claim:cancelled:{claim.id}",
        listing_id=claim.listing_id,
        payload={
            "text": f"договорённость по №{claim.listing_id} отменена. диалог закрыт, поиск возобновлён.",
            "buttons": [{"label": "все потеряшки", "action": "latest", "short": "каталог"}],
        },
    )
    # уведомляем ожидавших из claim_waitlist
    waiters = (
        await conn.scalars(
            text("DELETE FROM claim_waitlist WHERE listing_id=:lid RETURNING account_id"),
            {"lid": claim.listing_id},
        )
    ).all()
    for waiter_id in waiters:
        await enqueue(
            conn,
            account_id=int(waiter_id),
            kind="claim",
            dedup_key=f"wait:{claim.listing_id}:{waiter_id}:{claim.id}",
            listing_id=claim.listing_id,
            payload={
                "text": f"объявление №{claim.listing_id} снова доступно в каталоге.",
                "buttons": [
                    {
                        "label": f"открыть №{claim.listing_id}",
                        "action": f"open:{claim.listing_id}",
                        "short": f"№{claim.listing_id}",
                    }
                ],
            },
        )
    return ClaimResult(claim=Claim(**updated))


async def request_or_confirm_return(
    conn: AsyncConnection, claim_id: int, actor_id: int
) -> ClaimResult:
    """двустороннее подтверждение возврата из рук в руки с защитой от двойного закрытия."""
    row = (
        (
            await conn.execute(
                text(f"""
        SELECT {CLAIM_COLS} FROM claims
        WHERE id=:id AND (owner_id=:actor OR claimant_id=:actor) FOR UPDATE
    """),
                {"id": claim_id, "actor": actor_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return ClaimResult(error="отклик не найден.", code="not_found")
    claim = Claim(**row)
    if claim.status == "returned":
        return ClaimResult(claim=claim, code="already_returned")
    if claim.return_requested_by is None:
        if claim.status not in ("approved", "disputed"):
            return ClaimResult(
                error="подтвердить возврат можно только по активной договорённости.", code="stale"
            )
    elif claim.status not in ("pending", "clarify", "approved", "disputed"):
        return ClaimResult(
            error="подтвердить возврат можно только по активной договорённости.", code="stale"
        )

    peer = claim.claimant_id if actor_id == claim.owner_id else claim.owner_id

    # первый шаг: инициатор отмечает передачу
    if claim.return_requested_by is None:
        updated = (
            (
                await conn.execute(
                    text(f"""
            UPDATE claims
            SET return_requested_by=:actor, return_requested_at=now(),
                status='approved', version=version+1, updated_at=now()
            WHERE id=:id RETURNING {CLAIM_COLS}
        """),
                    {"id": claim.id, "actor": actor_id},
                )
            )
            .mappings()
            .one()
        )
        await conn.execute(
            text("""
            UPDATE listings SET status='pending_confirm', version=version+1
            WHERE id=:lid AND status IN ('agreed','active')
        """),
            {"lid": claim.listing_id},
        )
        item = await _load_item(conn, claim.listing_id)
        title = public_title(item) if item else f"№{claim.listing_id}"
        finder_id = claim.owner_id if claim.direction == "owner_claims_found" else claim.claimant_id
        if actor_id != finder_id:
            req_text = (
                f"**🔔 подтверди передачу №{claim.listing_id}**\n\n"
                f"вещь · **{title}**\n"
                "ищущий нажал **забрал находку**.\n"
                "если всё верно, нажми **подтвердить** — объявление снимется с публикации."
            )
        else:
            req_text = (
                f"**🔔 подтверди возврат №{claim.listing_id}**\n\n"
                f"вещь · **{title}**\n"
                "нашедший отметил передачу вещи. нажми **подтвердить**, чтобы снять объявление."
            )
        await enqueue(
            conn,
            account_id=peer,
            kind="return",
            dedup_key=f"ret:req:{claim.id}:{int(updated['version'])}",
            listing_id=claim.listing_id,
            payload={
                "text": req_text,
                "buttons": [
                    {
                        "label": "подтвердить",
                        "action": f"c:retok:{claim.id}",
                        "short": "подтвердить",
                    },
                    {
                        "label": "открыть чат",
                        "action": f"c:cby:{claim.id}",
                        "short": "открыть чат",
                    },
                    {
                        "label": "ещё не передали",
                        "action": f"c:retno:{claim.id}",
                        "short": "не передали",
                    },
                ],
            },
        )
        return ClaimResult(claim=Claim(**updated), code="requested")

    # тот же участник нажал повторно — не закрываем в одиночку
    if claim.return_requested_by == actor_id:
        return ClaimResult(claim=claim, code="waiting_peer")

    # второй шаг: вторая сторона подтверждает возврат
    ids_to_lock = sorted(
        {claim.listing_id, *([claim.linked_listing_id] if claim.linked_listing_id else [])}
    )
    await conn.execute(
        text("SELECT id FROM listings WHERE id = ANY(:ids) ORDER BY id FOR UPDATE"),
        {"ids": ids_to_lock},
    )
    updated = (
        (
            await conn.execute(
                text(f"""
        UPDATE claims SET status='returned', version=version+1, updated_at=now()
        WHERE id=:id RETURNING {CLAIM_COLS}
    """),
                {"id": claim.id},
            )
        )
        .mappings()
        .one()
    )
    for lid in ids_to_lock:
        await conn.execute(
            text("""
            UPDATE listings SET status='returned', resolution='bot', version=version+1
            WHERE id=:lid AND status IN ('active','agreed','pending_confirm')
        """),
            {"lid": lid},
        )
        await disable_for_listing(conn, lid)
        await conn.execute(
            text("""
            UPDATE notifications SET status='cancelled'
            WHERE listing_id=:lid AND kind IN ('match','digest','reminder')
              AND status IN ('pending','deferred')
        """),
            {"lid": lid},
        )
    conv_id = await conn.scalar(
        text(
            "UPDATE conversations SET status='closed', closed_at=now() WHERE claim_id=:cid RETURNING id"
        ),
        {"cid": claim.id},
    )
    if conv_id is not None:
        await conn.execute(
            text("""
            UPDATE notifications SET status='cancelled'
            WHERE conversation_id=:cid AND status IN ('pending','deferred')
        """),
            {"cid": int(conv_id)},
        )
    # подтвердивший участник уже видит экран подтверждения в ответе на кнопку — уведомляем только вторую сторону
    await enqueue(
        conn,
        account_id=peer,
        kind="return",
        dedup_key=f"ret:done:{claim.id}:{peer}",
        listing_id=claim.listing_id,
        payload={
            "text": (
                f"✅ **возврат по №{claim.listing_id} подтверждён!**\n\n"
                "объявление снято с публикации. спасибо, что помогли вернуть вещь."
            ),
            "buttons": [{"label": "в меню", "action": "home", "short": "в меню"}],
        },
    )
    return ClaimResult(claim=Claim(**updated), code="returned")


async def dispute_return(conn: AsyncConnection, claim_id: int, actor_id: int) -> ClaimResult:
    """«ещё не передали» / «ещё не забрали»: отменяет ожидание, не закрывает пост."""
    row = (
        (
            await conn.execute(
                text(f"""
        SELECT {CLAIM_COLS} FROM claims
        WHERE id=:id AND (owner_id=:actor OR claimant_id=:actor) FOR UPDATE
    """),
                {"id": claim_id, "actor": actor_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return ClaimResult(error="отклик не найден.", code="not_found")
    claim = Claim(**row)
    if claim.status == "returned":
        return ClaimResult(
            error="возврат уже подтверждён обеими сторонами.", code="already_returned"
        )
    if claim.return_requested_by is None:
        return ClaimResult(error="нет активного запроса на подтверждение.", code="stale")

    has_conv = bool(
        await conn.scalar(
            text("SELECT true FROM conversations WHERE claim_id=:cid"), {"cid": claim.id}
        )
    )
    next_claim_status = "disputed" if has_conv else "rejected"
    next_listing_status = "agreed" if has_conv else "active"
    updated = (
        (
            await conn.execute(
                text(f"""
        UPDATE claims
        SET status=:st, return_requested_by=NULL, return_requested_at=NULL,
            version=version+1, updated_at=now()
        WHERE id=:id RETURNING {CLAIM_COLS}
    """),
                {"id": claim.id, "st": next_claim_status},
            )
        )
        .mappings()
        .one()
    )
    await conn.execute(
        text("""
        UPDATE listings SET status=:lst, version=version+1
        WHERE id=:lid AND status='pending_confirm'
    """),
        {"lid": claim.listing_id, "lst": next_listing_status},
    )
    peer = claim.claimant_id if actor_id == claim.owner_id else claim.owner_id
    if has_conv:
        await enqueue(
            conn,
            account_id=peer,
            kind="return",
            dedup_key=f"ret:dispute:{claim.id}:{int(updated['version'])}",
            listing_id=claim.listing_id,
            payload={
                "text": (
                    f"собеседник по №{claim.listing_id} отметил «ещё не передали». "
                    "можно продолжить диалог, отменить договорённость или обратиться к модератору."
                ),
                "buttons": [
                    {
                        "label": "отменить договорённость",
                        "action": f"c:cancel:{claim.id}:{int(updated['version'])}",
                        "short": "отменить",
                    },
                    {
                        "label": "пожаловаться",
                        "action": f"g:rep:claim:{claim.id}",
                        "short": "модератору",
                    },
                ],
            },
        )
        return ClaimResult(claim=Claim(**updated), code="disputed")

    await enqueue(
        conn,
        account_id=peer,
        kind="return",
        dedup_key=f"ret:dispute:{claim.id}:{int(updated['version'])}",
        listing_id=claim.listing_id,
        payload={
            "text": (
                f"автор №{claim.listing_id} отметил, что передача пока не подтверждена.\n"
                "если это твоя вещь, открой карточку и нажми «это моя вещь», чтобы написать автору."
            ),
            "buttons": [
                {
                    "label": f"открыть №{claim.listing_id}",
                    "action": f"open:{claim.listing_id}",
                    "short": f"№{claim.listing_id}",
                }
            ],
        },
    )
    return ClaimResult(claim=Claim(**updated), code="disputed_no_chat")


async def record_signal(
    conn: AsyncConnection,
    *,
    listing_id: int,
    sender_id: int,
    kind: str,
    note: str = "",
) -> tuple[bool, str]:
    """сигнал по чужой карточке на стойке или на месте. чужую запись не закрывает."""
    if kind not in ("picked_up", "not_there", "moved_to"):
        return False, "неизвестное действие."
    item = await _load_item(conn, listing_id)
    if not item or item.status != "active" or item.kind != "found":
        return False, "карточка недоступна."
    if item.author_id == sender_id:
        return False, "для своей карточки используй управление объявлением."
    clean_note = note.strip()[:200]
    await conn.execute(
        text("""
        INSERT INTO listing_signals(listing_id, sender_id, kind, note)
        VALUES (:lid, :sender, :kind, :note)
        ON CONFLICT (listing_id, sender_id, kind) DO UPDATE SET note = excluded.note
    """),
        {"lid": listing_id, "sender": sender_id, "kind": kind, "note": clean_note},
    )
    if kind == "not_there":
        await conn.execute(
            text("UPDATE listings SET needs_check=true WHERE id=:lid"), {"lid": listing_id}
        )
        # если 2+ независимых пользователя сообщили «там нет» — ставим на проверку модератору
        not_there_count = int(
            await conn.scalar(
                text(
                    "SELECT count(*) FROM listing_signals WHERE listing_id=:lid AND kind='not_there'"
                ),
                {"lid": listing_id},
            )
            or 0
        )
        if not_there_count >= 2:
            has_reports = await conn.scalar(
                text("SELECT to_regclass('public.reports') IS NOT NULL")
            )
            if has_reports:
                from app.services.moderation import create_report

                await create_report(
                    conn,
                    reporter_id=sender_id,
                    target_type="listing",
                    reason="wrong_place",
                    listing_id=listing_id,
                    details="несколько независимых сообщений «на месте не нашли»",
                )
        msg = f"по находке №{listing_id} сообщили, что на указанном месте вещи нет. проверь актуальность."
    elif kind == "moved_to":
        await conn.execute(
            text("UPDATE listings SET needs_check=true WHERE id=:lid"), {"lid": listing_id}
        )
        msg = (
            f"по находке №{listing_id} пользователь сообщил новое место (со слов пользователя): "
            f"{clean_note or 'передано сотруднику'}. проверь и обнови карточку."
        )
    else:
        msg = (
            f"пользователь отметил, что забрал вещь по №{listing_id}. "
            "карточка остаётся активной, пока ты или уполномоченный сотрудник не подтвердите возврат."
        )
    await enqueue(
        conn,
        account_id=item.author_id,
        kind="claim",
        dedup_key=f"sig:{listing_id}:{sender_id}:{kind}",
        listing_id=listing_id,
        payload={
            "text": msg,
            "buttons": [
                {
                    "label": f"открыть №{listing_id}",
                    "action": f"open:{listing_id}",
                    "short": f"№{listing_id}",
                }
            ],
        },
    )
    return True, "сообщение передано автору. чужая карточка не закрывается одним нажатием."


async def remind_pending_returns(conn: AsyncConnection, *, now: datetime | None = None) -> int:
    """через сутки без ответа на возврат — одно напоминание; молчание не закрывает вещь."""
    now_ts = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    cut = now_ts - timedelta(hours=24)
    rows = (
        await conn.execute(
            text("""
        SELECT id, listing_id, owner_id, claimant_id, return_requested_by
        FROM claims
        WHERE status IN ('approved','pending') AND return_requested_by IS NOT NULL
          AND return_requested_at <= :cut
          AND NOT EXISTS (
              SELECT 1 FROM reminders_sent
              WHERE entity_type='listing' AND entity_id=claims.listing_id
                AND reminder_kind='return_24h:' || claims.id::text
          )
    """),
            {"cut": cut},
        )
    ).all()
    count = 0
    for r in rows:
        peer = r.claimant_id if r.return_requested_by == r.owner_id else r.owner_id
        inserted = await conn.scalar(
            text("""
            INSERT INTO reminders_sent(entity_type, entity_id, reminder_kind)
            VALUES ('listing', :lid, :rk) ON CONFLICT DO NOTHING RETURNING true
        """),
            {"lid": r.listing_id, "rk": f"return_24h:{r.id}"},
        )
        if inserted:
            await enqueue(
                conn,
                account_id=int(peer),
                kind="reminder",
                dedup_key=f"ret:rem24h:{r.id}",
                listing_id=int(r.listing_id),
                payload={
                    "text": f"напоминание: по №{r.listing_id} ждут твоего подтверждения возврата.",
                    "buttons": [
                        {
                            "label": "подтверждаю",
                            "action": f"c:retok:{r.id}",
                            "short": "подтверждаю",
                        },
                        {
                            "label": "ещё не передали",
                            "action": f"c:retno:{r.id}",
                            "short": "не передали",
                        },
                    ],
                },
            )
            count += 1
    return count

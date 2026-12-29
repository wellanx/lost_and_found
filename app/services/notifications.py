"""журнал доставки, проверка актуальности перед отправкой, повторы и дневные сводки."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Self

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.settings import Platform
from app.domain.events import Button, Screen
from app.domain.storage import MOSCOW

RETRY_DELAYS_SEC = (10, 30, 120, 600, 1800)


class TransientDeliveryError(Exception):
    """временная ошибка сети или лимита платформы — можно повторить."""


class PermanentDeliveryError(Exception):
    """постоянная ошибка (бот заблокирован, неверный чат) — повтор не нужен."""


class UnknownDeliveryError(Exception):
    """запрос ушёл, но ответ не получен — возможен дубль при слепом повторе."""


class DeliveryTarget(str):
    """chat_id с привязанным external_id аккаунта для подписи кнопок time."""

    actor: str

    def __new__(cls, chat_id: str, actor: str = "") -> Self:
        obj = super().__new__(cls, chat_id)
        obj.actor = actor
        return obj


type Sender = Callable[[Platform, str, Screen], Awaitable[None]]


@dataclass(frozen=True)
class DeliveryStats:
    sent: int = 0
    cancelled: int = 0
    retried: int = 0
    failed: int = 0
    unknown: int = 0


def render_notification(kind: str, payload: dict[str, Any]) -> Screen:
    if kind == "match":
        lid = payload["listing_id"]
        title = payload.get("title", "вещь")
        reason = payload.get("reason", "похожее объявление")
        sub_id = payload.get("subscription_id")
        buttons = [
            Button(f"открыть №{lid}", f"open:{lid}", f"№{lid}"),
            Button("не моё", f"s:dismiss:{lid}"),
        ]
        if sub_id:
            buttons.append(Button("отключить подписку", f"s:del:{sub_id}", "отписаться"))
        return Screen(
            f"🔔 похоже, нашлась вещь · №{lid}\n{title}\n{reason}",
            tuple(buttons),
            "home",
        )
    if kind == "reminder":
        rtype = payload.get("reminder_kind", "")
        lid = payload.get("listing_id")
        if rtype == "here_2h" and lid:
            return Screen(
                f"находка №{lid} (оставлена на месте) — вещь ещё там?",
                (
                    Button("да, ещё там", f"s:here:{lid}:yes", "да"),
                    Button("передали сотруднику", f"s:here:{lid}:desk", "передали"),
                    Button("уже нет", f"s:here:{lid}:gone"),
                    Button("не знаю", f"s:here:{lid}:unknown"),
                ),
                "home",
            )
        if rtype == "fresh_14d" and lid:
            return Screen(
                f"объявление №{lid} ещё актуально? без ответа через 7 дней оно уйдёт в архив "
                "(это не меняет срок хранения вещи в цу).",
                (
                    Button("да, актуально", f"s:alive:{lid}", "актуально"),
                    Button(f"открыть №{lid}", f"open:{lid}", f"№{lid}"),
                ),
                "home",
            )
        return Screen(str(payload.get("text", "напоминание по вашему объявлению.")), (), "home")
    # для откликов, сообщений, встреч, возвратов, модерации
    text_body = str(payload.get("text", "новое уведомление"))
    raw_buttons = payload.get("buttons") or []
    buttons = [
        Button(str(b["label"]), str(b["action"]), str(b.get("short", "")))
        for b in raw_buttons
        if isinstance(b, dict) and "label" in b and "action" in b
    ]
    return Screen(text_body, tuple(buttons), "home")


async def enqueue(
    conn: AsyncConnection,
    *,
    account_id: int,
    kind: str,
    dedup_key: str,
    payload: dict[str, Any],
    listing_id: int | None = None,
    subscription_id: int | None = None,
    conversation_id: int | None = None,
    status: str = "pending",
    next_attempt_at: datetime | None = None,
) -> bool:
    acct = (
        await conn.execute(
            text("""
        SELECT a.platform, a.chat_id, u.blocked
        FROM user_accounts a JOIN users u ON u.id = a.user_id
        WHERE a.id = :id
    """),
            {"id": account_id},
        )
    ).one_or_none()
    if not acct or acct.blocked or not acct.chat_id:
        return False
    due = next_attempt_at or datetime.now(MOSCOW)
    inserted = await conn.scalar(
        text("""
        INSERT INTO notifications(
            account_id, platform, chat_id, kind, dedup_key,
            listing_id, subscription_id, conversation_id, payload, status, next_attempt_at
        )
        VALUES (
            :actor, :platform, :chat, :kind, :dedup,
            :listing, :sub, :conv, CAST(:payload AS jsonb), :status, :due
        )
        ON CONFLICT (dedup_key) DO NOTHING
        RETURNING id
    """),
        {
            "actor": account_id,
            "platform": acct.platform,
            "chat": acct.chat_id,
            "kind": kind,
            "dedup": dedup_key,
            "listing": listing_id,
            "sub": subscription_id,
            "conv": conversation_id,
            "payload": json.dumps(payload, ensure_ascii=False),
            "status": status,
            "due": due,
        },
    )
    return bool(inserted)


async def is_still_fresh(
    conn: AsyncConnection,
    *,
    account_id: int,
    kind: str,
    listing_id: int | None,
    subscription_id: int | None,
    conversation_id: int | None,
    payload: dict[str, Any],
    now: datetime,
) -> bool:
    blocked = await conn.scalar(
        text("""
        SELECT u.blocked FROM user_accounts a JOIN users u ON u.id = a.user_id WHERE a.id = :id
    """),
        {"id": account_id},
    )
    if blocked is None or blocked:
        return False
    if listing_id is not None and kind in ("match", "digest", "claim", "storage_change"):
        st = await conn.scalar(text("SELECT status FROM listings WHERE id=:id"), {"id": listing_id})
        allowed_states = (
            ("active",) if kind in ("match", "digest") else ("active", "agreed", "pending_confirm")
        )
        if st not in allowed_states:
            return False
    if kind in ("match", "digest") and listing_id is not None:
        dismissed = await conn.scalar(
            text("""
            SELECT true FROM matches
            WHERE account_id=:actor AND source_listing_id=:listing AND state='dismissed'
        """),
            {"actor": account_id, "listing": listing_id},
        )
        if dismissed:
            return False
    if subscription_id is not None:
        sub_ok = await conn.scalar(
            text("""
            SELECT true FROM subscriptions
            WHERE id=:id AND status='active' AND expires_at > :now
        """),
            {"id": subscription_id, "now": now},
        )
        if not sub_ok:
            return False
    if conversation_id is not None:
        # проверяем доступ к диалогу (таблица conversations добавляется на этапе 7)
        has_conv_table = await conn.scalar(
            text("SELECT to_regclass('public.conversations') IS NOT NULL")
        )
        if has_conv_table:
            conv = (
                await conn.execute(
                    text("""
                SELECT c.status, c.listing_id, c.finder_id, c.owner_id, l.status AS listing_status
                FROM conversations c JOIN listings l ON l.id = c.listing_id
                WHERE c.id = :id
            """),
                    {"id": conversation_id},
                )
            ).one_or_none()
            if not conv or conv.status != "open" or conv.listing_status in ("hidden", "deleted"):
                return False
            peer = conv.owner_id if account_id == conv.finder_id else conv.finder_id
            blocked_pair = await conn.scalar(
                text("""
                SELECT true FROM user_blocks
                WHERE listing_id=:lid
                  AND ((blocker_id=:a AND blocked_id=:b) OR (blocker_id=:b AND blocked_id=:a))
            """),
                {"lid": int(conv.listing_id), "a": account_id, "b": peer},
            )
            if blocked_pair:
                return False
    if kind == "meeting" and (expires_iso := payload.get("expires_at")):
        try:
            if datetime.fromisoformat(str(expires_iso)) <= now:
                return False
        except ValueError:
            pass
    return True


async def deliver_due(
    engine: AsyncEngine,
    sender: Sender,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    limit: int = 50,
) -> DeliveryStats:
    now_ts = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    async with engine.begin() as conn:
        rows = (
            await conn.execute(
                text("""
            SELECT n.id, n.account_id, n.platform, n.chat_id, n.kind, n.listing_id,
                   n.subscription_id, n.conversation_id, n.payload, n.attempts, n.max_attempts,
                   a.external_id AS actor_external_id
            FROM notifications n
            JOIN user_accounts a ON a.id = n.account_id
            WHERE n.status = 'pending' AND n.next_attempt_at <= :now
            ORDER BY n.next_attempt_at, n.id
            LIMIT :limit
            FOR UPDATE OF n SKIP LOCKED
        """),
                {"now": now_ts, "limit": limit},
            )
        ).all()
        batch = []
        cancelled = 0
        for r in rows:
            fresh = await is_still_fresh(
                conn,
                account_id=int(r.account_id),
                kind=str(r.kind),
                listing_id=r.listing_id,
                subscription_id=r.subscription_id,
                conversation_id=r.conversation_id,
                payload=dict(r.payload),
                now=now_ts,
            )
            if not fresh:
                await conn.execute(
                    text("UPDATE notifications SET status='cancelled' WHERE id=:id"),
                    {"id": r.id},
                )
                cancelled += 1
                continue
            # резервируем на 2 минуты от параллельного воркера
            await conn.execute(
                text("UPDATE notifications SET next_attempt_at = :hold WHERE id = :id"),
                {"id": r.id, "hold": now_ts + timedelta(minutes=2)},
            )
            batch.append(r)

    sent = retried = failed = unknown = 0
    for r in batch:
        screen = render_notification(str(r.kind), dict(r.payload))
        target = DeliveryTarget(str(r.chat_id), str(r.actor_external_id))
        try:
            if not dry_run:
                await sender(r.platform, target, screen)
        except PermanentDeliveryError as err:
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    UPDATE notifications
                    SET status='failed', attempts=attempts+1,
                        error_kind='permanent', last_error=:err
                    WHERE id=:id
                """),
                    {"id": r.id, "err": type(err).__name__},
                )
            failed += 1
        except UnknownDeliveryError as err:
            # исход на стороне внешней платформы неизвестен — не шлём повтор автоматически
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    UPDATE notifications
                    SET status='unknown', attempts=attempts+1,
                        error_kind='unknown', last_error=:err
                    WHERE id=:id
                """),
                    {"id": r.id, "err": type(err).__name__},
                )
            unknown += 1
        except (TransientDeliveryError, OSError, TimeoutError) as err:
            next_attempt = int(r.attempts) + 1
            exhausted = next_attempt >= int(r.max_attempts)
            delay_sec = RETRY_DELAYS_SEC[min(next_attempt - 1, len(RETRY_DELAYS_SEC) - 1)]
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    UPDATE notifications
                    SET status=:status, attempts=:attempts,
                        error_kind='transient', last_error=:err,
                        next_attempt_at=:due
                    WHERE id=:id
                """),
                    {
                        "id": r.id,
                        "status": "failed" if exhausted else "pending",
                        "attempts": next_attempt,
                        "err": type(err).__name__,
                        "due": now_ts + timedelta(seconds=delay_sec),
                    },
                )
            if exhausted:
                failed += 1
            else:
                retried += 1
        else:
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    UPDATE notifications
                    SET status='sent', attempts=attempts+1, sent_at=:now, error_kind='', last_error=''
                    WHERE id=:id
                """),
                    {"id": r.id, "now": now_ts},
                )
                # для time (где кнопки часто вводят цифрами 1..N) синхронизируем actions с последним уведомлением
                if r.platform == "time" and screen.buttons:
                    await conn.execute(
                        text("""
                        UPDATE user_accounts
                        SET actions = CAST(:buttons AS jsonb)
                        WHERE id = :actor
                          AND step NOT LIKE 'f%'
                          AND step NOT LIKE 'ldesc:%'
                          AND step NOT LIKE 'lpub:%'
                          AND step NOT LIKE 'dmcontact:%'
                    """),
                        {
                            "actor": r.account_id,
                            "buttons": json.dumps([b.action for b in screen.buttons]),
                        },
                    )
                if r.kind == "match" and r.listing_id is not None:
                    await conn.execute(
                        text("""
                        UPDATE matches SET state='notified'
                        WHERE account_id=:actor AND source_listing_id=:listing AND state='new'
                    """),
                        {"actor": r.account_id, "listing": r.listing_id},
                    )
            sent += 1
    return DeliveryStats(
        sent=sent, cancelled=cancelled, retried=retried, failed=failed, unknown=unknown
    )


async def send_daily_digests(
    engine: AsyncEngine,
    sender: Sender,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> DeliveryStats:
    """собирает отложенные совпадения в одну сводку на аккаунт."""
    now_ts = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    async with engine.begin() as conn:
        rows = (
            await conn.execute(
                text("""
            SELECT n.id, n.account_id, n.platform, n.chat_id, n.listing_id,
                   n.subscription_id, n.payload, a.external_id AS actor_external_id
            FROM notifications n
            JOIN user_accounts a ON a.id = n.account_id
            WHERE n.status='deferred' AND n.kind='digest' AND n.next_attempt_at <= :now
            ORDER BY n.account_id, n.id
            FOR UPDATE OF n SKIP LOCKED
        """),
                {"now": now_ts},
            )
        ).all()
        grouped: dict[int, list[Any]] = {}
        cancelled = 0
        for r in rows:
            fresh = await is_still_fresh(
                conn,
                account_id=int(r.account_id),
                kind="digest",
                listing_id=r.listing_id,
                subscription_id=r.subscription_id,
                conversation_id=None,
                payload=dict(r.payload),
                now=now_ts,
            )
            if not fresh:
                await conn.execute(
                    text("UPDATE notifications SET status='cancelled' WHERE id=:id"),
                    {"id": r.id},
                )
                cancelled += 1
                continue
            grouped.setdefault(int(r.account_id), []).append(r)

    sent = failed = 0
    for account_id, items in grouped.items():
        first = items[0]
        lines = [f"🔔 дневная сводка совпадений ({len(items)})"]
        buttons: list[Button] = []
        for item in items[:5]:
            p = dict(item.payload)
            lid = p["listing_id"]
            lines.append(f"• №{lid} · {p.get('title', 'вещь')} — {p.get('reason', '')}")
            buttons.append(Button(f"открыть №{lid}", f"open:{lid}", f"№{lid}"))
        screen = Screen("\n".join(lines), tuple(buttons), "home")
        ids = [int(i.id) for i in items]
        try:
            if not dry_run:
                await sender(
                    first.platform,
                    DeliveryTarget(str(first.chat_id), str(first.actor_external_id)),
                    screen,
                )
        except (
            PermanentDeliveryError,
            TransientDeliveryError,
            UnknownDeliveryError,
            OSError,
        ) as err:
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    UPDATE notifications SET attempts=attempts+1, last_error=:err,
                        next_attempt_at=:due
                    WHERE id = ANY(:ids)
                """),
                    {"ids": ids, "err": type(err).__name__, "due": now_ts + timedelta(minutes=15)},
                )
            failed += 1
        else:
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE notifications SET status='sent', sent_at=:now WHERE id = ANY(:ids)"
                    ),
                    {"ids": ids, "now": now_ts},
                )
                lids = [int(i.listing_id) for i in items if i.listing_id is not None]
                if lids:
                    await conn.execute(
                        text("""
                        UPDATE matches SET state='notified'
                        WHERE account_id=:actor AND source_listing_id = ANY(:lids) AND state='new'
                    """),
                        {"actor": account_id, "lids": lids},
                    )
            sent += 1
    return DeliveryStats(sent=sent, cancelled=cancelled, failed=failed)


async def failed_deliveries(conn: AsyncConnection, limit: int = 50) -> list[dict[str, Any]]:
    rows = await conn.execute(
        text("""
        SELECT id, account_id, platform, kind, status, attempts, error_kind, last_error, created_at
        FROM notifications
        WHERE status IN ('failed', 'unknown')
        ORDER BY id DESC LIMIT :limit
    """),
        {"limit": limit},
    )
    return [dict(r) for r in rows.mappings()]

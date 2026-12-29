"""роли, жалобы, модерация, скрытие вложений и ручной разбор дублей."""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services.notifications import enqueue

VALID_ROLES = ("user", "staff", "moderator", "admin")
REPORT_REASONS = (
    ("personal_data", "чужие личные данные"),
    ("spam", "спам"),
    ("fake", "ложная находка"),
    ("wrong_place", "неверное место"),
    ("fraud", "попытка забрать чужое"),
    ("abuse", "оскорбление"),
    ("dispute", "спор по возврату"),
)


@dataclass(frozen=True)
class Report:
    id: int
    reporter_id: int
    target_type: str
    listing_id: int | None
    conversation_id: int | None
    message_id: int | None
    claim_id: int | None
    target_account_id: int | None
    reason: str
    details: str
    status: str


async def account_role(conn: AsyncConnection, account_id: int) -> str:
    role = await conn.scalar(
        text("""
        SELECT u.role FROM user_accounts a JOIN users u ON u.id = a.user_id
        WHERE a.id = :id
    """),
        {"id": account_id},
    )
    return str(role or "user")


async def set_role(
    conn: AsyncConnection,
    *,
    admin_account_id: int | None,
    target_account_id: int,
    new_role: str,
    allow_bootstrap: bool = False,
) -> bool:
    """выдача роли. обычный пользователь никогда не может назначить роль себе или другим."""
    if new_role not in VALID_ROLES:
        return False
    if not allow_bootstrap:
        if admin_account_id is None:
            return False
        if await account_role(conn, admin_account_id) != "admin":
            return False
    user_id = await conn.scalar(
        text("SELECT user_id FROM user_accounts WHERE id = :id"),
        {"id": target_account_id},
    )
    if user_id is None:
        return False
    await conn.execute(
        text("UPDATE users SET role = :role WHERE id = :uid"),
        {"role": new_role, "uid": int(user_id)},
    )
    if admin_account_id is not None:
        await conn.execute(
            text("""
            INSERT INTO moderation_log(moderator_id, action, target_id, note)
            VALUES (:mod, 'set_role', :tid, :role)
        """),
            {"mod": admin_account_id, "tid": target_account_id, "role": new_role},
        )
    return True


async def create_report(
    conn: AsyncConnection,
    *,
    reporter_id: int,
    target_type: str,
    reason: str,
    listing_id: int | None = None,
    conversation_id: int | None = None,
    message_id: int | None = None,
    claim_id: int | None = None,
    target_account_id: int | None = None,
    details: str = "",
) -> Report | None:
    if target_type not in ("listing", "message", "claim", "conversation", "user"):
        return None
    if reason not in dict(REPORT_REASONS):
        return None
    if reason == "personal_data" and listing_id is not None:
        return await create_personal_data_report(
            conn, reporter_id=reporter_id, listing_id=listing_id, details=details
        )
    row = (
        (
            await conn.execute(
                text("""
        INSERT INTO reports(
            reporter_id, target_type, listing_id, conversation_id,
            message_id, claim_id, target_account_id, reason, details
        )
        VALUES (:rep, :ttype, :lid, :cid, :mid, :clid, :tacc, :reason, :det)
        RETURNING id, reporter_id, target_type, listing_id, conversation_id,
                  message_id, claim_id, target_account_id, reason, details, status
    """),
                {
                    "rep": reporter_id,
                    "ttype": target_type,
                    "lid": listing_id,
                    "cid": conversation_id,
                    "mid": message_id,
                    "clid": claim_id,
                    "tacc": target_account_id,
                    "reason": reason,
                    "det": details.strip()[:300],
                },
            )
        )
        .mappings()
        .one()
    )
    return Report(**row)


async def create_personal_data_report(
    conn: AsyncConnection,
    *,
    reporter_id: int,
    listing_id: int,
    details: str = "",
) -> Report | None:
    """жалоба на личные данные: временно скрывает карточку на обеих платформах до проверки."""
    await conn.execute(
        text("""
        UPDATE listings SET status='hidden', version=version+1
        WHERE id=:lid AND status='active'
    """),
        {"lid": listing_id},
    )
    await conn.execute(
        text("""
        UPDATE notifications SET status='cancelled'
        WHERE listing_id=:lid AND status IN ('pending','deferred')
    """),
        {"lid": listing_id},
    )
    author_id = await conn.scalar(
        text("SELECT author_id FROM listings WHERE id=:lid"), {"lid": listing_id}
    )
    if author_id is not None:
        await enqueue(
            conn,
            account_id=int(author_id),
            kind="moderation",
            dedup_key=f"mod:pii:{listing_id}:{reporter_id}",
            listing_id=listing_id,
            payload={
                "text": (
                    f"объявление №{listing_id} временно скрыто до проверки из-за жалобы на личные данные. "
                    "убери личные сведения и дождись решения модератора."
                ),
                "buttons": [{"label": "мои объявления", "action": "mine", "short": "мои вещи"}],
            },
        )
    row = (
        (
            await conn.execute(
                text("""
        INSERT INTO reports(reporter_id, target_type, listing_id, target_account_id, reason, details)
        VALUES (:rep, 'listing', :lid, :author, 'personal_data', :det)
        RETURNING id, reporter_id, target_type, listing_id, conversation_id,
                  message_id, claim_id, target_account_id, reason, details, status
    """),
                {
                    "rep": reporter_id,
                    "lid": listing_id,
                    "author": author_id,
                    "det": details.strip()[:300],
                },
            )
        )
        .mappings()
        .one()
    )
    return Report(**row)


async def open_reports(
    conn: AsyncConnection, moderator_id: int, offset: int = 0
) -> list[Report] | None:
    if await account_role(conn, moderator_id) not in ("moderator", "admin"):
        return None
    rows = await conn.execute(
        text("""
        SELECT id, reporter_id, target_type, listing_id, conversation_id,
               message_id, claim_id, target_account_id, reason, details, status
        FROM reports WHERE status='open' ORDER BY id ASC LIMIT 6 OFFSET :offset
    """),
        {"offset": offset},
    )
    return [Report(**r) for r in rows.mappings()]


async def report_context(
    conn: AsyncConnection, moderator_id: int, report_id: int
) -> tuple[Report, str] | None:
    """показывает модератору только материалы, относящиеся к конкретной жалобе."""
    if await account_role(conn, moderator_id) not in ("moderator", "admin"):
        return None
    row = (
        (
            await conn.execute(
                text("""
        SELECT id, reporter_id, target_type, listing_id, conversation_id,
               message_id, claim_id, target_account_id, reason, details, status
        FROM reports WHERE id=:id
    """),
                {"id": report_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return None
    rep = Report(**row)
    lines = [
        f"жалоба №{rep.id} · {dict(REPORT_REASONS).get(rep.reason, rep.reason)} · {rep.status}",
    ]
    if rep.listing_id:
        lrow = (
            await conn.execute(
                text("SELECT id, title, place, status, kind FROM listings WHERE id=:id"),
                {"id": rep.listing_id},
            )
        ).one_or_none()
        if lrow:
            lines.append(f"объявление №{lrow.id} ({lrow.kind}, {lrow.status}): {lrow.title}")
    if rep.message_id:
        body = await conn.scalar(
            text("SELECT body FROM messages WHERE id=:id"), {"id": rep.message_id}
        )
        if body:
            lines.append(f"сообщение: «{body}»")
    if rep.conversation_id and not rep.message_id:
        msgs = (
            await conn.scalars(
                text(
                    "SELECT body FROM messages WHERE conversation_id=:cid ORDER BY id DESC LIMIT 3"
                ),
                {"cid": rep.conversation_id},
            )
        ).all()
        if msgs:
            lines.append("последние сообщения: " + " | ".join(reversed(msgs)))
    if rep.details:
        lines.append("комментарий: " + rep.details)
    return rep, "\n".join(lines)


async def moderate_listing(
    conn: AsyncConnection,
    *,
    moderator_id: int,
    listing_id: int,
    action: str,
    report_id: int | None = None,
    note: str = "",
) -> bool:
    if await account_role(conn, moderator_id) not in ("moderator", "admin"):
        return False
    if action not in ("hide_listing", "restore_listing", "hide_photo"):
        return False
    if action == "hide_listing":
        ok = await conn.scalar(
            text("""
            UPDATE listings SET status='hidden', version=version+1
            WHERE id=:id AND status <> 'deleted' RETURNING true
        """),
            {"id": listing_id},
        )
        if not ok:
            return False
        await conn.execute(
            text("""
            UPDATE notifications SET status='cancelled'
            WHERE listing_id=:lid AND status IN ('pending','deferred')
        """),
            {"lid": listing_id},
        )
    elif action == "restore_listing":
        ok = await conn.scalar(
            text("""
            UPDATE listings SET status='active', version=version+1
            WHERE id=:id AND status='hidden' RETURNING true
        """),
            {"id": listing_id},
        )
        if not ok:
            return False
    elif action == "hide_photo":
        await conn.execute(
            text("DELETE FROM listing_photos WHERE listing_id=:id"), {"id": listing_id}
        )
        await conn.execute(
            text("UPDATE listings SET version=version+1 WHERE id=:id"), {"id": listing_id}
        )
    await conn.execute(
        text("""
        INSERT INTO moderation_log(report_id, moderator_id, action, target_id, note)
        VALUES (:rid, :mod, :act, :tid, :note)
    """),
        {
            "rid": report_id,
            "mod": moderator_id,
            "act": action,
            "tid": listing_id,
            "note": note[:200],
        },
    )
    if report_id is not None:
        await conn.execute(
            text("UPDATE reports SET status='resolved', resolved_at=now() WHERE id=:id"),
            {"id": report_id},
        )
    return True


async def moderate_account(
    conn: AsyncConnection,
    *,
    moderator_id: int,
    target_account_id: int,
    block: bool,
    report_id: int | None = None,
    note: str = "",
) -> bool:
    if await account_role(conn, moderator_id) not in ("moderator", "admin"):
        return False
    user_id = await conn.scalar(
        text("SELECT user_id FROM user_accounts WHERE id=:id"), {"id": target_account_id}
    )
    if user_id is None:
        return False
    await conn.execute(
        text("UPDATE users SET blocked=:b WHERE id=:uid"),
        {"b": block, "uid": int(user_id)},
    )
    if block:
        await conn.execute(
            text("""
            UPDATE notifications SET status='cancelled'
            WHERE account_id IN (SELECT id FROM user_accounts WHERE user_id=:uid)
              AND status IN ('pending','deferred')
        """),
            {"uid": int(user_id)},
        )
    await conn.execute(
        text("""
        INSERT INTO moderation_log(report_id, moderator_id, action, target_id, note)
        VALUES (:rid, :mod, :act, :tid, :note)
    """),
        {
            "rid": report_id,
            "mod": moderator_id,
            "act": "block_user" if block else "unblock_user",
            "tid": target_account_id,
            "note": note[:200],
        },
    )
    if report_id is not None:
        await conn.execute(
            text("UPDATE reports SET status='resolved', resolved_at=now() WHERE id=:id"),
            {"id": report_id},
        )
    return True


async def dismiss_report(
    conn: AsyncConnection, *, moderator_id: int, report_id: int, note: str = ""
) -> bool:
    if await account_role(conn, moderator_id) not in ("moderator", "admin"):
        return False
    ok = await conn.scalar(
        text("""
        UPDATE reports SET status='dismissed', resolved_at=now()
        WHERE id=:id AND status='open' RETURNING true
    """),
        {"id": report_id},
    )
    if not ok:
        return False
    await conn.execute(
        text("""
        INSERT INTO moderation_log(report_id, moderator_id, action, target_id, note)
        VALUES (:rid, :mod, 'dismiss', :rid, :note)
    """),
        {"rid": report_id, "mod": moderator_id, "note": note[:200]},
    )
    return True


async def flag_duplicate_candidate(
    conn: AsyncConnection, primary_id: int, duplicate_id: int
) -> int | None:
    """регистрирует возможный дубль для ручной проверки. автоматически ничего не сливает."""
    if primary_id == duplicate_id:
        return None
    a, b = sorted((primary_id, duplicate_id))
    cid = await conn.scalar(
        text("""
        INSERT INTO duplicate_candidates(primary_id, duplicate_id)
        VALUES (:a, :b) ON CONFLICT (primary_id, duplicate_id) DO NOTHING RETURNING id
    """),
        {"a": a, "b": b},
    )
    return int(cid) if cid else None


async def resolve_duplicate(
    conn: AsyncConnection,
    *,
    moderator_id: int,
    candidate_id: int,
    merge: bool,
    note: str = "",
) -> bool:
    """ручное решение модератора по возможному дублю: связать или оставить отдельно."""
    if await account_role(conn, moderator_id) not in ("moderator", "admin"):
        return False
    row = (
        await conn.execute(
            text("""
        SELECT id, primary_id, duplicate_id, status
        FROM duplicate_candidates WHERE id=:id FOR UPDATE
    """),
            {"id": candidate_id},
        )
    ).one_or_none()
    if not row or row.status != "open":
        return False
    if merge:
        await conn.execute(
            text("""
            UPDATE listings SET status='archived', merged_into_id=:primary, version=version+1
            WHERE id=:dup AND status='active'
        """),
            {"primary": row.primary_id, "dup": row.duplicate_id},
        )
    await conn.execute(
        text("""
        UPDATE duplicate_candidates SET status=:st, resolved_at=now() WHERE id=:id
    """),
        {"id": candidate_id, "st": "merged" if merge else "separate"},
    )
    await conn.execute(
        text("""
        INSERT INTO moderation_log(moderator_id, action, target_id, note)
        VALUES (:mod, :act, :tid, :note)
    """),
        {
            "mod": moderator_id,
            "act": "merge_duplicate" if merge else "keep_separate",
            "tid": int(row.duplicate_id),
            "note": (f"primary={row.primary_id} " + note).strip()[:200],
        },
    )
    return True

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.events import Event


async def accept(conn: AsyncConnection, event: Event) -> tuple[int, str, list[str]] | None:
    # защита первого входа и последовательный выбор пунктов на одном аккаунте
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"{event.platform}:{event.actor}"},
    )
    params = {
        "platform": event.platform,
        "actor": event.actor,
        "chat": event.chat,
        "handle": event.handle[:80],
    }
    row = (
        await conn.execute(
            text("""
        SELECT a.id, a.step, a.actions, a.chat_id, a.handle, u.blocked FROM user_accounts a
        JOIN users u ON a.user_id=u.id
        WHERE platform=:platform AND external_id=:actor FOR UPDATE
    """),
            params,
        )
    ).one_or_none()
    if row is None:
        row = (
            await conn.execute(
                text("""
            WITH created AS (INSERT INTO users DEFAULT VALUES RETURNING id)
            INSERT INTO user_accounts(user_id, platform, external_id, chat_id, handle)
            SELECT id, :platform, :actor, :chat, :handle FROM created
            RETURNING id, step, actions, chat_id, handle, false AS blocked
        """),
                params,
            )
        ).one()
    else:
        new_chat = event.chat if event.chat else row.chat_id
        new_handle = event.handle[:80] if event.handle else row.handle
        if new_chat != row.chat_id or new_handle != row.handle:
            await conn.execute(
                text("UPDATE user_accounts SET chat_id=:chat, handle=:handle WHERE id=:id"),
                {"chat": new_chat, "handle": new_handle, "id": row.id},
            )
    if row.blocked:
        return None
    keys = list(dict.fromkeys([event.key, *event.extra_keys]))
    inserted_rows = (
        await conn.scalars(
            text("""
            INSERT INTO processed_events(account_id,event_id)
            SELECT :id, k FROM unnest(CAST(:keys AS text[])) AS k
            ON CONFLICT DO NOTHING RETURNING event_id
        """),
            {"id": row.id, "keys": keys},
        )
    ).all()
    return (row.id, row.step, row.actions) if inserted_rows else None

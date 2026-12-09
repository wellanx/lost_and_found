from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.events import Event


async def accept(conn: AsyncConnection, event: Event) -> tuple[int, str, list[str]] | None:
    # защита первого входа и последовательный выбор пунктов на одном аккаунте
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"{event.platform}:{event.actor}"},
    )
    params = {"platform": event.platform, "actor": event.actor}
    row = (
        await conn.execute(
            text("""
        SELECT a.id, a.step, a.actions, u.blocked FROM user_accounts a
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
            INSERT INTO user_accounts(user_id, platform, external_id)
            SELECT id, :platform, :actor FROM created
            RETURNING id, step, actions, false AS blocked
        """),
                params,
            )
        ).one()
    if row.blocked:
        return None
    inserted = await conn.scalar(
        text("""
        INSERT INTO processed_events(account_id,event_id) VALUES (:id,:key)
        ON CONFLICT DO NOTHING RETURNING true
    """),
        {"id": row.id, "key": event.key},
    )
    return (row.id, row.step, row.actions) if inserted else None

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.dialogs.catalog import route
from app.dialogs.menu import HOME, command
from app.domain.events import Event, Screen
from app.infrastructure.accounts import accept
from app.services.catalog import Catalog


async def dispatch(engine: AsyncEngine, event: Event) -> Screen | None:
    async with engine.begin() as conn:
        account = await accept(conn, event)
        if account is None:
            return None
        actor, step, actions = account
        action = event.action or command(event.text, actions)
        if event.files:
            screen = Screen(
                "вложение получено. в тестовом каталоге доступны только текстовые находки.",
                (HOME,),
                step,
            )
        else:
            screen = await route(Catalog(conn, actor), action, step, event.text)
        await conn.execute(
            text("""
            UPDATE user_accounts SET actions=CAST(:buttons AS jsonb),step=:step WHERE id=:id
        """),
            {
                "buttons": json.dumps([b.action for b in screen.buttons]),
                "step": screen.step,
                "id": actor,
            },
        )
        return screen

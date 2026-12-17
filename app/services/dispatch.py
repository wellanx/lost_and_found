import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.dialogs.catalog import draft_screen, route
from app.dialogs.menu import HOME, command
from app.domain.events import Event, Screen
from app.infrastructure.accounts import accept
from app.services.catalog import Catalog
from app.services.uploads import receive


async def dispatch(engine: AsyncEngine, event: Event) -> Screen | None:
    async with engine.begin() as conn:
        account = await accept(conn, event)
        if account is None:
            return None
        actor, step, actions = account
        action = event.action or command(event.text, actions)
        catalog = Catalog(conn, actor)
        if event.unsupported:
            screen = Screen(
                "неподходящий формат. пришли jpeg, png или webp. текущий шаг сохранён.",
                (HOME,),
                step,
            )
        elif event.files:
            intake = await receive(catalog, event, step)
            if intake.rejected:
                screen = Screen(
                    "не могу принять вложение с такой подписью. не присылай документы или личные данные.",
                    (HOME,),
                    step,
                )
            elif intake.draft:
                screen = draft_screen(intake.draft)
            else:
                return None
        else:
            screen = await route(catalog, action, step, event.text)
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

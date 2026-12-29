"""компактный раздел «мои вещи»: активные объявления сразу, без лишних вкладок."""

import re

from sqlalchemy import text

from app.dialogs.menu import HOME
from app.domain.events import Button, Screen
from app.domain.storage import public_title
from app.services.catalog import Catalog
from app.services.moderation import account_role


async def mine_screen(catalog: Catalog, offset: int = 0) -> Screen:
    items = await catalog.my_listings(archived=False, offset=offset)
    counts = (
        await catalog.conn.execute(
            text("""
        SELECT
            (SELECT count(*) FROM claims
             WHERE (claimant_id=:actor OR owner_id=:actor)
               AND status IN ('pending','clarify','approved','disputed')) AS claims,
            (SELECT count(*) FROM conversations
             WHERE (finder_id=:actor OR owner_id=:actor) AND status='open') AS chats,
            (SELECT count(*) FROM subscriptions
             WHERE account_id=:actor AND status IN ('active','paused')) AS subs
    """),
            {"actor": catalog.actor},
        )
    ).one()
    claims_n, chats_n, subs_n = int(counts.claims), int(counts.chats), int(counts.subs)

    lines = ["**👤 мои вещи**", ""]
    buttons: list[Button] = []
    if items:
        for i, item in enumerate(items[:5], 1):
            prefix = "🔴 ищу · " if item.kind == "lost" else ""
            lines.append(f"{i}. {prefix}№{item.id} · {public_title(item)}")
            buttons.append(
                Button(
                    f"{prefix}№{item.id} · {public_title(item)}", f"open:{item.id}", f"№{item.id}"
                )
            )
        if offset > 0:
            buttons.append(Button("назад", f"m:list:{max(0, offset - 5)}", "← назад"))
        if len(items) > 5:
            buttons.append(Button("дальше", f"m:list:{offset + 5}", "дальше →"))
    else:
        lines.append("пока нет активных объявлений.")

    if claims_n:
        buttons.append(Button(f"отклики · {claims_n}", "c:claims:0"))
    if chats_n:
        buttons.append(Button(f"чаты · {chats_n}", "c:chats:0"))
    if subs_n:
        buttons.append(Button(f"подписки · {subs_n}", "s:list:0"))

    if not items and not claims_n and not chats_n and not subs_n:
        buttons.append(Button("📸 нашёл", "found"))
        buttons.append(Button("🔎 ищу", "lost"))

    if await account_role(catalog.conn, catalog.actor) in ("moderator", "admin"):
        buttons.append(Button("модерация", "mod:queue:0"))

    buttons.append(HOME)
    return Screen("\n".join(lines), tuple(buttons), f"mine:{offset}")


async def cabinet_route(catalog: Catalog, action: str, step: str, value: str) -> Screen | None:
    if action == "mine":
        return await mine_screen(catalog, 0)
    if m := re.fullmatch(r"m:list:(\d+)", action):
        return await mine_screen(catalog, int(m[1]))
    return None

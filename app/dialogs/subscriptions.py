"""подписка в 1 клик, список подписок и ответы на напоминания."""

import re

from sqlalchemy import text

from app.dialogs.cards import card
from app.dialogs.found import move_storage_screen
from app.dialogs.menu import HOME
from app.domain.events import Button, Screen
from app.domain.filters import describe_filters
from app.services.browse import resume
from app.services.catalog import Catalog
from app.services.subscriptions import (
    Subscription,
    create_subscription,
    dismiss_match,
    get_subscription,
    list_subscriptions,
    set_status,
)

SUB_ACTION = re.compile(r"s:([a-z]+)(?::([a-z0-9_-]+))?(?::([a-z0-9_-]+))?")


def _sub_card(sub: Subscription, notice: str = "") -> Screen:
    cond = describe_filters(sub.filters) or "условия не заданы"
    until = sub.expires_at.strftime("%d.%m.%Y")
    text_body = (
        f"{notice}**🔔 подписка №{sub.id}**\n"
        f"{cond}\n"
        f"действует до · {until}\n\n"
        "как только появится подходящая находка, я сразу напишу."
    )
    return Screen(
        text_body,
        (
            Button("удалить подписку", f"s:del:{sub.id}", "удалить"),
            Button("подписки", "s:list:0"),
            HOME,
        ),
        f"sub:{sub.id}",
    )


async def subscription_route(catalog: Catalog, action: str, step: str, value: str) -> Screen | None:
    m = SUB_ACTION.fullmatch(action)
    if not m:
        return None
    op, arg1, arg2 = m[1], m[2] or "", m[3] or ""

    # 1-click подписка на 14 дней с экрана пустого поиска
    if op in ("quick", "new") and arg1:
        view = await resume(catalog, arg1)
        if not view:
            return Screen("поиск устарел. попробуй ещё раз.", (Button("🔎 поиск", "lost"), HOME))
        sub = await create_subscription(catalog.conn, catalog.actor, view.filters, duration_days=14)
        if not sub:
            return Screen(
                "для подписки выбери категорию или напиши слово.",
                (Button("🔎 поиск", "lost"), HOME),
            )
        return _sub_card(sub, "🔔 подписка включена на 14 дней!\n")

    if op == "list":
        offset = int(arg1) if arg1.isdecimal() else 0
        subs = await list_subscriptions(catalog.conn, catalog.actor, offset)
        if not subs and offset == 0:
            return Screen(
                "пока нет подписок.",
                (Button("🔎 поиск", "lost"), HOME),
                "mine",
            )
        lines = ["мои подписки"]
        buttons: list[Button] = []
        for i, s in enumerate(subs[:5], 1):
            cond = describe_filters(s.filters).replace("\n", ", ")
            lines.append(f"{i}. №{s.id} · {cond}")
            buttons.append(Button(f"№{s.id} · {cond[:28]}", f"s:open:{s.id}", f"подписка {i}"))
        if offset:
            buttons.append(Button("назад", f"s:list:{max(0, offset - 5)}", "← назад"))
        if len(subs) > 5:
            buttons.append(Button("дальше", f"s:list:{offset + 5}", "дальше →"))
        buttons.extend([Button("мои вещи", "mine"), HOME])
        return Screen("\n".join(lines), tuple(buttons), f"subs:{offset}")

    if op == "open" and arg1.isdecimal():
        sub = await get_subscription(catalog.conn, catalog.actor, int(arg1))
        if not sub:
            return Screen("подписка не найдена.", (Button("подписки", "s:list:0"), HOME))
        return _sub_card(sub)

    if op == "del" and arg1.isdecimal():
        sub = await set_status(catalog.conn, catalog.actor, int(arg1), "deleted")
        if not sub:
            return Screen("подписка не найдена.", (HOME,))
        return Screen("подписка удалена.", (Button("мои вещи", "mine"), HOME))

    if op == "dismiss" and arg1.isdecimal():
        await dismiss_match(catalog.conn, catalog.actor, int(arg1))
        return Screen(
            f"совпадение №{arg1} скрыто. подписка продолжает работать.",
            (Button("подписки", "s:list:0"), HOME),
        )

    # ответы на напоминания об актуальности (14д и 2ч «на месте»)
    if op == "alive" and arg1.isdecimal():
        lid = int(arg1)
        updated = await catalog.conn.scalar(
            text("""
            UPDATE listings SET refreshed_at=now()
            WHERE id=:id AND author_id=:actor AND status='active' RETURNING true
        """),
            {"id": lid, "actor": catalog.actor},
        )
        if not updated:
            return card(await catalog.open(lid), catalog.actor)
        await catalog.conn.execute(
            text("DELETE FROM reminders_sent WHERE entity_type='listing' AND entity_id=:id"),
            {"id": lid},
        )
        return card(
            await catalog.open(lid), catalog.actor, "спасибо! объявление остаётся активным.\n"
        )

    if op == "here" and arg1.isdecimal() and arg2 in ("yes", "desk", "gone", "unknown"):
        lid = int(arg1)
        item = await catalog.open(lid)
        if not item or item.author_id != catalog.actor or item.status != "active":
            return card(item, catalog.actor)
        if arg2 == "yes":
            await catalog.conn.execute(
                text("UPDATE listings SET refreshed_at=now() WHERE id=:id"), {"id": lid}
            )
            await catalog.conn.execute(
                text("DELETE FROM reminders_sent WHERE entity_type='listing' AND entity_id=:id"),
                {"id": lid},
            )
            return card(item, catalog.actor, "обновил актуальность.\n")
        if arg2 == "desk":
            return move_storage_screen(item, "desk")
        if arg2 == "gone":
            archived = await catalog.change(lid, item.version, archive=True)
            return card(archived or item, catalog.actor, "убрал объявление в архив.\n")
        return card(
            item, catalog.actor, "отметил «не знаю». без обновлений карточка уйдёт в архив.\n"
        )

    return None

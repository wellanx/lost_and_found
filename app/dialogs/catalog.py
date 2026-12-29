"""тонкий маршрутизатор всех сценариев бота."""

import re

from app.dialogs.browse import browse, render_list
from app.dialogs.cabinet import cabinet_route
from app.dialogs.cards import available_photo_positions, card, in_place_suffix, parse_in_place
from app.dialogs.claims import claims_route
from app.dialogs.found import FOUND_START, found_draft_screen, found_route
from app.dialogs.guide import guide_route
from app.dialogs.lost import lost_route, pass_lost_screen
from app.dialogs.menu import HOME, HOME_SCREEN
from app.dialogs.subscriptions import subscription_route
from app.domain.events import Button, Screen
from app.domain.photos import allowed
from app.domain.search import parse_query
from app.domain.storage import public_title, storage_text
from app.services.browse import finish_interrupted, start
from app.services.catalog import Catalog

START = FOUND_START
draft_screen = found_draft_screen

NUMBER = re.compile(r"[№#]\s*([1-9][0-9]{0,17})")
MANAGE_ACTION = re.compile(r"(where|remove|archive):([1-9][0-9]{0,17}):([1-9][0-9]{0,8})")


async def _manage_listing(
    catalog: Catalog,
    cmd: str,
    number: int,
    version: int,
    *,
    in_place: bool = False,
    cover_photo: int = 1,
) -> Screen:
    suffix = in_place_suffix(in_place, cover_photo)
    item = await catalog.open(number)
    if not item or item.status != "active":
        return card(item, catalog.actor, in_place=in_place, cover_photo=cover_photo)
    if cmd == "where":
        if version != item.version or item.storage not in ("desk", "here"):
            return card(
                item,
                catalog.actor,
                "карточка изменилась.\n\n",
                in_place=in_place,
                cover_photo=cover_photo,
            )
        note = "\n\nрешение о выдаче принимает сотрудник." if item.storage == "desk" else ""
        buttons: tuple[Button, ...] = (
            (Button("назад", f"open:{number}{suffix}"),)
            if in_place
            else (Button("назад", f"open:{number}"), HOME)
        )
        return Screen(
            f"**№{number} · {public_title(item)}**\n\n" + storage_text(item) + note,
            buttons,
            in_place=in_place,
            keep_photo=True,
        )
    if item.author_id != catalog.actor:
        return card(
            item,
            catalog.actor,
            "изменять запись может только автор.\n\n",
            in_place=in_place,
            cover_photo=cover_photo,
        )
    if item.version != version:
        return card(
            item,
            catalog.actor,
            "карточка изменилась.\n\n",
            in_place=in_place,
            cover_photo=cover_photo,
        )
    key = f"{number}:{version}"
    if cmd == "remove":
        rem_buttons: tuple[Button, ...] = (
            (
                Button("да, снять", f"archive:{key}{suffix}"),
                Button("назад", f"open:{number}{suffix}"),
            )
            if in_place
            else (Button("да, снять", f"archive:{key}"), Button("назад", f"open:{number}"), HOME)
        )
        return Screen(
            f"**снять №{number} с публикации?**",
            rem_buttons,
            in_place=in_place,
            keep_photo=True,
        )
    updated = await catalog.change(number, version, archive=True)
    return card(
        updated or await catalog.open(number),
        catalog.actor,
        in_place=in_place,
        cover_photo=cover_photo,
    )


async def route(catalog: Catalog, action: str, step: str, value: str) -> Screen:
    value = value.strip()
    action, in_place, cover_photo = parse_in_place(action)
    if action == "home":
        await catalog.clear_unfinished()
        await finish_interrupted(catalog)
        return HOME_SCREEN

    if screen := await found_route(
        catalog, action, step, value, in_place=in_place, cover_photo=cover_photo
    ):
        return screen
    if screen := await lost_route(catalog, action, step, value):
        return screen
    if screen := await subscription_route(catalog, action, step, value):
        return screen
    if screen := await claims_route(
        catalog, action, step, value, in_place=in_place, cover_photo=cover_photo
    ):
        return screen
    for handler in (guide_route, cabinet_route, browse):
        if screen := await handler(catalog, action, step, value):
            return screen

    if view := re.fullmatch(r"view:([1-9][0-9]{0,17}):([1-9][0-9]{0,8}):(10|[1-9])", action):
        listing, photo_version, pos = int(view[1]), int(view[2]), int(view[3])
        item = await catalog.open(listing)
        positions = available_photo_positions(item) if item else ()
        if (
            not item
            or item.status != "active"
            or item.version != photo_version
            or not allowed(item)
            or pos not in positions
        ):
            notice = "" if (item and item.status != "active") else "карточка изменилась.\n\n"
            return card(item, catalog.actor, notice, in_place=in_place, cover_photo=cover_photo)
        suffix = in_place_suffix(in_place, cover_photo)
        pos_idx = positions.index(pos)
        nav: list[Button] = []
        if pos_idx > 0:
            nav.append(
                Button("← фото", f"view:{listing}:{photo_version}:{positions[pos_idx - 1]}{suffix}")
            )
        if pos_idx + 1 < len(positions):
            nav.append(
                Button(
                    "ещё фото", f"view:{listing}:{photo_version}:{positions[pos_idx + 1]}{suffix}"
                )
            )
        tail: tuple[Button, ...] = (
            (Button("назад", f"open:{listing}{suffix}"),)
            if in_place
            else (Button("назад", f"open:{listing}"), HOME)
        )
        return Screen(
            f"**📷 №{listing} · {public_title(item)}**\nфото {pos_idx + 1} из {len(positions)}",
            (*nav, *tail),
            photo_ref=(listing, photo_version, pos),
            in_place=in_place,
        )

    if match := re.fullmatch(r"open:([1-9][0-9]{0,17})", action):
        return card(
            await catalog.open(int(match[1])),
            catalog.actor,
            in_place=in_place,
            cover_photo=cover_photo,
        )

    if match := MANAGE_ACTION.fullmatch(action):
        return await _manage_listing(
            catalog,
            match[1],
            int(match[2]),
            int(match[3]),
            in_place=in_place,
            cover_photo=cover_photo,
        )

    if not action and value:
        if match := NUMBER.fullmatch(value):
            return card(await catalog.open(int(match[1])), catalog.actor)
        if re.search(
            r"(?:потерял|потеряла|пропал)\w*\s+пропуск|пропуск\s+потеря", value, re.IGNORECASE
        ):
            return pass_lost_screen()
        if re.match(r"^(?:забыл[аи]?|потерял[аи]?|ищу|пропал[аои]?)\s+", value, re.IGNORECASE) and (
            parsed := parse_query(value)
        ):
            return await render_list(catalog, await start(catalog, parsed))
        if re.match(r"^наш[её]л[аи]?\s+", value, re.IGNORECASE):
            draft = await catalog.draft(
                re.sub(r"^наш[её]л[аи]?\s+", "", value, flags=re.IGNORECASE)
            )
            if draft:
                return found_draft_screen(draft)
            return FOUND_START

    return HOME_SCREEN

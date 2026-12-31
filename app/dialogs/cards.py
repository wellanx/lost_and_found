"""карточка объявления («найдено» и «ищу») в полном и компактном виде с мгновенным показом фото."""

import re
from datetime import date

from app.dialogs.menu import HOME
from app.domain.categories import CAMPUSES, CATEGORIES, infer
from app.domain.dates import format_event_date
from app.domain.events import Button, Screen
from app.domain.items import Item
from app.domain.photos import allowed
from app.domain.storage import MOSCOW, private_data, public_title, storage_summary, storage_text

IN_PLACE_SUFFIX = re.compile(r":i(10|[1-9])?$")

CLOSED_LABELS = {
    "archived": "снято с публикации",
    "returned": "возвращено",
    "hidden": "объявление скрыто",
    "deleted": "объявление удалено",
}


def available_photo_positions(item: Item) -> tuple[int, ...]:
    """возвращает отсортированные номера (position 1..10) доступных разрешённых кадров объявления."""
    if item.photo_positions:
        return tuple(sorted({int(p) for p in item.photo_positions if 1 <= int(p) <= 10}))
    if item.photo_count > 0:
        return tuple(range(1, min(item.photo_count, 10) + 1))
    return ()


def in_place_suffix(in_place: bool, cover_photo: int = 1) -> str:
    """кодирует режим обновления на месте и номер исходного кадра карточки в пределах лимита 64 байт."""
    if not in_place:
        return ""
    if 2 <= cover_photo <= 10:
        return f":i{cover_photo}"
    return ":i"


def parse_in_place(action: str) -> tuple[str, bool, int]:
    """отделяет суффикс :i / :i2..:i10 от действия и возвращает (base_action, in_place, cover_photo)."""
    match = IN_PLACE_SUFFIX.search(action)
    if not match:
        return action, False, 1
    cover = int(match[1]) if match[1] else 1
    return action[: match.start()], True, cover


def compact_title(item: Item, data: dict[str, str] | None = None) -> str:
    """безопасное название для компактной карточки; при пустом или шаблонном берёт категорию."""
    if safe := private_data(item):
        return safe["kind"]
    raw = item.title.strip()
    if raw and raw.casefold() != "фото без описания":
        return raw
    info = data if data is not None else (item.features or infer(item.title, item.place))
    cat = info.get("category", "")
    if cat in CATEGORIES:
        return CATEGORIES[cat].title
    return "потерянная вещь" if item.kind == "lost" else "найденная вещь"


def _location_text(item: Item, data: dict[str, str], *, safe: bool) -> str:
    site = data.get("campus", "skip")
    site_label = CAMPUSES.get(site, "") if site not in ("", "skip", "other") else ""
    if not site_label and (campuses_raw := data.get("campuses", "")):
        labels = [
            CAMPUSES[c]
            for c in campuses_raw.split(",")
            if c in CAMPUSES and c not in ("skip", "other")
        ]
        site_label = ", ".join(labels)
    if safe:
        return site_label
    room = item.place.strip()
    if not room:
        zone = data.get("zone", "").strip()
        if zone and zone != "другое":
            room = zone
        elif zones_raw := data.get("zones", ""):
            room = ", ".join(z for z in zones_raw.split(",") if z and z != "другое")
    if site_label and room:
        low_room = room.casefold()
        low_site = site_label.casefold()
        if low_room == low_site:
            return site_label
        if low_room.startswith((low_site + ",", low_site + " ")):
            return room
        return f"{site_label}, {room}"
    return site_label or room


def compact_description(item: Item, *, today: date | None = None) -> str:
    """компактная подпись карточки в выдаче «ищу» и «все потеряшки»."""
    safe = private_data(item)
    data = safe or item.features or infer(item.title, item.place)
    lines: list[str] = []
    if location := _location_text(item, data, safe=bool(safe)):
        prefix = "потеряли · " if item.kind == "lost" else ""
        lines.append(f"🏢 {prefix}{location}")
    lines.append("📅 " + format_event_date(item.found_on, kind=item.kind, today=today))
    if item.kind == "found" and item.storage:
        lines.append("📦 " + storage_summary(item))
        if item.storage == "desk":
            lines.append("решение о выдаче принимает сотрудник.")
    if item.needs_check:
        lines.append("⚠️ место требует уточнения.")
    return "\n".join(lines)


def description(item: Item) -> str:
    safe = private_data(item)
    data = safe or item.features or infer(item.title, item.place)
    site = data.get("campus", "skip")
    room = "" if safe else item.place
    location = ", ".join(
        part for part in (CAMPUSES.get(site, "") if site != "skip" else "", room) if part
    )
    where_verb = "потеряли" if item.kind == "lost" else "нашли"
    lines: list[str] = []
    if "category" in data and data["category"] in CATEGORIES:
        lines.append("категория · " + CATEGORIES[data["category"]].label)
    where_parts: list[str] = []
    if location:
        where_parts.append(location)
    if item.found_on:
        where_parts.append(item.found_on.strftime("%d.%m.%Y"))
    if where_parts:
        lines.append(f"{where_verb} · " + " · ".join(where_parts))
    if item.kind == "found" and item.storage:
        lines.append(storage_text(item))
        if item.storage == "desk":
            lines.append("решение о выдаче принимает сотрудник.")
    if item.needs_check:
        lines.append("⚠️ место требует уточнения.")
    return "\n".join(lines)


def details(item: Item) -> str:
    body = description(item)
    extra: list[str] = []
    if item.inventoried_on:
        extra.append("дата описи · " + item.inventoried_on.strftime("%d.%m.%Y"))
    if item.published_at and not item.found_on:
        extra.append("опубликовано · " + item.published_at.astimezone(MOSCOW).strftime("%d.%m.%Y"))
    return "\n".join(part for part in (body, *extra) if part)


def _act(action: str, in_place: bool, cover_photo: int = 1) -> str:
    return f"{action}{in_place_suffix(in_place, cover_photo)}"


def card(
    item: Item | None,
    actor: int,
    notice: str = "",
    *,
    include_home: bool = True,
    in_place: bool = False,
    compact: bool | None = None,
    today: date | None = None,
    cover_photo: int = 1,
) -> Screen:
    show_home = include_home and not in_place
    use_compact = in_place if compact is None else compact
    if item is None:
        buttons: tuple[Button, ...] = (
            () if in_place else (Button("📋 все потеряшки", "latest"), HOME)
        )
        return Screen(
            "**объявление не найдено.**",
            buttons,
            in_place=in_place,
            strip_photo=True,
        )
    positions = available_photo_positions(item)
    photo_allowed = allowed(item)
    if item.status in CLOSED_LABELS:
        strip = item.status in ("hidden", "deleted") or not photo_allowed or not positions
        if item.merged_into_id:
            merged_btn = Button(
                f"№{item.merged_into_id}", _act(f"open:{item.merged_into_id}", in_place)
            )
            out_btns: tuple[Button, ...] = (merged_btn,) if in_place else (merged_btn, HOME)
            return Screen(
                f"**№{item.id} · объединено с №{item.merged_into_id}**",
                out_btns,
                in_place=in_place,
                keep_photo=not strip,
                strip_photo=strip,
                listing_id=item.id,
            )
        closed_btns: tuple[Button, ...] = (
            () if in_place else (Button("📋 все потеряшки", "latest"), HOME)
        )
        return Screen(
            f"**№{item.id} · {CLOSED_LABELS[item.status]}**",
            closed_btns,
            in_place=in_place,
            keep_photo=not strip,
            strip_photo=strip,
            listing_id=item.id,
        )

    effective_cover = (
        cover_photo if cover_photo in positions else (positions[0] if positions else 1)
    )
    photo_ref = (item.id, item.version, effective_cover) if positions and photo_allowed else None
    cover_for_actions = effective_cover if photo_ref else 1

    key = f"{item.id}:{item.version}"
    status_note = ""
    if item.status == "agreed":
        status_note = "\n\n🤝 **по этой вещи уже договариваются**"
    elif item.status == "pending_confirm":
        status_note = "\n\n⏳ **ждём подтверждения передачи**"

    btn_list: list[Button] = []
    if actor == item.author_id:
        if item.status == "active":
            if item.kind == "found":
                btn_list.append(
                    Button(
                        "изменить место",
                        _act(f"move:{key}", in_place, cover_for_actions),
                        "где вещь",
                    )
                )
            btn_list.append(
                Button(
                    "снять с публикации",
                    _act(f"remove:{key}", in_place, cover_for_actions),
                    "снять",
                )
            )
        elif not in_place:
            btn_list.append(Button("отклики", "c:claims:0"))
    else:
        if item.status == "agreed":
            btn_list.append(
                Button(
                    "сообщить, если освободится",
                    _act(f"c:wait:{item.id}", in_place, cover_for_actions),
                    "ждать вещь",
                )
            )
        elif item.status == "active":
            if item.kind == "lost":
                btn_list.append(
                    Button("я нашёл это", _act(f"c:found:{key}", in_place, cover_for_actions))
                )
            else:
                btn_list.append(
                    Button("это моя вещь", _act(f"c:start:{key}", in_place, cover_for_actions))
                )
                btn_list.append(
                    Button("забрал находку", _act(f"c:took:{key}", in_place, cover_for_actions))
                )

    if len(positions) > 1 and photo_allowed:
        next_pos = next((p for p in positions if p != effective_cover), positions[0])
        btn_list.append(
            Button(
                f"ещё фото · {len(positions)}",
                _act(f"view:{key}:{next_pos}", in_place, cover_for_actions),
            )
        )

    if use_compact:
        safe = private_data(item)
        data = safe or item.features or infer(item.title, item.place)
        title = compact_title(item, data)
        header = (
            f"🔴 **ищут · {title}** · №{item.id}"
            if item.kind == "lost"
            else f"🟢 **{title}** · №{item.id}"
        )
        body = compact_description(item, today=today)
    else:
        badge = "🔴 ищут · " if item.kind == "lost" else "🟢 "
        header = f"**{badge}№{item.id} · {public_title(item)}**"
        body = details(item)
    text_body = (
        f"{notice}{header}\n{body}{status_note}" if body else f"{notice}{header}{status_note}"
    )
    out_buttons = (*btn_list, HOME) if show_home else tuple(btn_list)
    return Screen(
        text_body,
        out_buttons,
        photo_ref=photo_ref,
        in_place=in_place,
        keep_photo=bool(photo_ref),
        strip_photo=not photo_ref,
        listing_id=item.id,
    )

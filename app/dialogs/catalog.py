import re

from app.dialogs.menu import HOME, HOME_SCREEN
from app.domain.events import Button, Screen
from app.domain.items import ROOM, STORAGE, Item
from app.services.catalog import Catalog

STALE = Screen(
    "этот черновик недоступен или уже изменился.", (Button("мои объявления", "mine"), HOME)
)
START = Screen(
    "напиши название вещи. через запятую можно добавить аудиторию, например «чёрный термос, B528».\n"
    "для теста используй вымышленные вещи. не присылай документы, карты и личные данные.",
    (HOME,),
    "describe",
)
NUMBER = re.compile(r"[№#]\s*([1-9][0-9]{0,17})")
ACTION = re.compile(r"([a-z]+):([1-9][0-9]{0,17}):([1-9][0-9]{0,8})(?::(finder|desk|here))?")


def details(item: Item) -> str:
    location = item.place or "место не указано"
    lines = [f"найдено · {item.title}", f"нашли · {location}"]
    if item.storage:
        lines.append(f"сейчас · {STORAGE[item.storage]}")
    return "\n".join(lines)


def storage_buttons(item: Item, cmd: str) -> tuple[Button, ...]:
    key = f"{cmd}:{item.id}:{item.version}"
    options = [Button("пока у меня", f"{key}:finder")]
    if item.place:
        options.extend(
            [
                Button("оставил на месте", f"{key}:here"),
                Button("передал на ресепшен", f"{key}:desk"),
            ]
        )
    return tuple(options)


def choose_storage(item: Item) -> Screen:
    buttons = storage_buttons(item, "choose")
    return Screen(details(item) + "\nгде вещь сейчас?", (*buttons, Button("назад", "found"), HOME))


def card(item: Item | None, actor: int, notice: str = "") -> Screen:
    if item is None:
        return Screen("объявление не найдено.", (Button("все потеряшки", "latest"), HOME))
    if item.status != "active":
        return Screen(f"№{item.id} · снято с публикации", (Button("все потеряшки", "latest"), HOME))
    key = f"{item.id}:{item.version}"
    buttons = [Button("обновить", f"open:{item.id}")]
    if actor == item.author_id:
        buttons.extend(
            [
                Button("исправить аудиторию", f"edit:{key}"),
                Button("изменить хранение", f"move:{key}"),
                Button("снять с публикации", f"remove:{key}"),
            ]
        )
    return Screen(f"{notice}№{item.id} · {details(item)}", (*buttons, HOME))


async def manage(
    catalog: Catalog, cmd: str, number: int, version: int, storage: str | None, value: str
) -> Screen:
    item = await catalog.open(number)
    if not item or item.status != "active":
        return card(item, catalog.actor)
    if item.author_id != catalog.actor:
        return card(item, catalog.actor, "изменять запись может только автор.\n")
    if item.version != version:
        return card(item, catalog.actor, "карточка изменилась.\n")
    back = Button("назад", f"open:{number}")
    key = f"{number}:{version}"
    updated = None
    if cmd == "edit":
        return Screen("введи аудиторию, например B526.", (back, HOME), f"room:{key}")
    if cmd == "room":
        if not ROOM.fullmatch(value):
            return Screen("проверь номер аудитории, например B526.", (back, HOME), f"room:{key}")
        updated = await catalog.change(number, version, place=value.upper())
    elif cmd == "move":
        return Screen("где вещь сейчас?", (*storage_buttons(item, "store"), back, HOME))
    elif cmd == "store" and storage:
        updated = await catalog.change(number, version, storage=storage)
    elif cmd == "remove":
        return Screen(
            f"снять №{number} с публикации?", (Button("да, снять", f"archive:{key}"), back, HOME)
        )
    elif cmd == "archive":
        updated = await catalog.change(number, version, archive=True)
    return card(updated or await catalog.open(number), catalog.actor)


async def route(catalog: Catalog, action: str, step: str, value: str) -> Screen:
    value = value.strip()
    if action == "home":
        return HOME_SCREEN
    if action == "found":
        return START
    if action == "lost":
        return Screen(
            "поиск по описанию пока недоступен. открой последние находки или введи номер, например №12.",
            (Button("все потеряшки", "latest"), HOME),
        )
    if action in ("latest", "mine"):
        items = await catalog.latest(mine=action == "mine")
        if not items:
            return Screen("пока нет активных находок.", (Button("нашёл вещь", "found"), HOME))
        rows = tuple(Button(f"№{item.id} · {item.title}", f"open:{item.id}") for item in items)
        return Screen("мои находки" if action == "mine" else "последние находки", (*rows, HOME))
    if match := re.fullmatch(r"open:([1-9][0-9]{0,17})", action):
        return card(await catalog.open(int(match[1])), catalog.actor)
    if not action:
        if match := NUMBER.fullmatch(value):
            return card(await catalog.open(int(match[1])), catalog.actor)
        if step.startswith("room:"):
            action = step
        elif step == "describe" or re.match("наш[её]л[аи]? ", value, re.IGNORECASE):
            item = await catalog.draft(re.sub("^наш[её]л[аи]? ", "", value, flags=re.IGNORECASE))
            if not item:
                return Screen(
                    "для проверки укажи обычную вещь без личных данных, например «зонт, F301». "
                    "документы и ценности пока не принимаю.",
                    (HOME,),
                    "describe",
                )
            return choose_storage(item)
    match = ACTION.fullmatch(action)
    if not match:
        return HOME_SCREEN
    cmd, number, version, storage = match[1], int(match[2]), int(match[3]), match[4]
    if cmd == "choose" and storage:
        draft = await catalog.choose(number, version, storage)
        if not draft:
            return STALE
        key = f"{draft.id}:{draft.version}"
        return Screen(
            "так объявление увидят все пользователи time и telegram\n" + details(draft),
            (Button("✅ опубликовать", f"publish:{key}"), Button("назад", f"back:{key}"), HOME),
        )
    if cmd == "back":
        previous = await catalog.get_draft(number, version)
        return choose_storage(previous) if previous else STALE
    if cmd == "publish":
        published = await catalog.publish(number, version)
        return card(published, catalog.actor, "готово! ") if published else STALE
    return await manage(catalog, cmd, number, version, storage, value)

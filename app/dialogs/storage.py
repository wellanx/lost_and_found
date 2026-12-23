"""общий выбор хранения для черновика и для опубликованной находки."""

import re
from dataclasses import replace

from app.dialogs.menu import HOME
from app.domain.categories import CAMPUSES
from app.domain.events import Button, Screen
from app.domain.items import Item
from app.domain.storage import (
    DEFAULT_QUESTION,
    MAYAK,
    POINTS,
    inventory,
    landmark,
    observation,
    origin,
    points,
    public_title,
    safe_point,
    sensitive,
    storage_text,
)
from app.services.catalog import Catalog

STORAGE_ACTION = re.compile(
    r"(choose|store):([1-9]\d{0,17}):([1-9]\d{0,8})(?::([a-f0-9]{8}))?:([a-z]+)"
)


def prefix(item: Item) -> str:
    key = f"{item.id}:{item.version}"
    return (
        f"choose:{key}" if item.status == "draft" else f"store:{key}:{item.storage_flow['token']}"
    )


def option(item: Item, label: str, op: str, short: str = "") -> Button:
    return Button(label, f"{prefix(item)}:{op}", short)


def storage_buttons(item: Item) -> tuple[Button, ...]:
    choices = [option(item, "пока у меня", "finder", "у меня")]
    if not sensitive(item):
        choices.append(option(item, "оставил на месте", "here", "на месте"))
    choices.append(option(item, "передал сотруднику", "desk", "у сотрудника"))
    if sensitive(item):
        choices.append(option(item, "уже ушёл", "left"))
    choices.append(option(item, "куда отнести?", "help", "куда сдать?"))
    return tuple(choices)


def storage_screen(item: Item) -> Screen:
    data = item.storage_flow
    page = data.get("page", "root")
    choices: list[Button] = []

    def add(label: str, op: str, short: str = "") -> None:
        choices.append(option(item, label, op, short))

    if page == "root":
        return Screen(
            f"№{item.id} · {public_title(item)}\nгде вещь сейчас?",
            (*storage_buttons(item), Button("назад", f"open:{item.id}"), HOME),
            prefix(item),
        )
    if page == "help":
        text = (
            "деньги, документы и ценности передай сотруднику ресепшена. "
            "для остальных вещей уточни место приёма в «маяке».\n" + MAYAK
        )
    elif page == "site":
        text = "на какой площадке приняли вещь?"
        for key, label in CAMPUSES.items():
            add(label, key)
    elif page == "desk":
        site = data["campus"]
        text = "куда ты передал вещь? выбери то место, где её уже приняли."
        if site not in {"skip", "other"}:
            text += "\nплощадка · " + CAMPUSES[site]
        for point in points(site):
            add(POINTS[point][0], point)
        add("другая площадка", "site", "сменить место")
        add("пока не передал", "cancel", "ещё не сдал")
    elif page == "detail":
        point = data["point"]
        text = POINTS[point][0] + " · " + POINTS[point][2] + " без имён и контактов."
        if sensitive(item):
            text = "укажи только место передачи, например «вход 2», «стойка 1» или «пост 3». не пиши имена и реквизиты."
        if data.get("detail") and (not sensitive(item) or safe_point(data["detail"])):
            add("оставить · " + data["detail"], "keep", "оставить")
        if point != "other" and data["campus"] not in ("other", "skip"):
            add("не помню точнее", "skip", "не помню")
    elif page == "deskcheck":
        text = storage_text(replace(item, storage="desk", storage_info=data))
        add(
            "к предпросмотру" if item.status == "draft" else "сохранить",
            "save",
            "предпросмотр" if item.status == "draft" else "",
        )
        if not sensitive(item):
            add(
                "изменить номер" if "inventory" in data else "добавить номер реестра",
                "inventory",
                "№ в реестре",
            )
    elif page == "inventory":
        text = "введи номенклатурный номер из реестра цу со знаком №, например №42. не присылай номер документа."
        if "inventory" in data:
            add("убрать номер", "clear")
    elif page == "here":
        text = "где именно искать? например, «B528, на подоконнике у двери»."
        if item.place:
            add("использовать " + item.place, "room", item.place)
        if data.get("custom") and data.get("detail"):
            add("оставить · " + data["detail"], "keep", "оставить")
        add("уточнить", "zone")
        if not item.place:
            add("только сообщить, что видел", "unknown", "без места")
        add("я забрал вещь", "finder", "забрал")
    elif page == "zone":
        text = "напиши короткий ориентир без имён и контактов, например «у лифтов на первом этаже»."
        if data.get("detail"):
            add("оставить · " + data["detail"], "keep", "оставить")
    elif page == "time":
        text = "когда ты видел вещь? выбери «только что» или введи дату и время по москве в формате дд.мм.гггг чч:мм."
        if data.get("detail") and not sensitive(item):
            text = "где искать · " + data["detail"] + "\n" + text
        add("только что", "now")
        if sensitive(item):
            text = "точное место скрою. сообщи о находке сотруднику через «маяк».\n" + text
            add("сообщить в «маяк»", "mayak", "в «маяк»")
    elif page == "mayak":
        text = MAYAK
    elif page == "question":
        text = (
            "напиши вопрос о скрытой примете без ответа и личных данных. его не будет в карточке."
        )
        add("стандартный вопрос", "default", "стандартный")
        if not sensitive(item):
            add("без вопроса", "none")
    else:
        raise ValueError("неизвестный шаг хранения")
    add("назад", "back")
    if item.status == "draft":
        choices.append(Button("удалить черновик", f"discard:{item.id}:{item.version}", "удалить"))
    return Screen(text, (*choices, HOME), prefix(item))


async def advance(catalog: Catalog, item: Item, op: str, value: str) -> Item | None:
    data = dict(item.storage_flow)
    page = data.pop("page", "root")
    data.pop("token", None)

    async def go(target: str, **fields: str) -> Item | None:
        return await catalog.save_storage(
            item, {"page": target, **fields} if target != "root" else {}
        )

    async def finish(storage: str, **fields: str) -> Item | None:
        return await catalog.save_storage(item, fields, storage)

    if op == "back":
        if page == "question":
            return await finish("finder", **item.storage_info)
        if page == "inventory":
            return await go("deskcheck", **data)
        if page == "deskcheck":
            return await go("detail", **data)
        if page == "detail":
            return await go("desk", campus=data["campus"])
        if page == "site" and "campus" in data:
            return await go("desk", **data)
        if page == "mayak":
            return await go("time")
        if page == "time" and not sensitive(item):
            return await go("zone" if data.get("custom") else "here", **data)
        if page == "zone":
            return await go("here", **data)
        return await go("root")
    if op == "finder":
        question = item.storage_info.get("question") if item.storage == "finder" else None
        if question or sensitive(item):
            return await finish("finder", question=question or DEFAULT_QUESTION)
        return await finish("finder")
    if op == "desk":
        site = origin(item)
        return await go("site") if site in ("skip", "other") else await go("desk", campus=site)
    if op == "cancel":
        return await go("root")
    if op == "left":
        return await go("time")
    if op in ("question", "help", "site", "here", "zone", "inventory", "mayak"):
        return await go(op, **data)
    if page == "site" and op in CAMPUSES:
        return await go("desk", campus=op)
    if page == "desk" and op in POINTS:
        return await go("detail", campus=data["campus"], point=op)
    if page == "detail":
        if op == "skip":
            data.pop("detail", None)
        elif op != "keep":
            if not landmark(value) or (sensitive(item) and not safe_point(value)):
                return None
            data["detail"] = value
        return await go("deskcheck", **data)
    if page == "inventory":
        if op == "clear":
            data.pop("inventory", None)
        elif number := inventory(value):
            data["inventory"] = number
        else:
            return None
        return await go("deskcheck", **data)
    if page == "deskcheck" and op == "save":
        return await finish("desk", **data)
    if page == "here" and op in ("room", "unknown"):
        return await go("time", detail=item.place if op == "room" else "")
    if page in ("zone", "here"):
        detail = data.get("detail", "") if op == "keep" else value
        if landmark(detail):
            return await go("time", detail=detail, custom="yes")
    if page == "time":
        seen = observation("now" if op == "now" else value)
        if seen:
            return await finish("here", seen=seen, detail=data.get("detail", ""))
    if page == "question":
        if op == "none":
            return await finish("finder")
        return await finish("finder", question=DEFAULT_QUESTION if op == "default" else value)
    return None

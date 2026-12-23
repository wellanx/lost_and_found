"""выбор категории, площадки и признаков до публикации находки."""

import re

from app.dialogs.menu import HOME
from app.domain.categories import (
    CAMPUSES,
    CATEGORIES,
    CHOICES,
    LABELS,
    POWER,
    PRIVATE,
    ROOM,
    SENSITIVE,
    campus,
    next_stage,
    normalize_room,
    private_hint,
    protected,
)
from app.domain.events import Button, Screen
from app.domain.items import Item
from app.services.catalog import Catalog

FORM = re.compile(r"form:([1-9][0-9]{0,17}):([1-9][0-9]{0,8}):([a-z]+)(?::([a-z0-9]+))?")
FIELD_PROMPTS = {
    "brand": "напиши бренд, например nike.",
    "size": "укажи размер, например 42 или xl.",
    "color": "напиши цвет, например тёмно-синий.",
    "material": "напиши материал, например хлопок.",
    "room": "введи аудиторию, например B528.",
}
TECH = {"power": "зарядка или кабель", "device": "устройство", "unknown": "не уверен"}


def button(item: Item, label: str, op: str, arg: str = "", short: str = "") -> Button:
    suffix = f":{arg}" if arg else ""
    return Button(label, f"form:{item.id}:{item.version}:{op}{suffix}", short)


CATEGORY_CAPTIONS = {"docs": "🪪 документы", "keys": "🔑 ценности", "bottles": "💧 посуда"}
KIND_CAPTIONS = {
    "банковская карта": "карта банка",
    "предмет гигиены": "гигиена",
    "спортинвентарь": "для спорта",
}


def categories(item: Item | None = None) -> tuple[Button, ...]:
    return tuple(
        button(item, c.label, "cat", key, CATEGORY_CAPTIONS.get(key, ""))
        if item
        else Button(c.label, f"start:{key}", CATEGORY_CAPTIONS.get(key, ""))
        for key, c in CATEGORIES.items()
    )


def fields(features: dict[str, str]) -> tuple[str, ...]:
    category = features.get("category", "other")
    if protected(features):
        return ()
    return CATEGORIES[category].fields


def form_screen(item: Item) -> Screen | None:
    stage = item.stage
    data = item.features
    category = data.get("category", "other")
    private = category in PRIVATE
    buttons: list[Button] = []
    back = "storage"
    if stage in ("caption", "category"):
        prompt = (
            "напиши пару слов или выбери категорию."
            if stage == "caption"
            else f"«{item.title}» · выбери категорию."
        )
        if item.has_uploads:
            prompt = "фото уже в черновике. " + prompt
        buttons.extend(categories(item))
        back = "storage" if "category" in data else "exit"
    elif stage == "tech":
        prompt = "что за техника?"
        buttons.extend(
            button(item, label, "tech", key, "зарядка / кабель" if key == "power" else "")
            for key, label in TECH.items()
        )
        back = "category"
    elif stage == "kind":
        prompt = CATEGORIES[category].label + " · уточни предмет"
        if private:
            prompt += "\nне присылай фото, имена, номера или особые приметы. покажу только тип вещи и площадку."
        for i, kind in enumerate(CATEGORIES[category].kinds):
            if (
                category == "tech"
                and data.get("kind") in ("зарядка или кабель", "устройство")
                and (kind in POWER) != (data["kind"] == "зарядка или кабель")
            ):
                continue
            buttons.append(button(item, kind, "kind", str(i), KIND_CAPTIONS.get(kind, "")))
        buttons.append(button(item, "пропустить", "done"))
        back = "tech" if category == "tech" else "category"
    elif stage == "campus":
        prompt = f"{item.title} · где нашли вещь?"
        if private:
            prompt += "\nпокажу только тип вещи и площадку. фото, подпись и номер аудитории скрою."
        buttons.extend(button(item, name, "site", key) for key, name in CAMPUSES.items())
        if not private:
            prompt += "\nможно сразу написать номер аудитории."
        back = "kind"
    elif stage == "attributes":
        prompt = f"{item.title} · что уточнить?"
        chosen = [f"{label} · {data[k]}" for k, label in LABELS.items() if k in data]
        if chosen:
            prompt += "\n" + "\n".join(chosen)
        buttons.append(button(item, "предмет", "go", "kind"))
        buttons.extend(button(item, LABELS[key], "go", key) for key in fields(data))
        if not private:
            buttons.append(button(item, LABELS["room"], "go", "room"))
        buttons.extend(
            [button(item, "категория", "go", "category"), button(item, "площадка", "go", "campus")]
        )
    elif stage in CHOICES:
        prompt = LABELS[stage] + " · выбери вариант"
        buttons.extend(
            button(item, label, "option", str(i)) for i, label in enumerate(CHOICES[stage])
        )
        back = "attributes"
    elif stage in FIELD_PROMPTS:
        prompt = FIELD_PROMPTS[stage]
        back = "attributes"
    else:
        return None
    if stage in LABELS and (stage in data or (stage == "room" and item.place)):
        buttons.append(button(item, "убрать", "clear"))
    if item.album and stage in ("caption", "category"):
        buttons.append(Button("разделить", f"split:{item.id}:{item.version}"))
    if back == "exit":
        buttons.append(Button("назад", "found"))
    else:
        buttons.append(button(item, "назад", "back", back))
    buttons.extend(
        [Button("удалить черновик", f"discard:{item.id}:{item.version}", "удалить"), HOME]
    )
    step = "draftroom" if stage == "room" else stage
    return Screen(prompt, tuple(buttons), f"{step}:{item.id}:{item.version}")


def validate_detail(key: str, value: str) -> str | None:
    value = value.strip().lower()
    if key == "room":
        return normalize_room(value) if ROOM.fullmatch(value) else None
    if key == "size":
        return (
            value
            if re.fullmatch(r"(?:[1-9][0-9]?(?:[.,]5)?|1[0-9]{2}|x{0,3}[sl]|m|one size)", value)
            else None
        )
    if key in ("material", "color", "brand") and not SENSITIVE.search(value):
        return value if re.fullmatch(r"[а-яёa-z][а-яёa-z -]{1,29}", value) else None
    return None


async def apply_form(catalog: Catalog, item: Item, op: str, arg: str) -> Item | None:
    data = dict(item.features)
    category = data.get("category", "other")
    title, room = item.title, item.place
    stage = item.stage
    if op == "cat" and arg in CATEGORIES:
        if category != arg or "category" not in data:
            data = {k: v for k, v in data.items() if k in {"campus", "generated"}}
            data["category"] = arg
            if (
                data.get("generated")
                or stage == "caption"
                or arg in PRIVATE
                or category in PRIVATE
                or item.features.get("kind")
            ):
                title = CATEGORIES[arg].title
                data["generated"] = "yes"
        stage = "tech" if arg == "tech" else "kind"
    elif op == "tech" and stage == "tech" and arg in TECH:
        data["kind"] = TECH[arg]
        if data.get("generated") or arg != "power":
            title = "техника" if arg == "unknown" else TECH[arg]
            data["generated"] = "yes"
        stage = next_stage(data) if arg == "unknown" else "kind"
    elif op == "kind" and stage == "kind" and arg.isdecimal():
        options = CATEGORIES[category].kinds
        if int(arg) >= len(options):
            return None
        kind = options[int(arg)]
        data["kind"] = CATEGORIES[category].title if kind == "другое" else kind
        if (
            data.get("generated")
            or protected(data)
            or (item.features.get("kind") and data["kind"] != item.features["kind"])
        ):
            title = data["kind"]
            data["generated"] = "yes"
        stage = next_stage(data)
    elif op == "site" and stage == "campus" and arg in CAMPUSES:
        if campus(room) and campus(room) != arg:
            room = ""
        data["campus"] = arg
        stage = "storage"
    elif op == "done" and stage == "kind":
        if category == "tech" and "kind" not in data:
            data["kind"] = "не уверен"
        stage = next_stage(data)
    elif op in ("back", "go"):
        allowed = {"category", "tech", "kind", "campus", "attributes", "storage", *fields(data)}
        if category not in PRIVATE:
            allowed.add("room")
        if arg not in allowed or (arg == "tech" and category != "tech"):
            return None
        if arg != "category" and "category" not in data:
            return None
        stage = next_stage(data) if arg == "storage" else arg
    elif op == "option" and stage in CHOICES and arg.isdecimal():
        if int(arg) >= len(CHOICES[stage]):
            return None
        if stage == "connector" and data.get("connector") and data.get("kind"):
            title = data["kind"]
            data["generated"] = "yes"
        data[stage] = CHOICES[stage][int(arg)]
        stage = "attributes"
    elif op == "clear" and stage in LABELS:
        if stage == "room":
            room = ""
        else:
            if stage == "color" and data.get(stage):
                title = (
                    re.sub(r"\b" + re.escape(data[stage]) + r"\b", "", title).strip()
                    or CATEGORIES[category].title
                )
            if stage == "connector" and data.get("kind"):
                title = data["kind"]
                data["generated"] = "yes"
            data.pop(stage, None)
        stage = "attributes"
    elif op == "input" and stage in (*FIELD_PROMPTS, "campus"):
        key = "room" if stage == "campus" else stage
        if category not in PRIVATE and private_hint(arg):
            return await catalog.move_draft(item.id, item.version, "storage", value=arg)
        checked = validate_detail(key, arg)
        if not checked or (category in PRIVATE and key == "room"):
            return None
        if key == "room":
            room = checked
            data["campus"] = campus(room) or data.get("campus", "skip")
        else:
            if key == "color" and data.get("color"):
                title = re.sub(r"\b" + re.escape(data["color"]) + r"\b", checked, title)
            data[key] = checked
        stage = "storage" if stage == "campus" else "attributes"
    else:
        return None
    if protected(data):
        for key in LABELS:
            data.pop(key, None)
    return await catalog.save_form(item, stage, data, title, room)

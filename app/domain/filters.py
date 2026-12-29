"""фильтры учитывают только публичные свойства объявления."""

import re
from datetime import date, datetime, timedelta

from app.domain.categories import CAMPUSES, CATEGORIES, CHOICES, LABELS, ROOM, infer, normalize_room
from app.domain.dates import found_date
from app.domain.items import Item
from app.domain.photos import allowed
from app.domain.storage import MOSCOW, POINTS, hidden, origin, private_data, sensitive

type Filters = dict[str, str]

ZONES = (
    "спортзал",
    "гардероб",
    "библиотека",
    "коворкинг",
    "кухня",
    "раздевалка",
    "прачечная",
    "другое",
)
AXES = {
    "words": "слова",
    "inventory": "номер реестра",
    "loss": "дата потери",
    "exact": "только выбранный день",
    "type": "тип",
    "category": "категория",
    "kind": "предмет",
    "campus": "площадка",
    "place": "где нашли",
    "zone": "зона",
    "storage": "где сейчас",
    "date": "дата находки",
    **{k: v for k, v in LABELS.items() if k != "room"},
    "photo": "только с фото",
    "strict": "только точный размер",
}
OPTIONS = {
    "type": {"found": "найдено", "lost": "ищут", "all": "всё вместе"},
    "category": {k: c.label for k, c in CATEGORIES.items()},
    "campus": {**CAMPUSES, "skip": "не указана"},
    "storage": {
        "finder": "у нашедшего",
        "here": "на месте",
        "desk": "у сотрудника",
        **{k: v[0] for k, v in POINTS.items()},
        "unknown": "неизвестно",
    },
    "zone": {v: v for v in ZONES},
    "loss": {"сегодня": "сегодня", "вчера": "вчера"},
    "date": {"today": "сегодня", "yesterday": "вчера", "three": "три дня", "week": "неделя"},
    **{k: {v: v for v in choices} for k, choices in CHOICES.items()},
}


def date_range(value: str) -> str | None:
    today = datetime.now(MOSCOW).date()
    if value in OPTIONS["date"]:
        end = today - timedelta(days=int(value == "yesterday"))
        start = end - timedelta(days={"three": 2, "week": 6}.get(value, 0))
    else:
        parts = re.split(r"\s*[-–—]\s*", value)
        if len(parts) > 2:
            return None
        first = found_date(parts[0], today)
        last = found_date(parts[-1], today)
        if not first or not last or first > last:
            return None
        start, end = first, last
    return f"{start.isoformat()}/{end.isoformat()}"


def location(value: str) -> str | None:
    normalized = normalize_room(value.strip())
    if ROOM.fullmatch(normalized) or re.fullmatch("[BFNSEW]", normalized):
        return normalized
    if floor := re.fullmatch(r"([1-9]\d?)\s*ЭТАЖ", value.upper()):
        return floor[1] + " этаж"
    return None


def describe_filters(filters: Filters) -> str:
    lines = []
    for field, value in filters.items():
        if field not in AXES:
            continue
        name = AXES[field]
        if field in ("photo", "strict", "exact"):
            lines.append(name)
            continue
        if field == "loss":
            label = date.fromisoformat(value).strftime("%d.%m.%Y")
        elif field == "date":
            days = [date.fromisoformat(d).strftime("%d.%m.%Y") for d in value.split("/")]
            label = " – ".join(dict.fromkeys(days))
        elif field == "category":
            label = ", ".join(CATEGORIES[k].title for k in value.split(","))
        else:
            label = OPTIONS.get(field, {}).get(value, value)
        lines.append(f"{name} · {label}")
    return "\n".join(lines)


def normalized_color(value: str) -> str:
    return re.sub(r"(ый|ая|ое|ые|ий|яя|ее|ие|ую|юю|ой)$", "", value.casefold().replace("ё", "е"))


def item_zones(item: Item, data: dict[str, str]) -> set[str]:
    result = set()
    if data.get("zone"):
        result.add(data["zone"])
    if data.get("zones"):
        result.update(z for z in data["zones"].split(",") if z)
    return result


def item_rooms(item: Item, data: dict[str, str]) -> set[str]:
    result = set()
    if item.place:
        result.add(normalize_room(item.place))
    if data.get("places"):
        result.update(normalize_room(p) for p in data["places"].split(",") if p)
    return result


def _room_matches(place: str, room: str) -> bool:
    if place.endswith(" этаж"):
        return re.sub("[^0-9]", "", room)[:-2] == place.split()[0]
    if len(place) == 1:
        return room.startswith(place)
    if place.isdecimal():
        return room.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ") == place
    return place == room


def matches(item: Item, filters: Filters) -> bool:
    if item.status != "active":
        return False
    listing_type = filters.get("type", "found")
    if listing_type == "found" and item.kind != "found":
        return False
    if listing_type == "lost" and item.kind != "lost":
        return False
    safe = private_data(item)
    data = safe or item.features or infer(item.title, item.place)
    if "category" in filters:
        wanted = set(filters["category"].split(","))
        item_cats = {data.get("category", ""), item.features.get("category", "")} - {""}
        if not (item_cats & wanted):
            return False
    if "kind" in filters and filters["kind"] != data.get("kind"):
        return False
    if "campus" in filters:
        campuses = {origin(item)} | {
            c for c in data.get("campuses", "").split(",") if c and c != "skip"
        }
        if filters["campus"] not in campuses:
            return False
    if "loss" in filters:
        day = date.fromisoformat(filters["loss"])
        if "exact" in filters and item.found_on != day:
            return False
        if item.found_on:
            if item.kind == "found":
                # отсекаем слишком старые посты (старше примерной даты - 2 дня) и показываем всё до сегодня
                if (item.found_on - day).days < -2 or item.found_on > datetime.now(MOSCOW).date():
                    return False
            else:
                if (item.found_on - day).days > 2:
                    return False
    if "date" in filters:
        start, end = filters["date"].split("/")
        if not item.found_on or not start <= item.found_on.isoformat() <= end:
            return False
    if storage := filters.get("storage"):
        if item.kind != "found":
            return False
        if storage in POINTS:
            if item.storage != "desk" or item.storage_info.get("point") != storage:
                return False
        elif (item.storage or "unknown") != storage:
            return False
    if "inventory" in filters and (
        item.kind != "found"
        or item.storage != "desk"
        or item.storage_info.get("inventory") != filters["inventory"]
        or sensitive(item)
    ):
        return False
    if "photo" in filters and not (item.photo_count and allowed(item)):
        return False
    if safe or hidden(item):
        return not any(k in filters for k in ("place", "zone", *LABELS))
    if place := filters.get("place"):
        rooms = item_rooms(item, data)
        if not any(_room_matches(place, room) for room in rooms):
            return False
    if "zone" in filters and filters["zone"] not in item_zones(item, data):
        return False
    for field in LABELS:
        if field not in filters:
            continue
        actual = data.get(field, "")
        if (
            field == "size"
            and not actual
            and "strict" not in filters
            and data.get("category") in {"shoes", "clothes"}
        ):
            continue
        if field == "color":
            if normalized_color(actual) != normalized_color(filters[field]):
                return False
        elif actual.replace(",", ".") != filters[field].replace(",", "."):
            return False
    return True


def match_reason(item: Item, criteria: Filters) -> str:
    data = private_data(item) or item.features or infer(item.title, item.place)
    matched: list[str] = []
    missing: list[str] = []
    if "kind" in criteria and data.get("kind") == criteria["kind"]:
        matched.append("предмет")
    elif "category" in criteria and data.get("category") in criteria["category"].split(","):
        matched.append("категория")
    elif "words" in criteria:
        matched.append("название")
    if "color" in criteria and data.get("color"):
        matched.append("цвет")
    if "campus" in criteria and origin(item) == criteria["campus"]:
        matched.append("кампус")
    if "place" in criteria and item_rooms(item, data):
        matched.append("место")
    elif "zone" in criteria and item_zones(item, data):
        matched.append("зона")
    if "size" in criteria:
        if data.get("size"):
            matched.append("размер")
        else:
            missing.append("размер неизвестен")
    if not item.place and origin(item) == "skip" and not item_zones(item, data):
        missing.append("место не указано")
    head = "совпали " + ", ".join(matched) if matched else "похожее объявление"
    return f"{head}. {', '.join(missing)}" if missing else head


def proximity(item: Item, day: date) -> tuple[int, int, bool]:
    if not item.found_on:
        return (1, 0, False)
    delta = (item.found_on - day).days
    return (0, abs(delta), delta < 0)

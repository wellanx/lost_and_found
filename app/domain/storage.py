"""данные о хранении со слов автора. исходное место хранится отдельно."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from app.domain.categories import CAMPUSES, ROOM, campus, doc_kind, is_document_like, normalize_room
from app.domain.items import Item

MOSCOW = ZoneInfo("Europe/Moscow")
POINTS = {
    "reception": ("ресепшен", "на ресепшен", "укажи вход, этаж или стойку."),
    "coat": ("гардероб", "в гардероб", "укажи этаж или гардероб."),
    "security": ("охрана", "охране", "укажи вход или пост охраны."),
    "gym": ("сотрудник зала", "сотруднику зала", "укажи зал или этаж."),
    "library": ("библиотекарь", "библиотекарю", "укажи зал или стойку."),
    "other": ("другое место", "сотруднику", "напиши, куда передал вещь."),
}
DEFAULT_QUESTION = "опиши примету или где именно потерял вещь."
MAYAK = (
    "в time открой https://time.cu.ru/tsentralnyy-universitet/messages/@mayak_support "
    "или отправь /mayak (кампус → потерял/нашел вещь)."
)


def origin(item: Item) -> str:
    return item.features.get("campus") or campus(item.place) or "skip"


def points(site: str) -> list[str]:
    return [p for p in POINTS if site == "dukat" or p not in {"gym", "library"}]


def is_document(item: Item) -> bool:
    """определяет документы, пропуска и банковские карты независимо от выбранной категории."""
    return is_document_like(
        item.title, item.features.get("category", ""), item.features.get("kind", "")
    )


def private_data(item: Item) -> dict[str, str] | None:
    """для документов и карт возвращает только безопасный тип и площадку без номера и аудитории."""
    if not is_document(item):
        return None
    safe: dict[str, str] = {"category": "docs", "kind": doc_kind(item.title, item.features)}
    site = origin(item)
    if site and site != "skip":
        safe["campus"] = site
    return safe


def sensitive(item: Item) -> bool:
    return (
        is_document(item)
        or item.features.get("category") == "keys"
        or (
            item.features.get("category") == "tech"
            and item.features.get("kind") in {"телефон", "ноутбук", "планшет"}
        )
    )


def hidden(item: Item) -> bool:
    return False


def public_title(item: Item) -> str:
    if safe := private_data(item):
        return safe["kind"]
    return item.title


def safe_point(value: str) -> bool:
    return bool(value.strip())


def landmark(value: str) -> bool:
    text = value.strip()
    return 1 <= len(text) <= 120


def inventory(value: str) -> str:
    number = value.removeprefix("№").strip()
    return number if re.fullmatch(r"[0-9]{1,6}", number) else ""


def observation(value: str) -> str:
    now = datetime.now(MOSCOW)
    if value == "now":
        return now.isoformat(timespec="minutes")
    try:
        seen = datetime.strptime(value, "%d.%m.%Y %H:%M").replace(tzinfo=MOSCOW)
    except ValueError:
        return ""
    return seen.isoformat(timespec="minutes") if seen <= now else ""


DESK_POINT_HINTS = (
    ("reception", r"ресепш\w*|стойк\w*"),
    ("coat", r"гардероб\w*"),
    ("security", r"охран\w*|пост\w*|кпп"),
    ("gym", r"спортзал\w*|\bзал\w*"),
    ("library", r"библиот\w*"),
)


def _infer_point(detail: str) -> str:
    low = detail.casefold().replace("ё", "е")
    for code, pattern in DESK_POINT_HINTS:
        if re.search(pattern, low):
            return code
    return "other"


def _infer_campus_from_text(detail: str) -> str:
    low = detail.casefold().replace("ё", "е")
    if re.search(r"\bдукат\w*\b", low):
        return "dukat"
    if re.search(r"\b(?:цт|центральн\w*\s+телеграф\w*)\b", low):
        return "ct"
    if re.search(r"\bкампус[ -]отел\w*\b", low):
        return "hotel"
    for token in ROOM.findall(detail):
        if site := campus(normalize_room(token)):
            return site
    return ""


def sanitize_storage_info(item: Item, storage: str, info: dict[str, str]) -> dict[str, str]:
    """убирает номера, фамилии и точные аудитории из storage_info для документов и док-описаний."""
    clean = dict(info)
    detail = clean.get("detail", "").strip()
    if not is_document(item) and not (detail and is_document_like(detail)):
        return clean
    clean.pop("detail", None)
    site = clean.get("campus") or (detail and _infer_campus_from_text(detail)) or ""
    if site and site != "skip":
        clean["campus"] = site
    if storage == "desk":
        if detail and clean.get("point") in (None, "", "other"):
            clean["point"] = _infer_point(detail)
        elif clean.get("point") not in POINTS:
            clean["point"] = "other"
    return clean


def valid_storage(item: Item, storage: str, info: dict[str, str]) -> bool:
    if storage == "finder":
        return True
    if storage == "desk":
        return bool(info.get("point") in POINTS or info.get("detail"))
    return storage == "here"


def storage_summary(item: Item) -> str:
    """безопасное описание текущего места хранения без префикса «сейчас · »."""
    info = item.storage_info
    is_doc = bool(private_data(item)) or is_document_like(info.get("detail", ""))
    if item.storage == "finder":
        return "у нашедшего"
    if item.storage == "desk":
        point = info.get("point", "")
        if is_doc and point in ("", "other") and info.get("detail"):
            point = _infer_point(info["detail"])
        where = POINTS[point][1] if point in POINTS else "сотруднику"
        parts = [f"передано {where}"]
        if info.get("campus") and info["campus"] not in ("skip", "other"):
            parts.append(CAMPUSES[info["campus"]])
        if info.get("detail") and not is_doc:
            parts.append(info["detail"])
        return ", ".join(parts)
    if is_doc:
        return "оставлено на месте"
    detail = info.get("detail") or item.place
    if detail:
        return f"оставлено на месте ({detail})"
    return "оставлено на месте"


def storage_text(item: Item) -> str:
    return "сейчас · " + storage_summary(item)

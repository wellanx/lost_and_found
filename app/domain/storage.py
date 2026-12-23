"""данные о хранении со слов автора. исходное место хранится отдельно."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from app.domain.categories import (
    CAMPUSES,
    CATEGORIES,
    LABELS,
    PRIVATE,
    SENSITIVE,
    campus,
    infer,
    private_fields,
    private_hint,
    protected,
)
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
DEFAULT_QUESTION = "какая у вещи отличительная примета?"
MAYAK = (
    "в time открой https://time.cu.ru/tsentralnyy-universitet/messages/@mayak_support "
    "или отправь /mayak. выбери «кампус → потерял/нашел вещь». "
    "обращение нужно отправить самостоятельно."
)


def origin(item: Item) -> str:
    return item.features.get("campus") or campus(item.place) or "skip"


def points(site: str) -> list[str]:
    return [p for p in POINTS if site == "dukat" or p not in {"gym", "library"}]


def private_data(item: Item) -> dict[str, str] | None:
    """повторная проверка в том числе для карточек из старых версий."""
    data = item.features
    category = data.get("category", "")
    if category in PRIVATE:
        return private_fields(category, data.get("kind", ""), origin(item))
    for value in (item.title, data.get("kind", ""), *(data[k] for k in LABELS if k in data)):
        if hint := private_hint(value):
            return private_fields(*hint, origin(item))
    return None


def sensitive(item: Item) -> bool:
    return (
        bool(private_data(item))
        or protected(item.features)
        or protected(infer(item.title, item.place))
    )


def hidden(item: Item) -> bool:
    return item.storage == "here" and sensitive(item)


def public_title(item: Item) -> str:
    if data := private_data(item):
        return data.get("kind") or CATEGORIES[data["category"]].title
    if not hidden(item):
        return item.title
    data = item.features if protected(item.features) else infer(item.title, item.place)
    kind = data.get("kind", "")
    category = CATEGORIES[data["category"]]
    return kind if kind in category.kinds else category.title


def safe_point(value: str) -> bool:
    return bool(
        re.fullmatch(
            r"(?:(?:вход|стойка|пост|этаж|зал) *№? *[0-9]{1,2}|[0-9]{1,2} *этаж)",
            value,
            re.IGNORECASE,
        )
    )


def landmark(value: str) -> bool:
    return bool(
        re.fullmatch(r"[а-яёА-ЯЁa-zA-Z0-9 ,№()/-]{2,80}", value)
        and re.search(r"[а-яёa-z]", value, re.IGNORECASE)
        and len(re.findall(r"\d", value)) <= 6
        and not SENSITIVE.search(value)
        and not re.search(r"подтвержд|выдано|забрали|не знаю|не помню", value, re.IGNORECASE)
    )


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


def valid_storage(item: Item, storage: str, info: dict[str, str]) -> bool:
    if storage == "finder":
        return not info or (
            set(info) == {"question"}
            and bool(re.fullmatch(r"[а-яёА-ЯЁa-zA-Z ,?-]{5,120}", info["question"]))
        )
    detail = info.get("detail", "")
    if storage == "desk":
        site, point = info.get("campus", ""), info.get("point", "")
        return (
            set(info) <= {"point", "campus", "detail", "inventory"}
            and site in CAMPUSES
            and point in points(site)
            and (
                not sensitive(item)
                or (not info.get("inventory") and (not detail or safe_point(detail)))
            )
            and (landmark(detail) if detail else site not in ("other", "skip") and point != "other")
            and ("inventory" not in info or bool(inventory(info["inventory"])))
        )
    if storage == "here":
        try:
            seen = datetime.fromisoformat(info.get("seen", ""))
        except ValueError:
            return False
        return (
            set(info) <= {"detail", "seen"}
            and seen.tzinfo is not None
            and seen <= datetime.now(MOSCOW)
            and (not detail or (not sensitive(item) and (detail == item.place or landmark(detail))))
        )
    return False


def storage_text(item: Item) -> str:
    info = item.storage_info
    if item.storage == "finder":
        return "сейчас · у нашедшего"
    if item.storage == "desk":
        site = info.get("campus", "skip")
        where = POINTS[info.get("point", "reception")][1]
        parts = [f"сейчас · по словам автора, передано {where}"]
        if site not in ("skip", "other"):
            parts.append(CAMPUSES[site])
        if info.get("detail") and (not sensitive(item) or safe_point(info["detail"])):
            parts.append(info["detail"])
        text = ", ".join(parts)
        if "inventory" in info and not sensitive(item):
            text += "\nномер в реестре цу · №" + info["inventory"]
        return text
    detail = "" if hidden(item) else info.get("detail")
    text = "оставлено на месте · " + detail if detail else "видели, место не уточнено"
    if hidden(item):
        text = "видели, точное место скрыто"
    if "seen" in info:
        seen = datetime.fromisoformat(info["seen"]).astimezone(MOSCOW)
        text += seen.strftime(
            " · %d.%m.%Y около %H ч мск" if hidden(item) else " · %d.%m.%Y %H:%M мск"
        )
    else:
        text += " · время неизвестно"
    return text + "\nвещь могли переложить."

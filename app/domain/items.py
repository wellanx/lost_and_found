import re
from dataclasses import dataclass

STORAGE = {
    "finder": "у нашедшего",
    "desk": "по словам автора, передано на ресепшен",
    "here": "оставлено на месте, вещь могли переложить",
}
ROOM = re.compile(r"[a-zа-я]?\d{3,4}", re.IGNORECASE)
SENSITIVE = re.compile(
    "карт|пропуск|паспорт|документ|студенческ|удостоверен|кошел|ключ|деньг|телефон|ноутбук|наушник|планшет|смартфон|айфон|прав[ао]|снилс|полис|билет|банк",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Item:
    id: int
    author_id: int
    title: str
    place: str
    storage: str | None
    version: int
    status: str = "draft"


def description(value: str) -> tuple[str, str] | None:
    parts = value.strip().rsplit(",", 1)
    title = parts[0].strip().lower()
    place = parts[1].strip().upper() if len(parts) == 2 else ""
    if place and not ROOM.fullmatch(place):
        return None
    if not re.fullmatch(r"[а-яёa-z][а-яёa-z -]{1,99}", title) or SENSITIVE.search(title):
        return None
    return title, place

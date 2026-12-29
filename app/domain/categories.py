import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Category:
    label: str
    kinds: tuple[str, ...]
    fields: tuple[str, ...] = ()

    @property
    def title(self) -> str:
        return self.label.split(" ", 1)[1]


CATEGORIES = {
    "shoes": Category(
        "👟 обувь", ("кроссовки", "ботинки", "сменка", "другое"), ("size", "color", "brand", "pair")
    ),
    "clothes": Category(
        "🧥 одежда", ("худи", "куртка", "футболка", "шапка", "другое"), ("size", "color", "brand")
    ),
    "tech": Category(
        "🎧 техника",
        ("наушники", "кейс", "телефон", "ноутбук", "зарядка", "кабель", "другое", "планшет"),
        ("color", "brand", "connector"),
    ),
    "docs": Category(
        "🪪 карты и документы",
        ("пропуск цу", "банковская карта", "карта москвича", "паспорт", "другое"),
    ),
    "keys": Category(
        "🔑 ключи и ценности", ("ключи", "кошелёк", "деньги", "украшение", "другое", "часы")
    ),
    "bags": Category(
        "🎒 аксессуары", ("сумка", "шоппер", "зонт", "очки", "другое"), ("color", "material")
    ),
    "bottles": Category(
        "💧 бутылки и термосы", ("бутылка", "термос", "кружка", "ланчбокс"), ("color", "brand")
    ),
    "other": Category(
        "📦 другое", ("книга", "тетрадь", "спортинвентарь", "предмет гигиены", "другое"), ("color",)
    ),
}
CAMPUSES = {
    "dukat": "дукат",
    "ct": "цт",
    "hotel": "кампус-отель",
    "other": "другое",
    "skip": "пропустить",
}
LABELS = {
    "size": "размер",
    "color": "цвет",
    "brand": "бренд",
    "pair": "комплект",
    "material": "материал",
    "connector": "разъём",
    "room": "аудитория",
}
CHOICES = {
    "pair": ("пара", "один предмет"),
    "connector": ("lightning", "usb-c", "micro-usb", "другой"),
}
POWER = {"зарядка", "кабель", "зарядка или кабель"}
PRIVATE = {"docs", "keys"}
ROOM = re.compile(r"[a-zа-я]?\d{3,4}", re.IGNORECASE)
ROOM_END = re.compile(
    r"(?:,\s*|\s+(?:(?:в|из)\s+)?(?:ауд(?:итории)?\.?\s*)?)([a-zа-я]?\d{3,4})$", re.IGNORECASE
)
PRIVATE_HINTS = (
    ("docs", "паспорт", r"\b(?:загран)?паспорт\w*|\bpassport\b"),
    ("docs", "карта москвича", r"\bкарт\w*\s+москвич\w*"),
    (
        "docs",
        "банковская карта",
        r"\b(?:(?:банковск|дебетов|кредитн|пластиков)\w*\s+карт\w*|кредитк\w*|дебетовк\w*|карт\w*\s+банк\w*|(?:bank|credit|debit)\s*card)\b",
    ),
    (
        "docs",
        "пропуск цу",
        r"\b(?:пропуск\w*|студак\w*|студенческ\w*|студбилет\w*|бейд?ж\w*|badge)\b",
    ),
    (
        "docs",
        "",
        r"\b(?:карт(?:а|ы|у|е|ой|ами|очек|очк\w*)?|документ\w*|удостоверен\w*|права|снилс\w*|полис\w*|билет\w*|банк(?!нот)\w*|id|card|document)\b|(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)",
    ),
    ("keys", "часы", r"\b(?:часы|смарт-часы|watch)\b"),
    ("keys", "ключи", r"\b(?:ключ\w*|брелок\w*|брелк\w*|keys?)\b"),
    ("keys", "кошелёк", r"\b(?:кошел\w*|кардхолдер\w*|портмоне|wallet)\b"),
    ("keys", "деньги", r"\b(?:деньг\w*|наличн\w*|банкнот\w*|купюр\w*|рубл\w*|cash|money)\b|₽"),
    (
        "keys",
        "украшение",
        r"\b(?:украшени\w*|кольц\w*|колечк\w*|сер[её]жк\w*|серьг\w*|цепочк\w*|браслет\w*|кулон\w*)\b",
    ),
)
SENSITIVE = re.compile("|".join(pattern for _, _, pattern in PRIVATE_HINTS), re.IGNORECASE)

HINTS = {
    "кроссовки": r"кросс?ы|кроссовк\w*|кеды",
    "ботинки": r"ботинк\w*",
    "сменка": r"сменк\w*",
    "худи": r"худи|толстовк\w*",
    "куртка": r"куртк\w*",
    "футболка": r"футболк\w*",
    "шапка": r"шапк\w*",
    "кейс": r"кейс\w*|футляр\w*",
    "кабель": r"кабел\w*|кабель|провод\w*|шнур\w*|лайтнинг\w*|lightning",
    "зарядка": r"заряд\w*|адаптер\w*|блок питания",
    "наушники": r"наушник\w*|airpods|эйрподс\w*",
    "телефон": r"телефон\w*|смартфон\w*|айфон\w*|iphone",
    "ноутбук": r"ноут\w*|макбук\w*|macbook\w*|laptop\w*",
    "планшет": r"планшет\w*|айпад\w*|ipad\w*",
    "сумка": r"сумк\w*",
    "шоппер": r"шопп?ер\w*",
    "зонт": r"зонт\w*",
    "очки": r"очки|очков",
    "бутылка": r"бутыл\w*",
    "термос": r"термос(?:а|у|ом|е|ы|ов|ам|ами|ах)?",
    "кружка": r"кружк\w*",
    "ланчбокс": r"ланч-?бокс\w*",
    "книга": r"книг\w*",
    "тетрадь": r"тетрад\w*",
    "спортинвентарь": r"мяч\w*|ракетк\w*",
    "предмет гигиены": r"гигиен\w*",
}
KIND_CATEGORY = {
    kind: key for key, cat in CATEGORIES.items() for kind in cat.kinds if kind != "другое"
}

DOCS_WARNING = (
    "⚠️ **не присылай фото паспортов, карт и пропусков** и не пиши их номера.\n"
    "потерянный пропуск цу сразу заблокируй в «маяке» (@mayak_support)."
)


def private_hint(value: str) -> tuple[str, str] | None:
    for category, kind, pattern in PRIVATE_HINTS:
        if re.search(pattern, value, re.IGNORECASE):
            return category, kind
    return None


def private_fields(category: str, kind: str, site: str = "") -> dict[str, str]:
    data = {"category": category}
    if kind in CATEGORIES[category].kinds and kind != "другое":
        data["kind"] = kind
    if site in CAMPUSES:
        data["campus"] = site
    return data


def normalize_room(value: str) -> str:
    return value.upper().translate(str.maketrans("ВЕС", "BEC"))


def campus(room: str) -> str:
    if room.startswith(("B", "F")):
        return "dukat"
    if room.startswith(("N", "S", "E", "W")):
        return "ct"
    return ""


def protected(features: dict[str, str]) -> bool:
    """по решению пользователя жёсткие автоограничения заменены текстовым предупреждением."""
    return False


def is_document_like(value: str, category: str = "", kind: str = "") -> bool:
    if category == "docs":
        return True
    if kind and kind != "другое" and kind in CATEGORIES["docs"].kinds:
        return True
    hint = private_hint(value)
    return bool(hint and hint[0] == "docs")


def doc_kind(value: str, features: dict[str, str] | None = None) -> str:
    """возвращает безопасное название документа без номера, фамилии и прочих реквизитов."""
    data = features or {}
    if (k := data.get("kind", "")) and k != "другое" and k in CATEGORIES["docs"].kinds:
        return k
    if (hint := private_hint(value)) and hint[0] == "docs" and hint[1]:
        return hint[1]
    return "документ / карта"


def infer(title: str, room: str) -> dict[str, str]:
    data: dict[str, str] = {}
    if site := campus(room):
        data["campus"] = site
    if hint := private_hint(title):
        data["category"] = hint[0]
        if hint[1]:
            data["kind"] = hint[1]
        return data
    for device in ("телефон", "планшет", "ноутбук"):
        match = re.search(rf"\b(?:{HINTS[device]})\b", title, re.IGNORECASE)
        if match and not re.search(r"\b(?:для|от)\s+$", title[: match.start()], re.IGNORECASE):
            return {**data, "category": "tech", "kind": device}
    for kind, pattern in HINTS.items():
        if re.search(rf"\b(?:{pattern})\b", title, re.IGNORECASE):
            data.update(category=KIND_CATEGORY[kind], kind=kind)
            break
    return data


def next_stage(features: dict[str, str]) -> str:
    return "storage" if features.get("category") else "category"


@dataclass(frozen=True)
class Description:
    title: str
    room: str
    features: dict[str, str]


def describe(value: str) -> Description | None:
    """свободный разбор короткого описания и места без жёстких отказов на обычные фразы."""
    raw = " ".join(value.strip().split())
    if not raw or len(raw) > 140:
        return None
    title = raw
    room = ""
    if match := ROOM_END.search(title):
        room = normalize_room(match[1])
        title = title[: match.start()].strip(" ,")
    elif "," in title:
        left, right = title.rsplit(",", 1)
        if 2 <= len(left.strip()) <= 95 and 2 <= len(right.strip()) <= 60:
            title = left.strip()
            room = right.strip()
            if ROOM.fullmatch(room):
                room = normalize_room(room)
    title = title[:100].strip()
    if not title:
        return None
    data = infer(title.lower(), room)
    for key, pattern in (
        ("dukat", r"\bдукат\w*\b"),
        ("ct", r"\b(?:цт|центральн\w*\s+телеграф\w*)\b"),
        ("hotel", r"\bкампус[ -]отел\w*\b"),
    ):
        if re.search(pattern, raw.lower()):
            data.setdefault("campus", key)
            break
    color = re.search(
        r"\b(?:бел|ч[её]рн|красн|зел[её]н|сер|ж[её]лт|розов|син|голуб|бежев)(?:ая|ое|ые|ый|ий|яя|ее|ие|ую|юю|ой)\b",
        title.lower(),
    )
    if color:
        data["color"] = color.group()
    if data.get("category") in {"shoes", "clothes"} and (
        size := re.search(
            r"\b(?:размер\s+)?([1-9][0-9](?:[.,]5)?|x{0,3}[sl]|m)(?:\s+размер)?\b",
            title.lower(),
        )
    ):
        data["size"] = size[1].replace(",", ".")
    return Description(title, room[:80], data)

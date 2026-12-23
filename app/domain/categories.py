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
# при совпадении в черновик попадает только тип из справочника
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


def private_hint(value: str) -> tuple[str, str] | None:
    for category, kind, pattern in PRIVATE_HINTS:
        if re.search(pattern, value, re.IGNORECASE):
            return category, kind
    return None


def private_fields(category: str, kind: str, site: str = "") -> dict[str, str]:
    data = {"category": category, "generated": "yes"}
    if kind in CATEGORIES[category].kinds and kind != "другое":
        data["kind"] = kind
    if site in CAMPUSES:
        data["campus"] = site
    return data


# порядок важен для кейса от наушников и кабеля для телефона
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
    "термос": r"термос\w*",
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


def normalize_room(value: str) -> str:
    return value.upper().translate(str.maketrans("ВЕС", "BEC"))


def campus(room: str) -> str:
    if room.startswith(("B", "F")):
        return "dukat"
    if room.startswith(("N", "S", "E", "W")):
        return "ct"
    return ""


def protected(features: dict[str, str]) -> bool:
    return features.get("category") in PRIVATE or (
        features.get("category") == "tech" and features.get("kind") not in POWER
    )


def infer(title: str, room: str) -> dict[str, str]:
    data = {}
    if site := campus(room):
        data["campus"] = site
    # «зарядка для телефона» остаётся зарядкой. при двух разных предметах защищаем устройство.
    for device in ("телефон", "планшет", "ноутбук"):
        match = re.search(rf"\b(?:{HINTS[device]})\b", title, re.IGNORECASE)
        if match and not re.search(r"\b(?:для|от)\s+$", title[: match.start()], re.IGNORECASE):
            return {**data, "category": "tech", "kind": device}
    for kind, pattern in HINTS.items():
        if re.search(rf"\b(?:{pattern})\b", title, re.IGNORECASE):
            data.update(category=KIND_CATEGORY[kind], kind=kind)
            break
    if data.get("kind") in POWER:
        for pattern, value in (
            (r"лайтнинг|lightning", "lightning"),
            (r"(?:usb|type)[ -]?[сc]", "usb-c"),
            (r"micro[ -]?usb", "micro-usb"),
        ):
            if re.search(pattern, title, re.IGNORECASE):
                data["connector"] = value
                break
    return data


def next_stage(features: dict[str, str]) -> str:
    if not features.get("category"):
        return "category"
    if features["category"] == "tech" and "kind" not in features:
        return "tech"
    return "storage" if features.get("campus") else "campus"


@dataclass(frozen=True)
class Description:
    title: str
    room: str
    features: dict[str, str]


def describe(value: str) -> Description | None:
    title = value.strip().lower()
    room = ""
    if match := ROOM_END.search(title):
        room = normalize_room(match[1])
        title = title[: match.start()].strip()
    site = ""
    for key, pattern in (
        ("dukat", "дукат[ае]?"),
        ("ct", "цт|центральн(?:ый|ом) телеграф[е]?"),
        ("hotel", "кампус[ -]отел[ьея]"),
    ):
        if match := re.search(rf"(?:,\s*|\s+(?:в )?)(?:{pattern})$", title):
            site = key
            title = title[: match.start()].strip()
            break
    if hint := private_hint(value):
        category, kind = hint
        data = private_fields(category, kind, campus(room) or site)
        return Description(kind or CATEGORIES[category].title, "", data)
    if len(title) > 120:
        return None
    data = infer(title, room)
    if data.get("category") in {"shoes", "clothes"}:
        size = re.search(
            r"(?:,?\s+)(?:размер\s+)?([1-9][0-9](?:[.,]5)?|x{0,3}[sl]|m)(?:\s+размер)?$", title
        )
        if size:
            data["size"] = size[1]
            title = title[: size.start()].rstrip(" ,")
    if not re.fullmatch(r"[а-яёa-z][а-яёa-z -]{1,99}", title):
        return None
    color = re.search(
        r"\b(?:бел|ч[её]рн|красн|зел[её]н|сер|ж[её]лт|розов|син|голуб|бежев)(?:ая|ое|ые|ый|ий|яя|ее|ие|ую|юю|ой)\b",
        title,
    )
    if color and data.get("category") and not protected(data):
        data["color"] = color.group()

    if site and not data.get("campus"):
        data["campus"] = site
    if protected(data):
        title = data["kind"]
    return Description(title, room, data)

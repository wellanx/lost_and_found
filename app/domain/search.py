"""из поисковой фразы выделяем признаки и слова для сравнения."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.domain.categories import ROOM, infer, normalize_room, private_hint
from app.domain.filters import ZONES, Filters, normalized_color
from app.domain.items import Item
from app.domain.storage import MOSCOW, hidden, private_data, public_title

# в базах с локалью C pg_trgm не считает кириллицу буквами
TRANSLIT = str.maketrans(
    dict(
        zip(
            "абвгдежзийклмнопрстуфхцчшщъыьэюя",
            (
                "a",
                "b",
                "v",
                "g",
                "d",
                "e",
                "zh",
                "z",
                "i",
                "j",
                "k",
                "l",
                "m",
                "n",
                "o",
                "p",
                "r",
                "s",
                "t",
                "u",
                "f",
                "h",
                "ts",
                "ch",
                "sh",
                "sch",
                "",
                "y",
                "",
                "eh",
                "yu",
                "ya",
            ),
            strict=True,
        )
    )
)
COLORS = {"бел", "черн", "красн", "зелен", "сер", "желт", "розов", "син", "голуб", "бежев"}
SKIP = {
    "в",
    "на",
    "из",
    "для",
    "от",
    "и",
    "у",
    "около",
    "возле",
    "аудитория",
    "аудитории",
    "размер",
    "размера",
    "ищу",
    "потерял",
    "потеряла",
    "забыл",
    "забыла",
    "оставил",
    "оставила",
    "пропал",
    "пропала",
    "пропали",
    "пропало",
    "свой",
    "свою",
    "свои",
    "свое",
    "мой",
    "мою",
    "мои",
    "мое",
}
ALIASES = {
    "зарядник": "зарядка",
    "кросы": "кроссовки",
    "кроссы": "кроссовки",
    "толстовка": "худи",
    "эйрподсы": "наушники",
    "airpods": "наушники",
}
ZONE_FORMS = {
    **{z: z for z in ZONES},
    "спортзале": "спортзал",
    "гардеробе": "гардероб",
    "гардеробной": "гардероб",
    "библиотеке": "библиотека",
    "библиотеку": "библиотека",
    "коворкинге": "коворкинг",
    "кухне": "кухня",
    "раздевалке": "раздевалка",
    "раздевалку": "раздевалка",
    "прачечной": "прачечная",
}
CAMPUS_FORMS = {
    "дукат": "dukat",
    "дукате": "dukat",
    "дуката": "dukat",
    "цт": "ct",
    "кампус-отель": "hotel",
    "кампус-отеле": "hotel",
    "отеле": "hotel",
    "отель": "hotel",
}
KNOWN_AMBIGUOUS_TOWERS = {
    "305": ("B305", "F305"),
    "301": ("B301", "F301"),
    "528": ("B528", "F528"),
}


def ambiguous_rooms(place: str) -> tuple[str, ...]:
    if place.isdecimal() and len(place) == 3:
        if place in KNOWN_AMBIGUOUS_TOWERS:
            return KNOWN_AMBIGUOUS_TOWERS[place]
        if place[0] in "1234567":
            return (f"B{place}", f"F{place}")
    return ()


def normalize(word: str) -> str:
    word = word.lower().replace("ё", "е")
    return ALIASES.get(word, word).translate(TRANSLIT)


def parse_query(value: str, *, today: date | None = None) -> Filters | None:
    value = " ".join(value.lower().split())
    if not value or len(value) > 100:
        return None
    if number := re.fullmatch(r"реестр\s*№?\s*([0-9]{1,6})", value):
        return {"inventory": number[1]}
    if not re.fullmatch(r"[а-яёa-z0-9 .,\-]+", value):
        return None
    if hint := private_hint(value):
        return {"category": hint[0], **({"kind": hint[1]} if hint[1] else {})}
    filters: Filters = {}
    words = []
    now_day = today or datetime.now(MOSCOW).date()
    value = re.sub(r"(?<=\d),(?=5\b)", ".", value)
    for word in re.split(r"[, ]+", value):
        if not word or word.replace("ё", "е") in SKIP:
            continue
        folded = word.replace("ё", "е")
        if folded == "сегодня":
            filters["loss"] = now_day.isoformat()
        elif folded == "вчера":
            filters["loss"] = (now_day - timedelta(days=1)).isoformat()
        elif ROOM.fullmatch(word):
            filters["place"] = normalize_room(word)
        elif folded in ZONE_FORMS:
            filters["zone"] = ZONE_FORMS[folded]
        elif folded in CAMPUS_FORMS:
            filters["campus"] = CAMPUS_FORMS[folded]
        elif normalized_color(word) in COLORS:
            filters["color"] = word
        elif re.fullmatch(r"[1-9][0-9](?:\.5)?|x{0,3}[sl]|m", word):
            filters["size"] = word
        elif re.fullmatch(r"[а-яёa-z-]{2,30}", word):
            words.append(word)
        else:
            return None
    if words:
        if len(words) > 5:
            return None
        if infer(value, "").get("kind") == "кейс":
            words = ["кейс"]
        filters["words"] = " ".join(words)
    return filters or None


def searchable(item: Item) -> set[str]:
    title = public_title(item)
    values = [title]
    if not private_data(item) and not hidden(item):
        data = item.features
        kind = data.get("kind") or infer(title, "").get("kind", "")
        if kind == "кейс":
            values = ["кейс"]
        values.extend(
            (kind, data.get("brand", ""), data.get("material", ""), data.get("connector", ""))
        )
    return {normalize(w) for line in values for w in re.findall("[а-яёА-ЯЁa-zA-Z-]+", line)}


CAPTION_COLOR_STEMS = COLORS | {
    "оранжев",
    "фиолетов",
    "коричнев",
    "золот",
    "серебр",
    "бордов",
    "бирюзов",
    "хаки",
    "мятн",
    "кремов",
}
CAPTION_COLOR_ALIASES = {
    "black": "черн",
    "white": "бел",
    "red": "красн",
    "blue": "син",
    "navy": "син",
    "green": "зелен",
    "grey": "сер",
    "gray": "сер",
    "silver": "серебр",
    "gold": "золот",
    "yellow": "желт",
    "pink": "розов",
    "beige": "бежев",
    "brown": "коричнев",
    "orange": "оранжев",
    "purple": "фиолетов",
    "violet": "фиолетов",
    "серебрист": "серебр",
    "золотист": "золот",
}
CAPTION_COLOR_ENDINGS = re.compile(
    r"(ого|его|ому|ему|ыми|ими|ым|им|ом|ем|ых|их|ый|ая|ое|ые|ий|яя|ее|ие|ую|юю|ой|ей)$"
)
CAPTION_STOP = SKIP | {
    "с",
    "со",
    "без",
    "под",
    "над",
    "при",
    "про",
    "по",
    "к",
    "ко",
    "до",
    "за",
    "или",
    "но",
    "а",
    "не",
    "нет",
    "есть",
    "был",
    "была",
    "было",
    "были",
    "там",
    "тут",
    "это",
    "эта",
    "этот",
    "эти",
    "фото",
    "снимок",
    "картинка",
    "вещь",
    "предмет",
    "похож",
    "похожий",
    "похожая",
    "похожее",
    "такой",
    "такая",
    "такое",
    "цвет",
    "цвета",
    "марки",
    "бренд",
    "бренда",
    "фирмы",
    "сегодня",
    "вчера",
}
EXTRA_CAPTION_KINDS: tuple[tuple[str, str, str], ...] = (
    (r"\bрюкза\w*\b", "bags", "сумка"),
    (r"\bпортфел\w*\b", "bags", "сумка"),
    (r"\bтермокружк\w*\b", "bottles", "кружка"),
    (r"\bфляг\w*\b", "bottles", "бутылка"),
    (r"\b(?:повер|пауэр)банк\w*|\bpowerbank\b", "tech", "зарядка"),
    (r"\b(?:кофт\w*|свитшот\w*|свитер\w*)\b", "clothes", "худи"),
    (r"\bкепк\w*\b", "clothes", "шапка"),
    (r"\b(?:шарф\w*|перчатк\w*|варежк\w*)\b", "clothes", "другое"),
    (r"\bчех[ое]л\w*\b", "tech", "кейс"),
)
BRAND_ALIASES = {
    "стэнли": "stanley",
    "стенли": "stanley",
    "станли": "stanley",
    "станлей": "stanley",
    "найк": "nike",
    "найки": "nike",
    "адидас": "adidas",
    "пума": "puma",
    "рибок": "reebok",
    "эпл": "apple",
    "эппл": "apple",
    "айфон": "apple",
    "айпад": "apple",
    "макбук": "apple",
    "эйрподс": "apple",
    "эйрподсы": "apple",
    "airpods": "apple",
    "iphone": "apple",
    "ipad": "apple",
    "macbook": "apple",
    "сони": "sony",
    "самсунг": "samsung",
    "сяоми": "xiaomi",
    "ксяоми": "xiaomi",
    "редми": "xiaomi",
    "redmi": "xiaomi",
    "хуавей": "huawei",
    "хонор": "honor",
    "маршалл": "marshall",
    "маршал": "marshall",
    "анкер": "anker",
    "басеус": "baseus",
    "югрин": "ugreen",
    "жбл": "jbl",
    "контиго": "contigo",
    "канкен": "kanken",
    "юникло": "uniqlo",
    "зара": "zara",
    "ванс": "vans",
    "конверс": "converse",
    "логитек": "logitech",
    "леново": "lenovo",
    "асус": "asus",
    "делл": "dell",
    "касио": "casio",
}
NON_BRAND_LATIN = frozenset(
    {
        "usb",
        "usb-c",
        "type-c",
        "micro-usb",
        "lightning",
        "xs",
        "xl",
        "xxl",
        "xxxl",
        "pro",
        "max",
        "mini",
        "plus",
        "air",
        "new",
        "id",
        "cu",
        "ct",
        "dukat",
    }
)
LATIN_TOKEN = re.compile(r"^[a-z][a-z0-9-]{1,29}$")
CYR_LAT_TOKEN = re.compile(r"[а-яa-z0-9-]+")


@dataclass(frozen=True)
class CaptionSignals:
    """открытые признаки из подписи запроса или публичного описания находки (4.16)."""

    category: str = ""
    kind: str = ""
    colors: frozenset[str] = frozenset()
    brands: frozenset[str] = frozenset()
    words: frozenset[str] = frozenset()
    all_words: frozenset[str] = frozenset()

    @property
    def is_empty(self) -> bool:
        return not (self.category or self.kind or self.colors or self.brands or self.words)


@dataclass(frozen=True)
class CaptionWeights:
    """веса переранжирования по подписи (калиброваны на отдельной выборке cal_v2)."""

    category: float = 0.008
    kind: float = 0.010
    color: float = 0.018
    brand: float = 0.022
    words: float = 0.022
    max_boost: float = 0.060


DEFAULT_CAPTION_WEIGHTS = CaptionWeights()


def _color_stem(token: str) -> str:
    folded = token.casefold().replace("ё", "е")
    if folded in CAPTION_COLOR_ALIASES:
        return CAPTION_COLOR_ALIASES[folded]
    base = normalized_color(folded)
    if base in CAPTION_COLOR_STEMS:
        return base
    rich = CAPTION_COLOR_ENDINGS.sub("", folded)
    if rich in CAPTION_COLOR_ALIASES:
        return CAPTION_COLOR_ALIASES[rich]
    if rich in CAPTION_COLOR_STEMS:
        return rich
    return ""


def _edit_distance_bounded(a: str, b: str, limit: int = 2) -> int:
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            curr.append(val)
            row_min = min(row_min, val)
        if row_min > limit:
            return limit + 1
        prev = curr
    return prev[-1]


def _trigrams(word: str) -> set[str]:
    padded = f"  {word} "
    return {padded[i : i + 3] for i in range(len(padded) - 2)}


def _word_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    short_len = min(len(a), len(b))
    long_len = max(len(a), len(b))
    if short_len < 3:
        return 0.0
    # общая основа русских словоформ (например «наклейкой» <-> «наклейка»)
    prefix = 0
    for ca, cb in zip(a, b, strict=False):
        if ca == cb:
            prefix += 1
        else:
            break
    if short_len >= 4 and prefix >= max(4, int(0.65 * short_len)) and long_len - short_len <= 4:
        return 0.90
    if short_len >= 5:
        dist = _edit_distance_bounded(a, b, limit=2)
        if dist == 1:
            return 0.85
        if short_len >= 7 and dist == 2:
            return 0.70
        ta, tb = _trigrams(a), _trigrams(b)
        union = len(ta | tb)
        if union:
            tri = len(ta & tb) / union
            if tri >= 0.45:
                return tri
    elif (
        short_len == 4
        and long_len <= 5
        and a[0] == b[0]
        and _edit_distance_bounded(a, b, limit=1) == 1
    ):
        return 0.70
    return 0.0


def _infer_category_and_kind(folded: str) -> tuple[str, str]:
    inferred = infer(folded, "")
    category = inferred.get("category", "")
    kind = inferred.get("kind", "")
    if not kind:
        for pattern, extra_cat, extra_kind in EXTRA_CAPTION_KINDS:
            if re.search(pattern, folded):
                category = category or extra_cat
                kind = extra_kind
                break
    return category, kind


def _extract_tokens(raw_text: str) -> tuple[set[str], set[str], set[str], set[str]]:
    """извлекает (colors, brands, distinctive_words, all_words) с учётом отрицаний «без ...»."""
    folded = raw_text.casefold().replace("ё", "е")
    colors: set[str] = set()
    brands: set[str] = set()
    distinctive: set[str] = set()
    all_words: set[str] = set()

    # разбиваем по знакам препинания, чтобы отрицание «без ...» не переходило за запятую
    clauses = re.split(r"[,.;:!?/()\n]+", folded)
    for clause in clauses:
        negated_budget = 0
        for raw_tok in CYR_LAT_TOKEN.findall(clause):
            tok = raw_tok.strip("-")
            if not tok or tok.isdecimal():
                continue
            if tok in ("без", "нет"):
                negated_budget = 2
                continue
            if tok in ("с", "со", "и", "но", "а", "в", "на"):
                negated_budget = 0
                continue
            if negated_budget > 0:
                negated_budget -= 1
                continue
            if tok in CAPTION_STOP or tok in ZONE_FORMS or tok in CAMPUS_FORMS:
                continue
            if ROOM.fullmatch(tok) and any(ch.isdigit() for ch in tok):
                continue

            if cstem := _color_stem(tok):
                colors.add(cstem)
                continue
            if tok in BRAND_ALIASES:
                brands.add(BRAND_ALIASES[tok])
                all_words.add(BRAND_ALIASES[tok])
                continue
            if LATIN_TOKEN.fullmatch(tok) and tok not in NON_BRAND_LATIN:
                brands.add(tok)
                all_words.add(tok)
                continue

            canonical = ALIASES.get(tok, tok)
            if len(canonical) >= 3:
                all_words.add(canonical)
                distinctive.add(canonical)
    return colors, brands, distinctive, all_words


def extract_caption_signals(raw_text: str) -> CaptionSignals:
    """извлекает открытые признаки из необязательной подписи к поисковому фото или альбому."""
    cleaned = " ".join(raw_text.strip().split())
    if not cleaned:
        return CaptionSignals()
    folded = cleaned.casefold().replace("ё", "е")
    category, kind = _infer_category_and_kind(folded)
    colors, brands, distinctive, all_words = _extract_tokens(cleaned)

    # переиспользуем parse_query, если фраза укладывается в его грамматику
    if parsed := parse_query(cleaned):
        if not category and parsed.get("category"):
            category = parsed["category"]
        if not kind and parsed.get("kind"):
            kind = parsed["kind"]
        if parsed.get("color") and (cstem := _color_stem(parsed["color"])):
            colors.add(cstem)

    # убираем из характерных слов само слово типа вещи (оно уже учтено в kind), оставляя его в all_words
    if kind:
        kind_fold = kind.casefold().replace("ё", "е")
        distinctive = {w for w in distinctive if _word_similarity(w, kind_fold) < 0.85}

    return CaptionSignals(
        category=category,
        kind=kind,
        colors=frozenset(colors),
        brands=frozenset(brands),
        words=frozenset(distinctive),
        all_words=frozenset(all_words),
    )


def extract_item_signals(item: Item) -> CaptionSignals:
    """извлекает открытые признаки из публичных полей объявления (без скрытых заметок и вопросов)."""
    safe = private_data(item)
    is_hidden = hidden(item)
    title = public_title(item)
    if safe or is_hidden:
        data = safe or item.features
        cat = str(data.get("category", ""))
        kind = str(data.get("kind", ""))
        return CaptionSignals(category=cat, kind=kind)

    data = item.features or {}
    folded_title = title.casefold().replace("ё", "е")
    inf_cat, inf_kind = _infer_category_and_kind(folded_title)
    category = str(data.get("category") or inf_cat)
    kind = str(data.get("kind") or inf_kind)

    colors, brands, distinctive, all_words = _extract_tokens(title)
    if (feat_color := str(data.get("color", "")).strip()) and (cstem := _color_stem(feat_color)):
        colors.add(cstem)
    if feat_brand := str(data.get("brand", "")).strip():
        b_fold = feat_brand.casefold().replace("ё", "е")
        b_norm = BRAND_ALIASES.get(b_fold, b_fold)
        if b_norm:
            brands.add(b_norm)
            all_words.add(b_norm)
    for extra_field in ("material", "connector"):
        if extra_val := str(data.get(extra_field, "")).strip():
            _, eb, ed, ea = _extract_tokens(extra_val)
            brands.update(eb)
            distinctive.update(ed)
            all_words.update(ea)
    if kind:
        kind_fold = kind.casefold().replace("ё", "е")
        all_words.add(kind_fold)

    return CaptionSignals(
        category=category,
        kind=kind,
        colors=frozenset(colors),
        brands=frozenset(brands),
        words=frozenset(distinctive),
        all_words=frozenset(all_words),
    )


def caption_match_bonus(
    query: CaptionSignals,
    candidate: CaptionSignals,
    weights: CaptionWeights = DEFAULT_CAPTION_WEIGHTS,
) -> float:
    """неотрицательный бонус совпадения открытых признаков; пустые поля и неизвестный бренд не штрафуются."""
    if query.is_empty:
        return 0.0
    bonus = 0.0
    if query.category and candidate.category and query.category == candidate.category:
        bonus += weights.category

    if query.kind:
        if candidate.kind and query.kind == candidate.kind:
            bonus += weights.kind
        elif candidate.all_words:
            q_kind = query.kind.casefold().replace("ё", "е")
            best_kind = max((_word_similarity(q_kind, w) for w in candidate.all_words), default=0.0)
            if best_kind >= 0.75:
                bonus += weights.kind * best_kind

    if query.colors and candidate.colors:
        matched_colors = len(query.colors & candidate.colors)
        if matched_colors:
            bonus += weights.color * (matched_colors / len(query.colors))

    if query.brands and (candidate.brands or candidate.all_words):
        brand_pool = candidate.brands | candidate.all_words
        best_brands = [
            max((_word_similarity(qb, cb) for cb in brand_pool), default=0.0) for qb in query.brands
        ]
        matched_brand_score = sum(s for s in best_brands if s >= 0.75)
        if matched_brand_score > 0.0:
            bonus += weights.brand * min(1.0, matched_brand_score / len(query.brands))

    if query.words and candidate.all_words:
        word_scores = [
            max((_word_similarity(qw, cw) for cw in candidate.all_words), default=0.0)
            for qw in query.words
        ]
        matched_word_score = sum(s for s in word_scores if s >= 0.45)
        if matched_word_score > 0.0:
            bonus += weights.words * min(1.0, matched_word_score / len(query.words))

    return min(weights.max_boost, bonus)

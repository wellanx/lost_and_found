"""зеркальный сценарий «ищу»: категория → примерная дата (отсечь старое) → выдача и публикация «ищу»."""

import re
from datetime import date, datetime, timedelta

from app.dialogs.browse import render_list
from app.dialogs.cards import card
from app.dialogs.found import category_buttons
from app.dialogs.menu import HOME
from app.domain.categories import CATEGORIES, DOCS_WARNING, is_document_like
from app.domain.dates import found_date
from app.domain.events import Button, Screen
from app.domain.filters import Filters
from app.domain.items import Item
from app.domain.search import parse_query
from app.domain.storage import MOSCOW
from app.services.browse import resume, start
from app.services.catalog import Catalog

LOST_STALE = Screen(
    "**форма устарела**\n\nначни заново.",
    (Button("🔎 ищу", "lost"), HOME),
)

LOST_START = Screen(
    "**🔎 ищу · шаг 1 из 2**\n\n"
    "выбери **категорию** потерянной вещи, напиши пару слов (например «термос») "
    "или **пришли фото вещи**.",
    (
        *category_buttons("l:cat"),
        Button("все категории", "l:cat:all", "все вещи"),
        Button("📷 по фото", "l:photo"),
        HOME,
    ),
    "lcat",
)

LOST_PASS_GUIDE = (
    "**🪪 потерял пропуск цу?**\n\n"
    "сразу **заблокируй его в «маяке»** (@mayak_support, команда /mayak).\n"
    "ссылка · https://time.cu.ru/tsentralnyy-universitet/messages/@mayak_support\n"
    "инструкция · https://note.cu.ru/at/94584a63-473f-4c09-8c60-9288f5e55314"
)


def photo_search_prompt() -> Screen:
    return Screen(
        "**📷 поиск по фото**\n\n"
        "пришли от 1 до 3 фото одной вещи одним сообщением. лучше с разных сторон.\n"
        "в подписи можно указать цвет, марку и приметы, например «чёрный термос stanley с белой наклейкой».\n"
        "поисковые фото не попадут в каталог. не отправляй документы, пропуска и карты.",
        (Button("назад", "lost"), HOME),
        "lphoto",
    )


def visual_doc_blocked_screen(*, is_pass: bool = False) -> Screen:
    extra = f"\n\n{LOST_PASS_GUIDE}" if is_pass else ""
    return Screen(
        "⚠️ **документы, пропуска и карты не ищем по фото**\n\n"
        "обработка остановлена. пожалуйста, не отправляй снимки документов, пропусков и карт — "
        f"используй безопасный поиск по категории.{extra}",
        (
            Button("🪪 карты и документы", "l:cat:docs", "🪪 документы"),
            Button("поиск по категории", "lost", "по категории"),
            HOME,
        ),
        "lphoto",
    )


def visual_unavailable_screen() -> Screen:
    return Screen(
        "⚠️ **поиск по фото временно недоступен**\n\n"
        "сервис сравнения фотографий сейчас не отвечает. "
        "обычный поиск по категории и публикация работают как обычно.",
        (Button("поиск по категории", "lost", "по категории"), HOME),
        "lphoto",
    )


def visual_read_error_screen() -> Screen:
    return Screen(
        "⚠️ **не удалось прочитать файл**\n\nпришли обычное фото вещи (jpeg, png, webp или heic).",
        (Button("поиск по категории", "lost", "по категории"), HOME),
        "lphoto",
    )


def visual_too_many_photos_screen(count: int) -> Screen:
    return Screen(
        f"⚠️ **получено {count} фото — для поиска нужно от 1 до 3**\n\n"
        "выбери до 3 лучших фото одной вещи и пришли заново одним сообщением.",
        (Button("поиск по категории", "lost", "по категории"), HOME),
        "lphoto",
    )


def pass_lost_screen() -> Screen:
    return Screen(
        LOST_PASS_GUIDE,
        (Button("искать документы", "l:cat:docs", "🪪 документы"), HOME),
        "lost_pass",
    )


def date_step_screen(cat: str) -> Screen:
    cat_label = "все категории" if cat == "all" else CATEGORIES[cat].label
    warn = f"\n\n{DOCS_WARNING}" if cat == "docs" else ""
    return Screen(
        f"**🔎 ищу · шаг 2 из 2 · примерная дата**\n"
        f"категория · {cat_label}\n\n"
        "**когда примерно потерял?** отфильтрую слишком старые посты и покажу свежие находки "
        f"(выбери вариант или напиши дату, например 25.12).{warn}",
        (
            Button("сегодня", f"l:day:{cat}:today"),
            Button("вчера", f"l:day:{cat}:yesterday"),
            Button("за 3 дня", f"l:day:{cat}:three"),
            Button("не помню", f"l:day:{cat}:any"),
            Button("назад", "lost"),
            HOME,
        ),
        f"ldate:{cat}",
    )


def lost_form_screen(item: Item | None) -> Screen:
    if item is None:
        return LOST_STALE
    key = f"{item.id}:{item.version}"
    cat = item.features.get("category", "")
    warn = f"\n\n{DOCS_WARNING}" if is_document_like(item.title, cat) else ""

    if item.stage == "lost_confirm":
        parts = [f"**{item.title}**"]
        if item.place:
            parts.append(item.place)
        if item.found_on:
            parts.append(item.found_on.strftime("%d.%m.%Y"))
        if item.has_uploads:
            parts.append(f"📷 фото · {item.photo_count}")
        return Screen(
            "**📢 выложить пост «ищу»?**\n\n" + " · ".join(parts) + warn,
            (Button("✅ выложить", f"l:pubnow:{key}"), HOME),
            f"lpub:{key}",
        )

    photo_note = f"\n\n📷 **фото прикреплено · {item.photo_count}**" if item.has_uploads else ""
    buttons: list[Button] = []
    if item.has_uploads:
        buttons.append(Button("выложить", f"l:pubnow:{key}"))
    buttons.extend([Button("назад", "lost"), HOME])
    return Screen(
        "**📢 выложить «ищу»**\n\n"
        "напиши в одном сообщении, **что потерял и где примерно** "
        "(например «чёрный термос, B528»).\n"
        f"📷 если есть фото своей вещи — **прикрепи его**, так её быстрее узнают.{photo_note}{warn}",
        tuple(buttons),
        f"ldesc:{key}",
    )


async def _publish_lost(catalog: Catalog, item: Item) -> Screen:
    from app.services.ops import is_flag_enabled

    if await is_flag_enabled(catalog.conn, "pause_publications"):
        return Screen(
            "⏸ **публикация временно приостановлена**\n\nкаталог доступен для просмотра.",
            (Button("📋 все потеряшки", "latest"), HOME),
        )
    published = await catalog.publish_lost_now(item.id, item.version)
    if not published:
        return LOST_STALE
    return card(
        published,
        catalog.actor,
        "✅ **готово! пост «ищу» опубликован в time и telegram.**\n"
        "если кто-то найдёт вещь или появится похожее объявление, я напишу.\n\n",
    )


async def _run_search(catalog: Catalog, cat: str, choice: str) -> Screen:
    today = datetime.now(MOSCOW).date()
    filters: Filters = {}
    if cat != "all" and cat in CATEGORIES:
        filters["category"] = cat
    if choice == "today":
        filters["loss"] = today.isoformat()
    elif choice == "yesterday":
        filters["loss"] = (today - timedelta(days=1)).isoformat()
    elif choice == "three":
        filters["date"] = f"{(today - timedelta(days=2)).isoformat()}/{today.isoformat()}"
    elif choice != "any":
        day = found_date(choice, today)
        if day:
            filters["loss"] = day.isoformat()
    return await render_list(catalog, await start(catalog, filters))


def _loss_day_from_filters(filters: Filters) -> date | None:
    raw = filters.get("loss") or (
        filters.get("date", "").split("/")[0] if "date" in filters else ""
    )
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


async def lost_route(catalog: Catalog, action: str, step: str, value: str) -> Screen | None:
    if action == "lost":
        await catalog.clear_unfinished()
        return LOST_START
    if action == "l:photo":
        await catalog.clear_unfinished()
        return photo_search_prompt()
    if action == "l:pass":
        return pass_lost_screen()

    if m := re.fullmatch(r"l:cat:([a-z]+)", action):
        cat = m[1]
        if cat != "all" and cat not in CATEGORIES:
            return LOST_START
        return date_step_screen(cat)

    if m := re.fullmatch(r"l:day:([a-z]+):(today|yesterday|three|any)", action):
        cat = m[1]
        if cat != "all" and cat not in CATEGORIES:
            return LOST_START
        return await _run_search(catalog, cat, m[2])

    if m := re.fullmatch(r"l:nodate:([a-f0-9]{12})", action):
        view = await resume(catalog, m[1])
        if not view:
            return LOST_START
        relaxed = {k: v for k, v in view.filters.items() if k not in ("loss", "date", "exact")}
        return await render_list(catalog, await start(catalog, relaxed))

    # выложить пост «ищу» из результатов поиска (категория и дата уже перенесены)
    if m := re.fullmatch(r"l:pub:([a-f0-9]{12})", action):
        view = await resume(catalog, m[1])
        filters = view.filters if view else {}
        cat = filters.get("category", "").split(",")[0] if filters.get("category") else ""
        loss_day = _loss_day_from_filters(filters)
        form = await catalog.start_lost(
            category=cat,
            loss_day=loss_day,
            place=filters.get("place", ""),
            features={
                k: v
                for k, v in filters.items()
                if k in ("category", "kind", "campus", "color", "size", "brand")
            },
        )
        return lost_form_screen(form)

    if m := re.fullmatch(r"l:pubnow:(\d+):(\d+)", action):
        form = await catalog.get_draft(int(m[1]), int(m[2]))
        if not form:
            existing = await catalog.publish_lost_now(int(m[1]), int(m[2]))
            if existing:
                return card(
                    existing,
                    catalog.actor,
                    "✅ **готово! пост «ищу» опубликован в time и telegram.**\n\n",
                )
            return LOST_STALE
        return await _publish_lost(catalog, form)

    # свободный ввод на шагах поиска и публикации «ищу»
    if not action and value:
        if step == "lphoto":
            cur = photo_search_prompt()
            for btn in cur.buttons:
                if btn.matches(value):
                    return await lost_route(catalog, btn.action, step, "")
            if is_document_like(value):
                is_pass = bool(re.search(r"пропуск|студбилет|студак", value, re.IGNORECASE))
                return visual_doc_blocked_screen(is_pass=is_pass)
            return Screen(
                "пришли именно фото своей вещи или нажми «назад» для поиска по категории.\n\n"
                + cur.text,
                cur.buttons,
                "lphoto",
            )
        if step == "lcat":
            for btn in LOST_START.buttons:
                if btn.matches(value):
                    return await lost_route(catalog, btn.action, step, "")
            if re.search(r"пропуск|студбилет|студак", value, re.IGNORECASE):
                return pass_lost_screen()
            if parsed := parse_query(value):
                return await render_list(catalog, await start(catalog, parsed))
            return Screen(
                "⚠️ **не удалось разобрать запрос.**\n\nвыбери категорию или напиши пару слов.",
                LOST_START.buttons,
                "lcat",
            )
        if m := re.fullmatch(r"ldate:([a-z]+)", step):
            cat = m[1]
            cur = date_step_screen(cat)
            for btn in cur.buttons:
                if btn.matches(value):
                    return await lost_route(catalog, btn.action, step, "")
            low = value.casefold().replace("ё", "е")
            if low in ("не помню", "любая", "пропустить"):
                return await _run_search(catalog, cat, "any")
            if day := found_date(value):
                return await _run_search(catalog, cat, day.strftime("%d.%m.%Y"))
            return Screen(
                "⚠️ **проверь дату** (например 25.12 или «вчера»).\n\n" + cur.text,
                cur.buttons,
                step,
            )
        if m := re.fullmatch(r"ldesc:(\d+):(\d+)", step):
            form = await catalog.get_draft(int(m[1]), int(m[2]))
            if not form:
                return LOST_STALE
            updated = await catalog.set_lost_description(form, value)
            if not updated:
                cur = lost_form_screen(form)
                return Screen(
                    "⚠️ напиши короче (до 140 символов).\n\n" + cur.text, cur.buttons, step
                )
            return await _publish_lost(catalog, updated)
    return None

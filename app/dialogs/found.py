"""минималистичный 4-шаговый сценарий находки с обязательным фото (кроме документов)."""

import re

from app.dialogs.cards import card, in_place_suffix, parse_in_place
from app.dialogs.menu import HOME
from app.domain.categories import CATEGORIES, DOCS_WARNING, is_document_like
from app.domain.dates import found_date
from app.domain.events import Button, Screen
from app.domain.items import Item
from app.domain.photos import photo_required
from app.services.catalog import Catalog

CATEGORY_CAPTIONS = {
    "shoes": "👟 обувь",
    "clothes": "🧥 одежда",
    "tech": "🎧 техника",
    "docs": "🪪 документы",
    "keys": "🔑 ключи",
    "bags": "🎒 сумки",
    "bottles": "💧 термосы",
    "other": "📦 другое",
}

STALE = Screen(
    "**форма устарела**\n\nначни заново.",
    (Button("📸 нашёл", "found"), HOME),
)


def category_buttons(prefix: str) -> tuple[Button, ...]:
    return tuple(
        Button(cat.label, f"{prefix}:{code}", CATEGORY_CAPTIONS[code])
        for code, cat in CATEGORIES.items()
    )


FOUND_START = Screen(
    "**📸 нашёл · шаг 1 из 4**\n\n"
    "выбери **категорию вещи** — или сразу пришли **фото с подписью** "
    "(например «чёрный термос, B528»).",
    (*category_buttons("f:cat"), HOME),
    "fcat",
)


def _form_summary(item: Item) -> str:
    parts = [f"**{item.title}**"]
    if item.place:
        parts.append(item.place)
    if item.found_on:
        parts.append(item.found_on.strftime("%d.%m.%Y"))
    if item.has_uploads:
        parts.append(f"📷 фото · {item.photo_count}")
    return " · ".join(parts)


def _has_custom_description(item: Item) -> bool:
    return bool(item.place) or (
        item.title not in ("", "фото без описания")
        and item.title not in {c.title for c in CATEGORIES.values()}
    )


def found_draft_screen(item: Item | None) -> Screen:
    if item is None:
        return STALE
    key = f"{item.id}:{item.version}"
    cat = item.features.get("category", "")
    warn = (
        f"\n\n{DOCS_WARNING}"
        if is_document_like(item.title, cat, item.features.get("kind", ""))
        else ""
    )

    if item.stage == "category":
        note = "📷 **фото прикреплено**\n\n" if item.has_uploads else ""
        return Screen(
            f"**📸 нашёл · шаг 1 из 4**\n\n{note}выбери **категорию** найденной вещи:",
            (*category_buttons(f"f:dcat:{key}"), HOME),
            f"fcat:{key}",
        )

    if item.stage == "founddate":
        cat_label = CATEGORIES[cat].label if cat in CATEGORIES else "вещь"
        photo_note = f"\n📷 **фото прикреплено · {item.photo_count}**" if item.has_uploads else ""
        return Screen(
            f"**📸 нашёл · шаг 2 из 4 · дата**\n"
            f"категория · {cat_label}{photo_note}\n\n"
            f"**когда нашёл вещь?** выбери день или напиши дату (например 25.12).{warn}",
            (
                Button("сегодня", f"f:date:{key}:today"),
                Button("вчера", f"f:date:{key}:yesterday"),
                Button("не помню", f"f:date:{key}:unknown"),
                Button("назад", f"f:back:{key}:cat"),
                HOME,
            ),
            f"fdate:{key}",
        )

    if item.stage == "describe":
        # для документов фото НЕ нужно — только короткое текстовое описание
        if not photo_required(item):
            return Screen(
                "**🪪 нашёл · шаг 3 из 4 · описание**\n\n"
                "напиши, **что нашёл и где** (например «пропуск цу, холл дуката»)."
                f"{warn}",
                (Button("назад", f"f:back:{key}:date"), HOME),
                f"fdesc:{key}",
            )

        # фото уже прикрепили (без подписи) — можно дописать текст или нажать «дальше»
        if item.has_uploads:
            return Screen(
                "**📸 нашёл · шаг 3 из 4 · описание**\n\n"
                f"📷 **фото прикреплено · {item.photo_count}**\n"
                "напиши, **что это и где нашёл** (например «чёрный термос, B528»), "
                f"или нажми **дальше**.{warn}",
                (
                    Button("дальше", f"f:skipdesc:{key}"),
                    Button("назад", f"f:back:{key}:date"),
                    HOME,
                ),
                f"fdesc:{key}",
            )

        # пользователь уже написал текст, но фото ещё не прислал -> просим фото явно!
        if _has_custom_description(item):
            saved = item.title + (f", {item.place}" if item.place else "")
            return Screen(
                "**📷 нужно фото вещи**\n\n"
                f"описание сохранил · **{saved}**\n\n"
                "**пришли хотя бы одно фото находки** — без него пост не выложить, "
                "чтобы владелец точно узнал свою вещь.",
                (Button("назад", f"f:back:{key}:date"), HOME),
                f"fdesc:{key}",
            )

        # первичный экран шага 3: главный визуальный акцент на обязательном фото
        return Screen(
            "**📸 нашёл · шаг 3 из 4 · фото и описание**\n\n"
            "📷 **обязательно пришли фото вещи.**\n"
            "в подписи к фото (или отдельным сообщением) напиши, **что это и где нашёл** — "
            f"например «чёрный термос, B528».{warn}",
            (Button("назад", f"f:back:{key}:date"), HOME),
            f"fdesc:{key}",
        )

    # шаг 4: где вещь сейчас? (сразу публикует!)
    summary_line = _form_summary(item)
    page = item.storage_flow.get("page", "")
    if page == "here":
        buttons: list[Button] = []
        if item.place:
            buttons.append(Button("там же", f"f:pub:{key}:here:same"))
        buttons.extend([Button("назад", f"f:flow:{key}:root"), HOME])
        hint = " или нажми **там же**." if item.place else "."
        return Screen(
            f"**📸 нашёл · шаг 4 из 4 · где оставил?**\n"
            f"{summary_line}\n\n"
            f"напиши, **где именно оставил вещь**{hint}",
            tuple(buttons),
            f"fwhere:{key}",
        )
    if page == "desk":
        return Screen(
            f"**📸 нашёл · шаг 4 из 4 · куда передал?**\n"
            f"{summary_line}\n\n"
            "выбери вариант или напиши сам, **кому передал вещь**:",
            (
                Button("ресепшен", f"f:pub:{key}:desk:reception"),
                Button("гардероб", f"f:pub:{key}:desk:coat"),
                Button("охрана", f"f:pub:{key}:desk:security"),
                Button("назад", f"f:flow:{key}:root"),
                HOME,
            ),
            f"fwhere:{key}",
        )
    return Screen(
        f"**📸 нашёл · шаг 4 из 4 · где вещь сейчас?**\n{summary_line}{warn}",
        (
            Button("пока у меня", f"f:pub:{key}:finder", "у меня"),
            Button("оставил на месте", f"f:flow:{key}:here", "на месте"),
            Button("передал сотруднику", f"f:flow:{key}:desk", "сотруднику"),
            Button("назад", f"f:back:{key}:desc"),
            HOME,
        ),
        f"fwhere:{key}",
    )


def move_storage_screen(
    item: Item, page: str = "", *, in_place: bool = False, cover_photo: int = 1
) -> Screen:
    key = f"{item.id}:{item.version}"
    suffix = in_place_suffix(in_place, cover_photo)
    if page == "here":
        buttons: list[Button] = []
        if item.place:
            buttons.append(Button("там же", f"f:mv:{key}:here:same{suffix}"))
        buttons.append(Button("назад", f"move:{key}{suffix}"))
        if not in_place:
            buttons.append(HOME)
        hint = " или нажми **там же**." if item.place else "."
        return Screen(
            f"**№{item.id} · где оставил вещь?**\n\nнапиши место{hint}",
            tuple(buttons),
            f"mvhere:{key}{suffix}",
            in_place=in_place,
            keep_photo=True,
        )
    if page == "desk":
        desk_buttons = [
            Button("ресепшен", f"f:mv:{key}:desk:reception{suffix}"),
            Button("гардероб", f"f:mv:{key}:desk:coat{suffix}"),
            Button("охрана", f"f:mv:{key}:desk:security{suffix}"),
            Button("назад", f"move:{key}{suffix}"),
        ]
        if not in_place:
            desk_buttons.append(HOME)
        return Screen(
            f"**№{item.id} · куда передал вещь?**\n\nвыбери вариант или напиши сам:",
            tuple(desk_buttons),
            f"mvdesk:{key}{suffix}",
            in_place=in_place,
            keep_photo=True,
        )
    root_buttons = [
        Button("пока у меня", f"f:mv:{key}:finder{suffix}", "у меня"),
        Button("оставил на месте", f"f:mvf:{key}:here{suffix}", "на месте"),
        Button("передал сотруднику", f"f:mvf:{key}:desk{suffix}", "сотруднику"),
        Button("назад", f"open:{item.id}{suffix}"),
    ]
    if not in_place:
        root_buttons.append(HOME)
    return Screen(
        f"**№{item.id} · где вещь сейчас?**",
        tuple(root_buttons),
        f"mv:{key}{suffix}",
        in_place=in_place,
        keep_photo=True,
    )


async def _publish_now(
    catalog: Catalog, item: Item, *, storage: str, info: dict[str, str] | None = None
) -> Screen:
    from app.services.ops import is_flag_enabled

    if await is_flag_enabled(catalog.conn, "pause_publications"):
        return Screen(
            "⏸ **публикация временно приостановлена**\n\nкаталог доступен для просмотра.",
            (Button("📋 все потеряшки", "latest"), HOME),
        )
    if photo_required(item) and not item.has_uploads:
        return found_draft_screen(await catalog.set_draft_step(item, "describe"))
    published = await catalog.publish_now(item.id, item.version, storage=storage, info=info)
    if not published:
        return STALE
    return card(
        published, catalog.actor, "✅ **готово! находка опубликована в time и telegram.**\n\n"
    )


async def found_route(
    catalog: Catalog,
    action: str,
    step: str,
    value: str,
    *,
    in_place: bool = False,
    cover_photo: int = 1,
) -> Screen | None:
    if action == "found":
        await catalog.clear_unfinished()
        return FOUND_START

    # выбор категории (шаг 1)
    if action.startswith("f:cat:"):
        code = action.split(":")[2]
        form = await catalog.start_found(code)
        return found_draft_screen(form) if form else FOUND_START

    # выбор категории для формы с фото
    if m := re.fullmatch(r"f:dcat:(\d+):(\d+):([a-z]+)", action):
        form = await catalog.get_draft(int(m[1]), int(m[2]))
        if not form:
            return STALE
        return found_draft_screen(await catalog.set_category(form, m[3]))

    # шаг 2: выбор даты кнопкой
    if m := re.fullmatch(r"f:date:(\d+):(\d+):(today|yesterday|unknown)", action):
        form = await catalog.get_draft(int(m[1]), int(m[2]))
        if not form:
            return STALE
        day = None if m[3] == "unknown" else found_date("сегодня" if m[3] == "today" else "вчера")
        return found_draft_screen(await catalog.set_found_date(form, day))

    # шаг 3 -> 4 без текста (только если фото уже прикрепили!)
    if m := re.fullmatch(r"f:skipdesc:(\d+):(\d+)", action):
        form = await catalog.get_draft(int(m[1]), int(m[2]))
        if not form:
            return STALE
        if photo_required(form) and not form.has_uploads:
            return found_draft_screen(form)
        return found_draft_screen(await catalog.set_draft_step(form, "storage"))

    # шаг назад внутри 4-шаговой формы
    if m := re.fullmatch(r"f:back:(\d+):(\d+):(cat|date|desc)", action):
        form = await catalog.get_draft(int(m[1]), int(m[2]))
        if not form:
            return STALE
        if m[3] == "cat":
            return found_draft_screen(await catalog.set_draft_step(form, "category"))
        if m[3] == "date":
            return found_draft_screen(await catalog.set_draft_step(form, "founddate"))
        return found_draft_screen(await catalog.set_draft_step(form, "describe"))

    # подшаги шага 4 (где оставил / куда передал)
    if m := re.fullmatch(r"f:flow:(\d+):(\d+):(root|here|desk)", action):
        form = await catalog.get_draft(int(m[1]), int(m[2]))
        if not form:
            return STALE
        flow = {} if m[3] == "root" else {"page": m[3]}
        return found_draft_screen(await catalog.set_draft_step(form, "storage", flow=flow))

    # мгновенная публикация с шага 4
    if m := re.fullmatch(r"f:pub:(\d+):(\d+):(finder|here|desk)(?::([a-z]+))?", action):
        form = await catalog.get_draft(int(m[1]), int(m[2]))
        if not form:
            existing = await catalog.publish_now(int(m[1]), int(m[2]), storage=m[3])
            if existing:
                return card(
                    existing,
                    catalog.actor,
                    "✅ **готово! находка опубликована в time и telegram.**\n\n",
                )
            return STALE
        storage_kind, arg = m[3], m[4] or ""
        info: dict[str, str] = {}
        if storage_kind == "here":
            info = {"detail": form.place} if arg == "same" and form.place else {}
        elif storage_kind == "desk":
            info = {"point": arg or "other"}
        return await _publish_now(catalog, form, storage=storage_kind, info=info)

    # смена места хранения у опубликованной находки
    if m := re.fullmatch(r"move:(\d+):(\d+)", action):
        item = await catalog.open(int(m[1]))
        if not item or item.status != "active":
            return card(item, catalog.actor, in_place=in_place, cover_photo=cover_photo)
        if item.author_id != catalog.actor:
            return card(
                item,
                catalog.actor,
                "изменять запись может только автор.\n\n",
                in_place=in_place,
                cover_photo=cover_photo,
            )
        if item.version != int(m[2]):
            return card(
                item,
                catalog.actor,
                "карточка изменилась.\n\n",
                in_place=in_place,
                cover_photo=cover_photo,
            )
        return move_storage_screen(item, in_place=in_place, cover_photo=cover_photo)

    if m := re.fullmatch(r"f:mvf:(\d+):(\d+):(here|desk)", action):
        item = await catalog.open(int(m[1]))
        if not item or item.status != "active":
            return card(item, catalog.actor, in_place=in_place, cover_photo=cover_photo)
        if item.author_id != catalog.actor:
            return card(
                item,
                catalog.actor,
                "изменять запись может только автор.\n\n",
                in_place=in_place,
                cover_photo=cover_photo,
            )
        if item.version != int(m[2]):
            return card(
                item,
                catalog.actor,
                "карточка изменилась.\n\n",
                in_place=in_place,
                cover_photo=cover_photo,
            )
        return move_storage_screen(item, m[3], in_place=in_place, cover_photo=cover_photo)

    if m := re.fullmatch(r"f:mv:(\d+):(\d+):(finder|here|desk)(?::([a-z]+))?", action):
        lid, ver, storage_kind, arg = int(m[1]), int(m[2]), m[3], m[4] or ""
        item = await catalog.open(lid)
        if not item or item.status != "active":
            return card(item, catalog.actor, in_place=in_place, cover_photo=cover_photo)
        if item.author_id != catalog.actor:
            return card(
                item,
                catalog.actor,
                "изменять запись может только автор.\n\n",
                in_place=in_place,
                cover_photo=cover_photo,
            )
        if item.version != ver:
            return card(
                item,
                catalog.actor,
                "карточка изменилась.\n\n",
                in_place=in_place,
                cover_photo=cover_photo,
            )
        info = {}
        if storage_kind == "here":
            info = {"detail": item.place} if arg == "same" and item.place else {}
        elif storage_kind == "desk":
            info = {"point": arg or "other"}
        updated = await catalog.change(lid, ver, storage=storage_kind, info=info)
        return card(
            updated or await catalog.open(lid),
            catalog.actor,
            "✅ **место хранения обновлено.**\n\n" if updated else "карточка изменилась.\n\n",
            in_place=in_place,
            cover_photo=cover_photo,
        )

    # свободный текст на шагах 1–4 и при смене места
    if not action and value:
        if step == "fcat":
            for btn in FOUND_START.buttons:
                if btn.matches(value):
                    return await found_route(catalog, btn.action, step, "")
            form = await catalog.draft(re.sub(r"^наш[её]л[аи]?\s+", "", value, flags=re.IGNORECASE))
            if form:
                return found_draft_screen(form)
            return Screen(
                "⚠️ **не удалось разобрать описание.**\n\n"
                "выбери категорию или напиши короче (до 140 символов).",
                FOUND_START.buttons,
                "fcat",
            )
        if m := re.fullmatch(r"fcat:(\d+):(\d+)", step):
            form = await catalog.get_draft(int(m[1]), int(m[2]))
            if not form:
                return STALE
            cur = found_draft_screen(form)
            for btn in cur.buttons:
                if btn.matches(value):
                    return await found_route(catalog, btn.action, step, "")
            return cur
        if m := re.fullmatch(r"fdate:(\d+):(\d+)", step):
            form = await catalog.get_draft(int(m[1]), int(m[2]))
            if not form:
                return STALE
            low = value.casefold().replace("ё", "е")
            if low in ("не помню", "пропустить"):
                return found_draft_screen(await catalog.set_found_date(form, None))
            day = found_date(value)
            if day:
                return found_draft_screen(await catalog.set_found_date(form, day))
            cur = found_draft_screen(form)
            return Screen(
                "⚠️ **проверь дату** (например 25.12 или «вчера»).\n\n" + cur.text,
                cur.buttons,
                step,
            )
        if m := re.fullmatch(r"fdesc:(\d+):(\d+)", step):
            form = await catalog.get_draft(int(m[1]), int(m[2]))
            if not form:
                return STALE
            updated = await catalog.set_found_description(form, value)
            if updated:
                return found_draft_screen(updated)
            cur = found_draft_screen(form)
            return Screen("⚠️ напиши короче (до 140 символов).\n\n" + cur.text, cur.buttons, step)
        if m := re.fullmatch(r"fwhere:(\d+):(\d+)", step):
            form = await catalog.get_draft(int(m[1]), int(m[2]))
            if not form:
                return STALE
            cur = found_draft_screen(form)
            for btn in cur.buttons:
                if btn.matches(value):
                    return await found_route(catalog, btn.action, step, "")
            page = form.storage_flow.get("page", "")
            if page == "here":
                return await _publish_now(
                    catalog, form, storage="here", info={"detail": value[:120]}
                )
            if page == "desk":
                return await _publish_now(
                    catalog, form, storage="desk", info={"point": "other", "detail": value[:120]}
                )
            return cur
        step_base, step_in_place, step_cover = parse_in_place(step)
        if m := re.fullmatch(r"mv(here|desk):(\d+):(\d+)", step_base):
            if re.fullmatch(r"[№#]\s*[1-9][0-9]{0,17}", value):
                return None
            kind, lid, ver = m[1], int(m[2]), int(m[3])
            item = await catalog.open(lid)
            if not item or item.status != "active":
                return card(item, catalog.actor, in_place=step_in_place, cover_photo=step_cover)
            if item.author_id != catalog.actor or item.version != ver:
                return card(
                    item,
                    catalog.actor,
                    "карточка изменилась.\n\n",
                    in_place=step_in_place,
                    cover_photo=step_cover,
                )
            cur = move_storage_screen(item, kind, in_place=step_in_place, cover_photo=step_cover)
            for btn in cur.buttons:
                if btn.matches(value):
                    btn_action, btn_in_place, btn_cover = parse_in_place(btn.action)
                    return await found_route(
                        catalog,
                        btn_action,
                        step,
                        "",
                        in_place=btn_in_place or step_in_place,
                        cover_photo=btn_cover if btn_in_place else step_cover,
                    )
            info = (
                {"detail": value[:120]}
                if kind == "here"
                else {"point": "other", "detail": value[:120]}
            )
            updated = await catalog.change(lid, ver, storage=kind, info=info)
            return card(
                updated or await catalog.open(lid),
                catalog.actor,
                "✅ **место хранения обновлено.**\n\n" if updated else "карточка изменилась.\n\n",
                in_place=step_in_place,
                cover_photo=step_cover,
            )
    return None

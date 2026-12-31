"""выдача поиска «ищу» и «все потеряшки» компактными карточками с группировкой по дням."""

import re
from datetime import date, datetime, timedelta

from app.dialogs.cards import card
from app.dialogs.menu import HOME
from app.domain.categories import CAMPUSES, CATEGORIES
from app.domain.dates import format_day_label, moscow_today
from app.domain.events import Button, Screen, StreamMeta
from app.domain.filters import Filters, describe_filters
from app.domain.items import Item
from app.domain.search import parse_query
from app.domain.storage import origin, private_data, public_title
from app.services.browse import (
    Batch,
    View,
    capture_seen_baseline,
    claim_batch,
    count_new_findings,
    current_view,
    matching_ids,
    resume,
    start,
)
from app.services.catalog import Catalog
from app.services.guide import BOOKS_URL, REGISTRY_URL
from app.services.subscriptions import has_criteria, normalize_sub_filters

PAGE = 10
ACTION = re.compile(r"b:([a-f0-9]{12}):(more|older|newer|pick|back):([0-9]{1,18})")
CAMPUS_ACTION = re.compile(r"b:([a-f0-9]{12}):campus:(dukat|ct|all)")
EXPIRED = Screen(
    "**список устарел**\n\nоткрой каталог заново.",
    (Button("📋 все потеряшки", "latest"), HOME),
)


def _plural(count: int, one: str, few: str, many: str) -> str:
    n = abs(count) % 100
    if 11 <= n <= 19:
        return many
    tail = n % 10
    if tail == 1:
        return one
    if 2 <= tail <= 4:
        return few
    return many


def _found_verb(count: int, *, is_mixed: bool) -> str:
    n = abs(count) % 100
    if not is_mixed and n % 10 == 1 and n != 11:
        return "найдена"
    return "найдено"


def summary(item: Item) -> str:
    place = "" if private_data(item) else item.place
    if not place:
        site = origin(item)
        if site not in {"skip", "other"}:
            place = CAMPUSES[site]
    day = item.found_on.strftime("%d.%m") if item.found_on else ""
    head = f"🔴 ищу · №{item.id}" if item.kind == "lost" else f"№{item.id}"
    return " · ".join(filter(None, (head, public_title(item), place, day)))


def _user_filters(filters: Filters) -> Filters:
    return {k: v for k, v in filters.items() if k != "type"}


def _is_all_catalog(filters: Filters) -> bool:
    """отличает режим «все потеряшки» (type=all, в том числе с фильтром корпуса) от поиска «ищу»."""
    return filters.get("type") == "all"


def _is_only_new(filters: Filters) -> bool:
    """режим просмотра только новых находок с прошлого визита в каталог."""
    return filters.get("only_new") == "1"


def _is_visual(filters: Filters) -> bool:
    """режим выдачи похожих находок по фотографии (сортировка по сходству без групп дней)."""
    return filters.get("visual") == "1"


def _tracks_catalog_seen(filters: Filters) -> bool:
    """история просмотров каталога обновляется только для «всех потеряшек» и «новых находок»."""
    return _is_all_catalog(filters) or _is_only_new(filters)


def latest_choice_screen(new_count: int, total_all: int) -> Screen:
    verb = "появилась" if (abs(new_count) % 10 == 1 and abs(new_count) % 100 != 11) else "появилось"
    noun = _plural(new_count, "находка", "находки", "находок")
    new_label = f"показать новые · {new_count}"
    all_label = f"показать все · {total_all}"
    new_short = new_label if len(new_label) <= 18 else f"новые · {new_count}"
    all_short = all_label if len(all_label) <= 18 else f"все · {total_all}"
    return Screen(
        f"📋 **все потеряшки**\n\nс прошлого просмотра {verb} {new_count} {noun}.",
        (
            Button(new_label, "latest:new", new_short),
            Button(all_label, "latest:all", all_short),
            HOME,
        ),
        "latest_choice",
    )


def _compact_filter_parts(
    filters: Filters, *, today: date | None = None, loss_prefix: str = ""
) -> list[str]:
    now_day = today or moscow_today()
    parts: list[str] = []
    if cat := filters.get("category"):
        parts.append(
            ", ".join(CATEGORIES[c].title if c in CATEGORIES else c for c in cat.split(",") if c)
        )
    if words := filters.get("words"):
        parts.append(words)
    if loss := filters.get("loss"):
        day_txt = format_day_label(date.fromisoformat(loss), today=now_day)
        parts.append(f"{loss_prefix}{day_txt}" if loss_prefix else day_txt)
    if dr := filters.get("date"):
        first_s, _, last_s = dr.partition("/")
        if last_s:
            first_d = date.fromisoformat(first_s)
            last_d = date.fromisoformat(last_s)
            if first_d == now_day - timedelta(days=2) and last_d == now_day:
                parts.append("за 3 дня")
            elif first_d == last_d:
                parts.append(format_day_label(first_d, today=now_day))
            else:
                parts.append(f"{first_d.strftime('%d.%m')}–{last_d.strftime('%d.%m')}")
    if site := filters.get("campus"):
        parts.append(CAMPUSES.get(site, site))
    rest = {
        k: v
        for k, v in filters.items()
        if k
        not in (
            "category",
            "words",
            "loss",
            "date",
            "campus",
            "only_new",
            "new_ids",
            "visual",
            "visual_ids",
            "visual_frames",
        )
    }
    if rest and (extra := describe_filters(rest)):
        parts.extend(extra.splitlines())
    return parts


def _campus_buttons(view: View) -> list[Button]:
    current = view.filters.get("campus", "")
    if current == "dukat":
        return [
            Button("только цт", f"b:{view.token}:campus:ct", "🏢 цт"),
            Button("все корпуса", f"b:{view.token}:campus:all"),
        ]
    if current == "ct":
        return [
            Button("только дукат", f"b:{view.token}:campus:dukat", "🏢 дукат"),
            Button("все корпуса", f"b:{view.token}:campus:all"),
        ]
    if current:
        return [
            Button("только дукат", f"b:{view.token}:campus:dukat", "🏢 дукат"),
            Button("только цт", f"b:{view.token}:campus:ct", "🏢 цт"),
            Button("все корпуса", f"b:{view.token}:campus:all"),
        ]
    return [
        Button("только дукат", f"b:{view.token}:campus:dukat", "🏢 дукат"),
        Button("только цт", f"b:{view.token}:campus:ct", "🏢 цт"),
    ]


def _group_by_day(items: list[Item]) -> list[tuple[date | None, list[Item]]]:
    groups: list[tuple[date | None, list[Item]]] = []
    for item in items:
        day = item.found_on
        if groups and groups[-1][0] == day:
            groups[-1][1].append(item)
        else:
            groups.append((day, [item]))
    return groups


def _footer_buttons(view: View, *, remaining: int, seq: int) -> tuple[Button, ...]:
    is_catalog = _is_all_catalog(view.filters)
    is_only_new = _is_only_new(view.filters)
    is_visual = _is_visual(view.filters)
    visible = _user_filters(view.filters)
    buttons: list[Button] = []
    if remaining > 0:
        next_count = min(PAGE, remaining)
        buttons.append(Button(f"показать ещё {next_count}", f"b:{view.token}:more:{seq}"))
    buttons.extend(_campus_buttons(view))
    if is_visual:
        buttons.append(Button("другое фото", "l:photo"))
        buttons.append(Button("поиск по категории", "lost", "по категории"))
    elif is_only_new:
        buttons.append(Button("показать все", "latest:all"))
        buttons.append(Button("поиск", "lost", "🔎 поиск"))
    elif not is_catalog:
        cleaned, _ = normalize_sub_filters(visible)
        if has_criteria(cleaned):
            buttons.append(
                Button("🔔 подписаться на новые", f"s:quick:{view.token}", "🔔 подписаться")
            )
        buttons.append(Button("📢 выложить «ищу»", f"l:pub:{view.token}", "выложить ищу"))
        buttons.append(Button("изменить параметры", "lost"))
    else:
        buttons.append(Button("поиск", "lost", "🔎 поиск"))
    buttons.append(HOME)
    return tuple(buttons)


VISUAL_SMALL_ITEM_HINT = (
    "если вещь на фото мелкая или среди других предметов, обрежь снимок так, чтобы она "
    "занимала почти весь кадр, или отправь другой, более крупный снимок. "
    "можно также поискать по категории."
)


def empty_results(
    view: View,
    *,
    new_message: bool = False,
    seen_baseline: tuple[datetime, int] | None = None,
    notice: str = "",
) -> Screen:
    site = view.filters.get("campus", "")
    notice_block = f"\n{notice}" if notice else ""
    if _is_visual(view.filters):
        if site:
            site_label = CAMPUSES.get(site, site)
            return Screen(
                f"**🔎 похожих находок не нашлось · {site_label}**{notice_block}\n\n"
                "попробуй выбрать другой корпус, показать все корпуса, отправить другое фото "
                f"или поискать по категории.\n{VISUAL_SMALL_ITEM_HINT}",
                (
                    *_campus_buttons(view),
                    Button("другое фото", "l:photo"),
                    Button("поиск по категории", "lost", "по категории"),
                    HOME,
                ),
                f"browse:{view.token}:empty:0",
                new_message=new_message,
            )
        return Screen(
            f"**🔎 похожих находок не нашлось**{notice_block}\n\n"
            f"попробуй отправить другое фото или воспользуйся поиском по категории.\n{VISUAL_SMALL_ITEM_HINT}",
            (
                Button("другое фото", "l:photo"),
                Button("поиск по категории", "lost", "по категории"),
                HOME,
            ),
            f"browse:{view.token}:empty:0",
            new_message=new_message,
        )
    if _is_only_new(view.filters):
        if site:
            site_label = CAMPUSES.get(site, site)
            return Screen(
                f"**📋 новых находок нет · {site_label}**\n\n"
                "попробуй выбрать другой корпус, показать все корпуса или открыть общий каталог.",
                (*_campus_buttons(view), Button("показать все", "latest:all"), HOME),
                f"browse:{view.token}:empty:0",
                new_message=new_message,
            )
        return Screen(
            "**📋 новых находок сейчас нет**\n\nможешь посмотреть весь каталог или воспользоваться поиском.",
            (Button("показать все", "latest:all"), Button("🔎 поиск", "lost"), HOME),
            f"browse:{view.token}:empty:0",
            new_message=new_message,
        )
    if _is_all_catalog(view.filters):
        if site:
            site_label = CAMPUSES.get(site, site)
            return Screen(
                f"**📋 пока нет активных объявлений · {site_label}**\n\n"
                "попробуй выбрать другой корпус или посмотреть все корпуса.\n"
                f"проверь также реестр цу ({REGISTRY_URL}) или напиши в «маяк» (@mayak_support).",
                (
                    *_campus_buttons(view),
                    Button("📸 нашёл", "found"),
                    Button("🔎 ищу", "lost"),
                    HOME,
                ),
                f"browse:{view.token}:empty:0",
                new_message=new_message,
                seen_baseline=seen_baseline,
            )
        return Screen(
            "**📋 пока нет активных объявлений**\n\n"
            f"проверь также реестр цу ({REGISTRY_URL}) или напиши в «маяк» (@mayak_support).",
            (Button("📸 нашёл", "found"), Button("🔎 ищу", "lost"), HOME),
            f"browse:{view.token}:empty:0",
            new_message=new_message,
            seen_baseline=seen_baseline,
        )
    visible = _user_filters(view.filters)
    cleaned, _ = normalize_sub_filters(visible)
    can_sub = has_criteria(cleaned)
    lines = ["**🔎 пока похожих находок нет**"]
    if cond := describe_filters(visible):
        lines.append(cond)
    lines.append("")
    if site:
        lines.append("попробуй выбрать другой корпус или показать все корпуса.")
    if can_sub:
        lines.append(
            "можешь **выложить «ищу»** или **подписаться** — напишу, как только вещь появится."
        )
    else:
        lines.append("можешь **выложить «ищу»** или уточнить параметры поиска.")
    lines.append(f"проверь также реестр цу ({REGISTRY_URL}) или напиши в «маяк» (@mayak_support).")
    if "книг" in visible.get("words", ""):
        lines.append(f"забытые книги · {BOOKS_URL}")
    buttons: list[Button] = []
    if site:
        buttons.extend(_campus_buttons(view))
    buttons.append(Button("📢 выложить «ищу»", f"l:pub:{view.token}", "выложить ищу"))
    if can_sub:
        buttons.append(Button("🔔 подписаться на новые", f"s:quick:{view.token}", "🔔 подписаться"))
    if {"loss", "date"} & set(visible):
        buttons.append(Button("убрать дату", f"l:nodate:{view.token}"))
    buttons.append(Button("изменить параметры", "lost"))
    buttons.append(HOME)
    return Screen(
        "\n".join(lines),
        tuple(buttons),
        f"browse:{view.token}:empty:0",
        new_message=new_message,
    )


def _parse_visual_frames(raw: str) -> dict[int, int]:
    frames: dict[int, int] = {}
    for pair in raw.split(","):
        lid_s, sep, pos_s = pair.partition(":")
        if sep and lid_s.isdigit() and pos_s.isdigit():
            pos = int(pos_s)
            if 1 <= pos <= 10:
                frames[int(lid_s)] = pos
    return frames


def render_batch(
    catalog: Catalog,
    batch: Batch,
    *,
    today: date | None = None,
    seen_baseline: tuple[datetime, int] | None = None,
    notice: str = "",
) -> Screen:
    now_day = today or moscow_today()
    view = batch.view
    is_catalog = _is_all_catalog(view.filters)
    is_only_new = _is_only_new(view.filters)
    is_visual = _is_visual(view.filters)
    is_mixed = view.filters.get("type") == "all"
    visible = _user_filters(view.filters)
    step = f"browse:{view.token}:stream:{batch.seq}"
    footer_buttons = _footer_buttons(view, remaining=batch.remaining, seq=batch.seq)

    if batch.already_shown:
        return Screen("эта порция уже показана.", footer_buttons, step, new_message=True)

    if not batch.items:
        if batch.shown_before == 0:
            return empty_results(view, seen_baseline=seen_baseline, notice=notice)
        return Screen(
            "**больше активных объявлений в этой выдаче нет.**",
            _footer_buttons(view, remaining=0, seq=batch.seq),
            step,
            new_message=True,
        )

    start_num = batch.shown_before + 1
    end_num = batch.shown_before + len(batch.items)
    total = batch.shown_before + len(batch.items) + batch.remaining
    span = f"показаны {start_num}–{end_num}" if start_num < end_num else f"{start_num} из {total}"

    groups = _group_by_day(batch.items)
    single_day = batch.shown_before == 0 and batch.remaining == 0 and len(groups) == 1
    noun_forms = (
        ("объявление", "объявления", "объявлений")
        if is_mixed
        else ("находка", "находки", "находок")
    )
    total_noun = _plural(total, *noun_forms)

    if is_visual:
        header_parts = ["похожие находки"]
        if site := view.filters.get("campus"):
            header_parts.append(CAMPUSES.get(site, site))
        header_parts.append(f"{total} {total_noun}")
        if not (start_num == 1 and end_num == total):
            header_parts.append(span)
        header_text = f"🔎 **{' · '.join(header_parts)}**"
        if notice:
            header_text = f"{header_text}\n{notice}"
        footer_text = "не нашёл свою вещь?"
    elif is_only_new:
        header_parts = ["новые находки"]
        if site := view.filters.get("campus"):
            header_parts.append(CAMPUSES.get(site, site))
        header_parts.append(f"{total} {total_noun}")
        if not (start_num == 1 and end_num == total):
            header_parts.append(span)
        if single_day:
            header_parts.append(format_day_label(groups[0][0], today=now_day))
        header_text = f"📋 **{' · '.join(header_parts)}**"
        footer_text = "для поиска напиши слово (например «термос») или номер поста (например 12)."
    elif not is_catalog:
        only_day = groups[0][0] if single_day else None
        loss_iso = visible.get("loss", "")
        loss_day = date.fromisoformat(loss_iso) if loss_iso else None
        split_loss = bool(single_day and loss_day is not None and only_day != loss_day)
        cond_parts = _compact_filter_parts(
            visible, today=now_day, loss_prefix="потеряли " if split_loss else ""
        )
        verb = _found_verb(total, is_mixed=is_mixed)
        header_parts = [f"{verb} {total} {total_noun}"]
        if not (start_num == 1 and end_num == total):
            header_parts.append(span)
        header_parts.extend(cond_parts)
        if single_day:
            only_label = format_day_label(only_day, today=now_day)
            if split_loss:
                header_parts.append(
                    f"нашли {only_label}" if only_day is not None else "дата неизвестна"
                )
            elif only_label not in cond_parts:
                header_parts.append(only_label)
        header_text = f"🔎 **{' · '.join(header_parts)}**"
        footer_text = "не нашёл свою вещь?"
    else:
        header_parts = ["все потеряшки"]
        if site := view.filters.get("campus"):
            header_parts.append(CAMPUSES.get(site, site))
        header_parts.append(f"{total} {total_noun}")
        if not (start_num == 1 and end_num == total):
            header_parts.append(span)
        if single_day:
            header_parts.append(format_day_label(groups[0][0], today=now_day))
        header_text = f"📋 **{' · '.join(header_parts)}**"
        footer_text = "для поиска напиши слово (например «термос») или номер поста (например 12)."

    stream_messages: list[Screen] = [Screen(header_text, (), step)]
    if is_visual:
        visual_frames = _parse_visual_frames(view.filters.get("visual_frames", ""))
        for item in batch.items:
            stream_messages.append(
                card(
                    item,
                    catalog.actor,
                    include_home=False,
                    in_place=True,
                    today=now_day,
                    cover_photo=visual_frames.get(item.id, 1),
                )
            )
    else:
        for day, group_items in groups:
            if not single_day:
                day_label = format_day_label(day, today=now_day)
                day_noun = _plural(len(group_items), *noun_forms)
                if day in batch.delivered_days:
                    divider = f"**{day_label} · ещё {len(group_items)} {day_noun}**"
                else:
                    divider = f"**{day_label} · {len(group_items)} {day_noun}**"
                stream_messages.append(Screen(divider, (), step))
            for item in group_items:
                stream_messages.append(
                    card(item, catalog.actor, include_home=False, in_place=True, today=now_day)
                )
    stream_messages.append(Screen(footer_text, footer_buttons, step))
    messages = tuple(stream_messages)

    summary_lines = [header_text, "", *[summary(item) for item in batch.items], "", footer_text]
    track_seen = _tracks_catalog_seen(view.filters)
    return Screen(
        "\n".join(summary_lines),
        footer_buttons,
        step,
        messages=messages,
        stream=StreamMeta(
            view.token,
            batch.seq,
            tuple(item.id for item in batch.items),
            track_seen=track_seen,
            seen_baseline=seen_baseline if track_seen else None,
        ),
    )


async def render_list(
    catalog: Catalog,
    view: View,
    index: int = 0,
    *,
    new_message: bool = False,
    seen_baseline: tuple[datetime, int] | None = None,
    notice: str = "",
) -> Screen:
    del index
    if not view.ids:
        return empty_results(
            view, new_message=new_message, seen_baseline=seen_baseline, notice=notice
        )
    batch = await claim_batch(catalog, view.token, expected_seq=None, limit=PAGE)
    if batch is None:
        return empty_results(
            view, new_message=new_message, seen_baseline=seen_baseline, notice=notice
        )
    if not batch.items and batch.shown_before == 0:
        return empty_results(
            view, new_message=new_message, seen_baseline=seen_baseline, notice=notice
        )
    return render_batch(catalog, batch, seen_baseline=seen_baseline, notice=notice)


async def browse(catalog: Catalog, action: str, step: str, value: str) -> Screen | None:
    if action == "latest":
        has_state, new_n, total_all = await count_new_findings(catalog.conn, catalog.actor)
        if not has_state:
            baseline = await capture_seen_baseline(catalog.conn)
            return await render_list(
                catalog, await start(catalog, {"type": "all"}), seen_baseline=baseline
            )
        if new_n > 0:
            return latest_choice_screen(new_n, total_all)
        return await render_list(catalog, await start(catalog, {"type": "all"}))

    if action == "latest:new":
        new_ids = await matching_ids(catalog, {"type": "found", "only_new": "1"})
        new_filters: Filters = {"type": "found", "only_new": "1"}
        if new_ids:
            new_filters["new_ids"] = ",".join(str(number) for number in new_ids)
        return await render_list(catalog, await start(catalog, new_filters))

    if action == "latest:all":
        has_state, _, _ = await count_new_findings(catalog.conn, catalog.actor)
        baseline_all: tuple[datetime, int] | None = (
            None if has_state else await capture_seen_baseline(catalog.conn)
        )
        return await render_list(
            catalog, await start(catalog, {"type": "all"}), seen_baseline=baseline_all
        )

    if (
        not action
        and step.startswith("browse:")
        and value
        and not value.startswith(("№", "#"))
        and not re.match(r"наш[её]л[аи]?\s+", value, re.IGNORECASE)
    ):
        if query := parse_query(value):
            return await render_list(catalog, await start(catalog, query))
        return Screen(
            "напиши пару слов о вещи (например «термос» или «наушники») или выбери поиск.",
            (Button("🔎 поиск", "lost"), HOME),
            step,
        )

    if cmap := CAMPUS_ACTION.fullmatch(action):
        token, choice = cmap[1], cmap[2]
        cur = await current_view(catalog)
        if not cur:
            return Screen(EXPIRED.text, EXPIRED.buttons, new_message=True)
        if cur.token != token:
            if cur.filters.get("campus", "all") == choice:
                if cur.batch_seq == 0 and cur.delivered_ids:
                    return await render_list(
                        catalog, await start(catalog, cur.filters), new_message=True
                    )
                cur_view = View(cur.token, cur.mode, cur.ids, cur.filters)
                rem = len([n for n in cur.ids if n not in set(cur.delivered_ids)])
                return Screen(
                    "этот фильтр уже применён.",
                    _footer_buttons(cur_view, remaining=rem, seq=cur.batch_seq),
                    f"browse:{cur.token}:stream:{cur.batch_seq}",
                    new_message=True,
                )
            return Screen(EXPIRED.text, EXPIRED.buttons, new_message=True)
        updated_filters = {k: v for k, v in cur.filters.items() if k != "campus"}
        if choice != "all":
            updated_filters["campus"] = choice
        if updated_filters == cur.filters:
            cur_view = View(cur.token, cur.mode, cur.ids, cur.filters)
            rem = len([n for n in cur.ids if n not in set(cur.delivered_ids)])
            return Screen(
                "этот фильтр уже применён.",
                _footer_buttons(cur_view, remaining=rem, seq=cur.batch_seq),
                f"browse:{cur.token}:stream:{cur.batch_seq}",
                new_message=True,
            )
        return await render_list(catalog, await start(catalog, updated_filters), new_message=True)

    match = ACTION.fullmatch(action)
    if not match:
        return EXPIRED if action.startswith("b:") else None
    token, op, number = match[1], match[2], int(match[3])
    if op == "more":
        batch = await claim_batch(catalog, token, expected_seq=number, limit=PAGE)
        if not batch:
            return EXPIRED
        return render_batch(catalog, batch)
    if op == "pick":
        view = await resume(catalog, token)
        item = await catalog.open(number)
        if item and item.status != "active":
            base = card(item, catalog.actor)
            return Screen(base.text, (Button("📋 все потеряшки", "latest"), HOME))
        if not view or number not in view.ids:
            return EXPIRED
        return card(item, catalog.actor)
    return EXPIRED

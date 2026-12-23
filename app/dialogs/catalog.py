import re

from app.dialogs.form import FIELD_PROMPTS, FORM, apply_form, button, categories, form_screen
from app.dialogs.menu import HOME, HOME_SCREEN
from app.dialogs.storage import STORAGE_ACTION, advance, option, storage_buttons, storage_screen
from app.domain.categories import CAMPUSES, CATEGORIES, LABELS, PRIVATE, ROOM, infer, private_hint
from app.domain.events import Button, Screen
from app.domain.items import Item
from app.domain.photos import allowed
from app.domain.storage import (
    MAYAK,
    MOSCOW,
    hidden,
    private_data,
    public_title,
    sensitive,
    storage_text,
)
from app.services.catalog import Catalog
from app.services.uploads import split_album

STALE = Screen(
    "этот черновик недоступен или уже изменился.",
    (Button("мои объявления", "mine", "мои вещи"), HOME),
)
START = Screen(
    "пришли фото или напиши название вещи. через запятую можно добавить аудиторию, например «чёрный термос, B528».\n"
    "можно выбрать категорию. используй вымышленные вещи. не присылай фото документов и личные данные.",
    (*categories(), HOME),
    "describe",
)
NUMBER = re.compile(r"[№#]\s*([1-9][0-9]{0,17})")
ACTION = re.compile(r"([a-z]+):([1-9][0-9]{0,17}):([1-9][0-9]{0,8})")


def details(item: Item) -> str:
    data = item.features or infer(item.title, item.place)
    site = data.get("campus", "skip")
    if hidden(item):
        site_label = CAMPUSES[site] if site not in {"skip", "other"} else "площадка не указана"
        return f"найдено · {public_title(item)}\nнашли · {site_label}\n{storage_text(item)}"
    if safe := private_data(item):
        site = safe.get("campus", "skip")
        lines = [
            f"найдено · {public_title(item)}",
            "категория · " + CATEGORIES[safe["category"]].label,
        ]
        lines.append(
            "нашли · "
            + (CAMPUSES[site] if site not in {"skip", "other"} else "площадка не указана")
        )
        if item.published_at:
            lines.append(
                "опубликовано · " + item.published_at.astimezone(MOSCOW).strftime("%d.%m.%Y")
            )
        if item.storage:
            lines.append(storage_text(item))
        if safe["category"] == "docs":
            lines.append("фото и личные данные скрыты.")
            if safe.get("kind") == "банковская карта":
                lines.append("если это твоя карта, свяжись со своим банком.")
        return "\n".join(lines)
    location = ", ".join(
        part for part in (CAMPUSES[site] if site != "skip" else "", item.place) if part
    )
    lines = [f"найдено · {item.title}"]
    if "category" in data:
        lines.append("категория · " + CATEGORIES[data["category"]].label)
    if data.get("kind") and data["kind"] not in item.title and data["kind"] != "не уверен":
        lines.append("предмет · " + data["kind"])
    lines.append("нашли · " + (location or "место не указано"))
    lines.extend(
        f"{label} · {data[key]}"
        for key, label in LABELS.items()
        if key in data and not (key == "color" and data[key] in item.title)
    )
    if item.storage:
        lines.append(storage_text(item))
    return "\n".join(lines)


DRAFTS = Button("черновики", "drafts:0")


def draft_screen(item: Item | None) -> Screen:
    if item is None:
        return STALE
    key = f"{item.id}:{item.version}"
    remove = Button("удалить черновик", f"discard:{key}", "удалить")
    split = (Button("разделить", f"split:{key}"),) if item.album else ()
    if item.stage == "intent":
        return Screen(
            "вложение в личном черновике. ты нашёл эту вещь или ищешь свою?",
            (
                Button("нашёл", f"photo:{key}"),
                Button("ищу", f"search:{key}"),
                *split,
                Button("отмена", f"discard:{key}"),
                HOME,
            ),
            f"intent:{key}",
        )
    if form := form_screen(item):
        return form
    if item.stage == "storage" and item.storage_flow:
        return storage_screen(item)
    if item.stage == "preview":
        question = item.storage_info.get("question")
        private_note = ""
        extra: tuple[Button, ...] = ()
        if item.storage == "finder":
            private_note = "\n\nтолько для тебя · профиль скрыт."
            if question:
                private_note += " вопрос владельцу · " + question
            extra = (option(item, "вопрос владельцу", "question", "вопрос"),)
        elif hidden(item):
            private_note = "\n\nтолько для тебя · точное место скрыто. " + MAYAK
        publish = Button("✅ опубликовать", f"publish:{key}")
        media_note = ""
        media_buttons = []
        if item.has_uploads:
            publish = Button("опубликовать без фото", f"publish:{key}", "выложить без фото")
            if not allowed(item):
                media_note = "\nдля этой вещи доступна только текстовая публикация."
            elif item.photo_state == "approved":
                media_note = f"\nфото 1 из {item.photo_count}"
                media_buttons.append(publish)
                publish = Button("✅ опубликовать с фото", f"withphotos:{key}", "выложить с фото")
            elif item.photo_state == "pending":
                media_note = "\nфото в каталоге пока не видно. для проверки можно разрешить модератору посмотреть очищенные снимки этого черновика."
                media_buttons.append(
                    Button("разрешить проверку фото", f"review:{key}", "на проверку")
                )
            elif item.photo_state == "review":
                media_note = "\nфото ждёт проверки. после неё вернись к предпросмотру."
                media_buttons.append(Button("проверить статус", f"resume:{key}", "статус"))
            elif item.photo_state == "rejected":
                media_note = "\nснимок не прошёл проверку."
            else:
                media_note = "\nфото ещё не проверено. можно опубликовать только текст."
                media_buttons.append(Button("повторить загрузку", f"resume:{key}", "повторить"))
            if allowed(item):
                media_buttons.append(Button("заменить фото", f"replace:{key}", "заменить"))
        return Screen(
            "так объявление увидят все пользователи time и telegram\n"
            + details(item)
            + media_note
            + private_note,
            (
                publish,
                *media_buttons,
                Button("назад", f"back:{key}"),
                button(item, "добавить детали", "go", "attributes", "детали"),
                *extra,
                *split,
                remove,
                HOME,
            ),
            f"preview:{key}",
        )
    if item.stage == "describe":
        return Screen(
            details(item) + "\nнапиши новое описание или оставь прежнее.",
            (
                Button("оставить как есть", f"keep:{key}", "оставить"),
                Button("назад", "found"),
                remove,
                HOME,
            ),
            f"revise:{key}",
        )
    private = bool(private_data(item))
    previous = (
        button(item, "назад", "back", "campus")
        if private or item.features.get("generated")
        else Button("назад", f"revise:{key}")
    )
    return Screen(
        ("вложение в личном черновике.\n" if item.has_uploads else "")
        + details(item)
        + (
            "\nпередай вещь сотруднику ресепшена. не присылай фото и личные данные."
            if sensitive(item)
            else ""
        )
        + "\nгде вещь сейчас?",
        (
            *storage_buttons(item),
            button(item, "добавить детали", "go", "attributes", "детали"),
            previous,
            *split,
            remove,
            HOME,
        ),
        f"storage:{key}",
    )


async def draft_list(catalog: Catalog, offset: int) -> Screen:
    drafts = await catalog.unfinished(offset)
    options = [
        Button(
            f"{d.title} · {d.place or 'без места'}", f"resume:{d.id}:{d.version}", f"черновик {i}"
        )
        for i, d in enumerate(drafts[:5], 1)
    ]
    if offset:
        options.append(Button("назад", f"drafts:{max(0, offset - 5)}"))
    if len(drafts) > 5:
        options.append(Button("дальше", f"drafts:{offset + 5}"))
    return Screen(
        "черновики" if drafts else "здесь пока нет черновиков.",
        (*options, Button("новая находка", "new", "новая вещь"), HOME),
    )


async def draft_action(catalog: Catalog, cmd: str, number: int, version: int, step: str) -> Screen:
    item = await catalog.get_draft(number, version)
    if not item:
        return STALE
    key = f"{number}:{version}"
    if cmd == "split":
        if not item.album:
            return STALE
        count = await split_album(catalog, number, version)
        if count < 2:
            return Screen(
                "пока пришло одно фото. попробуй ещё раз через несколько секунд.",
                (Button("разделить", f"split:{key}"), Button("назад", f"resume:{key}"), HOME),
            )
        return Screen(
            f"черновиков после разделения · {count}. подпись оставил у первого фото.",
            (DRAFTS, HOME),
        )
    if cmd == "photo" and item.stage == "intent":
        return draft_screen(await catalog.move_draft(number, version, "caption"))
    if cmd == "search" and item.stage == "intent":
        return Screen(
            "фото осталось в личном черновике. поиск по фото пока недоступен.",
            (Button("все потеряшки", "latest", "каталог"), Button("назад", f"resume:{key}"), HOME),
        )
    if cmd == "discard":
        return Screen(
            f"удалить черновик «{item.title}»? восстановить его не получится.",
            (Button("да, удалить", f"erase:{key}"), Button("отмена", f"resume:{key}"), HOME),
            f"confirm:{key}",
        )
    if cmd == "erase":
        if step != f"confirm:{key}" or not await catalog.delete_draft(number, version):
            return STALE
        return Screen(
            "черновик удалён.", (Button("новая находка", "new", "новая вещь"), DRAFTS, HOME)
        )
    if cmd in ("resume", "photo", "search"):
        return draft_screen(item)
    return draft_screen(
        await catalog.move_draft(number, version, "describe" if cmd == "revise" else "storage")
    )


def card(item: Item | None, actor: int, notice: str = "") -> Screen:
    if item is None:
        return Screen(
            "объявление не найдено.", (Button("все потеряшки", "latest", "каталог"), HOME)
        )
    if item.status != "active":
        return Screen(
            f"№{item.id} · снято с публикации", (Button("все потеряшки", "latest", "каталог"), HOME)
        )
    key = f"{item.id}:{item.version}"
    buttons = [Button("обновить", f"open:{item.id}")]
    if actor == item.author_id:
        if not private_data(item):
            buttons.append(Button("исправить аудиторию", f"edit:{key}", "аудитория"))
        buttons.extend(
            [
                Button("изменить место хранения", f"move:{key}", "хранение"),
                Button("снять с публикации", f"remove:{key}", "снять"),
            ]
        )
    elif item.storage in ("desk", "here"):
        label = (
            "где забрать"
            if item.storage == "desk"
            else ("как вернуть" if hidden(item) else "где видели")
        )
        buttons.append(Button(label, f"where:{key}"))
    if item.photo_count and allowed(item):
        buttons.append(
            Button(
                f"открыть фото · {item.photo_count}", f"view:{key}:1", f"фото · {item.photo_count}"
            )
        )
    return Screen(f"{notice}№{item.id} · {details(item)}", (*buttons, HOME))


async def manage(catalog: Catalog, cmd: str, number: int, version: int, value: str) -> Screen:
    item = await catalog.open(number)
    if not item or item.status != "active":
        return card(item, catalog.actor)
    if cmd == "where":
        if version != item.version or item.storage not in ("desk", "here"):
            return card(item, catalog.actor, "карточка изменилась.\n")
        note = ""
        if item.storage == "desk":
            note = "\nрешение о выдаче принимает сотрудник."
        if hidden(item):
            note = "\n" + MAYAK
        return Screen(
            f"№{number} · {public_title(item)}\n" + storage_text(item) + note,
            (Button("назад", f"open:{number}"), HOME),
        )
    if item.author_id != catalog.actor:
        return card(item, catalog.actor, "изменять запись может только автор.\n")
    if item.version != version:
        return card(item, catalog.actor, "карточка изменилась.\n")
    back = Button("назад", f"open:{number}")
    key = f"{number}:{version}"
    updated = None
    if cmd in ("edit", "room") and private_data(item):
        return card(item, catalog.actor)
    if cmd == "edit":
        return Screen("введи аудиторию, например B526.", (back, HOME), f"room:{key}")
    if cmd == "room":
        if not ROOM.fullmatch(value):
            return Screen("проверь номер аудитории, например B526.", (back, HOME), f"room:{key}")
        updated = await catalog.change(number, version, place=value.upper())
    elif cmd == "move":
        editing = await catalog.save_storage(item, {})
        if editing:
            return storage_screen(editing)
    elif cmd == "remove":
        return Screen(
            f"снять №{number} с публикации?", (Button("да, снять", f"archive:{key}"), back, HOME)
        )
    elif cmd == "archive":
        updated = await catalog.change(number, version, archive=True)
    return card(updated or await catalog.open(number), catalog.actor)


async def storage_action(catalog: Catalog, action: str, step: str, value: str) -> Screen:
    match = STORAGE_ACTION.fullmatch(action or step + ":input")
    if not match:
        return STALE
    draft = match[1] == "choose"
    number, version = int(match[2]), int(match[3])
    if draft:
        item = await catalog.get_draft(number, version)
        if not item:
            return STALE
        current = draft_screen(item)
    else:
        item = await catalog.open(number)
        if not item or item.status != "active":
            return card(item, catalog.actor)
        if item.author_id != catalog.actor:
            return card(item, catalog.actor, "изменять запись может только автор.\n")
        if (
            item.version != version
            or not item.storage_flow
            or item.storage_flow.get("token") != match[4]
        ):
            return card(item, catalog.actor, "карточка изменилась.\n")
        current = storage_screen(item)
        if current.step != step:
            return card(item, catalog.actor)
    if not action:
        action = next((b.action for b in current.buttons if b.matches(value)), "")
    if action and action not in {b.action for b in current.buttons}:
        return STALE if draft else card(item, catalog.actor)
    op = action.rsplit(":", 1)[1] if action else "input"
    if not action and item.storage_flow.get("page") not in {
        "detail",
        "inventory",
        "here",
        "zone",
        "time",
        "question",
    }:
        return current
    updated = await advance(catalog, item, op, value)
    if not updated:
        return Screen("проверь значение.\n" + current.text, current.buttons, current.step)
    if draft:
        return draft_screen(updated)
    if updated.storage_flow:
        return storage_screen(updated)
    return card(updated, catalog.actor)


async def route(catalog: Catalog, action: str, step: str, value: str) -> Screen:
    value = value.strip()
    if (
        not action
        and value
        and ":" in step
        and step.split(":")[0]
        in {
            "caption",
            "category",
            "kind",
            "tech",
            "campus",
            "attributes",
            "pair",
            "connector",
            "storage",
            "preview",
        }
    ):
        _, number_text, version_text = step.split(":")
        active = await catalog.get_draft(int(number_text), int(version_text))
        if not active:
            return STALE
        current_screen = draft_screen(active)
        for choice_button in current_screen.buttons:
            if choice_button.matches(value):
                action = choice_button.action
                break
        if (
            not action
            and active.features.get("category") not in PRIVATE
            and private_hint(value)
            and not re.match("наш[её]л[аи]? ", value, re.IGNORECASE)
        ):
            return draft_screen(
                await catalog.move_draft(active.id, active.version, "storage", value=value)
            )
        if not action and active.stage in {
            "kind",
            "tech",
            "attributes",
            "pair",
            "connector",
            "storage",
            "preview",
        }:
            return current_screen
    if action.startswith(("choose:", "store:")) or (
        not action and step.startswith(("choose:", "store:"))
    ):
        return await storage_action(catalog, action, step, value)
    if action == "home":
        return HOME_SCREEN
    if action.startswith("start:"):
        return draft_screen(await catalog.by_category(action.split(":", 1)[1]))
    if choice := FORM.fullmatch(action):
        current = await catalog.get_draft(int(choice[1]), int(choice[2]))
        if not current or action not in {b.action for b in draft_screen(current).buttons}:
            return STALE
        return draft_screen(await apply_form(catalog, current, choice[3], choice[4] or ""))
    if action == "new":
        return START
    if action == "found":
        drafts = await catalog.unfinished()
        if not drafts:
            return START
        draft = drafts[0]
        key = f"{draft.id}:{draft.version}"
        return Screen(
            f"есть черновик «{draft.title}». продолжить с сохранённого шага?\n"
            "если начнёшь заново, прежний черновик останется в «моих объявлениях».",
            (
                Button("продолжить", f"resume:{key}"),
                Button("начать заново", "new", "заново"),
                DRAFTS,
                Button("удалить черновик", f"discard:{key}", "удалить"),
                HOME,
            ),
        )
    if page := re.fullmatch(r"drafts:([0-9]{1,9})", action):
        return await draft_list(catalog, int(page[1]))
    if action == "lost":
        return Screen(
            "поиск по описанию пока недоступен. открой последние находки или введи номер, например №12.",
            (Button("все потеряшки", "latest", "каталог"), HOME),
        )
    if action in ("latest", "mine"):
        items = await catalog.latest(mine=action == "mine")
        extra = (DRAFTS,) if action == "mine" else ()
        if not items:
            return Screen(
                "пока нет активных находок.", (*extra, Button("нашёл вещь", "found"), HOME)
            )
        rows = tuple(
            Button(f"№{item.id} · {public_title(item)}", f"open:{item.id}", f"открыть {i}")
            for i, item in enumerate(items, 1)
        )
        return Screen(
            "мои находки" if action == "mine" else "последние находки", (*rows, *extra, HOME)
        )
    if view := re.fullmatch(r"view:([1-9][0-9]{0,17}):([1-9][0-9]{0,8}):([1-9]|10)", action):
        listing, photo_version, index = int(view[1]), int(view[2]), int(view[3])
        item = await catalog.open(listing)
        if (
            not item
            or item.status != "active"
            or item.version != photo_version
            or not allowed(item)
            or index > item.photo_count
        ):
            return card(item, catalog.actor, "карточка изменилась.\n")
        nav = []
        if index > 1:
            nav.append(
                Button("предыдущее фото", f"view:{listing}:{photo_version}:{index - 1}", "← фото")
            )
        if index < item.photo_count:
            nav.append(Button("ещё фото", f"view:{listing}:{photo_version}:{index + 1}"))
        return Screen(
            f"№{listing} · {public_title(item)} · фото {index} из {item.photo_count}",
            (*nav, Button("назад", f"open:{listing}"), HOME),
            photo_ref=(listing, photo_version, index),
        )
    if match := re.fullmatch(r"open:([1-9][0-9]{0,17})", action):
        return card(await catalog.open(int(match[1])), catalog.actor)
    if not action:
        if match := NUMBER.fullmatch(value):
            return card(await catalog.open(int(match[1])), catalog.actor)
        if step.partition(":")[0] in (set(FIELD_PROMPTS) - {"room"} | {"draftroom", "campus"}):
            _, draft_id, revision = step.split(":")
            current = await catalog.get_draft(int(draft_id), int(revision))
            if not current:
                return STALE
            changed = await apply_form(catalog, current, "input", value)
            if changed:
                return draft_screen(changed)
            original_screen = draft_screen(current)
            return Screen(
                "проверь значение.\n" + original_screen.text, original_screen.buttons, step
            )
        if step.startswith(("revise:", "caption:", "category:")):
            _, draft_id, revision = step.split(":")
            changed = await catalog.move_draft(int(draft_id), int(revision), "storage", value=value)
            if changed:
                return draft_screen(changed)
            original = await catalog.get_draft(int(draft_id), int(revision))
            if not original:
                return STALE
            old = draft_screen(original)
            return Screen("проверь описание. данные сохранены.\n" + old.text, old.buttons, old.step)
        if step.startswith("room:"):
            action = step
        elif step == "describe" or re.match("наш[её]л[аи]? ", value, re.IGNORECASE):
            item = await catalog.draft(re.sub("^наш[её]л[аи]? ", "", value, flags=re.IGNORECASE))
            if not item:
                return Screen(
                    "для проверки укажи обычную вещь без личных данных, например «зонт, F301». "
                    "для документов и ценностей выбери категорию без фото и реквизитов.",
                    (*categories(), HOME),
                    "describe",
                )
            return draft_screen(item)
    match = ACTION.fullmatch(action)
    if not match:
        return HOME_SCREEN
    cmd, number, version = match[1], int(match[2]), int(match[3])
    if cmd in ("split", "photo", "search", "resume", "revise", "discard", "erase", "back", "keep"):
        return await draft_action(catalog, cmd, number, version, step)
    if cmd in ("review", "replace"):
        candidate = await catalog.get_draft(number, version)
        if not candidate or action not in {b.action for b in draft_screen(candidate).buttons}:
            return STALE
        if cmd == "replace":
            return Screen(
                "пришли новое фото или альбом вместо прежних. не присылай документы и личные данные.",
                (Button("назад", f"resume:{number}:{version}"), HOME),
                f"replace:{number}:{version}",
            )
        return draft_screen(await catalog.request_review(number, version))
    if cmd in ("publish", "withphotos"):
        published = await catalog.publish(number, version, photos=cmd == "withphotos")
        return card(published, catalog.actor, "готово! ") if published else STALE
    return await manage(catalog, cmd, number, version, value)

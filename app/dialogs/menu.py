"""главный экран и разбор текстовых/числовых команд для time и telegram."""

import re

from app.domain.events import Button, Screen

HOME = Button("в меню", "home")
HOME_SCREEN = Screen(
    "**потеряшки цу**\n\n"
    "нашёл вещь — выложи за минуту.\n"
    "потерял — найди среди свежих или выложи поиск.\n"
    "каталог общий для time и telegram.\n"
    "знаешь номер поста — просто напиши его сюда.",
    (
        Button("📸 нашёл", "found"),
        Button("🔎 ищу", "lost"),
        Button("👤 мои вещи", "mine"),
        Button("📋 все потеряшки", "latest"),
    ),
)

HOME_ACTIONS = [b.action for b in HOME_SCREEN.buttons]
TEXT_INPUT_STEPS = (
    "chat:",
    "dmcontact:",
    "fdesc:",
    "ldesc:",
    "fwhere:",
    "mvhere:",
    "mvdesk:",
    "fdate:",
    "ldate:",
)
EXPLICIT_POST_REF = re.compile(r"(?:(?:пост|номер|объявление)\s+[№#]?|[№#])\s*([1-9][0-9]{0,17})")
BARE_POST_REF = re.compile(r"([1-9][0-9]{0,17})")

DIRECT_MAP = {
    "убрать дату": "l:nodate:",
    "выложить ищу": "l:pub:",
    "выложить": "l:pubnow:",
    "подписаться": "s:quick:",
    "подписки": "s:list:",
    "удалить подписку": "s:del:",
    "отклики": "c:claims:",
    "чаты": "c:chats:",
    "диалоги": "c:chats:",
    "это моя вещь": "c:start:",
    "я нашел это": "c:found:",
    "не то": "c:no:",
    "отозвать": "c:wd:",
    "отменить": "c:cancel:",
    "передал": "c:ret:",
    "я забрал": "c:ret:",
    "подтвердить": "c:retok:",
    "подтверждаю": "c:retok:",
    "еще не передали": "c:retno:",
    "еще не забрали": "c:retno:",
    "не передали": "c:retno:",
    "не забрали": "c:retno:",
    "перейти в лс": "c:dm:",
    "согласен, в лс": "c:dm:",
    "остаться в боте": "c:dmno:",
    "ответить": "c:chat:",
    "в чат бота": "c:chat:",
    "назад в чат": "c:chat:",
    "выйти": "c:leave:",
    "где забрать": "where:",
    "где видели": "where:",
    "изменить место": "move:",
    "где вещь": "move:",
    "снять": "remove:",
    "снять с публикации": "remove:",
    "да, снять": "archive:",
    "дальше": "f:skipdesc:",
    "изменить параметры": "lost",
    "по фото": "l:photo",
    "другое фото": "l:photo",
    "поиск по категории": "lost",
    "по категории": "lost",
}


def command(
    value: str, actions: list[str], step: str = "home", *, interactive: bool = False
) -> str:
    low = value.strip().casefold().replace("ё", "е")
    if not low:
        return ""
    if low in ("меню", "в меню", "/start", "/menu"):
        return "home"
    if match := re.fullmatch(r"/start\s+item_([1-9][0-9]{0,17})", low):
        return f"open:{match[1]}"
    if not step.startswith(TEXT_INPUT_STEPS) and (match := EXPLICIT_POST_REF.fullmatch(low)):
        return f"open:{match[1]}"

    if low == "назад":
        for prefix in (
            "f:flow:",
            "f:back:",
            "b:",
            "move:",
            "open:",
            "lost",
            "mine",
            "c:claims:",
            "s:list:",
            "g:home",
        ):
            for a in actions:
                if prefix == "b:" and (":back:" in a or ":newer:" in a):
                    return a
                if prefix == "f:flow:" and a.endswith(":root"):
                    return a
                if prefix != "b:" and prefix != "f:flow:" and (a == prefix or a.startswith(prefix)):
                    return a

    if low == "открыть чат":
        for prefix in ("c:ok:", "c:cby:", "c:chat:"):
            if target := next((a for a in actions if a.startswith(prefix)), ""):
                return target

    if low == "забрал находку":
        for prefix in ("c:took:", "c:ret:"):
            if target := next((a for a in actions if a.startswith(prefix)), ""):
                return target

    if low == "к списку" and (
        target := next((a for a in actions if a.startswith("b:") and ":back:" in a), "")
    ):
        return target

    if low in ("следующая", "дальше", "еще", "показать еще") or low.startswith("показать еще"):
        for target in actions:
            if target.startswith("f:skipdesc:") or (
                target.startswith("b:") and (":older:" in target or ":more:" in target)
            ):
                return target

    campus_text = {
        "дукат": ":campus:dukat",
        "только дукат": ":campus:dukat",
        "цт": ":campus:ct",
        "только цт": ":campus:ct",
        "все корпуса": ":campus:all",
    }
    if (suffix := campus_text.get(low)) and (
        target := next((a for a in actions if a.startswith("b:") and a.endswith(suffix)), "")
    ):
        return target
    if (
        low in ("новые", "показать новые") or low.startswith("показать новые")
    ) and "latest:new" in actions:
        return "latest:new"
    if (low == "показать все" or low.startswith("показать все")) and "latest:all" in actions:
        return "latest:all"

    if (mapped := DIRECT_MAP.get(low)) and (
        target := next((a for a in actions if a == mapped or a.startswith(mapped)), "")
    ):
        return target

    # глобальные разделы работают с любого экрана кроме свободного ввода описания и чата
    if not step.startswith(
        ("chat:", "dmcontact:", "fdesc:", "ldesc:", "fwhere:", "mvhere:", "mvdesk:")
    ):
        aliases = {
            "нашел": "found",
            "нашел вещь": "found",
            "ищу": "lost",
            "ищу вещь": "lost",
            "ищу свою вещь": "lost",
            "каталог": "latest",
            "все потеряшки": "latest",
            "мои вещи": "mine",
            "мои объявления": "mine",
        }
        if low in aliases:
            return aliases[low]
    if step == "home" or not actions or actions == HOME_ACTIONS:
        for btn in HOME_SCREEN.buttons:
            if btn.matches(low):
                return btn.action

    # без кнопок (нумерованное меню time): 1..N выбирает пункт текущего экрана везде кроме чата и контакта
    if (
        not interactive
        and low.isdecimal()
        and len(low) <= 2
        and not step.startswith(("chat:", "dmcontact:"))
    ):
        index = int(low) - 1
        choices = actions or HOME_ACTIONS
        if 0 <= index < len(choices):
            return choices[index]

    # число без знака № вне текстовых шагов и чата сразу открывает пост
    if not step.startswith(TEXT_INPUT_STEPS) and (match := BARE_POST_REF.fullmatch(low)):
        return f"open:{match[1]}"
    return ""

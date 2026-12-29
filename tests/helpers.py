"""общие помощники для тестов минималистичных сценариев."""

import re
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform
from app.domain.events import Event, Screen
from app.services.dispatch import dispatch

DIRECTIONS: list[tuple[Platform, Platform]] = [("time", "telegram"), ("telegram", "time")]
_ALPHA = "абвгдежзиклмнопр"


def unique_word(prefix: str = "вещь") -> str:
    """уникальное кириллическое слово для изоляции повторных прогонов в общей тестовой бд."""
    raw = uuid4().hex[:12]
    return prefix + "".join(_ALPHA[int(ch, 16)] for ch in raw)


def key(screen: Screen, text_or_caption: str) -> str:
    target = text_or_caption.casefold().replace("ё", "е")
    for button in screen.buttons:
        if (
            button.label.casefold().replace("ё", "е") == target
            or button.caption.casefold().replace("ё", "е") == target
        ):
            return button.action
    raise AssertionError(
        f"кнопка {text_or_caption!r} не найдена среди {[(b.label, b.caption, b.action) for b in screen.buttons]}"
    )


def listing_id(screen: Screen) -> int:
    match = re.search(r"№(\d+)", screen.text)
    assert match, f"номер объявления не найден в: {screen.text!r}"
    return int(match[1])


class Session:
    def __init__(
        self, db: AsyncEngine, platform: Platform, actor: str, chat: str = "", handle: str = ""
    ) -> None:
        self.db = db
        self.platform = platform
        self.actor = actor
        self.chat = chat or ("chat-" + actor)
        self.handle = handle

    async def send(
        self, value: str = "", *, action: str = "", files: tuple[str, ...] = ()
    ) -> Screen:
        event = Event(
            self.platform,
            self.actor,
            self.chat,
            uuid4().hex,
            value,
            action,
            files,
            handle=self.handle,
        )
        screen = await dispatch(self.db, event)
        assert screen
        for button in screen.buttons:
            assert len(button.action.encode("ascii")) <= 64
        return screen


async def publish_found(
    session: Session,
    *,
    category: str = "💧 термосы",
    date_choice: str = "сегодня",
    description: str = "чёрный термос, B528",
    storage: str = "у меня",
    storage_detail: str = "",
    with_photo: bool | None = None,
) -> Screen:
    """проходит ровно 4 шага публикации находки (с фото, кроме документов)."""
    need_photo = (category != "🪪 документы") if with_photo is None else with_photo
    s1 = await session.send("нашёл")
    s2 = await session.send(action=key(s1, category))
    await session.send(action=key(s2, date_choice))
    s4 = await session.send(description, files=("mock-photo",) if need_photo else ())
    res = await session.send(action=key(s4, storage))
    if storage in ("на месте", "сотруднику"):
        if storage_detail and any(
            b.caption.casefold() == storage_detail.casefold() for b in res.buttons
        ):
            return await session.send(action=key(res, storage_detail))
        return await session.send(storage_detail or "ресепшен")
    return res

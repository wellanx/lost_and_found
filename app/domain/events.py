from dataclasses import dataclass, field
from datetime import datetime

from app.core.settings import Platform


@dataclass(frozen=True, slots=True, repr=False)
class Event:
    platform: Platform
    actor: str
    chat: str
    key: str
    text: str = ""
    action: str = ""
    files: tuple[str, ...] = ()
    album: str | None = None
    unsupported: bool = False
    handle: str = ""
    interactive: bool = False
    message_id: str = ""
    has_photo: bool = False
    captions: tuple[str, ...] = ()
    unsupported_count: int = 0
    extra_keys: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Button:
    label: str
    action: str
    short: str = ""

    @property
    def caption(self) -> str:
        """на кнопке короткое действие, в нумерованном сообщении полное описание."""
        return self.short or self.label

    def matches(self, value: str) -> bool:
        value = value.casefold().replace("ё", "е")
        if not value:
            return False
        for text in (self.label, self.caption):
            text = text.casefold().replace("ё", "е")
            if value == text or (not text[:1].isalnum() and value == text.partition(" ")[2]):
                return True
        return False


@dataclass(frozen=True, slots=True)
class StreamMeta:
    token: str
    seq: int
    card_ids: tuple[int, ...]
    track_seen: bool = False
    seen_baseline: tuple[datetime, int] | None = None


@dataclass(frozen=True, slots=True)
class Screen:
    text: str
    buttons: tuple[Button, ...] = ()
    step: str = "home"
    photo_ref: tuple[int, int, int] | None = None
    image: bytes | None = field(default=None, repr=False)
    messages: tuple["Screen", ...] = ()
    stream: StreamMeta | None = None
    in_place: bool = False
    keep_photo: bool = False
    strip_photo: bool = False
    target_message_id: str = ""
    target_has_photo: bool | None = None
    listing_id: int | None = None
    new_message: bool = False
    seen_baseline: tuple[datetime, int] | None = None

    def numbered(self) -> str:
        if not self.buttons:
            return self.text
        items = "\n".join(f"{i}. {b.label}" for i, b in enumerate(self.buttons, 1))
        return f"{self.text}\n\n{items}"

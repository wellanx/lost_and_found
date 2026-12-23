from dataclasses import dataclass, field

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
class Screen:
    text: str
    buttons: tuple[Button, ...] = ()
    step: str = "home"
    photo_ref: tuple[int, int, int] | None = None
    image: bytes | None = field(default=None, repr=False)

    def numbered(self) -> str:
        return "\n".join([self.text, *(f"{i}. {b.label}" for i, b in enumerate(self.buttons, 1))])

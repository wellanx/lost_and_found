from dataclasses import dataclass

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


@dataclass(frozen=True, slots=True)
class Screen:
    text: str
    buttons: tuple[Button, ...] = ()
    step: str = "home"

    def numbered(self) -> str:
        return "\n".join([self.text, *(f"{i}. {b.label}" for i, b in enumerate(self.buttons, 1))])

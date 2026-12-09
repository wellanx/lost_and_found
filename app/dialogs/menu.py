from app.domain.events import Button, Screen

HOME = Button("в меню", "home")
HOME_SCREEN = Screen(
    "потеряшки цу\nздесь можно найти свою вещь или помочь вернуть чужую.\n"
    "каталог общий для time и telegram.\nтестовая версия · только вымышленные вещи",
    (
        Button("📸 нашёл вещь", "found"),
        Button("🔎 ищу свою вещь", "lost"),
        Button("📋 все потеряшки", "latest"),
        Button("👤 мои объявления", "mine"),
    ),
)


def command(value: str, actions: list[str]) -> str:
    value = value.strip().casefold().replace("ё", "е")
    if value in ("меню", "в меню", "/start", "/menu"):
        return "home"
    for button in HOME_SCREEN.buttons:
        if value == button.label.split(" ", 1)[1].replace("ё", "е"):
            return button.action
    if value.isdecimal() and len(value) <= 2:
        index = int(value) - 1
        choices = actions or [b.action for b in HOME_SCREEN.buttons]
        if 0 <= index < len(choices):
            return choices[index]
    return ""

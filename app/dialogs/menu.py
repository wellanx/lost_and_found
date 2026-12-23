from app.domain.events import Button, Screen

HOME = Button("в меню", "home")
HOME_SCREEN = Screen(
    "потеряшки цу\nздесь можно найти свою вещь или помочь вернуть чужую.\n"
    "каталог общий для time и telegram.\nтестовая версия · только вымышленные вещи",
    (
        Button("📸 нашёл вещь", "found", "📸 нашёл"),
        Button("🔎 ищу свою вещь", "lost", "🔎 ищу"),
        Button("📋 все потеряшки", "latest", "📋 каталог"),
        Button("👤 мои объявления", "mine", "👤 мои вещи"),
    ),
)


def command(value: str, actions: list[str]) -> str:
    value = value.strip().casefold().replace("ё", "е")
    if value in ("меню", "в меню", "/start", "/menu"):
        return "home"
    labels = {
        "продолжить": ("resume",),
        "начать заново": ("new",),
        "удалить черновик": ("discard",),
        "назад": ("back", "revise", "found", "open"),
        "отмена": ("resume",),
        "черновики": ("drafts",),
    }
    if value == "назад":
        if len(actions) == 2 and actions[1] == "home" and actions[0].startswith("resume:"):
            return actions[0]
        for action in actions:
            if (action.startswith("form:") and ":back:" in action) or action.endswith(":back"):
                return action
    if value in labels:
        return next((a for a in actions if a.split(":")[0] in labels[value]), "home")
    for button in HOME_SCREEN.buttons:
        if value == button.label.split(" ", 1)[1].replace("ё", "е") or (
            (not actions or actions == [b.action for b in HOME_SCREEN.buttons])
            and button.matches(value)
        ):
            return button.action
    if value.isdecimal() and len(value) <= 2:
        index = int(value) - 1
        choices = actions or [b.action for b in HOME_SCREEN.buttons]
        if 0 <= index < len(choices):
            return choices[index]
    return ""

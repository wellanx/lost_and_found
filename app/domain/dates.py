"""дата находки и форматирование дат событий по московскому времени."""

import re
from datetime import date, datetime, timedelta

from app.domain.storage import MOSCOW

MONTHS_GEN = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def moscow_today(now: datetime | None = None) -> date:
    return (now or datetime.now(MOSCOW)).astimezone(MOSCOW).date()


def format_calendar_date(day: date, *, today: date | None = None) -> str:
    now_day = today or moscow_today()
    base = f"{day.day} {MONTHS_GEN[day.month - 1]}"
    return base if day.year == now_day.year else f"{base} {day.year}"


def format_day_label(day: date | None, *, today: date | None = None) -> str:
    if day is None:
        return "дата неизвестна"
    now_day = today or moscow_today()
    if day == now_day:
        return "сегодня"
    if day == now_day - timedelta(days=1):
        return "вчера"
    return format_calendar_date(day, today=now_day)


def format_event_date(day: date | None, *, kind: str = "found", today: date | None = None) -> str:
    if day is None:
        return "дата потери неизвестна" if kind == "lost" else "дата находки неизвестна"
    now_day = today or moscow_today()
    cal = format_calendar_date(day, today=now_day)
    if day == now_day:
        return f"{cal}, сегодня"
    if day == now_day - timedelta(days=1):
        return f"{cal}, вчера"
    return cal


def found_date(value: str, today: date | None = None) -> date | None:
    today = today or moscow_today()
    value = value.strip().casefold()
    if value == "сегодня":
        return today
    if value == "вчера":
        return today - timedelta(days=1)
    if not (match := re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?", value)):
        return None
    day, month = int(match[1]), int(match[2])
    year = int(match[3]) if match[3] else today.year - ((month, day) > (today.month, today.day))
    try:
        result = date(year, month, day)
    except ValueError:
        return None
    return result if result <= today else None

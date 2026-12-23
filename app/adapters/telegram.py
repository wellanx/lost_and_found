from contextlib import suppress

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)

from app.domain.events import Event, Screen
from app.domain.photos import MAX_FILE, LimitedBuffer


def parse(update: Update, bot_id: int) -> Event | None:
    callback = update.callback_query
    message = callback.message if callback else update.message
    if not isinstance(message, Message) or message.chat.type != "private":
        return None
    sender = callback.from_user if callback else message.from_user
    if not sender or sender.is_bot or sender.id in (bot_id, 0) or sender.id != message.chat.id:
        return None
    if callback and (not message.from_user or message.from_user.id != bot_id):
        return None
    files: tuple[str, ...] = ()
    unsupported = False
    if not callback and message.photo:
        files = (message.photo[-1].file_id,)
    elif not callback and message.document:
        if (message.document.mime_type or "").lower() in {"image/jpeg", "image/png", "image/webp"}:
            files = (message.document.file_id,)
        else:
            unsupported = True
    elif not callback and message.text is None:
        unsupported = True
    return Event(
        "telegram",
        str(sender.id),
        str(message.chat.id),
        str(update.update_id),
        "" if callback else (message.text or message.caption or ""),
        (callback.data or "") if callback else "",
        files,
        message.media_group_id if files else None,
        unsupported,
    )


async def download(bot: Bot, file_id: str) -> bytes:
    try:
        file = await bot.get_file(file_id)
        if not file.file_path or (file.file_size is not None and file.file_size > MAX_FILE):
            raise ValueError("фото недоступно или слишком велико")
        buf = LimitedBuffer()
        await bot.download_file(file.file_path, destination=buf, timeout=15)
        return buf.getvalue()
    except TelegramAPIError:
        raise OSError("не удалось получить вложение") from None


PAIR_LIMIT = 12


def keyboard(screen: Screen) -> InlineKeyboardMarkup:
    # оставляем длинному действию всю строку, сохраняя порядок номеров в сообщении
    rows: list[list[InlineKeyboardButton]] = []
    for button in screen.buttons:
        key = InlineKeyboardButton(text=button.caption, callback_data=button.action)
        if rows and len(rows[-1]) == 1 and max(len(rows[-1][0].text), len(key.text)) <= PAIR_LIMIT:
            rows[-1].append(key)
        else:
            rows.append([key])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def reply(bot: Bot, event: Event, update: Update, screen: Screen) -> None:
    markup = keyboard(screen)
    chat_id = int(event.chat)
    if screen.image:
        try:
            await bot.send_photo(
                chat_id,
                BufferedInputFile(screen.image, filename="item.jpg"),
                caption=screen.numbered(),
                reply_markup=markup,
            )
            return
        except TelegramBadRequest:
            await bot.send_message(
                chat_id, "не удалось отправить фото.\n" + screen.numbered(), reply_markup=markup
            )
            return
    if update.callback_query and isinstance(update.callback_query.message, Message):
        try:
            await bot.edit_message_text(
                screen.numbered(),
                chat_id=chat_id,
                message_id=update.callback_query.message.message_id,
                reply_markup=markup,
            )
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in exc.message:
                return
    await bot.send_message(chat_id, screen.numbered(), reply_markup=markup)


async def acknowledge(bot: Bot, update: Update) -> None:
    if update.callback_query:
        with suppress(TelegramBadRequest):
            await bot.answer_callback_query(update.callback_query.id)

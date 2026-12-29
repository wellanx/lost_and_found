import html
import io
import re
import time as time_mod
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    Update,
)
from PIL import Image

from app.domain.events import Event, Screen
from app.domain.photos import MAX_FILE, LimitedBuffer, is_supported_image

type StreamFailureHandler = Callable[[str, list[int], int], Awaitable[None]]
type DeliveryConfirmHandler = Callable[[list[int], tuple[datetime, int] | None], Awaitable[None]]

BOLD = re.compile(r"\*\*([^\n*]+?)\*\*")
IN_PLACE_FAIL_NOTICE = "не удалось обновить карточку. открой вещь по номеру."


@lru_cache(maxsize=1)
def _hidden_placeholder() -> bytes:
    """нейтральная заглушка вместо запрещённого фото, когда его нельзя оставлять на экране."""
    buf = io.BytesIO()
    Image.new("RGB", (320, 120), (229, 231, 235)).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def render_html(value: str) -> str:
    """безопасно переводит **жирный** в telegram html с полным экранированием ввода."""
    escaped = html.escape(value, quote=False)
    return BOLD.sub(r"<b>\1</b>", escaped)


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
        if is_supported_image(message.document.mime_type or "", message.document.file_name or ""):
            files = (message.document.file_id,)
        else:
            unsupported = True
    elif not callback and message.text is None:
        unsupported = True
    caption = "" if callback else (message.caption or "").strip()
    return Event(
        "telegram",
        str(sender.id),
        str(message.chat.id),
        str(update.update_id),
        "" if callback else (message.text or message.caption or ""),
        (callback.data or "") if callback else "",
        files,
        message.media_group_id if (files or unsupported) else None,
        unsupported,
        (sender.username or "").strip().lstrip("@")[:80],
        interactive=True,
        message_id=str(message.message_id) if callback else "",
        has_photo=bool(message.photo) if callback else False,
        captions=(caption,) if (caption and (files or unsupported)) else (),
        unsupported_count=1 if unsupported else 0,
    )


CANCEL_ACTIONS = frozenset({"home", "lost", "l:photo"})
CANCEL_WORDS = frozenset({"меню", "в меню", "/start", "/menu", "назад", "отмена"})


@dataclass
class _PendingMediaGroup:
    group_key: tuple[str, str, str, str]
    first_seen: float
    last_seen: float
    items: list[tuple[Event, Update]]
    seen_keys: set[str]


class MediaGroupCollector:
    """собирает сообщения одной медиагруппы telegram в единый Event в пределах ограниченного окна."""

    def __init__(
        self,
        *,
        debounce: float = 0.6,
        max_wait: float = 2.0,
        max_frames: int = 10,
        clock: Callable[[], float] = time_mod.monotonic,
    ) -> None:
        self.debounce = debounce
        self.max_wait = max_wait
        self.max_frames = max_frames
        self._clock = clock
        self._groups: dict[tuple[str, str, str, str], _PendingMediaGroup] = {}
        self._cancelled: dict[tuple[str, str, str, str], float] = {}

    @property
    def has_pending(self) -> bool:
        return bool(self._groups)

    @staticmethod
    def is_groupable(event: Event) -> bool:
        return bool(event.album and (event.files or event.unsupported) and not event.action)

    @staticmethod
    def _is_cancel(event: Event) -> bool:
        if event.action in CANCEL_ACTIONS:
            return True
        if not event.files and not event.unsupported:
            low = event.text.strip().casefold().replace("ё", "е")
            if low in CANCEL_WORDS:
                return True
        return False

    @staticmethod
    def _merge(group: _PendingMediaGroup) -> tuple[Event, Update]:
        first_ev, first_upd = group.items[0]
        if len(group.items) == 1:
            return first_ev, first_upd
        all_files: list[str] = []
        all_captions: list[str] = []
        extra_keys: list[str] = []
        unsupported_count = 0
        for idx, (ev, _upd) in enumerate(group.items):
            if idx > 0:
                extra_keys.append(ev.key)
            all_files.extend(ev.files)
            unsupported_count += ev.unsupported_count or (
                1 if (ev.unsupported and not ev.files) else 0
            )
            ev_caps = ev.captions or ((ev.text.strip(),) if ev.text.strip() else ())
            for cap in ev_caps:
                if cap and cap not in all_captions:
                    all_captions.append(cap)
        merged_text = "\n".join(all_captions)
        all_unsupported = bool(unsupported_count > 0 and not all_files)
        merged = replace(
            first_ev,
            text=merged_text,
            files=tuple(all_files),
            unsupported=all_unsupported,
            captions=tuple(all_captions),
            unsupported_count=unsupported_count,
            extra_keys=tuple(extra_keys),
        )
        return merged, first_upd

    def _prune_cancelled(self, now: float) -> None:
        expired = [k for k, ts in self._cancelled.items() if now - ts > 60.0]
        for k in expired:
            del self._cancelled[k]

    def _pop_chat_groups(
        self, platform: str, actor: str, chat: str, *, exclude_album: str | None = None
    ) -> list[_PendingMediaGroup]:
        keys = [
            k
            for k in self._groups
            if k[0] == platform
            and k[1] == actor
            and k[2] == chat
            and (exclude_album is None or k[3] != exclude_album)
        ]
        groups = [self._groups.pop(k) for k in keys]
        groups.sort(key=lambda g: g.first_seen)
        return groups

    def push(self, event: Event, update: Update) -> list[tuple[Event, Update]]:
        now = self._clock()
        self._prune_cancelled(now)
        ready: list[tuple[Event, Update]] = []

        if self.is_groupable(event):
            assert event.album is not None
            gkey = (event.platform, event.actor, event.chat, event.album)
            if gkey in self._cancelled:
                return ready
            if gkey in self._groups:
                grp = self._groups[gkey]
                if event.key in grp.seen_keys:
                    return ready
                grp.items.append((event, update))
                grp.seen_keys.add(event.key)
                grp.last_seen = now
                if len(grp.items) >= self.max_frames or now - grp.first_seen >= self.max_wait:
                    ready.append(self._merge(self._groups.pop(gkey)))
                return ready
            for other in self._pop_chat_groups(
                event.platform, event.actor, event.chat, exclude_album=event.album
            ):
                ready.append(self._merge(other))
            self._groups[gkey] = _PendingMediaGroup(
                group_key=gkey,
                first_seen=now,
                last_seen=now,
                items=[(event, update)],
                seen_keys={event.key},
            )
            return ready

        open_for_chat = self._pop_chat_groups(event.platform, event.actor, event.chat)
        if open_for_chat:
            if self._is_cancel(event):
                for grp in open_for_chat:
                    self._cancelled[grp.group_key] = now
            else:
                for grp in open_for_chat:
                    ready.append(self._merge(grp))
        ready.append((event, update))
        return ready

    def flush_due(self) -> list[tuple[Event, Update]]:
        now = self._clock()
        self._prune_cancelled(now)
        due_keys = [
            k
            for k, grp in self._groups.items()
            if (now - grp.last_seen >= self.debounce) or (now - grp.first_seen >= self.max_wait)
        ]
        groups = [self._groups.pop(k) for k in due_keys]
        groups.sort(key=lambda g: g.first_seen)
        return [self._merge(g) for g in groups]

    def flush_all(self) -> list[tuple[Event, Update]]:
        groups = list(self._groups.values())
        self._groups.clear()
        groups.sort(key=lambda g: g.first_seen)
        return [self._merge(g) for g in groups]

    def next_deadline(self) -> float | None:
        if not self._groups:
            return None
        now = self._clock()
        deadlines = [
            min(grp.last_seen + self.debounce, grp.first_seen + self.max_wait) - now
            for grp in self._groups.values()
        ]
        return max(0.0, min(deadlines))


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
    # оставляем длинному действию всю строку, сохраняя порядок кнопок
    rows: list[list[InlineKeyboardButton]] = []
    for button in screen.buttons:
        key = InlineKeyboardButton(text=button.caption, callback_data=button.action)
        if rows and len(rows[-1]) == 1 and max(len(rows[-1][0].text), len(key.text)) <= PAIR_LIMIT:
            rows[-1].append(key)
        else:
            rows.append([key])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_stream_item(bot: Bot, chat_id: int, sub: Screen) -> None:
    markup = keyboard(sub) if sub.buttons else None
    body = render_html(sub.text)
    if sub.image and len(body) <= 1024:
        try:
            await bot.send_photo(
                chat_id,
                BufferedInputFile(sub.image, filename="item.jpg"),
                caption=body,
                parse_mode="HTML",
                reply_markup=markup,
                disable_notification=True,
            )
            return
        except TelegramBadRequest:
            await bot.send_message(
                chat_id,
                "не удалось отправить фото.\n" + body,
                parse_mode="HTML",
                reply_markup=markup,
                disable_notification=True,
            )
            return
    await bot.send_message(
        chat_id,
        body,
        parse_mode="HTML",
        reply_markup=markup,
        disable_notification=True,
    )


async def reply(
    bot: Bot,
    event: Event,
    update: Update,
    screen: Screen,
    *,
    on_stream_failure: StreamFailureHandler | None = None,
    on_stream_delivered: DeliveryConfirmHandler | None = None,
) -> str | None:
    chat_id = int(event.chat)
    if screen.messages:
        card_ids = screen.stream.card_ids if screen.stream else ()
        sent_cards: list[int] = []
        sent_set: set[int] = set()
        for sub in screen.messages:
            card_id = sub.listing_id
            try:
                await _send_stream_item(bot, chat_id, sub)
            except (TelegramAPIError, TimeoutError, OSError):
                if on_stream_failure and screen.stream:
                    undelivered = [cid for cid in card_ids if cid not in sent_set]
                    await on_stream_failure(screen.stream.token, undelivered, screen.stream.seq)
                if (
                    on_stream_delivered
                    and screen.stream
                    and screen.stream.track_seen
                    and sent_cards
                ):
                    await on_stream_delivered(sent_cards, None)
                raise
            if card_id is not None:
                sent_cards.append(card_id)
                sent_set.add(card_id)
        if on_stream_delivered and screen.stream and screen.stream.track_seen:
            await on_stream_delivered(sent_cards, screen.stream.seen_baseline)
        return None

    target_id: int | None = None
    target_is_photo = False
    if not screen.new_message:
        if update.callback_query and isinstance(update.callback_query.message, Message):
            target_id = update.callback_query.message.message_id
            target_is_photo = bool(update.callback_query.message.photo)
        elif screen.target_message_id.isdecimal():
            target_id = int(screen.target_message_id)
            target_is_photo = bool(screen.target_has_photo)

    markup = keyboard(screen)
    body = render_html(screen.text)

    if screen.image:
        if target_id is not None and target_is_photo:
            try:
                await bot.edit_message_media(
                    media=InputMediaPhoto(
                        media=BufferedInputFile(screen.image, filename="item.jpg"),
                        caption=body,
                        parse_mode="HTML",
                    ),
                    chat_id=chat_id,
                    message_id=target_id,
                    reply_markup=markup,
                )
                return None
            except TelegramBadRequest as exc:
                if "message is not modified" in exc.message:
                    return None
                if screen.in_place:
                    return IN_PLACE_FAIL_NOTICE
        elif target_id is not None and screen.in_place:
            try:
                await bot.edit_message_text(
                    body,
                    chat_id=chat_id,
                    message_id=target_id,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
                return None
            except TelegramBadRequest as exc:
                if "message is not modified" in exc.message:
                    return None
                return IN_PLACE_FAIL_NOTICE
        try:
            await bot.send_photo(
                chat_id,
                BufferedInputFile(screen.image, filename="item.jpg"),
                caption=body,
                parse_mode="HTML",
                reply_markup=markup,
            )
            return None
        except TelegramBadRequest:
            await bot.send_message(
                chat_id,
                "не удалось отправить фото.\n" + body,
                parse_mode="HTML",
                reply_markup=markup,
            )
            return None

    if target_id is not None and target_is_photo and screen.strip_photo:
        try:
            await bot.edit_message_media(
                media=InputMediaPhoto(
                    media=BufferedInputFile(_hidden_placeholder(), filename="hidden.jpg"),
                    caption=body,
                    parse_mode="HTML",
                ),
                chat_id=chat_id,
                message_id=target_id,
                reply_markup=markup,
            )
            return None
        except TelegramBadRequest as exc:
            if "message is not modified" in exc.message:
                return None
            with suppress(TelegramAPIError):
                await bot.delete_message(chat_id, target_id)
            if screen.in_place:
                return "объявление недоступно."

    if target_id is not None and target_is_photo and (screen.in_place or screen.keep_photo):
        try:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=target_id,
                caption=body,
                parse_mode="HTML",
                reply_markup=markup,
            )
            return None
        except TelegramBadRequest as exc:
            if "message is not modified" in exc.message:
                return None
            if screen.in_place:
                return IN_PLACE_FAIL_NOTICE

    if target_id is not None and not target_is_photo:
        try:
            await bot.edit_message_text(
                body,
                chat_id=chat_id,
                message_id=target_id,
                parse_mode="HTML",
                reply_markup=markup,
            )
            if on_stream_delivered and screen.seen_baseline is not None:
                await on_stream_delivered([], screen.seen_baseline)
            return None
        except TelegramBadRequest as exc:
            if "message is not modified" in exc.message:
                if on_stream_delivered and screen.seen_baseline is not None:
                    await on_stream_delivered([], screen.seen_baseline)
                return None
            if screen.in_place:
                return IN_PLACE_FAIL_NOTICE

    if screen.in_place:
        return IN_PLACE_FAIL_NOTICE
    await bot.send_message(chat_id, body, parse_mode="HTML", reply_markup=markup)
    if on_stream_delivered and screen.seen_baseline is not None:
        await on_stream_delivered([], screen.seen_baseline)
    return None


async def post_to_channel(
    bot: Bot,
    chat_id: int | str,
    text_body: str,
    *,
    image: bytes | None = None,
    url_button: tuple[str, str] | None = None,
) -> str:
    """публикует пост в канал или чат telegram (с фото и url-кнопкой, если заданы)."""
    body = render_html(text_body)
    markup = (
        InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=url_button[0], url=url_button[1])]]
        )
        if url_button
        else None
    )
    if image and len(body) <= 1024:
        try:
            msg = await bot.send_photo(
                chat_id,
                BufferedInputFile(image, filename="item.jpg"),
                caption=body,
                parse_mode="HTML",
                reply_markup=markup,
            )
            return str(msg.message_id)
        except TelegramBadRequest:
            pass
    msg = await bot.send_message(chat_id, body, parse_mode="HTML", reply_markup=markup)
    return str(msg.message_id)


async def acknowledge(bot: Bot, update: Update, text: str | None = None) -> None:
    if update.callback_query:
        with suppress(TelegramBadRequest):
            if text:
                await bot.answer_callback_query(update.callback_query.id, text=text)
            else:
                await bot.answer_callback_query(update.callback_query.id)

"""проверки задачи 4.9: нажатие любой кнопки под карточкой меняет только этот пост на месте."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageCaption, EditMessageMedia, EditMessageText
from aiogram.types import InlineKeyboardMarkup, InputMediaPhoto, Update
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.adapters import telegram, time
from app.adapters.time_buttons import Buttons
from app.api.main import create_app
from app.core.settings import Platform
from app.domain.events import Event, Screen
from app.domain.photos import prepare
from app.domain.storage import MOSCOW
from app.services.dispatch import dispatch
from app.services.notifications import deliver_due
from app.services.photos import Photos
from tests.helpers import DIRECTIONS, Session, key, listing_id, publish_found
from tests.test_channel_posts import PhotoSession
from tests.test_photos import MemoryStore, picture
from tests.test_time_buttons import config as time_buttons_config


class _Isolated:
    def __init__(self, conn: AsyncConnection) -> None:
        self.conn = conn

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncConnection]:
        async with self.conn.begin_nested():
            yield self.conn

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[AsyncConnection]:
        yield self.conn


@dataclass
class _TgMsg:
    message_id: int
    chat_id: int
    text: str
    has_photo: bool
    image: bytes | None = None
    buttons: list[tuple[str, str]] = field(default_factory=list)


class FakeTelegramChat:
    """симулирует живой чат telegram: хранит посты по message_id и считает новые отправки."""

    def __init__(self, engine: AsyncEngine, actor_id: int, photos: Photos | None = None) -> None:
        self.engine = engine
        self.actor_id = actor_id
        self.bot_id = 88
        self.photos = photos
        self.messages: dict[int, _TgMsg] = {}
        self.order: list[int] = []
        self._next_msg = 100
        self._next_upd = 1
        self.fail_edits = False
        self.last_toast: str | None = None
        self.edited_ids: list[int] = []
        self.bot = self._make_bot()

    def _extract_buttons(self, markup: InlineKeyboardMarkup | None) -> list[tuple[str, str]]:
        if not markup:
            return []
        return [
            (btn.text, str(btn.callback_data or ""))
            for row in markup.inline_keyboard
            for btn in row
        ]

    def _make_bot(self) -> AsyncMock:
        bot = AsyncMock()

        async def send_message(
            chat_id: int,
            text_body: str,
            *,
            reply_markup: InlineKeyboardMarkup | None = None,
            **kwargs: object,
        ) -> None:
            mid = self._next_msg
            self._next_msg += 1
            self.messages[mid] = _TgMsg(
                mid,
                chat_id,
                text_body,
                has_photo=False,
                buttons=self._extract_buttons(reply_markup),
            )
            self.order.append(mid)

        async def send_photo(
            chat_id: int,
            photo: object,
            *,
            caption: str = "",
            reply_markup: InlineKeyboardMarkup | None = None,
            **kwargs: object,
        ) -> None:
            mid = self._next_msg
            self._next_msg += 1
            raw = getattr(photo, "data", b"")
            self.messages[mid] = _TgMsg(
                mid,
                chat_id,
                caption,
                has_photo=True,
                image=raw,
                buttons=self._extract_buttons(reply_markup),
            )
            self.order.append(mid)

        async def edit_message_caption(
            *,
            chat_id: int,
            message_id: int,
            caption: str,
            reply_markup: InlineKeyboardMarkup | None = None,
            **kwargs: object,
        ) -> None:
            if self.fail_edits:
                raise TelegramBadRequest(
                    method=EditMessageCaption(chat_id=chat_id, message_id=message_id),
                    message="message can't be edited",
                )
            msg = self.messages[message_id]
            assert msg.chat_id == chat_id and msg.has_photo
            msg.text = caption
            msg.buttons = self._extract_buttons(reply_markup)
            self.edited_ids.append(message_id)

        async def edit_message_text(
            text_body: str,
            *,
            chat_id: int,
            message_id: int,
            reply_markup: InlineKeyboardMarkup | None = None,
            **kwargs: object,
        ) -> None:
            if self.fail_edits:
                raise TelegramBadRequest(
                    method=EditMessageText(chat_id=chat_id, message_id=message_id, text=text_body),
                    message="message can't be edited",
                )
            msg = self.messages[message_id]
            assert msg.chat_id == chat_id and not msg.has_photo
            msg.text = text_body
            msg.buttons = self._extract_buttons(reply_markup)
            self.edited_ids.append(message_id)

        async def edit_message_media(
            *,
            media: InputMediaPhoto,
            chat_id: int,
            message_id: int,
            reply_markup: InlineKeyboardMarkup | None = None,
            **kwargs: object,
        ) -> None:
            if self.fail_edits:
                raise TelegramBadRequest(
                    method=EditMessageMedia(media=media, chat_id=chat_id, message_id=message_id),
                    message="message can't be edited",
                )
            msg = self.messages[message_id]
            assert msg.chat_id == chat_id and msg.has_photo
            msg.text = str(media.caption or "")
            msg.image = getattr(media.media, "data", b"")
            msg.buttons = self._extract_buttons(reply_markup)
            self.edited_ids.append(message_id)

        bot.send_message.side_effect = send_message
        bot.send_photo.side_effect = send_photo
        bot.edit_message_caption.side_effect = edit_message_caption
        bot.edit_message_text.side_effect = edit_message_text
        bot.edit_message_media.side_effect = edit_message_media
        return bot

    def _cb_update(self, message_id: int, data: str, *, update_id: int | None = None) -> Update:
        msg = self.messages[message_id]
        uid = update_id if update_id is not None else self._next_upd
        if update_id is None:
            self._next_upd += 1
        raw_msg: dict[str, object] = {
            "message_id": message_id,
            "date": 100,
            "chat": {"id": self.actor_id, "type": "private"},
            "from": {"id": self.bot_id, "is_bot": True, "first_name": "bot"},
        }
        if msg.has_photo:
            raw_msg["caption"] = msg.text
            raw_msg["photo"] = [{"file_id": "p", "file_unique_id": "u", "width": 32, "height": 32}]
        else:
            raw_msg["text"] = msg.text
        return Update.model_validate(
            {
                "update_id": uid,
                "callback_query": {
                    "id": f"cb-{uid}",
                    "from": {"id": self.actor_id, "is_bot": False, "first_name": "u"},
                    "chat_instance": "c",
                    "message": raw_msg,
                    "data": data,
                },
            }
        )

    def _text_update(self, body: str) -> Update:
        uid = self._next_upd
        self._next_upd += 1
        return Update.model_validate(
            {
                "update_id": uid,
                "message": {
                    "message_id": uid + 5000,
                    "date": 100,
                    "chat": {"id": self.actor_id, "type": "private"},
                    "from": {"id": self.actor_id, "is_bot": False, "first_name": "u"},
                    "text": body,
                },
            }
        )

    async def send_text(self, body: str) -> Screen | None:
        upd = self._text_update(body)
        ev = telegram.parse(upd, self.bot_id)
        assert ev is not None
        screen = await dispatch(self.engine, ev, self.photos)
        self.last_toast = None
        if screen:
            self.last_toast = await telegram.reply(self.bot, ev, upd, screen)
        return screen

    async def click(
        self, message_id: int, caption: str, *, replay_update_id: int | None = None
    ) -> Screen | None:
        msg = self.messages[message_id]
        data = next(act for cap, act in msg.buttons if cap == caption)
        return await self.click_raw(message_id, data, update_id=replay_update_id)

    async def click_raw(
        self, message_id: int, data: str, *, update_id: int | None = None
    ) -> Screen | None:
        upd = self._cb_update(message_id, data, update_id=update_id)
        ev = telegram.parse(upd, self.bot_id)
        assert ev is not None
        screen = await dispatch(self.engine, ev, self.photos)
        self.last_toast = None
        if screen:
            self.last_toast = await telegram.reply(self.bot, ev, upd, screen)
            await telegram.acknowledge(self.bot, upd, text=self.last_toast)
        else:
            await telegram.acknowledge(self.bot, upd)
        return screen


@dataclass
class _TimePost:
    post_id: str
    channel_id: str
    user_id: str
    message: str
    file_ids: list[str] = field(default_factory=list)
    props: dict[str, object] = field(default_factory=dict)
    delete_at: int = 0


class FakeTimeServer:
    """симулирует сервер time (mattermost api v4) и webhook /time/actions."""

    def __init__(self, bot_id: str = "bot-time-1") -> None:
        self.bot_id = bot_id
        self.posts: dict[str, _TimePost] = {}
        self.order: list[str] = []
        self.files: dict[str, bytes] = {}
        self._next_post = 1
        self._next_file = 1
        self.fail_patch = False
        self.patched_ids: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/users/me"):
            return httpx.Response(200, json={"id": self.bot_id, "is_bot": True, "username": "bot"})
        if request.method == "POST" and path.endswith("/files"):
            fid = f"file_{self._next_file}"
            self._next_file += 1
            # извлекаем байты jpeg из multipart-тела
            raw = request.content
            start = raw.find(b"\xff\xd8")
            end = raw.rfind(b"\xff\xd9")
            self.files[fid] = raw[start : end + 2] if start != -1 and end != -1 else raw
            return httpx.Response(201, json={"file_infos": [{"id": fid}]})
        if request.method == "POST" and path.endswith("/posts"):
            body = json.loads(request.content)
            pid = f"post_{self._next_post}"
            self._next_post += 1
            post = _TimePost(
                post_id=pid,
                channel_id=str(body["channel_id"]),
                user_id=self.bot_id,
                message=str(body.get("message") or ""),
                file_ids=list(body.get("file_ids") or []),
                props=dict(body.get("props") or {}),
            )
            self.posts[pid] = post
            self.order.append(pid)
            return httpx.Response(201, json={"id": pid})
        if request.method == "GET" and "/posts/" in path:
            pid = path.rsplit("/posts/", 1)[1]
            found_post = self.posts.get(pid)
            if not found_post:
                return httpx.Response(404)
            return httpx.Response(
                200,
                json={
                    "id": found_post.post_id,
                    "channel_id": found_post.channel_id,
                    "user_id": found_post.user_id,
                    "message": found_post.message,
                    "file_ids": found_post.file_ids,
                    "props": found_post.props,
                    "delete_at": found_post.delete_at,
                },
            )
        if request.method == "PUT" and path.endswith("/patch"):
            pid = path.rsplit("/posts/", 1)[1].removesuffix("/patch")
            if self.fail_patch or pid not in self.posts:
                return httpx.Response(403)
            body = json.loads(request.content)
            post = self.posts[pid]
            if "message" in body:
                post.message = str(body["message"])
            if "props" in body:
                post.props = dict(body["props"] or {})
            if "file_ids" in body:
                post.file_ids = list(body["file_ids"] or [])
            self.patched_ids.append(pid)
            return httpx.Response(200, json={"id": pid, "file_ids": post.file_ids})
        return httpx.Response(404)

    def actions(self, post_id: str) -> list[dict[str, object]]:
        post = self.posts[post_id]
        atts = post.props.get("attachments")
        if not isinstance(atts, list) or not atts:
            return []
        acts = atts[0].get("actions")
        return list(acts) if isinstance(acts, list) else []

    def button_ctx(self, post_id: str, caption: str) -> dict[str, object]:
        action = next(a for a in self.actions(post_id) if a["name"] == caption)
        integration = action["integration"]
        assert isinstance(integration, dict)
        ctx = integration["context"]
        assert isinstance(ctx, dict)
        return ctx


async def _publish_photo_listing(
    session: PhotoSession, *, description: str, files: tuple[str, ...], category: str = "💧 термосы"
) -> int:
    s1 = await session.send("нашёл")
    s2 = await session.send(action=key(s1, category))
    await session.send(action=key(s2, "сегодня"))
    s4 = await session.send(description, files=files)
    return listing_id(await session.send(action=key(s4, "у меня")))


async def test_telegram_in_place_11_cards_move_more_duplicates_photos_free_text_and_errors(
    engine: AsyncEngine,
) -> None:
    """критерии 1–3 для telegram: 11 карточек, смена места в начале/середине, 2 фото, без фото, ввод, ошибки."""
    imgs = {"a": picture("red"), "b": picture("blue")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))
    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            await conn.execute(
                text("UPDATE notifications SET status='cancelled' WHERE status='pending'")
            )
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            uid = 900101
            author = PhotoSession(db, "telegram", str(uid), photos)

            # 11 находок: самая свежая с 2 фото, средняя с 1 фото, одна без фото (документ)
            created: list[int] = []
            for i in range(9):
                created.append(
                    await _publish_photo_listing(
                        author, description=f"термос тест {i}, B528", files=("a",)
                    )
                )
            doc_lid = listing_id(
                await publish_found(
                    Session(db, "telegram", str(uid)),
                    category="🪪 документы",
                    date_choice="сегодня",
                    description="пропуск цу, дукат",
                    storage="у меня",
                )
            )
            created.append(doc_lid)
            top_lid = await _publish_photo_listing(
                author, description="термос главный, B528", files=("a", "b")
            )
            created.append(top_lid)

            chat = FakeTelegramChat(db, uid, photos)
            await chat.send_text("ищу")
            await chat.click(chat.order[-1], "все вещи")
            await chat.click(chat.order[-1], "не помню")

            # получили заголовок + разделитель дня + 10 карточек + подвал = 13 новых сообщений
            stream_msgs = list(chat.order[-13:])
            header_id, divider_id, card_ids, footer_id = (
                stream_msgs[0],
                stream_msgs[1],
                stream_msgs[2:-1],
                stream_msgs[-1],
            )
            assert len(card_ids) == 10
            assert "сегодня · 10 находок" in chat.messages[divider_id].text
            assert f"№{top_lid}" in chat.messages[card_ids[0]].text
            assert f"№{doc_lid}" in chat.messages[card_ids[1]].text
            assert chat.messages[card_ids[0]].has_photo is True
            assert chat.messages[card_ids[1]].has_photo is False
            base_count = len(chat.order)

            # 1) пример из тз на первой карточке (top_lid): где вещь -> сотруднику -> назад -> назад
            top_msg = card_ids[0]
            mid_msg = card_ids[4]
            snap_neighbors = {
                mid: (chat.messages[mid].text, list(chat.messages[mid].buttons))
                for mid in (header_id, divider_id, *card_ids[1:], footer_id)
            }

            await chat.click(top_msg, "где вещь")
            assert len(chat.order) == base_count
            assert f"№{top_lid} · где вещь сейчас?" in chat.messages[top_msg].text
            assert [c for c, _ in chat.messages[top_msg].buttons] == [
                "у меня",
                "на месте",
                "сотруднику",
                "назад",
            ]
            assert chat.messages[top_msg].has_photo is True

            await chat.click(top_msg, "сотруднику")
            assert len(chat.order) == base_count
            assert f"№{top_lid} · куда передал вещь?" in chat.messages[top_msg].text
            assert "в меню" not in [c for c, _ in chat.messages[top_msg].buttons]

            await chat.click(top_msg, "назад")
            assert len(chat.order) == base_count
            assert f"№{top_lid} · где вещь сейчас?" in chat.messages[top_msg].text

            await chat.click(top_msg, "назад")
            assert len(chat.order) == base_count
            assert f"№{top_lid}" in chat.messages[top_msg].text
            assert "в меню" not in [c for c, _ in chat.messages[top_msg].buttons]
            assert "где вещь" in [c for c, _ in chat.messages[top_msg].buttons]
            ver_before = await conn.scalar(
                text("SELECT version FROM listings WHERE id=:id"), {"id": top_lid}
            )
            assert ver_before == 1

            # где вещь -> сотруднику -> охрана -> новое место прямо в карточке
            await chat.click(top_msg, "где вещь")
            await chat.click(top_msg, "сотруднику")
            await chat.click(top_msg, "охрана")
            assert len(chat.order) == base_count
            assert "место хранения обновлено" in chat.messages[top_msg].text
            assert "охране" in chat.messages[top_msg].text
            assert "в меню" not in [c for c, _ in chat.messages[top_msg].buttons]
            assert chat.messages[top_msg].image == prepare(imgs["a"]).full
            assert (
                await conn.scalar(
                    text("SELECT version FROM listings WHERE id=:id"), {"id": top_lid}
                )
                == 2
            )

            # соседние 9 карточек, заголовок и подвал не изменились
            for mid, (prev_text, prev_btns) in snap_neighbors.items():
                assert chat.messages[mid].text == prev_text
                assert chat.messages[mid].buttons == prev_btns

            # действие в середине списка (5-я карточка)
            await chat.click(mid_msg, "где вещь")
            assert len(chat.order) == base_count
            assert "где вещь сейчас?" in chat.messages[mid_msg].text
            await chat.click(mid_msg, "назад")
            assert len(chat.order) == base_count
            assert "где вещь" in [c for c, _ in chat.messages[mid_msg].buttons]

            # 2) «показать ещё 1» -> приходит заголовок + «сегодня · ещё 1 находка» + 11-я вещь + подвал
            await chat.click(footer_id, "показать ещё 1")
            assert (
                len(chat.order) == base_count + 4
            )  # заголовок + разделитель + 1 карточка + подвал
            after_more_count = len(chat.order)
            assert "сегодня · ещё 1 находка" in chat.messages[chat.order[-3]].text
            assert f"№{created[0]}" in chat.messages[chat.order[-2]].text
            assert not any("показать ещё" in c for c, _ in chat.messages[chat.order[-1]].buttons)

            # 3) два фото и возврат на первой карточке
            await chat.click(top_msg, "ещё фото · 2")
            assert len(chat.order) == after_more_count
            assert "фото 2 из 2" in chat.messages[top_msg].text
            assert chat.messages[top_msg].image == prepare(imgs["b"]).full
            assert "в меню" not in [c for c, _ in chat.messages[top_msg].buttons]

            await chat.click(top_msg, "← фото")
            assert len(chat.order) == after_more_count
            assert "фото 1 из 2" in chat.messages[top_msg].text
            assert chat.messages[top_msg].image == prepare(imgs["a"]).full

            await chat.click(top_msg, "назад")
            assert len(chat.order) == after_more_count
            assert f"№{top_lid}" in chat.messages[top_msg].text
            assert chat.messages[top_msg].image == prepare(imgs["a"]).full

            # карточка без фото (документ) -> edit_message_text на месте
            doc_msg = card_ids[1]
            await chat.click(doc_msg, "где вещь")
            assert len(chat.order) == after_more_count
            assert f"№{doc_lid} · где вещь сейчас?" in chat.messages[doc_msg].text
            await chat.click(doc_msg, "назад")
            assert len(chat.order) == after_more_count

            # свободный ввод места -> обновляет ту же карточку, 0 новых сообщений бота
            await chat.click(top_msg, "где вещь")
            await chat.click(top_msg, "на месте")
            assert "где оставил вещь?" in chat.messages[top_msg].text
            await chat.send_text("у входа в B528")
            assert len(chat.order) == after_more_count
            assert "место хранения обновлено" in chat.messages[top_msg].text
            assert "у входа в B528" in chat.messages[top_msg].text

            # переключение на другую вещь: ответ НЕ применяется к предыдущей!
            await chat.click(top_msg, "где вещь")
            await chat.click(top_msg, "на месте")
            top_ver_before_switch = await conn.scalar(
                text("SELECT version FROM listings WHERE id=:id"), {"id": top_lid}
            )
            await chat.click(mid_msg, "где вещь")
            await chat.click(mid_msg, "на месте")
            await chat.send_text("на диване в холле")
            assert len(chat.order) == after_more_count
            assert "на диване в холле" in chat.messages[mid_msg].text
            assert (
                await conn.scalar(
                    text("SELECT version FROM listings WHERE id=:id"), {"id": top_lid}
                )
                == top_ver_before_switch
            )
            # восстанавливаем top_msg назад
            await chat.click(top_msg, "назад")
            await chat.click(top_msg, "назад")
            assert len(chat.order) == after_more_count

            # две копии одной вещи в разных выдачах: изменение копии 1 не трогает копию 2,
            # затем устаревшая кнопка на копии 2 обновляет только копию 2
            await chat.send_text("все потеряшки")
            copy2_msgs = list(chat.order[-13:])
            copy2_top = next(m for m in copy2_msgs[1:-1] if f"№{top_lid}" in chat.messages[m].text)
            assert copy2_top != top_msg
            count_with_copy2 = len(chat.order)
            copy2_snap_text = chat.messages[copy2_top].text
            stale_move_data = next(
                act for cap, act in chat.messages[copy2_top].buttons if cap == "где вещь"
            )

            await chat.click(top_msg, "где вещь")
            await chat.click(top_msg, "у меня")
            assert len(chat.order) == count_with_copy2
            assert chat.messages[copy2_top].text == copy2_snap_text  # вторая копия не тронута!

            await chat.click_raw(copy2_top, stale_move_data)
            assert len(chat.order) == count_with_copy2
            assert "карточка изменилась" in chat.messages[copy2_top].text
            assert "у нашедшего" in chat.messages[copy2_top].text

            # двойное нажатие того же события (одинаковый update_id) не повторяет операцию
            dup_uid = 999001
            await chat.click(top_msg, "снять", replay_update_id=dup_uid)
            assert "снять" in chat.messages[top_msg].text
            await chat.click_raw(
                top_msg,
                next(act for cap, act in chat.messages[top_msg].buttons if cap == "да, снять"),
                update_id=dup_uid,
            )
            assert (
                await conn.scalar(text("SELECT status FROM listings WHERE id=:id"), {"id": top_lid})
                == "active"
            )
            await chat.click(top_msg, "назад")

            # отказ редактирования в telegram -> не отправляет дубль вниз, отдаёт toast
            chat.fail_edits = True
            await chat.click(top_msg, "где вещь")
            assert len(chat.order) == count_with_copy2
            assert chat.last_toast and "не удалось обновить" in chat.last_toast
            chat.fail_edits = False

            # скрытие объявления -> запрещённое фото заменяется заглушкой, кнопки сняты
            await conn.execute(
                text("UPDATE listings SET status='hidden' WHERE id=:id"), {"id": top_lid}
            )
            await chat.click(top_msg, "где вещь")
            assert len(chat.order) == count_with_copy2
            assert "объявление скрыто" in chat.messages[top_msg].text
            assert chat.messages[top_msg].buttons == []
            assert chat.messages[top_msg].image != prepare(imgs["a"]).full
            assert chat.messages[top_msg].image != prepare(imgs["b"]).full

            # снятие другой карточки на месте
            await chat.click(mid_msg, "снять")
            assert len(chat.order) == count_with_copy2
            await chat.click(mid_msg, "да, снять")
            assert len(chat.order) == count_with_copy2
            assert "снято с публикации" in chat.messages[mid_msg].text
            assert chat.messages[mid_msg].buttons == []
        finally:
            await tx.rollback()


async def test_time_in_place_11_cards_move_photos_free_text_security_and_errors(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """критерии 1–3 для time: 11 карточек, правка на месте, смена фото, ввод, отказ и проверка post_id."""
    imgs = {"a": picture("red"), "b": picture("blue")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))
    settings = time_buttons_config()
    buttons = Buttons.configured(settings)
    assert buttons is not None
    server = FakeTimeServer()

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            await conn.execute(
                text("UPDATE notifications SET status='cancelled' WHERE status='pending'")
            )
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            actor = uuid4().hex
            dm = "dm-time-in-place"
            author = PhotoSession(db, "time", actor, photos)

            created: list[int] = []
            for i in range(9):
                created.append(
                    await _publish_photo_listing(
                        author, description=f"термос time {i}, B528", files=("a",)
                    )
                )
            doc_lid = listing_id(
                await publish_found(
                    Session(db, "time", actor),
                    category="🪪 документы",
                    date_choice="сегодня",
                    description="пропуск цу, дукат",
                    storage="у меня",
                )
            )
            created.append(doc_lid)
            top_lid = await _publish_photo_listing(
                author, description="термос главный time, B528", files=("a", "b")
            )
            created.append(top_lid)

            mock_client = httpx.AsyncClient(
                base_url="https://test.invalid/api/v4/",
                transport=httpx.MockTransport(server.handler),
            )
            monkeypatch.setattr(time, "client", lambda _: mock_client)
            monkeypatch.setattr(Photos, "configured", classmethod(lambda cls, s, f: photos))

            web = create_app(settings, db)
            async with httpx.AsyncClient(
                base_url="https://test.invalid", transport=httpx.ASGITransport(app=web)
            ) as api:

                async def wait_posts(target_len: int) -> None:
                    for _ in range(50):
                        if len(server.order) >= target_len:
                            return
                        await asyncio.sleep(0.02)
                    raise AssertionError(f"ожидалось {target_len} постов, есть {len(server.order)}")

                async def click_post(
                    post_id: str, caption: str, *, override_post_id: str | None = None
                ) -> httpx.Response:
                    ctx = server.button_ctx(post_id, caption)
                    return await api.post(
                        "/time/actions",
                        json={
                            "user_id": actor,
                            "channel_id": dm,
                            "post_id": override_post_id
                            if override_post_id is not None
                            else post_id,
                            "context": ctx,
                        },
                    )

                # выдаём 11 находок через /time/actions
                date_screen = await dispatch(
                    db, Event("time", actor, dm, uuid4().hex, action="l:cat:all"), photos
                )
                assert date_screen is not None
                date_props = buttons.props(Event("time", actor, dm, uuid4().hex), date_screen)
                date_post = await mock_client.post(
                    "posts",
                    json={"channel_id": dm, "message": date_screen.text, "props": date_props},
                )
                date_pid = str(date_post.json()["id"])
                resp = await click_post(date_pid, "не помню")
                assert resp.status_code == 200 and resp.json() == {}
                await wait_posts(14)  # date_post + заголовок + разделитель + 10 карточек + подвал

                header_pid = server.order[1]
                divider_pid = server.order[2]
                card_pids = server.order[3:13]
                footer_pid = server.order[13]
                top_pid = card_pids[0]
                doc_pid = card_pids[1]
                mid_pid = card_pids[4]
                assert "сегодня · 10 находок" in server.posts[divider_pid].message
                assert f"№{top_lid}" in server.posts[top_pid].message
                assert len(server.posts[top_pid].file_ids) == 1
                assert server.posts[doc_pid].file_ids == []
                base_posts = len(server.order)
                orig_file_id = server.posts[top_pid].file_ids[0]

                # 1) проверка примера на 1-й карточке: где вещь -> сотруднику -> назад -> назад
                r = await click_post(top_pid, "где вещь")
                assert r.status_code == 200 and r.json() == {}
                assert len(server.order) == base_posts
                assert f"№{top_lid} · где вещь сейчас?" in server.posts[top_pid].message
                assert server.posts[top_pid].file_ids == [orig_file_id]  # фото сохранено!
                assert [a["name"] for a in server.actions(top_pid)] == [
                    "у меня",
                    "на месте",
                    "сотруднику",
                    "назад",
                ]

                await click_post(top_pid, "сотруднику")
                assert len(server.order) == base_posts
                assert f"№{top_lid} · куда передал вещь?" in server.posts[top_pid].message
                assert server.posts[top_pid].file_ids == [orig_file_id]

                await click_post(top_pid, "назад")
                assert len(server.order) == base_posts
                assert f"№{top_lid} · где вещь сейчас?" in server.posts[top_pid].message

                await click_post(top_pid, "назад")
                assert len(server.order) == base_posts
                assert f"№{top_lid}" in server.posts[top_pid].message
                assert "в меню" not in [a["name"] for a in server.actions(top_pid)]
                assert (
                    await conn.scalar(
                        text("SELECT version FROM listings WHERE id=:id"), {"id": top_lid}
                    )
                    == 1
                )

                # где вещь -> сотруднику -> охрана
                await click_post(top_pid, "где вещь")
                await click_post(top_pid, "сотруднику")
                await click_post(top_pid, "охрана")
                assert len(server.order) == base_posts
                assert "место хранения обновлено" in server.posts[top_pid].message
                assert "охране" in server.posts[top_pid].message
                assert len(server.posts[top_pid].file_ids) == 1
                assert server.files[server.posts[top_pid].file_ids[0]] == prepare(imgs["a"]).full

                # середина списка + заголовок не тронуты
                assert "найдено 11" in server.posts[header_pid].message
                await click_post(mid_pid, "где вещь")
                assert len(server.order) == base_posts
                assert "где вещь сейчас?" in server.posts[mid_pid].message
                await click_post(mid_pid, "назад")
                assert len(server.order) == base_posts

                # 2) «показать ещё 1» -> заголовок + разделитель продолжения + 11-я карточка + подвал
                more_resp = await click_post(footer_pid, "показать ещё 1")
                assert more_resp.status_code == 200 and more_resp.json() == {}
                await wait_posts(base_posts + 4)
                after_more = len(server.order)
                assert "сегодня · ещё 1 находка" in server.posts[server.order[-3]].message
                assert f"№{created[0]}" in server.posts[server.order[-2]].message

                # 3) два фото и возврат: вложения реально меняются на фото 2 и обратно на фото 1
                await click_post(top_pid, "ещё фото · 2")
                assert len(server.order) == after_more
                assert "фото 2 из 2" in server.posts[top_pid].message
                assert server.files[server.posts[top_pid].file_ids[0]] == prepare(imgs["b"]).full

                await click_post(top_pid, "назад")
                assert len(server.order) == after_more
                assert f"№{top_lid}" in server.posts[top_pid].message
                assert server.files[server.posts[top_pid].file_ids[0]] == prepare(imgs["a"]).full

                # карточка без фото
                await click_post(doc_pid, "где вещь")
                assert len(server.order) == after_more
                assert server.posts[doc_pid].file_ids == []
                await click_post(doc_pid, "назад")
                assert len(server.order) == after_more

                # свободный ввод места через websocket-событие обновляет тот же пост top_pid
                await click_post(top_pid, "где вещь")
                await click_post(top_pid, "на месте")
                assert len(server.order) == after_more
                text_ev = Event("time", actor, dm, uuid4().hex, "у гардероба", interactive=True)
                res_screen = await dispatch(db, text_ev, photos)
                assert res_screen is not None and res_screen.target_message_id == top_pid
                await time.reply(mock_client, text_ev, res_screen, buttons, bot_id=server.bot_id)
                assert len(server.order) == after_more
                assert "у гардероба" in server.posts[top_pid].message

                # переключение на другую вещь по № во время свободного ввода не меняет предыдущую
                await click_post(top_pid, "где вещь")
                await click_post(top_pid, "на месте")
                ver_before_num = await conn.scalar(
                    text("SELECT version FROM listings WHERE id=:id"), {"id": top_lid}
                )
                num_ev = Event("time", actor, dm, uuid4().hex, f"№{doc_lid}", interactive=True)
                num_screen = await dispatch(db, num_ev, photos)
                assert num_screen is not None and not num_screen.target_message_id
                assert f"№{doc_lid}" in num_screen.text
                # текст после перехода к № не применяется к top_lid
                await dispatch(db, Event("time", actor, dm, uuid4().hex, "случайный текст"), photos)
                assert (
                    await conn.scalar(
                        text("SELECT version FROM listings WHERE id=:id"), {"id": top_lid}
                    )
                    == ver_before_num
                )
                await click_post(top_pid, "назад")
                await click_post(top_pid, "назад")

                # две копии одной вещи в разных выдачах (time): правка копии 1 не трогает копию 2
                cat_ev = Event("time", actor, dm, uuid4().hex, action="latest", interactive=True)
                cat_screen = await dispatch(db, cat_ev, photos)
                assert cat_screen is not None
                await time.reply(mock_client, cat_ev, cat_screen, buttons, bot_id=server.bot_id)
                copy2_top = next(
                    p for p in server.order[after_more:] if f"№{top_lid}" in server.posts[p].message
                )
                assert copy2_top != top_pid
                after_copy2 = len(server.order)
                copy2_snap = server.posts[copy2_top].message
                await click_post(top_pid, "где вещь")
                await click_post(top_pid, "у меня")
                assert len(server.order) == after_copy2
                assert server.posts[copy2_top].message == copy2_snap
                await click_post(copy2_top, "где вещь")
                assert len(server.order) == after_copy2
                assert "карточка изменилась" in server.posts[copy2_top].message
                assert "у нашедшего" in server.posts[copy2_top].message

                # проверка безопасности: подмена post_id из чужого канала / чужого автора -> 403
                server.posts["foreign_post"] = _TimePost(
                    "foreign_post", "other-dm", server.bot_id, "чужой пост"
                )
                server.posts["user_post"] = _TimePost("user_post", dm, actor, "сообщение юзера")
                for bad_pid in ("foreign_post", "user_post", "../evil"):
                    bad_r = await click_post(top_pid, "где вещь", override_post_id=bad_pid)
                    assert bad_r.status_code == 403
                assert len(server.order) == after_copy2

                # двойное нажатие одного и того же контекста (nonce) не повторяет операцию
                dup_ctx = server.button_ctx(top_pid, "снять")
                first_click = await api.post(
                    "/time/actions",
                    json={
                        "user_id": actor,
                        "channel_id": dm,
                        "post_id": top_pid,
                        "context": dup_ctx,
                    },
                )
                assert first_click.status_code == 200 and first_click.json() == {}
                second_click = await api.post(
                    "/time/actions",
                    json={
                        "user_id": actor,
                        "channel_id": dm,
                        "post_id": top_pid,
                        "context": dup_ctx,
                    },
                )
                assert second_click.status_code == 200 and "ephemeral_text" in second_click.json()
                await click_post(top_pid, "назад")

                # отказ редактирования (403 на patch) -> ephemeral_text, без нового поста вниз
                server.fail_patch = True
                fail_r = await click_post(top_pid, "где вещь")
                assert fail_r.status_code == 200
                assert "не удалось обновить" in str(fail_r.json().get("ephemeral_text", ""))
                assert len(server.order) == after_copy2
                server.fail_patch = False

                # скрытие объявления -> file_ids очищается, кнопки удалены
                await conn.execute(
                    text("UPDATE listings SET status='hidden' WHERE id=:id"), {"id": top_lid}
                )
                await click_post(top_pid, "снять")
                assert len(server.order) == after_copy2
                assert "объявление скрыто" in server.posts[top_pid].message
                assert server.posts[top_pid].file_ids == []
                assert server.actions(top_pid) == []
            await mock_client.aclose()
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
@pytest.mark.parametrize("action_label", ["это моя вещь", "забрал находку"])
async def test_cross_platform_claim_updates_card_in_place_and_notifies_author_once(
    engine: AsyncEngine,
    source: Platform,
    target: Platform,
    action_label: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """отклик и «забрал находку» в обе стороны: результат на месте карточки, у автора одно уведомление."""
    imgs = {"a": picture("green")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            await conn.execute(
                text("UPDATE notifications SET status='cancelled' WHERE status='pending'")
            )
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = PhotoSession(db, source, uuid4().hex, photos)
            lid = await _publish_photo_listing(
                author, description="зелёный термос кросс, B528", files=("a",)
            )

            notifs: list[tuple[Platform, str, Screen]] = []

            async def capture(p: Platform, chat_id: str, screen: Screen) -> None:
                notifs.append((p, chat_id, screen))

            if target == "telegram":
                seeker_uid = 900202
                chat = FakeTelegramChat(db, seeker_uid, photos)
                await chat.send_text("ищу")
                await chat.click(chat.order[-1], "все вещи")
                await chat.click(chat.order[-1], "не помню")
                card_mid = next(m for m in chat.order if f"№{lid}" in chat.messages[m].text)
                before_cnt = len(chat.order)

                await chat.click(card_mid, action_label)
                assert len(chat.order) == before_cnt  # 0 новых сообщений в чат нажавшего!
                assert f"запрос по №{lid} отправлен" in chat.messages[card_mid].text
                assert chat.messages[card_mid].has_photo is True
            else:
                settings = time_buttons_config()
                buttons = Buttons.configured(settings)
                assert buttons is not None
                server = FakeTimeServer()
                mock_client = httpx.AsyncClient(
                    base_url="https://test.invalid/api/v4/",
                    transport=httpx.MockTransport(server.handler),
                )
                monkeypatch.setattr(time, "client", lambda _: mock_client)
                monkeypatch.setattr(Photos, "configured", classmethod(lambda cls, s, f: photos))
                seeker_id = uuid4().hex
                dm = "dm-seeker"
                web = create_app(settings, db)
                async with httpx.AsyncClient(
                    base_url="https://test.invalid", transport=httpx.ASGITransport(app=web)
                ) as api:
                    date_screen = await dispatch(
                        db, Event("time", seeker_id, dm, uuid4().hex, action="l:cat:all"), photos
                    )
                    assert date_screen is not None
                    props = buttons.props(Event("time", seeker_id, dm, uuid4().hex), date_screen)
                    dp = await mock_client.post(
                        "posts",
                        json={"channel_id": dm, "message": date_screen.text, "props": props},
                    )
                    dpid = str(dp.json()["id"])
                    await api.post(
                        "/time/actions",
                        json={
                            "user_id": seeker_id,
                            "channel_id": dm,
                            "post_id": dpid,
                            "context": server.button_ctx(dpid, "не помню"),
                        },
                    )
                    for _ in range(40):
                        if len(server.order) >= 4:
                            break
                        await asyncio.sleep(0.02)
                    card_pid = next(p for p in server.order if f"№{lid}" in server.posts[p].message)
                    before_cnt = len(server.order)
                    orig_files = list(server.posts[card_pid].file_ids)

                    r = await api.post(
                        "/time/actions",
                        json={
                            "user_id": seeker_id,
                            "channel_id": dm,
                            "post_id": card_pid,
                            "context": server.button_ctx(card_pid, action_label),
                        },
                    )
                    assert r.status_code == 200 and r.json() == {}
                    assert len(server.order) == before_cnt  # 0 новых постов!
                    assert f"запрос по №{lid} отправлен" in server.posts[card_pid].message
                    assert server.posts[card_pid].file_ids == orig_files
                await mock_client.aclose()

            # у автора ровно одно уведомление на его исходной платформе
            await deliver_due(db, capture, now=datetime.now(MOSCOW) + timedelta(seconds=5))
            author_notifs = [
                n
                for n in notifs
                if n[0] == source and n[1] == author.chat and f"№{lid}" in n[2].text
            ]
            assert len(author_notifs) == 1
        finally:
            await tx.rollback()


@pytest.mark.parametrize("platform", ["telegram", "time"])
async def test_in_place_first_card_and_first_after_divider_restore_compact_card(
    engine: AsyncEngine, platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    """4.10: действия у первой карточки и у первой после разделителя дня возвращают компактную карточку на месте."""
    imgs = {"a": picture("red"), "b": picture("blue")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            await conn.execute(
                text("UPDATE notifications SET status='cancelled' WHERE status='pending'")
            )
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            actor_str = "900303" if platform == "telegram" else uuid4().hex
            author = PhotoSession(db, platform, actor_str, photos)

            async def pub_day(day_choice: str, desc: str, files: tuple[str, ...]) -> int:
                s1 = await author.send("нашёл")
                s2 = await author.send(action=key(s1, "💧 термосы"))
                await author.send(action=key(s2, day_choice))
                s4 = await author.send(desc, files=files)
                return listing_id(await author.send(action=key(s4, "у меня")))

            # 2 вчерашние + 9 сегодняшних = 11 находок
            yest_old = await pub_day("вчера", "термос вчера старый, B301", ("a",))
            yest_first = await pub_day("вчера", "термос после разделителя, B305", ("a",))
            today_ids = [
                await pub_day("сегодня", f"термос сегодня {i}, B52{i}", ("a",)) for i in range(1, 9)
            ]
            top_lid = await pub_day("сегодня", "термос самый верхний, B528", ("a", "b"))
            assert len(today_ids) == 8

            if platform == "telegram":
                chat = FakeTelegramChat(db, int(actor_str), photos)
                await chat.send_text("ищу")
                await chat.click(chat.order[-1], "💧 термосы")
                await chat.click(chat.order[-1], "за 3 дня")
                # 1 header + 1 div_today + 9 today cards + 1 div_yest + 1 yest card + 1 footer = 14
                stream = list(chat.order[-14:])
                header_id, div_today_id = stream[0], stream[1]
                first_card_id = stream[2]
                div_yest_id, after_div_card_id, footer_id = stream[11], stream[12], stream[13]
                assert "сегодня · 9 находок" in chat.messages[div_today_id].text
                assert "вчера · 1 находка" in chat.messages[div_yest_id].text
                assert f"· №{top_lid}" in chat.messages[first_card_id].text
                assert f"· №{yest_first}" in chat.messages[after_div_card_id].text
                base_count = len(chat.order)

                snap = {
                    mid: (chat.messages[mid].text, list(chat.messages[mid].buttons))
                    for mid in stream
                    if mid not in (first_card_id, after_div_card_id)
                }

                # 1) первая карточка: где вещь -> назад и ещё фото -> назад -> компактный вид восстановлен
                await chat.click(first_card_id, "где вещь")
                assert len(chat.order) == base_count
                await chat.click(first_card_id, "назад")
                assert len(chat.order) == base_count
                top_text = chat.messages[first_card_id].text
                assert (
                    f"<b>термос самый верхний</b> · №{top_lid}" in top_text
                    and "📍 дукат, B528" in top_text
                    and "📅 " in top_text
                    and "📦 у нашедшего" in top_text
                    and "категория ·" not in top_text
                )
                assert "в меню" not in [c for c, _ in chat.messages[first_card_id].buttons]

                await chat.click(first_card_id, "ещё фото · 2")
                assert len(chat.order) == base_count
                await chat.click(first_card_id, "назад")
                assert len(chat.order) == base_count
                assert (
                    f"<b>термос самый верхний</b> · №{top_lid}" in chat.messages[first_card_id].text
                    and chat.messages[first_card_id].image == prepare(imgs["a"]).full
                )

                # 2) первая карточка ПОСЛЕ разделителя «вчера · 1 находка»: смена места + возврат + сохранение
                await chat.click(after_div_card_id, "где вещь")
                await chat.click(after_div_card_id, "сотруднику")
                await chat.click(after_div_card_id, "назад")
                await chat.click(after_div_card_id, "назад")
                assert len(chat.order) == base_count
                after_text = chat.messages[after_div_card_id].text
                assert (
                    f"<b>термос после разделителя</b> · №{yest_first}" in after_text
                    and "📍 дукат, B305" in after_text
                    and "вчера" in after_text
                    and "📦 у нашедшего" in after_text
                    and "категория ·" not in after_text
                )

                await chat.click(after_div_card_id, "где вещь")
                await chat.click(after_div_card_id, "сотруднику")
                await chat.click(after_div_card_id, "охрана")
                assert len(chat.order) == base_count
                updated_text = chat.messages[after_div_card_id].text
                assert (
                    "место хранения обновлено" in updated_text
                    and "📍 дукат, B305" in updated_text
                    and "📦 передано охране" in updated_text
                    and "решение о выдаче принимает сотрудник." in updated_text
                    and "категория ·" not in updated_text
                )

                # заголовки дней, общий заголовок, подвал и соседние карточки не изменились
                for mid, (prev_text, prev_btns) in snap.items():
                    assert chat.messages[mid].text == prev_text
                    assert chat.messages[mid].buttons == prev_btns

                # «показать ещё 1» -> «вчера · ещё 1 находка» + оставшаяся карточка yest_old
                await chat.click(footer_id, "показать ещё 1")
                assert len(chat.order) == base_count + 4
                assert "вчера · ещё 1 находка" in chat.messages[chat.order[-3]].text
                assert f"· №{yest_old}" in chat.messages[chat.order[-2]].text
                assert header_id in snap
            else:
                settings = time_buttons_config()
                buttons = Buttons.configured(settings)
                assert buttons is not None
                server = FakeTimeServer()
                dm = "dm-compact-410"
                mock_client = httpx.AsyncClient(
                    base_url="https://test.invalid/api/v4/",
                    transport=httpx.MockTransport(server.handler),
                )
                monkeypatch.setattr(time, "client", lambda _: mock_client)
                monkeypatch.setattr(Photos, "configured", classmethod(lambda cls, s, f: photos))
                web = create_app(settings, db)
                async with httpx.AsyncClient(
                    base_url="https://test.invalid", transport=httpx.ASGITransport(app=web)
                ) as api:
                    date_screen = await dispatch(
                        db,
                        Event("time", actor_str, dm, uuid4().hex, action="l:cat:bottles"),
                        photos,
                    )
                    assert date_screen is not None
                    dp = await mock_client.post(
                        "posts",
                        json={
                            "channel_id": dm,
                            "message": date_screen.text,
                            "props": buttons.props(
                                Event("time", actor_str, dm, uuid4().hex), date_screen
                            ),
                        },
                    )
                    dpid = str(dp.json()["id"])
                    await api.post(
                        "/time/actions",
                        json={
                            "user_id": actor_str,
                            "channel_id": dm,
                            "post_id": dpid,
                            "context": server.button_ctx(dpid, "за 3 дня"),
                        },
                    )
                    for _ in range(50):
                        if len(server.order) >= 15:
                            break
                        await asyncio.sleep(0.02)
                    assert len(server.order) == 15  # date_post + 14 постов потока
                    stream_pids = server.order[1:]
                    div_today_pid = stream_pids[1]
                    first_pid = stream_pids[2]
                    div_yest_pid = stream_pids[11]
                    after_div_pid = stream_pids[12]
                    footer_pid = stream_pids[13]
                    assert server.posts[div_today_pid].message == "**сегодня · 9 находок**"
                    assert server.posts[div_yest_pid].message == "**вчера · 1 находка**"
                    assert f"· №{top_lid}" in server.posts[first_pid].message
                    assert f"· №{yest_first}" in server.posts[after_div_pid].message
                    base_posts = len(server.order)

                    snap_t = {
                        pid: server.posts[pid].message
                        for pid in stream_pids
                        if pid not in (first_pid, after_div_pid)
                    }

                    async def click_t(pid: str, caption: str) -> None:
                        r = await api.post(
                            "/time/actions",
                            json={
                                "user_id": actor_str,
                                "channel_id": dm,
                                "post_id": pid,
                                "context": server.button_ctx(pid, caption),
                            },
                        )
                        assert r.status_code == 200 and r.json() == {}

                    # 1) первая карточка: ещё фото -> назад -> компактная карточка на месте
                    await click_t(first_pid, "ещё фото · 2")
                    await click_t(first_pid, "назад")
                    assert len(server.order) == base_posts
                    assert (
                        f"**термос самый верхний** · №{top_lid}" in server.posts[first_pid].message
                        and "📍 дукат, B528" in server.posts[first_pid].message
                        and "📦 у нашедшего" in server.posts[first_pid].message
                        and "категория ·" not in server.posts[first_pid].message
                    )

                    # 2) первая карточка ПОСЛЕ разделителя «вчера · 1 находка»
                    await click_t(after_div_pid, "где вещь")
                    await click_t(after_div_pid, "сотруднику")
                    await click_t(after_div_pid, "назад")
                    await click_t(after_div_pid, "назад")
                    assert len(server.order) == base_posts
                    assert (
                        f"**термос после разделителя** · №{yest_first}"
                        in server.posts[after_div_pid].message
                        and "вчера" in server.posts[after_div_pid].message
                        and "категория ·" not in server.posts[after_div_pid].message
                    )

                    await click_t(after_div_pid, "где вещь")
                    await click_t(after_div_pid, "сотруднику")
                    await click_t(after_div_pid, "охрана")
                    assert len(server.order) == base_posts
                    assert (
                        "место хранения обновлено" in server.posts[after_div_pid].message
                        and "📍 дукат, B305" in server.posts[after_div_pid].message
                        and "📦 передано охране" in server.posts[after_div_pid].message
                        and "решение о выдаче принимает сотрудник."
                        in server.posts[after_div_pid].message
                    )

                    for pid, prev_msg in snap_t.items():
                        assert server.posts[pid].message == prev_msg

                    # «показать ещё 1»
                    await click_t(footer_pid, "показать ещё 1")
                    for _ in range(50):
                        if len(server.order) >= base_posts + 4:
                            break
                        await asyncio.sleep(0.02)
                    assert len(server.order) == base_posts + 4
                    assert server.posts[server.order[-3]].message == "**вчера · ещё 1 находка**"
                    assert f"· №{yest_old}" in server.posts[server.order[-2]].message
                await mock_client.aclose()
        finally:
            await tx.rollback()


@pytest.mark.parametrize("platform", ["telegram", "time"])
async def test_414_two_visual_searches_keep_distinct_covers_in_place(
    engine: AsyncEngine, platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    """приёмка 4.14 на обеих платформах: два поиска одной вещи по разным ракурсам, галерея, корпус и снятие."""
    from app.services.visual_search import VisualSearch, index_missing_embeddings
    from tests.test_visual_search_413 import FakeEmbedder

    imgs = {"blue": picture("blue"), "green": picture("green"), "red": picture("red")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: imgs[ref]))
    embedder = FakeEmbedder("fake-414-inplace")
    visual = VisualSearch(embedder, threshold=0.80)

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            uid = 904141
            actor = str(uid)
            author = PhotoSession(db, platform, actor, photos)
            lid = await _publish_photo_listing(
                author, description="термос 414, N301", files=("blue", "green", "red")
            )
            assert await index_missing_embeddings(db, store, embedder, limit=10) == 3

            if platform == "telegram":
                chat = FakeTelegramChat(db, uid, photos)
                # поиск 1 по red -> кадр 3
                await chat.send_text("ищу")
                await chat.click(chat.order[-1], "📷 по фото")
                ev1 = Event("telegram", actor, actor, uuid4().hex, files=("red",), interactive=True)
                sc1 = await dispatch(db, ev1, photos, visual)
                assert sc1 is not None
                await telegram.reply(chat.bot, ev1, chat._text_update(""), sc1)
                card1_mid = chat.order[-2]
                footer1_mid = chat.order[-1]
                assert f"№{lid}" in chat.messages[card1_mid].text
                assert chat.messages[card1_mid].image == prepare(imgs["red"]).full

                # поиск 2 по green -> кадр 2
                await chat.click(footer1_mid, "другое фото")
                ev2 = Event(
                    "telegram", actor, actor, uuid4().hex, files=("green",), interactive=True
                )
                sc2 = await dispatch(db, ev2, photos, visual)
                assert sc2 is not None
                await telegram.reply(chat.bot, ev2, chat._text_update(""), sc2)
                card2_mid = chat.order[-2]
                footer2_mid = chat.order[-1]
                assert chat.messages[card2_mid].image == prepare(imgs["green"]).full
                base_n = len(chat.order)

                # галерея + назад на ВЕРХНЕЙ карточке (поиск 1) -> возвращается кадр 3, карточка 2 не тронута!
                await chat.click(card1_mid, "ещё фото · 3")
                assert len(chat.order) == base_n
                assert chat.messages[card1_mid].image == prepare(imgs["blue"]).full
                await chat.click(card1_mid, "назад")
                assert len(chat.order) == base_n
                assert f"№{lid}" in chat.messages[card1_mid].text
                assert chat.messages[card1_mid].image == prepare(imgs["red"]).full
                assert chat.messages[card2_mid].image == prepare(imgs["green"]).full

                # галерея + назад на НИЖНЕЙ карточке (поиск 2) -> возвращается кадр 2!
                await chat.click(card2_mid, "ещё фото · 3")
                await chat.click(card2_mid, "назад")
                assert len(chat.order) == base_n
                assert chat.messages[card2_mid].image == prepare(imgs["green"]).full

                # смена корпуса ЦТ сохраняет кадр 2
                await chat.click(footer2_mid, "📍 цт")
                ct_card_mid = chat.order[-2]
                assert chat.messages[ct_card_mid].image == prepare(imgs["green"]).full

                # снятие объявления на месте на новой карточке -> затем клик по верхней старой карточке показывает статус
                await chat.click(ct_card_mid, "снять")
                await chat.click(ct_card_mid, "да, снять")
                assert "снято с публикации" in chat.messages[ct_card_mid].text
                before_old_click = len(chat.order)
                await chat.click(card1_mid, "ещё фото · 3")
                assert len(chat.order) == before_old_click
                assert "снято с публикации" in chat.messages[card1_mid].text
                assert chat.messages[card1_mid].buttons == []
            else:
                settings = time_buttons_config()
                buttons = Buttons.configured(settings)
                assert buttons is not None
                server = FakeTimeServer()
                dm = "dm-414"
                mock_client = httpx.AsyncClient(
                    base_url="https://test.invalid/api/v4/",
                    transport=httpx.MockTransport(server.handler),
                )
                monkeypatch.setattr(time, "client", lambda _: mock_client)
                monkeypatch.setattr(Photos, "configured", classmethod(lambda cls, s, f: photos))
                web = create_app(settings, db, visual=visual)
                async with httpx.AsyncClient(
                    base_url="https://test.invalid", transport=httpx.ASGITransport(app=web)
                ) as api:

                    async def click_t(pid: str, caption: str) -> None:
                        r = await api.post(
                            "/time/actions",
                            json={
                                "user_id": actor,
                                "channel_id": dm,
                                "post_id": pid,
                                "context": server.button_ctx(pid, caption),
                            },
                        )
                        assert r.status_code == 200 and r.json() == {}

                    # поиск 1 по red -> кадр 3
                    await dispatch(
                        db, Event("time", actor, dm, uuid4().hex, action="l:photo"), photos, visual
                    )
                    ev1 = Event("time", actor, dm, uuid4().hex, files=("red",), interactive=True)
                    sc1 = await dispatch(db, ev1, photos, visual)
                    assert sc1 is not None
                    await time.reply(mock_client, ev1, sc1, buttons, bot_id=server.bot_id)
                    card1_pid = server.order[-2]
                    assert (
                        server.files[server.posts[card1_pid].file_ids[0]]
                        == prepare(imgs["red"]).full
                    )

                    # поиск 2 по green -> кадр 2
                    await dispatch(
                        db, Event("time", actor, dm, uuid4().hex, action="l:photo"), photos, visual
                    )
                    ev2 = Event("time", actor, dm, uuid4().hex, files=("green",), interactive=True)
                    sc2 = await dispatch(db, ev2, photos, visual)
                    assert sc2 is not None
                    await time.reply(mock_client, ev2, sc2, buttons, bot_id=server.bot_id)
                    card2_pid = server.order[-2]
                    footer2_pid = server.order[-1]
                    assert (
                        server.files[server.posts[card2_pid].file_ids[0]]
                        == prepare(imgs["green"]).full
                    )
                    base_p = len(server.order)

                    # верхняя карточка: галерея -> назад -> кадр 3, нижняя карточка не изменилась!
                    await click_t(card1_pid, "ещё фото · 3")
                    assert len(server.order) == base_p
                    assert (
                        server.files[server.posts[card1_pid].file_ids[0]]
                        == prepare(imgs["blue"]).full
                    )
                    await click_t(card1_pid, "назад")
                    assert len(server.order) == base_p
                    assert (
                        server.files[server.posts[card1_pid].file_ids[0]]
                        == prepare(imgs["red"]).full
                    )
                    assert (
                        server.files[server.posts[card2_pid].file_ids[0]]
                        == prepare(imgs["green"]).full
                    )

                    # смена корпуса ЦТ сохраняет кадр 2
                    await click_t(footer2_pid, "📍 цт")
                    for _ in range(50):
                        if len(server.order) >= base_p + 3:
                            break
                        await asyncio.sleep(0.02)
                    ct_card_pid = server.order[-2]
                    assert (
                        server.files[server.posts[ct_card_pid].file_ids[0]]
                        == prepare(imgs["green"]).full
                    )

                    # снятие -> старая верхняя карточка обновляется на месте
                    await click_t(ct_card_pid, "снять")
                    await click_t(ct_card_pid, "да, снять")
                    assert "снято с публикации" in server.posts[ct_card_pid].message
                    before_old = len(server.order)
                    await click_t(card1_pid, "ещё фото · 3")
                    assert len(server.order) == before_old
                    assert "снято с публикации" in server.posts[card1_pid].message
                    assert server.actions(card1_pid) == []
                await mock_client.aclose()
        finally:
            await tx.rollback()

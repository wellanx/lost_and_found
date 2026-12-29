import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiogram.types import Update
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters import telegram, time
from app.api.main import app
from app.core.settings import Platform, Settings
from app.dialogs.menu import HOME_SCREEN, command
from app.domain.events import Event
from app.run import failure
from app.services.dispatch import dispatch
from tests.samples import CHARGER


def tg_update(
    callback: bool = False, group: bool = False, bot: bool = False, with_photo: bool = True
) -> Update:
    sender = {"id": 101, "is_bot": bot, "first_name": "test", "username": "tg_student"}
    message: dict[str, object] = {
        "message_id": 5,
        "date": 100,
        "chat": {"id": 101, "type": "group" if group else "private"},
        "from": sender,
    }
    if with_photo:
        message["caption"] = CHARGER
        message["photo"] = [{"file_id": "pic", "file_unique_id": "f", "height": 32, "width": 32}]
    else:
        message["text"] = CHARGER
    if not callback:
        return Update.model_validate({"update_id": 7, "message": message})
    message["from"] = {"id": 88, "is_bot": True, "first_name": "test"}
    return Update.model_validate(
        {
            "update_id": 8,
            "callback_query": {
                "id": "a",
                "from": sender,
                "chat_instance": "test",
                "message": message,
                "data": "latest",
            },
        }
    )


def time_message(actor: str = "101", channel: str = "D") -> str:
    post = {
        "id": "7",
        "user_id": actor,
        "channel_id": "test",
        "message": CHARGER,
        "file_ids": ["pic"],
    }
    return json.dumps(
        {
            "event": "posted",
            "data": {
                "channel_type": channel,
                "sender_name": "@time_student",
                "post": json.dumps(post),
            },
        }
    )


def test_private_events() -> None:
    t_ev = time.parse(time_message(), "88")
    g_ev = telegram.parse(tg_update(), 88)
    assert t_ev and t_ev.handle == "time_student"
    assert g_ev and g_ev.handle == "tg_student"
    for event in (t_ev, g_ev):
        assert event and event.text == CHARGER and event.files == ("pic",)
        assert event.actor == "101" and event.key == "7"
    assert not time.parse(time_message("88"), "88")
    assert not time.parse(time_message(channel="O"), "88")
    assert not time.parse("invalid", "88")
    assert not telegram.parse(tg_update(group=True), 88)
    assert not telegram.parse(tg_update(bot=True), 88)
    assert command("3", []) == "mine"
    assert command("4", []) == "latest"


def test_telegram_render_html() -> None:
    rendered = telegram.render_html("**заголовок**\n<script>&a<b</script>")
    assert rendered == "<b>заголовок</b>\n&lt;script&gt;&amp;a&lt;b&lt;/script&gt;"
    assert "\n\n1. " in HOME_SCREEN.numbered()


async def test_callback() -> None:
    update = tg_update(callback=True, with_photo=False)
    event = telegram.parse(update, 88)
    assert event and event.action == "latest" and not event.files
    bot = AsyncMock()
    await telegram.acknowledge(bot, update)
    bot.answer_callback_query.assert_awaited_once_with("a")
    await telegram.reply(bot, event, update, HOME_SCREEN)
    bot.send_message.assert_not_called()
    assert bot.edit_message_text.call_args.args == (telegram.render_html(HOME_SCREEN.text),)
    assert bot.edit_message_text.call_args.kwargs["parse_mode"] == "HTML"
    bot.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(text="test"), message="cannot edit"
    )
    await telegram.reply(bot, event, update, HOME_SCREEN)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.args == (101, telegram.render_html(HOME_SCREEN.text))
    assert bot.send_message.call_args.kwargs["parse_mode"] == "HTML"
    assert "1. " not in bot.send_message.call_args.args[1]

    # кнопка под фото-сообщением, ведущая на текстовый экран, сразу шлёт send_message
    photo_update = tg_update(callback=True, with_photo=True)
    photo_event = telegram.parse(photo_update, 88)
    assert photo_event
    bot_photo = AsyncMock()
    await telegram.reply(bot_photo, photo_event, photo_update, HOME_SCREEN)
    bot_photo.edit_message_text.assert_not_called()
    bot_photo.send_message.assert_awaited_once()


async def test_time_response() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/api/v4/users/me"
            return httpx.Response(200, json={"is_bot": True, "id": "88"})
        assert request.url.path == "/api/v4/posts"
        assert json.loads(request.content) == {
            "channel_id": "test",
            "message": HOME_SCREEN.numbered(),
        }
        return httpx.Response(201)

    async with httpx.AsyncClient(
        base_url="https://test.invalid/api/v4/", transport=httpx.MockTransport(respond)
    ) as api:
        event = time.parse(time_message(), await time.identity(api))
        assert event
        await time.reply(api, event, HOME_SCREEN)


async def test_concurrent_repeat(engine: AsyncEngine) -> None:
    for platform in ("time", "telegram"):
        actor = uuid4().hex
        event = Event(platform, actor, "private", "1", "меню")
        answers = await asyncio.gather(*(dispatch(engine, event) for _ in range(3)))
        assert answers.count(HOME_SCREEN) == 1 and answers.count(None) == 2


async def test_settings_and_logs(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ValueError):
        Settings(test_database_url=SecretStr("postgresql+asyncpg://localhost/main")).database(
            testing=True
        )
    with pytest.raises(ValueError):
        Settings(time_base_url="https://test.invalid").time_origin()
    failure("time", ValueError("private-test-content"))
    output = capsys.readouterr().out
    assert "private-test-content" not in output and "ValueError" in output
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        assert (await api.get("/health")).json() == {"status": "ok"}


@pytest.mark.parametrize("platform", ["time", "telegram"])
async def test_new_and_blocked_accounts(engine: AsyncEngine, platform: Platform) -> None:
    actor = uuid4().hex
    assert await dispatch(engine, Event(platform, actor, "private", "first", "меню")) == HOME_SCREEN
    async with engine.begin() as conn:
        await conn.execute(
            text("""UPDATE users SET blocked=true WHERE id=(
        SELECT user_id FROM user_accounts WHERE platform=:platform AND external_id=:actor)
        """),
            {"actor": actor, "platform": platform},
        )
    assert await dispatch(engine, Event(platform, actor, "private", "second", "меню")) is None


async def test_time_reconnect(monkeypatch: pytest.MonkeyPatch, engine: AsyncEngine) -> None:
    from unittest.mock import MagicMock

    from app.run import listen

    attempts = 0
    posted = []
    actor = uuid4().hex

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"is_bot": True, "id": "88"})
        posted.append(json.loads(request.content)["message"])
        return httpx.Response(201)

    def connect(url: str, **kwargs: object) -> MagicMock:
        nonlocal attempts
        attempts += 1
        assert url == "wss://test.invalid/api/v4/websocket"
        ws = MagicMock()
        ws.recv = AsyncMock(return_value='{"event":"hello"}')
        ws.__aiter__.return_value = [time_message(actor)]
        ctx = MagicMock()
        ctx.__aenter__.return_value = ws
        return ctx

    async def stop_after_retry(seconds: int) -> None:
        if attempts >= 2:
            raise asyncio.CancelledError

    api = httpx.AsyncClient(
        base_url="https://test.invalid/api/v4/",
        headers={"Authorization": "test"},
        transport=httpx.MockTransport(respond),
    )
    monkeypatch.setattr(time, "client", lambda _: api)
    monkeypatch.setattr(time, "connect", connect)
    monkeypatch.setattr(asyncio, "sleep", stop_after_retry)
    with pytest.raises(asyncio.CancelledError):
        await listen(Settings(), engine)
    assert attempts == 2
    assert len(posted) == 1 and "фото прикреплено" in posted[0]

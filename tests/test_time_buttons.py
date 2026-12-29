import json
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from app.adapters import time
from app.adapters.time_buttons import Buttons
from app.api.main import create_app
from app.core.settings import Settings
from app.dialogs.menu import HOME_SCREEN
from app.domain.events import Event


def config() -> Settings:
    return Settings(
        time_callback_url="https://test.invalid/time/actions",
        time_callback_secret=SecretStr(uuid4().hex),
    )


async def test_signed_click(engine: AsyncEngine) -> None:
    settings = config()
    buttons = Buttons.configured(settings)
    assert buttons
    event = Event("time", uuid4().hex, "private", "first")
    payloads = []

    def respond(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(201)

    async with httpx.AsyncClient(
        base_url="https://test.invalid", transport=httpx.MockTransport(respond)
    ) as api:
        await time.reply(api, event, HOME_SCREEN, buttons)
    action = payloads[0]["props"]["attachments"][0]["actions"][0]
    ctx = action["integration"]["context"]
    assert ctx["action"] == "found"
    assert settings.time_callback_secret.get_secret_value() not in str(payloads)
    data = {"user_id": event.actor, "channel_id": event.chat, "context": ctx}
    async with httpx.AsyncClient(
        base_url="https://test.invalid",
        transport=httpx.ASGITransport(app=create_app(settings, engine)),
    ) as api:
        for patch in (
            {"user_id": "other"},
            {"channel_id": "group"},
            {"context": dict(ctx, action="mine")},
        ):
            assert (await api.post("/time/actions", json={**data, **patch})).status_code == 403
        result = (await api.post("/time/actions", json=data)).json()
        assert "категорию" in result["update"]["message"]
        assert "attachments" in result["update"]["props"]
        assert "update" not in (await api.post("/time/actions", json=data)).json()


async def test_time_text_fallback() -> None:
    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(400 if len(sent) == 1 else 201)

    async with httpx.AsyncClient(
        base_url="https://test.invalid", transport=httpx.MockTransport(respond)
    ) as api:
        await time.reply(
            api,
            Event("time", "actor", "private", "first"),
            HOME_SCREEN,
            Buttons.configured(config()),
        )
    assert "props" in sent[0] and "props" not in sent[1]
    assert sent[0]["message"] == HOME_SCREEN.text
    assert sent[1]["message"] == HOME_SCREEN.numbered()


def test_https_required() -> None:
    with pytest.raises(ValueError):
        Buttons.configured(
            Settings(
                time_callback_url="http://test.invalid/time/actions",
                time_callback_secret=SecretStr(uuid4().hex),
            )
        )


async def test_handoff_by_time_buttons(engine: AsyncEngine) -> None:
    from app.services.dispatch import dispatch
    from tests.helpers import Session

    settings = config()
    buttons = Buttons.configured(settings)
    assert buttons
    event = Event("time", uuid4().hex, "private", "first", "нашёл термос, B528", files=("pic1",))
    screen = await dispatch(engine, event)
    assert screen
    props = buttons.props(event, screen)
    async with httpx.AsyncClient(
        base_url="https://test.invalid",
        transport=httpx.ASGITransport(app=create_app(settings, engine)),
    ) as api:
        for label in ("сегодня", "сотруднику", "гардероб"):
            attachments = props["attachments"]
            assert isinstance(attachments, list)
            choice = next(a for a in attachments[0]["actions"] if a["name"] == label)
            data = {
                "user_id": event.actor,
                "channel_id": event.chat,
                "context": choice["integration"]["context"],
            }
            response = await api.post("/time/actions", json=data)
            assert response.status_code == 200
            update = response.json()["update"]
            props = update["props"]
        assert "готово!" in update["message"]
        assert "update" not in (await api.post("/time/actions", json=data)).json()
    reader = Session(engine, "telegram", event.actor)
    result = await reader.send("каталог")
    first_card = next(m for m in result.messages if m.listing_id is not None)
    assert "B528" in first_card.text and "передано в гардероб" in first_card.text


async def test_worker_time_notification_buttons_signed_for_recipient(engine: AsyncEngine) -> None:
    """кнопки в уведомлении от worker для time подписаны external_id получателя и проходят /time/actions."""
    from datetime import datetime, timedelta

    from app.domain.storage import MOSCOW
    from app.services.notifications import deliver_due
    from app.workers.main import build_sender
    from tests.helpers import Session, key, listing_id, publish_found

    settings = config()
    buttons = Buttons.configured(settings)
    assert buttons
    finder = Session(engine, "time", uuid4().hex, chat="dm-finder")
    owner = Session(engine, "telegram", uuid4().hex, chat="101")
    lid = listing_id(
        await publish_found(
            finder,
            category="💧 термосы",
            date_choice="сегодня",
            description="чёрный термос, B528",
            storage="у меня",
        )
    )
    await owner.send(action=key(await owner.send(f"№{lid}"), "это моя вещь"))

    payloads: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(201)

    async with httpx.AsyncClient(
        base_url="https://test.invalid/api/v4/", transport=httpx.MockTransport(respond)
    ) as time_api:
        sender = build_sender(settings, None, time_api, buttons)
        await deliver_due(engine, sender, now=datetime.now(MOSCOW) + timedelta(seconds=5))

    post = next(p for p in payloads if p.get("channel_id") == "dm-finder")
    props = post["props"]
    assert isinstance(props, dict)
    attachments = props["attachments"]
    assert isinstance(attachments, list)
    open_btn = next(a for a in attachments[0]["actions"] if a["name"] == "открыть чат")
    click = {
        "user_id": finder.actor,
        "channel_id": finder.chat,
        "context": open_btn["integration"]["context"],
    }
    async with httpx.AsyncClient(
        base_url="https://test.invalid",
        transport=httpx.ASGITransport(app=create_app(settings, engine)),
    ) as api:
        resp = await api.post("/time/actions", json=click)
        assert resp.status_code == 200
        assert f"№{lid}" in resp.json()["update"]["message"]

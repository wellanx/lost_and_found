import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from websockets.asyncio.client import ClientConnection, connect

from app.adapters.time_buttons import Buttons
from app.core.settings import Settings
from app.domain.events import Event, Screen
from app.domain.photos import MAX_FILE, LimitedBuffer


def client(settings: Settings) -> httpx.AsyncClient:
    token = settings.time_bot_token.get_secret_value()
    return httpx.AsyncClient(
        base_url=settings.time_origin() + "/api/v4/",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
        trust_env=False,
    )


async def identity(api: httpx.AsyncClient) -> str:
    response = await api.get("users/me")
    response.raise_for_status()
    account = response.json()
    if not account.get("is_bot") or not account.get("id"):
        raise ValueError("ожидался аккаунт бота")
    return str(account["id"])


@asynccontextmanager
async def socket(api: httpx.AsyncClient) -> AsyncIterator[ClientConnection]:
    url = str(api.base_url.join("websocket").copy_with(scheme="wss"))
    async with connect(
        url,
        additional_headers={"Authorization": api.headers["Authorization"]},
        proxy=None,
        open_timeout=10,
        close_timeout=3,
    ) as ws:
        async with asyncio.timeout(10):
            if json.loads(await ws.recv()).get("event") != "hello":
                raise ValueError("нет приветствия time")
        yield ws


def parse(payload: str | bytes, bot_id: str) -> Event | None:
    try:
        envelope = json.loads(payload)
        if envelope["event"] != "posted":
            return None
        data = envelope["data"]
        if data.get("channel_type") != "D":
            return None
        post = json.loads(data["post"])
        if post.get("type") or post["user_id"] == bot_id or post.get("props", {}).get("from_bot"):
            return None
        ids = post["user_id"], post["channel_id"], post["id"]
        if not all(isinstance(value, str) and value for value in ids):
            return None
        files = post.get("file_ids") or []
        if not isinstance(files, list) or not all(isinstance(i, str) for i in files):
            return None
        if not isinstance(post["message"], str):
            return None
        metadata = post.get("metadata") or {}
        types = {info["id"]: info.get("mime_type", "") for info in (metadata.get("files") or [])}
        unsupported = any(
            file in types and types[file] not in {"image/jpeg", "image/png", "image/webp"}
            for file in files
        )
        return Event(
            "time",
            ids[0],
            ids[1],
            ids[2],
            post["message"],
            files=tuple(files),
            unsupported=unsupported,
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


async def download(api: httpx.AsyncClient, file_id: str) -> bytes:
    try:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", file_id):
            raise ValueError("неверный идентификатор файла")
        async with api.stream(
            "GET", f"files/{file_id}", headers={"Accept-Encoding": "identity"}
        ) as response:
            response.raise_for_status()
            if (
                response.headers.get("content-encoding", "identity") != "identity"
                or int(response.headers.get("content-length", "0")) > MAX_FILE
            ):
                raise ValueError("фото слишком велико")
            buf = LimitedBuffer()
            async for part in response.aiter_bytes(65536):
                buf.write(part)
            return buf.getvalue()
    except httpx.HTTPError:
        raise OSError("не удалось получить вложение") from None


async def upload(api: httpx.AsyncClient, chat: str, data: bytes) -> str:
    response = await api.post(
        "files", data={"channel_id": chat}, files={"files": ("item.jpg", data, "image/jpeg")}
    )
    response.raise_for_status()
    file_id = response.json()["file_infos"][0]["id"]
    if not isinstance(file_id, str) or not file_id:
        raise ValueError("не удалось загрузить фото")
    return file_id


async def reply(
    api: httpx.AsyncClient, event: Event, screen: Screen, buttons: Buttons | None = None
) -> None:
    body: dict[str, object] = {"channel_id": event.chat, "message": screen.numbered()}
    if screen.image:
        try:
            body["file_ids"] = [await upload(api, event.chat, screen.image)]
        except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError):
            body["message"] = "не удалось отправить фото.\n" + screen.numbered()
    if buttons:
        body["props"] = buttons.props(event, screen)
    response = await api.post("posts", json=body)
    if buttons and response.status_code == 400:
        body.pop("props")
        response = await api.post("posts", json=body)
    response.raise_for_status()

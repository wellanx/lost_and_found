import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
from websockets.asyncio.client import ClientConnection, connect

from app.adapters.time_buttons import Buttons
from app.core.settings import Settings
from app.domain.events import Event, Screen
from app.domain.photos import MAX_FILE, LimitedBuffer, is_supported_image

type StreamFailureHandler = Callable[[str, list[int], int], Awaitable[None]]
type DeliveryConfirmHandler = Callable[[list[int], tuple[datetime, int] | None], Awaitable[None]]

POST_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")


def client(settings: Settings) -> httpx.AsyncClient:
    token = settings.time_bot_token.get_secret_value()
    return httpx.AsyncClient(
        base_url=settings.time_origin() + "/api/v4/",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
        trust_env=False,
    )


async def bot_profile(api: httpx.AsyncClient) -> tuple[str, str]:
    response = await api.get("users/me")
    response.raise_for_status()
    account = response.json()
    if not account.get("is_bot") or not account.get("id"):
        raise ValueError("ожидался аккаунт бота")
    handle = str(account.get("username") or "").strip().lstrip("@")[:80]
    return str(account["id"]), handle


async def identity(api: httpx.AsyncClient) -> str:
    bot_id, _ = await bot_profile(api)
    return bot_id


async def resolve_channel(api: httpx.AsyncClient, target: str, bot_id: str) -> str:
    """преобразует @username, team/channel или id канала в channel_id time."""
    clean = target.strip()
    if clean.startswith("@"):
        uname = clean.lstrip("@").strip()
        user_resp = await api.get(f"users/username/{uname}")
        user_resp.raise_for_status()
        user_id = str(user_resp.json()["id"])
        dm_resp = await api.post("channels/direct", json=[bot_id, user_id])
        dm_resp.raise_for_status()
        return str(dm_resp.json()["id"])
    if "/" in clean:
        team, slug = (part.strip() for part in clean.split("/", 1))
        chan_resp = await api.get(f"teams/name/{team}/channels/name/{slug}")
        chan_resp.raise_for_status()
        return str(chan_resp.json()["id"])
    return clean


async def post_to_channel(
    api: httpx.AsyncClient, channel_id: str, text_body: str, image: bytes | None = None
) -> str:
    """публикует пост в канал или личку time (с фото, если передано) и возвращает id поста."""
    body: dict[str, object] = {"channel_id": channel_id, "message": text_body}
    if image:
        try:
            body["file_ids"] = [await upload(api, channel_id, image)]
        except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError):
            pass
    response = await api.post("posts", json=body)
    response.raise_for_status()
    return str(response.json().get("id") or "")


async def username(api: httpx.AsyncClient, user_id: str) -> str:
    try:
        response = await api.get(f"users/{user_id}")
        response.raise_for_status()
        return str(response.json().get("username") or "").strip().lstrip("@")[:80]
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return ""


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
        file_meta = {
            info["id"]: info
            for info in (metadata.get("files") or [])
            if isinstance(info, dict) and "id" in info
        }
        valid_files: list[str] = []
        unsupported_count = 0
        for file in files:
            if file in file_meta and not is_supported_image(
                str(file_meta[file].get("mime_type") or ""),
                str(file_meta[file].get("name") or ""),
            ):
                unsupported_count += 1
            else:
                valid_files.append(file)
        unsupported = bool(unsupported_count > 0 and not valid_files)
        caption = post["message"].strip()
        handle = str(data.get("sender_name") or "").strip().lstrip("@")[:80]
        return Event(
            "time",
            ids[0],
            ids[1],
            ids[2],
            post["message"],
            files=tuple(valid_files),
            unsupported=unsupported,
            handle=handle,
            captions=(caption,) if caption else (),
            unsupported_count=unsupported_count,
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


async def _post_one(
    api: httpx.AsyncClient,
    event: Event,
    screen: Screen,
    buttons: Buttons | None,
    fallback_text: str,
) -> None:
    text_body = screen.text if buttons else fallback_text
    body: dict[str, object] = {"channel_id": event.chat, "message": text_body}
    photo_failed = False
    if screen.image:
        try:
            body["file_ids"] = [await upload(api, event.chat, screen.image)]
        except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError):
            photo_failed = True
            body["message"] = "не удалось отправить фото.\n" + text_body
    if buttons and screen.buttons:
        body["props"] = buttons.props(event, screen)
    response = await api.post("posts", json=body)
    if buttons and screen.buttons and response.status_code == 400:
        body.pop("props", None)
        body["message"] = (
            ("не удалось отправить фото.\n" + fallback_text) if photo_failed else fallback_text
        )
        response = await api.post("posts", json=body)
    response.raise_for_status()


async def verify_post(api: httpx.AsyncClient, chat: str, post_id: str, bot_id: str) -> str:
    """проверяет, что пост существует, не удалён и принадлежит боту в этом диалоге."""
    if not POST_ID_RE.fullmatch(post_id):
        return "forbidden"
    response = await api.get(f"posts/{post_id}")
    if response.status_code == 404:
        return "missing"
    if response.status_code == 403:
        return "forbidden"
    if response.status_code != 200:
        return "missing"
    post = response.json()
    if not isinstance(post, dict):
        return "missing"
    if post.get("channel_id") != chat or post.get("user_id") != bot_id:
        return "forbidden"
    if post.get("delete_at"):
        return "missing"
    return "ok"


async def edit_post(
    api: httpx.AsyncClient,
    event: Event,
    post_id: str,
    screen: Screen,
    buttons: Buttons | None = None,
    *,
    bot_id: str = "",
    verified: bool = False,
) -> bool:
    """обновляет существующий пост бота на месте (текст, кнопки и при необходимости вложение)."""
    if not POST_ID_RE.fullmatch(post_id):
        return False
    if not verified:
        resolved_bot_id = bot_id or await identity(api)
        if await verify_post(api, event.chat, post_id, resolved_bot_id) != "ok":
            return False
    text_body = screen.text if buttons else screen.numbered()
    patch: dict[str, object] = {
        "message": text_body,
        "props": buttons.props(event, screen) if (buttons and screen.buttons) else {},
    }
    if screen.strip_photo:
        patch["file_ids"] = []
    elif screen.image:
        try:
            patch["file_ids"] = [await upload(api, event.chat, screen.image)]
        except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError):
            patch["message"] = "не удалось отправить фото.\n" + text_body
    response = await api.put(f"posts/{post_id}/patch", json=patch)
    return response.status_code == 200


async def reply(
    api: httpx.AsyncClient,
    event: Event,
    screen: Screen,
    buttons: Buttons | None = None,
    *,
    on_stream_failure: StreamFailureHandler | None = None,
    on_stream_delivered: DeliveryConfirmHandler | None = None,
    bot_id: str = "",
) -> None:
    if screen.target_message_id:
        ok = await edit_post(api, event, screen.target_message_id, screen, buttons, bot_id=bot_id)
        if ok or screen.in_place:
            return
    if screen.messages:
        card_ids = screen.stream.card_ids if screen.stream else ()
        sent_cards: list[int] = []
        sent_set: set[int] = set()
        last_idx = len(screen.messages) - 1
        for idx, sub in enumerate(screen.messages):
            card_id = sub.listing_id
            if card_id is not None:
                fallback = f"{sub.text}\nчтобы открыть и откликнуться, напиши №{card_id}"
            elif idx == last_idx:
                fallback = sub.numbered()
            else:
                fallback = sub.text
            try:
                await _post_one(api, event, sub, buttons, fallback)
            except (httpx.HTTPError, OSError, TimeoutError):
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
        return
    await _post_one(api, event, screen, buttons, screen.numbered())
    if on_stream_delivered and screen.seen_baseline is not None:
        await on_stream_delivered([], screen.seen_baseline)

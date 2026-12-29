import asyncio
import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import structlog
from fastapi import FastAPI, Header, HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.adapters import time
from app.adapters.time_buttons import Buttons, Click
from app.core.settings import Settings
from app.domain.events import Event, Screen
from app.services.browse import confirm_catalog_delivery, rollback_batch
from app.services.dispatch import dispatch
from app.services.ops import collect_health
from app.services.photos import Photos
from app.services.visual_search import VisualSearch

log = structlog.get_logger()


def create_app(
    settings: Settings,
    engine: AsyncEngine | None = None,
    visual: VisualSearch | None = None,
) -> FastAPI:
    buttons = Buttons.configured(settings)
    db = engine
    shared_client: httpx.AsyncClient | None = None
    shared_photos: Photos | None = None
    shared_visual = visual if visual is not None else VisualSearch.configured(settings)
    shared_bot_id = ""
    pending_tasks: set[asyncio.Task[None]] = set()

    def ensure_time_clients() -> tuple[httpx.AsyncClient, Photos | None]:
        nonlocal shared_client, shared_photos
        if shared_client is None:
            shared_client = time.client(settings)
            client_ref = shared_client
            shared_photos = Photos.configured(
                settings, lambda file: time.download(client_ref, file)
            )
        return shared_client, shared_photos

    async def ensure_bot_id(api_client: httpx.AsyncClient) -> str:
        nonlocal shared_bot_id
        if not shared_bot_id:
            shared_bot_id = await time.identity(api_client)
        return shared_bot_id

    async def send_reply_async(
        api_client: httpx.AsyncClient, event: Event, screen: Screen, btns: Buttons
    ) -> None:
        assert db is not None
        engine_ref = db
        try:
            await time.reply(
                api_client,
                event,
                screen,
                btns,
                on_stream_failure=lambda tok, ids, seq: rollback_batch(
                    engine_ref, event.platform, event.actor, tok, ids, seq
                ),
                on_stream_delivered=lambda ids, base: confirm_catalog_delivery(
                    engine_ref, event.platform, event.actor, ids, base
                ),
            )
        except (httpx.HTTPError, OSError, TimeoutError) as err:
            log.warning("time_reply_error", error=type(err).__name__)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal db, shared_client, shared_photos
        if (buttons or settings.metrics_token.get_secret_value()) and engine is None:
            db = create_async_engine(settings.database(), pool_pre_ping=True, hide_parameters=True)
        if buttons and settings.time_bot_token:
            ensure_time_clients()
        try:
            yield
        finally:
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            if shared_client is not None:
                await shared_client.aclose()
                shared_client = None
                shared_photos = None
            if db is not None and engine is None:
                await db.dispose()

    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @api.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @api.get("/status")
    async def status(
        x_metrics_token: str = Header(default=""),
    ) -> dict[str, object]:
        expected = settings.metrics_token.get_secret_value()
        if expected and not hmac.compare_digest(x_metrics_token, expected):
            raise HTTPException(403, "доступ запрещён")
        if db is None:
            return {"overall": "ok", "db_ok": False}
        try:
            async with db.connect() as conn:
                report = await collect_health(conn)
                return report.to_dict()
        except (SQLAlchemyError, OSError):
            raise HTTPException(503, "база данных недоступна") from None

    if buttons:

        @api.post("/time/actions")
        async def callback(click: Click) -> dict[str, object]:
            assert buttons is not None and db is not None
            event = buttons.parse(click)
            if event is None:
                raise HTTPException(403, "кнопка недоступна")
            try:
                api_client, photos = ensure_time_clients()
                bot_id = ""
                if event.message_id:
                    bot_id = await ensure_bot_id(api_client)
                    post_state = await time.verify_post(
                        api_client, event.chat, event.message_id, bot_id
                    )
                    if post_state == "forbidden":
                        raise HTTPException(403, "кнопка недоступна")
                    if post_state == "missing":
                        return {"ephemeral_text": "эта кнопка уже недоступна. напиши «меню»."}
                screen = await dispatch(db, event, photos, shared_visual)
                if screen is None:
                    return {"ephemeral_text": "эта кнопка уже недоступна. напиши «меню»."}
                if screen.messages or screen.new_message:
                    task = asyncio.create_task(send_reply_async(api_client, event, screen, buttons))
                    pending_tasks.add(task)
                    task.add_done_callback(pending_tasks.discard)
                    return {}
                if screen.in_place or (
                    event.message_id and (screen.image or screen.strip_photo or screen.keep_photo)
                ):
                    if not event.message_id:
                        if screen.in_place:
                            return {
                                "ephemeral_text": "не удалось обновить карточку. открой вещь по номеру."
                            }
                    else:
                        try:
                            ok = await time.edit_post(
                                api_client,
                                event,
                                event.message_id,
                                screen,
                                buttons,
                                bot_id=bot_id,
                                verified=True,
                            )
                        except (httpx.HTTPError, OSError, TimeoutError) as err:
                            log.warning("time_edit_error", error=type(err).__name__)
                            ok = False
                        if ok:
                            return {}
                        if screen.in_place:
                            return {
                                "ephemeral_text": "не удалось обновить карточку. открой вещь по номеру."
                            }
                if screen.image:
                    task = asyncio.create_task(send_reply_async(api_client, event, screen, buttons))
                    pending_tasks.add(task)
                    task.add_done_callback(pending_tasks.discard)
                    return {}
            except HTTPException:
                raise
            except (SQLAlchemyError, OSError, TimeoutError, httpx.HTTPError):
                raise HTTPException(503, "не удалось проверить действие") from None
            if screen.seen_baseline is not None:
                await confirm_catalog_delivery(
                    db, event.platform, event.actor, [], screen.seen_baseline
                )
            return {"update": {"message": screen.text, "props": buttons.props(event, screen)}}

    return api


app = create_app(Settings())

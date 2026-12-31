import asyncio
import json
import re
from dataclasses import dataclass, replace
from hashlib import sha256
from uuid import uuid4

import httpx
from aiogram.exceptions import TelegramAPIError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.dialogs.browse import render_list
from app.dialogs.cards import parse_in_place
from app.dialogs.catalog import route
from app.dialogs.found import FOUND_START, found_draft_screen
from app.dialogs.lost import (
    LOST_START,
    lost_form_screen,
    visual_doc_blocked_screen,
    visual_read_error_screen,
    visual_too_many_photos_screen,
    visual_unavailable_screen,
)
from app.dialogs.menu import HOME, command
from app.domain.categories import is_document_like
from app.domain.events import Event, Screen
from app.domain.filters import Filters
from app.infrastructure.accounts import accept
from app.services.browse import start
from app.services.catalog import Catalog
from app.services.photos import FILE_ERRORS, Photos, collect
from app.services.uploads import receive
from app.services.visual_dense import DenseQueryPhoto
from app.services.visual_search import (
    QueryPhotoVectors,
    VisualImageReadError,
    VisualMatch,
    VisualSearch,
    VisualSearchUnavailableError,
)

MAX_VISUAL_QUERY_PHOTOS = 3
MAX_REMEMBERED_VISUAL_ALBUMS = 10


@dataclass(frozen=True)
class PendingVisualQuery:
    """зафиксированный в бд запрос визуального поиска для выполнения вне цикла чтения событий."""

    actor: int
    file_refs: tuple[str, ...]
    total_sent: int
    caption: str
    visual_req_id: str


def _recent_visual_albums(pending: dict[str, object]) -> list[str]:
    albums: list[str] = []
    raw_list = pending.get("visual_albums")
    if isinstance(raw_list, list):
        for item in raw_list:
            if isinstance(item, str) and item and item not in albums:
                albums.append(item)
    legacy = pending.get("visual_album")
    if isinstance(legacy, str) and legacy and legacy not in albums:
        albums.append(legacy)
    return albums[-MAX_REMEMBERED_VISUAL_ALBUMS:]


def _with_visual_album(pending: dict[str, object], album: str) -> list[str]:
    albums = _recent_visual_albums(pending)
    if album and album not in albums:
        albums.append(album)
    return albums[-MAX_REMEMBERED_VISUAL_ALBUMS:]


async def is_replayed_event(engine: AsyncEngine, event: Event) -> bool:
    """проверяет без записи в бд, что событие уже учтено, аккаунт заблокирован или альбом уже учтён."""
    keys = list(dict.fromkeys([event.key, *event.extra_keys]))
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("""
                SELECT a.pending_reply, u.blocked,
                       NOT EXISTS(
                           SELECT 1
                           FROM unnest(CAST(:keys AS text[])) AS k(event_id)
                           WHERE NOT EXISTS(
                               SELECT 1 FROM processed_events pe
                               WHERE pe.account_id = a.id AND pe.event_id = k.event_id
                           )
                       ) AS all_seen
                FROM user_accounts a
                JOIN users u ON u.id = a.user_id
                WHERE a.platform = :platform AND a.external_id = :actor
            """),
                {"platform": event.platform, "actor": event.actor, "keys": keys},
            )
        ).one_or_none()
    if row is None:
        return False
    if row.blocked or row.all_seen:
        return True
    if event.album:
        pending = row.pending_reply if isinstance(row.pending_reply, dict) else {}
        if event.album in _recent_visual_albums(pending):
            return True
    return False


def _collect_event_captions(event: Event) -> list[str]:
    caps: list[str] = []
    for raw in event.captions:
        cleaned = raw.strip()
        if cleaned and cleaned not in caps:
            caps.append(cleaned)
    main_text = event.text.strip()
    if main_text and main_text not in caps:
        caps.append(main_text)
    return caps


def _partial_read_notice(used: int, total: int) -> str:
    failed = total - used
    return f"использовал {used} из {total} фото ({failed} не удалось прочитать)."


async def upload_error(catalog: Catalog, step: str, message: str) -> Screen:
    """сохраняем текущий шаг формы, если пришёл неподдерживаемый файл."""
    current: Screen | None = None
    if step == "fcat":
        current = FOUND_START
    elif step == "lcat":
        current = LOST_START
    elif step == "lphoto":
        return visual_read_error_screen()
    if match := re.fullmatch(r"(fcat|fdate|fdesc|fwhere|ldesc|lpub):(\d+):(\d+)", step):
        item = await catalog.get_draft(int(match[2]), int(match[3]))
        if item:
            form = lost_form_screen(item) if item.kind == "lost" else found_draft_screen(item)
            if form.step == step:
                current = form
    if current:
        return replace(current, text=message + "\n" + current.text)
    return Screen(message, (HOME,), step)


async def _run_visual_query(
    engine: AsyncEngine,
    actor: int,
    file_refs: tuple[str, ...],
    total_sent: int,
    caption: str,
    visual_req_id: str,
    photos: Photos | None,
    visual: VisualSearch | None,
) -> tuple[Screen | None, str]:
    """выполняет локальный визуальный поиск по 1..3 фото вне транзакции бд, проверяя отмену между снимками и этапами."""
    query_vecs: list[QueryPhotoVectors] = []
    dense_queries: list[DenseQueryPhoto] = []
    dense_matches: list[VisualMatch] | None = None
    used_count = 0
    model_unavailable = False
    err_screen: Screen | None = None

    async def _still_active() -> bool:
        async with engine.connect() as chk_conn:
            pending_val = await chk_conn.scalar(
                text("SELECT pending_reply FROM user_accounts WHERE id=:id"),
                {"id": actor},
            )
        cur_p = pending_val if isinstance(pending_val, dict) else {}
        return cur_p.get("visual_req") == visual_req_id

    if visual is None or photos is None:
        err_screen = visual_unavailable_screen()
    elif visual.is_dense:
        seen_raw_digests: set[str] = set()
        seen_clean_digests: set[str] = set()
        for file_ref in file_refs:
            if not await _still_active():
                return None, "[]"
            try:
                raw = await asyncio.wait_for(photos.fetch(file_ref), timeout=30.0)
            except (*FILE_ERRORS, httpx.HTTPError, TelegramAPIError, OSError, TimeoutError):
                continue
            raw_digest = sha256(raw).hexdigest()
            if raw_digest in seen_raw_digests:
                used_count += 1
                continue
            seen_raw_digests.add(raw_digest)
            try:
                dq = await asyncio.to_thread(visual.prepare_dense_query, raw)
            except VisualImageReadError:
                continue
            except VisualSearchUnavailableError:
                model_unavailable = True
                break
            used_count += 1
            if dq.clean_digest in seen_clean_digests:
                continue
            seen_clean_digests.add(dq.clean_digest)
            dense_queries.append(dq)

        if model_unavailable and not dense_queries:
            err_screen = visual_unavailable_screen()
        elif not dense_queries:
            err_screen = visual_read_error_screen()
        else:
            try:
                dense_matches = await visual.search_dense_many(
                    engine,
                    dense_queries,
                    caption=caption,
                    check_still_active=_still_active,
                )
            except VisualSearchUnavailableError:
                err_screen = visual_unavailable_screen()
            except VisualImageReadError:
                err_screen = visual_read_error_screen()
            else:
                if dense_matches is None:
                    return None, "[]"
    else:
        seen_digests: dict[str, QueryPhotoVectors] = {}
        for file_ref in file_refs:
            if not await _still_active():
                return None, "[]"
            try:
                raw = await asyncio.wait_for(photos.fetch(file_ref), timeout=30.0)
            except (*FILE_ERRORS, httpx.HTTPError, TelegramAPIError, OSError, TimeoutError):
                continue
            digest = sha256(raw).hexdigest()
            if digest in seen_digests:
                used_count += 1
                continue
            try:
                vec = await asyncio.to_thread(visual.embed_query_photo, raw)
            except VisualImageReadError:
                continue
            except VisualSearchUnavailableError:
                model_unavailable = True
                break
            seen_digests[digest] = vec
            query_vecs.append(vec)
            used_count += 1

        if model_unavailable and not query_vecs:
            err_screen = visual_unavailable_screen()
        elif not query_vecs:
            err_screen = visual_read_error_screen()

    async with engine.begin() as conn:
        pending_raw = await conn.scalar(
            text("SELECT pending_reply FROM user_accounts WHERE id=:id FOR UPDATE"),
            {"id": actor},
        )
        cur_pending = pending_raw if isinstance(pending_raw, dict) else {}
        if cur_pending.get("visual_req") != visual_req_id:
            return None, "[]"

        if err_screen is not None:
            screen = err_screen
        else:
            assert visual is not None
            if visual.is_dense:
                matches = dense_matches or []
            else:
                matches = await visual.search_similar_many(conn, query_vecs, caption=caption)
            vfilters: Filters = {"visual": "1"}
            if matches:
                vfilters["visual_ids"] = ",".join(str(m.listing_id) for m in matches)
                vfilters["visual_frames"] = ",".join(
                    f"{m.listing_id}:{m.photo_position}" for m in matches
                )
            notice = _partial_read_notice(used_count, total_sent) if used_count < total_sent else ""
            catalog = Catalog(conn, actor)
            screen = await render_list(catalog, await start(catalog, vfilters), notice=notice)

        original = json.dumps([b.action for b in screen.buttons])
        await conn.execute(
            text("""
            UPDATE user_accounts
            SET actions=CAST(:buttons AS jsonb),
                step=:step,
                pending_reply=pending_reply - 'move_target' - 'visual_req'
            WHERE id=:id
        """),
            {"buttons": original, "step": screen.step, "id": actor},
        )
    return screen, original


async def _finalize_screen(
    engine: AsyncEngine,
    actor: int,
    screen: Screen,
    original: str,
    photos: Photos | None,
    *,
    rejected: bool = False,
) -> Screen:
    if not photos:
        if screen.messages:
            adjusted = tuple(
                replace(sub, text="фото временно недоступно.\n" + sub.text, photo_ref=None)
                if sub.photo_ref
                else sub
                for sub in screen.messages
            )
            return replace(screen, messages=adjusted)
        if screen.photo_ref:
            return replace(screen, text="фото временно недоступно.\n" + screen.text, photo_ref=None)
    if photos and not rejected:
        previous_step = screen.step
        screen = await photos.render(engine, actor, screen)
        if previous_step != screen.step or original != json.dumps(
            [b.action for b in screen.buttons]
        ):
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    UPDATE user_accounts SET actions=CAST(:buttons AS jsonb),step=:new_step
                    WHERE id=:actor AND step=:step AND actions=CAST(:old AS jsonb)
                """),
                    {
                        "actor": actor,
                        "step": previous_step,
                        "new_step": screen.step,
                        "old": original,
                        "buttons": json.dumps([b.action for b in screen.buttons]),
                    },
                )
    if photos:
        await collect(photos.store, engine)
    return screen


async def begin_dispatch(
    engine: AsyncEngine,
    event: Event,
    photos: Photos | None = None,
    visual: VisualSearch | None = None,
) -> Screen | PendingVisualQuery | None:
    """выполняет быструю фазу обработки события; долгий визуальный поиск возвращает как PendingVisualQuery."""
    silent = False
    stage_ref: tuple[int, int] | None = None
    visual_query_files: tuple[str, ...] = ()
    visual_total_sent = 0
    visual_caption = ""
    visual_req_id = ""
    visual_album = ""
    original = "[]"
    screen: Screen | None = None
    rejected = event.unsupported

    async with engine.begin() as conn:
        account = await accept(conn, event)
        if account is None:
            return None
        actor, step, actions = account
        action = event.action or command(event.text, actions, step, interactive=event.interactive)
        catalog = Catalog(conn, actor)
        pending_raw = await conn.scalar(
            text("SELECT pending_reply FROM user_accounts WHERE id=:id"),
            {"id": actor},
        )
        pending = pending_raw if isinstance(pending_raw, dict) else {}

        # повторный или запоздавший кадр уже обработанного поискового альбома не создаёт черновик и вторую выдачу
        if event.album and event.album in _recent_visual_albums(pending):
            return None

        move_step_match = re.fullmatch(r"mv(?:here|desk):(\d+):(\d+)(:i(?:10|[1-9])?)?", step)
        move_target: dict[str, object] | None = None
        if (
            move_step_match
            and not event.message_id
            and isinstance(pending.get("move_target"), dict)
        ):
            candidate = pending["move_target"]
            if (
                candidate.get("chat") == event.chat
                and candidate.get("listing_id") == int(move_step_match[1])
                and candidate.get("version") == int(move_step_match[2])
                and isinstance(candidate.get("message_id"), str)
                and candidate.get("message_id")
            ):
                move_target = candidate

        in_visual_step = step in ("lcat", "lphoto")
        has_media = bool(event.files or event.unsupported or event.unsupported_count > 0)
        if in_visual_step and has_media:
            # 1) защита документов, пропусков и карт по ВСЕМ подписям группы ДО скачивания и модели
            all_captions = _collect_event_captions(event)
            combined_caption = " ".join(all_captions)
            total_sent = len(event.files) + (
                event.unsupported_count
                if event.unsupported_count > 0
                else (1 if (event.unsupported and not event.files) else 0)
            )
            if any(is_document_like(c) for c in all_captions) or (
                combined_caption and is_document_like(combined_caption)
            ):
                is_pass = bool(
                    re.search(r"пропуск|студбилет|студак", combined_caption, re.IGNORECASE)
                )
                screen = visual_doc_blocked_screen(is_pass=is_pass)
                visual_album = event.album or ""
            elif total_sent > MAX_VISUAL_QUERY_PHOTOS:
                screen = visual_too_many_photos_screen(total_sent)
                visual_album = event.album or ""
            elif not event.files:
                screen = visual_read_error_screen()
                visual_album = event.album or ""
            else:
                visual_query_files = event.files
                visual_total_sent = total_sent
                visual_caption = combined_caption
                visual_req_id = uuid4().hex
                visual_album = event.album or ""
                if visual_album:
                    updated_albums = _with_visual_album(pending, visual_album)
                    await conn.execute(
                        text("""
                        UPDATE user_accounts
                        SET pending_reply=jsonb_set(
                            jsonb_set(
                                pending_reply - 'move_target' - 'visual_album',
                                '{visual_req}',
                                CAST(:vr AS jsonb),
                                true
                            ),
                            '{visual_albums}',
                            CAST(:va AS jsonb),
                            true
                        )
                        WHERE id=:id
                    """),
                        {
                            "vr": json.dumps(visual_req_id),
                            "va": json.dumps(updated_albums),
                            "id": actor,
                        },
                    )
                else:
                    await conn.execute(
                        text("""
                        UPDATE user_accounts
                        SET pending_reply=jsonb_set(
                            pending_reply - 'move_target',
                            '{visual_req}',
                            CAST(:vr AS jsonb),
                            true
                        )
                        WHERE id=:id
                    """),
                        {"vr": json.dumps(visual_req_id), "id": actor},
                    )
        elif event.unsupported or event.unsupported_count > 0:
            rejected = True
            screen = await upload_error(
                catalog,
                step,
                "неподходящий формат. пришли фото (jpeg, png, webp, heic и др.). текущий шаг сохранён.",
            )
        elif event.files:
            intake = await receive(catalog, event, step)
            if intake.rejected:
                rejected = True
                screen = await upload_error(
                    catalog,
                    step,
                    "не удалось принять вложение. пришли до 10 фото (подпись до 140 символов).",
                )
            elif intake.draft:
                screen = (
                    lost_form_screen(intake.draft)
                    if intake.draft.kind == "lost"
                    else found_draft_screen(intake.draft)
                )
            else:
                silent = True
                stage_ref = intake.stage_ref
        else:
            screen = await route(catalog, action, step, event.text)
            if move_target and move_step_match:
                lid_str = move_step_match[1]
                clean_act, _, _ = parse_in_place(action)
                is_same_listing_action = clean_act == f"open:{lid_str}" or clean_act.startswith(
                    (f"move:{lid_str}:", f"f:mvf:{lid_str}:", f"f:mv:{lid_str}:")
                )
                is_free_text_for_move = not action and not re.fullmatch(
                    r"[№#]\s*[1-9][0-9]{0,17}", event.text.strip()
                )
                if is_same_listing_action or is_free_text_for_move:
                    screen = replace(
                        screen,
                        target_message_id=str(move_target["message_id"]),
                        target_has_photo=bool(move_target["has_photo"]),
                        in_place=screen.in_place or bool(move_target.get("in_place")),
                    )

        if not silent and not visual_query_files:
            assert screen is not None
            original = json.dumps([b.action for b in screen.buttons])
            new_move_match = re.fullmatch(
                r"mv(?:here|desk):(\d+):(\d+)(:i(?:10|[1-9])?)?", screen.step
            )
            if new_move_match and (event.message_id or screen.target_message_id):
                target_id = event.message_id or screen.target_message_id
                target_photo = (
                    event.has_photo if event.message_id else bool(screen.target_has_photo)
                )
                target_payload = json.dumps(
                    {
                        "chat": event.chat,
                        "message_id": target_id,
                        "has_photo": target_photo,
                        "listing_id": int(new_move_match[1]),
                        "version": int(new_move_match[2]),
                        "in_place": bool(new_move_match[3]) or screen.in_place,
                    }
                )
                await conn.execute(
                    text("""
                    UPDATE user_accounts
                    SET actions=CAST(:buttons AS jsonb),
                        step=:step,
                        pending_reply=jsonb_set(
                            pending_reply - 'visual_req',
                            '{move_target}',
                            CAST(:mt AS jsonb),
                            true
                        )
                    WHERE id=:id
                """),
                    {
                        "buttons": original,
                        "step": screen.step,
                        "mt": target_payload,
                        "id": actor,
                    },
                )
            elif visual_album:
                updated_albums = _with_visual_album(pending, visual_album)
                await conn.execute(
                    text("""
                    UPDATE user_accounts
                    SET actions=CAST(:buttons AS jsonb),
                        step=:step,
                        pending_reply=jsonb_set(
                            pending_reply - 'move_target' - 'visual_req' - 'visual_album',
                            '{visual_albums}',
                            CAST(:va AS jsonb),
                            true
                        )
                    WHERE id=:id
                """),
                    {
                        "buttons": original,
                        "step": screen.step,
                        "va": json.dumps(updated_albums),
                        "id": actor,
                    },
                )
            else:
                await conn.execute(
                    text("""
                    UPDATE user_accounts
                    SET actions=CAST(:buttons AS jsonb),
                        step=:step,
                        pending_reply=pending_reply - 'move_target' - 'visual_req'
                    WHERE id=:id
                """),
                    {
                        "buttons": original,
                        "step": screen.step,
                        "id": actor,
                    },
                )

    if visual_query_files:
        return PendingVisualQuery(
            actor=actor,
            file_refs=visual_query_files,
            total_sent=visual_total_sent,
            caption=visual_caption,
            visual_req_id=visual_req_id,
        )

    if silent:
        if photos and stage_ref:
            try:
                await photos.stage(engine, actor, stage_ref[0], stage_ref[1])
            except FILE_ERRORS:
                pass
        if photos:
            await collect(photos.store, engine)
        return None

    assert screen is not None
    return await _finalize_screen(engine, actor, screen, original, photos, rejected=rejected)


async def finish_visual_dispatch(
    engine: AsyncEngine,
    pending: PendingVisualQuery,
    photos: Photos | None = None,
    visual: VisualSearch | None = None,
) -> Screen | None:
    """завершает отложенный визуальный поиск, возвращая None при отмене запроса."""
    screen, original = await _run_visual_query(
        engine,
        pending.actor,
        pending.file_refs,
        pending.total_sent,
        pending.caption,
        pending.visual_req_id,
        photos,
        visual,
    )
    if screen is None:
        return None
    return await _finalize_screen(engine, pending.actor, screen, original, photos, rejected=False)


async def dispatch(
    engine: AsyncEngine,
    event: Event,
    photos: Photos | None = None,
    visual: VisualSearch | None = None,
) -> Screen | None:
    result = await begin_dispatch(engine, event, photos, visual)
    if isinstance(result, PendingVisualQuery):
        return await finish_visual_dispatch(engine, result, photos, visual)
    return result

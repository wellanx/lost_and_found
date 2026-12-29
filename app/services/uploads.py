"""привязка вложений к текущей незавершённой форме находки или поиска."""

import json
import re
from dataclasses import dataclass

from sqlalchemy import text

from app.domain.categories import CATEGORIES, campus, describe, doc_kind, is_document_like
from app.domain.events import Event
from app.domain.items import Item
from app.services.catalog import Catalog


@dataclass(frozen=True)
class Intake:
    draft: Item | None = None
    rejected: bool = False
    stage_ref: tuple[int, int] | None = None


async def receive(catalog: Catalog, event: Event, step: str) -> Intake:
    conn = catalog.conn
    params = {"actor": catalog.actor, "album": event.album}
    current = None
    if event.album:
        current = (
            await conn.execute(
                text("""
            SELECT d.id,d.title,d.place,d.stage,d.version,d.uploads,d.features,d.kind
            FROM draft_albums a
            LEFT JOIN drafts d ON d.id=a.draft_id AND d.author_id=a.author_id
            AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=d.id)
            WHERE a.author_id=:actor AND a.album=:album
        """),
                params,
            )
        ).one_or_none()
        if current is not None and current.id is None:
            return Intake()

    caption = re.sub(r"^наш[её]л[аи]?\s+", "", event.text.strip(), flags=re.IGNORECASE)
    fields = describe(caption) if caption else None
    if caption and not fields:
        return Intake(rejected=True)

    # если уже собираем альбом — проверяем подпись и категорию, чтобы фото документа не попало в альбом
    if current:
        cur_features = dict(current.features or {})
        existing_doc = is_document_like(
            str(current.title or ""),
            cur_features.get("category", ""),
            cur_features.get("kind", ""),
        )
        incoming_doc = bool(caption) and is_document_like(caption)
        if existing_doc:
            await conn.execute(
                text("DELETE FROM listing_photos WHERE draft_id=:id AND listing_id IS NULL"),
                {"id": current.id},
            )
            await conn.execute(
                text("UPDATE drafts SET uploads='{}' WHERE id=:id AND author_id=:actor"),
                {"id": current.id, "actor": catalog.actor},
            )
            if caption and current.stage == "describe":
                draft = await catalog.get_draft(current.id, current.version)
                if draft:
                    if draft.kind == "lost":
                        return Intake(await catalog.set_lost_description(draft, caption))
                    return Intake(await catalog.set_found_description(draft, caption))
            return Intake()
        if incoming_doc:
            has_own_desc = bool(current.place) or (
                current.title not in ("", "фото без описания")
                and current.title not in {c.title for c in CATEGORIES.values()}
            )
            if not has_own_desc:
                # у первого фото альбома не было своего описания -> весь альбом мог быть документом, очищаем все фото
                await conn.execute(
                    text("DELETE FROM listing_photos WHERE draft_id=:id AND listing_id IS NULL"),
                    {"id": current.id},
                )
                await conn.execute(
                    text("UPDATE drafts SET uploads='{}' WHERE id=:id AND author_id=:actor"),
                    {"id": current.id, "actor": catalog.actor},
                )
                draft = await catalog.get_draft(current.id, current.version)
                if draft:
                    if draft.kind == "lost":
                        return Intake(await catalog.set_lost_description(draft, caption))
                    return Intake(await catalog.set_found_description(draft, caption))
            # иначе (у первого фото обычная вещь вроде термоса) просто отбрасываем фото документа из альбома
            return Intake()
        uploads = list(dict.fromkeys([*current.uploads, *event.files]))
        if len(uploads) > 10:
            return Intake(rejected=True)
        await conn.execute(
            text("UPDATE drafts SET uploads=:files WHERE id=:id AND author_id=:actor"),
            {"id": current.id, "files": uploads, **params},
        )
        if fields and current.stage == "describe":
            draft = await catalog.get_draft(current.id, current.version)
            if draft:
                if draft.kind == "lost":
                    return Intake(await catalog.set_lost_description(draft, caption))
                return Intake(await catalog.set_found_description(draft, caption))
        if current.stage in ("storage", "lost_confirm") or current.kind == "lost":
            return Intake(stage_ref=(current.id, current.version))
        return Intake()

    if len(event.files) > 10:
        return Intake(rejected=True)

    # если пользователь на шаге описания (fdesc или ldesc) прислал фото — прикрепляем к этой же форме
    if m := re.fullmatch(r"(fdesc|ldesc):(\d+):(\d+)", step):
        step_kind = m[1]
        draft = await catalog.get_draft(int(m[2]), int(m[3]))
        if draft:
            doc_detected = is_document_like(
                caption or draft.title,
                draft.features.get("category", ""),
                draft.features.get("kind", ""),
            )
            if doc_detected:
                await conn.execute(
                    text("DELETE FROM listing_photos WHERE draft_id=:id AND listing_id IS NULL"),
                    {"id": draft.id},
                )
                await conn.execute(
                    text(
                        "UPDATE drafts SET uploads='{}', updated_at=now() WHERE id=:id AND author_id=:actor"
                    ),
                    {"id": draft.id, "actor": catalog.actor},
                )
                if event.album:
                    await conn.execute(
                        text(
                            "INSERT INTO draft_albums(author_id,album,draft_id) VALUES (:actor,:album,:id) "
                            "ON CONFLICT (author_id, album) DO UPDATE SET draft_id=excluded.draft_id"
                        ),
                        {**params, "id": draft.id},
                    )
                refreshed = await catalog.get_draft(draft.id, draft.version)
                if refreshed and caption:
                    if step_kind == "ldesc":
                        return Intake(await catalog.set_lost_description(refreshed, caption))
                    return Intake(await catalog.set_found_description(refreshed, caption))
                return Intake(refreshed)
            existing_uploads = await conn.scalar(
                text("SELECT uploads FROM drafts WHERE id=:id AND author_id=:actor"),
                {"id": draft.id, "actor": catalog.actor},
            )
            uploads = list(dict.fromkeys([*(existing_uploads or []), *event.files]))
            if len(uploads) > 10:
                return Intake(rejected=True)
            await conn.execute(
                text(
                    "UPDATE drafts SET uploads=:files, updated_at=now() WHERE id=:id AND author_id=:actor"
                ),
                {"id": draft.id, "actor": catalog.actor, "files": uploads},
            )
            if event.album:
                await conn.execute(
                    text(
                        "INSERT INTO draft_albums(author_id,album,draft_id) VALUES (:actor,:album,:id) "
                        "ON CONFLICT (author_id, album) DO UPDATE SET draft_id=excluded.draft_id"
                    ),
                    {**params, "id": draft.id},
                )
            refreshed = await catalog.get_draft(draft.id, draft.version)
            if refreshed and caption:
                if step_kind == "ldesc":
                    return Intake(await catalog.set_lost_description(refreshed, caption))
                return Intake(await catalog.set_found_description(refreshed, caption))
            if refreshed and step_kind == "fdesc":
                already_described = bool(refreshed.place) or (
                    refreshed.title not in ("", "фото без описания")
                    and refreshed.title not in {c.title for c in CATEGORIES.values()}
                )
                if already_described:
                    return Intake(await catalog.set_draft_step(refreshed, "storage"))
            return Intake(refreshed)

    # фото с главного экрана или любого другого шага -> создаём новую форму находки (старая очищается)
    await catalog.clear_unfinished()
    if fields and fields.features.get("category"):
        stage = "founddate"
        title = fields.title
        place = fields.room
        features = dict(fields.features)
    elif fields:
        stage = "category"
        title = fields.title
        place = fields.room
        features = dict(fields.features)
    else:
        stage = "category"
        title = "фото без описания"
        place = ""
        features = {}

    if not title and features.get("category") in CATEGORIES:
        title = CATEGORIES[features["category"]].title

    files_to_store = list(event.files)
    if is_document_like(title, features.get("category", ""), features.get("kind", "")):
        kind = doc_kind(title, features)
        features["kind"] = kind
        if site := (features.get("campus") or campus(place)):
            features["campus"] = site
        features.setdefault("category", "docs")
        title = kind
        place = ""
        files_to_store = []
        stage = "founddate"

    number = await conn.scalar(
        text("""
        INSERT INTO drafts(author_id,title,place,stage,uploads,features,kind)
        VALUES(:actor,:title,:place,:stage,:files,CAST(:features AS jsonb),'found') RETURNING id
    """),
        {
            **params,
            "title": title,
            "place": place,
            "stage": stage,
            "files": files_to_store,
            "features": json.dumps(features),
        },
    )
    assert number is not None
    if event.album:
        await conn.execute(
            text(
                "INSERT INTO draft_albums(author_id,album,draft_id) VALUES(:actor,:album,:id) "
                "ON CONFLICT (author_id, album) DO UPDATE SET draft_id=excluded.draft_id"
            ),
            {**params, "id": number},
        )
    return Intake(await catalog.get_draft(number, 1))

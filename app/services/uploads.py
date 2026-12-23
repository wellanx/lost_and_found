"""привязка вложений к личному черновику внутри транзакции входящего события."""

import json
import re
from dataclasses import dataclass

from sqlalchemy import text

from app.domain.categories import PRIVATE, describe, next_stage, protected
from app.domain.events import Event
from app.domain.items import Item
from app.domain.photos import allowed
from app.services.catalog import Catalog


@dataclass(frozen=True)
class Intake:
    draft: Item | None = None
    rejected: bool = False


async def receive(catalog: Catalog, event: Event, step: str) -> Intake:
    conn = catalog.conn
    params = {"actor": catalog.actor, "album": event.album}
    current = None
    if event.album:
        current = (
            await conn.execute(
                text("""
            SELECT d.id,d.stage,d.version,d.uploads,d.features FROM draft_albums a
            LEFT JOIN drafts d ON d.id=a.draft_id AND d.author_id=a.author_id
            AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=d.id)
            WHERE a.author_id=:actor AND a.album=:album
        """),
                params,
            )
        ).one_or_none()
        if current is not None and (
            current.id is None or current.features.get("category") in PRIVATE
        ):
            return Intake()

    caption = re.sub(r"^наш[её]л[аи]?\s+", "", event.text.strip(), flags=re.IGNORECASE)
    fields = describe(caption) if caption else None
    if fields and protected(fields.features):
        # опасная подпись относится ко всему альбому, в том числе к уже готовым копиям
        if current:
            return Intake(
                await catalog.move_draft(current.id, current.version, "storage", value=caption)
            )
        if event.album:
            await conn.execute(
                text("INSERT INTO draft_albums(author_id,album) VALUES (:actor,:album)"), params
            )
        if step.startswith("replace:"):
            _, number, version = step.split(":")
            return Intake(
                await catalog.move_draft(int(number), int(version), "storage", value=caption)
            )
        return Intake(await catalog.draft(caption))
    if (
        not current
        and not re.match(r"^наш[её]л[аи]?\s+", event.text.strip(), re.IGNORECASE)
        and (
            match := re.fullmatch(
                r"(?:kind|campus|storage|attributes|preview|choose|category):(\d+):(\d+)", step
            )
        )
    ):
        active = await catalog.get_draft(int(match[1]), int(match[2]))
        if active and active.features.get("category") in PRIVATE:
            if event.album:
                await conn.execute(
                    text("INSERT INTO draft_albums(author_id,album) VALUES (:actor,:album)"), params
                )
            return Intake(active)

    if caption and not fields:
        if event.album:
            if current:
                await conn.execute(
                    text("""
                    UPDATE drafts SET uploads='{}', version=version+1, updated_at=now(),
                    stage=CASE WHEN stage IN ('intent','caption') THEN 'caption' ELSE stage END
                    WHERE id=:id AND author_id=:actor
                """),
                    {**params, "id": current.id},
                )
                await conn.execute(
                    text("""
                    UPDATE draft_albums SET draft_id=NULL WHERE author_id=:actor AND album=:album
                """),
                    params,
                )
            else:
                await conn.execute(
                    text("""
                    INSERT INTO draft_albums(author_id,album) VALUES(:actor,:album)
                """),
                    params,
                )
        return Intake(rejected=True)

    if step.startswith("replace:") and not current:
        _, number, version = step.split(":")
        draft = await catalog.get_draft(int(number), int(version))
        if not draft or not allowed(draft) or draft.stage != "preview" or len(event.files) > 10:
            return Intake(rejected=True)
        await conn.execute(
            text("UPDATE draft_albums SET draft_id=NULL WHERE draft_id=:id AND author_id=:actor"),
            {**params, "id": draft.id},
        )
        await conn.execute(
            text("""
            UPDATE drafts SET uploads=:files,version=version+1,updated_at=now()
            WHERE id=:id AND author_id=:actor AND version=:version
        """),
            {**params, "id": draft.id, "version": draft.version, "files": list(event.files)},
        )
        if event.album:
            await conn.execute(
                text(
                    "INSERT INTO draft_albums(author_id,album,draft_id) VALUES (:actor,:album,:id)"
                ),
                {**params, "id": draft.id},
            )
        return Intake(await catalog.get_draft(draft.id, draft.version + 1))

    if current:
        uploads = list(dict.fromkeys([*current.uploads, *event.files]))
        if len(uploads) > 10:
            return Intake(rejected=True)
        await conn.execute(
            text("UPDATE drafts SET uploads=:files WHERE id=:id AND author_id=:actor"),
            {"id": current.id, "files": uploads, **params},
        )
        if fields and current.stage in ("intent", "caption"):
            return Intake(
                await catalog.move_draft(current.id, current.version, "storage", value=caption)
            )
        if current.stage == "preview" and uploads != current.uploads:
            await conn.execute(
                text("UPDATE drafts SET version=version+1 WHERE id=:id"), {"id": current.id}
            )
            return Intake(await catalog.get_draft(current.id, current.version + 1))
        # остальные части альбома не меняют кнопки и не создают новые экраны
        return Intake()

    if len(event.files) > 10:
        return Intake(rejected=True)
    stage = (
        next_stage(fields.features) if fields else ("caption" if step == "describe" else "intent")
    )
    title, place = (fields.title, fields.room) if fields else ("фото без описания", "")
    number = await conn.scalar(
        text("""
        INSERT INTO drafts(author_id,title,place,stage,uploads,features)
        VALUES(:actor,:title,:place,:stage,:files,CAST(:features AS jsonb)) RETURNING id
    """),
        {
            **params,
            "title": title,
            "place": place,
            "stage": stage,
            "files": list(event.files),
            "features": json.dumps(fields.features if fields else {}),
        },
    )
    assert number is not None
    if event.album:
        await conn.execute(
            text("""
            INSERT INTO draft_albums(author_id,album,draft_id) VALUES(:actor,:album,:id)
        """),
            {**params, "id": number},
        )
    return Intake(await catalog.get_draft(number, 1))


async def split_album(catalog: Catalog, number: int, version: int) -> int:
    params = {"id": number, "actor": catalog.actor, "version": version}
    files = await catalog.conn.scalar(
        text("""
        SELECT uploads FROM drafts WHERE id=:id AND author_id=:actor AND version=:version
        AND NOT EXISTS (SELECT 1 FROM listings WHERE draft_id=:id) FOR UPDATE
    """),
        params,
    )
    if not files or len(files) < 2:
        return 0
    await catalog.conn.execute(
        text("""
        UPDATE drafts SET uploads=uploads[1:1],version=version+1,updated_at=now()
        WHERE id=:id AND author_id=:actor AND version=:version
    """),
        params,
    )
    await catalog.conn.execute(
        text("""
        UPDATE draft_albums SET draft_id=NULL WHERE draft_id=:id AND author_id=:actor
    """),
        params,
    )
    await catalog.conn.execute(
        text("""
        INSERT INTO drafts(author_id,title,place,stage,uploads)
        VALUES(:actor,:title,'','caption',:files)
    """),
        [
            {"actor": catalog.actor, "title": f"фото {i} без описания", "files": [file]}
            for i, file in enumerate(files[1:], 2)
        ],
    )
    return len(files)

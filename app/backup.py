"""логическое резервное копирование и восстановление бд и фотографий для проверки и отката."""

import argparse
import asyncio
import base64
import json
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.settings import Settings
from app.domain.photos import Photo
from app.infrastructure.photos import S3
from app.services.photos import Store

# порядок таблиц учитывает зависимости внешних ключей
BACKUP_TABLES: tuple[tuple[str, str | None], ...] = (
    ("users", "id"),
    ("user_accounts", "id"),
    ("storage_points", "id"),
    ("system_flags", None),
    ("bot_heartbeats", None),
    ("account_settings", None),
    ("drafts", "id"),
    ("draft_albums", None),
    ("listings", "id"),
    ("listing_history", None),
    ("outbox", "id"),
    ("listing_photos", None),
    ("photo_embeddings", None),
    ("photo_region_embeddings", None),
    ("photo_dense_indexes", None),
    ("photo_cleanup", None),
    ("catalog_views", None),
    ("catalog_seen_state", None),
    ("catalog_seen_items", None),
    ("favorites", None),
    ("subscriptions", "id"),
    ("matches", "id"),
    ("claims", "id"),
    ("claim_waitlist", None),
    ("conversations", "id"),
    ("messages", "id"),
    ("meetings", "id"),
    ("user_blocks", None),
    ("listing_signals", "id"),
    ("listing_movements", "id"),
    ("reports", "id"),
    ("moderation_log", "id"),
    ("duplicate_candidates", "id"),
    ("notifications", "id"),
    ("channel_posts", "id"),
    ("reminders_sent", None),
)


def _encode(val: Any) -> Any:
    if isinstance(val, datetime):
        return {"__dt__": val.isoformat()}
    if isinstance(val, date):
        return {"__d__": val.isoformat()}
    if isinstance(val, (bytes, bytearray, memoryview)):
        return {"__b64__": base64.b64encode(bytes(val)).decode("ascii")}
    return val


def _decode(val: Any) -> Any:
    if isinstance(val, dict):
        if "__dt__" in val and len(val) == 1:
            return datetime.fromisoformat(val["__dt__"])
        if "__d__" in val and len(val) == 1:
            return date.fromisoformat(val["__d__"])
        if "__b64__" in val and len(val) == 1:
            return base64.b64decode(val["__b64__"])
    return val


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _read_bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


async def export_snapshot(
    engine: AsyncEngine, store: Store | None, output_dir: Path
) -> dict[str, int]:
    """создаёт снимок таблиц и проверенных фото с контрольными суммами."""
    photos_dir = output_dir / "photos"
    counts: dict[str, int] = {}
    photo_rows: list[tuple[str, str, str]] = []

    async with engine.connect() as conn:
        for table, _seq in BACKUP_TABLES:
            rows = (await conn.execute(text(f"SELECT * FROM {table}"))).mappings().all()
            encoded = [{k: _encode(v) for k, v in r.items()} for r in rows]
            await asyncio.to_thread(_write_json, output_dir / f"{table}.json", encoded)
            counts[table] = len(encoded)
            if table == "listing_photos":
                for r in rows:
                    photo_rows.append(
                        (str(r["object_key"]), str(r["digest"]), str(r["thumb_digest"]))
                    )

    exported_photos = 0
    if store is not None:
        for key, digest, thumb_digest in photo_rows:
            full = await store.get(key, False, digest)
            thumb = await store.get(key, True, thumb_digest)
            await asyncio.to_thread(_write_bytes, photos_dir / f"{key}_full.jpg", full)
            await asyncio.to_thread(_write_bytes, photos_dir / f"{key}_thumb.jpg", thumb)
            exported_photos += 1
    counts["photos_files"] = exported_photos
    await asyncio.to_thread(_write_json, output_dir / "manifest.json", {"counts": counts})
    return counts


async def restore_snapshot(
    engine: AsyncEngine,
    store: Store | None,
    snapshot_dir: Path,
    *,
    allow_non_test: bool = False,
) -> dict[str, int]:
    """восстанавливает снимок в чистую базу и хранилище с проверкой контрольных сумм."""
    db_name = make_url(str(engine.url)).database or ""
    if not allow_non_test and not db_name.endswith("_test"):
        raise ValueError("восстановление в рабочую базу требует явного флага --allow-non-test")

    counts: dict[str, int] = {}
    photos_dir = snapshot_dir / "photos"

    async with engine.begin() as conn:
        for table, _ in reversed(BACKUP_TABLES):
            await conn.execute(text(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE"))
        for table, seq_col in BACKUP_TABLES:
            raw_rows: list[dict[str, Any]] | None = await asyncio.to_thread(
                _read_json, snapshot_dir / f"{table}.json"
            )
            if raw_rows is None:
                continue
            if not raw_rows:
                counts[table] = 0
                continue
            jsonb_cols = set(
                (
                    await conn.scalars(
                        text("""
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema='public' AND table_name=:t AND data_type='jsonb'
                """),
                        {"t": table},
                    )
                ).all()
            )
            cols = list(raw_rows[0].keys())
            col_list = ", ".join(cols)
            placeholders = ", ".join(
                f"CAST(:{c} AS jsonb)" if c in jsonb_cols else f":{c}" for c in cols
            )
            override = " OVERRIDING SYSTEM VALUE" if seq_col else ""
            stmt = text(f"INSERT INTO {table} ({col_list}){override} VALUES ({placeholders})")
            for row in raw_rows:
                params: dict[str, Any] = {}
                for c in cols:
                    val = _decode(row[c])
                    if c in jsonb_cols:
                        val = json.dumps(val, ensure_ascii=False)
                    params[c] = val
                await conn.execute(stmt, params)
            if seq_col:
                await conn.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence('{table}', '{seq_col}'), "
                        f"COALESCE((SELECT max({seq_col}) FROM {table}), 1), true)"
                    )
                )
            counts[table] = len(raw_rows)

    restored_photos = 0
    photo_meta: list[dict[str, Any]] | None = (
        await asyncio.to_thread(_read_json, snapshot_dir / "listing_photos.json")
        if store is not None
        else None
    )
    if store is not None and photo_meta:
        for row in photo_meta:
            key = str(row["object_key"])
            full_bytes = await asyncio.to_thread(_read_bytes, photos_dir / f"{key}_full.jpg")
            thumb_bytes = await asyncio.to_thread(_read_bytes, photos_dir / f"{key}_thumb.jpg")
            if full_bytes is None or thumb_bytes is None:
                continue
            if sha256(full_bytes).hexdigest() != str(row["digest"]) or sha256(
                thumb_bytes
            ).hexdigest() != str(row["thumb_digest"]):
                raise ValueError(f"контрольная сумма фото {key} не совпала")
            await store.put(key, Photo(full=full_bytes, thumb=thumb_bytes))
            restored_photos += 1
    counts["photos_files"] = restored_photos
    return counts


async def _run_cli(args: argparse.Namespace) -> None:
    settings = Settings()
    engine = create_async_engine(
        settings.database(testing=args.test), pool_pre_ping=True, hide_parameters=True
    )
    store = S3(settings) if settings.s3_endpoint else None
    try:
        if args.cmd == "backup":
            counts = await export_snapshot(engine, store, Path(args.dir))
        else:
            counts = await restore_snapshot(
                engine, store, Path(args.dir), allow_non_test=args.allow_non_test
            )
        print(json.dumps(counts, ensure_ascii=False, indent=2))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="резервное копирование и восстановление")
    parser.add_argument("--test", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_b = sub.add_parser("backup")
    p_b.add_argument("dir")
    p_r = sub.add_parser("restore")
    p_r.add_argument("dir")
    p_r.add_argument("--allow-non-test", action="store_true")
    asyncio.run(_run_cli(parser.parse_args()))

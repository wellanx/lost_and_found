"""мониторинг состояния, флаги экстренной остановки и аварийное скрытие вложений."""

import shutil
import time
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.storage import MOSCOW

VALID_FLAGS = ("pause_publications", "pause_notifications")
VALID_SERVICES = ("telegram", "time", "worker", "api")


@dataclass(frozen=True)
class HealthReport:
    overall: str
    db_ok: bool
    db_latency_ms: float
    outbox_pending: int
    oldest_outbox_age_sec: float | None
    notifications_pending: int
    notifications_failed: int
    notifications_unknown: int
    oldest_notif_age_sec: float | None
    photo_cleanup_pending: int
    disk_free_gb: float
    disk_used_pct: float
    flags: dict[str, bool]
    heartbeats: dict[str, dict[str, object]]

    def to_dict(self) -> dict[str, object]:
        return {
            "overall": self.overall,
            "db_ok": self.db_ok,
            "db_latency_ms": round(self.db_latency_ms, 2),
            "outbox_pending": self.outbox_pending,
            "oldest_outbox_age_sec": self.oldest_outbox_age_sec,
            "notifications_pending": self.notifications_pending,
            "notifications_failed": self.notifications_failed,
            "notifications_unknown": self.notifications_unknown,
            "oldest_notif_age_sec": self.oldest_notif_age_sec,
            "photo_cleanup_pending": self.photo_cleanup_pending,
            "disk_free_gb": round(self.disk_free_gb, 2),
            "disk_used_pct": round(self.disk_used_pct, 1),
            "flags": self.flags,
            "heartbeats": self.heartbeats,
        }


async def is_flag_enabled(conn: AsyncConnection, key: str) -> bool:
    if not await conn.scalar(text("SELECT to_regclass('public.system_flags') IS NOT NULL")):
        return False
    return bool(
        await conn.scalar(text("SELECT enabled FROM system_flags WHERE key=:k"), {"k": key})
    )


async def set_flag(conn: AsyncConnection, key: str, enabled: bool, reason: str = "") -> bool:
    if key not in VALID_FLAGS:
        return False
    await conn.execute(
        text("""
        INSERT INTO system_flags(key, enabled, reason, updated_at)
        VALUES (:k, :e, :r, now())
        ON CONFLICT (key) DO UPDATE SET enabled=excluded.enabled, reason=excluded.reason, updated_at=now()
    """),
        {"k": key, "e": enabled, "r": reason.strip()[:200]},
    )
    return True


async def record_heartbeat(
    conn: AsyncConnection, service: str, *, status: str = "ok", last_error: str = ""
) -> None:
    if service not in VALID_SERVICES:
        return
    if not await conn.scalar(text("SELECT to_regclass('public.bot_heartbeats') IS NOT NULL")):
        return
    await conn.execute(
        text("""
        INSERT INTO bot_heartbeats(service, status, last_seen_at, last_error)
        VALUES (:s, :st, now(), :err)
        ON CONFLICT (service) DO UPDATE SET
            status=excluded.status, last_seen_at=now(), last_error=excluded.last_error
    """),
        {"s": service, "st": status, "err": last_error[:120]},
    )


async def emergency_hide_photo(conn: AsyncConnection, object_key: str) -> bool:
    """мгновенно убирает вложение из обеих платформ и ставит объект в очередь очистки s3."""
    lid = await conn.scalar(
        text("DELETE FROM listing_photos WHERE object_key=:k RETURNING listing_id"),
        {"k": object_key},
    )
    if lid is None:
        return False
    await conn.execute(
        text("UPDATE listings SET version=version+1 WHERE id=:id"),
        {"id": int(lid)},
    )
    return True


async def emergency_hide_listing(conn: AsyncConnection, listing_id: int) -> bool:
    ok = await conn.scalar(
        text("""
        UPDATE listings SET status='hidden', version=version+1
        WHERE id=:id AND status <> 'deleted' RETURNING true
    """),
        {"id": listing_id},
    )
    if not ok:
        return False
    await conn.execute(
        text("""
        UPDATE notifications SET status='cancelled'
        WHERE listing_id=:id AND status IN ('pending','deferred')
    """),
        {"id": listing_id},
    )
    return True


async def collect_health(
    conn: AsyncConnection,
    *,
    disk_path: str = ".",
    now: datetime | None = None,
    stale_after_sec: int = 120,
) -> HealthReport:
    now_ts = (now or datetime.now(MOSCOW)).astimezone(MOSCOW)
    t0 = time.perf_counter()
    await conn.scalar(text("SELECT 1"))
    latency_ms = (time.perf_counter() - t0) * 1000.0

    q = (
        await conn.execute(
            text("""
        SELECT
            (SELECT count(*) FROM outbox WHERE processed_at IS NULL) AS outbox_pending,
            (SELECT EXTRACT(EPOCH FROM (:now - min(created_at)))
             FROM outbox WHERE processed_at IS NULL) AS oldest_outbox,
            (SELECT count(*) FROM notifications WHERE status='pending') AS notif_pending,
            (SELECT count(*) FROM notifications WHERE status='failed') AS notif_failed,
            (SELECT count(*) FROM notifications WHERE status='unknown') AS notif_unknown,
            (SELECT EXTRACT(EPOCH FROM (:now - min(created_at)))
             FROM notifications WHERE status='pending') AS oldest_notif,
            (SELECT count(*) FROM photo_cleanup) AS photo_cleanup
    """),
            {"now": now_ts},
        )
    ).one()

    flags: dict[str, bool] = {}
    for row in (await conn.execute(text("SELECT key, enabled FROM system_flags"))).all():
        flags[str(row.key)] = bool(row.enabled)

    heartbeats: dict[str, dict[str, object]] = {}
    degraded = False
    for row in (
        await conn.execute(
            text("SELECT service, status, last_seen_at, last_error FROM bot_heartbeats")
        )
    ).all():
        age = max(0.0, (now_ts - row.last_seen_at.astimezone(MOSCOW)).total_seconds())
        stale = age > stale_after_sec
        if stale or row.status != "ok":
            degraded = True
        heartbeats[str(row.service)] = {
            "status": "stale" if stale else str(row.status),
            "age_sec": round(age, 1),
            "last_error": str(row.last_error),
        }

    usage = shutil.disk_usage(disk_path)
    free_gb = usage.free / (1024**3)
    used_pct = (usage.used / usage.total) * 100.0 if usage.total else 0.0
    if free_gb < 1.0 or used_pct >= 95.0 or int(q.notif_failed) > 0:
        degraded = True
    if any(flags.values()):
        degraded = True

    return HealthReport(
        overall="degraded" if degraded else "ok",
        db_ok=True,
        db_latency_ms=latency_ms,
        outbox_pending=int(q.outbox_pending),
        oldest_outbox_age_sec=round(float(q.oldest_outbox), 1)
        if q.oldest_outbox is not None
        else None,
        notifications_pending=int(q.notif_pending),
        notifications_failed=int(q.notif_failed),
        notifications_unknown=int(q.notif_unknown),
        oldest_notif_age_sec=round(float(q.oldest_notif), 1)
        if q.oldest_notif is not None
        else None,
        photo_cleanup_pending=int(q.photo_cleanup),
        disk_free_gb=free_gb,
        disk_used_pct=used_pct,
        flags=flags,
        heartbeats=heartbeats,
    )

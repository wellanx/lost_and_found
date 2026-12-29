"""справочник точек приёма и выдачи цу, памятки по кампусам и история перемещений."""

from dataclasses import dataclass
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

REGISTRY_URL = (
    "https://docs.google.com/spreadsheets/d/1GXL0aE8BbhFjfD_-ZfUxLCcCK0j-00PqrPkzXAA8U7I/edit"
)
MAYAK_URL = "https://time.cu.ru/tsentralnyy-universitet/messages/@mayak_support"
BOOKS_URL = "https://l.cu.ru/booktime"
MOS_CARD_URL = "https://note.cu.ru/at/8d827801-27b3-4fc8-a1d4-118dcbb6fc72"
PASS_FAQ_URL = "https://note.cu.ru/at/94584a63-473f-4c09-8c60-9288f5e55314"


@dataclass(frozen=True)
class StoragePoint:
    id: int
    code: str
    campus: str
    title: str
    purpose: str
    categories: list[str]
    landmark: str
    hours: str
    source: str
    verified_at: date
    active: bool
    confirmed_for_pilot: bool


async def list_points(
    conn: AsyncConnection,
    *,
    campus: str | None = None,
    purpose: str | None = None,
    only_active: bool = True,
    only_confirmed: bool = False,
) -> list[StoragePoint]:
    clauses = ["1=1"]
    params: dict[str, object] = {}
    if campus:
        clauses.append("campus = :campus")
        params["campus"] = campus
    if purpose:
        clauses.append("purpose = :purpose")
        params["purpose"] = purpose
    if only_active:
        clauses.append("active = true")
    if only_confirmed:
        clauses.append("confirmed_for_pilot = true")
    where = " AND ".join(clauses)
    rows = await conn.execute(
        text(f"""
        SELECT id, code, campus, title, purpose, categories, landmark, hours,
               source, verified_at, active, confirmed_for_pilot
        FROM storage_points WHERE {where} ORDER BY id
    """),
        params,
    )
    return [StoragePoint(**r) for r in rows.mappings()]


async def get_point(conn: AsyncConnection, code: str) -> StoragePoint | None:
    row = (
        (
            await conn.execute(
                text("""
        SELECT id, code, campus, title, purpose, categories, landmark, hours,
               source, verified_at, active, confirmed_for_pilot
        FROM storage_points WHERE code = :code
    """),
                {"code": code},
            )
        )
        .mappings()
        .one_or_none()
    )
    return StoragePoint(**row) if row else None


async def update_point(
    conn: AsyncConnection,
    *,
    moderator_id: int,
    code: str,
    active: bool | None = None,
    confirmed_for_pilot: bool | None = None,
    landmark: str | None = None,
    hours: str | None = None,
    source: str | None = None,
    verified_at: date | None = None,
) -> StoragePoint | None:
    """обновление справочника администратором без изменения кода."""
    role = await conn.scalar(
        text("""
        SELECT u.role FROM user_accounts a JOIN users u ON u.id=a.user_id WHERE a.id=:id
    """),
        {"id": moderator_id},
    )
    if role != "admin":
        return None
    current = await get_point(conn, code)
    if not current:
        return None
    row = (
        (
            await conn.execute(
                text("""
        UPDATE storage_points
        SET active = COALESCE(:active, active),
            confirmed_for_pilot = COALESCE(:confirmed, confirmed_for_pilot),
            landmark = COALESCE(:landmark, landmark),
            hours = COALESCE(:hours, hours),
            source = COALESCE(:source, source),
            verified_at = COALESCE(:verified, verified_at),
            updated_at = now()
        WHERE code = :code
        RETURNING id, code, campus, title, purpose, categories, landmark, hours,
                  source, verified_at, active, confirmed_for_pilot
    """),
                {
                    "code": code,
                    "active": active,
                    "confirmed": confirmed_for_pilot,
                    "landmark": landmark,
                    "hours": hours,
                    "source": source,
                    "verified": verified_at,
                },
            )
        )
        .mappings()
        .one()
    )
    await conn.execute(
        text("""
        INSERT INTO moderation_log(moderator_id, action, target_id, note)
        VALUES (:mod, 'update_point', :tid, :note)
    """),
        {"mod": moderator_id, "tid": int(row["id"]), "note": f"{code} active={row['active']}"},
    )
    return StoragePoint(**row)


async def record_movement(
    conn: AsyncConnection,
    *,
    listing_id: int,
    actor_id: int,
    point_code: str | None = None,
    note: str = "",
) -> None:
    await conn.execute(
        text("""
        INSERT INTO listing_movements(listing_id, point_code, actor_id, note)
        VALUES (:lid, :code, :actor, :note)
    """),
        {"lid": listing_id, "code": point_code, "actor": actor_id, "note": note[:200]},
    )


async def listing_movement_history(
    conn: AsyncConnection, listing_id: int
) -> list[dict[str, object]]:
    rows = await conn.execute(
        text("""
        SELECT m.id, m.point_code, m.note, m.moved_at,
               p.title AS point_title, p.active AS point_active
        FROM listing_movements m
        LEFT JOIN storage_points p ON p.code = m.point_code
        WHERE m.listing_id = :lid
        ORDER BY m.id ASC
    """),
        {"lid": listing_id},
    )
    return [dict(r) for r in rows.mappings()]


def format_mayak_template(item_desc: str, place: str = "", day_text: str = "") -> str:
    """короткий шаблон для копирования в «маяк» без контактов и скрытых примет."""
    parts = [p for p in (day_text, item_desc, place) if p]
    summary = " ".join(parts) if parts else "потерянную вещь"
    return (
        f"путь в «маяке» · кампус → потерял/нашел вещь\n"
        f"в time открой {MAYAK_URL} или отправь @mayak_support команду /mayak.\n\n"
        f"текст для копирования:\n"
        f"«ищу {summary}. в реестре цу не нашёл. подскажите, куда могли передать вещь?»\n"
        "бот не отправляет обращение автоматически и не добавляет личные контакты."
    )

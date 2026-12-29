"""утилита дежурного: статус, аварийная остановка, скрытие фото и очередь ошибок."""

import argparse
import asyncio
import json

from sqlalchemy.ext.asyncio import create_async_engine

from app.core.settings import Settings
from app.services.moderation import set_role
from app.services.notifications import failed_deliveries
from app.services.ops import (
    collect_health,
    emergency_hide_listing,
    emergency_hide_photo,
    set_flag,
)


async def run_cli(args: argparse.Namespace) -> int:
    settings = Settings()
    engine = create_async_engine(
        settings.database(testing=args.test), pool_pre_ping=True, hide_parameters=True
    )
    try:
        async with engine.begin() as conn:
            if args.cmd == "status":
                report = await collect_health(conn)
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            elif args.cmd == "pause-publications":
                await set_flag(conn, "pause_publications", True, args.reason or "")
                print("публикации приостановлены.")
            elif args.cmd == "resume-publications":
                await set_flag(conn, "pause_publications", False, "")
                print("публикации возобновлены.")
            elif args.cmd == "pause-notifications":
                await set_flag(conn, "pause_notifications", True, args.reason or "")
                print("рассылка приостановлена.")
            elif args.cmd == "resume-notifications":
                await set_flag(conn, "pause_notifications", False, "")
                print("рассылка возобновлена.")
            elif args.cmd == "hide-listing":
                ok = await emergency_hide_listing(conn, args.id)
                print("скрыто." if ok else "не найдено.")
                return 0 if ok else 1
            elif args.cmd == "hide-photo":
                ok = await emergency_hide_photo(conn, args.key)
                print("фото убрано и поставлено на удаление." if ok else "ключ не найден.")
                return 0 if ok else 1
            elif args.cmd == "failed-queue":
                rows = await failed_deliveries(conn)
                print(json.dumps(rows, ensure_ascii=False, default=str, indent=2))
            elif args.cmd == "grant-role":
                ok = await set_role(
                    conn,
                    admin_account_id=None,
                    target_account_id=args.account_id,
                    new_role=args.role,
                    allow_bootstrap=True,
                )
                print("роль выдана." if ok else "ошибка выдачи роли.")
                return 0 if ok else 1
        return 0
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="управление сервисом «потеряшки цу»")
    parser.add_argument("--test", action="store_true", help="использовать TEST_DATABASE_URL")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p_pub = sub.add_parser("pause-publications")
    p_pub.add_argument("--reason", default="")
    sub.add_parser("resume-publications")
    p_not = sub.add_parser("pause-notifications")
    p_not.add_argument("--reason", default="")
    sub.add_parser("resume-notifications")
    p_hl = sub.add_parser("hide-listing")
    p_hl.add_argument("id", type=int)
    p_hp = sub.add_parser("hide-photo")
    p_hp.add_argument("key")
    sub.add_parser("failed-queue")
    p_gr = sub.add_parser("grant-role")
    p_gr.add_argument("account_id", type=int)
    p_gr.add_argument("role", choices=("user", "staff", "moderator", "admin"))
    raise SystemExit(asyncio.run(run_cli(parser.parse_args())))


if __name__ == "__main__":
    main()

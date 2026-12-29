"""справочник цу, особые случаи, подача жалоб и панель модерации."""

from sqlalchemy import text

from app.dialogs.lost import pass_lost_screen
from app.dialogs.menu import HOME
from app.domain.events import Button, Screen
from app.services.catalog import Catalog
from app.services.guide import (
    BOOKS_URL,
    MAYAK_URL,
    MOS_CARD_URL,
    REGISTRY_URL,
    format_mayak_template,
    list_points,
)
from app.services.moderation import (
    REPORT_REASONS,
    account_role,
    create_report,
    dismiss_report,
    moderate_account,
    moderate_listing,
    open_reports,
    report_context,
    resolve_duplicate,
)

DATA_PRIVACY_TEXT = (
    "как используются данные\n"
    "в общем каталоге видны только описание вещи, место находки, статус и фото.\n"
    "аккаунт и переписка в анонимном чате закрыты для других пользователей.\n"
    "не присылай фото паспортов, карт и пропусков и не пиши их номера."
)

HELP_TEXT = (
    "помощь · потеряшки цу\n"
    "• нашёл — 4 шага: категория → дата → описание/фото → где вещь сейчас.\n"
    "• ищу — категория → примерная дата (отсекает старые посты) → свежие находки или пост «ищу».\n"
    "• все потеряшки — общий список для time и telegram, поиск по слову или №.\n"
    "• в любой момент напиши «меню», чтобы вернуться на главный экран."
)


async def _campus_guide_text(catalog: Catalog, campus: str) -> str:
    points = await list_points(catalog.conn, campus=campus, only_active=True)
    titles = {
        "dukat": "дукат · ул. гашека, 7/1",
        "ct": "центральный телеграф · ул. тверская, 7",
        "hotel": "кампус-отели цу",
    }
    lines = [titles.get(campus, "справочник цу")]
    for p in points:
        status_note = "" if p.confirmed_for_pilot else " (уточни актуальность в «маяке»)"
        hours_note = f" · часы: {p.hours}" if p.hours else ""
        lines.append(f"• {p.title}: {p.landmark}{hours_note}{status_note}")
        lines.append(f"  источник: {p.source}, проверено {p.verified_at.strftime('%d.%m.%Y')}")
    if campus == "dukat":
        lines.append(
            "еда, напитки, полотенца и предметы гигиены хранению не подлежат "
            "(пустые бутылки и термосы можно искать в реестре)."
        )
        lines.append(f"реестр цу · {REGISTRY_URL}")
    elif campus == "ct":
        lines.append(
            "единая комната находок цт и общий с дукатом реестр не подтверждены — "
            "спроси на ресепшене у своего входа или напиши в «маяк»."
        )
    elif campus == "hotel":
        lines.append(
            "холодильники проверяют по понедельникам (морозилки — первый понедельник месяца); "
            "продукты без маркировки или с истёкшим сроком выбрасывают с тарой."
        )
    lines.append(f"«маяк» · {MAYAK_URL} (или @mayak_support /mayak в time)")
    return "\n".join(lines)


def guide_home_screen() -> Screen:
    return Screen(
        "где забрать или куда отнести вещь в цу? выбери площадку или особый случай.",
        (
            Button("дукат", "g:campus:dukat"),
            Button("центральный телеграф", "g:campus:ct", "цт"),
            Button("кампус-отель", "g:campus:hotel"),
            Button("спортзал и библиотека", "g:special:gym_lib", "зал / библ."),
            Button("пропуск и карты", "g:special:docs", "пропуск / карты"),
            Button("реестр цу и «маяк»", "g:special:mayak", "реестр / маяк"),
            Button("помощь", "g:help"),
            Button("как используются данные", "g:privacy", "о данных"),
            HOME,
        ),
        "guide",
    )


async def guide_route(catalog: Catalog, action: str, step: str, value: str) -> Screen | None:
    conn = catalog.conn
    actor = catalog.actor

    # прямые текстовые команды справки
    low = value.strip().casefold().replace("ё", "е")
    if not action and low in (
        "где потеряшки?",
        "где потеряшки",
        "где забрать вещь",
        "где забрать",
        "справочник",
    ):
        return guide_home_screen()
    if not action and low in ("помощь", "/help"):
        return Screen(
            HELP_TEXT, (Button("где забрать вещь", "g:home", "справочник"), HOME), "guide"
        )
    if not action and low in ("как используются данные", "приватность"):
        return Screen(DATA_PRIVACY_TEXT, (Button("мои вещи", "mine"), HOME), "guide")

    # обработка справочника g:...
    if action.startswith("g:"):
        parts = action.split(":")
        op = parts[1]
        if op == "home":
            return guide_home_screen()
        if op == "help":
            return Screen(HELP_TEXT, (Button("справочник цу", "g:home"), HOME), "guide")
        if op == "privacy":
            return Screen(DATA_PRIVACY_TEXT, (Button("мои вещи", "mine"), HOME), "guide")
        if op == "campus" and len(parts) >= 3 and parts[2] in ("dukat", "ct", "hotel"):
            text_body = await _campus_guide_text(catalog, parts[2])
            return Screen(
                text_body,
                (
                    Button("другой кампус", "g:home"),
                    Button("шаблон в «маяк»", "g:special:mayak", "в «маяк»"),
                    HOME,
                ),
                "guide",
            )
        if op == "books":
            return Screen(
                f"забытые книги в библиотеке дуката (F301)\n"
                f"подоконник за мониторами в тихом зале F301.\n"
                f"список книг · {BOOKS_URL}\n"
                "если чужие вещи занимают место в библиотеке, обратись к библиотекарю или на library@cu.ru.",
                (Button("справочник цу", "g:home"), HOME),
                "guide",
            )
        if op == "hotel":
            text_body = await _campus_guide_text(catalog, "hotel")
            return Screen(text_body, (Button("справочник цу", "g:home"), HOME), "guide")
        if op == "special" and len(parts) >= 3:
            sub = parts[2]
            if sub == "gym_lib":
                return Screen(
                    "спортзал дуката:\n"
                    "• сначала спроси у администратора зала. после закрытия проверь реестр и уточни в «маяке».\n"
                    "• полотенца и предметы гигиены не хранятся.\n\n"
                    "библиотека дуката:\n"
                    f"• подборка забытых книг — тихий зал F301, подоконник за мониторами ({BOOKS_URL}).\n"
                    "• если вещи занимают стол, обратись к библиотекарю или на library@cu.ru.",
                    (Button("справочник цу", "g:home"), HOME),
                    "guide",
                )
            if sub == "docs":
                return Screen(
                    "пропуск цу и карты:\n"
                    "• потерял свой пропуск — сразу заблокируй через «маяк».\n"
                    "• нашёл чужой пропуск — передай на ресепшен и выложи только безопасную текстовую карточку без фото и фио.\n"
                    f"• карта москвича — замена через mos.ru, памятка цу: {MOS_CARD_URL}.\n"
                    "• банковская карта — свяжись со своим банком, фото не публикуй.",
                    (
                        Button("потерял свой пропуск", "l:pass", "потерял пропуск"),
                        Button("нашёл чужой пропуск", "found", "нашёл пропуск"),
                        Button("справочник цу", "g:home"),
                        HOME,
                    ),
                    "guide",
                )
            if sub == "mayak":
                return Screen(
                    f"реестр цу · {REGISTRY_URL}\n\n" + format_mayak_template("вещь"),
                    (Button("справочник цу", "g:home"), HOME),
                    "guide",
                )
        # подача жалобы: g:rep:<target_type>:<id>
        if op == "rep" and len(parts) >= 4 and parts[3].isdecimal():
            ttype, tid = parts[2], int(parts[3])
            if ttype == "conv":
                ttype = "conversation"
            elif ttype == "msg":
                ttype = "message"
            buttons = [
                Button(label, f"g:repdo:{ttype}:{tid}:{code}") for code, label in REPORT_REASONS
            ]
            buttons.append(HOME)
            return Screen(
                "укажи причину жалобы. модератор увидит только материалы, связанные с этой жалобой.",
                tuple(buttons),
                f"rep:{ttype}:{tid}",
            )
        if op == "repdo" and len(parts) >= 5 and parts[3].isdecimal():
            ttype, tid, reason = parts[2], int(parts[3]), parts[4]
            listing_id: int | None = tid if ttype == "listing" else None
            conversation_id: int | None = tid if ttype == "conversation" else None
            message_id: int | None = tid if ttype == "message" else None
            claim_id: int | None = tid if ttype == "claim" else None
            target_account_id: int | None = None
            if ttype == "claim":
                crow = (
                    await conn.execute(
                        text("SELECT listing_id, claimant_id FROM claims WHERE id=:id"), {"id": tid}
                    )
                ).one_or_none()
                if crow:
                    listing_id = int(crow.listing_id)
                    target_account_id = int(crow.claimant_id)
            elif ttype == "listing":
                author_id = await conn.scalar(
                    text("SELECT author_id FROM listings WHERE id=:id"), {"id": tid}
                )
                target_account_id = int(author_id) if author_id else None
            elif ttype == "message":
                mrow = (
                    await conn.execute(
                        text("""
                    SELECT m.conversation_id, m.sender_id, c.listing_id
                    FROM messages m JOIN conversations c ON c.id=m.conversation_id
                    WHERE m.id=:id
                """),
                        {"id": tid},
                    )
                ).one_or_none()
                if mrow:
                    conversation_id = int(mrow.conversation_id)
                    listing_id = int(mrow.listing_id)
                    target_account_id = int(mrow.sender_id)
            rep = await create_report(
                conn,
                reporter_id=actor,
                target_type=ttype,
                reason=reason,
                listing_id=listing_id,
                conversation_id=conversation_id,
                message_id=message_id,
                claim_id=claim_id,
                target_account_id=target_account_id,
            )
            if not rep:
                return Screen("не удалось сохранить жалобу.", (HOME,))
            extra = (
                "\nобъявление временно скрыто на обеих платформах до проверки."
                if reason == "personal_data" and listing_id
                else ""
            )
            return Screen(f"жалоба №{rep.id} принята.{extra}", (HOME,))

    # панель модерации и разбор дублей: строго для moderator / admin!
    if action.startswith("mod:"):
        role = await account_role(conn, actor)
        if role not in ("moderator", "admin"):
            return Screen("доступ только для уполномоченных модераторов.", (HOME,))
        parts = action.split(":")
        op = parts[1]
        if op == "queue":
            offset = int(parts[2]) if len(parts) > 2 and parts[2].isdecimal() else 0
            reps = await open_reports(conn, actor, offset)
            if not reps:
                return Screen(
                    "открытых жалоб нет.",
                    (Button("возможные дубли", "mod:dups", "дубли"), HOME),
                )
            buttons = [
                Button(
                    f"жалоба №{r.id} · {dict(REPORT_REASONS).get(r.reason, r.reason)}",
                    f"mod:open:{r.id}",
                    f"жалоба {i}",
                )
                for i, r in enumerate(reps[:5], 1)
            ]
            buttons.extend([Button("возможные дубли", "mod:dups", "дубли"), HOME])
            return Screen("очередь жалоб", tuple(buttons), "mod")
        if op == "open" and len(parts) >= 3 and parts[2].isdecimal():
            ctx = await report_context(conn, actor, int(parts[2]))
            if not ctx:
                return Screen("жалоба не найдена.", (Button("очередь жалоб", "mod:queue:0"), HOME))
            rep, text_body = ctx
            buttons = []
            if rep.listing_id:
                buttons.append(
                    Button("скрыть объявление", f"mod:hide:{rep.id}:{rep.listing_id}", "скрыть")
                )
                buttons.append(Button("восстановить", f"mod:rest:{rep.id}:{rep.listing_id}"))
            if rep.target_account_id:
                buttons.append(
                    Button(
                        "ограничить аккаунт",
                        f"mod:ban:{rep.id}:{rep.target_account_id}",
                        "блок акк.",
                    )
                )
            buttons.append(Button("отклонить жалобу", f"mod:drop:{rep.id}", "отклонить"))
            buttons.extend([Button("очередь жалоб", "mod:queue:0", "очередь"), HOME])
            return Screen(text_body, tuple(buttons), f"mod:{rep.id}")
        if (
            op in ("hide", "rest")
            and len(parts) >= 4
            and parts[2].isdecimal()
            and parts[3].isdecimal()
        ):
            rid, lid = int(parts[2]), int(parts[3])
            ok = await moderate_listing(
                conn,
                moderator_id=actor,
                listing_id=lid,
                action="hide_listing" if op == "hide" else "restore_listing",
                report_id=rid,
            )
            msg = (
                "объявление скрыто на обеих платформах."
                if op == "hide"
                else "объявление восстановлено."
            )
            return Screen(
                msg if ok else "не удалось выполнить действие.",
                (Button("очередь", "mod:queue:0"), HOME),
            )
        if op == "ban" and len(parts) >= 4 and parts[2].isdecimal() and parts[3].isdecimal():
            rid, tid = int(parts[2]), int(parts[3])
            ok = await moderate_account(
                conn, moderator_id=actor, target_account_id=tid, block=True, report_id=rid
            )
            return Screen(
                "аккаунт ограничен." if ok else "не удалось ограничить аккаунт.",
                (Button("очередь", "mod:queue:0"), HOME),
            )
        if op == "drop" and len(parts) >= 3 and parts[2].isdecimal():
            ok = await dismiss_report(conn, moderator_id=actor, report_id=int(parts[2]))
            return Screen(
                "жалоба отклонена." if ok else "жалоба уже закрыта.",
                (Button("очередь", "mod:queue:0"), HOME),
            )
        if op == "dups":
            rows = (
                await conn.execute(
                    text("""
                SELECT id, primary_id, duplicate_id FROM duplicate_candidates
                WHERE status='open' ORDER BY id LIMIT 5
            """)
                )
            ).all()
            if not rows:
                return Screen(
                    "открытых кандидатов на дубли нет.", (Button("очередь", "mod:queue:0"), HOME)
                )
            buttons = []
            lines = ["возможные дубли (проверяются вручную):"]
            for r in rows:
                lines.append(f"• #{r.id}: №{r.primary_id} и №{r.duplicate_id}")
                buttons.append(Button(f"связать #{r.id}", f"mod:merge:{r.id}"))
                buttons.append(Button(f"разные #{r.id}", f"mod:sep:{r.id}"))
            buttons.extend([Button("очередь", "mod:queue:0"), HOME])
            return Screen("\n".join(lines), tuple(buttons), "mod")
        if op in ("merge", "sep") and len(parts) >= 3 and parts[2].isdecimal():
            ok = await resolve_duplicate(
                conn, moderator_id=actor, candidate_id=int(parts[2]), merge=op == "merge"
            )
            msg = (
                "дубликат связан с основной карточкой."
                if op == "merge"
                else "карточки оставлены отдельно."
            )
            return Screen(
                msg if ok else "кандидат уже разобран.", (Button("дубли", "mod:dups"), HOME)
            )

    if action == "l:pass":
        return pass_lost_screen()
    return None

"""автотесты задачи 4.13 (поиск по фото на подменном эмбеддере, оба направления time ↔ telegram)."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.settings import Platform, Settings
from app.domain.dates import moscow_today
from app.domain.events import Event, Screen
from app.services.browse import confirm_catalog_delivery
from app.services.dispatch import dispatch
from app.services.photos import Photos
from app.services.visual_search import (
    VisualSearch,
    VisualSearchUnavailableError,
    index_missing_embeddings,
)
from app.workers.main import run_once
from tests.helpers import DIRECTIONS, Session, key, listing_id
from tests.test_photos import MemoryStore, picture


class _Isolated:
    def __init__(self, conn: AsyncConnection) -> None:
        self.conn = conn
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncConnection]:
        async with self._lock, self.conn.begin_nested():
            yield self.conn

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[AsyncConnection]:
        async with self._lock:
            yield self.conn


class FakeEmbedder:
    """детерминированный эмбеддер по среднему цвету RGB изображения для тестов без весов."""

    def __init__(
        self,
        version: str = "fake-v1",
        *,
        fail: bool = False,
    ) -> None:
        self._version = version
        self.fail = fail
        self.calls: list[Path] = []

    @property
    def model_version(self) -> str:
        return self._version

    def embed_path(self, path: Path) -> list[float]:
        assert path.exists()
        self.calls.append(path)
        if self.fail:
            raise VisualSearchUnavailableError("model offline")
        import numpy as np
        from PIL import Image

        with Image.open(path) as img:
            arr = np.asarray(img.convert("RGB").resize((8, 8)), dtype=np.float32)
        r = float(arr[:, :, 0].mean())
        g = float(arr[:, :, 1].mean())
        b = float(arr[:, :, 2].mean())
        # переводим цвет в выразительный 3D-вектор (единичной длины)
        vec = [r / 255.0 + 0.01, g / 255.0 + 0.01, b / 255.0 + 0.01]
        norm = (vec[0] ** 2 + vec[1] ** 2 + vec[2] ** 2) ** 0.5
        return [v / norm for v in vec]


async def _send(
    db: AsyncEngine,
    platform: Platform,
    actor: str,
    chat: str,
    photos: Photos | None,
    visual: VisualSearch | None,
    text_msg: str = "",
    *,
    action: str = "",
    files: tuple[str, ...] = (),
    album: str = "",
    unsupported: bool = False,
) -> Screen | None:
    ev = Event(
        platform,
        actor,
        chat,
        uuid4().hex,
        text_msg,
        action=action,
        files=files,
        album=album,
        unsupported=unsupported,
    )
    return await dispatch(db, ev, photos, visual)


async def _publish_found_with_photos(
    db: AsyncEngine,
    platform: Platform,
    actor: str,
    chat: str,
    photos: Photos,
    description: str,
    files: tuple[str, ...],
) -> int:
    s1 = await _send(db, platform, actor, chat, photos, None, description, files=files)
    assert s1 is not None
    if s1.step.startswith("fcat:"):
        s1 = await _send(db, platform, actor, chat, photos, None, action=key(s1, "🎒 сумки"))
        assert s1 is not None
    s2 = await _send(db, platform, actor, chat, photos, None, action=key(s1, "сегодня"))
    assert s2 is not None
    s3 = await _send(db, platform, actor, chat, photos, None, action=key(s2, "у меня"))
    assert s3 is not None
    return listing_id(s3)


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_413_visual_search_ranking_album_campus_pagination_and_exclusions(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """полный сценарий 4.13: вход кнопкой/сразу фото, порядок по сходству без дней, альбом, корпус, >10, исключения."""
    raw_imgs = {
        "red": picture("red"),
        "orange": picture("#f07814"),
        "green": picture("green"),
        "blue": picture("blue"),
        "purple": picture("#b428d2"),
        "dark_red": picture("#be1e1e"),
    }
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: raw_imgs[ref]))
    embedder = FakeEmbedder("fake-v1")
    visual = VisualSearch(embedder, threshold=0.80, max_results=50)

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author_actor = uuid4().hex
            author_chat = "chat-author"
            seeker_actor = uuid4().hex
            seeker_chat = "chat-seeker"

            # 1) создаём каталог:
            # - exact_old: чисто красный (лучшее сходство, но старая дата 5 дней назад!) в Дукате
            exact_old = await _publish_found_with_photos(
                db, source, author_actor, author_chat, photos, "сумка красная, B528", ("red",)
            )
            # - album_id: альбом [blue, dark_red] — совпадение ТОЛЬКО по 2-му кадру, в ЦТ
            album_id = await _publish_found_with_photos(
                db,
                source,
                author_actor,
                author_chat,
                photos,
                "рюкзак с чехлом, N301",
                ("blue", "dark_red"),
            )
            # - mid_today: оранжевый (среднее сходство, но дата сегодня!) в Дукате
            mid_today = await _publish_found_with_photos(
                db, source, author_actor, author_chat, photos, "папка оранжевая, B511", ("orange",)
            )
            # - distractor: синий (ниже порога)
            distractor = await _publish_found_with_photos(
                db, source, author_actor, author_chat, photos, "синий рюкзак, B528", ("blue",)
            )
            # - excluded_archived, excluded_hidden, excluded_returned: красные, но не active
            ex_arch = await _publish_found_with_photos(
                db, source, author_actor, author_chat, photos, "архив красный, B528", ("red",)
            )
            ex_hid = await _publish_found_with_photos(
                db, source, author_actor, author_chat, photos, "скрыт красный, B528", ("red",)
            )
            ex_ret = await _publish_found_with_photos(
                db, source, author_actor, author_chat, photos, "возврат красный, B528", ("red",)
            )
            # - excluded_lost: пропажа (kind='lost') с красным фото — не должна попадать в поиск по фото!
            l_start = await _send(db, source, author_actor, author_chat, photos, visual, "ищу")
            assert l_start is not None
            # убеждаемся, что на шаге 1 «ищу» есть кнопка «📷 по фото»
            assert any(b.action == "l:photo" and "по фото" in b.label for b in l_start.buttons)
            l_cat = await _send(
                db,
                source,
                author_actor,
                author_chat,
                photos,
                visual,
                action=key(l_start, "🎒 сумки"),
            )
            assert l_cat is not None
            l_res = await _send(
                db, source, author_actor, author_chat, photos, visual, action=key(l_cat, "не помню")
            )
            assert l_res is not None
            l_pub = await _send(
                db,
                source,
                author_actor,
                author_chat,
                photos,
                visual,
                action=key(l_res, "выложить ищу"),
            )
            assert l_pub is not None
            # фото на шаге ldesc: сохраняет прежнее поведение публикации пропажи!
            l_with_pic = await _send(
                db,
                source,
                author_actor,
                author_chat,
                photos,
                visual,
                "потерял красную сумку, B528",
                files=("red",),
            )
            assert l_with_pic is not None and l_with_pic.step.startswith("lpub:")
            l_done = await _send(
                db,
                source,
                author_actor,
                author_chat,
                photos,
                visual,
                action=key(l_with_pic, "✅ выложить"),
            )
            assert l_done is not None
            ex_lost = listing_id(l_done)

            # добавим ещё 9 красных находок (чтобы всего >10 и проверить «показать ещё»)
            extra_dukat = [
                await _publish_found_with_photos(
                    db,
                    source,
                    author_actor,
                    author_chat,
                    photos,
                    f"оранжевый рюкзак {i}, B51{i}",
                    ("orange",),
                )
                for i in range(1, 6)
            ]
            extra_ct = [
                await _publish_found_with_photos(
                    db,
                    source,
                    author_actor,
                    author_chat,
                    photos,
                    f"оранжевая сумка {i}, N31{i}",
                    ("orange",),
                )
                for i in range(1, 5)
            ]

            # меняем даты: exact_old старее всех (5 дней назад), mid_today — сегодня
            today = moscow_today()
            await conn.execute(
                text("UPDATE listings SET found_on=:d WHERE id=:id"),
                {"d": today - timedelta(days=5), "id": exact_old},
            )
            await conn.execute(
                text("UPDATE listings SET found_on=:d WHERE id=:id"),
                {"d": today - timedelta(days=3), "id": album_id},
            )
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id=:id"), {"id": ex_arch}
            )
            await conn.execute(
                text("UPDATE listings SET status='hidden' WHERE id=:id"), {"id": ex_hid}
            )
            await conn.execute(
                text("UPDATE listings SET status='returned' WHERE id=:id"), {"id": ex_ret}
            )

            # фоновая индексация через index_missing_embeddings (используя тот же изолированный engine)
            indexed = await index_missing_embeddings(db, store, embedder, limit=50)
            assert indexed >= 14  # все активные found-фото (включая оба кадра альбома)

            # запишем baseline 4.12 у искателя, чтобы убедиться, что поиск по фото не сбрасывает счётчик новых
            s_seeker = Session(db, target, seeker_actor)
            s_all = await s_seeker.send("все потеряшки")
            if s_all.stream and s_all.stream.seen_baseline:
                await confirm_catalog_delivery(
                    db,
                    target,
                    seeker_actor,
                    list(s_all.stream.card_ids),
                    s_all.stream.seen_baseline,
                )
            fresh_after_base = await _publish_found_with_photos(
                db,
                source,
                author_actor,
                author_chat,
                photos,
                "зелёный термос новый, B528",
                ("green",),
            )
            await index_missing_embeddings(db, store, embedder, limit=10)

            s3_keys_before = set(store.objects)
            drafts_before = await conn.scalar(text("SELECT count(*) FROM drafts"))
            listings_before = await conn.scalar(text("SELECT count(*) FROM listings"))
            subs_before = await conn.scalar(text("SELECT count(*) FROM subscriptions"))

            # 2) сценарий через кнопку «📷 по фото» -> подсказка -> отправка фото
            step1 = await _send(db, target, seeker_actor, seeker_chat, photos, visual, "ищу")
            assert step1 is not None and step1.step == "lcat"
            prompt = await _send(
                db,
                target,
                seeker_actor,
                seeker_chat,
                photos,
                visual,
                action=key(step1, "📷 по фото"),
            )
            assert prompt is not None and prompt.step == "lphoto"
            assert "от 1 до 3 фото" in prompt.text
            assert "поисковые фото не попадут в каталог" in prompt.text
            assert "не отправляй документы, пропуска и карты" in prompt.text
            assert [b.action for b in prompt.buttons] == ["lost", "home"]

            # отправляем красное фото как альбом из 2 кадров (2-й кадр должен игнорироваться!)
            album_tag = f"vis-{uuid4().hex[:8]}"
            res = await _send(
                db,
                target,
                seeker_actor,
                seeker_chat,
                photos,
                visual,
                files=("red",),
                album=album_tag,
            )
            dup_frame = await _send(
                db,
                target,
                seeker_actor,
                seeker_chat,
                photos,
                visual,
                files=("red",),
                album=album_tag,
            )
            assert dup_frame is None  # 2-й кадр поискового альбома не создал черновик!

            assert res is not None and res.stream is not None
            assert res.stream.track_seen is False
            assert "похожие находки" in res.messages[0].text
            # 12 совпадений (exact_old, album_id, mid_today + 5 extra_dukat + 4 extra_ct) -> первая порция 10
            assert len(res.stream.card_ids) == 10
            # первыми идут самые похожие (exact_old с датой -5 дней и album_id по 2-му кадру с датой -3 дня)
            # раньше более свежих оранжевых (дата сегодня)!
            assert res.stream.card_ids[0] == exact_old
            assert res.stream.card_ids[1] == album_id
            assert len(set(res.stream.card_ids)) == len(res.stream.card_ids)
            # исключённые записи не попали в выдачу
            for bad in (distractor, ex_arch, ex_hid, ex_ret, ex_lost, fresh_after_base):
                assert bad not in res.stream.card_ids
            # разделителей дней НЕТ (только header + 10 карточек + footer = 12 сообщений)
            assert len(res.messages) == 12
            cards = res.messages[1:-1]
            assert all(c.listing_id is not None for c in cards)
            # календарная дата на карточке осталась, у альбома есть кнопка «ещё фото · 2» и in_place=True
            assert all("📅 " in c.text and c.in_place is True for c in cards)
            album_card = next(c for c in cards if c.listing_id == album_id)
            assert any("ещё фото · 2" in b.label for b in album_card.buttons)
            # подвал содержит показать ещё, корпуса, другое фото, поиск по категории, в меню
            footer_actions = [b.action for b in res.buttons]
            assert any(":more:" in a for a in footer_actions)
            assert any(":campus:dukat" in a for a in footer_actions)
            assert any(":campus:ct" in a for a in footer_actions)
            assert (
                "l:photo" in footer_actions
                and "lost" in footer_actions
                and "home" in footer_actions
            )

            # «показать ещё» перепроверяет статус: снимем один из оставшихся до нажатия «показать ещё»
            # и проверим, что он не попадёт во 2-ю порцию
            all_orange = [*extra_dukat, *extra_ct, mid_today]
            unshown = [x for x in all_orange if x not in res.stream.card_ids]
            assert len(unshown) == 2
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id=:id"), {"id": unshown[0]}
            )
            page2 = await _send(
                db,
                target,
                seeker_actor,
                seeker_chat,
                photos,
                visual,
                action=key(res, "показать ещё 2"),
            )
            assert page2 is not None and page2.stream is not None
            assert list(page2.stream.card_ids) == [unshown[1]]

            # 3) фильтр корпуса в визуальной выдаче сохраняет порядок по сходству!
            only_ct = await _send(
                db,
                target,
                seeker_actor,
                seeker_chat,
                photos,
                visual,
                action=next(b.action for b in page2.buttons if b.action.endswith(":campus:ct")),
            )
            assert only_ct is not None and only_ct.stream is not None
            assert "похожие находки · цт" in only_ct.messages[0].text
            # в ЦТ первым идёт album_id (dark_red, -3 дня), затем оранжевые ЦТ (сегодня)!
            assert only_ct.stream.card_ids[0] == album_id
            assert exact_old not in only_ct.stream.card_ids

            back_all = await _send(
                db,
                target,
                seeker_actor,
                seeker_chat,
                photos,
                visual,
                action=next(b.action for b in only_ct.buttons if b.action.endswith(":campus:all")),
            )
            assert back_all is not None and back_all.stream is not None
            assert back_all.stream.card_ids[0] == exact_old
            assert back_all.stream.card_ids[1] == album_id

            # 4) снимок сразу на шаге 1 «🔎 ищу» (step == "lcat") тоже запускает поиск по фото
            lcat_again = await _send(db, target, seeker_actor, seeker_chat, photos, visual, "ищу")
            assert lcat_again is not None and lcat_again.step == "lcat"
            direct = await _send(
                db, target, seeker_actor, seeker_chat, photos, visual, files=("red",)
            )
            assert direct is not None and direct.stream is not None
            assert direct.stream.card_ids[0] == exact_old

            # в time без кнопок проверим нумерацию подвала визуального поиска и открытие по №
            if target == "time":
                numbered = direct.numbered()
                assert "1. показать ещё" in numbered
                assert "другое фото" in numbered and "поиск по категории" in numbered
                opened = await _send(
                    db, target, seeker_actor, seeker_chat, photos, visual, f"№{exact_old}"
                )
                assert opened is not None and f"№{exact_old}" in opened.text

            # 5) приватность и отсутствие побочных эффектов:
            # S3, drafts, listings, subscriptions не изменились; все временные файлы удалены; счётчик 4.12 цел!
            assert set(store.objects) == s3_keys_before
            assert await conn.scalar(text("SELECT count(*) FROM drafts")) == drafts_before
            assert await conn.scalar(text("SELECT count(*) FROM listings")) == listings_before
            assert await conn.scalar(text("SELECT count(*) FROM subscriptions")) == subs_before
            assert all(not p.exists() for p in embedder.calls)
            choice_412 = await s_seeker.send("все потеряшки")
            assert choice_412.step == "latest_choice" and "появилась 1 находка" in choice_412.text

            # 6) переход после поиска по фото к публикации «ищу» просит фото заново (не тащит поисковое!)
            cat_btn = await _send(
                db, target, seeker_actor, seeker_chat, photos, visual, action="lost"
            )
            assert cat_btn is not None
            d_step = await _send(
                db,
                target,
                seeker_actor,
                seeker_chat,
                photos,
                visual,
                action=key(cat_btn, "🎒 сумки"),
            )
            assert d_step is not None
            res_step = await _send(
                db, target, seeker_actor, seeker_chat, photos, visual, action=key(d_step, "сегодня")
            )
            assert res_step is not None
            pub_form = await _send(
                db,
                target,
                seeker_actor,
                seeker_chat,
                photos,
                visual,
                action=key(res_step, "выложить ищу"),
            )
            assert pub_form is not None and "фото прикреплено" not in pub_form.text
            assert "прикрепи его" in pub_form.text
            await _send(db, target, seeker_actor, seeker_chat, photos, visual, "меню")
        finally:
            await tx.rollback()


@pytest.mark.parametrize("platform", ["telegram", "time"])
async def test_413_doc_block_errors_no_matches_versioning_and_worker_indexing(
    engine: AsyncEngine, platform: Platform
) -> None:
    """документ до вектора, нет совпадений vs недоступность модели vs битый файл, смена версии, воркер."""
    raw_imgs = {
        "red": picture("red"),
        "blue": picture("blue"),
        "corrupt": b"not-an-image-bytes",
    }
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: raw_imgs[ref]))
    emb_v1 = FakeEmbedder("model-v1")
    vis_v1 = VisualSearch(emb_v1, threshold=0.95)

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            actor = uuid4().hex
            chat = "chat-413-err"

            # создадим одну синюю находку
            blue_id = await _publish_found_with_photos(
                db, platform, actor, chat, photos, "синяя бутылка, B528", ("blue",)
            )
            # 1) фоновая индексация через worker.run_once
            cyc = await run_once(
                db,
                AsyncMock(),
                Settings(),
                run_maint=False,
                photo_store=store,
                visual=vis_v1,
            )
            assert cyc.embeddings_indexed == 1

            # 2) защита документа/пропуска ДО вычисления вектора
            calls_before = len(emb_v1.calls)
            step1 = await _send(db, platform, actor, chat, photos, vis_v1, "ищу")
            assert step1 is not None
            doc_block = await _send(
                db,
                platform,
                actor,
                chat,
                photos,
                vis_v1,
                "пропуск цу потерял",
                files=("red",),
            )
            assert doc_block is not None
            assert len(emb_v1.calls) == calls_before  # вектор НЕ вычислялся!
            assert "документы, пропуска и карты не ищем по фото" in doc_block.text
            assert "удалю" not in doc_block.text and "удалил" not in doc_block.text
            assert any(b.action == "l:cat:docs" for b in doc_block.buttons)

            # 3) нет убедительных совпадений (красный vs синий < 0.95)
            no_match = await _send(db, platform, actor, chat, photos, vis_v1, files=("red",))
            assert no_match is not None and not no_match.messages
            assert "похожих находок не нашлось" in no_match.text
            assert "обрежь снимок так, чтобы она занимала почти весь кадр" in no_match.text
            assert [b.action for b in no_match.buttons] == ["l:photo", "lost", "home"]

            # 4) ошибка чтения файла (битые байты и unsupported) != «похожих находок не нашлось»
            await _send(db, platform, actor, chat, photos, vis_v1, action="l:photo")
            bad_bytes = await _send(db, platform, actor, chat, photos, vis_v1, files=("corrupt",))
            assert bad_bytes is not None
            assert "не удалось прочитать файл" in bad_bytes.text
            assert "похожих находок не нашлось" not in bad_bytes.text

            bad_fmt = await _send(db, platform, actor, chat, photos, vis_v1, unsupported=True)
            assert bad_fmt is not None
            assert "не удалось прочитать файл" in bad_fmt.text

            # 5) недоступность модели (visual=None и исключение эмбеддера) — отдельное сообщение,
            #    временный файл всё равно удалён, а обычный поиск и публикация работают!
            unavail_none = await _send(db, platform, actor, chat, photos, None, files=("blue",))
            assert unavail_none is not None
            assert "поиск по фото временно недоступен" in unavail_none.text
            assert "похожих находок не нашлось" not in unavail_none.text

            emb_broken = FakeEmbedder("model-v1", fail=True)
            vis_broken = VisualSearch(emb_broken, threshold=0.95)
            unavail_err = await _send(
                db, platform, actor, chat, photos, vis_broken, files=("blue",)
            )
            assert unavail_err is not None
            assert "поиск по фото временно недоступен" in unavail_err.text
            assert len(emb_broken.calls) == 1 and not emb_broken.calls[0].exists()

            # обычная публикация и текстовый поиск работают при visual=None!
            text_search = await _send(db, platform, actor, chat, photos, None, "ищу")
            assert text_search is not None
            found_text = await _send(db, platform, actor, chat, photos, None, "бутылка")
            assert found_text is not None and f"№{blue_id}" in found_text.text
            # фото с главного экрана всё ещё запускает сценарий «нашёл», а не поиск по фото!
            await _send(db, platform, actor, chat, photos, vis_v1, "меню")
            home_photo = await _send(
                db, platform, actor, chat, photos, vis_v1, "красный термос, B528", files=("red",)
            )
            assert home_photo is not None and home_photo.step.startswith("fdate:")

            # 6) смена версии модели: векторы model-v1 не сравниваются с model-v2 до переиндексации
            emb_v2 = FakeEmbedder("model-v2")
            vis_v2 = VisualSearch(emb_v2, threshold=0.95)
            await _send(db, platform, actor, chat, photos, vis_v2, action="l:photo")
            before_reindex = await _send(db, platform, actor, chat, photos, vis_v2, files=("blue",))
            assert (
                before_reindex is not None and "похожих находок не нашлось" in before_reindex.text
            )

            reindexed = await index_missing_embeddings(db, store, emb_v2, limit=20)
            assert reindexed == 1
            await _send(db, platform, actor, chat, photos, vis_v2, action="l:photo")
            after_reindex = await _send(db, platform, actor, chat, photos, vis_v2, files=("blue",))
            assert after_reindex is not None and after_reindex.stream is not None
            assert list(after_reindex.stream.card_ids) == [blue_id]

            # 7) при изменении фото (digest) старый вектор игнорируется и переиндексируется в фоне
            obj_key = await conn.scalar(
                text("SELECT object_key FROM listing_photos WHERE listing_id=:id"),
                {"id": blue_id},
            )
            assert obj_key is not None
            from app.domain.photos import prepare

            red_photo = prepare(raw_imgs["red"])
            await store.put(str(obj_key), red_photo)
            await conn.execute(
                text("UPDATE listing_photos SET digest=:d WHERE object_key=:k"),
                {"d": red_photo.digest, "k": obj_key},
            )
            await _send(db, platform, actor, chat, photos, vis_v2, action="l:photo")
            stale_hit = await _send(db, platform, actor, chat, photos, vis_v2, files=("blue",))
            assert stale_hit is not None and "похожих находок не нашлось" in stale_hit.text
            assert await index_missing_embeddings(db, store, emb_v2, limit=20) == 1
            await _send(db, platform, actor, chat, photos, vis_v2, action="l:photo")
            updated_hit = await _send(db, platform, actor, chat, photos, vis_v2, files=("red",))
            assert updated_hit is not None and updated_hit.stream is not None
            assert list(updated_hit.stream.card_ids) == [blue_id]
        finally:
            await tx.rollback()


def _load_real_eval_samples() -> tuple[Path, str, float, dict[str, bytes]] | None:
    import json

    siglip_path = Path(".local/models/siglip2-base/vision_model.onnx")
    dino_path = Path(".local/models/dinov2-small/model.onnx")
    if siglip_path.is_file():
        model_path, version, threshold = siglip_path, "siglip2-base-v1", 0.79
    elif dino_path.is_file():
        model_path, version, threshold = dino_path, "dinov2-small-v1", 0.55
    else:
        return None
    cal_manifest = Path(".local/eval_413/manifest.json")
    if not cal_manifest.is_file():
        return None
    manifest = json.loads(cal_manifest.read_text(encoding="utf-8"))
    pair_a = manifest["cal_pairs"][6]
    pair_b = manifest["cal_pairs"][11]
    neg = manifest["cal_negatives"][0]
    return (
        model_path,
        version,
        threshold,
        {
            "a_cat": Path(pair_a["catalog"]).read_bytes(),
            "a_qry": Path(pair_a["query"]).read_bytes(),
            "b_cat": Path(pair_b["catalog"]).read_bytes(),
            "neg_qry": Path(neg["query"]).read_bytes(),
        },
    )


async def test_413_real_onnx_embedder_end_to_end(engine: AsyncEngine) -> None:
    """проверяет реальную локальную модель (siglip2-base или dinov2-small) через PostgreSQL и dispatch."""
    loaded = _load_real_eval_samples()
    if loaded is None:
        pytest.skip("локальные веса модели или учебные фото .local/eval_413 отсутствуют")

    from app.services.visual_search import OnnxVisionEmbedder

    model_path, version, threshold, file_map = loaded
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: file_map[ref]))
    embedder = OnnxVisionEmbedder(model_path, version)
    visual = VisualSearch(embedder, threshold=threshold)

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author, seeker = uuid4().hex, uuid4().hex

            id_a = await _publish_found_with_photos(
                db, "telegram", author, "c-a", photos, "вещь альфа, B528", ("a_cat",)
            )
            id_b = await _publish_found_with_photos(
                db, "time", author, "c-b", photos, "вещь бета, N301", ("b_cat",)
            )
            assert await index_missing_embeddings(db, store, embedder, limit=10) == 2

            await _send(db, "time", seeker, "c-s", photos, visual, action="l:photo")
            hit = await _send(db, "time", seeker, "c-s", photos, visual, files=("a_qry",))
            assert hit is not None and hit.stream is not None
            assert hit.stream.card_ids[0] == id_a and id_b not in hit.stream.card_ids

            await _send(db, "time", seeker, "c-s", photos, visual, action="l:photo")
            miss = await _send(db, "time", seeker, "c-s", photos, visual, files=("neg_qry",))
            assert miss is not None and "похожих находок не нашлось" in miss.text
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_414_best_matching_frame_tie_break_gallery_campus_pagination_and_deletion(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """4.14: выбор лучшего кадра, равенство -> ранний, галерея, 2 поиска одной вещи, корпус, пагинация, удаление."""
    from app.domain.photos import prepare
    from app.services.ops import emergency_hide_photo

    raw_imgs = {
        "red": picture("red"),
        "green": picture("green"),
        "blue": picture("blue"),
        "orange": picture("#f07814"),
        "dark_red": picture("#c42020"),
    }
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: raw_imgs[ref]))
    embedder = FakeEmbedder("fake-414")
    visual = VisualSearch(embedder, threshold=0.80, max_results=50)

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author_actor = uuid4().hex
            seeker_actor = uuid4().hex

            # 3-кадровый альбом: [blue, green, red] в ЦТ -> по red совпадёт 3-й кадр, по green — 2-й
            three_id = await _publish_found_with_photos(
                db,
                source,
                author_actor,
                "c-a",
                photos,
                "термос три фото, N301",
                ("blue", "green", "red"),
            )
            # 2-кадровый альбом: [blue, dark_red] в Дукате -> по red совпадёт 2-й кадр
            two_id = await _publish_found_with_photos(
                db,
                source,
                author_actor,
                "c-a",
                photos,
                "кружка два фото, B528",
                ("blue", "dark_red"),
            )
            # равенство сходства: два одинаковых red-кадра -> выбирается более ранний (1-й) кадр
            tie_id = await _publish_found_with_photos(
                db, source, author_actor, "c-a", photos, "сумка одинаковые, B511", ("red", "red")
            )
            # добавим ещё 9 оранжевых (чтобы проверить сохранение кадра на 2-й порции «показать ещё»)
            orange_ids: list[int] = []
            for idx in range(9):
                orange_ids.append(
                    await _publish_found_with_photos(
                        db,
                        source,
                        author_actor,
                        "c-a",
                        photos,
                        f"папка оранжевая {idx}, B528",
                        ("blue", "orange"),
                    )
                )

            assert await index_missing_embeddings(db, store, embedder, limit=50) == 3 + 2 + 2 + 18

            # 1) поиск по red: three_id -> кадр 3, two_id -> кадр 2, tie_id -> кадр 1
            await _send(db, target, seeker_actor, "c-s", photos, visual, action="l:photo")
            res1 = await _send(db, target, seeker_actor, "c-s", photos, visual, files=("red",))
            assert res1 is not None and res1.stream is not None
            cards1 = {c.listing_id: c for c in res1.messages[1:-1] if c.listing_id is not None}
            assert cards1[three_id].photo_ref == (three_id, 1, 3)
            assert cards1[three_id].image == prepare(raw_imgs["red"]).full
            assert cards1[two_id].photo_ref == (two_id, 1, 2)
            assert cards1[two_id].image == prepare(raw_imgs["dark_red"]).full
            assert cards1[tie_id].photo_ref == (tie_id, 1, 1)
            assert cards1[tie_id].image == prepare(raw_imgs["red"]).full

            # проверка длины всех callback_data / action (<= 64)
            for msg in res1.messages:
                assert all(len(b.action.encode()) <= 64 for b in msg.buttons)

            # 2-кадровый альбом со стартом со 2-го: «ещё фото · 2» открывает 1-й кадр, «назад» возвращает 2-й!
            more_two_act = key(cards1[two_id], "ещё фото · 2")
            assert more_two_act == f"view:{two_id}:1:1:i2"
            gal_two = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=more_two_act
            )
            assert gal_two is not None
            assert gal_two.photo_ref == (two_id, 1, 1)
            assert gal_two.image == prepare(raw_imgs["blue"]).full
            assert "фото 1 из 2" in gal_two.text
            back_two = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=key(gal_two, "назад")
            )
            assert back_two is not None
            assert back_two.photo_ref == (two_id, 1, 2)
            assert back_two.image == prepare(raw_imgs["dark_red"]).full

            # 3-кадровый альбом со стартом с 3-го: обходим все кадры 1 -> 2 -> 3, «назад» возвращает 3-й!
            more_three_act_s1 = key(cards1[three_id], "ещё фото · 3")
            assert more_three_act_s1 == f"view:{three_id}:1:1:i3"
            g1 = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=more_three_act_s1
            )
            assert g1 is not None and g1.photo_ref == (three_id, 1, 1) and "фото 1 из 3" in g1.text
            g2 = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=key(g1, "ещё фото")
            )
            assert g2 is not None and g2.photo_ref == (three_id, 1, 2) and "фото 2 из 3" in g2.text
            g3 = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=key(g2, "ещё фото")
            )
            assert g3 is not None and g3.photo_ref == (three_id, 1, 3) and "фото 3 из 3" in g3.text
            b_three = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=key(g1, "назад")
            )
            assert b_three is not None and b_three.photo_ref == (three_id, 1, 3)
            assert b_three.image == prepare(raw_imgs["red"]).full

            # 2) «показать ещё 2» сохраняет выбор 2-го кадра для оставшихся оранжевых находок!
            page2 = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=key(res1, "показать ещё 2")
            )
            assert (
                page2 is not None and page2.stream is not None and len(page2.stream.card_ids) == 2
            )
            for sub in page2.messages[1:-1]:
                assert sub.listing_id in orange_ids
                assert sub.photo_ref == (sub.listing_id, 1, 2)
                assert sub.image == prepare(raw_imgs["orange"]).full

            # 3) смена корпуса ЦТ и сброс «все корпуса» сохраняют выбранные кадры
            only_ct = await _send(
                db,
                target,
                seeker_actor,
                "c-s",
                photos,
                visual,
                action=next(b.action for b in page2.buttons if b.action.endswith(":campus:ct")),
            )
            assert only_ct is not None and only_ct.stream is not None
            assert list(only_ct.stream.card_ids) == [three_id]
            assert only_ct.messages[1].photo_ref == (three_id, 1, 3)
            assert only_ct.messages[1].image == prepare(raw_imgs["red"]).full

            back_all = await _send(
                db,
                target,
                seeker_actor,
                "c-s",
                photos,
                visual,
                action=next(b.action for b in only_ct.buttons if b.action.endswith(":campus:all")),
            )
            assert back_all is not None and back_all.stream is not None
            cards_all = {
                c.listing_id: c for c in back_all.messages[1:-1] if c.listing_id is not None
            }
            assert cards_all[three_id].photo_ref == (three_id, 1, 3)
            assert cards_all[two_id].photo_ref == (two_id, 1, 2)
            assert cards_all[tie_id].photo_ref == (tie_id, 1, 1)

            # 4) второй поиск того же three_id по green -> 2-й кадр (:i2), но старая кнопка первого поиска (:i3)
            #    по-прежнему возвращает 3-й кадр!
            await _send(db, target, seeker_actor, "c-s", photos, visual, action="l:photo")
            res2 = await _send(db, target, seeker_actor, "c-s", photos, visual, files=("green",))
            assert res2 is not None and res2.stream is not None
            card_s2 = next(c for c in res2.messages[1:-1] if c.listing_id == three_id)
            assert card_s2.photo_ref == (three_id, 1, 2)
            assert card_s2.image == prepare(raw_imgs["green"]).full
            more_three_act_s2 = key(card_s2, "ещё фото · 3")
            assert more_three_act_s2 == f"view:{three_id}:1:1:i2"

            # открываем галерею с первой карточки (:i3) и возвращаемся -> 3-й кадр
            g_old = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=more_three_act_s1
            )
            assert g_old is not None
            r_old = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=key(g_old, "назад")
            )
            assert r_old is not None and r_old.photo_ref == (three_id, 1, 3)
            # открываем галерею со второй карточки (:i2) и возвращаемся -> 2-й кадр
            g_new = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=more_three_act_s2
            )
            assert g_new is not None
            r_new = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=key(g_new, "назад")
            )
            assert r_new is not None and r_new.photo_ref == (three_id, 1, 2)

            # возврат после действия «это моя вещь» тоже сохраняет выбранный кадр!
            claim_btn = key(card_s2, "это моя вещь")
            claimed = await _send(db, target, seeker_actor, "c-s", photos, visual, action=claim_btn)
            assert claimed is not None and "запрос" in claimed.text
            after_claim = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=key(claimed, "назад")
            )
            assert after_claim is not None and after_claim.photo_ref == (three_id, 1, 2)

            # вне визуального поиска (обычный каталог и поиск по тексту) three_id по-прежнему открывается с 1-го кадра
            regular = await _send(db, target, seeker_actor, "c-s", photos, visual, "все потеряшки")
            assert regular is not None
            if regular.step == "latest_choice":
                regular = await _send(
                    db, target, seeker_actor, "c-s", photos, visual, action="latest:all"
                )
            assert regular is not None and regular.messages
            reg_ct = await _send(
                db,
                target,
                seeker_actor,
                "c-s",
                photos,
                visual,
                action=next(b.action for b in regular.buttons if b.action.endswith(":campus:ct")),
            )
            assert reg_ct is not None and reg_ct.messages
            reg_card = next(c for c in reg_ct.messages if c.listing_id == three_id)
            assert reg_card.photo_ref == (three_id, 1, 1)
            assert reg_card.image == prepare(raw_imgs["blue"]).full
            direct_open = await _send(
                db, target, seeker_actor, "c-s", photos, visual, f"№{three_id}"
            )
            assert direct_open is not None
            assert direct_open.photo_ref == (three_id, 1, 1)
            assert direct_open.image == prepare(raw_imgs["blue"]).full

            # 5) удаление 3-го кадра (emergency_hide_photo): старая кнопка (:i3) открывает доступный кадр актуальной версии!
            key3 = await conn.scalar(
                text("SELECT object_key FROM listing_photos WHERE listing_id=:id AND position=3"),
                {"id": three_id},
            )
            assert key3 is not None
            assert await emergency_hide_photo(conn, str(key3)) is True
            after_del = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=more_three_act_s1
            )
            assert after_del is not None
            assert "карточка изменилась" in after_del.text
            assert after_del.photo_ref == (three_id, 2, 1)
            assert after_del.image == prepare(raw_imgs["blue"]).full
            assert any("ещё фото · 2" in b.label for b in after_del.buttons)

            # удаление всех оставшихся фото -> фото убирается (strip_photo=True)
            for pos in (1, 2):
                k = await conn.scalar(
                    text(
                        "SELECT object_key FROM listing_photos WHERE listing_id=:id AND position=:p"
                    ),
                    {"id": three_id, "p": pos},
                )
                assert k is not None
                await emergency_hide_photo(conn, str(k))
            no_pic = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action=f"open:{three_id}:i3"
            )
            assert no_pic is not None
            assert no_pic.photo_ref is None and no_pic.image is None and no_pic.strip_photo is True
            assert not any("фото" in b.label for b in no_pic.buttons)
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_415_multi_photo_query_pairs_limits_partial_repeats_cancel_and_doc_last_frame(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """4.15: 3-й кадр запроса x 2-й кадр находки, 1/2/4 фото, повторы, поздний кадр, частичный сбой, отмена, «пропуск»."""
    import asyncio
    import json

    from app.adapters import time as time_adapter
    from app.domain.photos import prepare

    raw_imgs = {
        "blue": picture("blue"),
        "green": picture("green"),
        "red": picture("red"),
        "orange": picture("#f07814"),
        "corrupt": b"not-a-valid-image",
    }
    fetch_calls: list[str] = []

    async def tracked_fetch(ref: str) -> bytes:
        fetch_calls.append(ref)
        return raw_imgs[ref]

    store = MemoryStore()
    photos = Photos(store, tracked_fetch)
    embedder = FakeEmbedder("fake-415")
    visual = VisualSearch(embedder, threshold=0.92, max_results=50)

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author_actor = uuid4().hex
            seeker_actor = uuid4().hex

            # находка с альбомом [blue, red] — совпадение по 2-му кадру (red)
            target_id = await _publish_found_with_photos(
                db, source, author_actor, "c-a", photos, "термос с чехлом, B528", ("blue", "red")
            )
            # отвлекающая находка с синим и зелёным (ниже порога 0.92 для red)
            other_id = await _publish_found_with_photos(
                db, source, author_actor, "c-a", photos, "папка синяя, N301", ("orange",)
            )
            assert await index_missing_embeddings(db, store, embedder, limit=20) == 3

            s3_before = set(store.objects)
            drafts_before = await conn.scalar(text("SELECT count(*) FROM drafts"))
            listings_before = await conn.scalar(text("SELECT count(*) FROM listings"))

            # 1) 3-кадровый запрос [green, orange, red] где только 3-й кадр (red) совпадает со 2-м кадром target_id
            #    (слабые ракурсы green/orange не должны обнулить совпадение, но orange совпадёт с other_id ->
            #     используем порог и кадры так, чтобы только red совпал с target_id!)
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id=:id"), {"id": other_id}
            )
            await _send(db, target, seeker_actor, "c-s", photos, visual, action="l:photo")
            alb3 = f"alb3-{uuid4().hex[:8]}"
            ev3 = Event(
                target,
                seeker_actor,
                "c-s",
                uuid4().hex,
                files=("green", "orange", "red"),
                album=alb3 if target == "telegram" else None,
                extra_keys=("ek-2", "ek-3") if target == "telegram" else (),
            )
            res3 = await dispatch(db, ev3, photos, visual)
            assert res3 is not None and res3.stream is not None
            assert list(res3.stream.card_ids) == [target_id]
            card_hit = res3.messages[1]
            assert card_hit.listing_id == target_id
            assert card_hit.photo_ref == (target_id, 1, 2)
            assert card_hit.image == prepare(raw_imgs["red"]).full

            # повтор события (основного ключа И дополнительного ключа медиагруппы) не даёт второй выдачи
            assert await dispatch(db, ev3, photos, visual) is None
            if target == "telegram":
                replay_extra = Event(
                    target,
                    seeker_actor,
                    "c-s",
                    "ek-2",
                    files=("orange",),
                    album=alb3,
                )
                assert await dispatch(db, replay_extra, photos, visual) is None
                # запоздавший кадр (даже после смены фильтра!) не запускает вторую выдачу и не создаёт черновик
                await _send(
                    db,
                    target,
                    seeker_actor,
                    "c-s",
                    photos,
                    visual,
                    action=next(
                        b.action for b in res3.buttons if b.action.endswith(":campus:dukat")
                    ),
                )
                late_frame = Event(
                    target,
                    seeker_actor,
                    "c-s",
                    uuid4().hex,
                    files=("red",),
                    album=alb3,
                )
                assert await dispatch(db, late_frame, photos, visual) is None
                assert await conn.scalar(text("SELECT count(*) FROM drafts")) == drafts_before

            # 2) одиночное фото и два фото; повторы одного снимка не повышают оценку (orange vs red < 0.92)
            await _send(db, target, seeker_actor, "c-s", photos, visual, action="l:photo")
            one_ok = await _send(db, target, seeker_actor, "c-s", photos, visual, files=("red",))
            assert one_ok is not None and one_ok.stream is not None
            assert list(one_ok.stream.card_ids) == [target_id]

            await _send(db, target, seeker_actor, "c-s", photos, visual, action="l:photo")
            two_ok = await _send(
                db, target, seeker_actor, "c-s", photos, visual, files=("green", "red")
            )
            assert two_ok is not None and two_ok.stream is not None
            assert list(two_ok.stream.card_ids) == [target_id]

            # 3 повтора одного слабого снимка (orange) НЕ повышают оценку выше порога 0.92
            await _send(db, target, seeker_actor, "c-s", photos, visual, action="l:photo")
            calls_before_dup = len(embedder.calls)
            dup_weak = await _send(
                db,
                target,
                seeker_actor,
                "c-s",
                photos,
                visual,
                files=("orange", "orange", "orange"),
            )
            assert dup_weak is not None and "похожих находок не нашлось" in dup_weak.text
            assert (
                len(embedder.calls) == calls_before_dup + 1
            )  # одинаковые байты не считались трижды

            # 3) четыре вложения -> отказ БЕЗ скачивания и вызовов модели, просит выбрать до трёх
            await _send(db, target, seeker_actor, "c-s", photos, visual, action="l:photo")
            f_before, e_before = len(fetch_calls), len(embedder.calls)
            too_many = await _send(
                db,
                target,
                seeker_actor,
                "c-s",
                photos,
                visual,
                files=("green", "orange", "red", "blue"),
            )
            assert too_many is not None and too_many.step == "lphoto"
            assert "от 1 до 3" in too_many.text
            assert len(fetch_calls) == f_before and len(embedder.calls) == e_before

            # 4) частичный сбой: 2 читаемых + 1 битое фото -> сообщает «использовал 2 из 3 фото» и ищет по ним
            partial = await _send(
                db,
                target,
                seeker_actor,
                "c-s",
                photos,
                visual,
                files=("corrupt", "green", "red"),
            )
            assert partial is not None and partial.stream is not None
            assert list(partial.stream.card_ids) == [target_id]
            assert "использовал 2 из 3 фото" in partial.messages[0].text

            # в time смешанный пост (2 jpeg + 1 pdf) парсится с unsupported_count=1 и тоже работает частично!
            if target == "time":
                await _send(db, target, seeker_actor, "c-s", photos, visual, action="l:photo")
                mixed_post = {
                    "id": uuid4().hex,
                    "user_id": seeker_actor,
                    "channel_id": "c-s",
                    "message": "",
                    "file_ids": ["green", "red", "doc_pdf"],
                    "metadata": {
                        "files": [
                            {"id": "green", "mime_type": "image/jpeg", "name": "a.jpg"},
                            {"id": "red", "mime_type": "image/jpeg", "name": "b.jpg"},
                            {"id": "doc_pdf", "mime_type": "application/pdf", "name": "c.pdf"},
                        ]
                    },
                }
                mixed_ev = time_adapter.parse(
                    json.dumps(
                        {
                            "event": "posted",
                            "data": {"channel_type": "D", "post": json.dumps(mixed_post)},
                        }
                    ),
                    "bot-id",
                )
                assert mixed_ev is not None
                assert mixed_ev.files == ("green", "red") and mixed_ev.unsupported_count == 1
                mixed_res = await dispatch(db, mixed_ev, photos, visual)
                assert mixed_res is not None and mixed_res.stream is not None
                assert list(mixed_res.stream.card_ids) == [target_id]
                assert "использовал 2 из 3 фото" in mixed_res.messages[0].text

            # 5) подпись «пропуск» на последнем кадре группы -> 0 скачиваний и 0 вызовов модели!
            await _send(db, target, seeker_actor, "c-s", photos, visual, action="l:photo")
            f_before, e_before = len(fetch_calls), len(embedder.calls)
            doc_group = Event(
                target,
                seeker_actor,
                "c-s",
                uuid4().hex,
                "пропуск цу",
                files=("green", "orange", "red"),
                captions=("чёрный чехол", "пропуск цу"),
                album=f"doc-{uuid4().hex[:8]}" if target == "telegram" else None,
            )
            doc_res = await dispatch(db, doc_group, photos, visual)
            assert doc_res is not None
            assert "документы, пропуска и карты не ищем по фото" in doc_res.text
            assert len(fetch_calls) == f_before and len(embedder.calls) == e_before

            # 6) отмена во время выполнения поиска (параллельный клик «назад»/«в меню»/«другое фото»):
            #    устаревший результат НЕ доставляется!
            gate = asyncio.Event()
            started = asyncio.Event()

            async def slow_fetch(ref: str) -> bytes:
                started.set()
                await gate.wait()
                return raw_imgs[ref]

            slow_photos = Photos(store, slow_fetch)
            await _send(db, target, seeker_actor, "c-s", photos, visual, action="l:photo")
            in_flight = asyncio.create_task(
                _send(db, target, seeker_actor, "c-s", slow_photos, visual, files=("red",))
            )
            await started.wait()
            # пользователь жмёт «в меню» пока поиск ещё идёт
            cancelled_screen = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action="home"
            )
            assert cancelled_screen is not None and cancelled_screen.step == "home"
            gate.set()
            stale_result = await in_flight
            assert stale_result is None

            # «другое фото» начинает чистый запрос
            fresh_prompt = await _send(
                db, target, seeker_actor, "c-s", photos, visual, action="l:photo"
            )
            assert fresh_prompt is not None and fresh_prompt.step == "lphoto"
            clean_res = await _send(db, target, seeker_actor, "c-s", photos, visual, files=("red",))
            assert clean_res is not None and clean_res.stream is not None
            assert list(clean_res.stream.card_ids) == [target_id]

            # приватность: ничего лишнего не создано, временные файлы удалены
            assert set(store.objects) == s3_before
            assert await conn.scalar(text("SELECT count(*) FROM drafts")) == drafts_before
            assert await conn.scalar(text("SELECT count(*) FROM listings")) == listings_before
            assert all(not p.exists() for p in embedder.calls)
        finally:
            await tx.rollback()


async def test_415_telegram_media_group_collector_and_poll_loop(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """4.15: сбор медиагруппы telegram между соседними get_updates, 2 пользователя, отдельные фото, отмена, пропуск."""
    import asyncio
    from unittest.mock import MagicMock

    from aiogram.types import Update

    from app.adapters import telegram
    from app.run import poll

    def photo_upd(
        uid: int,
        user_id: int,
        file_id: str,
        *,
        album: str | None = None,
        caption: str = "",
    ) -> Update:
        msg: dict[str, object] = {
            "message_id": uid + 100,
            "date": 100,
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "first_name": f"u{user_id}"},
            "photo": [
                {"file_id": file_id, "file_unique_id": f"u-{file_id}", "width": 32, "height": 32}
            ],
        }
        if album is not None:
            msg["media_group_id"] = album
        if caption:
            msg["caption"] = caption
        return Update.model_validate({"update_id": uid, "message": msg})

    def cb_upd(uid: int, user_id: int, data: str) -> Update:
        return Update.model_validate(
            {
                "update_id": uid,
                "callback_query": {
                    "id": f"cb-{uid}",
                    "from": {"id": user_id, "is_bot": False, "first_name": f"u{user_id}"},
                    "chat_instance": "c",
                    "message": {
                        "message_id": 999,
                        "date": 100,
                        "chat": {"id": user_id, "type": "private"},
                        "from": {"id": 88, "is_bot": True, "first_name": "bot"},
                        "text": "screen",
                    },
                    "data": data,
                },
            }
        )

    # 1) юнит-проверка MediaGroupCollector: два одновременных альбома разных пользователей,
    #    отдельные сообщения без album не объединяются, дубль update_id игнорируется, отмена сбрасывает буфер
    now_t = [0.0]
    col = telegram.MediaGroupCollector(debounce=0.5, max_wait=1.5, clock=lambda: now_t[0])

    # пользователь 101: кадры 1 и 2 альбома A; пользователь 202: кадр 1 альбома B
    e1 = telegram.parse(photo_upd(1, 101, "a1", album="grpA"), 88)
    e2 = telegram.parse(photo_upd(2, 202, "b1", album="grpB"), 88)
    e3 = telegram.parse(photo_upd(3, 101, "a2", album="grpA"), 88)
    assert e1 and e2 and e3
    assert col.push(e1, photo_upd(1, 101, "a1", album="grpA")) == []
    assert col.push(e2, photo_upd(2, 202, "b1", album="grpB")) == []
    # дубль update_id=1 игнорируется
    assert col.push(e1, photo_upd(1, 101, "a1", album="grpA")) == []
    now_t[0] = 0.2
    assert col.push(e3, photo_upd(3, 101, "a2", album="grpA")) == []
    # кадр 3 с подписью «пропуск» на последнем кадре у 101, и кадр 2 у 202
    now_t[0] = 0.4
    e4 = telegram.parse(photo_upd(4, 101, "a3", album="grpA", caption="пропуск"), 88)
    e5 = telegram.parse(photo_upd(5, 202, "b2", album="grpB", caption="красный термос"), 88)
    assert e4 and e5
    assert col.push(e4, photo_upd(4, 101, "a3", album="grpA", caption="пропуск")) == []
    assert col.push(e5, photo_upd(5, 202, "b2", album="grpB", caption="красный термос")) == []

    # отдельные сообщения без media_group_id от пользователя 303 НЕ объединяются
    s1 = telegram.parse(photo_upd(6, 303, "solo1"), 88)
    s2 = telegram.parse(photo_upd(7, 303, "solo2"), 88)
    assert s1 and s2
    r1 = col.push(s1, photo_upd(6, 303, "solo1"))
    r2 = col.push(s2, photo_upd(7, 303, "solo2"))
    assert len(r1) == 1 and r1[0][0].files == ("solo1",)
    assert len(r2) == 1 and r2[0][0].files == ("solo2",)

    # после debounce оба альбома выходят порознь, каждый со всеми файлами и подписями
    now_t[0] = 1.0
    flushed = col.flush_due()
    assert len(flushed) == 2
    by_actor = {ev.actor: ev for ev, _ in flushed}
    assert by_actor["101"].files == ("a1", "a2", "a3")
    assert by_actor["101"].captions == ("пропуск",)
    assert by_actor["101"].extra_keys == ("3", "4")
    assert by_actor["202"].files == ("b1", "b2")
    assert by_actor["202"].captions == ("красный термос",)

    # отмена кнопкой «назад» сбрасывает буферизованный альбом и глушит поздний кадр того же альбома
    now_t[0] = 2.0
    c1 = telegram.parse(photo_upd(10, 404, "c1", album="grpC"), 88)
    cancel_ev = telegram.parse(cb_upd(11, 404, "lost"), 88)
    c2 = telegram.parse(photo_upd(12, 404, "c2", album="grpC"), 88)
    assert c1 and cancel_ev and c2
    assert col.push(c1, photo_upd(10, 404, "c1", album="grpC")) == []
    out_cancel = col.push(cancel_ev, cb_upd(11, 404, "lost"))
    assert len(out_cancel) == 1 and out_cancel[0][0].action == "lost"
    assert col.push(c2, photo_upd(12, 404, "c2", album="grpC")) == []
    now_t[0] = 5.0
    assert col.flush_due() == []

    # ограничение по max_wait сбрасывает альбом, даже если кадры приходят чаще debounce
    now_t[0] = 10.0
    m1 = telegram.parse(photo_upd(20, 505, "m1", album="grpM"), 88)
    m2 = telegram.parse(photo_upd(21, 505, "m2", album="grpM"), 88)
    m3 = telegram.parse(photo_upd(22, 505, "m3", album="grpM"), 88)
    assert m1 and m2 and m3
    assert col.push(m1, photo_upd(20, 505, "m1", album="grpM")) == []
    now_t[0] = 10.4
    assert col.push(m2, photo_upd(21, 505, "m2", album="grpM")) == []
    now_t[0] = 11.6  # > max_wait (1.5s)
    res_max = col.push(m3, photo_upd(22, 505, "m3", album="grpM"))
    assert len(res_max) == 1 and res_max[0][0].files == ("m1", "m2", "m3")

    # 2) проверка цикла poll() в app/run.py: кадры одной медиагруппы из соседних ответов get_updates
    #    склеиваются в один вызов dispatch, а подпись «пропуск» на 3-м кадре блокирует скачивания и модель!
    raw_imgs = {"green": picture("green"), "blue": picture("blue"), "red": picture("red")}
    fetch_log: list[str] = []
    store = MemoryStore()

    async def fake_download(_bot: object, fid: str) -> bytes:
        fetch_log.append(fid)
        return raw_imgs[fid]

    embedder = FakeEmbedder("fake-poll-415")
    visual = VisualSearch(embedder, threshold=0.92)
    photos = Photos(store, lambda fid: fake_download(None, fid))

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            uid_a = 7004151
            uid_b = 7004152
            target_id = await _publish_found_with_photos(
                db, "time", uuid4().hex, "c-pub", photos, "термос 415, B528", ("blue", "red")
            )
            assert await index_missing_embeddings(db, store, embedder, limit=10) == 2

            # переводим обоих пользователей на экран «по фото»
            await _send(db, "telegram", str(uid_a), str(uid_a), photos, visual, action="l:photo")
            await _send(db, "telegram", str(uid_b), str(uid_b), photos, visual, action="l:photo")

            # соседние ответы get_updates:
            # poll 1: uid_a (кадр 1 + 2), uid_b (кадр 1)
            # poll 2: uid_a (кадр 3 = red), uid_b (кадр 2 + кадр 3 с подписью «пропуск»)
            # poll 3..N: пусто (ждём debounce и останавливаем цикл)
            batches: list[list[Update]] = [
                [
                    photo_upd(101, uid_a, "green", album="pollA"),
                    photo_upd(102, uid_b, "green", album="pollB"),
                    photo_upd(103, uid_a, "blue", album="pollA"),
                ],
                [
                    photo_upd(104, uid_a, "red", album="pollA"),
                    photo_upd(105, uid_b, "blue", album="pollB"),
                    photo_upd(106, uid_b, "red", album="pollB", caption="пропуск"),
                ],
                [],
                [],
                [],
            ]
            poll_idx = 0
            sent_by_chat: dict[int, list[str]] = {uid_a: [], uid_b: []}

            async def fake_get_updates(**kwargs: object) -> list[Update]:
                nonlocal poll_idx
                if poll_idx >= len(batches):
                    raise asyncio.CancelledError
                out = batches[poll_idx]
                poll_idx += 1
                return out

            bot_mock = MagicMock()
            bot_mock.id = 88
            bot_mock.__aenter__ = AsyncMock(return_value=bot_mock)
            bot_mock.__aexit__ = AsyncMock(return_value=None)
            bot_mock.get_updates = AsyncMock(side_effect=fake_get_updates)
            bot_mock.send_message = AsyncMock(
                side_effect=lambda cid, txt, **kw: sent_by_chat[int(cid)].append(str(txt))
            )
            bot_mock.send_photo = AsyncMock(
                side_effect=lambda cid, _ph, caption="", **kw: sent_by_chat[int(cid)].append(
                    str(caption)
                )
            )
            bot_mock.answer_callback_query = AsyncMock()

            from pydantic import SecretStr

            monkeypatch.setattr("app.run.Bot", lambda _tok: bot_mock)
            monkeypatch.setattr(Photos, "configured", classmethod(lambda cls, s, f: photos))
            monkeypatch.setattr(VisualSearch, "configured", classmethod(lambda cls, s: visual))
            monkeypatch.setattr("app.run.start_cleanup", lambda *a, **kw: None)

            fetch_log.clear()
            emb_before = len(embedder.calls)
            with pytest.raises(asyncio.CancelledError):
                await poll(
                    Settings(telegram_bot_token=SecretStr("123:test")),
                    db,
                    group_debounce=0.05,
                    group_max_wait=0.3,
                )

            # uid_a получил ровно одну выдачу с target_id (2-й кадр)
            assert any(f"№{target_id}" in m for m in sent_by_chat[uid_a])
            assert sum("похожие находки" in m for m in sent_by_chat[uid_a]) == 1
            # uid_b получил отказ по документу на 3-м кадре — его файлы НЕ скачивались!
            assert any("документы, пропуска и карты" in m for m in sent_by_chat[uid_b])
            # скачивались только 3 кадра uid_a (не 6!) и модель вызывалась только для uid_a (3 раза)!
            assert len(fetch_log) == 3
            assert len(embedder.calls) - emb_before == 3
        finally:
            await tx.rollback()


@pytest.mark.parametrize("platform", ["telegram", "time"])
@pytest.mark.parametrize("mode", ["cancel", "second"])
async def test_415_inbox_cancel_and_second_photo_during_processing(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    platform: Platform,
    mode: str,
) -> None:
    """4.15: отмена текстом «меню» и второе отдельное фото во время загрузки не дают лишней выдачи и не создают черновик."""
    import json
    from unittest.mock import MagicMock

    from aiogram.types import Update
    from pydantic import SecretStr

    from app.run import listen, poll
    from tests.test_adapters import tg_update

    raw_imgs = {"green": picture("green"), "red": picture("red")}
    embedder = FakeEmbedder("fake-inbox-415")
    vis = VisualSearch(embedder, threshold=0.92)
    store = MemoryStore()
    user = uuid4().int % (10**12)
    other_user = user + 1

    def make_event(actor_id: int, idx: int, *, ref: str = "", text_val: str = "") -> object:
        is_photo = bool(ref)
        if platform == "time":
            post = {
                "user_id": str(actor_id),
                "channel_id": str(actor_id),
                "id": uuid4().hex,
                "message": text_val,
                "file_ids": [ref] if is_photo else [],
            }
            return json.dumps(
                {
                    "event": "posted",
                    "data": {
                        "channel_type": "D",
                        "sender_name": "test",
                        "post": json.dumps(post),
                    },
                }
            )
        data = tg_update(with_photo=is_photo).model_dump(by_alias=True, exclude_none=True)
        m = data["message"]
        m["from"]["id"] = actor_id
        m["chat"]["id"] = actor_id
        m["message_id"] = 20 + idx
        data["update_id"] = 200 + idx
        m.pop("caption", None)
        if is_photo:
            m["photo"][0]["file_id"] = ref
        else:
            m["text"] = text_val
        return Update.model_validate(data)

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            pub_photos = Photos(store, AsyncMock(side_effect=lambda fid: raw_imgs[fid]))
            green_id = await _publish_found_with_photos(
                db, "time", uuid4().hex, "c-pub", pub_photos, "зелёный термос, B528", ("green",)
            )
            red_id = await _publish_found_with_photos(
                db, "telegram", uuid4().hex, "c-pub", pub_photos, "красный рюкзак, N301", ("red",)
            )
            assert await index_missing_embeddings(db, store, embedder, limit=10) == 2

            # оба пользователя на экране «по фото»
            await _send(db, platform, str(user), str(user), pub_photos, vis, action="l:photo")
            await _send(
                db, platform, str(other_user), str(other_user), pub_photos, vis, action="l:photo"
            )

            pending: list[object] = [
                make_event(user, 0, ref="first_green"),
                make_event(other_user, 1, ref="other_red"),
            ]
            delivered_by_actor: dict[str, list[Screen]] = {str(user): [], str(other_user): []}

            async def slow_download(fid: str) -> bytes:
                if fid == "first_green":
                    if mode == "cancel":
                        pending.append(make_event(user, 2, text_val="меню"))
                    else:
                        pending.append(make_event(user, 2, ref="second_red"))
                    await asyncio.sleep(0.15)
                    return raw_imgs["green"]
                return raw_imgs["red"]

            ph = Photos(store, slow_download)

            async def fake_updates(**_kw: object) -> list[object]:
                if pending:
                    return [pending.pop(0)]
                raise asyncio.CancelledError

            async def fake_incoming() -> AsyncIterator[object]:
                while pending:
                    yield pending.pop(0)
                raise asyncio.CancelledError

            async def capture(*args: object, **_kwargs: object) -> None:
                ev = args[1]
                sc = args[3] if platform == "telegram" else args[2]
                assert isinstance(ev, Event) and isinstance(sc, Screen)
                delivered_by_actor[ev.actor].append(sc)

            bot = MagicMock()
            bot.id = 88
            bot.__aenter__ = AsyncMock(return_value=bot)
            bot.__aexit__ = AsyncMock(return_value=None)
            bot.get_updates = AsyncMock(side_effect=fake_updates)
            socket = MagicMock()
            socket.__aenter__ = AsyncMock(return_value=fake_incoming())
            socket.__aexit__ = AsyncMock(return_value=None)

            monkeypatch.setattr("app.run.Bot", lambda _tok: bot)
            monkeypatch.setattr("app.run.time.client", lambda _s: bot)
            monkeypatch.setattr("app.run.time.socket", lambda _api: socket)
            monkeypatch.setattr("app.run.time.identity", AsyncMock(return_value="bot"))
            monkeypatch.setattr(Photos, "configured", classmethod(lambda cls, s, f: ph))
            monkeypatch.setattr(VisualSearch, "configured", classmethod(lambda cls, s: vis))
            monkeypatch.setattr("app.run.start_cleanup", lambda *_a, **_kw: None)
            monkeypatch.setattr("app.run." + platform + ".reply", capture)

            drafts_before = await conn.scalar(text("SELECT count(*) FROM drafts"))
            listings_before = await conn.scalar(text("SELECT count(*) FROM listings"))

            with pytest.raises(asyncio.CancelledError):
                await (poll if platform == "telegram" else listen)(
                    Settings(telegram_bot_token=SecretStr("123:test")), db
                )

            drafts_after = await conn.scalar(text("SELECT count(*) FROM drafts"))
            listings_after = await conn.scalar(text("SELECT count(*) FROM listings"))
            assert drafts_after == drafts_before
            assert listings_after == listings_before

            # второй пользователь не пострадал от действий первого и получил свою находку red_id
            other_screens = delivered_by_actor[str(other_user)]
            assert [s.step.split(":")[0] for s in other_screens] == ["browse"]
            assert other_screens[0].stream and other_screens[0].stream.card_ids == (red_id,)

            user_screens = delivered_by_actor[str(user)]
            if mode == "cancel":
                assert [s.step.split(":")[0] for s in user_screens] == ["home"]
            else:
                # второе отдельное фото заменило первое без склейки и без создания черновика: только red_id, не green_id!
                assert [s.step.split(":")[0] for s in user_screens] == ["browse"]
                assert user_screens[0].stream and user_screens[0].stream.card_ids == (red_id,)
                assert green_id not in user_screens[0].stream.card_ids
        finally:
            await tx.rollback()


@pytest.mark.parametrize("platform", ["telegram", "time"])
@pytest.mark.parametrize("mode", ["duplicate", "old_duplicate", "repeat_after"])
async def test_415_inbox_replay_duplicate_does_not_cancel_active_search(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    platform: Platform,
    mode: str,
) -> None:
    """4.15: повторная доставка текущего или старого события во время поиска не отменяет активную задачу и даёт ровно одну выдачу."""
    import json
    from unittest.mock import MagicMock

    from aiogram.types import Update
    from pydantic import SecretStr

    from app.run import listen, poll
    from tests.test_adapters import tg_update

    raw_imgs = {"red": picture("red")}
    embedder = FakeEmbedder("fake-replay-415")
    vis = VisualSearch(embedder, threshold=0.92)
    store = MemoryStore()
    user = uuid4().int % (10**12)

    def make_event(idx: int, *, ref: str = "", text_val: str = "") -> object:
        is_photo = bool(ref)
        if platform == "time":
            post = {
                "user_id": str(user),
                "channel_id": str(user),
                "id": uuid4().hex,
                "message": text_val,
                "file_ids": [ref] if is_photo else [],
            }
            return json.dumps(
                {
                    "event": "posted",
                    "data": {
                        "channel_type": "D",
                        "sender_name": "test",
                        "post": json.dumps(post),
                    },
                }
            )
        data = tg_update(with_photo=is_photo).model_dump(by_alias=True, exclude_none=True)
        m = data["message"]
        m["from"]["id"] = user
        m["chat"]["id"] = user
        m["message_id"] = 30 + idx
        data["update_id"] = 300 + idx
        m.pop("caption", None)
        if is_photo:
            m["photo"][0]["file_id"] = ref
        else:
            m["text"] = text_val
        return Update.model_validate(data)

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            pub_photos = Photos(store, AsyncMock(side_effect=lambda fid: raw_imgs[fid]))
            red_id = await _publish_found_with_photos(
                db, "telegram", uuid4().hex, "c-pub", pub_photos, "красный рюкзак, N301", ("red",)
            )
            assert await index_missing_embeddings(db, store, embedder, limit=10) == 1
            await _send(db, platform, str(user), str(user), pub_photos, vis, action="l:photo")

            first = make_event(0, ref="pic_red")
            old_menu = make_event(1, text_val="меню")
            if mode == "old_duplicate":
                old_id = (
                    json.loads(json.loads(str(old_menu))["data"]["post"])["id"]
                    if platform == "time"
                    else str(old_menu.update_id)  # type: ignore[attr-defined]
                )
                await conn.execute(
                    text("""
                        INSERT INTO processed_events(account_id, event_id)
                        SELECT id, :eid FROM user_accounts
                        WHERE platform=:p AND external_id=:uid
                        ON CONFLICT DO NOTHING
                    """),
                    {"p": platform, "eid": old_id, "uid": str(user)},
                )

            pending: list[object] = [first]
            delivered: list[Screen] = []
            done = asyncio.Event()
            replayed_after = False

            async def slow_download(_fid: str) -> bytes:
                if mode == "duplicate":
                    pending.append(first)
                elif mode == "old_duplicate":
                    pending.append(old_menu)
                await asyncio.sleep(0.15)
                return raw_imgs["red"]

            ph = Photos(store, slow_download)

            async def fake_updates(**_kw: object) -> list[object]:
                nonlocal replayed_after
                if mode == "repeat_after" and not pending and not replayed_after:
                    await asyncio.wait_for(done.wait(), timeout=3)
                    replayed_after = True
                    return [first]
                if pending:
                    return [pending.pop(0)]
                raise asyncio.CancelledError

            async def fake_incoming() -> AsyncIterator[object]:
                while pending:
                    yield pending.pop(0)
                if mode == "repeat_after":
                    await asyncio.wait_for(done.wait(), timeout=3)
                    yield first
                raise asyncio.CancelledError

            async def capture(*args: object, **_kwargs: object) -> None:
                sc = args[3] if platform == "telegram" else args[2]
                assert isinstance(sc, Screen)
                delivered.append(sc)
                done.set()

            bot = MagicMock()
            bot.id = 88
            bot.__aenter__ = AsyncMock(return_value=bot)
            bot.__aexit__ = AsyncMock(return_value=None)
            bot.get_updates = AsyncMock(side_effect=fake_updates)
            socket = MagicMock()
            socket.__aenter__ = AsyncMock(return_value=fake_incoming())
            socket.__aexit__ = AsyncMock(return_value=None)

            monkeypatch.setattr("app.run.Bot", lambda _tok: bot)
            monkeypatch.setattr("app.run.time.client", lambda _s: bot)
            monkeypatch.setattr("app.run.time.socket", lambda _api: socket)
            monkeypatch.setattr("app.run.time.identity", AsyncMock(return_value="bot"))
            monkeypatch.setattr(Photos, "configured", classmethod(lambda cls, s, f: ph))
            monkeypatch.setattr(VisualSearch, "configured", classmethod(lambda cls, s: vis))
            monkeypatch.setattr("app.run.start_cleanup", lambda *_a, **_kw: None)
            monkeypatch.setattr("app.run." + platform + ".reply", capture)

            drafts_before = await conn.scalar(text("SELECT count(*) FROM drafts"))
            listings_before = await conn.scalar(text("SELECT count(*) FROM listings"))

            with pytest.raises(asyncio.CancelledError):
                await (poll if platform == "telegram" else listen)(
                    Settings(telegram_bot_token=SecretStr("123:test")), db
                )

            assert await conn.scalar(text("SELECT count(*) FROM drafts")) == drafts_before
            assert await conn.scalar(text("SELECT count(*) FROM listings")) == listings_before
            assert [s.step.split(":")[0] for s in delivered] == ["browse"]
            assert delivered[0].stream and delivered[0].stream.card_ids == (red_id,)
            row = (
                await conn.execute(
                    text("""
                        SELECT step, (pending_reply ? 'visual_req') AS has_req
                        FROM user_accounts WHERE platform=:p AND external_id=:uid
                    """),
                    {"p": platform, "uid": str(user)},
                )
            ).one()
            assert row.step.startswith("browse:") and not row.has_req
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_416_caption_reranking_case_yo_missing_brand_typo_threshold_and_privacy(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """4.16: переранжирование близких кандидатов по подписи, без подписи, регистр, е/ё, без марки, опечатка, порог, приватность."""
    raw_imgs = {
        "dark_red": picture("#c81e1e"),  # визуально чуть ближе к query_red
        "red_orange": picture("#d8381e"),  # визуально чуть дальше, но оба >= 0.90
        "blue": picture("blue"),  # ниже порога (< 0.90)
    }
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: raw_imgs[ref]))
    embedder = FakeEmbedder("fake-416")
    visual = VisualSearch(embedder, threshold=0.90, max_results=50)

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = uuid4().hex
            seeker = uuid4().hex

            # 1) два визуально близких термоса: distractor_id чуть ближе визуально (dark_red),
            #    target_id чуть дальше (red_orange), но оба выше порога 0.90!
            distractor_id = await _publish_found_with_photos(
                db, source, author, "c-a", photos, "синий термос, B528", ("dark_red",)
            )
            target_id = await _publish_found_with_photos(
                db,
                source,
                author,
                "c-a",
                photos,
                "чёрный термос stanley с белой наклейкой, N301",
                ("red_orange",),
            )
            # 2) визуально далёкая вещь (blue < 0.90) с 100% точным совпадением текста — не должна попасть в выдачу!
            below_threshold_id = await _publish_found_with_photos(
                db,
                source,
                author,
                "c-a",
                photos,
                "чёрный термос stanley с белой наклейкой, B511",
                ("blue",),
            )
            # 3) закрытые поля (private_note / storage_info.question) не должны влиять на сортировку!
            await conn.execute(
                text("""
                    UPDATE listings
                    SET private_note = 'чёрный термос stanley с белой наклейкой',
                        storage_info = jsonb_set(storage_info, '{question}', '"чёрный термос stanley с белой наклейкой"'::jsonb, true)
                    WHERE id = :id
                """),
                {"id": distractor_id},
            )
            assert await index_missing_embeddings(db, store, embedder, limit=10) == 3

            # без подписи: сохраняется чистый визуальный порядок (distractor_id > target_id), below_threshold_id отсутствует
            await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
            no_cap = await _send(db, target, seeker, "c-s", photos, visual, files=("dark_red",))
            assert no_cap is not None and no_cap.stream is not None
            assert list(no_cap.stream.card_ids) == [distractor_id, target_id]
            assert below_threshold_id not in no_cap.stream.card_ids

            # с подписью «чёрный термос stanley с белой наклейкой» target_id поднимается на 1-е место!
            # (при этом private_note/question у distractor_id НЕ учитываются, а below_threshold_id не появляется!)
            for caption_variant in (
                "чёрный термос stanley с белой наклейкой",
                "ЧЁРНЫЙ ТЕРМОС STANLEY С БЕЛОЙ НАКЛЕЙКОЙ",
                "черный термос stanley с белой наклейкой",
                "черный термос стэнли с белой наклейкой",
                "чёрный термос unknownbrand с белой наклейкой",
            ):
                await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
                with_cap = await _send(
                    db, target, seeker, "c-s", photos, visual, caption_variant, files=("dark_red",)
                )
                assert with_cap is not None and with_cap.stream is not None
                assert list(with_cap.stream.card_ids) == [target_id, distractor_id], caption_variant
                assert below_threshold_id not in with_cap.stream.card_ids

            # приватность: подпись запроса не сохранена в catalog_views.filters и pending_reply
            stored_filters = await conn.scalar(
                text("""
                    SELECT v.filters::text FROM catalog_views v
                    JOIN user_accounts a ON a.id = v.account_id
                    WHERE a.platform = :p AND a.external_id = :e
                """),
                {"p": target, "e": seeker},
            )
            stored_pending = await conn.scalar(
                text(
                    "SELECT pending_reply::text FROM user_accounts WHERE platform = :p AND external_id = :e"
                ),
                {"p": target, "e": seeker},
            )
            assert "наклейк" not in str(stored_filters or "")
            assert "stanley" not in str(stored_filters or "")
            assert "наклейк" not in str(stored_pending or "")

            # отсутствие марки у автора: даже если автор не указал stanley, остальные признаки поднимают target_id!
            await conn.execute(
                text(
                    "UPDATE listings SET title = 'чёрный термос с белой наклейкой' WHERE id = :id"
                ),
                {"id": target_id},
            )
            await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
            no_brand = await _send(
                db,
                target,
                seeker,
                "c-s",
                photos,
                visual,
                "чёрный термос stanley с белой наклейкой",
                files=("dark_red",),
            )
            assert no_brand is not None and no_brand.stream is not None
            assert list(no_brand.stream.card_ids) == [target_id, distractor_id]

            # опечатка в описании автора («черный термас с белой наклейка»): всё равно поднимает target_id!
            await conn.execute(
                text("UPDATE listings SET title = 'черный термас с белой наклйкой' WHERE id = :id"),
                {"id": target_id},
            )
            await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
            typo_res = await _send(
                db,
                target,
                seeker,
                "c-s",
                photos,
                visual,
                "чёрный термос stanley с белой наклейкой",
                files=("dark_red",),
            )
            assert typo_res is not None and typo_res.stream is not None
            assert list(typo_res.stream.card_ids) == [target_id, distractor_id]

            # если у всех кандидатов визуальное сходство ниже порога, подпись сама по себе не даёт выдачу
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id IN (:a, :b)"),
                {"a": distractor_id, "b": target_id},
            )
            await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
            still_empty = await _send(
                db,
                target,
                seeker,
                "c-s",
                photos,
                visual,
                "чёрный термос stanley с белой наклейкой",
                files=("dark_red",),
            )
            assert still_empty is not None and "похожих находок не нашлось" in still_empty.text
        finally:
            await tx.rollback()


class FakeObjectDetector:
    """управляемый детектор областей для тестов 4.17 (несколько предметов, край кадра, отказ)."""

    def __init__(
        self,
        version: str = "fake-det-v1",
        *,
        boxes: list[tuple[int, int, int, int]] | None = None,
        fail: bool = False,
    ) -> None:
        self._version = version
        self._boxes = boxes or []
        self.fail = fail
        self.calls = 0

    @property
    def detector_version(self) -> str:
        return self._version

    def detect_image(self, img: object, *, max_boxes: int = 4) -> list[object]:
        from app.services.visual_search import DetectedRegion

        self.calls += 1
        if self.fail:
            raise RuntimeError("detector crashed")
        return [DetectedRegion(b, 0.9, "item") for b in self._boxes[:max_boxes]]


def _scene_with_edge_item(
    bg_color: str,
    big_color: str,
    small_color: str,
    *,
    small_box: tuple[int, int, int, int] = (235, 175, 315, 235),
) -> bytes:
    """строит 320x240 сцену: большой предмет в центре + маленький предмет у края на общем фоне."""
    import io

    from PIL import Image, ImageDraw

    im = Image.new("RGB", (320, 240), bg_color)
    d = ImageDraw.Draw(im)
    d.rectangle((20, 15, 220, 195), fill=big_color)
    d.rectangle(small_box, fill=small_color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_417_object_regions_edge_item_caption_fallback_catalog_versioning_and_privacy(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """4.17: маленький предмет у края рядом с крупным, подпись, откат при сбое детектора, версии и приватность."""
    from app.domain.photos import prepare

    small_edge_box = (235, 175, 315, 235)
    big_laptop_box = (20, 15, 220, 195)
    raw_imgs = {
        "red_item": picture("red"),
        "blue_laptop": picture("blue"),
        "desk_scene": _scene_with_edge_item(
            "#206020", "#1030d0", "#e61919", small_box=small_edge_box
        ),
        "same_bg_red": _scene_with_edge_item(
            "#206020", "#206020", "#e61919", small_box=(110, 80, 210, 160)
        ),
        "same_bg_blue": _scene_with_edge_item(
            "#206020", "#206020", "#1030d0", small_box=(110, 80, 210, 160)
        ),
    }
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: raw_imgs[ref]))
    embedder = FakeEmbedder("fake-417")

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = uuid4().hex
            seeker = uuid4().hex

            # в каталоге — красные наушники (target) и синий ноутбук (крупный отвлекатель)
            red_id = await _publish_found_with_photos(
                db, source, author, "c-a", photos, "красные наушники sony, B528", ("red_item",)
            )
            laptop_id = await _publish_found_with_photos(
                db, source, author, "c-a", photos, "синий ноутбук, N301", ("blue_laptop",)
            )
            assert await index_missing_embeddings(db, store, embedder, limit=10) == 2

            s3_before = set(store.objects)
            reg_rows_before = await conn.scalar(
                text("SELECT count(*) FROM photo_region_embeddings")
            )

            # 1) БЕЗ выделения областей полный кадр desk_scene (преобладает синий+зелёный) НЕ находит красные наушники!
            vis_plain = VisualSearch(embedder, threshold=0.92, detector=None)
            await _send(db, target, seeker, "c-s", photos, vis_plain, action="l:photo")
            plain_res = await _send(
                db, target, seeker, "c-s", photos, vis_plain, files=("desk_scene",)
            )
            assert plain_res is not None
            plain_ids = list(plain_res.stream.card_ids) if plain_res.stream else []
            assert red_id not in plain_ids

            # 2) С выделением областей (крупный ноутбук + маленький крайний предмет) находит ОБА,
            #    а подпись «красные наушники sony» поднимает наушники на 1-е место и показывает исходное фото!
            det_multi = FakeObjectDetector("det-v1", boxes=[big_laptop_box, small_edge_box])
            vis_det = VisualSearch(embedder, threshold=0.92, detector=det_multi)  # type: ignore[arg-type]
            await _send(db, target, seeker, "c-s", photos, vis_det, action="l:photo")
            det_res = await _send(
                db,
                target,
                seeker,
                "c-s",
                photos,
                vis_det,
                "красные наушники sony",
                files=("desk_scene",),
            )
            assert det_res is not None and det_res.stream is not None
            assert det_res.stream.card_ids[0] == red_id
            assert laptop_id in det_res.stream.card_ids
            # показывается исходное разрешённое фото находки (не вырезанная область!)
            assert det_res.messages[1].image == prepare(raw_imgs["red_item"]).full

            # 3) при сбое или пустом ответе детектора — мягкий откат на полный кадр (без ошибки!)
            det_broken = FakeObjectDetector("det-v1", fail=True)
            vis_broken = VisualSearch(embedder, threshold=0.92, detector=det_broken)  # type: ignore[arg-type]
            await _send(db, target, seeker, "c-s", photos, vis_broken, action="l:photo")
            fallback_res = await _send(
                db, target, seeker, "c-s", photos, vis_broken, files=("red_item",)
            )
            assert fallback_res is not None and fallback_res.stream is not None
            assert list(fallback_res.stream.card_ids) == [red_id]

            # 4) фоновая индексация областей каталога + проверка несовместимых версий детектора
            #    и подавление общего зелёного фона для разных предметов (same_bg_red vs same_bg_blue)
            await conn.execute(
                text("UPDATE listings SET status='archived' WHERE id IN (:a, :b)"),
                {"a": red_id, "b": laptop_id},
            )
            bg_red_id = await _publish_found_with_photos(
                db,
                source,
                author,
                "c-a",
                photos,
                "красный предмет на столе, B528",
                ("same_bg_red",),
            )
            det_single = FakeObjectDetector("det-v1", boxes=[(110, 80, 210, 160)])
            indexed_n = await index_missing_embeddings(
                db,
                store,
                embedder,
                limit=10,
                detector=det_single,  # type: ignore[arg-type]
            )
            assert indexed_n >= 2  # 1 full + 1 region update
            assert (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM photo_region_embeddings WHERE detector_version='det-v1'"
                    )
                )
                == 1
            )
            # разные предметы на ОДИНАКОВОМ зелёном фоне: с кропами НЕ дают ложного совпадения!
            vis_bg = VisualSearch(embedder, threshold=0.88, detector=det_single)  # type: ignore[arg-type]
            await _send(db, target, seeker, "c-s", photos, vis_bg, action="l:photo")
            diff_item_same_bg = await _send(
                db, target, seeker, "c-s", photos, vis_bg, files=("same_bg_blue",)
            )
            assert (
                diff_item_same_bg is not None
                and "похожих находок не нашлось" in diff_item_same_bg.text
            )
            # тот же красный предмет (даже без зелёного фона — чистый red_item!) находится по кропу каталога!
            await _send(db, target, seeker, "c-s", photos, vis_bg, action="l:photo")
            same_item_diff_bg = await _send(
                db, target, seeker, "c-s", photos, vis_bg, files=("red_item",)
            )
            assert same_item_diff_bg is not None and same_item_diff_bg.stream is not None
            assert list(same_item_diff_bg.stream.card_ids) == [bg_red_id]

            # смена версии детектора (det-v2): старые векторы det-v1 НЕ подмешиваются!
            det_v2 = FakeObjectDetector("det-v2", boxes=[])
            vis_v2 = VisualSearch(embedder, threshold=0.92, detector=det_v2)  # type: ignore[arg-type]
            await _send(db, target, seeker, "c-s", photos, vis_v2, action="l:photo")
            no_mix = await _send(db, target, seeker, "c-s", photos, vis_v2, files=("red_item",))
            assert no_mix is not None and "похожих находок не нашлось" in no_mix.text

            # приватность: кропы запроса не попали в s3 или временные файлы, в таблице только каталожные
            assert all(not p.exists() for p in embedder.calls)
            assert (
                await conn.scalar(text("SELECT count(*) FROM photo_region_embeddings"))
                == (reg_rows_before or 0) + 1
            )
            assert (
                len(store.objects) == len(s3_before) + 1
            )  # только 1 новая каталожная находка bg_red_id
        finally:
            await tx.rollback()


def _load_real_cluttered_desk_sample() -> tuple[Path, Path, bytes, bytes] | None:
    import io
    import json

    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter, ImageOps

    siglip_path = Path(".local/models/siglip2-base/vision_model.onnx")
    det_path = Path(".local/models/dfine-s-obj365/model.onnx")
    cal_manifest = Path(".local/eval_413_cal_v2/manifest.json")
    if not (siglip_path.is_file() and det_path.is_file() and cal_manifest.is_file()):
        return None
    manifest = json.loads(cal_manifest.read_text(encoding="utf-8"))
    pair = manifest["pairs"][0]  # sop_0_0 (высокое сходство на кропе, низкое на полном столе)
    cat_bytes = Path(pair["catalog"]).read_bytes()

    canvas = Image.new("RGB", (640, 480), (172, 138, 100))
    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle(
        (170, 35, 530, 265), radius=12, fill=(38, 42, 48), outline=(140, 145, 155), width=4
    )
    d.rectangle((188, 52, 512, 215), fill=(26, 36, 52))
    d.polygon([(170, 265), (530, 265), (560, 315), (140, 315)], fill=(175, 180, 188))
    d.rounded_rectangle(
        (28, 285, 200, 455), radius=6, fill=(238, 240, 244), outline=(120, 130, 145), width=2
    )
    with Image.open(pair["query"]) as raw_q:
        q_im = (
            ImageOps.exif_transpose(raw_q)
            .convert("RGB")
            .resize((155, 140), Image.Resampling.BICUBIC)
        )
        arr = np.asarray(q_im, dtype=np.float32)
        bg = np.median(arr[:4, :4].reshape(-1, 3), axis=0)
        mask = Image.fromarray(
            ((np.linalg.norm(arr - bg, axis=-1) > 26.0).astype(np.uint8) * 255), "L"
        ).filter(ImageFilter.MaxFilter(3))
        canvas.paste(q_im, (470, 325), mask)
    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=92)
    return siglip_path, det_path, cat_bytes, buf.getvalue()


async def test_417_real_onnx_detector_and_siglip_cluttered_desk(engine: AsyncEngine) -> None:
    """реальный локальный D-FINE-S-Obj365 + SigLIP2-base находит мелкий предмет у края рядом с ноутбуком."""
    loaded = _load_real_cluttered_desk_sample()
    if loaded is None:
        pytest.skip("локальные веса siglip2-base / dfine-s-obj365 или cal_v2 отсутствуют")

    from app.services.visual_search import OnnxDfineObjectDetector, OnnxVisionEmbedder

    siglip_path, det_path, cat_bytes, desk_bytes = loaded

    file_map = {"cat": cat_bytes, "desk": desk_bytes}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: file_map[ref]))
    embedder = OnnxVisionEmbedder(siglip_path, "siglip2-base-v1")
    detector = OnnxDfineObjectDetector(det_path, "dfine-s-obj365-v2", conf_threshold=0.22)

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author, seeker = uuid4().hex, uuid4().hex
            lid = await _publish_found_with_photos(
                db, "telegram", author, "c-a", photos, "вещь на столе, B528", ("cat",)
            )
            assert await index_missing_embeddings(db, store, embedder, limit=10) == 1

            # без детектора полный кадр стола не находит вещь
            vis_plain = VisualSearch(embedder, threshold=0.79, detector=None)
            await _send(db, "time", seeker, "c-s", photos, vis_plain, action="l:photo")
            plain = await _send(db, "time", seeker, "c-s", photos, vis_plain, files=("desk",))
            assert plain is not None and "похожих находок не нашлось" in plain.text

            # с локальным D-FINE-S-Obj365 находит вещь на 1-м месте!
            vis_det = VisualSearch(embedder, threshold=0.79, detector=detector)
            await _send(db, "time", seeker, "c-s", photos, vis_det, action="l:photo")
            found = await _send(db, "time", seeker, "c-s", photos, vis_det, files=("desk",))
            assert found is not None and found.stream is not None
            assert list(found.stream.card_ids) == [lid]
        finally:
            await tx.rollback()


async def test_415_417_split_thresholds_single_region_multi_and_repeats(
    engine: AsyncEngine,
) -> None:
    """раздельные пороги: 0.79 полное одиночное, 0.81 вырезки одиночного, 0.82 при 2–3 разных фото; повторы считаются один раз."""
    import math

    from app.services.visual_search import QueryPhotoVectors

    def unit_for_cos(c: float) -> list[float]:
        return [c, math.sqrt(max(0.0, 1.0 - c * c)), 0.0]

    class _UnitEmbedder:
        model_version = "unit-3d-v1"

        def embed_path(self, path: Path) -> list[float]:
            return [1.0, 0.0, 0.0]

    class _StubDetector:
        detector_version = "stub-det-v1"

        def detect_image(self, img: object, *, max_boxes: int = 4) -> list[object]:
            return []

    raw_imgs = {"p": picture("red")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: raw_imgs[ref]))
    vis = VisualSearch(
        _UnitEmbedder(),
        threshold=0.79,
        region_threshold=0.81,
        multi_threshold=0.82,
        detector=_StubDetector(),  # type: ignore[arg-type]
    )

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = uuid4().hex

            async def make_listing(
                desc: str,
                full_cos_list: list[float],
                reg_cos_by_pos: dict[int, list[float]] | None = None,
            ) -> int:
                refs = tuple("p" for _ in full_cos_list)
                lid = await _publish_found_with_photos(
                    db, "telegram", author, "c-pub", photos, desc, refs
                )
                rows = (
                    (
                        await conn.execute(
                            text(
                                "SELECT object_key, position, digest FROM listing_photos WHERE listing_id=:lid ORDER BY position"
                            ),
                            {"lid": lid},
                        )
                    )
                    .mappings()
                    .all()
                )
                for row, c_val in zip(rows, full_cos_list, strict=True):
                    await conn.execute(
                        text("""
                            INSERT INTO photo_embeddings(
                                object_key, model_version, photo_digest, vector, indexed_at,
                                regions_detector_version, regions_digest
                            )
                            VALUES (:k, :mv, :d, :v, now(), :dv, :d)
                        """),
                        {
                            "k": row["object_key"],
                            "mv": "unit-3d-v1",
                            "d": row["digest"],
                            "v": unit_for_cos(c_val),
                            "dv": "stub-det-v1",
                        },
                    )
                    for r_idx, rc in enumerate(
                        (reg_cos_by_pos or {}).get(int(row["position"]), []), 1
                    ):
                        await conn.execute(
                            text("""
                                INSERT INTO photo_region_embeddings(
                                    object_key, region_idx, model_version, detector_version,
                                    photo_digest, vector, indexed_at
                                )
                                VALUES (:k, :idx, :mv, :dv, :d, :v, now())
                            """),
                            {
                                "k": row["object_key"],
                                "idx": r_idx,
                                "mv": "unit-3d-v1",
                                "dv": "stub-det-v1",
                                "d": row["digest"],
                                "v": unit_for_cos(rc),
                            },
                        )
                return lid

            # 1) полные кадры: 0.78 (ниже 0.79), 0.80 (между 0.79 и 0.82), 0.825 (выше 0.82)
            id_078 = await make_listing("чёрный термос stanley, B528", [0.78])
            id_080 = await make_listing("синий термос, N301", [0.80])
            id_0825 = await make_listing("красный рюкзак, B511", [0.825])
            # 2) только вырезка каталога: 0.805 (ниже 0.81) и 0.815 (между 0.81 и 0.82)
            id_reg_0805 = await make_listing("белый пенал, B528", [0.50], {1: [0.805]})
            id_reg_0815 = await make_listing("зелёный пенал, N301", [0.50], {1: [0.815]})
            # 3) двухкадровое объявление: кадр 1 только с непрошедшей вырезкой 0.805, кадр 2 с полным 0.795 -> выбрать кадр 2!
            id_two_frames = await make_listing("серый шарф, B528", [0.50, 0.795], {1: [0.805]})
            # 4) подавление общего фона при одиночном уверенном кропе на обеих сторонах (full=0.95, crop=0.805 vs 0.815)
            id_bg_0805 = await make_listing("фонарик, B528", [0.95], {1: [0.805]})

            q_axis = QueryPhotoVectors(full=[1.0, 0.0, 0.0], regions=())
            q_other = QueryPhotoVectors(full=[0.0, 0.0, 1.0], regions=())
            q_third = QueryPhotoVectors(full=[0.0, 0.0, -1.0], regions=())

            # A. 1 полное фото: проходят >= 0.79 (полные) и >= 0.81 (вырезки каталога)
            res1 = await vis.search_similar_many(conn, [q_axis])
            by_id1 = {m.listing_id: m for m in res1}
            assert id_078 not in by_id1
            assert id_reg_0805 not in by_id1
            assert id_080 in by_id1 and pytest.approx(by_id1[id_080].score, abs=1e-4) == 0.80
            assert id_0825 in by_id1
            assert (
                id_reg_0815 in by_id1
                and pytest.approx(by_id1[id_reg_0815].score, abs=1e-4) == 0.815
            )
            assert id_two_frames in by_id1
            assert by_id1[id_two_frames].photo_position == 2
            assert pytest.approx(by_id1[id_two_frames].score, abs=1e-4) == 0.795

            # B. 1 фото с непрошедшей подписью: подпись НЕ вытаскивает id_078 и НЕ фильтрует несовпадающий цвет id_080
            res1_cap = await vis.search_similar_many(
                conn, [q_axis], caption="чёрный термос stanley"
            )
            ids1_cap = [m.listing_id for m in res1_cap]
            assert id_078 not in ids1_cap
            assert id_080 in ids1_cap  # «синий» не отброшен жёстко при подписи «чёрный»!

            # C. 1 фото с уверенным одиночным кропом на запросе: общий фон 0.95 подавлен, crop 0.805 < 0.81 не проходит, crop 0.815 >= 0.81 проходит
            q_single_conf = QueryPhotoVectors(
                full=[1.0, 0.0, 0.0], regions=([1.0, 0.0, 0.0],), single_confident=True
            )
            res_sc = {m.listing_id: m for m in await vis.search_similar_many(conn, [q_single_conf])}
            assert id_bg_0805 not in res_sc
            assert id_reg_0805 not in res_sc
            assert id_reg_0815 in res_sc

            # D. 2 и 3 разных фото -> общий порог 0.82 для полных кадров И для вырезок (id_080 и id_reg_0815 отсекаются, id_0825 проходит)
            for multi_q in ([q_axis, q_other], [q_axis, q_other, q_third]):
                res_m = {m.listing_id: m for m in await vis.search_similar_many(conn, multi_q)}
                assert id_078 not in res_m
                assert id_080 not in res_m
                assert id_reg_0805 not in res_m
                assert id_reg_0815 not in res_m
                assert id_two_frames not in res_m
                assert id_0825 in res_m

            # E. повторы одного снимка учитываются один раз (остаются пороги 0.79 / 0.81!)
            res_dup = {
                m.listing_id: m
                for m in await vis.search_similar_many(conn, [q_axis, q_axis, q_axis])
            }
            assert id_080 in res_dup
            assert id_reg_0815 in res_dup
            assert id_reg_0805 not in res_dup

            # F. через dispatch два одинаковых файла (sha256-дедупликация) тоже идут по порогам 1 фото (0.79 / 0.81)
            seeker = uuid4().hex
            await _send(db, "telegram", seeker, "c-s", photos, vis, action="l:photo")
            dup_screen = await _send(db, "telegram", seeker, "c-s", photos, vis, files=("p", "p"))
            assert dup_screen is not None and dup_screen.stream is not None
            assert id_080 in dup_screen.stream.card_ids
            assert id_reg_0815 in dup_screen.stream.card_ids
            assert id_reg_0805 not in dup_screen.stream.card_ids
        finally:
            await tx.rollback()


def test_417_small_object_region_selection_and_square_pad() -> None:
    """4.17 v2: мелкие предметы (1.3%), плотный 3% отступ, умный IoS на тетради, hero-защита и квадратное дополнение."""
    from PIL import Image

    from app.services.visual_search import _box_iou, _select_detected_regions, _square_pad_crop

    # 1) мелкий предмет ~1.3% (64x64 на 640x480) сохраняется, а плотный 3% отступ не раздувает рамку фоном
    small_raw = [(0.85, 0.80, 0.95, 0.9333, 0.25, "Cup", 12)]
    regs = _select_detected_regions(small_raw, 640, 480)
    assert len(regs) == 1
    orig_px = (round(0.85 * 640), round(0.80 * 480), round(0.95 * 640), round(0.9333 * 480))
    assert _box_iou(regs[0].box, orig_px) >= 0.88

    # 2) мелкий предмет поверх тетради (IoS=1.0, другой класс, ratio < 0.45) НЕ подавляется тетрадью
    notebook_and_earbuds = [
        (0.05, 0.60, 0.32, 0.95, 0.80, "Book", 5),  # ~9.5% кадра
        (0.10, 0.68, 0.22, 0.82, 0.35, "Head Phone", 99),  # ~1.7% внутри тетради
    ]
    kept_both = _select_detected_regions(notebook_and_earbuds, 640, 480)
    assert [r.label for r in kept_both] == ["Book", "Head Phone"]

    # 3) чистый одиночный крупный предмет (>= 45% кадра) + вложенная деталь внутри него -> пусто (hero-защита)
    hero_and_part = [
        (0.10, 0.10, 0.85, 0.85, 0.92, "Backpack", 20),  # 56.25% кадра
        (0.35, 0.35, 0.50, 0.50, 0.40, "Buckle", 77),  # деталь внутри рюкзака
    ]
    assert _select_detected_regions(hero_and_part, 640, 480, skip_large_area=0.45) == []
    # в каталоге (skip_large_area=0.72) крупный предмет 56% получает свою плотную вырезку, а деталь подавляется
    cat_kept = _select_detected_regions(hero_and_part, 640, 480, skip_large_area=0.72)
    assert [r.label for r in cat_kept] == ["Backpack"]

    # 4) _square_pad_crop не трогает почти квадратные вырезки (<= 1.35) и дополняет вытянутые (2:1) медианным цветом края
    near_sq = Image.new("RGB", (120, 100), (20, 30, 40))
    assert _square_pad_crop(near_sq).size == (120, 100)
    tall = Image.new("RGB", (80, 160), (200, 180, 160))
    padded = _square_pad_crop(tall)
    assert padded.size == (160, 160)
    assert padded.getpixel((0, 80)) == (200, 180, 160)


class _FakeDenseBackend:
    """детерминированный тестовый бэкенд v3_dense по цвету для проверки контрактов 4.25 без весов."""

    def __init__(
        self,
        *,
        model_version: str = "fake-dense-v1",
        siglip_model_version: str = "fake-siglip-v1",
        index_version: str = "v3-dense-test-v1",
        fail_prepare: bool = False,
        fail_stage2: bool = False,
        stage1_hook: object | None = None,
    ) -> None:
        self._model_version = model_version
        self._siglip_version = siglip_model_version
        self._index_version = index_version
        self.fail_prepare = fail_prepare
        self.fail_stage2 = fail_stage2
        self._stage1_hook = stage1_hook
        self.prepare_calls = 0
        self.stage1_calls = 0
        self.stage2_calls = 0

    @property
    def model_version(self) -> str:
        return self._model_version

    @property
    def siglip_model_version(self) -> str:
        return self._siglip_version

    @property
    def index_version(self) -> str:
        return self._index_version

    @property
    def k_cat(self) -> int:
        return 4

    @property
    def k_s2(self) -> int:
        return 8

    @staticmethod
    def _rgb_unit(raw_jpeg: bytes) -> object:
        import io as _io

        import numpy as np
        from PIL import Image

        with Image.open(_io.BytesIO(raw_jpeg)) as img:
            arr = np.asarray(img.convert("RGB").resize((8, 8)), dtype=np.float32)
        vec = np.array(
            [
                float(arr[:, :, 0].mean()) / 255.0 + 0.01,
                float(arr[:, :, 1].mean()) / 255.0 + 0.01,
                float(arr[:, :, 2].mean()) / 255.0 + 0.01,
            ],
            dtype=np.float32,
        )
        vec /= float(np.linalg.norm(vec))
        return vec

    def index_clean_jpeg(self, clean_jpeg: bytes) -> object:
        import numpy as np

        from app.services.visual_dense import DenseCatalogRecord

        v = self._rgb_unit(clean_jpeg)
        assert isinstance(v, np.ndarray)
        p_f = np.tile(v[None, :], (4, 1))
        sc = np.max(np.abs(p_f), axis=1, keepdims=True).clip(min=1e-8) / 127.0
        p_i8 = np.round(p_f / sc).clip(-127, 127).astype(np.int8)
        return DenseCatalogRecord(
            patch_count=4,
            patch_dim=3,
            patches_i8=p_i8.tobytes(),
            scales_f16=sc.squeeze(1).astype(np.float16).tobytes(),
            hub_f16=np.zeros((4,), dtype=np.float16).tobytes(),
            weights_f16=np.full((4,), 0.25, dtype=np.float16).tobytes(),
            sig_full=v.astype(np.float32).tobytes(),
            sig_full_hub=0.0,
            sig_fg=v.astype(np.float32).tobytes(),
            sig_fg_hub=0.0,
        )

    def prepare_query_bytes(self, raw: bytes) -> object:
        import io as _io
        from hashlib import sha256

        import numpy as np
        from PIL import Image

        from app.domain.photos import prepare
        from app.services.photos import FILE_ERRORS
        from app.services.visual_dense import (
            DenseQueryPhoto,
            DenseVisualReadError,
            DenseVisualUnavailableError,
        )

        self.prepare_calls += 1
        if self.fail_prepare:
            raise DenseVisualUnavailableError("dense offline")
        try:
            photo = prepare(raw)
            with Image.open(_io.BytesIO(photo.full)) as img:
                w, h = img.size
        except (*FILE_ERRORS, OSError, ValueError) as err:
            raise DenseVisualReadError(type(err).__name__) from None
        v = self._rgb_unit(photo.full)
        assert isinstance(v, np.ndarray)
        return DenseQueryPhoto(
            clean_digest=sha256(photo.full).hexdigest(),
            clean_jpeg=photo.full,
            width=w,
            height=h,
            patches=np.tile(v[None, :], (4, 1)).astype(np.float32),
            patch_hub=np.zeros((4,), dtype=np.float32),
        )

    def stage1_propose(self, query: object, entries: object) -> list[object]:
        from app.services.visual_dense import DenseStage1Proposal

        self.stage1_calls += 1
        if callable(self._stage1_hook):
            self._stage1_hook()
        return [
            DenseStage1Proposal(entry_idx=i, s1_score=1.0, query_box=(0, 0, 16, 16))
            for i in range(len(entries))  # type: ignore[arg-type]
        ]

    def stage2_verify(
        self, query: object, proposals: object, entries: object
    ) -> list[tuple[int, int, float]]:
        import numpy as np

        from app.services.visual_dense import DenseVisualUnavailableError

        self.stage2_calls += 1
        if self.fail_stage2:
            raise DenseVisualUnavailableError("stage2 failed")
        qv = self._rgb_unit(query.clean_jpeg)  # type: ignore[attr-defined]
        assert isinstance(qv, np.ndarray)
        out: list[tuple[int, int, float]] = []
        for prop in proposals:  # type: ignore[attr-defined]
            ent = entries[prop.entry_idx]  # type: ignore[index]
            sc = float(np.dot(qv, ent.sig_full)) - 0.5 * ent.sig_full_hub
            out.append((int(ent.listing_id), int(ent.photo_position), sc))
        return out


def test_425_v3_dense_backend_flag_lazy_loading_and_rollback(tmp_path: Path) -> None:
    """4.25: флаг VISUAL_SEARCH_BACKEND разделяет v2 и v3_dense, не грузит лишние сессии onnx и позволяет откат."""
    from app.services.visual_dense import OnnxDenseV3Backend
    from app.services.visual_search import OnnxDfineObjectDetector

    sig_p = tmp_path / "sig.onnx"
    det_p = tmp_path / "det.onnx"
    dino_p = tmp_path / "dino.onnx"
    ref_p = tmp_path / "ref.npz"
    for p in (sig_p, det_p, dino_p, ref_p):
        p.write_bytes(b"placeholder")

    # 1) v3_dense не инициализирует dfine-детектор и не грузит onnx до первого вызова
    s_v3 = Settings(
        visual_search_backend="v3_dense",
        visual_model_path=str(sig_p),
        visual_detector_path=str(det_p),
        visual_dense_model_path=str(dino_p),
        visual_dense_ref_bank_path=str(ref_p),
    )
    vis_v3 = VisualSearch.configured(s_v3)
    assert vis_v3 is not None
    assert vis_v3.is_dense
    assert vis_v3.detector is None
    assert vis_v3.embedder is None
    assert isinstance(vis_v3.dense_backend, OnnxDenseV3Backend)
    assert not vis_v3.dense_backend.is_loaded

    # 2) переключение обратно на v2 не инициализирует dinov2 и восстанавливает dfine-s-obj365-v2
    s_v2 = Settings(
        visual_search_backend="v2",
        visual_model_path=str(sig_p),
        visual_detector_path=str(det_p),
        visual_dense_model_path=str(dino_p),
        visual_dense_ref_bank_path=str(ref_p),
    )
    vis_v2 = VisualSearch.configured(s_v2)
    assert vis_v2 is not None
    assert not vis_v2.is_dense
    assert vis_v2.dense_backend is None
    assert isinstance(vis_v2.detector, OnnxDfineObjectDetector)


async def test_425_v3_dense_versioning_cascade_and_idempotency(engine: AsyncEngine) -> None:
    """4.25: версионирование photo_dense_indexes, ON DELETE CASCADE, исключение документов и идемпотентность worker."""
    from app.services.visual_dense import load_dense_catalog

    raw_imgs = {"red": picture("red"), "blue": picture("blue")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: raw_imgs[ref]))
    backend_v1 = _FakeDenseBackend(model_version="dense-v1", index_version="idx-v1")
    visual_v1 = VisualSearch(
        backend="v3_dense",
        dense_backend=backend_v1,  # type: ignore[arg-type]
        dense_threshold=0.95,
        dense_multi_threshold=0.98,
    )

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            actor = uuid4().hex

            red_id = await _publish_found_with_photos(
                db, "telegram", actor, "c1", photos, "красный термос в цт", ("red",)
            )
            doc_id = await _publish_found_with_photos(
                db, "telegram", actor, "c1", photos, "пропуск студента в цт", ("blue",)
            )

            # 1) индексируется только разрешённая находка (документ пропускается), повтор идемпотентен!
            n1 = await visual_v1.index_missing(db, store, limit=50)
            assert n1 == 1
            n2 = await visual_v1.index_missing(db, store, limit=50)
            assert n2 == 0

            red_key = await conn.scalar(
                text("SELECT object_key FROM listing_photos WHERE listing_id=:lid"),
                {"lid": red_id},
            )
            assert red_key is not None
            doc_rows = await conn.scalar(
                text(
                    "SELECT count(*) FROM photo_dense_indexes pdi "
                    "JOIN listing_photos lp ON lp.object_key=pdi.object_key "
                    "WHERE lp.listing_id=:lid"
                ),
                {"lid": doc_id},
            )
            assert doc_rows == 0

            # 2) несовместимая версия index_version / model_version не смешивается при поиске и переиндексируется
            backend_v2 = _FakeDenseBackend(model_version="dense-v1", index_version="idx-v2")
            assert await load_dense_catalog(conn, backend_v2) == []  # type: ignore[arg-type]
            visual_v2 = VisualSearch(
                backend="v3_dense",
                dense_backend=backend_v2,  # type: ignore[arg-type]
            )
            assert await visual_v2.index_missing(db, store, limit=50) == 1
            assert len(await load_dense_catalog(conn, backend_v2)) == 1  # type: ignore[arg-type]

            # 3) ON DELETE CASCADE от listing_photos удаляет строку из photo_dense_indexes
            await conn.execute(
                text("DELETE FROM listing_photos WHERE object_key=:k"), {"k": red_key}
            )
            left = await conn.scalar(
                text("SELECT count(*) FROM photo_dense_indexes WHERE object_key=:k"),
                {"k": red_key},
            )
            assert left == 0
        finally:
            await tx.rollback()


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_425_v3_dense_contracts_repeats_frame2_caption_docs_errors_and_privacy(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    """4.25: v3_dense сохраняет все контракты 3.6/4.14/4.15/4.16, повторы, разделение ошибок и приватность."""
    raw_imgs = {
        "red": picture("red"),
        "orange": picture("#f07814"),
        "blue": picture("blue"),
        "green": picture("green"),
        "corrupt": b"not-a-valid-image",
    }
    fetch_calls: list[str] = []

    async def tracked_fetch(ref: str) -> bytes:
        fetch_calls.append(ref)
        return raw_imgs[ref]

    store = MemoryStore()
    photos = Photos(store, tracked_fetch)
    # 1 фото проходит от 0.88 (orange vs red ~0.896), 2-3 разных фото — от 0.95 (только точный red/green=1.0)
    backend = _FakeDenseBackend()
    visual = VisualSearch(
        backend="v3_dense",
        dense_backend=backend,  # type: ignore[arg-type]
        dense_threshold=0.88,
        dense_multi_threshold=0.95,
    )

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = uuid4().hex
            seeker = uuid4().hex

            # альбом с 2 кадрами (кадр 1 зелёный, кадр 2 красный — проверка 4.14!)
            album_id = await _publish_found_with_photos(
                db, source, author, "c-a", photos, "красный термос в цт", ("green", "red")
            )
            # похожая карточка того же цвета, но без слова «термос» — проверка 4.16 переранжирования!
            other_red = await _publish_found_with_photos(
                db, source, author, "c-a", photos, "красная папка в дукате", ("red",)
            )
            blue_id = await _publish_found_with_photos(
                db, source, author, "c-a", photos, "синий термос в цт", ("blue",)
            )

            # worker-цикл индексирует все 4 фото в photo_dense_indexes
            from app.workers.main import run_once

            cycle = await run_once(
                db,
                AsyncMock(),
                Settings(),
                run_maint=False,
                photo_store=store,
                visual=visual,
            )
            assert cycle.embeddings_indexed == 4

            s3_before = set(store.objects)
            drafts_before = await conn.scalar(text("SELECT count(*) FROM drafts"))
            listings_before = await conn.scalar(text("SELECT count(*) FROM listings"))
            dense_before = await conn.scalar(text("SELECT count(*) FROM photo_dense_indexes"))

            # 1) одиночное фото + подпись: переранжирует прошедших (album_id выше other_red), синий НЕ вытягивается, кадр 2!
            await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
            cap_res = await _send(
                db, target, seeker, "c-s", photos, visual, "термос", files=("red",)
            )
            assert cap_res is not None and cap_res.stream is not None
            assert list(cap_res.stream.card_ids) == [album_id, other_red]
            assert blue_id not in cap_res.stream.card_ids
            assert any(b.action.endswith(":i2") for m in cap_res.messages for b in m.buttons)

            # 2) 3 повтора одного кадра идут по порогу 1 фото (0.88 -> orange проходит!), а 2 разных фото — по multi (0.95 -> orange отсекается)
            await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
            rep3 = await _send(
                db, target, seeker, "c-s", photos, visual, files=("orange", "orange", "orange")
            )
            assert rep3 is not None and rep3.stream is not None
            assert album_id in rep3.stream.card_ids

            await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
            diff2 = await _send(
                db, target, seeker, "c-s", photos, visual, files=("orange", "green")
            )
            assert diff2 is not None and diff2.stream is not None
            assert album_id in diff2.stream.card_ids  # по зелёному кадру 1 (score=1.0 >= 0.99)
            assert other_red not in diff2.stream.card_ids  # orange ~0.916 < 0.99

            # 3) защита документов (3.6): подпись «пропуск» блокирует ДО скачивания и модели
            await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
            f_before, p_before = len(fetch_calls), backend.prepare_calls
            doc_res = await _send(
                db, target, seeker, "c-s", photos, visual, "пропуск цу", files=("red",)
            )
            assert doc_res is not None and "документы, пропуска и карты не ищем" in doc_res.text
            assert len(fetch_calls) == f_before and backend.prepare_calls == p_before

            # 4) разделение ошибок: битый файл -> ошибка чтения; сбой stage 2 -> недоступность модели
            await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
            bad_res = await _send(db, target, seeker, "c-s", photos, visual, files=("corrupt",))
            assert bad_res is not None and "не удалось прочитать" in bad_res.text

            backend.fail_stage2 = True
            await _send(db, target, seeker, "c-s", photos, visual, action="l:photo")
            unavail_res = await _send(db, target, seeker, "c-s", photos, visual, files=("red",))
            assert unavail_res is not None and "временно недоступен" in unavail_res.text
            backend.fail_stage2 = False

            # 5) приватность: поисковые фото и патчи не попали ни в бд, ни в s3
            assert set(store.objects) == s3_before
            assert await conn.scalar(text("SELECT count(*) FROM drafts")) == drafts_before
            assert await conn.scalar(text("SELECT count(*) FROM listings")) == listings_before
            assert (
                await conn.scalar(text("SELECT count(*) FROM photo_dense_indexes")) == dense_before
            )
        finally:
            await tx.rollback()


async def test_425_v3_dense_cancellation_between_stage1_and_stage2(engine: AsyncEngine) -> None:
    """4.25: отмена «меню» между stage 1 и stage 2 не запускает stage 2 и не отправляет устаревшую выдачу."""
    import threading

    raw_imgs = {"red": picture("red")}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: raw_imgs[ref]))

    entered_s1 = threading.Event()
    release_s1 = threading.Event()

    def _s1_hook() -> None:
        entered_s1.set()
        release_s1.wait(timeout=5.0)

    backend = _FakeDenseBackend(stage1_hook=_s1_hook)
    visual = VisualSearch(
        backend="v3_dense",
        dense_backend=backend,  # type: ignore[arg-type]
        dense_threshold=0.90,
        dense_multi_threshold=0.95,
    )

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = uuid4().hex
            seeker = uuid4().hex

            await _publish_found_with_photos(
                db, "telegram", author, "c-a", photos, "красная кружка в цт", ("red",)
            )
            assert await visual.index_missing(db, store, limit=10) == 1

            await _send(db, "telegram", seeker, "c-s", photos, visual, action="l:photo")
            in_flight = asyncio.create_task(
                _send(db, "telegram", seeker, "c-s", photos, visual, files=("red",))
            )
            # ждём входа в stage 1 в рабочем потоке
            await asyncio.to_thread(entered_s1.wait, 5.0)
            assert entered_s1.is_set()
            # пока идёт stage 1, пользователь жмёт «в меню»
            menu_screen = await _send(db, "telegram", seeker, "c-s", photos, visual, action="home")
            assert menu_screen is not None and menu_screen.step == "home"
            release_s1.set()
            stale = await in_flight
            assert stale is None
            assert backend.stage1_calls == 1
            assert backend.stage2_calls == 0
        finally:
            await tx.rollback()


def _load_425_real_onnx_assets() -> tuple[Path, Path, Path, Path, bytes, bytes] | None:
    from tests.samples import samples

    root = Path(__file__).resolve().parent.parent
    sig_p = root / ".local/models/siglip2-base/vision_model.onnx"
    dino_p = root / ".local/models/dinov2-vits14-reg-392/model.onnx"
    ref_p = root / ".local/models/dinov2-vits14-reg-392/ref_bank_v3_small.npz"
    det_p = root / ".local/models/dfine-s-obj365/model.onnx"
    if not (sig_p.is_file() and dino_p.is_file() and ref_p.is_file()):
        return None
    samples_dir = root / ".local/samples"
    samples(samples_dir)
    return (
        sig_p,
        dino_p,
        ref_p,
        det_p,
        (samples_dir / "thermos.jpg").read_bytes(),
        (samples_dir / "charger.jpg").read_bytes(),
    )


async def test_425_v3_dense_real_onnx_search_and_rollback_to_v2(engine: AsyncEngine) -> None:
    """4.25: интеграционный тест на реальных локальных onnx-весах v3_small + переключение обратно на v2."""
    loaded = await asyncio.to_thread(_load_425_real_onnx_assets)
    if loaded is None:
        pytest.skip("локальные onnx-веса v3_small отсутствуют")
    sig_p, dino_p, ref_p, det_p, thermos_bytes, charger_bytes = loaded
    raw_imgs = {"thermos": thermos_bytes, "charger": charger_bytes}
    store = MemoryStore()
    photos = Photos(store, AsyncMock(side_effect=lambda ref: raw_imgs[ref]))

    vis_v3 = VisualSearch.configured(
        Settings(
            visual_search_backend="v3_dense",
            visual_model_path=str(sig_p),
            visual_dense_model_path=str(dino_p),
            visual_dense_ref_bank_path=str(ref_p),
        )
    )
    assert vis_v3 is not None and vis_v3.is_dense and vis_v3.detector is None

    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            await conn.execute(text("UPDATE listings SET status='archived' WHERE status='active'"))
            db: AsyncEngine = _Isolated(conn)  # type: ignore[assignment]
            author = uuid4().hex
            seeker = uuid4().hex

            t_id = await _publish_found_with_photos(
                db, "time", author, "c-a", photos, "синий термос в цт", ("charger", "thermos")
            )
            c_id = await _publish_found_with_photos(
                db, "time", author, "c-a", photos, "белая зарядка в дукате", ("charger",)
            )
            assert await vis_v3.index_missing(db, store, limit=10) == 3
            assert await vis_v3.index_missing(db, store, limit=10) == 0

            # поиск через v3_dense находит t_id по 2-му кадру (thermos)
            await _send(db, "telegram", seeker, "c-s", photos, vis_v3, action="l:photo")
            res_v3 = await _send(db, "telegram", seeker, "c-s", photos, vis_v3, files=("thermos",))
            assert res_v3 is not None and res_v3.stream is not None
            assert res_v3.stream.card_ids[0] == t_id
            assert any(b.action.endswith(":i2") for m in res_v3.messages for b in m.buttons)
            assert c_id not in res_v3.stream.card_ids

            # переключение обратно на v2 на той же базе работает без конфликтов индексов
            has_det = await asyncio.to_thread(det_p.is_file)
            vis_v2 = VisualSearch.configured(
                Settings(
                    visual_search_backend="v2",
                    visual_model_path=str(sig_p),
                    visual_detector_path=str(det_p) if has_det else "",
                )
            )
            assert vis_v2 is not None and not vis_v2.is_dense
            assert await vis_v2.index_missing(db, store, limit=10) >= 3
            await _send(db, "telegram", seeker, "c-s", photos, vis_v2, action="l:photo")
            res_v2 = await _send(db, "telegram", seeker, "c-s", photos, vis_v2, files=("thermos",))
            assert res_v2 is not None and res_v2.stream is not None
            assert t_id in res_v2.stream.card_ids
        finally:
            await tx.rollback()


def _dense_rule(**kwargs: float) -> VisualSearch:
    return VisualSearch(
        backend="v3_dense",
        dense_threshold=0.192588,
        dense_multi_threshold=0.248143,
        **kwargs,
    )


def test_415_dense_two_weak_angles_of_one_item_are_accepted() -> None:
    """два ракурса по 0.21/0.22 с большим отрывом проходят, хотя каждый ниже строгого порога."""
    vis = _dense_rule()
    scores = {485: [0.211, 0.217], 484: [-0.038, -0.026], 473: [-0.2]}
    assert vis._dense_accepts(485, 0.217, scores, is_multi=True)
    # тот же кадр один (повторы не считаются) идёт по обычному порогу одиночного фото
    assert vis._dense_accepts(485, 0.217, {485: [0.217]}, is_multi=False)
    assert not vis._dense_accepts(485, 0.217, {485: [0.217]}, is_multi=True)


def test_415_dense_multi_keeps_strict_rules_for_weak_or_ambiguous_matches() -> None:
    vis = _dense_rule()
    # лучший кадр выше строгого порога проходит один
    assert vis._dense_accepts(1, 0.30, {1: [0.30, 0.0]}, is_multi=True)
    # второй ракурс слабее 0.17 — подтверждения нет
    assert not vis._dense_accepts(1, 0.22, {1: [0.22, 0.12]}, is_multi=True)
    # лучший кадр ниже обычного порога — подтверждения не хватает
    assert not vis._dense_accepts(1, 0.18, {1: [0.18, 0.18]}, is_multi=True)
    # два похожих объявления: отрыв меньше 0.08, подтверждение не засчитывается
    close = {1: [0.22, 0.20], 2: [0.19, 0.15]}
    assert not vis._dense_accepts(1, 0.22, close, is_multi=True)
    assert not vis._dense_accepts(2, 0.19, close, is_multi=True)
    # одиночный запрос сохраняет прежний порог
    assert not vis._dense_accepts(1, 0.19, {1: [0.19]}, is_multi=False)
    assert vis._dense_accepts(1, 0.20, {1: [0.20]}, is_multi=False)


def test_417_visual_empty_screen_hints_to_retake_small_item_with_and_without_campus() -> None:
    """пустая выдача по фото советует снять мелкую вещь отдельно и ближе в обоих вариантах экрана."""
    from app.dialogs.browse import VISUAL_SMALL_ITEM_HINT, empty_results
    from app.services.browse import View

    for filters in ({"visual": "1"}, {"visual": "1", "campus": "ct"}):
        screen = empty_results(View("tok", "list", [], filters))  # type: ignore[arg-type]
        assert "похожих находок не нашлось" in screen.text
        assert VISUAL_SMALL_ITEM_HINT in screen.text
        assert any(b.action == "l:photo" for b in screen.buttons)

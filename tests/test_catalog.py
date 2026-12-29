"""базовые проверки 4-шагового сценария находки, кросс-платформенного каталога и прав."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.settings import Platform
from app.dialogs.menu import HOME_SCREEN
from app.domain.events import Event
from app.services.dispatch import dispatch
from tests.helpers import DIRECTIONS, Session, key, listing_id, publish_found
from tests.samples import THERMOS


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_catalog_4_step_found_and_cross_platform(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    same_id = uuid4().hex
    author = Session(engine, source, same_id)
    reader = Session(engine, target, same_id)
    stranger = Session(engine, source, uuid4().hex)

    assert await author.send("/start") == HOME_SCREEN
    # шаг 1: категория (4x2 + в меню)
    s1 = await author.send("1")
    assert s1.step == "fcat" and "📦 другое" in s1.numbered()
    # шаг 2: дата находки
    s2 = await author.send(action=key(s1, "💧 термосы"))
    assert s2.step.startswith("fdate:")
    # шаг 3: описание и обязательное фото
    s3 = await author.send(action=key(s2, "сегодня"))
    assert s3.step.startswith("fdesc:") and "обязательно пришли фото" in s3.text
    # если прислали только текст без фото — текст сохраняется, но бот требует фото
    s3_wait = await author.send(THERMOS)
    assert s3_wait.step.startswith("fdesc:") and "нужно фото вещи" in s3_wait.text
    assert "чёрный термос" in s3_wait.text
    # напрямую нажать публикацию без фото тоже нельзя — бот возвращает на шаг фото
    draft_num, draft_ver = s3_wait.step.split(":")[1:3]
    blocked_pub = await author.send(action=f"f:pub:{draft_num}:{draft_ver}:finder")
    assert blocked_pub.step.startswith("fdesc:") and "нужно фото вещи" in blocked_pub.text
    # шаг 4: как только приходит фото — сразу переходим к выбору хранения и публикации
    s4 = await author.send(files=("pic1",))
    assert s4.step.startswith("fwhere:") and "B528" in s4.text and "фото · 1" in s4.text
    pub_action = key(s4, "у меня")

    # чужой аккаунт не может опубликовать чужой черновик
    assert "устарел" in (await reader.send(action=pub_action)).text

    # двойное нажатие кнопки публикации создаёт ровно одно объявление
    first, second = await asyncio.gather(
        author.send(action=pub_action), author.send(action=pub_action)
    )
    assert first == second and "готово" in first.text
    number = listing_id(first)

    # сразу видно в другом мессенджере, но не в «моих вещах» читателя
    listings = await reader.send("каталог")
    assert f"№{number}" in listings.text
    assert f"№{number}" not in (await reader.send("мои вещи")).text

    # карточка для читателя минималистична (<= 4 кнопок), с «это моя вещь» и «забрал находку»
    public = await reader.send(f"№{number}")
    assert "B528" in public.text and "чёрный термос" in public.text
    assert same_id not in public.text
    assert len(public.buttons) <= 4
    assert any(b.caption == "это моя вещь" for b in public.buttons)
    assert any(b.caption == "забрал находку" for b in public.buttons)
    assert not any(b.action.startswith(("move:", "remove:")) for b in public.buttons)

    # права доступа: чужой и второй мессенджер не могут менять/снимать
    for other in (reader, stranger):
        for cmd in ("archive", "move"):
            assert "только автор" in (await other.send(action=f"{cmd}:{number}:1")).text

    # автор меняет место хранения на ресепшен -> вещь остаётся активной в обоих ботах
    mv = await author.send(action=key(first, "где вещь"))
    mv_desk = await author.send(action=key(mv, "сотруднику"))
    at_desk = await author.send(action=key(mv_desk, "ресепшен"))
    assert "ресепшен" in at_desk.text and "B528" in at_desk.text
    reader_desk = await reader.send(f"№{number}")
    assert "ресепшен" in reader_desk.text and "сотрудник" in reader_desk.text
    assert any(b.caption == "это моя вещь" for b in reader_desk.buttons)
    assert any(b.caption == "забрал находку" for b in reader_desk.buttons)

    # устаревшая версия кнопки не проходит
    assert "изменилась" in (await author.send(action=f"archive:{number}:1")).text

    # снятие с публикации скрывает вещь в обоих мессенджерах
    rem = await author.send(action=key(at_desk, "снять"))
    archived = await author.send(action=key(rem, "да, снять"))
    assert "снято" in archived.text
    assert await reader.send(f"№{number}") == archived
    assert f"№{number}" not in (await reader.send("каталог")).text

    async with engine.connect() as conn:
        for table, count in (("listings", 1), ("listing_history", 3), ("outbox", 3)):
            col = "id" if table == "listings" else "listing_id"
            assert (
                await conn.scalar(
                    text(f"SELECT count(*) FROM {table} WHERE {col}=:id"), {"id": number}
                )
                == count
            )


async def test_other_category_left_here_and_docs_warning(engine: AsyncEngine) -> None:
    user = Session(engine, "telegram", uuid4().hex)
    # категория «другое» + «оставил на месте» («там же»)
    posted = await publish_found(
        user,
        category="📦 другое",
        date_choice="вчера",
        description="красный зонтик, холл 1 этажа",
        storage="на месте",
        storage_detail="там же",
    )
    assert "красный зонтик" in posted.text and "оставлено на месте" in posted.text

    # категория «документы» показывает текстовое предупреждение, но не блокирует сценарий
    s1 = await user.send("нашёл")
    s2 = await user.send(action=key(s1, "🪪 документы"))
    assert "не присылай фото паспортов" in s2.text and "@mayak_support" in s2.text
    await user.send(action=key(s2, "сегодня"))
    s4 = await user.send("студенческий пропуск, дукат")
    done = await user.send(action=key(s4, "сотруднику"))
    pub = await user.send(action=key(done, "ресепшен"))
    assert "готово" in pub.text and "ресепшен" in pub.text


async def test_rollback_on_queue_error(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.items import Item
    from app.services.catalog import Catalog

    user = Session(engine, "telegram", uuid4().hex)
    s1 = await user.send("нашёл")
    s2 = await user.send(action=key(s1, "💧 термосы"))
    await user.send(action=key(s2, "сегодня"))
    s4 = await user.send(THERMOS, files=("pic1",))
    pub_action = key(s4, "у меня")
    event = Event(user.platform, user.actor, user.chat, uuid4().hex, action=pub_action)
    original = Catalog._record

    async def fail(self: Catalog, item: Item, kind: str) -> None:
        await original(self, item, kind)
        raise RuntimeError("тестовый сбой")

    with monkeypatch.context() as patch:
        patch.setattr(Catalog, "_record", fail)
        with pytest.raises(RuntimeError, match="тестовый сбой"):
            await dispatch(engine, event)
    async with engine.connect() as conn:
        assert not await conn.scalar(
            text("SELECT count(*) FROM listings WHERE draft_id=:id"),
            {"id": int(pub_action.split(":")[2])},
        )
    screen = await dispatch(engine, event)
    assert screen and "готово" in screen.text
    assert await dispatch(engine, event) is None


def test_command_direct_post_number_lookup() -> None:
    from app.dialogs.menu import command

    # при активных кнопках (telegram и time с кнопками) любое число сразу открывает пост
    for raw, expected in (
        ("1", "open:1"),
        ("3", "open:3"),
        ("6", "open:6"),
        ("42", "open:42"),
        ("№6", "open:6"),
        ("#42", "open:42"),
        ("пост 42", "open:42"),
        ("пост №42", "open:42"),
        ("номер 7", "open:7"),
        ("объявление 15", "open:15"),
    ):
        assert command(raw, [], "home", interactive=True) == expected
        assert command(raw, [], "browse:abcdef123456:list:1", interactive=True) == expected
        assert command(raw, [], "fcat", interactive=True) == expected
        assert command(raw, [], "lcat", interactive=True) == expected

    # без кнопок 1..N остаётся выбором пункта меню, а числа выше N и явный префикс открывают пост
    assert command("1", [], "home", interactive=False) == "found"
    assert command("4", [], "home", interactive=False) == "latest"
    assert command("5", [], "home", interactive=False) == "open:5"
    assert command("42", [], "home", interactive=False) == "open:42"
    assert command("№2", [], "home", interactive=False) == "open:2"
    assert command("пост 2", [], "home", interactive=False) == "open:2"

    # в текстовых шагах и чате числа не перехватываются
    for step in ("chat:5", "dmcontact:5", "fdesc:1:1", "ldesc:1:1", "fwhere:1:1", "fdate:1:1"):
        assert command("42", [], step, interactive=True) == ""
        assert command("№42", [], step, interactive=True) == ""

    assert command("0", [], "home", interactive=True) == ""
    assert command("белые кросы 42", [], "home", interactive=True) == ""


@pytest.mark.parametrize(("source", "target"), DIRECTIONS)
async def test_direct_bare_number_opens_card_without_buttons(
    engine: AsyncEngine, source: Platform, target: Platform
) -> None:
    from unittest.mock import AsyncMock

    from app.adapters import telegram
    from app.services.photos import Photos
    from tests.test_adapters import tg_update
    from tests.test_photos import MemoryStore, picture

    # telegram.parse всегда помечает входящие события как interactive=True
    tg_ev = telegram.parse(tg_update(with_photo=False), 88)
    assert tg_ev is not None and tg_ev.interactive is True

    store = MemoryStore()
    photos = Photos(store, AsyncMock(return_value=picture("orange")))
    author_id = uuid4().hex
    s1 = await dispatch(engine, Event(source, author_id, "c1", uuid4().hex, "нашёл"), photos)
    assert s1
    s2 = await dispatch(
        engine, Event(source, author_id, "c1", uuid4().hex, action=key(s1, "💧 термосы")), photos
    )
    assert s2
    await dispatch(
        engine, Event(source, author_id, "c1", uuid4().hex, action=key(s2, "сегодня")), photos
    )
    s4 = await dispatch(
        engine,
        Event(source, author_id, "c1", uuid4().hex, "оранжевый термос, B528", files=("p1",)),
        photos,
    )
    assert s4
    pub = await dispatch(
        engine, Event(source, author_id, "c1", uuid4().hex, action=key(s4, "у меня")), photos
    )
    assert pub
    lid = listing_id(pub)

    # новый пользователь без /start и без кнопок сразу пишет голый номер поста -> получает карточку с фото
    reader_id = uuid4().hex
    opened = await dispatch(
        engine,
        Event(target, reader_id, "c2", uuid4().hex, str(lid), interactive=True),
        photos,
    )
    assert opened is not None
    assert f"№{lid}" in opened.text
    assert "оранжевый термос" in opened.text
    assert opened.image is not None
    assert any(b.caption == "это моя вещь" for b in opened.buttons)

    # и прямо со списка «все потеряшки» или экрана «ищу» номер тоже сразу открывает пост
    await dispatch(engine, Event(target, reader_id, "c2", uuid4().hex, action="latest"), photos)
    opened2 = await dispatch(
        engine,
        Event(target, reader_id, "c2", uuid4().hex, f"пост {lid}", interactive=True),
        photos,
    )
    assert opened2 is not None and f"№{lid}" in opened2.text


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (("1", "3", "1"), "fdesc"),
        (("2", "7", "2"), "browse"),
        (("1", "3", "сегодня", "зарядка в F301", "1"), "fdate"),
    ],
)
async def test_numbered_fallback_on_date_and_description_steps(
    engine: AsyncEngine, steps: tuple[str, ...], expected: str
) -> None:
    user = Session(engine, "time", uuid4().hex)
    await user.send("меню")
    screen = HOME_SCREEN
    for value in steps:
        screen = await user.send(value)
    assert screen.step.split(":")[0] == expected
    if expected == "fdate":
        # возврат на дату не затёр сохранённое описание «зарядка в F301»
        back_to_desc = await user.send("1")
        assert back_to_desc.step.startswith("fdesc:")
        assert "зарядка" in back_to_desc.text
    await user.send("меню")

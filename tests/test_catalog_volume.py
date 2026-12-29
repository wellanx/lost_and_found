from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.domain.events import Event
from app.domain.search import parse_query
from app.infrastructure.accounts import accept
from app.services.browse import matching_ids, start
from app.services.catalog import Catalog


async def test_400_finds(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        # изолируем вымышленную выдачу от других тестов и откатываем всю транзакцию
        await conn.execute(
            text(
                "CREATE TEMP TABLE listings (LIKE public.listings INCLUDING DEFAULTS) ON COMMIT DROP"
            )
        )
        actor = uuid4().hex
        time = await accept(conn, Event("time", actor, "private", "first"))
        telegram = await accept(conn, Event("telegram", actor, "private", "first"))
        assert time and telegram
        await conn.execute(
            text("""
            INSERT INTO listings(id,draft_id,author_id,title,place,storage,status,features,storage_info,found_on,inventoried_on)
            SELECT 10000000+n,n,:actor,
                CASE WHEN n<=300 THEN 'белые кроссовки' ELSE 'белая куртка' END,
                CASE WHEN n%5=0 THEN '' ELSE 'B528' END,
                CASE WHEN n%2=0 THEN 'desk' ELSE 'finder' END,
                CASE WHEN n%10=0 THEN 'archived' ELSE 'active' END,
                jsonb_strip_nulls(jsonb_build_object(
                    'category',CASE WHEN n<=300 THEN 'shoes' ELSE 'clothes' END,
                    'kind',CASE WHEN n<=300 THEN 'кроссовки' ELSE 'куртка' END,
                    'size',CASE WHEN n%3=0 THEN '42' WHEN n%3=1 THEN '41' END,
                    'campus','dukat','color','белый')),
                CASE WHEN n%2=0 THEN '{"point":"coat","campus":"dukat"}'::jsonb ELSE '{}'::jsonb END,
                CASE WHEN n%7<>0 THEN date '2025-02-10' + (n%9-4) END,
                CASE WHEN n%7=0 THEN date '2025-02-13' END
            FROM generate_series(1,400) n
        """),
            {"actor": time[0]},
        )
        query = parse_query("белые кросы 42")
        assert query
        ids = [n for n in range(300, 0, -1) if n % 10 and n % 3 != 1]

        def day_size_key(n: int) -> tuple[int, int, bool]:
            # сначала свежие дни, без даты в конце; внутри дня точный размер 42 выше неизвестного
            return (1, 0, n % 3 != 0) if n % 7 == 0 else (0, -(n % 9 - 4), n % 3 != 0)

        expected = [10000000 + n for n in sorted(ids, key=day_size_key)]
        for account in (time, telegram):
            catalog = Catalog(conn, account[0])
            assert len((await start(catalog)).ids) == 360
            assert (await start(catalog, query)).ids == expected
            strict = await matching_ids(catalog, {**query, "strict": "yes"})
            assert strict == [10000000 + n for n in sorted(ids, key=day_size_key) if n % 3 == 0]
            moved = await matching_ids(catalog, {**query, "place": "B528", "storage": "coat"})
            assert moved == [i for i in expected if i % 2 == 0 and i % 5 != 0]
            assert await matching_ids(catalog, {"words": "термос"}) == []

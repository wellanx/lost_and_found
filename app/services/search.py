"""ранжирование по открытым словам карточки."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.items import Item
from app.domain.search import normalize, searchable


async def ranked(conn: AsyncConnection, items: list[Item], query: str) -> list[Item]:
    words = {normalize(word) for word in query.split()}
    terms = {item.id: searchable(item) for item in items}
    vocabulary = sorted(set().union(*terms.values())) if terms else []
    if not vocabulary:
        return []
    # сравниваем каждое уникальное слово один раз даже при сотнях одинаковых вещей
    rows = await conn.execute(
        text("""
        SELECT word, term, CASE WHEN word=term THEN 1.0
            WHEN length(word)>=5 AND length(term)>=5 AND abs(length(word)-length(term))<=2 THEN similarity(word,term)
            ELSE 0 END AS score
        FROM unnest(CAST(:words AS text[])) AS word
        CROSS JOIN unnest(CAST(:terms AS text[])) AS term
    """),
        {"words": list(words), "terms": vocabulary},
    )
    scores = {(r.word, r.term): float(r.score) for r in rows}
    ratings = {}
    for number, labels in terms.items():
        best = [max((scores[word, label] for label in labels), default=0.0) for word in words]
        if best and min(best) >= 0.38:
            ratings[number] = sum(best)
    return sorted((i for i in items if i.id in ratings), key=lambda i: -ratings[i.id])

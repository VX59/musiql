"""Nearest-neighbour search over CLAP track embeddings.

Plain SQL only (pgvector's `<=>` operator runs in Postgres), so the API process
can import this without torch, CLAP or the pgvector Python package.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SIMILAR_TRACKS_SQL = text(
    """
    SELECT e.uri, e.embedding <=> src.embedding AS distance
    FROM track_embeddings e
    CROSS JOIN (SELECT embedding FROM track_embeddings WHERE uri = :uri) src
    WHERE e.uri <> :uri
    ORDER BY distance
    LIMIT :limit
    """
)


async def similar_tracks(
    session: AsyncSession, uri: str, limit: int = 10
) -> list[tuple[str, float]]:
    """Nearest tracks to `uri` by cosine distance, nearest first, excluding `uri` itself.
    Returns [] if `uri` has no embedding yet (not tagged)."""
    rows = (
        await session.execute(_SIMILAR_TRACKS_SQL, {"uri": uri, "limit": limit})
    ).all()
    return [(row_uri, float(distance)) for row_uri, distance in rows]

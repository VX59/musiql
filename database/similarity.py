"""Nearest-neighbour search over CLAP track embeddings.

The distance (pgvector's `<=>` cosine operator) and the seed average (pgvector's
`avg(vector)` aggregate) both run in Postgres. This module uses the pgvector
Python package's SQLAlchemy type only to build the query; it imports no torch or
CLAP, so the API and nl-search processes can use it.
"""

from collections.abc import Sequence

from pgvector.sqlalchemy import Vector
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import (
    Albums,
    Artists,
    MusiqlRepository,
    RecordArtistAssociation,
    TrackEmbeddings,
)


def contains(column, text: str):
    """Case-insensitive substring match, with LIKE wildcards in `text` escaped."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return column.ilike(f"%{escaped}%", escape="\\")


def track_artist_matches(text: str):
    """EXISTS condition: one of the track's artists matches `text`."""
    return (
        select(RecordArtistAssociation.record_uri)
        .join(Artists, RecordArtistAssociation.artist_uri == Artists.uri)
        .where(
            RecordArtistAssociation.record_uri == MusiqlRepository.uri,
            contains(Artists.artist_name, text),
        )
        .exists()
    )


async def seed_candidates(
    session: AsyncSession, title: str, artist: str | None = None, limit: int = 4
) -> list[str]:
    """Tracks the user most likely means by `title` (and `artist`), best first.

    Exact title matches rank first, then the shortest title, then the newest.
    "Lately by Mike Sherm" in title is split into title and artist. If title plus
    artist finds nothing, title alone is tried. Shared by the nl-search
    search_similar tool and the /like command so both pick the same seed.
    """
    title = title.strip()
    if not artist and " by " in title.lower():
        cut = title.lower().rindex(" by ")
        title, artist = title[:cut].strip(), title[cut + 4 :].strip()
    if not title:
        return []

    async def candidates(artist_filter: str | None) -> list[str]:
        stmt = select(MusiqlRepository.uri).where(
            contains(MusiqlRepository.title, title)
        )
        if artist_filter:
            stmt = stmt.where(track_artist_matches(artist_filter))
        stmt = stmt.order_by(
            (func.lower(MusiqlRepository.title) == title.lower()).desc(),
            func.length(MusiqlRepository.title),
            MusiqlRepository.created.desc(),
            MusiqlRepository.uri,
        ).limit(limit)
        return list((await session.execute(stmt)).scalars())

    uris = await candidates(artist)
    if not uris and artist:
        uris = await candidates(None)
    return uris


async def embedded_uris(session: AsyncSession, uris: Sequence[str]) -> set[str]:
    """The subset of `uris` that have an embedding (i.e. have been tagged)."""
    if not uris:
        return set()
    rows = await session.scalars(
        select(TrackEmbeddings.uri).where(TrackEmbeddings.uri.in_(list(uris)))
    )
    return set(rows)


async def similar_tracks(
    session: AsyncSession,
    uris: list[str],
    limit: int = 10,
    where: Sequence[ColumnElement] = (),
) -> list[tuple[str, float]]:
    """Nearest tracks to the seed `uris` by cosine distance, nearest first.

    The query vector is the average of the seeds' embeddings; seeds without an
    embedding are ignored, and the seeds themselves are excluded from the
    results. `where` conditions may reference TrackEmbeddings, MusiqlRepository
    and Albums (outer-joined on MusiqlRepository.album_uri). Returns [] if no
    seed has an embedding yet (not tagged).
    """
    if not uris:
        return []
    src = (
        select(func.avg(TrackEmbeddings.embedding, type_=Vector(512)).label("v"))
        .where(TrackEmbeddings.uri.in_(uris))
        .subquery("src")
    )
    distance = TrackEmbeddings.embedding.cosine_distance(src.c.v)
    stmt = (
        select(TrackEmbeddings.uri, distance.label("distance"))
        .select_from(TrackEmbeddings)
        .join(MusiqlRepository, MusiqlRepository.uri == TrackEmbeddings.uri)
        .outerjoin(Albums, MusiqlRepository.album_uri == Albums.uri)
        .join(src, src.c.v.is_not(None))
        .where(TrackEmbeddings.uri.not_in(uris), *where)
        .order_by(distance, TrackEmbeddings.uri)
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return [(row_uri, float(dist)) for row_uri, dist in rows]

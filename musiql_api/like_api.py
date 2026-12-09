"""/like: tracks that sound like a seed track, by CLAP embedding distance.

`/like <text>` in the search bar resolves <text> to one seed track (best match
first, see database.similarity.seed_candidates) and returns its nearest
neighbours along with the next few candidates, so the client can offer "not
this one?". When <text> is natural language or matches nothing,
/search/advanced sends it to the LLM instead, and the client posts the tracks
the LLM picks to POST /like as seeds: their embeddings are averaged.
GET /like/{uri} does the same for one known track (the per-row like button and
the candidate switcher).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.future import select
from sqlalchemy.orm import sessionmaker

from authtoken_api import get_current_user
from database.db import get_session
from database.models import (
    Albums,
    Artists,
    MusiqlRepository,
    RecordArtistAssociation,
    UserLirbary,
)
from database.similarity import (
    embedded_uris,
    seed_candidates,
    similar_tracks,
    track_artist_matches,
)
from settings import Settings, get_settings

like_router = APIRouter()

LIKE_COMMAND = "/like"
SEED_CANDIDATES = 4
MAX_SEEDS = 20


class LikeSeedsPayload(BaseModel):
    uris: list[str] = Field(min_length=1, max_length=MAX_SEEDS)


async def track_results(session, uris: list[str], user_id: str) -> list[dict]:
    """`uris` as search result rows (the /search/advanced shape), in order."""
    if not uris:
        return []
    rows = (
        await session.execute(
            select(MusiqlRepository, Artists, Albums)
            .select_from(MusiqlRepository)
            .outerjoin(Albums, MusiqlRepository.album_uri == Albums.uri)
            .outerjoin(
                RecordArtistAssociation,
                MusiqlRepository.uri == RecordArtistAssociation.record_uri,
            )
            .outerjoin(Artists, RecordArtistAssociation.artist_uri == Artists.uri)
            .where(MusiqlRepository.uri.in_(uris))
        )
    ).all()
    in_library = set(
        (
            await session.execute(
                select(UserLirbary.record_id).where(
                    UserLirbary.user_id == user_id, UserLirbary.record_id.in_(uris)
                )
            )
        ).scalars()
    )

    by_uri: dict[str, dict] = {}
    for rec, artist, alb in rows:
        row = by_uri.get(rec.uri)
        if row is None:
            row = by_uri[rec.uri] = {
                "uri": rec.uri,
                "album_uri": alb.uri if alb else None,
                "title": rec.title,
                "album": alb.album_name if alb else None,
                "duration_ms": rec.duration_ms,
                "artists": [],
                "added_by": rec.added_by,
                "in_library": rec.uri in in_library,
                "preview_url": alb.cover_preview_url if alb else None,
                "thumbnail_url": alb.cover_thumbnail_url if alb else None,
            }
        if artist is not None:
            row["artists"].append({"uri": artist.uri, "name": artist.artist_name})
    return [by_uri[u] for u in uris if u in by_uri]


async def _artist_candidates(session, text: str) -> list[str]:
    """Fallback seeds when no title matches: the newest tracks by a matching artist."""
    stmt = (
        select(MusiqlRepository.uri)
        .where(track_artist_matches(text))
        .order_by(MusiqlRepository.created.desc(), MusiqlRepository.uri)
        .limit(SEED_CANDIDATES)
    )
    return list((await session.execute(stmt)).scalars())


def _empty_like() -> dict:
    return {
        "results": [],
        "num_results": 0,
        "nl_fallback": False,
        "action": None,
        "like": {"seed": None, "seeds": [], "alternatives": [], "untagged": False},
    }


async def like_response(
    session, seeds: list[str], alternatives: list[str], user_id: str, limit: int
) -> dict:
    """Search response for the neighbours of `seeds` (averaged), plus a `like` block.

    like = {seed: first seed row, seeds: [rows], alternatives: [rows],
    untagged: bool}. Seeds without an embedding yet are ignored; if none has
    one, there are no results and untagged=True.
    """
    seeds = list(dict.fromkeys(seeds))
    untagged = not await embedded_uris(session, seeds)
    neighbours = [] if untagged else await similar_tracks(session, seeds, limit=limit)
    neighbour_uris = [u for u, _ in neighbours]
    rows = await track_results(
        session, [*seeds, *alternatives, *neighbour_uris], user_id
    )
    by_uri = {r["uri"]: r for r in rows}
    results = [by_uri[u] for u in neighbour_uris if u in by_uri]
    seed_rows = [by_uri[u] for u in seeds if u in by_uri]
    response = _empty_like()
    response.update(results=results, num_results=len(results))
    response["like"] = {
        "seed": seed_rows[0] if seed_rows else None,
        "seeds": seed_rows,
        "alternatives": [by_uri[u] for u in alternatives if u in by_uri],
        "untagged": untagged,
    }
    return response


async def like_from_text(
    session_maker: sessionmaker, text: str, user_id: str, limit: int
) -> dict:
    """Handle `/like <text>` as a title or artist: resolve the seed, then its
    neighbours. No match gives an empty response with no seeds (the caller may
    then send <text> to the LLM instead)."""
    text = text.strip()
    if text.startswith("/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="like takes a search, not another command",
        )
    async with session_maker() as session:
        candidates = []
        if text:
            candidates = await seed_candidates(
                session, text, limit=SEED_CANDIDATES
            ) or await _artist_candidates(session, text)
        if not candidates:
            return _empty_like()
        return await like_response(
            session, candidates[:1], candidates[1:], user_id, limit
        )


@like_router.get("/like/{uri}", response_model=None)
async def like_track(
    uri: str,
    session_maker: Annotated[sessionmaker, Depends(get_session)],
    user_id: Annotated[str, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    async with session_maker() as session:
        exists = await session.scalar(
            select(MusiqlRepository.uri).where(MusiqlRepository.uri == uri)
        )
        if exists is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="track not found"
            )
        return await like_response(session, [uri], [], user_id, settings.like_limit)


@like_router.post("/like", response_model=None)
async def like_seeds(
    payload: LikeSeedsPayload,
    session_maker: Annotated[sessionmaker, Depends(get_session)],
    user_id: Annotated[str, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Neighbours of several seeds at once (the tracks the LLM picked for a
    natural-language /like). Unknown uris are ignored."""
    async with session_maker() as session:
        return await like_response(
            session, payload.uris, [], user_id, settings.like_limit
        )

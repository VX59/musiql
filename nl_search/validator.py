"""Structured output model, URI validation (doc section 7.2), and track hydration."""

from collections.abc import Iterable
from typing import Annotated

from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import and_
from sqlalchemy.future import select
from sqlalchemy.orm import sessionmaker

from database.models import (
    Albums,
    Artists,
    MusiqlRepository,
    RecordArtistAssociation,
    UserLirbary,
)
from nl_search.context import JobContext
from nl_search.formatting import TRACK_URI_PATTERN, TRACK_URI_RE, with_kind
from settings import get_settings

# Only tracks can be queued.
URI_PATTERN = TRACK_URI_RE

INVALID_FORMAT = "invalid_format"
NOT_SEEN = "not_seen"
DUPLICATE = "duplicate"
NOT_FOUND = "not_found"
OVER_CAP = "over_cap"


class NLSearchResult(BaseModel):
    # Ordered: index 0 plays first. The pattern goes into the llama.cpp grammar, so
    # the model can only write well-formed track URIs here.
    uris: list[Annotated[str, Field(pattern=TRACK_URI_PATTERN)]]
    reason: str  # one or two sentences shown to the user


def is_valid_uri(uri) -> bool:
    return isinstance(uri, str) and URI_PATTERN.fullmatch(uri) is not None


def canonical_uri(uri):
    """Small models often drop the "record:" prefix; restore it before checking."""
    return with_kind(uri, "record")


def apply_static_rules(
    proposed: Iterable, seen: set[str]
) -> tuple[list[str], list[dict]]:
    """Rules 1-3 (invalid_format, not_seen, duplicate). Pure.

    Returns (survivors in order, rejected[{uri, reason}]).
    """
    accepted: list[str] = []
    accepted_set: set[str] = set()
    rejected: list[dict] = []
    for uri in map(canonical_uri, proposed):
        if not is_valid_uri(uri):
            rejected.append({"uri": uri, "reason": INVALID_FORMAT})
        elif uri not in seen:
            rejected.append({"uri": uri, "reason": NOT_SEEN})
        elif uri in accepted_set:
            rejected.append({"uri": uri, "reason": DUPLICATE})
        else:
            accepted.append(uri)
            accepted_set.add(uri)
    return accepted, rejected


def apply_existence_rule(
    uris: list[str], existing: set[str]
) -> tuple[list[str], list[dict]]:
    """Rule 4 (not_found), given the set of URIs known to exist. Pure."""
    accepted = [u for u in uris if u in existing]
    rejected = [{"uri": u, "reason": NOT_FOUND} for u in uris if u not in existing]
    return accepted, rejected


def apply_cap_rule(uris: list[str], max_songs: int) -> tuple[list[str], list[dict]]:
    """Rule 5 (over_cap). Pure."""
    cap = max(max_songs, 0)
    return uris[:cap], [{"uri": u, "reason": OVER_CAP} for u in uris[cap:]]


async def fetch_existing_uris(session_maker: sessionmaker, uris: list[str]) -> set[str]:
    if not uris:
        return set()
    stmt = select(MusiqlRepository.uri).where(MusiqlRepository.uri.in_(uris))
    async with session_maker() as session:
        result = await session.execute(stmt)
        return set(result.scalars().all())


async def hydrate_tracks(
    session_maker: sessionmaker, uris: list[str], user_id: str
) -> list[dict]:
    """Load full track dicts (same shape as /search/advanced results), in input order."""
    if not uris:
        return []

    stmt = (
        select(MusiqlRepository, Artists, Albums, UserLirbary.record_id)
        .select_from(MusiqlRepository)
        .outerjoin(Albums, MusiqlRepository.album_uri == Albums.uri)
        .outerjoin(
            RecordArtistAssociation,
            MusiqlRepository.uri == RecordArtistAssociation.record_uri,
        )
        .outerjoin(Artists, RecordArtistAssociation.artist_uri == Artists.uri)
        .outerjoin(
            UserLirbary,
            and_(
                UserLirbary.record_id == MusiqlRepository.uri,
                UserLirbary.user_id == user_id,
            ),
        )
        .where(MusiqlRepository.uri.in_(uris))
    )

    async with session_maker() as session:
        result = await session.execute(stmt)
        rows = result.all()

    tracks: dict[str, dict] = {}
    for rec, artist, alb, library_record_id in rows:
        track = tracks.get(rec.uri)
        if track is None:
            track = {
                "uri": rec.uri,
                "album_uri": alb.uri if alb is not None else rec.album_uri,
                "title": rec.title,
                "album": alb.album_name if alb is not None else None,
                "duration_ms": rec.duration_ms,
                "artists": [],
                "added_by": rec.added_by,
                "in_library": library_record_id is not None,
                "preview_url": alb.cover_preview_url if alb is not None else None,
                "thumbnail_url": alb.cover_thumbnail_url if alb is not None else None,
            }
            tracks[rec.uri] = track
        if artist is not None and all(a["uri"] != artist.uri for a in track["artists"]):
            track["artists"].append({"uri": artist.uri, "name": artist.artist_name})

    missing = [u for u in uris if u not in tracks]
    if missing:
        logger.warning(f"hydrate_tracks: {len(missing)} uris vanished: {missing}")

    return [tracks[u] for u in uris if u in tracks]


async def validate_and_hydrate(
    ctx: JobContext, proposed: list[str]
) -> tuple[list[dict], list[dict]]:
    """Apply rules 1-5 in order, hydrate accepted URIs, record a validate trace entry."""
    proposed = list(proposed or [])
    max_songs = get_settings().nl_search_max_songs

    survivors, rejected = apply_static_rules(proposed, ctx.seen_uris)

    existing = await fetch_existing_uris(ctx.session_maker, survivors)
    survivors, not_found = apply_existence_rule(survivors, existing)
    rejected.extend(not_found)

    accepted, over_cap = apply_cap_rule(survivors, max_songs)
    rejected.extend(over_cap)

    tracks = await hydrate_tracks(ctx.session_maker, accepted, ctx.user_id)

    ctx.trace.append(
        {
            "step": "validate",
            "proposed": proposed,
            "accepted": [t["uri"] for t in tracks],
            "rejected": rejected,
        }
    )
    logger.info(
        f"nl_search validate job={ctx.job_id} proposed={len(proposed)} "
        f"accepted={len(tracks)} rejected={len(rejected)}"
    )
    return tracks, rejected

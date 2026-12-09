"""Structured output model, id/URI validation (doc section 7.2), and track hydration."""

from collections.abc import Callable, Iterable
from typing import Annotated

from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import and_
from sqlalchemy.future import select
from sqlalchemy.orm import sessionmaker

from database.models import (
    Albums,
    Artists,
    MusiqlHistory,
    MusiqlRepository,
    RecordArtistAssociation,
    UserLirbary,
)
from nl_search.context import JobContext
from nl_search.formatting import TRACK_ID_PATTERN, TRACK_ID_RE, song_key
from settings import get_settings

INVALID_FORMAT = "invalid_format"
NOT_SEEN = "not_seen"
DUPLICATE = "duplicate"
SAME_SONG = "same_song"
NOT_FOUND = "not_found"
OUT_OF_SCOPE = "out_of_scope"
OVER_CAP = "over_cap"


class NLSearchResult(BaseModel):
    # Short track ids (t1, t2, …) from tool results, in play order: index 0 plays
    # first. The pattern goes into the llama.cpp grammar (only tracks can be queued).
    ids: list[Annotated[str, Field(pattern=TRACK_ID_PATTERN)]]
    reason: str  # one or two sentences shown to the user


def is_valid_id(ref) -> bool:
    return isinstance(ref, str) and TRACK_ID_RE.fullmatch(ref.strip()) is not None


def apply_static_rules(
    proposed: Iterable, resolve: Callable[[str], str | None]
) -> tuple[list[str], list[dict]]:
    """Rules 1-3 (invalid_format, not_seen, duplicate) on the proposed ids. Pure
    apart from `resolve` (id -> URI, or None if this job never issued the id).

    Returns (survivor URIs in order, rejected[{id, uri, reason}]).
    """
    accepted: list[str] = []
    accepted_set: set[str] = set()
    rejected: list[dict] = []
    for ref in proposed:
        uri = resolve(ref) if is_valid_id(ref) else None
        if not is_valid_id(ref):
            rejected.append({"id": ref, "uri": None, "reason": INVALID_FORMAT})
        elif uri is None:
            rejected.append({"id": ref, "uri": None, "reason": NOT_SEEN})
        elif uri in accepted_set:
            rejected.append({"id": ref, "uri": uri, "reason": DUPLICATE})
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


def apply_same_song_rule(
    uris: list[str], keys: dict[str, tuple]
) -> tuple[list[str], list[dict]]:
    """Rule 4b (same_song): keep only the first uri of each song. Pure.

    `keys` maps uri -> song_key; the same recording can exist under several uris,
    and one search must never queue a song twice.
    """
    accepted: list[str] = []
    taken: set[tuple] = set()
    rejected: list[dict] = []
    for uri in uris:
        key = keys.get(uri)
        if key is not None and key in taken:
            rejected.append({"uri": uri, "reason": SAME_SONG})
            continue
        if key is not None:
            taken.add(key)
        accepted.append(uri)
    return accepted, rejected


def apply_scope_rule(
    uris: list[str], allowed: set[str]
) -> tuple[list[str], list[dict]]:
    """Rule 4c (out_of_scope): in the /history scope, drop tracks the user has
    never played. The tools already filter; this catches ids issued outside
    the filter, such as a search_similar seed. Pure."""
    accepted = [u for u in uris if u in allowed]
    rejected = [{"uri": u, "reason": OUT_OF_SCOPE} for u in uris if u not in allowed]
    return accepted, rejected


async def fetch_played(
    session_maker: sessionmaker, uris: list[str], user_id: str
) -> set[str]:
    """The subset of `uris` the user has played at least once."""
    if not uris:
        return set()
    stmt = (
        select(MusiqlHistory.uri)
        .where(MusiqlHistory.user_id == user_id, MusiqlHistory.uri.in_(uris))
        .distinct()
    )
    async with session_maker() as session:
        return set((await session.execute(stmt)).scalars())


def apply_cap_rule(uris: list[str], max_songs: int) -> tuple[list[str], list[dict]]:
    """Rule 5 (over_cap). Pure."""
    cap = max(max_songs, 0)
    return uris[:cap], [{"uri": u, "reason": OVER_CAP} for u in uris[cap:]]


async def fetch_song_keys(
    session_maker: sessionmaker, uris: list[str]
) -> dict[str, tuple]:
    """uri -> song_key for the uris that exist in the catalog."""
    if not uris:
        return {}
    stmt = (
        select(MusiqlRepository.uri, MusiqlRepository.title, Artists.artist_name)
        .outerjoin(
            RecordArtistAssociation,
            MusiqlRepository.uri == RecordArtistAssociation.record_uri,
        )
        .outerjoin(Artists, RecordArtistAssociation.artist_uri == Artists.uri)
        .where(MusiqlRepository.uri.in_(uris))
    )
    async with session_maker() as session:
        rows = (await session.execute(stmt)).all()
    titles: dict[str, str] = {}
    artists: dict[str, list[str]] = {}
    for uri, title, name in rows:
        titles[uri] = title
        if name is not None:
            artists.setdefault(uri, []).append(name)
    return {u: song_key(t, artists.get(u)) for u, t in titles.items()}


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
    """Resolve the proposed short ids to URIs, apply rules 1-5 in order (4c drops
    unplayed tracks in the /history scope, 4b a second copy of the same song,
    both before the cap), hydrate accepted URIs, and record
    a validate trace entry with the job's id -> URI map."""
    proposed = list(proposed or [])
    max_songs = get_settings().nl_search_max_songs

    survivors, rejected = apply_static_rules(proposed, ctx.refs.resolve)

    keys = await fetch_song_keys(ctx.session_maker, survivors)
    survivors, not_found = apply_existence_rule(survivors, set(keys))
    rejected.extend(not_found)

    if ctx.scope == "history":
        played = await fetch_played(ctx.session_maker, survivors, ctx.user_id)
        survivors, out_of_scope = apply_scope_rule(survivors, played)
        rejected.extend(out_of_scope)

    survivors, same_song = apply_same_song_rule(survivors, keys)
    rejected.extend(same_song)

    accepted, over_cap = apply_cap_rule(survivors, max_songs)
    rejected.extend(over_cap)

    tracks = await hydrate_tracks(ctx.session_maker, accepted, ctx.user_id)

    for entry in rejected:  # later rules work on URIs; name the id the model used
        entry.setdefault("id", ctx.refs.to_id.get(entry["uri"]))

    ctx.trace.append(
        {
            "step": "validate",
            "proposed": proposed,
            "accepted": [t["uri"] for t in tracks],
            "rejected": rejected,
            "refs": dict(ctx.refs.to_uri),
        }
    )
    logger.info(
        f"nl_search validate job={ctx.job_id} proposed={len(proposed)} "
        f"accepted={len(tracks)} rejected={len(rejected)}"
    )
    return tracks, rejected

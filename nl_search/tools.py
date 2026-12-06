"""Read-only tools for the NL search agent.

`build_tools(ctx)` returns LangChain tools bound to one job. The requesting
user's id comes from `ctx` through a closure and is never a tool argument.
Every call is traced into `ctx.trace`, streamed as a `progress` event, and the
URIs it returned are added to `ctx.seen_uris` for the validator.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Literal

from langchain_core.tools import BaseTool, StructuredTool
from loguru import logger
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import Select, extract, func, tuple_
from sqlalchemy.future import select

from database.models import (
    AlbumArtistAssociation,
    Albums,
    Artists,
    Models,
    MusiqlHistory,
    MusiqlRepository,
    NLSearchLog,
    RecordArtistAssociation,
    UserLirbary,
)
from settings import get_settings

from .context import JobContext
from .formatting import (
    count_rows,
    extract_uris,
    format_rows,
    format_tracks,
    is_truncated,
    parse_time,
)

PREVIEW_CHARS = 500
MAX_SAMPLE = 10
NO_TRACKS = "no tracks found"


# --------------------------------------------------------------------------- #
# Argument schemas
# --------------------------------------------------------------------------- #


class TrackFilters(BaseModel):
    title: str | None = Field(None, description="Part of the track title")
    artist: str | None = Field(None, description="Part of an artist name")
    album: str | None = Field(None, description="Part of the album name")
    released_after: int | None = Field(
        None, description="Earliest release year, inclusive"
    )
    released_before: int | None = Field(
        None, description="Latest release year, inclusive"
    )
    min_duration_s: int | None = Field(None, description="Minimum length in seconds")
    max_duration_s: int | None = Field(None, description="Maximum length in seconds")
    added_by: str | None = Field(None, description="Name of the uploader")
    limit: int | None = Field(None, description="Maximum number of tracks")


class SearchTracksArgs(TrackFilters):
    in_my_library: bool | None = Field(
        None,
        description="true = only tracks in my library, false = only tracks not in it",
    )


class SearchArtistsArgs(BaseModel):
    name: str = Field(..., description="Part of the artist name")


class SearchAlbumsArgs(BaseModel):
    name: str | None = Field(None, description="Part of the album name")
    artist: str | None = Field(None, description="Part of an album artist name")
    released_after: int | None = Field(
        None, description="Earliest release year, inclusive"
    )
    released_before: int | None = Field(
        None, description="Latest release year, inclusive"
    )


class AlbumTracksArgs(BaseModel):
    album_uri: str | None = Field(None, description="Album uri from search_albums")
    after_track_uri: str | None = Field(
        None,
        description="A track uri: use its album and list only the tracks after it",
    )


class ArtistTracksArgs(BaseModel):
    artist_uri: str = Field(..., description="Artist uri from search_artists")


class RecentlyAddedArgs(BaseModel):
    days: int | None = Field(30, description="Look back this many days")


class HistoryArgs(BaseModel):
    since: str | None = Field(
        None, description="Start of the window: ISO date or relative like 7d or 24h"
    )
    until: str | None = Field(
        None, description="End of the window: ISO date or relative like 1d"
    )
    min_plays: int | None = Field(None, description="Minimum plays in the window")
    skipped: bool | None = Field(
        None,
        description="true = only plays I skipped, false = only plays I let run",
    )
    skip_threshold: float | None = Field(
        0.5, description="Fraction of the track below which a play counts as skipped"
    )
    order_by: Literal["plays", "recent"] | None = Field(
        "plays", description="plays = most played first, recent = latest first"
    )


class LastPlayedArgs(BaseModel):
    n: int | None = Field(5, description="How many recent plays")


class SampleArgs(BaseModel):
    seed_uri: str = Field(..., description="Track uri to start from")
    n: int | None = Field(10, description="How many tracks, at most 10")


class PastSearchesArgs(BaseModel):
    since: str | None = Field(
        "30d", description="ISO date or relative like 7d; default 30d"
    )
    contains: str | None = Field(None, description="Part of the past search text")
    limit: int | None = Field(5, description="How many past searches")


# --------------------------------------------------------------------------- #
# Query helpers
# --------------------------------------------------------------------------- #


def _like(column, text: str):
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return column.ilike(f"%{escaped}%", escape="\\")


def _cap(limit: int | None, row_limit: int, default: int | None = None) -> int:
    if limit is None:
        limit = default if default is not None else row_limit
    return max(1, min(int(limit), row_limit))


def _track_artist_matches(text: str):
    return (
        select(RecordArtistAssociation.record_uri)
        .join(Artists, RecordArtistAssociation.artist_uri == Artists.uri)
        .where(
            RecordArtistAssociation.record_uri == MusiqlRepository.uri,
            _like(Artists.artist_name, text),
        )
        .exists()
    )


def _album_artist_matches(text: str):
    return (
        select(AlbumArtistAssociation.album_uri)
        .join(Artists, AlbumArtistAssociation.artist_uri == Artists.uri)
        .where(
            AlbumArtistAssociation.album_uri == Albums.uri,
            _like(Artists.artist_name, text),
        )
        .exists()
    )


def _in_library(user_id: str):
    return (
        select(UserLirbary.record_id)
        .where(
            UserLirbary.user_id == user_id,
            UserLirbary.record_id == MusiqlRepository.uri,
        )
        .exists()
    )


def _year_filters(stmt: Select, after: int | None, before: int | None) -> Select:
    if after is not None:
        stmt = stmt.where(extract("year", Albums.release_date) >= after)
    if before is not None:
        stmt = stmt.where(extract("year", Albums.release_date) <= before)
    return stmt


def _track_uri_stmt() -> Select:
    """Distinct track URIs; Albums is joined 1:1 so filters never duplicate rows."""
    return (
        select(MusiqlRepository.uri)
        .select_from(MusiqlRepository)
        .outerjoin(Albums, MusiqlRepository.album_uri == Albums.uri)
    )


def _apply_track_filters(stmt: Select, f: dict) -> Select:
    if f.get("title"):
        stmt = stmt.where(_like(MusiqlRepository.title, f["title"]))
    if f.get("artist"):
        stmt = stmt.where(_track_artist_matches(f["artist"]))
    if f.get("album"):
        stmt = stmt.where(_like(Albums.album_name, f["album"]))
    if f.get("added_by"):
        stmt = stmt.where(_like(MusiqlRepository.added_by, f["added_by"]))
    if f.get("min_duration_s") is not None:
        stmt = stmt.where(MusiqlRepository.duration_ms >= f["min_duration_s"] * 1000)
    if f.get("max_duration_s") is not None:
        stmt = stmt.where(MusiqlRepository.duration_ms <= f["max_duration_s"] * 1000)
    return _year_filters(stmt, f.get("released_after"), f.get("released_before"))


async def _fetch_limited(session, stmt: Select, limit: int) -> tuple[list, int]:
    """Run `stmt` with limit+1; return (rows[:limit], how many more matched)."""
    rows = (await session.execute(stmt.limit(limit + 1))).all()
    if len(rows) <= limit:
        return rows, 0
    count_stmt = select(func.count()).select_from(
        stmt.order_by(None).limit(None).subquery()
    )
    total = (await session.execute(count_stmt)).scalar_one()
    return rows[:limit], max(total - limit, 1)


async def _hydrate(session, uris: list[str]) -> dict[str, dict]:
    """Map uri -> {uri, title, artists, album, release_date, duration_ms}."""
    uris = list(dict.fromkeys(uris))
    if not uris:
        return {}
    track_rows = (
        await session.execute(
            select(
                MusiqlRepository.uri,
                MusiqlRepository.title,
                MusiqlRepository.duration_ms,
                Albums.album_name,
                Albums.release_date,
            )
            .select_from(MusiqlRepository)
            .outerjoin(Albums, MusiqlRepository.album_uri == Albums.uri)
            .where(MusiqlRepository.uri.in_(uris))
        )
    ).all()
    tracks = {
        row.uri: {
            "uri": row.uri,
            "title": row.title,
            "duration_ms": row.duration_ms,
            "album": row.album_name,
            "release_date": row.release_date,
            "artists": [],
        }
        for row in track_rows
    }
    artist_rows = (
        await session.execute(
            select(RecordArtistAssociation.record_uri, Artists.artist_name)
            .join(Artists, RecordArtistAssociation.artist_uri == Artists.uri)
            .where(RecordArtistAssociation.record_uri.in_(uris))
            .order_by(RecordArtistAssociation.record_uri, Artists.artist_name)
        )
    ).all()
    for record_uri, name in artist_rows:
        if record_uri in tracks:
            tracks[record_uri]["artists"].append(name)
    return tracks


async def _album_artists(session, album_uris: list[str]) -> dict[str, list[str]]:
    if not album_uris:
        return {}
    rows = (
        await session.execute(
            select(AlbumArtistAssociation.album_uri, Artists.artist_name)
            .join(Artists, AlbumArtistAssociation.artist_uri == Artists.uri)
            .where(AlbumArtistAssociation.album_uri.in_(album_uris))
            .order_by(AlbumArtistAssociation.album_uri, Artists.artist_name)
        )
    ).all()
    out: dict[str, list[str]] = {}
    for album_uri, name in rows:
        out.setdefault(album_uri, []).append(name)
    return out


async def _track_list(session, stmt: Select, limit: int) -> str:
    """Run a track-URI query and format the hydrated result."""
    rows, more = await _fetch_limited(session, stmt, limit)
    if not rows:
        return NO_TRACKS
    hydrated = await _hydrate(session, [r[0] for r in rows])
    tracks = [hydrated[r[0]] for r in rows if r[0] in hydrated]
    return format_tracks(tracks, more=more)


def _year(value: datetime | None) -> int | None:
    return value.year if value is not None else None


# --------------------------------------------------------------------------- #
# Tracing
# --------------------------------------------------------------------------- #


def _record(ctx: JobContext, entry: dict) -> None:
    ctx.trace.append(entry)
    try:
        ctx.emit("progress", entry)
    except Exception:  # noqa: BLE001 - tracing must never break a tool
        logger.exception(
            "nl_search: failed to emit progress", extra={"job": ctx.job_id}
        )


def _traced(
    ctx: JobContext, name: str, fn: Callable[..., Awaitable[str]]
) -> Callable[..., Awaitable[str]]:
    async def run(**kwargs) -> str:
        ctx.step += 1
        step = ctx.step
        args = {k: v for k, v in kwargs.items() if v is not None}
        started = perf_counter()
        error = None
        try:
            result = await fn(**kwargs)
        except ValueError as e:
            error = str(e)
            result = f"error: {e}"
        except Exception as e:  # noqa: BLE001 - errors go back to the LLM
            logger.exception(f"nl_search tool {name} failed", extra={"job": ctx.job_id})
            error = f"{type(e).__name__}: {e}"
            result = f"error: {name} failed ({type(e).__name__})"

        if error is None and result.startswith("error:"):
            error = result[len("error:") :].strip()
        if error is None:
            ctx.seen_uris.update(extract_uris(result))

        _record(
            ctx,
            {
                "step": step,
                "tool": name,
                "args": args,
                "result_count": count_rows(result),
                "result_preview": result[:PREVIEW_CHARS],
                "truncated": is_truncated(result),
                "duration_ms": int((perf_counter() - started) * 1000),
                "error": error,
            },
        )
        return result

    run.__name__ = name
    return run


def _validation_handler(ctx: JobContext, name: str) -> Callable[[Exception], str]:
    def handle(exc: Exception) -> str:
        if isinstance(exc, ValidationError):
            detail = "; ".join(
                f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
                for err in exc.errors()
            )
        else:
            detail = str(exc)
        ctx.step += 1
        _record(
            ctx,
            {
                "step": ctx.step,
                "tool": name,
                "args": {},
                "result_count": 0,
                "result_preview": "",
                "truncated": False,
                "duration_ms": 0,
                "error": f"bad arguments: {detail}",
            },
        )
        return f"error: bad arguments: {detail}"

    return handle


# --------------------------------------------------------------------------- #
# Tool factory
# --------------------------------------------------------------------------- #


def build_tools(ctx: JobContext) -> list[BaseTool]:
    row_limit = get_settings().nl_search_tool_row_limit
    user_id = ctx.user_id

    async def search_tracks(
        title=None,
        artist=None,
        album=None,
        released_after=None,
        released_before=None,
        min_duration_s=None,
        max_duration_s=None,
        added_by=None,
        in_my_library=None,
        limit=None,
    ) -> str:
        filters = locals()
        stmt = _apply_track_filters(_track_uri_stmt(), filters)
        if in_my_library is True:
            stmt = stmt.where(_in_library(user_id))
        elif in_my_library is False:
            stmt = stmt.where(~_in_library(user_id))
        stmt = stmt.order_by(MusiqlRepository.created.desc(), MusiqlRepository.uri)
        async with ctx.session_maker() as session:
            return await _track_list(session, stmt, _cap(limit, row_limit))

    async def search_artists(name: str) -> str:
        track_count = func.count(RecordArtistAssociation.record_uri)
        stmt = (
            select(Artists.uri, Artists.artist_name, track_count)
            .select_from(Artists)
            .outerjoin(
                RecordArtistAssociation,
                RecordArtistAssociation.artist_uri == Artists.uri,
            )
            .where(_like(Artists.artist_name, name))
            .group_by(Artists.uri, Artists.artist_name)
            .order_by(track_count.desc(), Artists.artist_name)
        )
        async with ctx.session_maker() as session:
            rows, more = await _fetch_limited(session, stmt, row_limit)
        return format_rows(
            ["uri", "name", "track_count"],
            [list(r) for r in rows],
            more=more,
            empty="no artists found",
        )

    async def search_albums(
        name=None, artist=None, released_after=None, released_before=None
    ) -> str:
        stmt = select(
            Albums.uri, Albums.album_name, Albums.release_date, Albums.total_tracks
        )
        if name:
            stmt = stmt.where(_like(Albums.album_name, name))
        if artist:
            stmt = stmt.where(_album_artist_matches(artist))
        stmt = _year_filters(stmt, released_after, released_before)
        stmt = stmt.order_by(Albums.release_date.desc(), Albums.uri)
        async with ctx.session_maker() as session:
            rows, more = await _fetch_limited(session, stmt, row_limit)
            artists = await _album_artists(session, [r.uri for r in rows])
        return format_rows(
            ["uri", "name", "artists", "year", "total_tracks"],
            [
                [
                    r.uri,
                    r.album_name,
                    ", ".join(artists.get(r.uri, [])),
                    _year(r.release_date),
                    r.total_tracks,
                ]
                for r in rows
            ],
            more=more,
            empty="no albums found",
        )

    async def get_album_tracks(
        album_uri: str | None = None, after_track_uri: str | None = None
    ) -> str:
        if not album_uri and not after_track_uri:
            raise ValueError("give album_uri or after_track_uri")
        async with ctx.session_maker() as session:
            after = None
            if after_track_uri:
                after = (
                    await session.execute(
                        select(MusiqlRepository).where(
                            MusiqlRepository.uri == after_track_uri
                        )
                    )
                ).scalar_one_or_none()
                if after is None:
                    return "error: track not found"
                album_uri = after.album_uri
            album = (
                await session.execute(select(Albums).where(Albums.uri == album_uri))
            ).scalar_one_or_none()
            if album is None:
                is_track = (
                    await session.execute(
                        select(MusiqlRepository.uri).where(
                            MusiqlRepository.uri == album_uri
                        )
                    )
                ).scalar_one_or_none()
                if is_track is not None:
                    return (
                        "error: that is a track uri, not an album uri. Pass it as "
                        "after_track_uri to get the rest of its album."
                    )
                return "error: album not found"
            artists = await _album_artists(session, [album_uri])
            head = format_rows(
                ["album_uri", "name", "artists", "year", "total_tracks"],
                [
                    [
                        album.uri,
                        album.album_name,
                        ", ".join(artists.get(album_uri, [])),
                        _year(album.release_date),
                        album.total_tracks,
                    ]
                ],
            )
            stmt = (
                _track_uri_stmt()
                .where(MusiqlRepository.album_uri == album_uri)
                .order_by(MusiqlRepository.created.asc(), MusiqlRepository.uri)
            )
            if after is not None:
                # Album order is insertion order (no track-number column).
                stmt = stmt.where(
                    tuple_(MusiqlRepository.created, MusiqlRepository.uri)
                    > tuple_(after.created, after.uri)
                )
            body = await _track_list(session, stmt, row_limit)
        return f"{head}\n\n{body}"

    async def get_artist_tracks(artist_uri: str) -> str:
        async with ctx.session_maker() as session:
            artist = (
                await session.execute(select(Artists).where(Artists.uri == artist_uri))
            ).scalar_one_or_none()
            if artist is None:
                return "error: artist not found"
            head = format_rows(
                ["artist_uri", "name"], [[artist.uri, artist.artist_name]]
            )
            credited = (
                select(RecordArtistAssociation.record_uri)
                .where(
                    RecordArtistAssociation.record_uri == MusiqlRepository.uri,
                    RecordArtistAssociation.artist_uri == artist_uri,
                )
                .exists()
            )
            stmt = (
                _track_uri_stmt()
                .where(credited)
                .order_by(
                    Albums.release_date.desc(),
                    MusiqlRepository.created.asc(),
                    MusiqlRepository.uri,
                )
            )
            body = await _track_list(session, stmt, row_limit)
        return f"{head}\n\n{body}"

    async def get_recently_added(days=30) -> str:
        days = 30 if days is None else max(1, int(days))
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        stmt = (
            _track_uri_stmt()
            .where(MusiqlRepository.created >= cutoff)
            .order_by(MusiqlRepository.created.desc(), MusiqlRepository.uri)
        )
        async with ctx.session_maker() as session:
            return await _track_list(session, stmt, row_limit)

    async def get_my_library(
        title=None,
        artist=None,
        album=None,
        released_after=None,
        released_before=None,
        min_duration_s=None,
        max_duration_s=None,
        added_by=None,
        limit=None,
    ) -> str:
        filters = locals()
        stmt = (
            _apply_track_filters(_track_uri_stmt(), filters)
            .join(UserLirbary, UserLirbary.record_id == MusiqlRepository.uri)
            .where(UserLirbary.user_id == user_id)
            .order_by(MusiqlRepository.created.desc(), MusiqlRepository.uri)
        )
        async with ctx.session_maker() as session:
            return await _track_list(session, stmt, _cap(limit, row_limit))

    async def get_my_history(
        since=None,
        until=None,
        min_plays=None,
        skipped=None,
        skip_threshold=0.5,
        order_by="plays",
    ) -> str:
        threshold = 0.5 if skip_threshold is None else float(skip_threshold)
        plays = func.count(MusiqlHistory.id).label("plays")
        avg_fraction = func.avg(MusiqlHistory.duration_played).label("avg_fraction")
        last_played = func.max(MusiqlHistory.listened_at).label("last_played")
        stmt = (
            select(MusiqlHistory.uri, plays, avg_fraction, last_played)
            .where(MusiqlHistory.user_id == user_id)
            .group_by(MusiqlHistory.uri)
        )
        if since:
            stmt = stmt.where(MusiqlHistory.listened_at >= parse_time(since))
        if until:
            end = parse_time(until)
            if len(until.strip()) == 10:  # bare date: include that whole day
                end += timedelta(days=1)
            stmt = stmt.where(MusiqlHistory.listened_at < end)
        if skipped is True:
            stmt = stmt.where(MusiqlHistory.duration_played < threshold)
        elif skipped is False:
            stmt = stmt.where(MusiqlHistory.duration_played >= threshold)
        if min_plays is not None:
            stmt = stmt.having(func.count(MusiqlHistory.id) >= min_plays)
        if order_by == "recent":
            stmt = stmt.order_by(last_played.desc(), MusiqlHistory.uri)
        else:
            stmt = stmt.order_by(plays.desc(), last_played.desc(), MusiqlHistory.uri)

        async with ctx.session_maker() as session:
            rows, more = await _fetch_limited(session, stmt, row_limit)
            if not rows:
                return "no plays found"
            hydrated = await _hydrate(session, [r.uri for r in rows])
        rows = [r for r in rows if r.uri in hydrated]
        return format_tracks(
            [hydrated[r.uri] for r in rows],
            extra_columns=["plays", "avg_fraction_played", "last_played"],
            extras=[[r.plays, float(r.avg_fraction), r.last_played] for r in rows],
            more=more,
        )

    async def get_last_played(n=5) -> str:
        n = _cap(n, row_limit, default=5)
        stmt = (
            select(
                MusiqlHistory.uri,
                MusiqlHistory.listened_at,
                MusiqlHistory.duration_played,
            )
            .where(MusiqlHistory.user_id == user_id)
            .order_by(MusiqlHistory.listened_at.desc(), MusiqlHistory.id.desc())
            .limit(n)
        )
        async with ctx.session_maker() as session:
            rows = (await session.execute(stmt)).all()
            if not rows:
                return "no plays found"
            hydrated = await _hydrate(session, [r.uri for r in rows])
        rows = [r for r in rows if r.uri in hydrated]
        return format_tracks(
            [hydrated[r.uri] for r in rows],
            extra_columns=["listened_at", "fraction_played"],
            extras=[[r.listened_at, float(r.duration_played)] for r in rows],
        )

    async def sample_from_my_model(seed_uri: str, n=10) -> str:
        n = _cap(n, min(MAX_SAMPLE, row_limit), default=MAX_SAMPLE)
        async with ctx.session_maker() as session:
            model_uri = (
                (
                    await session.execute(
                        select(Models.uri).where(Models.user_id == user_id)
                    )
                )
                .scalars()
                .first()
            )
        if model_uri is None:
            return "error: no_model"

        # Imported lazily: it pulls in boto3/S3 and is only needed here.
        from musiql_api.models_api import get_recommendation_api

        api = await asyncio.to_thread(get_recommendation_api, model_uri)
        note = ""
        start = seed_uri
        if seed_uri not in api.model:
            note = (
                "note: seed track is not in your model, sampled from a random start\n"
            )
            start = None
        # preempt is a random walk; oversample so dedupe still yields ~n tracks.
        samples = await asyncio.to_thread(api.preempt, start, n * 3)
        unique = [u for u in dict.fromkeys(samples) if u != seed_uri]

        async with ctx.session_maker() as session:
            hydrated = await _hydrate(session, unique)
        tracks = [hydrated[u] for u in unique if u in hydrated][:n]
        if not tracks:
            return note + NO_TRACKS
        return note + format_tracks(tracks)

    async def get_my_past_searches(since="30d", contains=None, limit=5) -> str:
        limit = _cap(limit, row_limit, default=5)
        stmt = (
            select(
                NLSearchLog.query,
                NLSearchLog.created_at,
                NLSearchLog.reason,
                NLSearchLog.result_uris,
            )
            .where(
                NLSearchLog.user_id == user_id,
                NLSearchLog.status == "result",
                NLSearchLog.created_at >= parse_time(since or "30d"),
            )
            .order_by(NLSearchLog.created_at.desc())
        )
        if contains:
            stmt = stmt.where(_like(NLSearchLog.query, contains))

        async with ctx.session_maker() as session:
            rows, more = await _fetch_limited(session, stmt, limit)
            if not rows:
                return "no past searches found"
            all_uris = [u for r in rows for u in (r.result_uris or [])]
            hydrated = await _hydrate(session, all_uris)

        blocks = []
        for r in rows:
            head = format_rows(
                ["query", "created_at", "reason"], [[r.query, r.created_at, r.reason]]
            )
            tracks = [hydrated[u] for u in (r.result_uris or []) if u in hydrated]
            body = format_tracks(tracks[:row_limit]) if tracks else NO_TRACKS
            blocks.append(f"{head}\n{body}")
        if more:
            blocks.append(f"(+{more} more searches)")
        return "\n\n".join(blocks)

    specs = [
        (
            search_tracks,
            SearchTracksArgs,
            (
                "Search all tracks by title, artist, album, release year, length or uploader. "
                "With no filters it returns the newest tracks."
            ),
        ),
        (
            search_artists,
            SearchArtistsArgs,
            "Find artists by name and get their uri and number of tracks.",
        ),
        (
            search_albums,
            SearchAlbumsArgs,
            "Find albums by name, artist or release year and get their uri.",
        ),
        (
            get_album_tracks,
            AlbumTracksArgs,
            (
                "List the tracks on one album, in album order. Pass after_track_uri "
                "to get the rest of the album after that track."
            ),
        ),
        (
            get_artist_tracks,
            ArtistTracksArgs,
            "List the tracks by one artist.",
        ),
        (
            get_recently_added,
            RecentlyAddedArgs,
            "List tracks added to the catalog in the last few days, newest first.",
        ),
        (
            get_my_library,
            TrackFilters,
            (
                "Search the tracks in my library by title, artist, album, release year, "
                "length or uploader."
            ),
        ),
        (
            get_my_history,
            HistoryArgs,
            (
                "Summarize what I listened to in a time window, with play counts. "
                "Use skipped to find tracks I skipped or let play."
            ),
        ),
        (
            get_last_played,
            LastPlayedArgs,
            "List the tracks I played most recently, newest first.",
        ),
        (
            sample_from_my_model,
            SampleArgs,
            (
                "Get tracks my listening habits suggest after a seed track. "
                "Use for 'more like this' requests."
            ),
        ),
        (
            get_my_past_searches,
            PastSearchesArgs,
            "List my earlier searches and the tracks they returned.",
        ),
    ]

    return [
        StructuredTool.from_function(
            coroutine=_traced(ctx, fn.__name__, fn),
            name=fn.__name__,
            description=description,
            args_schema=schema,
            handle_validation_error=_validation_handler(ctx, fn.__name__),
        )
        for fn, schema, description in specs
    ]

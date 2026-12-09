import asyncio
import base64
import binascii
import json
from datetime import datetime, timezone
from enum import Enum

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import HTMLResponse, JSONResponse
from loguru import logger
from pydantic import BaseModel
from sqlalchemy import Select, and_, delete, func, or_, update
from sqlalchemy.future import select
from sqlalchemy.orm import sessionmaker

from authtoken_api import get_current_user
from boto3_tools import S3, get_S3
from database.db import get_session
from database.models import (
    AlbumArtistAssociation,
    Albums,
    Artists,
    Models,
    MusiqlHistory,
    MusiqlRepository,
    RecordArtistAssociation,
    UserLirbary,
    Users,
)
from nl_search.routing import looks_like_nl
from settings import Settings, get_settings
from utility import timer_log

from .like_api import LIKE_COMMAND, like_from_text
from .models_api import GraphAMP, get_recommendation_api

musiql_api_router = APIRouter()


class AdvancedSearchPayload(BaseModel):
    history_id: int
    search_term: str
    duration_played: float
    # next_cursor from the previous page of the same search; None for page one.
    cursor: str | None = None


class SkipPayload(BaseModel):
    history_id: int
    duration_played: float


async def track_history(uri: str, user_id: str, session):
    new_record = MusiqlHistory(
        uri=uri,
        user_id=user_id,
        duration_played=1.0,
        listened_at=datetime.now(timezone.utc),
    )

    session.add(new_record)
    await session.commit()

    return new_record.id


PRESIGN_EXPIRES = 3600


async def presign_record(
    uri: str, session, s3_service: S3, user_id: str
) -> tuple[str, str]:
    stmt = select(MusiqlRepository.uri).where(MusiqlRepository.uri == uri)
    async with timer_log(label="serve song", extra={"user_id": user_id}):
        result = await session.execute(stmt)

    record_uri = result.scalar_one_or_none()

    if record_uri is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="record not found"
        )

    s3_key = f"musiql_dump/{record_uri}.wav"

    async with timer_log(label="get presigned url", extra={"user_id": user_id}):
        url = s3_service.get_presigned_url(s3_key, expires=PRESIGN_EXPIRES)

    return record_uri, url


@musiql_api_router.get("/serve/{uri}")
async def serve_record(
    uri: str,
    session_maker: sessionmaker = Depends(get_session),
    s3_service: S3 = Depends(get_S3),
    user_id: str = Depends(get_current_user),
):
    async with session_maker() as session:
        record_uri, url = await presign_record(uri, session, s3_service, user_id)
        history_id = await track_history(record_uri, user_id, session)

    body = {"url": url}
    headers = {"Content-Type": "application/json", "X-history-id": str(history_id)}
    return JSONResponse(content=body, headers=headers)


@musiql_api_router.get("/presign/{uri}")
async def presign_track(
    uri: str,
    session_maker: sessionmaker = Depends(get_session),
    s3_service: S3 = Depends(get_S3),
    user_id: str = Depends(get_current_user),
):
    if not uri.startswith("record:"):
        uri = f"record:{uri}"
    async with session_maker() as session:
        _, url = await presign_record(uri, session, s3_service, user_id)

    return {"url": url, "expires_in": PRESIGN_EXPIRES}


@musiql_api_router.get("/track/{uri}")
async def get_track(
    uri: str,
    session_maker: sessionmaker = Depends(get_session),
    user_id: str = Depends(get_current_user),
):
    if not uri.startswith("record:"):
        uri = f"record:{uri}"
    stmt = (
        select(MusiqlRepository, Albums.album_name)
        .outerjoin(Albums, Albums.uri == MusiqlRepository.album_uri)
        .where(MusiqlRepository.uri == uri)
    )
    artists_stmt = (
        select(Artists.artist_name)
        .join(
            RecordArtistAssociation, RecordArtistAssociation.artist_uri == Artists.uri
        )
        .where(RecordArtistAssociation.record_uri == uri)
    )
    async with session_maker() as session:
        row = (await session.execute(stmt)).first()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="record not found"
            )
        artists = (await session.execute(artists_stmt)).scalars().all()

    record, album_name = row
    return {
        "uri": record.uri,
        "title": record.title,
        "artists": artists,
        "album": album_name,
        "duration_ms": record.duration_ms,
    }


class QueryLang(str, Enum):
    library = "library"
    history = "history"
    album = "album"
    # Prefixes, handled in advanced_search_songs: run the rest as a search, then
    # the client plays the results (play) or puts them next in the queue (queue).
    play = "play"
    queue = "queue"


PREFIX_COMMANDS = {"/" + c.value: c.value for c in (QueryLang.play, QueryLang.queue)}
# "/find <search>": the exact search only, never the LLM. The response has
# `find` set so that on no match the client falls back to Spotify instead.
FIND_COMMAND = "/find"
# "/library [<search>]": the user's library, or the matches in it.
LIBRARY_COMMAND = "/" + QueryLang.library.value
# "/history [<search>]": tracks the user has played (any play counts), or the
# matches among them. Unlike /library, a natural-language or unmatched search
# goes to the LLM, scoped to the same tracks (nl_scope "history").
HISTORY_COMMAND = "/" + QueryLang.history.value
# Search commands choose how results are found; an action may precede one.
SEARCH_COMMANDS = {LIKE_COMMAND, FIND_COMMAND, LIBRARY_COMMAND, HISTORY_COMMAND}


def _text_match(text: str):
    """Title, uploader, album or artist contains `text`."""
    return or_(
        MusiqlRepository.title.ilike(f"%{text}%"),
        MusiqlRepository.added_by.ilike(f"%{text}%"),
        Albums.album_name.ilike(f"%{text}%"),
        Artists.artist_name.ilike(f"%{text}%"),
    )


def _with_metadata_joins(stmt: Select) -> Select:
    """Join a statement that already has MusiqlRepository to album and artists."""
    return (
        stmt.outerjoin(Albums, MusiqlRepository.album_uri == Albums.uri)
        .outerjoin(
            RecordArtistAssociation,
            MusiqlRepository.uri == RecordArtistAssociation.record_uri,
        )
        .outerjoin(Artists, RecordArtistAssociation.artist_uri == Artists.uri)
    )


def parse_search_query(search_term: str, user_id) -> tuple[Select, str | None]:
    """The matching tracks as distinct (uri, sort_key) rows, unordered.

    Results are listed by sort_key descending, then uri, so a page can resume
    after its last row (see _page_keys). The artist and album joins are only
    for filtering; _load_tracks fetches the metadata for a page.
    """
    words = search_term.split(" ")
    command = words[0][1:] if words[0].startswith("/") else None
    text = search_term[len(words[0]) :].strip()

    match command:
        case QueryLang.library:
            # "/library <text>" searches within the library, matching the same
            # columns as the standard search; "/library" alone lists all of it.
            stmt = _with_metadata_joins(
                select(MusiqlRepository.uri, MusiqlRepository.created.label("sort_key"))
                .select_from(UserLirbary)
                .join(MusiqlRepository, UserLirbary.record_id == MusiqlRepository.uri)
            ).where(UserLirbary.user_id == user_id)

        case QueryLang.history:
            # Every played track, most recently played first.
            played = (
                select(
                    MusiqlHistory.uri,
                    func.max(MusiqlHistory.listened_at).label("last_played"),
                )
                .where(MusiqlHistory.user_id == user_id)
                .group_by(MusiqlHistory.uri)
                .subquery("played")
            )
            stmt = _with_metadata_joins(
                select(MusiqlRepository.uri, played.c.last_played.label("sort_key"))
                .select_from(played)
                .join(MusiqlRepository, MusiqlRepository.uri == played.c.uri)
            )

        case _:  # standard repo search
            text = search_term
            stmt = _with_metadata_joins(
                select(
                    MusiqlRepository.uri, MusiqlRepository.created.label("sort_key")
                ).select_from(MusiqlRepository)
            )

    if text:
        stmt = stmt.where(_text_match(text))
    return stmt.distinct(), command


def _encode_cursor(sort_key: datetime, uri: str) -> str:
    raw = json.dumps([sort_key.isoformat(), uri]).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        sort_key, uri = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return datetime.fromisoformat(sort_key), uri
    except (binascii.Error, ValueError, TypeError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="invalid cursor"
        ) from e


def _page_keys(keys: Select, limit: int | None, cursor: str | None) -> Select:
    """Order the (uri, sort_key) rows, start after `cursor`, take limit + 1
    (the extra row says whether there is another page).

    Each row also carries `total`, the number of matches from the cursor on:
    the window is computed before LIMIT, so on the first page it is the count
    of the whole search."""
    k = keys.subquery("keys")
    stmt = select(k.c.uri, k.c.sort_key, func.count().over().label("total")).order_by(
        k.c.sort_key.desc(), k.c.uri
    )
    if cursor:
        after_key, after_uri = _decode_cursor(cursor)
        stmt = stmt.where(
            or_(
                k.c.sort_key < after_key,
                and_(k.c.sort_key == after_key, k.c.uri > after_uri),
            )
        )
    if limit is not None:
        stmt = stmt.limit(limit + 1)
    return stmt


async def _load_tracks(session, uris: list[str]) -> list[tuple]:
    """(record, album, artists) for each uri, in the order given."""
    if not uris:
        return []
    stmt = _with_metadata_joins(
        select(MusiqlRepository, Artists, Albums).select_from(MusiqlRepository)
    ).where(MusiqlRepository.uri.in_(uris))
    tracks: dict[str, tuple] = {}
    for rec, artist, alb in (await session.execute(stmt)).all():
        _, _, artists = tracks.setdefault(rec.uri, (rec, alb, []))
        if artist is not None:
            artists.append(artist)
    return [tracks[uri] for uri in uris if uri in tracks]


def _log_routing(
    query: str, user_id: str, route: str, nl_reason: str | None, num_results: int
) -> None:
    # kwargs both format the message and land in record["extra"] for tuning
    logger.info(
        "search routing: route={route} nl_reason={nl_reason} "
        "num_results={num_results} query={query!r}",
        query=query,
        route=route,
        nl_reason=nl_reason,
        num_results=num_results,
        user_id=user_id,
    )


def _nl_fallback_response(query: str, user_id: str, nl_reason: str) -> dict:
    """Tell the client to send `nl_query` to /search/nl with trigger `nl_reason`."""
    _log_routing(query, user_id, "nl", nl_reason, 0)
    return {
        "results": [],
        "num_results": 0,
        "nl_fallback": True,
        "nl_reason": nl_reason,
        "nl_query": query,
    }


async def _like_search(
    text: str,
    action: str | None,
    user_id: str,
    session_maker: sessionmaker,
    settings: Settings,
    payload: AdvancedSearchPayload,
) -> dict:
    """`/like <text>`. A title or artist resolves to one seed (like_api.py).
    Natural language, or text that matches nothing, goes to the LLM like any
    search; `then_like` tells the client to post the tracks it picks to
    POST /like as seeds, whose embeddings are averaged."""
    nl_shape = bool(
        text
        and settings.nl_search_enabled
        and looks_like_nl(text, settings.nl_route_min_words, settings.nl_route_prefixes)
    )
    if not nl_shape:
        response = await like_from_text(
            session_maker, text, user_id, settings.like_limit
        )
        if response["like"]["seeds"] or not text or not settings.nl_search_enabled:
            response["action"] = action
            _log_routing(
                payload.search_term, user_id, "like", None, response["num_results"]
            )
            return response
    # List mode (the trigger is the reason, not the action): the LLM picks
    # seeds; the action applies to their neighbours.
    response = _nl_fallback_response(
        text, user_id, "query_shape" if nl_shape else "no_match"
    )
    response["action"] = action
    response["then_like"] = True
    return response


@musiql_api_router.post("/search/advanced", response_model=None)
async def advanced_search_songs(
    payload: AdvancedSearchPayload = None,
    session_maker: sessionmaker = Depends(get_session),
    user_id: str = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
):
    # A query is [action] [search command] <text> (docs/nl-search.md, Modes).
    # Actions (/play, /queue) say what the client does with the results: play
    # them, or put them next in the queue. Search commands (/like, /find) say
    # how the results are found. Other slash commands stand alone.
    query = payload.search_term.strip()
    command_word, _, rest = query.partition(" ")
    action = PREFIX_COMMANDS.get(command_word.lower())
    if action:
        query = rest.strip()
        if not query:
            _log_routing(payload.search_term, user_id, "command", None, 0)
            return {
                "results": [],
                "num_results": 0,
                "nl_fallback": False,
                "action": action,
            }
        # After an action comes a search or a search command, never another
        # command: "/play /library" would play the whole library.
        if (
            query.startswith("/")
            and query.split(" ", 1)[0].lower() not in SEARCH_COMMANDS
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{command_word.lower()} takes a search, not another command",
            )

    search_word, _, search_rest = query.partition(" ")
    search_command = (
        search_word.lower() if search_word.lower() in SEARCH_COMMANDS else None
    )
    if search_command:
        query = search_rest.strip()
        if query.startswith("/"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{search_command} takes a search, not another command",
            )

    if search_command == LIBRARY_COMMAND:
        # An action needs a search: "/play /library" would play all of it.
        if action and not query:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"/{action} /library needs a search, e.g. /{action} /library thriller",
            )
        # The library search runs as the /library command (parse_search_query).
        query = f"{LIBRARY_COMMAND} {query}".strip()

    history = search_command == HISTORY_COMMAND
    if history and action and not query:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"/{action} /history needs a search, e.g. /{action} /history radiohead",
        )

    if search_command == LIKE_COMMAND:
        return await _like_search(
            query, action, user_id, session_maker, settings, payload
        )

    find = search_command == FIND_COMMAND
    if find and not query:
        _log_routing(payload.search_term, user_id, "find", None, 0)
        return {
            "results": [],
            "num_results": 0,
            "nl_fallback": False,
            "action": action,
            "find": True,
            "find_query": "",
        }
    nl_enabled = settings.nl_search_enabled and not find

    # "/history" alone lists the whole history, like "/library" alone.
    is_command = query.startswith("/") or (history and not query)
    route = "command" if is_command else "exact"

    def nl_fallback(nl_reason: str) -> dict:
        # After /play or /queue the LLM must pick songs in play order, so the
        # trigger is the action, whatever sent the query to it.
        response = _nl_fallback_response(query, user_id, action or nl_reason)
        response["action"] = action
        # The client sends this to /search/nl as `scope`.
        response["nl_scope"] = "history" if history else "all"
        return response

    if (
        not is_command
        and nl_enabled
        and not payload.cursor
        and looks_like_nl(
            query, settings.nl_route_min_words, settings.nl_route_prefixes
        )
    ):
        return nl_fallback("query_shape")

    keys, command = parse_search_query(
        f"{HISTORY_COMMAND} {query}".strip() if history else query, user_id
    )

    # Plain listings come in pages; /play and /queue take every match (exact
    # searches capped, as before) since the client acts on all of them.
    paged = not action
    if paged:
        limit = settings.search_page_size
    else:
        limit = None if is_command else settings.exact_search_limit
    cursor = payload.cursor if paged else None

    async with session_maker() as session:
        async with timer_log(label="search musiql", extra={"user_id": user_id}):
            page = (await session.execute(_page_keys(keys, limit, cursor))).all()
            next_cursor = None
            if limit is not None and len(page) > limit:
                page = page[:limit]
                if paged:
                    next_cursor = _encode_cursor(page[-1].sort_key, page[-1].uri)
            uris = [row.uri for row in page]
            tracks = await _load_tracks(session, uris)
        # Whole-search count, from the first page; the client keeps it.
        total = None if cursor else (page[0].total if page else 0)

        # A later page of a search that matched is never sent to the LLM.
        if not tracks and not is_command and nl_enabled and not cursor:
            return nl_fallback("no_match")

        if command == QueryLang.library:
            library_uris = set(uris)
        else:
            async with timer_log(
                label="filter search in library",
                extra={"user_id": user_id},
            ):
                library_uris = set(
                    (
                        await session.execute(
                            select(UserLirbary.record_id).where(
                                UserLirbary.user_id == user_id,
                                UserLirbary.record_id.in_(uris),
                            )
                        )
                    ).scalars()
                )

    response = {
        "results": [
            {
                "uri": rec.uri,
                "album_uri": alb.uri,
                "title": rec.title,
                "album": alb.album_name,
                "duration_ms": rec.duration_ms,
                "artists": [
                    {"uri": artist.uri, "name": artist.artist_name}
                    for artist in artists
                ],
                "added_by": rec.added_by,
                "in_library": rec.uri in library_uris,
                "preview_url": alb.cover_preview_url,
                "thumbnail_url": alb.cover_thumbnail_url,
            }
            for rec, alb, artists in tracks
        ],
    }

    response["num_results"] = len(response["results"])
    # Matches across all pages; None on later pages.
    response["total_results"] = total
    response["next_cursor"] = next_cursor
    response["nl_fallback"] = False
    response["action"] = action
    response["find"] = find
    response["find_query"] = query if find else None
    _log_routing(
        payload.search_term,
        user_id,
        "find" if find else route,
        None,
        response["num_results"],
    )
    if len(tracks) == 1 and not cursor and payload.history_id > 0:
        await update_duration(
            payload.history_id, payload.duration_played, session_maker=session_maker
        )

    return response


@musiql_api_router.get("/", response_class=HTMLResponse)
async def serve_player(
    settings: Settings = Depends(get_settings),
):
    html_path = "./musiql-desktop/dist/index.html"

    with open(html_path, "r", encoding="utf-8") as f:
        html_content = f.read()

    env_script = (
        "<script>window.__ENV__ = {"
        f'"MUSIQL_API_URL": "{settings.musiql_api_url}", '
        "};</script>"
    )
    html_content = html_content.replace("<!-- __ENV__ -->", env_script)

    return HTMLResponse(content=html_content, media_type="text/html")


async def update_duration(
    history_id: int, duration: float, session_maker: sessionmaker
):
    stmt = (
        update(MusiqlHistory)
        .values(duration_played=duration)
        .where(MusiqlHistory.id == history_id)
    )
    async with session_maker() as session:
        await session.execute(stmt)
        await session.commit()


@musiql_api_router.post("/log/engagement/")
async def log_engagement(
    skip_payload: SkipPayload,
    session_maker: sessionmaker = Depends(get_session),
    user_id: str = Depends(get_current_user),
):
    await update_duration(
        skip_payload.history_id,
        skip_payload.duration_played,
        session_maker=session_maker,
    )
    return {"status": "ok"}


@musiql_api_router.get("/library/add/{uri}")
async def add_to_library(
    uri: str,
    session_maker: sessionmaker = Depends(get_session),
    user_id: str = Depends(get_current_user),
):
    new_record = UserLirbary(user_id=user_id, record_id=uri)

    async with session_maker() as session, session.begin():
        session.add(new_record)

    return {"status": f"successfully added {uri} to {user_id}'s library"}


@musiql_api_router.get("/library/remove/{uri}")
async def remove_from_library(
    uri: str,
    session_maker: sessionmaker = Depends(get_session),
    user_id: str = Depends(get_current_user),
):
    stmt = delete(UserLirbary).where(
        UserLirbary.user_id == user_id, UserLirbary.record_id == uri
    )

    async with session_maker() as session, session.begin():
        await session.execute(stmt)

    return {"status": f"successfully removed {uri} from {user_id}'s library"}


@musiql_api_router.get("/sample/{uri}")
async def sample_song(
    uri: str,
    session_maker: sessionmaker = Depends(get_session),
    user_id: str = Depends(get_current_user),
):
    async with session_maker() as session:
        stmt = (
            select(Models.uri)
            .select_from(Users)
            .where(Users.uri == user_id)
            .join(Models, Users.uri == Models.user_id)
        )

        async with timer_log(label="get model", extra={"user_id": user_id}):
            result = await session.execute(stmt)

        model_uri = result.scalar_one_or_none()
        if model_uri is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="model not found"
            )

        async with timer_log(label="load model", extra={"user_id": user_id}):
            loop = asyncio.get_event_loop()
            recommendation_api: GraphAMP = await loop.run_in_executor(
                None, get_recommendation_api, model_uri
            )

        states: list[str] = recommendation_api.preempt(uri)
        if not states:
            return []

        stmt = (
            select(MusiqlRepository, Artists, Albums)
            .select_from(MusiqlRepository)
            .join(
                RecordArtistAssociation,
                MusiqlRepository.uri == RecordArtistAssociation.record_uri,
            )
            .join(Artists, RecordArtistAssociation.artist_uri == Artists.uri)
            .join(Albums, MusiqlRepository.album_uri == Albums.uri)
        ).where(MusiqlRepository.uri.in_(states))

        async with timer_log(label="sample song", extra={"user_id": user_id}):
            result = await session.execute(stmt)

        sample_records = result.all()

        if not sample_records:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="no records found"
            )

        by_uri = {rec.uri: (rec, art, alb) for rec, art, alb in sample_records}
        ordered_records = [by_uri[u] for u in states if u in by_uri]

        # goes into the queue
        content = [
            {
                "uri": rec.uri,
                "album_uri": alb.uri,
                "title": rec.title,
                "album": alb.album_name,
                "duration_ms": rec.duration_ms,
                "artists": [
                    {"uri": artist.uri, "name": artist.artist_name}
                    for record, artist, _ in sample_records
                    if record.uri == rec.uri
                ],
                "preview_url": alb.cover_preview_url,
                "thumbnail_url": alb.cover_thumbnail_url,
            }
            for i, (rec, _, alb) in enumerate(ordered_records)
            if rec.uri not in list(by_uri.values())[:i]
        ]

        return content


class SkipsResponse(BaseModel):
    uri: str
    skips: list[float]


@musiql_api_router.get("/skips/{uri}", response_model=SkipsResponse)
async def get_skips(
    uri: str,
    session_maker: sessionmaker = Depends(get_session),
    user_id: str = Depends(get_current_user),
):
    stmt = select(MusiqlHistory).where(
        MusiqlHistory.user_id == user_id,
        MusiqlHistory.duration_played < 1,
        MusiqlHistory.uri == uri,
    )

    async with session_maker() as session:
        skips: list[MusiqlHistory] = (await session.execute(stmt)).scalars().all()
        print(skips)
        response = {"uri": uri, "skips": [skip.duration_played for skip in skips]}
        return response


@musiql_api_router.get("/album/{uri}")
async def get_album(
    uri: str,
    session_maker: sessionmaker = Depends(get_session),
    user_id: str = Depends(get_current_user),
):
    album_stmt = (
        select(Albums, Artists)
        .select_from(Albums)
        .outerjoin(
            AlbumArtistAssociation, Albums.uri == AlbumArtistAssociation.album_uri
        )
        .outerjoin(Artists, AlbumArtistAssociation.artist_uri == Artists.uri)
        .where(Albums.uri == uri)
    )
    tracks_stmt = (
        select(MusiqlRepository, Artists, UserLirbary)
        .select_from(MusiqlRepository)
        .outerjoin(
            RecordArtistAssociation,
            MusiqlRepository.uri == RecordArtistAssociation.record_uri,
        )
        .outerjoin(Artists, RecordArtistAssociation.artist_uri == Artists.uri)
        .outerjoin(
            UserLirbary,
            (UserLirbary.record_id == MusiqlRepository.uri)
            & (UserLirbary.user_id == user_id),
        )
        .where(MusiqlRepository.album_uri == uri)
        .order_by(MusiqlRepository.created)
    )
    async with session_maker() as session:
        album_rows = (await session.execute(album_stmt)).all()
        if not album_rows:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="album not found"
            )
        album = album_rows[0][0]
        album_artists = [
            {"uri": row[1].uri, "name": row[1].artist_name}
            for row in album_rows
            if row[1] is not None
        ]
        track_rows = (await session.execute(tracks_stmt)).all()

    seen: list[str] = []
    return {
        "title": album.album_name,
        "artists": album_artists,
        "preview_url": album.cover_preview_url,
        "cover_url": album.cover_full_size_url,
        "tracks": [
            {
                "uri": rec.uri,
                "album_uri": uri,
                "title": rec.title,
                "album": album.album_name,
                "artists": [
                    {"uri": r[1].uri, "name": r[1].artist_name}
                    for r in track_rows
                    if r[0].uri == rec.uri and r[1] is not None
                ],
                "preview_url": album.cover_preview_url,
                "cover_url": album.cover_full_size_url,
                "in_library": lib is not None,
            }
            for rec, _, lib in track_rows
            if rec.uri not in seen and not seen.append(rec.uri)
        ],
    }


@musiql_api_router.get("/artist/{uri}")
async def get_artist(
    uri: str,
    session_maker: sessionmaker = Depends(get_session),
    user_id: str = Depends(get_current_user),
):
    artist_stmt = select(Artists).where(Artists.uri == uri)
    albums_stmt = (
        select(Albums)
        .select_from(AlbumArtistAssociation)
        .join(Albums, AlbumArtistAssociation.album_uri == Albums.uri)
        .where(AlbumArtistAssociation.artist_uri == uri)
        .order_by(Albums.release_date.desc())
    )
    async with session_maker() as session:
        artist = (await session.execute(artist_stmt)).scalars().first()
        if artist is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="artist not found"
            )
        album_rows = (await session.execute(albums_stmt)).scalars().all()

    seen_albums: set[str] = set()
    return {
        "uri": artist.uri,
        "artist_name": artist.artist_name,
        "albums": [
            {
                "uri": alb.uri,
                "album_name": alb.album_name,
                "cover_thumbnail_url": alb.cover_thumbnail_url,
                "cover_url": alb.cover_full_size_url,
                "release_date": alb.release_date.isoformat()
                if alb.release_date is not None
                else None,
            }
            for alb in album_rows
            if alb.uri not in seen_albums and not seen_albums.add(alb.uri)
        ],
    }

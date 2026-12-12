"""Read-only tools for the NL search agent.

`build_tools(ctx)` returns `@tool` functions bound to one job. The requesting
user's id comes from `ctx` through a closure and is never a tool argument.
`ToolTraceMiddleware` records every call into `ctx.trace`, streams it as a
`progress` event, and replaces every catalog URI in a result with a short per-job id
(`ctx.refs`, docs/nl-search-latency.md section 3). Tools take those ids as arguments
and resolve them with `_uri`.
"""

import json
import re
from datetime import datetime, timedelta, timezone
from difflib import get_close_matches
from time import perf_counter
from typing import Annotated, Literal

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, tool
from loguru import logger
from musiql_kg import load as load_kg
from pydantic import Field
from sqlalchemy import (
    ColumnElement,
    Float,
    Select,
    case,
    cast,
    extract,
    func,
    literal_column,
    or_,
    tuple_,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.future import select

from database.models import (
    AlbumArtistAssociation,
    Albums,
    Artists,
    MusiqlHistory,
    MusiqlRepository,
    NLSearchLog,
    RecordArtistAssociation,
    UserLirbary,
)
from database.similarity import (
    artist_seed_uris,
    contains,
    embedded_uris,
    find_artist,
    not_by_artist,
    seed_candidates,
    similar_tracks,
    track_artist_matches,
)
from settings import get_settings

from .context import JobContext
from .formatting import (
    ALBUM_ID_PATTERN,
    ARTIST_ID_PATTERN,
    TRACK_ID_PATTERN,
    count_rows,
    format_rows,
    format_tracks,
    is_truncated,
    parse_time,
    song_key,
    uris_to_ids,
)
from .prompt import FINAL_TOOL_NAME
from .tag_args import (
    ALL_CATEGORIES,
    LYRIC_CATEGORIES,
    SOUND_CATEGORIES,
    Drums,
    Energy,
    Era,
    Instruments,
    LyricStyle,
    Mood,
    Production,
    Require,
    Sentiment,
    Style,
    Themes,
    Vocals,
)

PREVIEW_CHARS = 500
NO_TRACKS = "no tracks found"
UNKNOWN_SEED = (
    "error: that track is no longer in the catalog. Pass the song's title as "
    "seed_title (and its artist as seed_artist) instead."
)
NO_SEED_MATCH = "error: no track or artist matches that seed_title / seed_artist"
NO_ARTIST_SEED = "error: none of that artist's tracks are tagged yet"


def _no_tag_matches(required: list[str], other_filters: list[str]) -> str:
    """Empty search_by_tags result that tells the LLM how to retry: only required
    categories and the non-tag filters can rule every track out."""
    musts = required + other_filters
    if not musts:
        return NO_TRACKS
    return (
        f"no tracks found; nothing matches everything that must match "
        f"({', '.join(musts)}). Try again with fewer categories in require, and "
        "leave out filters the user did not ask for."
    )


def _closest_note(required: list[str], other_filters: list[str]) -> str:
    """First line of a search_by_tags result where no track had the required tags
    within the other filters, so the tags only ranked (docs/knowledge-graph.md
    section 5.2)."""
    return (
        f"note: no track has the required tags ({', '.join(required)}) together "
        f"with {', '.join(other_filters)}; these are the closest, best match first, "
        "and may not have those tags\n"
    )


NO_TRACKS_MULTI = (
    "no tracks found; all filters must match together. Try again with only title "
    "or only artist."
)


# --------------------------------------------------------------------------- #
# Argument types (the string in Annotated is the description the LLM sees)
# --------------------------------------------------------------------------- #

Title = Annotated[str | None, "Part of the track title"]
TrackId = Annotated[str, Field(pattern=TRACK_ID_PATTERN)]
Artist = Annotated[
    str | None, "Part of an artist or band name (any credited artist, incl. features)"
]
Album = Annotated[str | None, "Part of the album name"]
ReleasedAfter = Annotated[int | None, "Earliest release year, inclusive"]
ReleasedBefore = Annotated[int | None, "Latest release year, inclusive"]
MinDuration = Annotated[int | None, "Minimum length in seconds"]
MaxDuration = Annotated[int | None, "Maximum length in seconds"]
AddedBy = Annotated[str | None, "Name of the uploader"]
Limit = Annotated[int | None, "Maximum number of results"]
InMyLibrary = Annotated[
    bool | None,
    "Only set this when the user asks about their own library ('my library', "
    "'my songs'). true = only tracks in my library, false = only tracks not in it",
]
SeedTitle = Annotated[str | None, "Title of the song to start from, e.g. Lately"]
SeedArtist = Annotated[
    str | None,
    "Artist of that song, if the user named one. Alone (no seed_title): find "
    "tracks that sound like this artist",
]
MAX_SEEDS = 5


# --------------------------------------------------------------------------- #
# Query helpers
# --------------------------------------------------------------------------- #


_like = contains


def _cap(limit: int | None, row_limit: int, default: int | None = None) -> int:
    if limit is None:
        limit = default if default is not None else row_limit
    return max(1, min(int(limit), row_limit))


_track_artist_matches = track_artist_matches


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


def _played(user_id: str, uri_col=MusiqlRepository.uri):
    """EXISTS: the user has played the track at `uri_col`. Any play counts, even
    a skip. The /history scope filter."""
    return (
        select(MusiqlHistory.id)
        .where(MusiqlHistory.user_id == user_id, MusiqlHistory.uri == uri_col)
        .exists()
    )


def _window(since: str | None, until: str | None):
    """(start, end) datetimes for a since/until pair, relative to now. A bare date
    as `until` includes that whole day."""
    start = parse_time(since) if since else None
    end = None
    if until:
        end = parse_time(until)
        if len(until.strip()) == 10:  # bare date: include that whole day
            end += timedelta(days=1)
    if start is not None and end is not None and end <= start:
        raise ValueError(
            "until must be later than since; leave until empty for up to now"
        )
    return start, end


def _plays(user_id: str, since: str | None = None, until: str | None = None):
    """Subquery (uri, plays, last_played) over the user's plays in a window."""
    start, end = _window(since, until)
    stmt = select(
        MusiqlHistory.uri.label("uri"),
        func.count(MusiqlHistory.id).label("plays"),
        func.max(MusiqlHistory.listened_at).label("last_played"),
    ).where(MusiqlHistory.user_id == user_id)
    if start is not None:
        stmt = stmt.where(MusiqlHistory.listened_at >= start)
    if end is not None:
        stmt = stmt.where(MusiqlHistory.listened_at < end)
    return stmt.group_by(MusiqlHistory.uri).subquery("plays")


def _album_played(user_id: str):
    """EXISTS: the user has played a track on the album in the enclosing query."""
    return (
        select(MusiqlHistory.id)
        .join(MusiqlRepository, MusiqlRepository.uri == MusiqlHistory.uri)
        .where(
            MusiqlHistory.user_id == user_id,
            MusiqlRepository.album_uri == Albums.uri,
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


def _tag_labels():
    """`tags -> 'labels'`, spelled with the operator so it matches the GIN index
    expression; `MusiqlRepository.tags["labels"]` renders as the PG14 subscript
    `tags['labels']`, which the planner does not treat as the same expression.
    The key is a literal, not a bind parameter, so generic plans match too."""
    return MusiqlRepository.tags.op("->", return_type=JSONB)(literal_column("'labels'"))


def _tag_conditions(filters: dict) -> list[ColumnElement]:
    """WHERE conditions for tag filters: tagged rows only, labels OR'd within a
    category and AND'd across categories. JSONB containment on `tags -> 'labels'`
    so the GIN index on that expression can serve it."""
    labels = _tag_labels()
    conditions = [MusiqlRepository.tags["status"].astext == "done"]
    for category in ALL_CATEGORIES:
        wanted = filters.get(category)
        if wanted:
            conditions.append(
                or_(*(labels.contains({category: [label]}) for label in wanted))
            )
    return conditions


def _expand_tags(filters: dict) -> dict:
    """`filters` with each tag category's labels replaced by the stored values they
    cover: broad labels ("hip hop", "rapping") become all of their sub-labels
    (docs/knowledge-graph.md section 5.1). Every tag helper below works on stored
    values, so call this first."""
    kg = load_kg()
    out = dict(filters)
    for category in ALL_CATEGORIES:
        if filters.get(category):
            out[category] = kg.expand(category, filters[category])
    return out


def _rank_filters(filters: dict) -> dict:
    """The tag filters _tag_rank may rank by: categories the model asked for with
    specific labels only. A category with a broad label like "hip hop" filters but
    doesn't rank: raw CLAP scores aren't comparable across labels, so ranking by the
    best of its sub-labels puts whichever one scores highest everywhere (lo-fi hip
    hop) first, and a specific label next to it (electronic + jazz) would push the
    broad label's tracks to the back."""
    kg = load_kg()
    out = {}
    for category in ALL_CATEGORIES:
        labels = filters.get(category) or []
        concepts = [kg.by_label(category, label) for label in labels]
        if labels and all(c is not None and c.scored for c in concepts):
            out[category] = [c.stored for c in concepts]
    return out


def _tag_display(category: str, stored: str) -> str:
    """The current label of a stored tag value, for showing to the LLM."""
    concept = load_kg().by_stored(category, stored)
    return concept.label if concept is not None else stored


TAG_RELATIONS = ("broader", "narrower", "related")
# What explore_tags looks up: sound categories except era. With era and the lyric
# categories on offer the 4B model filled them with era=2010s, themes=street life
# and lyric_style=storytelling on nearly every call and carried them into the
# search (docs/knowledge-graph.md section 5.5).
EXPLORE_CATEGORIES = [c for c in SOUND_CATEGORIES if c != "era"]
MAX_EXPLORE = 4

ExploreTags = Annotated[
    list[str],
    Field(
        min_length=1,
        max_length=MAX_EXPLORE,
        description="Tags as 'category: label', using the labels of search_by_tags, "
        "e.g. ['energy: high energy', 'style: hard rock']. Categories: "
        + ", ".join(EXPLORE_CATEGORIES),
    ),
]


def _resolve_explore(tags: list[str]) -> tuple[list, list[str]]:
    """The concepts named by explore_tags' 'category: label' strings, and a note
    for each one that was skipped. Labels match case-insensitively; a missing
    category searches every explorable one. A plain string, not an enum, keeps
    the schema about 1k tokens smaller than per-category enum arguments, which
    pushed jobs past the 8k context."""
    kg = load_kg()
    found, notes = [], []
    for raw in tags:
        category, sep, label = raw.partition(":")
        if not sep:
            category, label = "", raw
        category, label = category.strip().lower(), label.strip()
        if category and category not in EXPLORE_CATEGORIES:
            notes.append(
                f"skipped {raw!r}: explore_tags only takes "
                + ", ".join(EXPLORE_CATEGORIES)
            )
            continue
        cats = [category] if category else EXPLORE_CATEGORIES
        by_lower = {k.label.lower(): k for c in cats for k in kg.categories[c].concepts}
        concept = by_lower.get(label.lower())
        if concept is None:
            close = get_close_matches(label.lower(), by_lower, n=3, cutoff=0.5)
            hint = ", ".join(
                f"{by_lower[m].category}: {by_lower[m].label}" for m in close
            )
            notes.append(
                f"unknown tag {raw!r}" + (f"; closest: {hint}" if hint else "")
            )
            continue
        if concept not in found:
            found.append(concept)
    return found, notes


def _explore_neighbours(concept) -> dict[str, list]:
    """{relation: [Concept, ...]} of one concept's neighbours in the tag graph,
    `related` across every category."""
    kg = load_kg()
    return {
        "broader": [kg.concept(c) for c in concept.broader],
        "narrower": [kg.concept(c) for c in concept.narrower],
        "related": kg.related(concept),
    }


def _tag_has(concept) -> ColumnElement | None:
    """Condition for a track carrying `concept` or any tag under it; None when no
    tag under it is ever stored."""
    stored = load_kg().expand(concept.category, [concept.label])
    if not stored:
        return None
    labels = _tag_labels()
    return or_(*(labels.contains({concept.category: [v]}) for v in stored))


def _format_explored(concept, neighbours: dict[str, list], counts: dict) -> str:
    """One explore_tags block: the tag, its track count and definition, then its
    neighbours grouped by category in search_by_tags argument form."""
    head = f"{concept.category}: {concept.label} ({counts.get(concept.id, 0)} tracks)"
    if concept.definition:
        head += f": {concept.definition}"
    lines = [head]
    for relation in TAG_RELATIONS:
        by_cat: dict[str, list[str]] = {}
        for n in neighbours[relation]:
            by_cat.setdefault(n.category, []).append(
                f"{n.label} ({counts.get(n.id, 0)})"
            )
        if by_cat:
            groups = "; ".join(f"{c}=[{', '.join(v)}]" for c, v in by_cat.items())
            lines.append(f"  {relation}: {groups}")
    if len(lines) == 1:
        lines.append("  (no linked tags)")
    return "\n".join(lines)


def _tag_query(
    filters: dict, require: list[str] | None
) -> tuple[list[ColumnElement], ColumnElement | None]:
    """search_by_tags' filter and match count: categories in `require` must all
    match; the other requested categories are preferences. With no required
    category a track must match at least one preference; with some, preferences
    only rank. Labels within a category are alternatives.

    Returns (WHERE conditions, number of preferences matched or None).
    """
    labels = _tag_labels()

    def matches(category: str) -> ColumnElement:
        return or_(*(labels.contains({category: [l]}) for l in filters[category]))

    requested = [c for c in ALL_CATEGORIES if filters.get(c)]
    required = [c for c in requested if c in (require or [])]
    preferred = [c for c in requested if c not in required]
    conditions = [MusiqlRepository.tags["status"].astext == "done"]
    conditions += [matches(c) for c in required]
    if preferred and not required:
        conditions.append(or_(*(matches(c) for c in preferred)))
    count = None
    if preferred:
        hits = [case((matches(c), 1), else_=0) for c in preferred]
        count = sum(hits[1:], hits[0])
    return conditions, count


def _tag_rank(filters: dict):
    """Sum over requested sound categories of the best stored score among the
    requested labels; None when no sound category was requested."""
    terms = []
    for category in SOUND_CATEGORIES:
        for_cat = [
            cast(
                MusiqlRepository.tags[("sound", "scores", category, label)].astext,
                Float,
            )
            for label in filters.get(category) or []
        ]
        if for_cat:
            terms.append(func.coalesce(func.greatest(*for_cat), 0))
    return sum(terms[1:], terms[0]) if terms else None


def _library_condition(user_id: str, in_my_library: bool | None):
    if in_my_library is True:
        return _in_library(user_id)
    if in_my_library is False:
        return ~_in_library(user_id)
    return None


async def _matched_tags(session, uris: list[str], filters: dict) -> dict[str, str]:
    """Map uri -> 'mood: dark; energy: high energy' for the requested labels each
    track carries (tags is deferred, so the JSON path is selected explicitly).
    `filters` holds stored values (_expand_tags), so "hip hop" reports the specific
    sub-style each track has."""
    if not uris:
        return {}
    rows = (
        await session.execute(
            select(MusiqlRepository.uri, _tag_labels()).where(
                MusiqlRepository.uri.in_(uris)
            )
        )
    ).all()
    out = {}
    for uri, labels in rows:
        labels = labels or {}
        parts = []
        for category in ALL_CATEGORIES:
            wanted = filters.get(category)
            if not wanted:
                continue
            have = set(labels.get(category) or [])
            matched = [_tag_display(category, v) for v in wanted if v in have]
            if matched:
                parts.append(f"{category}: {', '.join(matched)}")
        out[uri] = "; ".join(parts)
    return out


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


def _uri(ctx: JobContext, ref: str | None) -> str | None:
    """The URI behind a short id from an earlier tool result (None stays None).

    Raises ValueError for an id this job never issued; the middleware returns
    that to the LLM as an error result.
    """
    if ref is None:
        return None
    uri = ctx.refs.resolve(ref)
    if uri is None:
        raise ValueError(f"unknown id {ref}. Use ids from earlier tool results.")
    return uri


async def _existing_tracks(session, uris: list[str]) -> set[str]:
    """The subset of `uris` that are tracks in the catalog."""
    if not uris:
        return set()
    rows = await session.execute(
        select(MusiqlRepository.uri).where(MusiqlRepository.uri.in_(uris))
    )
    return set(rows.scalars())


async def _resolve_seed(
    session, title: str, artist: str | None
) -> tuple[str | None, str]:
    """Find the track the user means by title (and artist).

    Returns (uri or None, note). Ranking is database.similarity.seed_candidates.
    The note names the chosen track and lists other candidates with their uris
    (shown to the LLM as ids).
    """
    uris = await seed_candidates(session, title, artist)
    if not uris:
        return None, ""
    tracks = await _hydrate(session, uris)

    def label(uri: str) -> str:
        t = tracks.get(uri, {})
        return f"'{t.get('title')}' by {', '.join(t.get('artists') or ['?'])} ({uri})"

    note = f"note: seed is {label(uris[0])}"
    if len(uris) > 1:
        note += "; other matches: " + "; ".join(label(u) for u in uris[1:])
    return uris[0], note + "\n"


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


# The 4B model sets these without being asked: in the logs, in_my_library 45 times
# for requests that never mention a library (4 times when asked), and release years
# 6 times, never when asked. They are dropped unless the request has one of these
# words. A false match only keeps the model's choice, so the lists err wide
# ("listen" covers "songs I don't normally listen to", which the model maps to a
# library filter).
_LIBRARY_WORDS = re.compile(
    r"\b(my|mine|library|collection|have|haven't|own|saved|added|listen\w*|heard)\b",
    re.IGNORECASE,
)
_YEAR_WORDS = re.compile(
    r"\d|\b(old|older|oldies|new|newer|newest|recent|recently|latest|classic|"
    r"throwback|old-school|modern|decade|era|year|years|century|fifties|sixties|"
    r"seventies|eighties|nineties)\b",
    re.IGNORECASE,
)
_UNASKED = (
    (("in_my_library",), _LIBRARY_WORDS),
    (("released_after", "released_before"), _YEAR_WORDS),
)


def _drop_unasked(args: dict, query: str) -> tuple[dict, dict]:
    """`args` without the library and release-year filters the request gives no
    reason for, and the dropped ones ({name: value})."""
    dropped = {}
    for names, words in _UNASKED:
        present = {n: args[n] for n in names if args.get(n) is not None}
        if present and not words.search(query):
            dropped |= present
    return {k: v for k, v in args.items() if k not in dropped}, dropped


def _repeat_error(name: str, step: int, earlier: str) -> str:
    """Result of a call identical to an earlier one in the job, which isn't run
    again: in the logs the model repeated a failing call up to 11 times."""
    return (
        f"you already called {name} with exactly these arguments (step {step}), "
        f"which returned: {earlier}. The same call returns the same result. Change "
        f"the arguments, use another tool, or call {FINAL_TOOL_NAME} now."
    )


def _summary(result: str) -> str:
    """One line describing a tool result, for _repeat_error."""
    rows = count_rows(result)
    if rows:
        return f"{rows} rows (shown above)"
    lines = result.strip().splitlines()
    return lines[0][:200] if lines else "nothing"


class ToolTraceMiddleware(AgentMiddleware):
    """Wraps every tool call: drops filters the request didn't ask for, answers
    exact repeats without running them, turns exceptions into error results for the
    LLM, replaces catalog URIs in the result with short ids, records a trace entry
    and emits `progress`."""

    def __init__(self, ctx: JobContext) -> None:
        super().__init__()
        self.ctx = ctx
        # (tool, canonical args) -> (step, result summary) of each distinct call.
        self.calls: dict[tuple[str, str], tuple[int, str]] = {}

    async def awrap_tool_call(self, request, handler):
        ctx = self.ctx
        call = request.tool_call
        name = call["name"]
        args = {k: v for k, v in (call.get("args") or {}).items() if v is not None}
        args, dropped = _drop_unasked(args, ctx.query)
        if dropped:
            call = {**call, "args": args}
            request = request.override(tool_call=call)
        key = (name, json.dumps(args, sort_keys=True, default=str))
        earlier = self.calls.get(key)
        ctx.step += 1
        step = ctx.step
        started = perf_counter()
        error = None
        crashed = False
        try:
            if earlier is not None:
                raise ValueError(_repeat_error(name, *earlier))
            msg = await handler(request)
        except ValueError as e:
            error = str(e)
            msg = _error_message(call, f"error: {e}")
        except Exception as e:  # noqa: BLE001 - errors go back to the LLM
            logger.exception(f"nl_search tool {name} failed", extra={"job": ctx.job_id})
            crashed = True  # may be transient (database), so a retry is allowed
            error = f"{type(e).__name__}: {e}"
            msg = _error_message(call, f"error: {name} failed ({type(e).__name__})")

        result = msg.content if isinstance(msg, ToolMessage) else ""
        if not isinstance(result, str):
            result = str(result)
        result = uris_to_ids(result, ctx.refs)
        if isinstance(msg, ToolMessage) and result != msg.content:
            msg = msg.model_copy(update={"content": result})
        if error is None and (
            getattr(msg, "status", None) == "error" or result.startswith("error:")
        ):
            # status="error" here means ToolNode rejected the arguments.
            error = result.removeprefix("error:").strip()
        if earlier is None and not crashed:
            self.calls[key] = (step, _summary(result))
        if dropped and isinstance(msg, ToolMessage):
            result = (
                f"note: ignored {', '.join(dropped)}: the request doesn't ask for "
                f"that\n{result}"
            )
            msg = msg.model_copy(update={"content": result})

        _record(
            ctx,
            {
                "step": step,
                "tool": name,
                "args": args,
                **({"dropped": dropped} if dropped else {}),
                "result_count": count_rows(result) if error is None else 0,
                "result_preview": result[:PREVIEW_CHARS],
                "truncated": is_truncated(result),
                "duration_ms": int((perf_counter() - started) * 1000),
                "error": error,
            },
        )
        return msg


def _error_message(call: dict, content: str) -> ToolMessage:
    return ToolMessage(
        content=content, name=call["name"], tool_call_id=call["id"], status="error"
    )


# --------------------------------------------------------------------------- #
# Tool factory
# --------------------------------------------------------------------------- #


# /history-only arguments of search_tracks and search_by_tags. Ordinary jobs never
# see them: SchemaMiddleware drops them from the schema the model gets.
PlayedSince = Annotated[
    str | None,
    "Only tracks I played since then, counted back from now: 7d, 24h, yesterday "
    "or an ISO date",
]
PlayedUntil = Annotated[
    str | None, "End of the played window; leave empty to mean up to now"
]
Sort = Annotated[
    Literal["most_played", "recently_played"] | None,
    "Order by my plays in the window instead of relevance",
]
HISTORY_ARGS = ("played_since", "played_until", "sort")


def build_tools(ctx: JobContext) -> list[BaseTool]:
    """The agent's tools for one job. With ctx.scope == "history" every
    track-returning tool only returns tracks the user has played, artists and
    albums are limited to ones with a played track, and the history tools are
    added. Without it the agent has no access to listening history.

    The two scopes get different tool lists, so switching between them costs one
    uncached prompt prefix in llama.cpp (docs/nl-search-latency.md)."""
    row_limit = get_settings().nl_search_tool_row_limit
    user_id = ctx.user_id
    history = ctx.scope == "history"

    def scoped(stmt: Select) -> Select:
        """Limit a track-URI query to played tracks in the history scope."""
        return stmt.where(_played(user_id)) if history else stmt

    def with_plays(stmt: Select, since, until, sort, order: list) -> Select:
        """History scope: join the plays in the window (limiting the query to
        tracks played in it), add the play count as a column and order by
        `sort`, then `order`. Otherwise just `order`."""
        if not history:
            return stmt.order_by(*order, MusiqlRepository.uri)
        plays = _plays(user_id, since, until)
        stmt = stmt.join(plays, plays.c.uri == MusiqlRepository.uri).add_columns(
            plays.c.plays
        )
        if sort == "most_played":
            order = [plays.c.plays.desc(), plays.c.last_played.desc(), *order]
        elif sort == "recently_played":
            order = [plays.c.last_played.desc(), *order]
        return stmt.order_by(*order, MusiqlRepository.uri)

    def play_columns(rows) -> dict:
        """format_tracks kwargs adding a plays column in the history scope."""
        if not history:
            return {}
        return {"extra_columns": ["plays"], "extras": [[r.plays] for r in rows]}

    @tool
    async def search_tracks(
        title: Title = None,
        artist: Artist = None,
        album: Album = None,
        released_after: ReleasedAfter = None,
        released_before: ReleasedBefore = None,
        min_duration_s: MinDuration = None,
        max_duration_s: MaxDuration = None,
        added_by: AddedBy = None,
        in_my_library: InMyLibrary = None,
        played_since: PlayedSince = None,
        played_until: PlayedUntil = None,
        sort: Sort = None,
        limit: Limit = None,
    ) -> str:
        """Search all tracks by title, artist, album, release year, length or
        uploader. With no filters it returns the newest tracks."""
        filters = locals()
        stmt = _apply_track_filters(_track_uri_stmt(), filters)
        library = _library_condition(user_id, in_my_library)
        if library is not None:
            stmt = stmt.where(library)
        stmt = with_plays(
            stmt, played_since, played_until, sort, [MusiqlRepository.created.desc()]
        )
        async with ctx.session_maker() as session:
            rows, more = await _fetch_limited(session, stmt, _cap(limit, row_limit))
            hydrated = await _hydrate(session, [r[0] for r in rows])
        rows = [r for r in rows if r[0] in hydrated]
        result = (
            format_tracks(
                [hydrated[r[0]] for r in rows], more=more, **play_columns(rows)
            )
            if rows
            else NO_TRACKS
        )
        text_filters = [title, artist, album, added_by]
        if result == NO_TRACKS and sum(1 for f in text_filters if f) > 1:
            return NO_TRACKS_MULTI
        return result

    @tool
    async def search_by_tags(
        # First on purpose: llama.cpp's grammar emits arguments in schema order, so
        # a `require` listed last left no way to add labels once the model wrote it.
        require: Require = None,
        style: Style = None,
        era: Era = None,
        vocals: Vocals = None,
        mood: Mood = None,
        energy: Energy = None,
        instruments: Instruments = None,
        drums: Drums = None,
        production: Production = None,
        themes: Themes = None,
        sentiment: Sentiment = None,
        lyric_style: LyricStyle = None,
        artist: Artist = None,
        released_after: ReleasedAfter = None,
        released_before: ReleasedBefore = None,
        in_my_library: InMyLibrary = None,
        played_since: PlayedSince = None,
        played_until: PlayedUntil = None,
        sort: Sort = None,
        limit: Limit = None,
    ) -> str:
        """Find tracks by how they sound (style, mood, energy, instruments, …) or
        what their lyrics are about (themes, sentiment, lyric_style). Give only the
        categories the user's words imply, usually 1 to 3; leave the rest out.
        Labels in one category are alternatives. Put the categories the request
        cannot do without in require; the others rank the results (best matches
        first). Can be narrowed by artist, release year or my library."""
        filters = locals()
        if not any(filters.get(c) for c in ALL_CATEGORIES):
            if require:
                # Seen in practice: require=[style] with no style labels.
                cat = require[0]
                examples = ", ".join(
                    repr(x) for x in {**SOUND_CATEGORIES, **LYRIC_CATEGORIES}[cat][:3]
                )
                raise ValueError(
                    f"require only says which categories must match; also give "
                    f"their labels, e.g. {cat}=[{examples}] together with "
                    f"require=[{cat!r}]"
                )
            raise ValueError(
                "give at least one tag; use search_tracks for other filters"
            )
        rank_filters = _rank_filters(filters)
        rank = _tag_rank(rank_filters)
        # How close a track is to the required tags; orders the rank_only fallback.
        must_rank = _tag_rank(
            {c: v for c, v in rank_filters.items() if c in (require or [])}
        )
        filters = _expand_tags(filters)
        library = _library_condition(user_id, in_my_library)

        def build(rank_only: bool = False) -> Select:
            """The search. rank_only: the tags don't filter, they only order the
            results: closest to the required tags first, then by how many requested
            categories match, then by score."""
            conditions, match_count = _tag_query(
                filters, None if rank_only else require
            )
            if rank_only:
                conditions = []
            stmt = _apply_track_filters(_track_uri_stmt(), filters).where(*conditions)
            if library is not None:
                stmt = stmt.where(library)
            order = [must_rank.desc()] if rank_only and must_rank is not None else []
            order += [match_count.desc()] if match_count is not None else []
            order += (
                [rank.desc()] if rank is not None else [MusiqlRepository.created.desc()]
            )
            return with_plays(stmt, played_since, played_until, sort, order)

        required = [
            c for c in ALL_CATEGORIES if filters.get(c) and c in (require or [])
        ]
        other_filters = [
            name
            for name in (
                "artist",
                "released_after",
                "released_before",
                "in_my_library",
                "played_since",
                "played_until",
            )
            if filters.get(name) is not None
        ]
        note = ""
        cap = _cap(limit, row_limit)
        async with ctx.session_maker() as session:
            rows, more = await _fetch_limited(session, build(), cap)
            if not rows and required and (other_filters or history):
                # Seen in practice: "upbeat tony bennett" -> artist plus required
                # energy=[high energy], but he has no high-energy tracks. The useful
                # answer is his tracks, most upbeat first (docs/knowledge-graph.md
                # section 5.2).
                rows, more = await _fetch_limited(session, build(rank_only=True), cap)
                if rows:
                    note = _closest_note(
                        required, other_filters or ["your listening history"]
                    )
            if not rows:
                return _no_tag_matches(required, other_filters)
            uris = [r[0] for r in rows]
            hydrated = await _hydrate(session, uris)
            matched = await _matched_tags(session, uris, filters)
        rows = [r for r in rows if r[0] in hydrated]
        extra_columns, extras = ["tags"], [[matched.get(r[0], "")] for r in rows]
        if history:
            extra_columns.append("plays")
            extras = [[*e, r.plays] for e, r in zip(extras, rows, strict=True)]
        return note + format_tracks(
            [hydrated[r[0]] for r in rows],
            extra_columns=extra_columns,
            extras=extras,
            more=more,
        )

    @tool
    async def explore_tags(tags: ExploreTags) -> str:
        """Look tags up in the tag graph: what each means, how many tracks have
        it, and which tags in any category are linked to it (broader, narrower,
        related), with their track counts. Returns tags, not tracks. Use it when
        the request describes an activity or situation rather than a sound
        (working out, studying, a rainy night): explore the closest tags, then
        call search_by_tags with the linked tags that fit."""
        explored, notes = _resolve_explore(tags)
        if not explored:
            raise ValueError("; ".join(notes) or "give at least one tag to explore")
        neighbours = {k.id: _explore_neighbours(k) for k in explored}
        to_count = {k.id: k for k in explored}
        for rels in neighbours.values():
            for concepts in rels.values():
                to_count.update((n.id, n) for n in concepts)
        conditions = {cid: _tag_has(k) for cid, k in to_count.items()}
        counted = [cid for cid, cond in conditions.items() if cond is not None]
        counts: dict[str, int] = {}
        if counted:
            stmt = scoped(
                select(
                    *(func.count().filter(conditions[cid]) for cid in counted)
                ).where(MusiqlRepository.tags["status"].astext == "done")
            )
            async with ctx.session_maker() as session:
                row = (await session.execute(stmt)).one()
            counts = dict(zip(counted, row, strict=True))
        return "\n".join(
            [f"note: {n}" for n in notes]
            + [_format_explored(k, neighbours[k.id], counts) for k in explored]
        )

    @tool
    async def search_similar(
        seed_title: SeedTitle = None,
        seed_artist: SeedArtist = None,
        seed_ids: Annotated[
            list[TrackId] | None,
            Field(
                description="Instead of seed_title: 1 to 5 track ids (t1, t2, …) from "
                "earlier results"
            ),
        ] = None,
        seed_artist_id: Annotated[
            str | None,
            Field(
                description="Instead of seed_title: an artist id (ar1, …), to find "
                "tracks that sound like that artist",
                pattern=ARTIST_ID_PATTERN,
            ),
        ] = None,
        style: Style = None,
        era: Era = None,
        vocals: Vocals = None,
        mood: Mood = None,
        energy: Energy = None,
        released_after: ReleasedAfter = None,
        released_before: ReleasedBefore = None,
        in_my_library: InMyLibrary = None,
        limit: Limit = None,
    ) -> str:
        """Find tracks that SOUND like a song or an artist, by audio similarity.
        Use for "sounds like X" / "similar to X": for a song pass X as seed_title
        (and seed_artist); for an artist pass seed_artist_id, or seed_artist
        alone. Only add the tag, year or library filters when the user asks for
        them, e.g. "like X but more energetic"."""
        filters = _expand_tags(locals())
        seeds = list(dict.fromkeys(_uri(ctx, r) for r in seed_ids or []))
        artist_uri = _uri(ctx, seed_artist_id)
        if not seeds and not seed_title and not seed_artist and not artist_uri:
            raise ValueError("give seed_title, seed_artist_id or seed_ids")
        if len(seeds) > MAX_SEEDS:
            raise ValueError(f"give at most {MAX_SEEDS} seed_ids")
        where = []
        if any(filters.get(c) for c in ALL_CATEGORIES):
            where += _tag_conditions(filters)
        if released_after is not None:
            where.append(extract("year", Albums.release_date) >= released_after)
        if released_before is not None:
            where.append(extract("year", Albums.release_date) <= released_before)
        library = _library_condition(user_id, in_my_library)
        if library is not None:
            where.append(library)
        # Never dropped (below): the /history filter, and for an artist seed,
        # leaving out that artist's own tracks. The other filters may be.
        scope_where = [_played(user_id)] if history else []
        async with ctx.session_maker() as session:
            seed_note = ""
            if not seeds and artist_uri is None and seed_title:
                uri, seed_note = await _resolve_seed(session, seed_title, seed_artist)
                if uri is not None:
                    seeds = [uri]
            if not seeds and artist_uri is None:
                # An artist rather than a song: seed_artist alone, or a
                # seed_title that is no track's title but is an artist's name
                # ("similar to 2hollis").
                artist = await find_artist(session, seed_artist or seed_title or "")
                if artist is None and seed_title and seed_artist:
                    artist = await find_artist(session, seed_title)
                if artist is None:
                    return NO_SEED_MATCH
                artist_uri = artist[0]
            if not seeds:
                seeds = await artist_seed_uris(session, artist_uri)
                if not seeds:
                    return NO_ARTIST_SEED
                name = (
                    await session.execute(
                        select(Artists.artist_name).where(Artists.uri == artist_uri)
                    )
                ).scalar_one_or_none()
                seed_note = (
                    f"note: seeded from {len(seeds)} tracks by {name}; "
                    f"their own tracks are left out\n"
                )
                # "Sounds like X" means other artists.
                scope_where.append(not_by_artist(artist_uri))
            known = await _existing_tracks(session, seeds)
            if not known:
                return UNKNOWN_SEED
            embedded = await embedded_uris(session, list(known))
            if not embedded:
                return "error: seed track is not tagged yet"
            found = [u for u in seeds if u in embedded]
            notes = []
            if len(known) < len(seeds):
                notes.append(f"{len(seeds) - len(known)} seed(s) unknown")
            if len(embedded) < len(known):
                notes.append(f"{len(known) - len(embedded)} seed(s) not tagged yet")
            note = f"note: {', '.join(notes)}, ignored\n" if notes else ""
            note = seed_note + note
            cap = _cap(limit, row_limit)
            # Oversample: copies of the seed song and repeated copies of one song
            # (same recording under another uri) are dropped below.
            rows = await similar_tracks(
                session, found, limit=cap + 10, where=[*where, *scope_where]
            )
            if not rows and where:
                # The 4B model sometimes fills in tag, year and library filters
                # nobody asked for; nothing matches and it wanders off to
                # search_by_tags. Fall back to the seed alone and say so.
                rows = await similar_tracks(
                    session, found, limit=cap + 10, where=scope_where
                )
                if rows:
                    note += (
                        "note: nothing matched those filters, so these ignore them\n"
                    )
            if not rows:
                return note + NO_TRACKS
            hydrated = await _hydrate(session, [u for u, _ in rows] + found)
        taken = {
            song_key(hydrated[u]["title"], hydrated[u]["artists"])
            for u in found
            if u in hydrated
        }
        unique = []
        for u, d in rows:
            if u not in hydrated:
                continue
            key = song_key(hydrated[u]["title"], hydrated[u]["artists"])
            if key not in taken:
                taken.add(key)
                unique.append((u, d))
        rows = unique[:cap]
        if not rows:
            return note + NO_TRACKS
        return note + format_tracks(
            [hydrated[u] for u, _ in rows],
            extra_columns=["distance"],
            extras=[[f"{d:.3f}"] for _, d in rows],
        )

    @tool
    async def search_artists(name: Annotated[str, "Part of the artist name"]) -> str:
        """Find artists by name and get their id and number of tracks."""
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
        if history:
            # Only artists with a played track; track_count counts those.
            stmt = stmt.where(_played(user_id, RecordArtistAssociation.record_uri))
        async with ctx.session_maker() as session:
            rows, more = await _fetch_limited(session, stmt, row_limit)
        return format_rows(
            ["id", "name", "track_count"],
            [list(r) for r in rows],
            more=more,
            empty="no artists found",
        )

    @tool
    async def search_albums(
        name: Annotated[str | None, "Part of the album name"] = None,
        artist: Annotated[str | None, "Part of an album artist name"] = None,
        released_after: ReleasedAfter = None,
        released_before: ReleasedBefore = None,
    ) -> str:
        """Find albums by name, artist or release year and get their id."""
        stmt = select(
            Albums.uri, Albums.album_name, Albums.release_date, Albums.total_tracks
        )
        if name:
            stmt = stmt.where(_like(Albums.album_name, name))
        if artist:
            stmt = stmt.where(_album_artist_matches(artist))
        stmt = _year_filters(stmt, released_after, released_before)
        if history:
            stmt = stmt.where(_album_played(user_id))
        stmt = stmt.order_by(Albums.release_date.desc(), Albums.uri)
        async with ctx.session_maker() as session:
            rows, more = await _fetch_limited(session, stmt, row_limit)
            artists = await _album_artists(session, [r.uri for r in rows])
        return format_rows(
            ["id", "name", "artists", "year", "total_tracks"],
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

    @tool
    async def get_album_tracks(
        album_id: Annotated[
            str | None,
            Field(
                description="Album id (al1, …) from search_albums",
                pattern=ALBUM_ID_PATTERN,
            ),
        ] = None,
        after_track_id: Annotated[
            str | None,
            Field(
                description="A track id (t1, …): use its album and list only the "
                "tracks after it",
                pattern=TRACK_ID_PATTERN,
            ),
        ] = None,
    ) -> str:
        """List the tracks on one album, in album order. Pass after_track_id to
        get the rest of the album after that track."""
        if not album_id and not after_track_id:
            raise ValueError("give album_id or after_track_id")
        album_uri = _uri(ctx, album_id)
        after_track_uri = _uri(ctx, after_track_id)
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
                return "error: album not found"
            artists = await _album_artists(session, [album_uri])
            head = format_rows(
                ["album_id", "name", "artists", "year", "total_tracks"],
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
                scoped(_track_uri_stmt())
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

    @tool
    async def get_artist_tracks(
        artist_id: Annotated[
            str,
            Field(
                description="Artist id (ar1, …) from search_artists",
                pattern=ARTIST_ID_PATTERN,
            ),
        ],
    ) -> str:
        """List the tracks by one artist."""
        artist_uri = _uri(ctx, artist_id)
        async with ctx.session_maker() as session:
            artist = (
                await session.execute(select(Artists).where(Artists.uri == artist_uri))
            ).scalar_one_or_none()
            if artist is None:
                return "error: artist not found"
            head = format_rows(
                ["artist_id", "name"], [[artist.uri, artist.artist_name]]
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
                scoped(_track_uri_stmt())
                .where(credited)
                .order_by(
                    Albums.release_date.desc(),
                    MusiqlRepository.created.asc(),
                    MusiqlRepository.uri,
                )
            )
            body = await _track_list(session, stmt, row_limit)
        return f"{head}\n\n{body}"

    @tool
    async def get_recently_added(
        days: Annotated[int | None, "Look back this many days"] = 30,
    ) -> str:
        """List tracks added to the catalog in the last few days, newest first."""
        days = 30 if days is None else max(1, int(days))
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        stmt = (
            scoped(_track_uri_stmt())
            .where(MusiqlRepository.created >= cutoff)
            .order_by(MusiqlRepository.created.desc(), MusiqlRepository.uri)
        )
        async with ctx.session_maker() as session:
            return await _track_list(session, stmt, row_limit)

    @tool
    async def get_my_library(
        title: Title = None,
        artist: Artist = None,
        album: Album = None,
        released_after: ReleasedAfter = None,
        released_before: ReleasedBefore = None,
        min_duration_s: MinDuration = None,
        max_duration_s: MaxDuration = None,
        added_by: AddedBy = None,
        limit: Limit = None,
    ) -> str:
        """Search the tracks in my library by title, artist, album, release year,
        length or uploader."""
        filters = locals()
        stmt = (
            scoped(_apply_track_filters(_track_uri_stmt(), filters))
            .join(UserLirbary, UserLirbary.record_id == MusiqlRepository.uri)
            .where(UserLirbary.user_id == user_id)
            .order_by(MusiqlRepository.created.desc(), MusiqlRepository.uri)
        )
        async with ctx.session_maker() as session:
            return await _track_list(session, stmt, _cap(limit, row_limit))

    @tool
    async def get_my_history(
        since: Annotated[
            str | None, "Start of the window, e.g. 7d for the last week"
        ] = None,
        until: Annotated[
            str | None,
            "Optional end of the window. Leave empty to mean up to now",
        ] = None,
        min_plays: Annotated[int | None, "Minimum plays in the window"] = None,
        skipped: Annotated[
            bool | None, "true = only plays I skipped, false = only plays I let run"
        ] = None,
        skip_threshold: Annotated[
            float | None, "Fraction of the track below which a play counts as skipped"
        ] = 0.5,
        order_by: Annotated[
            Literal["plays", "recent"] | None,
            "plays = most played first, recent = latest first",
        ] = "plays",
    ) -> str:
        """My play counts and skips in a time window, across every genre. To
        narrow by genre, mood or artist, use search_by_tags or search_tracks
        with played_since and sort instead."""
        threshold = 0.5 if skip_threshold is None else float(skip_threshold)
        plays = func.count(MusiqlHistory.id).label("plays")
        avg_fraction = func.avg(MusiqlHistory.duration_played).label("avg_fraction")
        last_played = func.max(MusiqlHistory.listened_at).label("last_played")
        stmt = (
            select(MusiqlHistory.uri, plays, avg_fraction, last_played)
            .where(MusiqlHistory.user_id == user_id)
            .group_by(MusiqlHistory.uri)
        )
        start, end = _window(since, until)
        if start is not None:
            stmt = stmt.where(MusiqlHistory.listened_at >= start)
        if end is not None:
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

    @tool
    async def get_last_played(
        n: Annotated[int | None, "How many recent plays"] = 5,
    ) -> str:
        """List the tracks I played most recently, newest first."""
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

    @tool
    async def get_my_past_searches(
        since: Annotated[
            str | None, "ISO date or relative like 7d; default 30d"
        ] = "30d",
        contains: Annotated[str | None, "Part of the past search text"] = None,
        limit: Annotated[int | None, "How many past searches"] = 5,
    ) -> str:
        """List my earlier searches and the tracks they returned."""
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

    common = [
        search_tracks,
        search_by_tags,
        explore_tags,
        search_similar,
        search_artists,
        search_albums,
        get_album_tracks,
        get_artist_tracks,
        get_recently_added,
        get_my_library,
    ]
    if history:
        # Past searches are left out: their tracks aren't limited to history.
        return [*common, get_my_history, get_last_played]
    return [*common, get_my_past_searches]

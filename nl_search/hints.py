"""Catalog hints: artists and songs the query names, found by the server.

The 4B model misses entities that are plainly in the request: it dropped the
artist filter on "my most played mac miller songs" and sent "something like
blinding lights but slower" to search_by_tags instead of search_similar. So
before the agent runs, the query is matched against the catalog and the matches
go into the user message with short ids (``build_user_message(hints=...)``):

- Artists: whole-phrase, case-insensitive matches against every artist name,
  loose about spacing ("2 hollis" finds 2hollis).
  Names under MIN_ARTIST_CHARS are skipped, and a name inside a longer matched
  name is dropped ("Future" inside "Metro Boomin & Future").
- Songs: only the phrase after "like", "similar to" or "sounds like", up to a
  word like "but" or punctuation, and only if a track has exactly that title
  (``seed_candidates``, the ranking search_similar and /like use), ignoring
  suffixes like " - Single Version" and "(feat. X)".

Hints are suggestions; a false match costs a few tokens. The ids are issued in
the job's RefTable, so the model can pass them to tools (seed_ids, artist_id).
"""

import re
import time

from sqlalchemy.future import select

from database.models import Artists, MusiqlRepository, RecordArtistAssociation
from database.similarity import seed_candidates
from nl_search.context import JobContext

MIN_ARTIST_CHARS = 4
MAX_ARTISTS = 3
ARTIST_CACHE_S = 300

# "like X", "similar to X", "sounds like X": everything up to punctuation. The
# title is the longest cut of it, ending before a joining word, that is a real
# title: "like rock with you but slower" tries "rock with you but slower",
# "rock with you", "rock".
_LIKE_RE = re.compile(
    r"\b(?:sounds?\s+like|similar\s+to|like)\s+(.+?)(?=[,.;!?]|$)", re.IGNORECASE
)
_JOIN_RE = re.compile(
    r"\s+(?:but|with|and|except|only|that|from|for|in)\b", re.IGNORECASE
)
MAX_TITLE_TRIES = 4
# Catalog titles carry suffixes: "Rock with You - Single Version", "X (feat. Y)".
_TITLE_EXTRA_RE = re.compile(r"\s*[(\[].*?[)\]]|\s+-\s+.*$")


def base_title(title: str) -> str:
    """A title without version suffixes and bracketed parts, lower-cased."""
    return " ".join(_TITLE_EXTRA_RE.sub("", title).lower().split())


_artists: tuple[float, list[tuple[str, str, re.Pattern]]] | None = None


def _name_pattern(name: str) -> str:
    """Whole-phrase regex for an artist name that ignores spacing: "2hollis"
    also matches "2 hollis", and "21 Savage" also matches "21savage". A space
    may be added or dropped where letters meet digits, and any space in the
    name is optional."""
    parts = []
    for i, ch in enumerate(name.strip()):
        if ch.isspace():
            if parts and parts[-1] != r"\s*":
                parts.append(r"\s*")
            continue
        prev = name.strip()[i - 1] if i else ""
        if prev.isalnum() and ch.isalnum() and prev.isdigit() != ch.isdigit():
            parts.append(r"\s?")
        parts.append(re.escape(ch))
    return rf"(?<!\w){''.join(parts)}(?!\w)"


async def _artist_patterns(session) -> list[tuple[str, str, re.Pattern]]:
    """(uri, name, whole-phrase pattern) for every artist; cached for a few minutes."""
    global _artists
    if _artists is not None and time.monotonic() - _artists[0] < ARTIST_CACHE_S:
        return _artists[1]
    rows = (await session.execute(select(Artists.uri, Artists.artist_name))).all()
    patterns = [
        (uri, name, re.compile(_name_pattern(name), re.IGNORECASE))
        for uri, name in rows
        if name and len(name.strip()) >= MIN_ARTIST_CHARS
    ]
    _artists = (time.monotonic(), patterns)
    return patterns


async def _artist_hints(session, query: str) -> list[tuple[str, str]]:
    found = [
        (uri, name)
        for uri, name, pat in await _artist_patterns(session)
        if pat.search(query)
    ]
    found.sort(key=lambda m: -len(m[1]))
    kept: list[tuple[str, str]] = []
    for uri, name in found:
        if not any(name.lower() in longer.lower() for _, longer in kept):
            kept.append((uri, name))
    return kept[:MAX_ARTISTS]


async def _song_hint(session, query: str) -> tuple[str, str, list[str]] | None:
    """(uri, title, artists) of the track named after "like", if a track has
    exactly that title."""
    match = _LIKE_RE.search(query)
    if not match:
        return None
    rest = match.group(1).strip()
    cuts = [rest] + [rest[: m.start()] for m in reversed(list(_JOIN_RE.finditer(rest)))]
    track = None
    for phrase in cuts[:MAX_TITLE_TRIES]:
        phrase = phrase.strip().strip("\"'")
        if not phrase:
            continue
        uris = await seed_candidates(session, phrase)
        if not uris:
            continue
        # seed_candidates splits "X by Y"; compare against the title part.
        title = re.split(r"\s+by\s+", phrase, maxsplit=1, flags=re.IGNORECASE)[0]
        row = (
            await session.execute(
                select(MusiqlRepository.uri, MusiqlRepository.title).where(
                    MusiqlRepository.uri == uris[0]
                )
            )
        ).first()
        if row is not None and base_title(row.title) == base_title(title):
            track = row
            break
    if track is None:
        return None
    names = (
        await session.execute(
            select(Artists.artist_name)
            .join(
                RecordArtistAssociation,
                RecordArtistAssociation.artist_uri == Artists.uri,
            )
            .where(RecordArtistAssociation.record_uri == track.uri)
            .order_by(Artists.artist_name)
        )
    ).scalars()
    return track.uri, track.title, list(names)


async def catalog_hints(ctx: JobContext) -> str:
    """One line naming the catalog artists and song the query mentions, with
    short ids, or "" if there are none. Records a trace entry."""
    query = ctx.query
    async with ctx.session_maker() as session:
        artists = await _artist_hints(session, query)
        song = await _song_hint(session, query)
    parts = [f"artist {name} ({ctx.refs.ref(uri)})" for uri, name in artists]
    if song is not None:
        uri, title, names = song
        by = f" by {', '.join(names)}" if names else ""
        parts.append(f"song {title}{by} ({ctx.refs.ref(uri)})")
    if parts:
        ctx.trace.append({"step": "hints", "hints": parts})
    return "; ".join(parts)

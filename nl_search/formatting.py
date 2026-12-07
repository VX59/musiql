"""Pure helpers for NL search tools: pipe-line formatting, URI extraction, time parsing."""

import re
from datetime import datetime, timedelta, timezone

# Catalog URIs are "<kind>:" + utility.make_uri() (urlsafe base64 of 16 bytes,
# padding stripped), e.g. record:V5DSB6DmY61iANlkitsE6Q.
_ID = r"[A-Za-z0-9_-]{22}"
URI_RE = re.compile(rf"^(?:record|album|artist):{_ID}$")
TRACK_URI_RE = re.compile(rf"^record:{_ID}$")
_BARE_ID_RE = re.compile(rf"^{_ID}$")

# JSON-schema patterns for URI tool arguments. llama.cpp compiles them into the
# tool-call grammar, so the model can only write well-formed URIs of the right kind
# (no "spotify:track:…" inventions, no runaway strings).
TRACK_URI_PATTERN = rf"^record:{_ID}$"
ALBUM_URI_PATTERN = rf"^album:{_ID}$"
ARTIST_URI_PATTERN = rf"^artist:{_ID}$"


def with_kind(uri, kind: str):
    """Restore a dropped "<kind>:" prefix (small models often strip it)."""
    if isinstance(uri, str):
        uri = uri.strip()
        if _BARE_ID_RE.fullmatch(uri):
            return f"{kind}:{uri}"
    return uri


TRACK_HEADER = ["uri", "title", "artists", "album", "year", "duration_s"]

_RELATIVE_RE = re.compile(r"^\s*(\d+)\s*([mhdw])\s*$", re.IGNORECASE)
_RELATIVE_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def clean(value) -> str:
    """Render one cell: None -> '', pipes -> '/', newlines -> spaces."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        value = format_dt(value)
    elif isinstance(value, float):
        value = f"{value:.2f}"
    text = str(value)
    return text.replace("|", "/").replace("\r", " ").replace("\n", " ").strip()


def line(values) -> str:
    return "|".join(clean(v) for v in values)


def format_dt(value: datetime) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%d %H:%M")


def more_line(extra: int | None) -> str:
    """Trailer appended when a tool hit its row limit."""
    if extra is None or extra <= 0:
        return "(+more)"
    return f"(+{extra} more)"


def track_cells(track: dict) -> list:
    """Cells for one track dict (see tools._hydrate) in TRACK_HEADER order."""
    duration_ms = track.get("duration_ms")
    release_date = track.get("release_date")
    return [
        track["uri"],
        track.get("title"),
        ", ".join(track.get("artists") or []),
        track.get("album"),
        release_date.year if release_date is not None else None,
        duration_ms // 1000 if duration_ms is not None else None,
    ]


def format_tracks(
    tracks: list[dict],
    extra_columns: list[str] | None = None,
    extras: list[list] | None = None,
    more: int | None = 0,
) -> str:
    """Format tracks as a header line plus one pipe-separated row per track.

    `extras[i]` holds the values for `extra_columns` on track i. `more` is the
    number of rows that were cut off (0 = none, None = unknown but some).
    """
    extra_columns = extra_columns or []
    lines = [line(TRACK_HEADER + extra_columns)]
    for i, track in enumerate(tracks):
        cells = track_cells(track)
        if extra_columns:
            cells += list(extras[i])
        lines.append(line(cells))
    if more is None or more > 0:
        lines.append(more_line(more))
    return "\n".join(lines)


def format_rows(
    header: list[str], rows: list[list], more: int | None = 0, empty: str = ""
) -> str:
    if not rows and empty:
        return empty
    lines = [line(header)] + [line(r) for r in rows]
    if more is None or more > 0:
        lines.append(more_line(more))
    return "\n".join(lines)


def extract_uris(text: str) -> set[str]:
    """URIs in the first column of every line of a tool result."""
    found = set()
    for raw in text.splitlines():
        first = raw.split("|", 1)[0].strip()
        if URI_RE.match(first):
            found.add(first)
    return found


def count_rows(text: str) -> int:
    """Number of data rows (lines whose first column is a URI)."""
    return sum(
        1 for raw in text.splitlines() if URI_RE.match(raw.split("|", 1)[0].strip())
    )


def is_truncated(text: str) -> bool:
    return any(raw.startswith("(+") for raw in text.splitlines())


def parse_time(value: str, now: datetime | None = None) -> datetime:
    """Parse an ISO date/datetime or a relative offset like '7d', '24h', '2w', '30m'.

    Relative values mean "that long before now". Also accepts 'now', 'today',
    'yesterday'. Always returns an aware UTC datetime. Raises ValueError.
    """
    now = now or datetime.now(timezone.utc)
    text = (value or "").strip()
    if not text:
        raise ValueError("empty time value")

    lowered = text.lower()
    if lowered == "now":
        return now
    today = now.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    if lowered == "today":
        return today
    if lowered == "yesterday":
        return today - timedelta(days=1)

    match = _RELATIVE_RE.match(text)
    if match:
        amount, unit = int(match.group(1)), match.group(2).lower()
        return now - timedelta(**{_RELATIVE_UNITS[unit]: amount})

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"bad time value {text!r}: use an ISO date like 2026-01-31 "
            "or a relative value like 7d or 24h"
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

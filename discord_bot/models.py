from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True)
class Track:
    """A musiql track, as /search/advanced, /search/nl and /sample return it."""

    uri: str
    title: str
    artists: tuple[str, ...] = ()
    album: str | None = None
    duration_ms: int | None = None
    thumbnail_url: str | None = None
    in_library: bool | None = None

    @classmethod
    def from_api(cls, d: dict) -> "Track":
        artists = tuple(
            a["name"] if isinstance(a, dict) else str(a)
            for a in (d.get("artists") or [])
        )
        return cls(
            uri=d["uri"],
            title=d.get("title") or "Unknown title",
            artists=artists,
            album=d.get("album"),
            duration_ms=d.get("duration_ms"),
            thumbnail_url=d.get("thumbnail_url") or d.get("preview_url"),
            in_library=d.get("in_library"),
        )

    @property
    def artist_text(self) -> str:
        return ", ".join(self.artists) or "Unknown artist"

    @property
    def display(self) -> str:
        """`Title — Artist, Artist` for embeds and messages."""
        return f"{self.title} — {self.artist_text}"

    @property
    def duration_text(self) -> str:
        if not self.duration_ms:
            return "?:??"
        s = self.duration_ms // 1000
        return f"{s // 60}:{s % 60:02d}"


@dataclass
class SearchOutcome:
    """Result of one search, exact or natural-language."""

    tracks: list[Track] = field(default_factory=list)
    # "exact": /search/advanced answered; "nl": it handed off to /search/nl.
    source: Literal["exact", "nl"] = "exact"
    # /play or /queue prefix the server parsed ("play" | "queue"), else None.
    action: str | None = None
    # The NL agent's explanation of its picks, when source == "nl".
    reason: str | None = None
    # Matches across all pages for exact searches, when the server reports it.
    total: int | None = None

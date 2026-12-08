"""Async client for the musiql HTTP API, acting as one musiql user."""

from collections.abc import Awaitable, Callable
from typing import Literal

import aiohttp

from discord_bot.models import SearchOutcome, Track

ProgressCallback = Callable[[str], Awaitable[None]]


class MusiqlAPIError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"musiql API {status}: {detail}")
        self.status = status
        self.detail = detail


class MusiqlClient:
    """Wraps the musiql API. Logs in with username/password on first use and
    again whenever the JWT (4-hour expiry) is rejected or about to expire."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        nl_timeout_s: float = 120.0,
        session: aiohttp.ClientSession | None = None,
    ):
        raise NotImplementedError

    async def start(self) -> None:
        """Open the HTTP session (if not injected) and log in."""
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    async def search(
        self, query: str, *, on_progress: ProgressCallback | None = None
    ) -> SearchOutcome:
        """POST /search/advanced with `query` as the search term. The server's
        grammar applies: "/play x", "/queue x", "/library x", "/like x", ...
        If the response says nl_fallback, run nl_search(nl_query, nl_reason,
        nl_scope) and return that, keeping the response's `action`."""
        raise NotImplementedError

    async def nl_search(
        self,
        query: str,
        *,
        trigger: str = "ask_instead",
        scope: Literal["all", "history"] = "all",
        on_progress: ProgressCallback | None = None,
    ) -> SearchOutcome:
        """POST /search/nl and read its SSE stream until result/error/cancelled.
        Calls on_progress with a short human-readable line for progress events.
        Raises MusiqlAPIError on an `error` or `cancelled` event or timeout."""
        raise NotImplementedError

    async def stream_url(self, uri: str) -> tuple[str, int | None]:
        """GET /serve/{uri}: presigned audio URL and the X-history-id it logged."""
        raise NotImplementedError

    async def log_engagement(self, history_id: int, fraction_played: float) -> None:
        """POST /log/engagement/ with the fraction (0..1) of the track played."""
        raise NotImplementedError

    async def add_to_library(self, uri: str) -> None:
        raise NotImplementedError

    async def remove_from_library(self, uri: str) -> None:
        raise NotImplementedError

    async def recommend(self, uri: str) -> list[Track]:
        """GET /sample/{uri}: GraphAMP next-track candidates, in order. Returns
        [] when the user has no model or nothing is recommended (404)."""
        raise NotImplementedError

"""Async client for the musiql HTTP API, acting as one musiql user."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal
from urllib.parse import quote

import aiohttp

from discord_bot.models import SearchOutcome, Track

ProgressCallback = Callable[[str], Awaitable[None]]

logger = logging.getLogger(__name__)

# JWTs live 4h; log in again a bit before that.
_TOKEN_REFRESH_S = 3.5 * 60 * 60
_DEFAULT_TIMEOUT = aiohttp.ClientTimeout(total=30)
# The SSE read is bounded by nl_timeout_s ourselves, not by aiohttp.
_STREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=30)

_TOOL_LABELS = {
    "search_tracks": "Searching tracks",
    "search_by_tags": "Searching by tags",
    "search_similar": "Finding similar tracks",
    "search_artists": "Looking up artists",
    "search_albums": "Looking up albums",
    "get_album_tracks": "Reading an album",
    "get_artist_tracks": "Reading an artist's tracks",
    "get_recently_added": "Checking recently added",
    "get_my_library": "Checking your library",
    "get_my_history": "Checking listening history",
    "get_last_played": "Checking last played",
    "get_my_past_searches": "Checking past searches",
}


class MusiqlAPIError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"musiql API {status}: {detail}")
        self.status = status
        self.detail = detail


def _q(uri: str) -> str:
    return quote(uri, safe=":")


async def _error_detail(resp: aiohttp.ClientResponse) -> str:
    try:
        text = await resp.text()
    except Exception:  # noqa: BLE001 - best effort
        return resp.reason or "error"
    try:
        body = json.loads(text)
    except ValueError:
        return text.strip()[:300] or (resp.reason or "error")
    if isinstance(body, dict) and "detail" in body:
        detail = body["detail"]
        return detail if isinstance(detail, str) else json.dumps(detail)
    return text.strip()[:300]


def _progress_line(data: dict) -> str:
    tool = data.get("tool")
    if not tool:
        return "Searching..."
    label = _TOOL_LABELS.get(tool, f"Running {tool}")
    args = data.get("args") or {}
    hint = next(
        (
            v
            for k in ("query", "name", "text", "title", "artist", "album", "tags")
            if (v := args.get(k))
        ),
        None,
    )
    if isinstance(hint, list):
        hint = ", ".join(str(h) for h in hint)
    if hint:
        hint = str(hint)
        if len(hint) > 40:
            hint = hint[:39] + "…"
        label += f' "{hint}"'
    if data.get("error"):
        return f"{label}: failed"
    count = data.get("result_count")
    if isinstance(count, int):
        label += f" ({count} result{'' if count == 1 else 's'})"
    return label


async def _iter_sse(resp: aiohttp.ClientResponse) -> AsyncIterator[tuple[str, str]]:
    """Yield (event, data) pairs from a text/event-stream response."""
    event = "message"
    data_lines: list[str] = []
    buf = b""
    async for chunk in resp.content.iter_any():
        buf += chunk
        while True:
            idx = buf.find(b"\n")
            if idx < 0:
                break
            raw, buf = buf[:idx], buf[idx + 1 :]
            line = raw.decode("utf-8", errors="replace").rstrip("\r")
            if line == "":
                if data_lines:
                    yield event, "\n".join(data_lines)
                event, data_lines = "message", []
                continue
            if line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "event":
                event = value
            elif field == "data":
                data_lines.append(value)
    if data_lines:
        yield event, "\n".join(data_lines)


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
        self.base_url = base_url.rstrip("/")
        self.username = username
        self._password = password
        self.nl_timeout_s = nl_timeout_s
        self._session = session
        self._owns_session = session is None
        self._token: str | None = None
        self._token_at = 0.0
        self._login_lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    # Session / auth
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """Open the HTTP session (if not injected) and log in."""
        self._ensure_session()
        await self._login()

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=_DEFAULT_TIMEOUT)
            self._owns_session = True
        return self._session

    async def _login(self, stale: str | None = None) -> str:
        async with self._login_lock:
            # Another task may have refreshed while we waited.
            if self._token is not None and self._token != stale and self._fresh():
                return self._token
            session = self._ensure_session()
            async with session.post(
                f"{self.base_url}/login/user",
                json={"username": self.username, "password": self._password},
                timeout=_DEFAULT_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    raise MusiqlAPIError(resp.status, await _error_detail(resp))
                body = await resp.json(content_type=None)
            token = body.get("token") if isinstance(body, dict) else None
            if not token:
                raise MusiqlAPIError(resp.status, "login response had no token")
            self._token = token
            self._token_at = time.monotonic()
            logger.info("Logged in to musiql as %s", self.username)
            return token

    def _fresh(self) -> bool:
        return time.monotonic() - self._token_at < _TOKEN_REFRESH_S

    async def _auth_token(self) -> str:
        if self._token is None or not self._fresh():
            return await self._login(stale=self._token)
        return self._token

    async def _open(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        timeout: aiohttp.ClientTimeout = _DEFAULT_TIMEOUT,
    ) -> aiohttp.ClientResponse:
        """Send an authorized request, re-logging in once on 401. Returns the
        open response (caller must release it); raises on non-2xx."""
        session = self._ensure_session()
        url = f"{self.base_url}{path}"
        token = await self._auth_token()
        for attempt in range(2):
            resp = await session.request(
                method,
                url,
                json=json_body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=timeout,
            )
            if resp.status == 401 and attempt == 0:
                resp.release()
                logger.info("musiql token rejected; logging in again")
                token = await self._login(stale=token)
                continue
            if resp.status >= 400:
                try:
                    detail = await _error_detail(resp)
                finally:
                    resp.release()
                raise MusiqlAPIError(resp.status, detail)
            return resp
        raise AssertionError("unreachable")

    async def _request_json(
        self, method: str, path: str, *, json_body: Any = None
    ) -> tuple[Any, aiohttp.ClientResponse]:
        resp = await self._open(method, path, json_body=json_body)
        try:
            text = await resp.text()
        finally:
            resp.release()
        try:
            data = json.loads(text) if text else None
        except ValueError as e:
            raise MusiqlAPIError(resp.status, f"invalid JSON response: {e}") from e
        return data, resp

    # ------------------------------------------------------------------ #
    # Search
    # ------------------------------------------------------------------ #

    async def search(
        self, query: str, *, on_progress: ProgressCallback | None = None
    ) -> SearchOutcome:
        """POST /search/advanced with `query` as the search term. The server's
        grammar applies: "/play x", "/queue x", "/library x", "/like x", ...
        If the response says nl_fallback, run nl_search(nl_query, nl_reason,
        nl_scope) and return that, keeping the response's `action`."""
        data, _ = await self._request_json(
            "POST",
            "/search/advanced",
            json_body={"history_id": 0, "search_term": query, "duration_played": 0.0},
        )
        data = data or {}
        action = data.get("action")
        if data.get("nl_fallback"):
            outcome = await self.nl_search(
                data.get("nl_query") or query,
                trigger=data.get("nl_reason") or "ask_instead",
                scope=data.get("nl_scope") or "all",
                on_progress=on_progress,
            )
            outcome.action = action
            return outcome
        return SearchOutcome(
            tracks=[Track.from_api(t) for t in data.get("results") or []],
            source="exact",
            action=action,
            total=data.get("total_results"),
        )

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
        try:
            return await asyncio.wait_for(
                self._nl_stream(query, trigger, scope, on_progress),
                timeout=self.nl_timeout_s,
            )
        except asyncio.TimeoutError as e:
            raise MusiqlAPIError(
                504, f"natural-language search timed out after {self.nl_timeout_s:g}s"
            ) from e

    async def _nl_stream(
        self,
        query: str,
        trigger: str,
        scope: str,
        on_progress: ProgressCallback | None,
    ) -> SearchOutcome:
        resp = await self._open(
            "POST",
            "/search/nl",
            json_body={"query": query, "trigger": trigger, "scope": scope},
            timeout=_STREAM_TIMEOUT,
        )
        try:
            async for event, raw in _iter_sse(resp):
                try:
                    data = json.loads(raw) if raw else {}
                except ValueError:
                    logger.warning("Bad SSE data for event %s: %r", event, raw[:200])
                    continue
                if not isinstance(data, dict):
                    data = {}
                if event == "queued":
                    pos = data.get("position") or 0
                    await self._notify(
                        on_progress,
                        f"Queued behind {pos} search{'es' if pos != 1 else ''}..."
                        if pos
                        else "Thinking...",
                    )
                elif event == "progress":
                    await self._notify(on_progress, _progress_line(data))
                elif event == "result":
                    return SearchOutcome(
                        tracks=[Track.from_api(t) for t in data.get("tracks") or []],
                        source="nl",
                        reason=data.get("reason"),
                    )
                elif event == "error":
                    code = data.get("code") or "error"
                    msg = data.get("message") or "natural-language search failed"
                    raise MusiqlAPIError(500, f"{code}: {msg}")
                elif event == "cancelled":
                    raise MusiqlAPIError(409, "natural-language search was cancelled")
        finally:
            resp.release()
        raise MusiqlAPIError(502, "natural-language search stream ended early")

    @staticmethod
    async def _notify(cb: ProgressCallback | None, line: str) -> None:
        if cb is None:
            return
        try:
            await cb(line)
        except Exception:  # UI updates must not break the search
            logger.exception("on_progress callback failed")

    # ------------------------------------------------------------------ #
    # Playback / library / recommendations
    # ------------------------------------------------------------------ #

    async def stream_url(self, uri: str) -> tuple[str, int | None]:
        """GET /serve/{uri}: presigned audio URL and the X-history-id it logged."""
        data, resp = await self._request_json("GET", f"/serve/{_q(uri)}")
        url = (data or {}).get("url") if isinstance(data, dict) else None
        if not url:
            raise MusiqlAPIError(resp.status, "serve response had no url")
        raw_id = resp.headers.get("X-history-id")
        try:
            history_id = int(raw_id) if raw_id is not None else None
        except ValueError:
            history_id = None
        return url, history_id

    async def log_engagement(self, history_id: int, fraction_played: float) -> None:
        """POST /log/engagement/ with the fraction (0..1) of the track played."""
        fraction = min(1.0, max(0.0, float(fraction_played)))
        await self._request_json(
            "POST",
            "/log/engagement/",
            json_body={"history_id": int(history_id), "duration_played": fraction},
        )

    async def add_to_library(self, uri: str) -> None:
        await self._request_json("GET", f"/library/add/{_q(uri)}")

    async def remove_from_library(self, uri: str) -> None:
        await self._request_json("GET", f"/library/remove/{_q(uri)}")

    async def recommend(self, uri: str) -> list[Track]:
        """GET /sample/{uri}: GraphAMP next-track candidates, in order. Returns
        [] when the user has no model or nothing is recommended (404)."""
        try:
            data, _ = await self._request_json("GET", f"/sample/{_q(uri)}")
        except MusiqlAPIError as e:
            if e.status == 404:
                logger.debug("No recommendations for %s: %s", uri, e.detail)
                return []
            raise
        if not isinstance(data, list):
            return []
        return [Track.from_api(t) for t in data if isinstance(t, dict) and "uri" in t]

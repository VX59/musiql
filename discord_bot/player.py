"""Per-guild voice playback: a queue of musiql tracks streamed through ffmpeg."""

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable

import discord

from discord_bot.api_client import MusiqlClient
from discord_bot.config import BotSettings
from discord_bot.models import Track

log = logging.getLogger(__name__)

FFMPEG_BEFORE_OPTIONS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTIONS = "-vn"
RECENT_HISTORY = 50

NowPlayingCallback = Callable[["GuildPlayer", Track, bool], Awaitable[None]]
"""Called as (player, track, autoplayed) each time a track starts."""


class GuildPlayer:
    """One guild's voice connection, queue and play loop."""

    def __init__(
        self,
        guild: discord.Guild,
        client: MusiqlClient,
        settings: BotSettings,
        on_now_playing: NowPlayingCallback | None = None,
    ):
        self.guild = guild
        self.client = client
        self.settings = settings
        self.on_now_playing = on_now_playing
        self.queue: list[Track] = []
        self.current: Track | None = None
        # Popped from the queue, stream URL being fetched (not yet `current`).
        self._pending: Track | None = None
        self.autoplay: bool = settings.autoplay
        self.voice: discord.VoiceClient | None = None
        # Channel where "now playing" messages go (the last one a command came from).
        self.text_channel: discord.abc.Messageable | None = None

        self._lock = asyncio.Lock()
        self._loop_task: asyncio.Task | None = None
        self._idle_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._recent: deque[str] = deque(maxlen=RECENT_HISTORY)
        # Bumped by stop()/play_now()/disconnect(): anything the loop fetched
        # under an older generation is discarded, and autoplay is suppressed
        # for the track that was interrupted.
        self._gen = 0
        # Set when the current track is ended by us (skip/stop/...), not by EOF.
        self._interrupted = False
        # Played-time accounting for the current track (monotonic seconds).
        self._started_at: float | None = None
        self._paused_at: float | None = None
        self._paused_total = 0.0

    # ------------------------------------------------------------------ state

    def _vc(self) -> discord.VoiceClient | None:
        """The live voice client; guild.voice_client wins (reconnects)."""
        vc = self.guild.voice_client
        if isinstance(vc, discord.VoiceClient) or (
            vc is not None and hasattr(vc, "play")
        ):
            self.voice = vc  # type: ignore[assignment]
        return self.voice

    @property
    def is_connected(self) -> bool:
        vc = self._vc()
        return vc is not None and vc.is_connected()

    @property
    def is_paused(self) -> bool:
        vc = self._vc()
        return bool(vc and vc.is_paused())

    def _loop_running(self) -> bool:
        return self._loop_task is not None and not self._loop_task.done()

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _played_seconds(self) -> float:
        if self._started_at is None:
            return 0.0
        now = time.monotonic()
        paused = self._paused_total
        if self._paused_at is not None:
            paused += now - self._paused_at
        return max(0.0, now - self._started_at - paused)

    # ------------------------------------------------------------- connection

    async def connect(
        self, channel: discord.VoiceChannel | discord.StageChannel
    ) -> None:
        """Join (or move to) `channel`."""
        async with self._lock:
            vc = self._vc()
            if vc is not None and vc.is_connected():
                if vc.channel != channel:
                    await vc.move_to(channel)
            else:
                if vc is not None:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        log.debug("stale voice client cleanup failed", exc_info=True)
                self.voice = await channel.connect(self_deaf=True)
            if not self._loop_running() and self.current is None and not self.queue:
                self._start_idle_timer()

    # ---------------------------------------------------------------- queue

    async def enqueue(self, tracks: list[Track], *, play_next: bool = False) -> int:
        """Add tracks to the end of the queue (or right after the current track
        with play_next). Starts playback if idle. Returns the 1-based queue
        position of the first added track (0 if it started playing now)."""
        if not tracks:
            return 0
        async with self._lock:
            self._cancel_idle_timer()
            if play_next:
                self.queue[0:0] = tracks
                position = 1
            else:
                position = len(self.queue) + 1
                self.queue.extend(tracks)
            if not self._loop_running():
                self._start_loop()
                # The loop pops queue[0] right away: positions shift down by one.
                return position - 1
            return position

    async def play_now(self, tracks: list[Track]) -> None:
        """Put tracks at the front of the queue and skip the current track."""
        if not tracks:
            return
        async with self._lock:
            self._cancel_idle_timer()
            pending = self._pending if self.current is None else None
            # A queued track the loop is still fetching isn't lost: it goes
            # right after the new ones (an autoplay pick is just dropped).
            self.queue[0:0] = tracks + ([pending] if pending is not None else [])
            self._pending = None
            if self._loop_running():
                # Discard whatever the loop is fetching / end what's playing.
                self._gen += 1
                self._stop_current()
            else:
                self._start_loop()

    async def skip(self) -> Track | None:
        """Stop the current track (logs its partial engagement). Returns it."""
        async with self._lock:
            track = self.current
            if track is None:
                return None
            self._stop_current()
            return track

    async def pause(self) -> bool:
        async with self._lock:
            vc = self._vc()
            if vc is None or not vc.is_playing() or vc.is_paused():
                return False
            vc.pause()
            if self._paused_at is None:
                self._paused_at = time.monotonic()
            return True

    async def resume(self) -> bool:
        async with self._lock:
            vc = self._vc()
            if vc is None or not vc.is_paused():
                return False
            vc.resume()
            if self._paused_at is not None:
                self._paused_total += time.monotonic() - self._paused_at
                self._paused_at = None
            return True

    async def stop(self) -> None:
        """Clear the queue and stop playback; stay connected."""
        async with self._lock:
            self.queue.clear()
            self._gen += 1  # no autoplay for the stopped track
            self._stop_current()

    def shuffle(self) -> None:
        random.shuffle(self.queue)

    async def disconnect(self) -> None:
        """Stop, clear and leave the voice channel."""
        async with self._lock:
            self.queue.clear()
            self._gen += 1
            self._stop_current()
            loop_task, self._loop_task = self._loop_task, None
            if loop_task is not None and loop_task is not asyncio.current_task():
                loop_task.cancel()
            self._cancel_idle_timer()
            vc = self._vc()
            self.voice = None
            self.current = None
            if vc is not None:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    log.warning(
                        "guild %s: voice disconnect failed",
                        self.guild.id,
                        exc_info=True,
                    )

    def _stop_current(self) -> None:
        """End the current track early (the after-callback advances the loop)."""
        if self.current is None:
            return
        self._interrupted = True
        vc = self._vc()
        if vc is not None and (vc.is_playing() or vc.is_paused()):
            vc.stop()

    # ------------------------------------------------------------ idle timer

    def _start_idle_timer(self) -> None:
        if self._idle_task is not None and not self._idle_task.done():
            return
        self._idle_task = asyncio.create_task(self._idle_disconnect())

    def _cancel_idle_timer(self) -> None:
        task, self._idle_task = self._idle_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _idle_disconnect(self) -> None:
        try:
            await asyncio.sleep(self.settings.idle_disconnect_s)
        except asyncio.CancelledError:
            return
        if self._loop_running() or self.current is not None or self.queue:
            return
        log.info(
            "guild %s: idle for %ss, disconnecting",
            self.guild.id,
            self.settings.idle_disconnect_s,
        )
        self._idle_task = None
        await self.disconnect()

    # ------------------------------------------------------------- play loop

    def _start_loop(self) -> None:
        self._cancel_idle_timer()
        self._loop_task = asyncio.create_task(self._play_loop())

    async def _play_loop(self) -> None:
        me = asyncio.current_task()
        last: Track | None = None
        last_gen = self._gen
        try:
            while True:
                if not self.is_connected:
                    log.info(
                        "guild %s: not connected; play loop stopping", self.guild.id
                    )
                    break
                autoplayed = False
                if self.queue:
                    track = self.queue.pop(0)
                elif self.autoplay and last is not None and last_gen == self._gen:
                    track = await self._pick_autoplay(last)
                    if self.queue:
                        # Someone enqueued while we were asking; they win.
                        track = self.queue.pop(0)
                    elif track is None or last_gen != self._gen:
                        break
                    else:
                        autoplayed = True
                else:
                    break
                gen = self._gen
                self._pending = None if autoplayed else track
                try:
                    await self._play_one(track, autoplayed, gen)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception(
                        "guild %s: failed to play %s", self.guild.id, track.uri
                    )
                finally:
                    self._pending = None
                last, last_gen = track, gen
        finally:
            self.current = None
            if self._loop_task is me:
                self._loop_task = None
                if self.is_connected:
                    self._start_idle_timer()

    async def _pick_autoplay(self, last: Track) -> Track | None:
        try:
            candidates = await self.client.recommend(last.uri)
        except Exception:
            log.warning(
                "guild %s: recommend(%s) failed", self.guild.id, last.uri, exc_info=True
            )
            return None
        recent = set(self._recent)
        for cand in candidates:
            if cand.uri not in recent:
                return cand
        log.info(
            "guild %s: no unplayed recommendation after %s", self.guild.id, last.uri
        )
        return None

    async def _play_one(self, track: Track, autoplayed: bool, gen: int) -> None:
        url, history_id = await self.client.stream_url(track.uri)
        if gen != self._gen:
            return  # stopped/preempted while fetching
        vc = self._vc()
        if vc is None or not vc.is_connected():
            raise RuntimeError("voice not connected")

        source = discord.FFmpegOpusAudio(
            url, before_options=FFMPEG_BEFORE_OPTIONS, options=FFMPEG_OPTIONS
        )
        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        error: list[BaseException] = []

        def after(err: Exception | None) -> None:
            if err is not None:
                error.append(err)
            loop.call_soon_threadsafe(done.set)

        self._interrupted = False
        self._paused_at = None
        self._paused_total = 0.0
        vc.play(source, after=after)
        self._started_at = time.monotonic()
        self._pending = None
        self.current = track
        self._recent.append(track.uri)
        try:
            if self.on_now_playing is not None:
                try:
                    await self.on_now_playing(self, track, autoplayed)
                except Exception:
                    log.exception("guild %s: on_now_playing failed", self.guild.id)
            await done.wait()
        finally:
            natural = not self._interrupted and not error and done.is_set()
            played = self._played_seconds()
            self.current = None
            self._started_at = None
            self._paused_at = None
            if error:
                log.warning(
                    "guild %s: playback error on %s: %s",
                    self.guild.id,
                    track.uri,
                    error[0],
                )
            self._report_engagement(track, history_id, natural, played)

    def _report_engagement(
        self, track: Track, history_id: int | None, natural: bool, played_s: float
    ) -> None:
        if history_id is None:
            return
        if natural:
            fraction = 1.0
        elif track.duration_ms:
            fraction = min(1.0, max(0.0, played_s * 1000 / track.duration_ms))
        else:
            return
        self._spawn(self._log_engagement(history_id, fraction))

    async def _log_engagement(self, history_id: int, fraction: float) -> None:
        try:
            await self.client.log_engagement(history_id, fraction)
        except Exception:
            log.warning(
                "guild %s: log_engagement(%s, %.3f) failed",
                self.guild.id,
                history_id,
                fraction,
                exc_info=True,
            )


class PlayerManager:
    """GuildPlayer per guild id."""

    def __init__(
        self,
        client: MusiqlClient,
        settings: BotSettings,
        on_now_playing: NowPlayingCallback | None = None,
    ):
        self.client = client
        self.settings = settings
        self.on_now_playing = on_now_playing
        self._players: dict[int, GuildPlayer] = {}

    def peek(self, guild_id: int) -> GuildPlayer | None:
        """The guild's player if it has one; never creates."""
        return self._players.get(guild_id)

    def get(self, guild: discord.Guild) -> GuildPlayer:
        """The guild's player, created on first use."""
        player = self._players.get(guild.id)
        if player is None:
            player = GuildPlayer(guild, self.client, self.settings, self.on_now_playing)
            self._players[guild.id] = player
        return player

    async def remove(self, guild_id: int) -> None:
        """Disconnect and forget the guild's player."""
        player = self._players.pop(guild_id, None)
        if player is not None:
            await player.disconnect()

    async def close(self) -> None:
        """Disconnect every player (bot shutdown)."""
        players = list(self._players.values())
        self._players.clear()
        results = await asyncio.gather(
            *(p.disconnect() for p in players), return_exceptions=True
        )
        for r in results:
            if isinstance(r, BaseException):
                log.warning("player disconnect failed during close: %r", r)

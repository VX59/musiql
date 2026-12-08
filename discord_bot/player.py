"""Per-guild voice playback: a queue of musiql tracks streamed through ffmpeg."""

from collections.abc import Awaitable, Callable

import discord

from discord_bot.api_client import MusiqlClient
from discord_bot.config import BotSettings
from discord_bot.models import Track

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
        self.autoplay: bool = settings.autoplay
        self.voice: discord.VoiceClient | None = None
        # Channel where "now playing" messages go (the last one a command came from).
        self.text_channel: discord.abc.Messageable | None = None
        raise NotImplementedError

    @property
    def is_connected(self) -> bool:
        raise NotImplementedError

    @property
    def is_paused(self) -> bool:
        raise NotImplementedError

    async def connect(
        self, channel: discord.VoiceChannel | discord.StageChannel
    ) -> None:
        """Join (or move to) `channel`."""
        raise NotImplementedError

    async def enqueue(self, tracks: list[Track], *, play_next: bool = False) -> int:
        """Add tracks to the end of the queue (or right after the current track
        with play_next). Starts playback if idle. Returns the 1-based queue
        position of the first added track (0 if it started playing now)."""
        raise NotImplementedError

    async def play_now(self, tracks: list[Track]) -> None:
        """Put tracks at the front of the queue and skip the current track."""
        raise NotImplementedError

    async def skip(self) -> Track | None:
        """Stop the current track (logs its partial engagement). Returns it."""
        raise NotImplementedError

    async def pause(self) -> bool:
        raise NotImplementedError

    async def resume(self) -> bool:
        raise NotImplementedError

    async def stop(self) -> None:
        """Clear the queue and stop playback; stay connected."""
        raise NotImplementedError

    def shuffle(self) -> None:
        raise NotImplementedError

    async def disconnect(self) -> None:
        """Stop, clear and leave the voice channel."""
        raise NotImplementedError


class PlayerManager:
    """GuildPlayer per guild id."""

    def __init__(
        self,
        client: MusiqlClient,
        settings: BotSettings,
        on_now_playing: NowPlayingCallback | None = None,
    ):
        raise NotImplementedError

    def get(self, guild: discord.Guild) -> GuildPlayer:
        """The guild's player, created on first use."""
        raise NotImplementedError

    async def remove(self, guild_id: int) -> None:
        """Disconnect and forget the guild's player."""
        raise NotImplementedError

    async def close(self) -> None:
        """Disconnect every player (bot shutdown)."""
        raise NotImplementedError

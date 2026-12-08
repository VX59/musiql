"""Music cog: slash commands, the /search picker, now-playing messages and
@mention chat queries. All of them share the helpers on `Music`."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from discord_bot.api_client import MusiqlAPIError, MusiqlClient
from discord_bot.models import SearchOutcome, Track
from discord_bot.player import GuildPlayer, PlayerManager

if TYPE_CHECKING:
    from discord_bot.main import MusiqlBot

log = logging.getLogger(__name__)

Mode = Literal["play", "queue"]
EditFn = Callable[[str], Awaitable[Any]]

EMBED_COLOR = discord.Color(0x8E44AD)
PROGRESS_INTERVAL_S = 1.5
PROGRESS_LINES = 4
SEARCH_VIEW_TIMEOUT_S = 600.0
UPNEXT_SHOWN = 15
QUEUED_SHOWN = 10
REASON_MAX = 300
EMBED_DESC_MAX = 4096
CONTROLS = ("skip", "stop", "pause", "resume", "leave")

HELP_TEXT = (
    "Mention me with a query to play it, e.g. `@musiql daft punk around the world`.\n"
    "• `search <query>` or `?<query>`: list matches to pick from\n"
    "• `queue <query>`: add to the end of the queue\n"
    "• `skip` · `pause` · `resume` · `stop` · `leave`\n"
    "Queries use musiql's search grammar (`/library x`, `/like x`, `/history x`, "
    "natural language). Slash commands: `/play`, `/queue`, `/search`, `/nowplaying`, "
    "`/upnext`, ..."
)


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_query(query: str, mode: Mode) -> tuple[str, Mode]:
    """The search term to send for a play/queue request, and the mode to act
    in. Plain text gets the "/play " or "/queue " prefix; text that already
    starts with "/" is power-user grammar and goes as-is ("/queue ..." then
    means queue, anything else keeps `mode`)."""
    q = query.strip()
    if q.startswith("/"):
        word = q.split(None, 1)[0].lower()
        if word == "/queue":
            return q, "queue"
        if word == "/play":
            return q, "play"
        return q, mode
    return f"/{mode} {q}", mode


_MENTION_RE = re.compile(r"<@[!&]?(\d+)>")


def strip_mentions(content: str, ids: set[int]) -> str:
    """Remove mentions of `ids` (users <@id>/<@!id> or roles <@&id>)."""
    text = _MENTION_RE.sub(
        lambda m: " " if int(m.group(1)) in ids else m.group(0), content
    )
    return " ".join(text.split())


def mentions_any(content: str, ids: set[int]) -> bool:
    return any(int(m.group(1)) in ids for m in _MENTION_RE.finditer(content))


@dataclass(frozen=True)
class MentionCommand:
    kind: Literal["help", "search", "queue", "play", "control"]
    arg: str = ""


def parse_mention(text: str) -> MentionCommand:
    """Interpret the text of an @mention (mentions already stripped)."""
    t = text.strip()
    low = t.lower()
    if not t or low in ("help", "?"):
        return MentionCommand("help")
    for prefix, kind in (("search ", "search"), ("queue ", "queue"), ("play ", "play")):
        if low.startswith(prefix):
            rest = t[len(prefix) :].strip()
            return MentionCommand(kind, rest) if rest else MentionCommand("help")
    if low.startswith("?"):
        rest = t[1:].strip()
        return MentionCommand("search", rest) if rest else MentionCommand("help")
    word = low.rstrip("!. ")
    if word in CONTROLS:
        return MentionCommand("control", word)
    return MentionCommand("play", t)


def describe_error(exc: BaseException) -> str:
    """A user-facing message for an error; logs the unexpected ones."""
    if isinstance(exc, app_commands.CommandInvokeError):
        exc = exc.original
    if isinstance(exc, MusiqlAPIError):
        if exc.status == 503:
            return "Natural-language search is busy or unavailable right now, try again in a bit."
        if exc.status == 504:
            return "Search timed out. Try a more specific query."
        if exc.status == 400:
            return f"Bad query: {clip(exc.detail, 300)}"
        log.error("musiql API error: %s", exc)
        if exc.status == 500:
            return "Natural-language search failed. Try again or rephrase."
        return f"musiql returned an error ({exc.status}). Try again later."
    if isinstance(exc, (asyncio.TimeoutError, discord.ClientException)):
        log.warning("voice error: %r", exc)
        return "Couldn't join your voice channel (do I have Connect and Speak there?)."
    log.error("unexpected error", exc_info=exc)
    return "Something went wrong. Try again."


def voice_channel_of(
    user: object,
) -> discord.VoiceChannel | discord.StageChannel | None:
    voice = getattr(user, "voice", None)
    return voice.channel if voice is not None else None  # type: ignore[return-value]


def track_details(track: Track) -> str:
    parts = [track.artist_text]
    if track.album:
        parts.append(track.album)
    parts.append(track.duration_text)
    return " · ".join(parts)


def tracks_embed(
    title: str, tracks: list[Track], limit: int, *, footer: str | None = None
) -> discord.Embed:
    lines: list[str] = []
    size = 0
    for i, t in enumerate(tracks[:limit], 1):
        check = " ✓" if t.in_library else ""
        line = clip(f"**{i}.** {t.title} — {track_details(t)}{check}", 380)
        # Embed descriptions max out at 4096; leave room for the "more" line.
        if size + len(line) + 1 > EMBED_DESC_MAX - 40:
            break
        lines.append(line)
        size += len(line) + 1
    embed = discord.Embed(
        title=clip(title, 256), description="\n".join(lines), color=EMBED_COLOR
    )
    if len(tracks) > len(lines):
        embed.description += f"\n…and {len(tracks) - len(lines)} more"
    if footer:
        embed.set_footer(text=clip(footer, 2048))
    return embed


def search_heading(query: str, outcome: SearchOutcome) -> tuple[str, str | None]:
    """(title, footer) for a result list."""
    total = outcome.total if outcome.total is not None else len(outcome.tracks)
    footer = None
    if outcome.source == "nl":
        footer = (
            clip(outcome.reason, REASON_MAX)
            if outcome.reason
            else "Natural-language search"
        )
    return f"Results for “{clip(query, 100)}” ({total})", footer


def _nl_footer(embed: discord.Embed, outcome: SearchOutcome) -> None:
    if outcome.source == "nl" and outcome.reason:
        embed.set_footer(text=clip(outcome.reason, REASON_MAX))


def playing_embed(outcome: SearchOutcome) -> discord.Embed:
    first, rest = outcome.tracks[0], len(outcome.tracks) - 1
    desc = f"**{clip(first.display, 250)}**\n{clip(track_details(first), 1000)}"
    if rest:
        desc += f"\n…and {rest} more queued"
    embed = discord.Embed(title="Playing", description=desc, color=EMBED_COLOR)
    if first.thumbnail_url:
        embed.set_thumbnail(url=first.thumbnail_url)
    _nl_footer(embed, outcome)
    return embed


def queued_embed(outcome: SearchOutcome, position: int) -> discord.Embed:
    """`position` is enqueue()'s return: 0 if the first track started now."""
    tracks = outcome.tracks
    lines = []
    for i, t in enumerate(tracks[:QUEUED_SHOWN]):
        pos = position + i if position else i
        label = "▶ now" if pos == 0 else f"#{pos}"
        lines.append(clip(f"`{label}` {t.display} · {t.duration_text}", 300))
    if len(tracks) > QUEUED_SHOWN:
        lines.append(f"…and {len(tracks) - QUEUED_SHOWN} more")
    n = len(tracks)
    embed = discord.Embed(
        title=f"Queued {n} track{'' if n == 1 else 's'}",
        description="\n".join(lines),
        color=EMBED_COLOR,
    )
    _nl_footer(embed, outcome)
    return embed


def now_playing_embed(track: Track, autoplayed: bool) -> discord.Embed:
    title = "Autoplay · Now playing" if autoplayed else "Now playing"
    embed = discord.Embed(
        title=title,
        description=f"**{clip(track.display, 250)}**\n{clip(track_details(track), 1000)}",
        color=EMBED_COLOR,
    )
    if track.thumbnail_url:
        embed.set_thumbnail(url=track.thumbnail_url)
    return embed


class ProgressEditor:
    """on_progress callback that edits a message with the latest NL progress
    lines, at most once per PROGRESS_INTERVAL_S."""

    def __init__(self, edit: EditFn, header: str):
        self._edit = edit
        self.header = header
        self.lines: list[str] = []
        self._last = 0.0

    def render(self) -> str:
        body = "\n".join(f"> {line}" for line in self.lines)
        return clip(f"{self.header}\n{body}" if body else self.header, 2000)

    async def __call__(self, line: str) -> None:
        if self.lines and self.lines[-1] == line:
            return
        self.lines.append(line)
        del self.lines[:-PROGRESS_LINES]
        now = time.monotonic()
        if now - self._last < PROGRESS_INTERVAL_S:
            return
        self._last = now
        try:
            await self._edit(self.render())
        except discord.HTTPException:
            log.debug("progress edit failed", exc_info=True)


async def send_error(interaction: discord.Interaction, text: str) -> None:
    """Reply ephemerally, or replace the deferred "thinking" response."""
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(text, ephemeral=True)
        elif (
            interaction.response.type
            == discord.InteractionResponseType.deferred_channel_message
        ):
            await interaction.edit_original_response(
                content=f"⚠️ {text}", embed=None, view=None
            )
        else:
            await interaction.followup.send(text, ephemeral=True)
    except discord.HTTPException:
        log.warning("could not report error to user", exc_info=True)


# --------------------------------------------------------------------------- #
# Views
# --------------------------------------------------------------------------- #


class SearchView(discord.ui.View):
    """Pick a track from a result list; only the user who searched can use it."""

    def __init__(
        self,
        cog: Music,
        author_id: int,
        title: str,
        tracks: list[Track],
        footer: str | None = None,
    ):
        super().__init__(timeout=SEARCH_VIEW_TIMEOUT_S)
        self.cog = cog
        self.author_id = author_id
        self.title = title
        self.footer = footer
        self.tracks = tracks[: max(1, min(cog.settings.search_results_shown, 25))]
        self.selected = 0
        # Library state as toggled here (Track is frozen).
        self.in_library: dict[str, bool] = {
            t.uri: bool(t.in_library) for t in self.tracks
        }
        self.message: discord.Message | None = None
        self._build_select()
        self._sync_library_button()

    # ----------------------------------------------------------- rendering

    @property
    def track(self) -> Track:
        return self.tracks[self.selected]

    def _build_select(self) -> None:
        self.picker.options = [
            discord.SelectOption(
                label=clip(f"{i}. {t.title}", 100),
                description=clip(track_details(t), 100),
                value=str(i - 1),
                default=(i - 1 == self.selected),
            )
            for i, t in enumerate(self.tracks, 1)
        ]

    def _sync_library_button(self) -> None:
        if self.in_library.get(self.track.uri):
            self.library.label, self.library.emoji = "Remove from library", "✖️"
        else:
            self.library.label, self.library.emoji = "Add to library", "⭐"

    def embed(self) -> discord.Embed:
        tracks = [
            dataclasses.replace(t, in_library=self.in_library.get(t.uri))
            for t in self.tracks
        ]
        return tracks_embed(self.title, tracks, len(tracks), footer=self.footer)

    # -------------------------------------------------------- view plumbing

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await interaction.response.send_message(
            "Only the person who searched can use these. Run `/search` yourself.",
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await send_error(interaction, describe_error(error))

    # ------------------------------------------------------------- controls

    @discord.ui.select(placeholder="Pick a track", row=0)
    async def picker(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.selected = int(select.values[0])
        self._build_select()
        self._sync_library_button()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(
        label="Play now", emoji="▶️", style=discord.ButtonStyle.primary, row=1
    )
    async def play_now(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.play_from_component(interaction, [self.track], "play")

    @discord.ui.button(label="Queue", emoji="➕", row=1)
    async def queue(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.play_from_component(interaction, [self.track], "queue")

    @discord.ui.button(label="Add to library", emoji="⭐", row=1)
    async def library(self, interaction: discord.Interaction, _: discord.ui.Button):
        track = self.track
        await interaction.response.defer()
        now_in = await self.cog.toggle_library(
            track, self.in_library.get(track.uri, False)
        )
        self.in_library[track.uri] = now_in
        self._sync_library_button()
        await interaction.edit_original_response(embed=self.embed(), view=self)

    @discord.ui.button(label="More like this", emoji="🔮", row=2)
    async def more(self, interaction: discord.Interaction, _: discord.ui.Button):
        track = self.track
        await interaction.response.defer(thinking=True)
        recs = await self.cog.client.recommend(track.uri)
        if not recs:
            await interaction.followup.send(
                f"No recommendations for **{clip(track.display, 200)}** yet."
            )
            return
        view = SearchView(
            self.cog, self.author_id, f"More like {clip(track.display, 200)}", recs
        )
        view.message = await interaction.followup.send(
            embed=view.embed(), view=view, wait=True
        )

    @discord.ui.button(
        label="Play all", emoji="⏯️", style=discord.ButtonStyle.success, row=2
    )
    async def play_all(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.play_from_component(interaction, list(self.tracks), "play")


class NowPlayingView(discord.ui.View):
    """Skip / pause-resume / library buttons under a now-playing message."""

    def __init__(self, cog: Music, guild_id: int, track: Track):
        super().__init__(timeout=None)
        self.cog = cog
        self.guild_id = guild_id
        self.track = track
        self.in_library = bool(track.in_library)
        self._sync_library_button()

    def _sync_library_button(self) -> None:
        self.library.label = "In library" if self.in_library else "Add to library"
        self.library.style = (
            discord.ButtonStyle.success
            if self.in_library
            else discord.ButtonStyle.secondary
        )

    def _player(self, interaction: discord.Interaction) -> GuildPlayer | None:
        guild = interaction.guild
        if guild is None or guild.id != self.guild_id:
            return None
        player = self.cog.players.peek(guild.id)
        if (
            player is None
            or player.current is None
            or player.current.uri != self.track.uri
        ):
            return None
        return player

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await send_error(interaction, describe_error(error))

    @discord.ui.button(label="Skip", emoji="⏭️")
    async def skip(self, interaction: discord.Interaction, _: discord.ui.Button):
        player = self._player(interaction)
        if player is None:
            await interaction.response.send_message(
                "That track is no longer playing.", ephemeral=True
            )
            return
        await player.skip()
        await interaction.response.send_message(
            f"⏭️ {interaction.user.mention} skipped **{clip(self.track.display, 200)}**",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="Pause", emoji="⏸️")
    async def pause(self, interaction: discord.Interaction, button: discord.ui.Button):
        player = self._player(interaction)
        if player is None:
            await interaction.response.send_message(
                "That track is no longer playing.", ephemeral=True
            )
            return
        if player.is_paused:
            await player.resume()
        else:
            await player.pause()
        if player.is_paused:
            button.label, button.emoji = "Resume", "▶️"
        else:
            button.label, button.emoji = "Pause", "⏸️"
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Add to library", emoji="⭐")
    async def library(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.defer()
        self.in_library = await self.cog.toggle_library(self.track, self.in_library)
        self._sync_library_button()
        await interaction.edit_original_response(view=self)


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


class Music(commands.Cog):
    def __init__(self, bot: MusiqlBot):
        self.bot = bot
        # guild id -> (now-playing message, its view)
        self._np: dict[int, tuple[discord.Message, NowPlayingView]] = {}

    @property
    def client(self) -> MusiqlClient:
        return self.bot.musiql

    @property
    def settings(self):
        return self.bot.settings

    @property
    def players(self) -> PlayerManager:
        if self.bot.players is None:
            raise RuntimeError("PlayerManager not set up")
        return self.bot.players

    # --------------------------------------------------------- shared logic

    async def join(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel | discord.StageChannel,
        text_channel: Any,
    ) -> GuildPlayer:
        player = self.players.get(guild)
        await player.connect(channel)
        if text_channel is not None:
            player.text_channel = text_channel
        return player

    async def search(self, query: str, edit: EditFn) -> SearchOutcome:
        progress = ProgressEditor(edit, f"🔎 Searching for **{clip(query, 200)}**…")
        return await self.client.search(query, on_progress=progress)

    async def start(
        self, player: GuildPlayer, outcome: SearchOutcome, mode: Mode
    ) -> discord.Embed:
        """Play (now) or queue (append) the outcome's tracks; describe it."""
        if mode == "play":
            # play_now also starts the loop when idle; when busy it interrupts.
            await player.play_now(outcome.tracks)
            return playing_embed(outcome)
        position = await player.enqueue(outcome.tracks)
        return queued_embed(outcome, position)

    async def search_and_start(
        self,
        guild: discord.Guild,
        member: discord.Member,
        query: str,
        mode: Mode,
        edit: EditFn,
        text_channel: Any,
    ) -> tuple[str | None, discord.Embed | None]:
        """Search, then join the member's channel and play/queue the results.
        Returns (error text, None) or (None, embed). Raises MusiqlAPIError."""
        term, mode = build_query(query, mode)
        outcome = await self.search(term, edit)
        if term.startswith("/") and outcome.action in ("play", "queue"):
            mode = outcome.action  # type: ignore[assignment]
        if not outcome.tracks:
            return f"No matches for **{clip(query, 200)}**.", None
        # Re-read: a long search gives people time to leave.
        channel = voice_channel_of(member)
        if channel is None:
            return "Join a voice channel first.", None
        player = await self.join(guild, channel, text_channel)
        return None, await self.start(player, outcome, mode)

    async def toggle_library(self, track: Track, in_library: bool) -> bool:
        """Add or remove; returns the new in-library state."""
        if in_library:
            await self.client.remove_from_library(track.uri)
            return False
        await self.client.add_to_library(track.uri)
        return True

    async def control(self, guild: discord.Guild, action: str) -> str:
        """skip / pause / resume / stop / leave; returns the reply text."""
        player = self.players.peek(guild.id)
        if action == "leave":
            was_connected = player is not None and player.is_connected
            await self.players.remove(guild.id)
            stray = guild.voice_client
            if not was_connected and stray is not None:
                # Connected without a player (shouldn't happen); leave anyway.
                await stray.disconnect(force=True)
                was_connected = True
            if not was_connected:
                return "I'm not in a voice channel."
            await self._clear_now_playing(guild.id)
            return "👋 Left the voice channel."
        if player is None or not player.is_connected:
            return "I'm not in a voice channel."
        if action == "skip":
            track = await player.skip()
            if track is None:
                return "Nothing is playing."
            return f"⏭️ Skipped **{clip(track.display, 200)}**."
        if action == "pause":
            return "⏸️ Paused." if await player.pause() else "Nothing is playing."
        if action == "resume":
            return "▶️ Resumed." if await player.resume() else "Nothing is paused."
        if action == "stop":
            await player.stop()
            return "⏹️ Stopped and cleared the queue."
        raise ValueError(f"unknown control {action!r}")

    async def play_from_component(
        self, interaction: discord.Interaction, tracks: list[Track], mode: Mode
    ) -> None:
        """Play/queue buttons on a SearchView."""
        guild = interaction.guild
        channel = voice_channel_of(interaction.user)
        if guild is None or channel is None:
            await interaction.response.send_message(
                "Join a voice channel first.", ephemeral=True
            )
            return
        # Connecting can take longer than the 3s interaction deadline.
        await interaction.response.defer(thinking=True, ephemeral=mode == "play")
        player = await self.join(guild, channel, interaction.channel)
        embed = await self.start(player, SearchOutcome(tracks=tracks), mode)
        await interaction.followup.send(embed=embed)

    async def _clear_now_playing(self, guild_id: int) -> None:
        prev = self._np.pop(guild_id, None)
        if prev is None:
            return
        message, view = prev
        view.stop()
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    async def on_now_playing(
        self, player: GuildPlayer, track: Track, autoplayed: bool
    ) -> None:
        """PlayerManager callback: post a now-playing message, replacing the last."""
        channel = player.text_channel
        await self._clear_now_playing(player.guild.id)
        if channel is None:
            return
        view = NowPlayingView(self, player.guild.id, track)
        try:
            message = await channel.send(
                embed=now_playing_embed(track, autoplayed), view=view
            )
        except discord.HTTPException:
            log.warning(
                "guild %s: now-playing post failed", player.guild.id, exc_info=True
            )
            view.stop()
            return
        self._np[player.guild.id] = (message, view)

    # ------------------------------------------------------- slash commands

    async def _play_command(
        self, interaction: discord.Interaction, query: str, mode: Mode
    ) -> None:
        assert interaction.guild is not None
        member = interaction.user
        if voice_channel_of(member) is None:
            await interaction.response.send_message(
                "Join a voice channel first.", ephemeral=True
            )
            return
        await interaction.response.defer(thinking=True)
        error, embed = await self.search_and_start(
            interaction.guild,
            member,  # type: ignore[arg-type]
            query,
            mode,
            lambda text: interaction.edit_original_response(content=text),
            interaction.channel,
        )
        await interaction.edit_original_response(content=error, embed=embed)

    @app_commands.command(
        name="play", description="Play a search now (joins your voice channel)"
    )
    @app_commands.describe(
        query="Title, artist, natural language, or /library x, /like x, ..."
    )
    @app_commands.guild_only()
    async def play_cmd(self, interaction: discord.Interaction, query: str) -> None:
        await self._play_command(interaction, query, "play")

    @app_commands.command(
        name="queue", description="Add a search's results to the end of the queue"
    )
    @app_commands.describe(
        query="Title, artist, natural language, or /library x, /like x, ..."
    )
    @app_commands.guild_only()
    async def queue_cmd(self, interaction: discord.Interaction, query: str) -> None:
        await self._play_command(interaction, query, "queue")

    @app_commands.command(name="search", description="List matches to pick from")
    @app_commands.describe(
        query="Title, artist, natural language, or /library x, /like x, ..."
    )
    @app_commands.guild_only()
    async def search_cmd(self, interaction: discord.Interaction, query: str) -> None:
        await interaction.response.defer(thinking=True)
        outcome = await self.search(
            query, lambda text: interaction.edit_original_response(content=text)
        )
        if not outcome.tracks:
            await interaction.edit_original_response(
                content=f"No matches for **{clip(query, 200)}**."
            )
            return
        title, footer = search_heading(query, outcome)
        view = SearchView(self, interaction.user.id, title, outcome.tracks, footer)
        await interaction.edit_original_response(
            content=None, embed=view.embed(), view=view
        )
        view.message = await interaction.original_response()

    async def _control_command(
        self, interaction: discord.Interaction, action: str
    ) -> None:
        assert interaction.guild is not None
        await interaction.response.send_message(
            await self.control(interaction.guild, action)
        )

    @app_commands.command(name="skip", description="Skip the current track")
    @app_commands.guild_only()
    async def skip_cmd(self, interaction: discord.Interaction) -> None:
        await self._control_command(interaction, "skip")

    @app_commands.command(name="pause", description="Pause playback")
    @app_commands.guild_only()
    async def pause_cmd(self, interaction: discord.Interaction) -> None:
        await self._control_command(interaction, "pause")

    @app_commands.command(name="resume", description="Resume playback")
    @app_commands.guild_only()
    async def resume_cmd(self, interaction: discord.Interaction) -> None:
        await self._control_command(interaction, "resume")

    @app_commands.command(name="stop", description="Stop playback and clear the queue")
    @app_commands.guild_only()
    async def stop_cmd(self, interaction: discord.Interaction) -> None:
        await self._control_command(interaction, "stop")

    @app_commands.command(name="leave", description="Disconnect from voice")
    @app_commands.guild_only()
    async def leave_cmd(self, interaction: discord.Interaction) -> None:
        await self._control_command(interaction, "leave")

    @app_commands.command(name="nowplaying", description="Show the current track")
    @app_commands.guild_only()
    async def nowplaying_cmd(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        player = self.players.peek(interaction.guild.id)
        track = player.current if player is not None else None
        if player is None or track is None:
            await interaction.response.send_message(
                "Nothing is playing.", ephemeral=True
            )
            return
        embed = now_playing_embed(track, autoplayed=False)
        if player.is_paused:
            embed.title = "Paused"
        n = len(player.queue)
        embed.add_field(name="Up next", value=f"{n} track{'' if n == 1 else 's'}")
        embed.add_field(name="Autoplay", value="on" if player.autoplay else "off")
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="upnext", description="Show the queue")
    @app_commands.guild_only()
    async def upnext_cmd(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        player = self.players.peek(interaction.guild.id)
        queue = list(player.queue) if player is not None else []
        enabled = player.autoplay if player is not None else self.settings.autoplay
        autoplay = "on" if enabled else "off"
        if player is None or not queue:
            await interaction.response.send_message(
                f"The queue is empty. Autoplay is {autoplay}.", ephemeral=True
            )
            return
        embed = tracks_embed(
            f"Up next ({len(queue)})",
            queue,
            UPNEXT_SHOWN,
            footer=f"Autoplay: {autoplay}",
        )
        if player.current is not None:
            embed.add_field(
                name="Now playing",
                value=clip(player.current.display, 1024),
                inline=False,
            )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="shuffle", description="Shuffle the queue")
    @app_commands.guild_only()
    async def shuffle_cmd(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        player = self.players.peek(interaction.guild.id)
        if player is None or len(player.queue) < 2:
            await interaction.response.send_message(
                "Not enough queued to shuffle.", ephemeral=True
            )
            return
        player.shuffle()
        await interaction.response.send_message(
            f"🔀 Shuffled {len(player.queue)} tracks."
        )

    @app_commands.command(
        name="autoplay", description="Turn autoplay on or off (toggles if omitted)"
    )
    @app_commands.describe(
        enabled="Keep playing recommendations when the queue runs out"
    )
    @app_commands.guild_only()
    async def autoplay_cmd(
        self, interaction: discord.Interaction, enabled: bool | None = None
    ) -> None:
        assert interaction.guild is not None
        player = self.players.get(interaction.guild)
        player.autoplay = (not player.autoplay) if enabled is None else enabled
        await interaction.response.send_message(
            f"Autoplay is now **{'on' if player.autoplay else 'off'}**."
        )

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        log.debug("app command error in %s", interaction.command, exc_info=error)
        await send_error(interaction, describe_error(error))

    # ------------------------------------------------------------ @mentions

    def _mention_ids(self, guild: discord.Guild) -> set[int]:
        ids = {self.bot.user.id} if self.bot.user else set()
        role = guild.self_role
        if role is not None:
            ids.add(role.id)
        return ids

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or self.bot.user is None:
            return
        ids = self._mention_ids(message.guild)
        # Explicit mentions only: a reply that pings the bot isn't a request.
        if not mentions_any(message.content, ids):
            return
        cmd = parse_mention(strip_mentions(message.content, ids))
        try:
            await self._handle_mention(message, cmd)
        except Exception as e:  # noqa: BLE001 - report everything to the user
            try:
                await message.reply(f"⚠️ {describe_error(e)}", mention_author=False)
            except discord.HTTPException:
                pass

    async def _handle_mention(
        self, message: discord.Message, cmd: MentionCommand
    ) -> None:
        guild = message.guild
        assert guild is not None
        if cmd.kind == "help":
            await message.reply(HELP_TEXT, mention_author=False)
            return
        if cmd.kind == "control":
            await message.reply(
                await self.control(guild, cmd.arg), mention_author=False
            )
            return
        if cmd.kind in ("play", "queue") and voice_channel_of(message.author) is None:
            await message.reply("Join a voice channel first.", mention_author=False)
            return

        reply = await message.reply(
            f"🔎 Searching for **{clip(cmd.arg, 200)}**…", mention_author=False
        )

        async def edit(text: str) -> None:
            await reply.edit(content=text)

        try:
            async with message.channel.typing():
                if cmd.kind == "search":
                    outcome = await self.search(cmd.arg, edit)
                    if not outcome.tracks:
                        await reply.edit(
                            content=f"No matches for **{clip(cmd.arg, 200)}**."
                        )
                        return
                    title, footer = search_heading(cmd.arg, outcome)
                    view = SearchView(
                        self, message.author.id, title, outcome.tracks, footer
                    )
                    await reply.edit(content=None, embed=view.embed(), view=view)
                    view.message = reply
                    return
                error, embed = await self.search_and_start(
                    guild,
                    message.author,  # type: ignore[arg-type]
                    cmd.arg,
                    cmd.kind,  # type: ignore[arg-type]
                    edit,
                    message.channel,
                )
                await reply.edit(content=error, embed=embed)
        except Exception as e:  # noqa: BLE001
            await reply.edit(content=f"⚠️ {describe_error(e)}", embed=None, view=None)

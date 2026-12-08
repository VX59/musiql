"""Entry point: `musiql-discord`."""

import logging

import aiohttp
import discord
from discord.ext import commands

from discord_bot.api_client import MusiqlClient
from discord_bot.cogs.music import Music
from discord_bot.config import BotSettings, get_bot_settings
from discord_bot.player import PlayerManager

log = logging.getLogger(__name__)


class MusiqlBot(commands.Bot):
    """Holds the shared MusiqlClient and PlayerManager for the cogs."""

    def __init__(self, settings: BotSettings):
        intents = discord.Intents.default()
        intents.voice_states = True
        # No message_content intent: the bot reads messages that @mention it,
        # which Discord delivers with content regardless.
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.settings = settings
        self.musiql = MusiqlClient(
            settings.musiql_api_url,
            settings.musiql_username,
            settings.musiql_password.get_secret_value(),
            nl_timeout_s=settings.nl_timeout_s,
        )
        self.players: PlayerManager | None = None

    async def setup_hook(self) -> None:
        try:
            await self.musiql.start()
        except (aiohttp.ClientError, OSError) as e:
            # Unreachable API: keep going, the client logs in on first use.
            # Bad credentials (MusiqlAPIError) still fail startup loudly.
            log.warning("musiql API unreachable at startup (%s); will retry", e)
        music = Music(self)
        self.players = PlayerManager(
            self.musiql, self.settings, on_now_playing=music.on_now_playing
        )
        await self.add_cog(music)

        if self.settings.discord_guild_id:
            guild = discord.Object(id=self.settings.discord_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d commands to guild %s", len(synced), guild.id)
        else:
            synced = await self.tree.sync()
            log.info("Synced %d commands globally", len(synced))

    async def on_message(self, message: discord.Message) -> None:
        # No prefix commands: the Music cog's listener handles @mentions.
        # (The default would run process_commands and log CommandNotFound
        # for every mention.)
        return

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        # Disconnected by someone else (or the channel was deleted): drop the
        # guild's player so its queue and play loop don't linger.
        if (
            self.user is not None
            and member.id == self.user.id
            and before.channel is not None
            and after.channel is None
            and self.players is not None
        ):
            log.info("guild %s: voice disconnected; removing player", member.guild.id)
            await self.players.remove(member.guild.id)

    async def close(self) -> None:
        try:
            if self.players is not None:
                await self.players.close()
        finally:
            try:
                await self.musiql.close()
            finally:
                await super().close()


def main() -> None:
    discord.utils.setup_logging()
    settings = get_bot_settings()
    bot = MusiqlBot(settings)
    bot.run(settings.discord_bot_token.get_secret_value())


if __name__ == "__main__":
    main()

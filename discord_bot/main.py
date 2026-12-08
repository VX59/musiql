"""Entry point: `musiql-discord`."""

import discord
from discord.ext import commands

from discord_bot.api_client import MusiqlClient
from discord_bot.config import BotSettings, get_bot_settings
from discord_bot.player import PlayerManager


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
        raise NotImplementedError  # commands node: start client, players, load cog, sync

    async def close(self) -> None:
        raise NotImplementedError  # commands node


def main() -> None:
    settings = get_bot_settings()
    bot = MusiqlBot(settings)
    bot.run(settings.discord_bot_token.get_secret_value())


if __name__ == "__main__":
    main()

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class BotSettings(BaseSettings):
    """Bot configuration, from the environment (and `.env` when present)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Discord Developer Portal -> Bot -> Token.
    discord_bot_token: SecretStr
    # Base URL of the musiql API, e.g. http://musiql.musiql.svc:8000 in k3s.
    musiql_api_url: str
    # The musiql account the bot acts as: its library, history and GraphAMP model.
    musiql_username: str
    musiql_password: SecretStr

    # Sync slash commands to this guild only (instant), instead of globally
    # (which can take up to an hour to appear).
    discord_guild_id: int | None = None
    # Tracks listed per /search result.
    search_results_shown: int = 10
    # Give up on a natural-language search after this many seconds.
    nl_timeout_s: float = 120.0
    # When the queue runs out, keep playing GraphAMP recommendations.
    autoplay: bool = True
    # Leave the voice channel after this long with nothing playing.
    idle_disconnect_s: float = 300.0


@lru_cache
def get_bot_settings() -> BotSettings:
    return BotSettings()

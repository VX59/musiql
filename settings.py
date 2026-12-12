from functools import lru_cache

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    db_user: str
    db_name: str
    db_port: str
    db_password: str
    db_domain: str
    musiql_api_url: str
    jwt_secret_key: str

    aws_region: str = "garage"
    aws_access_key_id: str
    aws_secret_access_key: str
    aws_endpoint_url: str
    aws_public_endpoint_url: str | None = None
    s3_bucket: str = "musiql"

    spotify_client_id: str
    spotify_client_secret: str

    # Only the API's NL search and the tagger use the LLM; other services (e.g.
    # the scraper) can run without it. Read it through require_llm_api_url().
    llm_api_url: str | None = None
    llm_model: str = "qwen3-4b"

    tagger_poll_seconds: int = 30

    nl_search_enabled: bool = True
    exact_search_limit: int = 100
    # Tracks per page of a deterministic search (/library, /history, exact).
    search_page_size: int = 100
    like_limit: int = 25
    nl_search_concurrency: int = 1
    nl_search_max_steps: int = 10
    nl_search_timeout_s: float = 150
    nl_search_max_songs: int = 10
    nl_search_tool_row_limit: int = 15
    # llama-server's -c, and the generation cap per model call. Old tool results
    # are trimmed so prompt + generation fits (nl_search/agent.py).
    llm_context_tokens: int = 8192
    llm_max_tokens: int = 512
    nl_search_queue_max: int = 20

    env: str

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = False
        extra = "ignore"

    def require_llm_api_url(self) -> str:
        if not self.llm_api_url:
            raise RuntimeError(
                "LLM_API_URL is not set; it is required for NL search and tagging"
            )
        return self.llm_api_url


@lru_cache
def get_settings() -> Settings:
    return Settings()

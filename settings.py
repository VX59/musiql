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

    llm_api_url: str

    env: str

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = False


@lru_cache
def get_settings() -> Settings:
    return Settings()

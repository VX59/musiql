import json
import os
from functools import lru_cache

import boto3
from botocore.config import Config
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

    env: str

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = False


def get_secret():
    secret_arn = os.getenv("SECRET_ARN", "musiql/db-credentials")
    region_name = "us-east-2"

    try:
        session = boto3.session.Session()
        client = session.client(
            service_name="secretsmanager",
            region_name=region_name,
            config=Config(read_timeout=5, connect_timeout=5),
        )

        resp = client.get_secret_value(SecretId=secret_arn)
        secret = json.loads(resp["SecretString"])
        print("DEBUG: secret loaded:", secret)
        return secret
    except Exception as e:
        print("ERROR fetching secret:", e)
        return None


@lru_cache
def get_settings() -> Settings:
    return Settings()

import os
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import HTTPException
from loguru import logger

from settings import get_settings


class S3:
    def __init__(self):
        self.settings = get_settings()
        self.bucket = self.settings.s3_bucket
        self.s3_client = self._make_client(self.settings.aws_endpoint_url)
        self.presign_client = (
            self._make_client(self.settings.aws_public_endpoint_url)
            if self.settings.aws_public_endpoint_url
            else self.s3_client
        )
        self.chunk_size = 5 * 1024 * 1024

    def _make_client(self, endpoint_url: str):
        return boto3.client(
            "s3",
            region_name=self.settings.aws_region,
            endpoint_url=endpoint_url,
            aws_access_key_id=self.settings.aws_access_key_id,
            aws_secret_access_key=self.settings.aws_secret_access_key,
            config=Config(s3={"addressing_style": "path"}, signature_version="s3v4"),
        )

    def object_exists(self, object_key: str) -> bool:
        try:
            self.s3_client.head_object(Bucket=self.bucket, Key=object_key)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "404":
                return False
            raise

    def list_objects(
        self, prefix: str = "musiql_dump", max_keys: int = 100
    ) -> list[str]:
        try:
            logger.info(f"bucket {self.bucket} and prefix {prefix}")
            response = self.s3_client.list_objects_v2(
                Bucket=self.bucket, Prefix=prefix, MaxKeys=max_keys
            )
            return [obj["Key"] for obj in response.get("Contents", [])]
        except ClientError as e:
            logger.exception(f"Error listing objects: {e}")
            return []

    def pull_obj_stream(self, object_key: str):
        try:
            response = self.s3_client.get_object(Bucket=self.bucket, Key=object_key)
            file_stream = response["Body"]
            return file_stream
        except ClientError as e:
            error_code = e.response["Error"]["Code"]
            if error_code == "NoSuchKey":
                raise KeyError(f"Object not found: {object_key}")
            else:
                logger.exception(f"S3 error: {e}")
                raise RuntimeError(f"failed to fetch from S3: {e!s}")

    def put_object(self, data, key):
        self.s3_client.put_object(Bucket=self.bucket, Key=key, Body=data)

    def get_presigned_url(self, key: str, expires: int = 3600) -> str:
        try:
            return self.presign_client.generate_presigned_url(
                ClientMethod="get_object",
                Params={"Bucket": self.bucket, "Key": key},
                ExpiresIn=expires,
            )
        except Exception as e:
            raise HTTPException(status_code=404, detail=f"object {key} not found, {e}")

    def delete_object(self, key):
        self.s3_client.delete_object(Bucket=self.bucket, Key=key)

    def commit_multipart_upload(self, key, upload_id, parts, obj_path):
        self.s3_client.complete_multipart_upload(
            Bucket=self.bucket,
            Key=key,
            UploadId=upload_id,
            MultipartUpload={"Parts": parts},
        )
        os.remove(obj_path)

    def upload_object_from_path(self, obj_path, key):
        mpu = self.s3_client.create_multipart_upload(Bucket=self.bucket, Key=key)

        upload_id = mpu["UploadId"]

        parts = []
        part_number = 1

        with open(obj_path, "rb") as reader:
            try:
                while chunk := reader.read(self.chunk_size):
                    part = self.s3_client.upload_part(
                        Bucket=self.bucket,
                        Key=key,
                        PartNumber=part_number,
                        UploadId=upload_id,
                        Body=chunk,
                    )

                    parts.append({"PartNumber": part_number, "ETag": part["ETag"]})

                    part_number += 1

                return upload_id, parts
            except Exception as e:
                # Abort on failure
                self.s3_client.abort_multipart_upload(
                    Bucket=self.bucket, Key=key, UploadId=upload_id
                )
                raise e


@lru_cache
def get_S3() -> S3:
    return S3()

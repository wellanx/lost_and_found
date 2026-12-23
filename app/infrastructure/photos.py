"""закрытый s3 без публичных ссылок. сетевой клиент работает вне цикла событий."""

import asyncio
import re
from hashlib import sha256
from urllib.parse import urlsplit

import boto3  # type: ignore[import-untyped]
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]

from app.core.settings import Settings
from app.domain.photos import MAX_FILE, Photo

STORAGE_ERRORS = (BotoCoreError, ClientError, OSError, ValueError)


class S3:
    def __init__(self, settings: Settings):
        url = urlsplit(settings.s3_endpoint)
        if (
            (
                url.scheme != "https"
                and not (url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1"))
            )
            or not url.hostname
            or url.username
            or url.query
            or url.fragment
        ):
            raise ValueError("для s3 нужен https или локальный адрес")
        if (
            not settings.s3_access_key
            or not settings.s3_secret_key
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", settings.s3_bucket)
        ):
            raise ValueError("проверь имя хранилища и ключи s3")
        self.bucket = settings.s3_bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key.get_secret_value(),
            aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=3,
                read_timeout=8,
                retries={"total_max_attempts": 2},
                proxies={},
                request_checksum_calculation="when_required",
            ),
        )

    @staticmethod
    def path(key: str, thumb: bool) -> str:
        if not re.fullmatch("[a-f0-9]{32}", key):
            raise ValueError("неверный ключ фото")
        return f"photos/{key}/{'thumb' if thumb else 'full'}.jpg"

    async def put(self, key: str, photo: Photo) -> None:
        for thumb, data in ((False, photo.full), (True, photo.thumb)):
            await asyncio.to_thread(
                self.client.put_object,
                Bucket=self.bucket,
                Key=self.path(key, thumb),
                Body=data,
                ContentType="image/jpeg",
                CacheControl="private, no-store",
            )

    def _read(self, key: str, thumb: bool) -> bytes:
        stream = self.client.get_object(Bucket=self.bucket, Key=self.path(key, thumb))["Body"]
        try:
            return bytes(stream.read(MAX_FILE + 1))
        finally:
            stream.close()

    async def get(self, key: str, thumb: bool, digest: str) -> bytes:
        data = await asyncio.to_thread(self._read, key, thumb)
        if len(data) > MAX_FILE or sha256(data).hexdigest() != digest:
            raise ValueError("файл изменился")
        return data

    async def delete(self, key: str) -> None:
        for thumb in (True, False):
            await asyncio.to_thread(
                self.client.delete_object, Bucket=self.bucket, Key=self.path(key, thumb)
            )

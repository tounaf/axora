"""FileStore port — blob storage for attachments (AX-15).

Two implementations, same contract:
- `LocalFileStore` : filesystem under the project workspace (dev/UAT,
  zero infra, backup = rsync).
- `S3FileStore`    : any S3-compatible bucket (AWS S3, MinIO, Wasabi,
  Backblaze B2, Scaleway) — PREPROD/PROD multi-instance.

Keys are opaque `org/project/file_id` paths — never derived from the
client-supplied filename (no traversal, no guessing).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Protocol

logger = logging.getLogger("axora.files")


class FileStore(Protocol):
    async def put(self, key: str, data: bytes, content_type: str) -> None: ...
    async def get(self, key: str) -> bytes | None: ...
    async def delete(self, key: str) -> None: ...


class LocalFileStore:
    """Filesystem-backed store rooted at a per-project directory."""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def _path(self, key: str) -> Path:
        # Defense in depth: keys are generated server-side, but never
        # trust a path that could escape the root.
        p = (self._root / key).resolve()
        if not str(p).startswith(str(self._root.resolve())):
            raise ValueError("Invalid storage key")
        return p

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    async def get(self, key: str) -> bytes | None:
        p = self._path(key)
        return p.read_bytes() if p.is_file() else None

    async def delete(self, key: str) -> None:
        p = self._path(key)
        try:
            p.unlink()
        except FileNotFoundError:
            pass


class S3FileStore:
    """S3-compatible object store (boto3, lazy client).

    Settings: FILE_S3_BUCKET, FILE_S3_ENDPOINT (optional, MinIO…),
    FILE_S3_ACCESS_KEY, FILE_S3_SECRET_KEY, FILE_S3_REGION.
    """

    def __init__(self, bucket: str, endpoint: str | None = None,
                 access_key: str | None = None, secret_key: str | None = None,
                 region: str = "us-east-1") -> None:
        self._bucket = bucket
        self._endpoint = endpoint
        self._access_key = access_key
        self._secret_key = secret_key
        self._region = region
        self._client = None

    def _get_client(self):
        if self._client is None:
            import boto3
            self._client = boto3.client(
                "s3",
                endpoint_url=self._endpoint or None,
                aws_access_key_id=self._access_key or None,
                aws_secret_access_key=self._secret_key or None,
                region_name=self._region,
            )
        return self._client

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        import asyncio
        client = self._get_client()
        await asyncio.to_thread(
            client.put_object, Bucket=self._bucket, Key=key,
            Body=data, ContentType=content_type,
        )

    async def get(self, key: str) -> bytes | None:
        import asyncio
        client = self._get_client()
        try:
            resp = await asyncio.to_thread(
                client.get_object, Bucket=self._bucket, Key=key)
            return await asyncio.to_thread(resp["Body"].read)
        except client.exceptions.NoSuchKey:
            return None

    async def delete(self, key: str) -> None:
        import asyncio
        client = self._get_client()
        await asyncio.to_thread(
            client.delete_object, Bucket=self._bucket, Key=key)

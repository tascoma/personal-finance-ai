"""Private file storage in Supabase, through its S3-compatible API.

Uploaded documents are stored under `{period_id}/{document_id}{ext}`. Keys are per
document, not content hashes, so the same statement uploaded twice stays two files.
"""

import uuid
from functools import lru_cache

import httpx2
from pydantic_ai_harness.media import S3MediaStore

from app.core.config import get_settings

# Shared to reuse connections; closed at shutdown. The default 5 seconds is too short
# for a 20 MB file.
client = httpx2.AsyncClient(timeout=60)


class StorageNotConfigured(Exception):
    """A setting that file storage needs is missing."""


def document_key(period_id: uuid.UUID, document_id: uuid.UUID, extension: str) -> str:
    return f"{period_id}/{document_id}{extension.lower()}"


class FileStore(S3MediaStore):
    """S3MediaStore's signed requests, addressed by our own keys instead of hashes."""

    def _path(self, key: str) -> str:
        return f"/{self._bucket}/{key}"

    async def write(self, key: str, data: bytes, content_type: str | None = None) -> None:
        response = await self._request("PUT", self._path(key), body=data, content_type=content_type)
        if response.status_code // 100 != 2:
            raise RuntimeError(f"Storage PUT failed for {key}: {response.status_code} {response.text[:200]}")

    async def read(self, key: str) -> bytes:
        response = await self._request("GET", self._path(key))
        if response.status_code in (400, 404):  # Supabase answers 400 for a missing key
            raise FileNotFoundError(key)
        if response.status_code // 100 != 2:
            raise RuntimeError(f"Storage GET failed for {key}: {response.status_code} {response.text[:200]}")
        return response.content

    async def remove(self, key: str) -> None:
        """Delete a file. Deleting one that is already gone is fine."""
        response = await self._request("DELETE", self._path(key))
        if response.status_code // 100 != 2 and response.status_code != 404:
            raise RuntimeError(f"Storage DELETE failed for {key}: {response.status_code} {response.text[:200]}")


@lru_cache
def get_store() -> FileStore:
    """The documents bucket. Tests replace this with an in-memory fake."""
    settings = get_settings()
    required = {
        "SUPABASE_URL": settings.supabase_url,
        "STORAGE_REGION": settings.storage_region,
        "STORAGE_ACCESS_KEY_ID": settings.storage_access_key_id,
        "STORAGE_SECRET_ACCESS_KEY": settings.storage_secret_access_key,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise StorageNotConfigured(f"Not set: {', '.join(missing)}")
    return FileStore(
        # The store drops the path from its endpoint, and Supabase's S3 API lives under
        # /storage/v1/s3, so that path goes in front of the bucket name instead.
        bucket=f"storage/v1/s3/{settings.storage_bucket}",
        endpoint=settings.supabase_url,
        region=settings.storage_region,
        access_key_id=settings.storage_access_key_id.get_secret_value(),
        secret_access_key=settings.storage_secret_access_key.get_secret_value(),
        client=client,
    )


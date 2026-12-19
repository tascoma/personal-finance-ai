"""Check that file storage works: `uv run python -m scripts.check_storage`.

Saves one small file in the bucket, reads it back, checks that it isn't public, and deletes it.
"""

import asyncio
import os
import sys
import uuid

import httpx2

from app.core.config import get_settings
from app.services.storage import StorageNotConfigured, client, get_store


async def main() -> None:
    settings = get_settings()
    try:
        store = get_store()
    except StorageNotConfigured as exc:
        sys.exit(f"{exc} (add it to backend/.env)")

    key = f"check-storage/{uuid.uuid4()}.bin"
    data = os.urandom(1024)
    await store.write(key, data, "application/octet-stream")
    print(f"saved to {settings.supabase_url} bucket {settings.storage_bucket!r}")
    try:
        if await store.read(key) != data:
            sys.exit("FAILED: the file came back different")
        print("read back, identical")

        public = await httpx2.AsyncClient().get(
            f"{settings.supabase_url.rstrip('/')}/storage/v1/object/public/{settings.storage_bucket}/{key}"
        )
        if public.is_success:
            sys.exit(f"FAILED: the bucket {settings.storage_bucket!r} is public. Make it private.")
        print("not public")
    finally:
        await store.remove(key)
    try:
        await store.read(key)
        sys.exit("FAILED: the file is still there after deleting it")
    except FileNotFoundError:
        pass
    print("deleted\nStorage works.")
    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())

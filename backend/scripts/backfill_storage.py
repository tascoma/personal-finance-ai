"""Copy uploaded files from backend/uploads/ into the storage bucket (one off).

    uv run python -m scripts.backfill_storage --target stage --dry-run
    uv run python -m scripts.backfill_storage --target stage

`--target` picks the database and bucket from backend/.env:
- local: DATABASE_URL, and the staging bucket (SUPABASE_URL, STORAGE_*)
- stage: STAGE_DATABASE_URL, and the staging bucket
- prod:  PROD_DATABASE_URL, PROD_SUPABASE_URL and PROD_STORAGE_*

Each document without a `storage_key` is matched to
`backend/uploads/<period_id>/<file name from file_path>`. Found files are uploaded and
the row gets its `storage_key`. Rows with no file are listed and keep a NULL key, so
they're never sent for parsing again. Safe to run twice: rows that have a key are skipped.
"""

import argparse
import asyncio
import mimetypes
import os
from pathlib import Path

from dotenv import dotenv_values

BACKEND = Path(__file__).resolve().parents[1]
UPLOADS = BACKEND / "uploads"
STORAGE_VARS = [
    "SUPABASE_URL",
    "STORAGE_BUCKET",
    "STORAGE_REGION",
    "STORAGE_ACCESS_KEY_ID",
    "STORAGE_SECRET_ACCESS_KEY",
]


def use_target(target: str) -> None:
    """Point the app's settings at the target's database and bucket, before they load."""
    env = dotenv_values(BACKEND / ".env")
    prefix = {"local": "", "stage": "STAGE_", "prod": "PROD_"}[target]
    url = env.get(f"{prefix}DATABASE_URL")
    if not url:
        raise SystemExit(f"{prefix}DATABASE_URL is not set in backend/.env")
    os.environ["DATABASE_URL"] = url
    storage_prefix = "PROD_" if target == "prod" else ""
    for name in STORAGE_VARS:
        value = env.get(f"{storage_prefix}{name}")
        if not value:
            raise SystemExit(f"{storage_prefix}{name} is not set in backend/.env")
        os.environ[name] = value


async def main(dry_run: bool) -> None:
    from sqlalchemy import select

    from app.core.config import get_settings
    from app.databases.session import SessionLocal, engine
    from app.models.document import Document
    from app.services.storage import client, document_key, get_store

    settings = get_settings()
    print(f"bucket {settings.storage_bucket!r} at {settings.supabase_url}")
    store = get_store()
    uploaded: list[str] = []
    missing: list[str] = []
    async with SessionLocal() as db:
        documents = await db.scalars(
            select(Document)
            .where(Document.storage_key.is_(None), Document.document_type != "manual")
            .order_by(Document.created_at)
        )
        for doc in documents:
            label = f"{doc.document_id}  {doc.document_type:<18} {doc.file_name}"
            local = UPLOADS / str(doc.period_id) / Path(doc.file_path or doc.file_name).name
            if not local.is_file():
                missing.append(label)
                continue
            key = document_key(doc.period_id, doc.document_id, Path(doc.file_name).suffix)
            if not dry_run:
                content_type = mimetypes.guess_type(doc.file_name)[0]
                await store.write(key, local.read_bytes(), content_type)
                doc.storage_key = key
                await db.commit()
            uploaded.append(f"{label}  -> {key}")
    await client.aclose()
    await engine.dispose()

    verb = "would upload" if dry_run else "uploaded"
    print(f"\n{verb} {len(uploaded)}:")
    print("\n".join(f"  {line}" for line in uploaded) or "  (none)")
    print(f"\nmissing {len(missing)} (no file in backend/uploads/, storage_key stays NULL):")
    print("\n".join(f"  {line}" for line in missing) or "  (none)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target", choices=["local", "stage", "prod"], required=True)
    parser.add_argument("--dry-run", action="store_true", help="report only; change nothing")
    args = parser.parse_args()
    use_target(args.target)
    asyncio.run(main(args.dry_run))

# Document storage

**Status:** done. Code merged in PRs #47 and #49 and deployed to staging and prod (both at `5b306173bd77`); both are backfilled, and `backend/uploads/` and `documents.file_path` are removed. Checked on staging 2026-12-19.

## Goal

Uploaded statements, paystubs and spreadsheets are kept in a private Supabase Storage bucket, not on the server's disk. `backend/uploads/` is retired.

## Why now

Render's disk is wiped on every deploy. All 42 documents in prod point at `/app/backend/uploads/...`, a path inside the old Docker container, so their files are probably gone already. A document whose file is gone can't be parsed again or downloaded.

## Decisions

- **One private bucket per project**, under `{period_id}/{document_id}{ext}`. The name is the `STORAGE_BUCKET` setting (default `documents`; both projects use `workflow-files`). Only the backend reaches it, with the project's S3 access keys. Same settings as webapp: `STORAGE_BUCKET`, `STORAGE_REGION`, `STORAGE_ACCESS_KEY_ID`, `STORAGE_SECRET_ACCESS_KEY`, plus `SUPABASE_URL`.
- **Built on webapp's client:** `services/storage.py` has `FileStore`, a subclass of pydantic-ai-harness's `S3MediaStore` that reuses its signed requests, with one shared `httpx2` client closed at shutdown. The bucket path is `storage/v1/s3/<bucket>` (webapp pitfall: the store drops the endpoint's path).
- **Keys are per document, not content hashes.** webapp uses content-addressed URIs, so it needs per-chat folders. Here the same statement uploaded twice must stay two documents, so the key is the document's id. `S3MediaStore`'s own `put`/`get` only take hashes, so `FileStore` adds `write`, `read` and `remove` by key.
- **A new nullable `storage_key` column; `file_path` stays for now, nullable.** Renaming the column would lose the old paths the backfill matches on. `file_path` is dropped with `backend/uploads/` in step 5. `manual` documents have no file (`NULL`).
- **The 28 lost files are not uploaded again** (decided 2026-12-19). The originals are in OneDrive; one is uploaded again only if its document needs parsing again. Their rows keep a `NULL` `storage_key`.
- **A document without a file can't be parsed:** `read_file` raises a `ParseError` asking for the file to be uploaded again.
- **The readers take bytes.** `file_readers.py` changes from `Path` to `bytes` (`pdfplumber` and `openpyxl` read from `BytesIO`). `orchestrate.py` and `parse.py` download the file once per document.
- **Deleting a document or a period deletes its files**, after the database commit succeeds. A file left behind is a leak; a row whose file was deleted first is broken.
- **Tests never touch the bucket:** an autouse `FakeStorage` fixture in `conftest.py`, as in webapp.
- **The 20 MB upload limit stays.** Render starter has 512 MB of memory, and webapp's server reached about 590 MB with 10 MB of files in one chat, so its limit dropped to 5 MB. Here a file is read once for parsing, not resent on every turn, but watch memory on the first large PDF.

## Steps

1. [x] **Supabase (by hand):** a private bucket and S3 access keys in each project (keys in `backend/.env`; local uses the staging bucket).
2. [x] **Check:** `uv run python -m scripts.check_storage` saves, reads back, checks privacy and deletes a test file. Passed on staging 2026-12-19.
3. [x] **Backend:** `services/storage.py`, settings, the `storage_key` migration, upload, read and delete through the store, and `FakeStore` tests. No download endpoint yet: neither client needs one.
4. [x] **Backfill (one off):** done on staging and prod 2026-12-19, after prod's deploy of `4a9ad57` migrated it to head. Each: 14 uploaded and checked against `storage.objects`, 28 missing; a second run uploads nothing. `uv run python -m scripts.backfill_storage --target stage --dry-run` matches each `documents` row to `backend/uploads/<period_id>/<file name>`, uploads it, and sets `storage_key`. Rows with no file are listed and keep a `NULL` key. Run it on stage, then prod (`--target prod`). The local dry run found 14 of 42 files; the other 28 (May to November, uploaded on the Docker server) are gone and need uploading again from the originals.
5. [x] **Retire `backend/uploads/`:** `.gitkeep` and `scripts/backfill_storage.py` removed, the folder ignored, and `documents.file_path` dropped in migration `5b306173bd77`. (`UPLOAD_ROOT` is already gone.) On prod, deploy promptly after the pre-deploy migration: the old code still selects `file_path`.
6. [x] Render: the storage variables are on both backends (set when the services were created). Both projects' bucket is `workflow-files` (checked 2026-12-19); Render hides values, so confirm `STORAGE_BUCKET=workflow-files` on each backend in the dashboard.

## Done when

- A file uploaded on staging survives a redeploy, and parsing it works. Checked in part on 2026-12-19: a paystub uploaded to the bucket and parsed (30 transactions), and parsed again after uploading once more after a redeploy. Parsing a file uploaded before a redeploy was not tried; we called it good, since the backend reads only from the bucket.
- Deleting a document or a period removes its files from the bucket. Checked on staging 2026-12-19: two deleted paystubs left no object in `storage.objects`.
- Prod's backfill report lists every document as either uploaded or missing.
- Nothing in the code refers to `uploads/`.

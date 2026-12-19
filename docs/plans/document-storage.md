# Document storage

**Status:** planned. Needs [environments](environments.md) first.

## Goal

Uploaded statements, paystubs and spreadsheets are kept in a private Supabase Storage bucket, not on the server's disk. `backend/uploads/` is retired.

## Why now

Render's disk is wiped on every deploy. All 42 documents in prod point at `/app/backend/uploads/...`, a path inside the old Docker container, so their files are probably gone already. A document whose file is gone can't be parsed again or downloaded.

## Decisions

- **One private bucket per project**, named `documents`, under `{period_id}/{document_id}{ext}`. Only the backend reaches it, with the project's S3 access keys. Same settings as webapp: `STORAGE_BUCKET`, `STORAGE_REGION`, `STORAGE_ACCESS_KEY_ID`, `STORAGE_SECRET_ACCESS_KEY`, plus `SUPABASE_URL`.
- **Same client as webapp:** `services/storage.py` with `FileStore`, which is pydantic-ai-harness's `S3MediaStore` plus `delete`, using one shared `httpx` client that is closed at shutdown. The bucket path is `storage/v1/s3/<bucket>` (webapp pitfall: the store drops the endpoint's path).
- **Keys are per document, not content hashes.** webapp uses content-addressed URIs, so it needs per-chat folders. Here the same statement uploaded twice must stay two documents, so the key is the document's id.
- **`documents.file_path` becomes `storage_key`**, through a migration that renames the column. `manual` documents keep no file (`NULL`).
- **The readers take bytes.** `file_readers.py` changes from `Path` to `bytes` (`pdfplumber` and `openpyxl` read from `BytesIO`). `orchestrate.py` and `parse.py` download the file once per document.
- **Deleting a document or a period deletes its files**, after the database commit succeeds. A file left behind is a leak; a row whose file was deleted first is broken.
- **Tests never touch the bucket:** an autouse `FakeStorage` fixture in `conftest.py`, as in webapp.
- **The 20 MB upload limit stays.** Render starter has 512 MB of memory, and webapp's server reached about 590 MB with 10 MB of files in one chat, so its limit dropped to 5 MB. Here a file is read once for parsing, not resent on every turn, but watch memory on the first large PDF.

## Steps

1. [ ] **Supabase (by hand), staging first:** create the private `documents` bucket and S3 access keys in each project. Local uses the staging bucket.
2. [ ] **Check:** `scripts/check_storage.py` uploads, reads and deletes a test file, as in webapp.
3. [ ] **Backend:** `services/storage.py`, settings, the column migration, upload, read and delete through the store, and `FakeStorage` tests. Add `GET /api/documents/{id}/file` if the web app or iOS needs downloads.
4. [ ] **Backfill (one off):** `scripts/backfill_storage.py --dry-run` matches each `documents` row to a file under `backend/uploads/<period_id>/<file_name>`, uploads it, and sets `storage_key`. Rows with no file are listed and their `storage_key` stays `NULL`, so they're never sent for parsing again. Run it on staging, then prod.
5. [ ] **Retire `backend/uploads/`:** after the prod backfill is checked, delete the folder and add it to `.gitignore`. `UPLOAD_ROOT` goes away.
6. [ ] Render: add the four storage variables to both backends. Release the backend first.

## Done when

- A file uploaded on staging survives a redeploy, and parsing it works.
- Deleting a document or a period removes its files from the bucket.
- Prod's backfill report lists every document as either uploaded or missing.
- Nothing in the code refers to `uploads/`.

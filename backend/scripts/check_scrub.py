"""Check what personal text survives the scrubber.

    uv run python -m scripts.check_scrub [--storage] [--context] [PATH ...]

Runs real documents through `scrub.for_llm` the way each LLM boundary does:
- PDFs: the whole text, as a document (extractors, router peek).
- CSV/XLSX: every row rendered as a document (router peek, schema mapper), and
  each description cell as a description (classifier, reconciliation tools).
- Filenames, as descriptions (router digest).

It then lists what survived that could be personal: runs of name-shaped words
and runs of 6+ digits. Each candidate is shown once, with how many times and in
how many files it appeared. Merchants, payroll labels and institutions are
expected on the list; a person's name or an account number is not.

Sources: files or folders given as PATH, and with --storage every stored
document in the staging project (STAGE_DATABASE_URL and the storage keys in
backend/.env). Keep terms are the account names in the local database.

Prints to the terminal only. Nothing is written or sent. The output holds what
the scrubber missed, so treat it as private.
"""

import argparse
import asyncio
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.databases.session import SessionLocal, async_database_url
from app.models.account import Account
from app.services import scrub
from app.services.file_readers import (
    ParseError,
    extract_csv_rows,
    extract_pdf_text,
    extract_xlsx_rows,
)
from app.services.scrub import redact_columns
from app.services.statement_mapper import _resolve_columns

EXTENSIONS = (".pdf", ".csv", ".xlsx")

# Two or more capitalised words ("Jane Doe", "Jane Q. Doe"). Merchants in
# all caps don't match, which keeps the list readable; all-caps names are
# caught by the short-line rule below.
_TITLE_RUN = re.compile(r"\b[A-Z][a-z][A-Za-z'\-]*(?:[ \t]+(?:[A-Z]\.?|[A-Z][a-z][A-Za-z'\-]*)){1,3}\b")
# All caps at the start of a line, the shape of a name in an address block:
# "JANE Q DOE", "JANE Q DOE JR. Deposit Date:", or glued as "JANEQDOE".
_CAPS_START = re.compile(r"^[ \t]*([A-Z]{2,}(?:[ \t]+[A-Z][A-Z'\-]*\.?(?![a-z])){1,4}|[A-Z]{6,}(?![a-z]))", re.M)
# 6+ digits, spaces or dashes allowed between them, not part of an amount.
_DIGITS = re.compile(r"(?<![\d.,$])\d(?:[ \-]?\d){5,}(?![\d]|[.,]\d)")
_DATE = re.compile(r"^\d{1,4}[-/]\d{1,2}[-/]\d{1,4}$")
_HEADER_LABEL = re.compile(r"(?:^|, )[^=,\n]+=")
_PLACEHOLDER = re.compile(r"\[[A-Z ,]+(?: ••\d{4}| ••••)?\]|••(?:\d{4}|••)")


def candidates(scrubbed: str, *, documents: bool) -> list[tuple[str, str]]:
    """(candidate, its line) for everything that survived and could be personal."""
    found = []
    for line in scrubbed.splitlines():
        # Drop placeholders and the "Header=" labels of rendered table rows.
        clean = _HEADER_LABEL.sub(" ", _PLACEHOLDER.sub(" ", line))
        for m in _TITLE_RUN.finditer(clean):
            found.append((m.group(0), line))
        for m in _DIGITS.finditer(clean):
            if not _DATE.match(m.group(0)):
                found.append((m.group(0), line))
    if documents:
        for line in scrubbed.splitlines():
            if m := _CAPS_START.match(line):
                found.append((m.group(1), line))
    return found


def boundaries(name: str, data: bytes, keep: list[str]) -> list[tuple[str, str, bool]]:
    """(boundary, scrubbed text, is_document) for each way this file reaches a model."""
    out = [("filename", scrub.for_llm(name, "description", keep_terms=keep)[0], False)]
    ext = Path(name).suffix.lower()
    if ext == ".pdf":
        out.append(("pdf text", scrub.for_llm(extract_pdf_text(data, name), "document", keep_terms=keep)[0], True))
        return out
    if ext == ".csv":
        dict_rows = extract_csv_rows(data, name)
        headers = list(dict_rows[0].keys())
        rows = [[r.get(h) for h in headers] for r in dict_rows]
    else:
        raw = extract_xlsx_rows(data, name)
        headers = [str(h) if h is not None else "" for h in raw[0]]
        rows = list(raw[1:])
    cells, _ = redact_columns(headers, rows)
    rendered = "\n".join(", ".join(f"{h}={v}" for h, v in zip(headers, row, strict=False)) for row in cells)
    out.append(("table rows", scrub.for_llm(rendered, "document", keep_terms=keep)[0], True))
    mapping = _resolve_columns(headers)
    if mapping:
        idx = [headers.index(c) for c in mapping.desc_cols]
        descriptions = [" ".join(str(r[i]) for i in idx if i < len(r) and r[i]) for r in rows]
        out.extend(
            ("description", scrub.for_llm(d, "description", keep_terms=keep)[0], False) for d in descriptions if d
        )
    return out


def local_files(paths: list[str]) -> list[tuple[str, bytes]]:
    files = []
    for p in map(Path, paths):
        found = [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.is_file())
        files += [(f.name, f.read_bytes()) for f in found if f.suffix.lower() in EXTENSIONS]
    return files


async def stored_files() -> list[tuple[str, bytes]]:
    from app.services.storage import get_store

    url = dotenv_values(".env").get("STAGE_DATABASE_URL")
    if not url:
        sys.exit("--storage needs STAGE_DATABASE_URL in backend/.env")
    engine = create_async_engine(async_database_url(url))
    async with engine.connect() as conn:
        docs = (await conn.execute(text("select file_name, storage_key from documents where storage_key is not null"))).all()
    await engine.dispose()
    store = get_store()
    return [(name, await store.read(key)) for name, key in docs]


async def keep_terms() -> list[str]:
    async with SessionLocal() as db:
        return [n for n in (await db.scalars(select(Account.account_name))).all() if n]


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", help="files or folders of original documents")
    parser.add_argument("--storage", action="store_true", help="also check every document in staging storage")
    parser.add_argument("--context", action="store_true", help="show the scrubbed line each candidate came from")
    args = parser.parse_args()
    if not args.paths and not args.storage:
        parser.error("give a PATH, --storage, or both")

    keep = await keep_terms()
    files = local_files(args.paths) + (await stored_files() if args.storage else [])
    keep_words = {w.lower() for term in keep for w in term.split()}

    counts: Counter[tuple[str, str]] = Counter()
    in_files: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    lines: dict[tuple[str, str], str] = {}
    for name, data in files:
        try:
            for boundary, scrubbed, is_doc in boundaries(name, data, keep):
                for cand, line in candidates(scrubbed, documents=is_doc):
                    # A candidate made only of account-name words is a keep term doing its job.
                    if all(w.lower().strip(".") in keep_words for w in cand.split()):
                        continue
                    key = (boundary, cand)
                    counts[key] += 1
                    in_files[key].add(name)
                    lines.setdefault(key, line)
        except (ParseError, ValueError, IndexError) as exc:
            print(f"skipped {name}: {exc}", file=sys.stderr)

    print(f"{len(files)} files checked, {len(counts)} distinct candidates\n")
    for boundary in ("filename", "pdf text", "table rows", "description"):
        keys = sorted((k for k in counts if k[0] == boundary), key=lambda k: (-len(in_files[k]), -counts[k], k[1]))
        if not keys:
            continue
        print(f"── {boundary} ({len(keys)})")
        for key in keys:
            print(f"  {counts[key]:>4}× in {len(in_files[key]):>2} files  {key[1]}")
            if args.context:
                print(f"{'':>24}│ {lines[key].strip()[:140]}")
        print()


if __name__ == "__main__":
    asyncio.run(main())

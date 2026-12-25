"""Local, administrator-only PDF staging. No extraction or database writes.

The upload is streamed into a bounded, private user-local directory, parsed in
a separate short-lived process, and stored by SHA-256. Original client names
are never trusted or retained. This is a prototype, not a public upload service.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect

MAX_BYTES = 25 * 1024 * 1024
MAX_PAGES = 200
MAX_FILES = 20
MAX_TOTAL_BYTES = 200 * 1024 * 1024
UPLOAD_TIMEOUT = 45
INSPECTION_TIMEOUT = 20
PDF_HEADER = re.compile(rb"^%PDF-[0-9]\.[0-9]")
logger = logging.getLogger("academiq.upload_stage")


class StageError(ValueError):
    """Expected, non-sensitive PDF rejection."""


class UploadStatus(BaseModel):
    staging_enabled: bool
    extraction_enabled: bool = False
    scan_headers_enabled: bool = False
    scan_body_enabled: bool = False
    preflight_enabled: bool = False
    collisions_enabled: bool = False
    sandbox_enabled: bool = False
    academic_writes_enabled: Literal[False] = False
    max_file_bytes: int = MAX_BYTES
    max_pages: int = MAX_PAGES
    max_staged_files: int = MAX_FILES
    max_total_bytes: int = MAX_TOTAL_BYTES


class StageReceipt(BaseModel):
    stage_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    size_bytes: int = Field(gt=0, le=MAX_BYTES)
    pages: int = Field(gt=0, le=MAX_PAGES)
    duplicate: bool
    status: Literal["STAGED"] = "STAGED"
    extraction_started: Literal[False] = False
    academic_records_modified: Literal[False] = False


def stage_directory(institution_id: int) -> Path:
    # Outside the source tree: never accidentally add uploaded PDFs to Git.
    if type(institution_id) is not int or institution_id <= 0:
        raise ValueError("Invalid institution scope.")
    base = Path(os.environ["LOCALAPPDATA"]) if os.name == "nt" and os.environ.get("LOCALAPPDATA") else Path.home()
    return base / ".academiq-v2" / "staging" / str(institution_id)


def inspect_pdf(path: Path) -> int:
    """Worker process only. Opening a PDF is not a claim of safe or valid grades."""
    import fitz  # PyMuPDF, already used by the existing extraction pipeline.

    if not 0 < path.stat().st_size <= MAX_BYTES:
        raise StageError("Invalid PDF size.")
    with path.open("rb") as fh:
        if not PDF_HEADER.match(fh.read(16)):
            raise StageError("Expected a PDF header.")
    try:
        with fitz.open(str(path), filetype="pdf") as doc:
            if not doc.is_pdf or doc.is_repaired:
                raise StageError("Invalid or repaired PDF.")
            if doc.needs_pass or doc.is_encrypted or (doc.metadata or {}).get("encryption"):
                raise StageError("Encrypted PDFs are not accepted.")
            if not 1 <= doc.page_count <= MAX_PAGES:
                raise StageError("Unsupported page count.")
            if doc.embfile_count() != 0:
                raise StageError("Embedded files are not accepted.")
            return int(doc.page_count)
    except StageError:
        raise
    except Exception as exc:
        raise StageError("Cannot open PDF.") from exc


def inspect_subprocess(path: Path) -> int:
    # Never inherit application/database passwords or arbitrary Python options.
    allow = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE",
             "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL", "LD_LIBRARY_PATH"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allow}
    try:
        result = subprocess.run(
            [sys.executable, "-m", "backend.api.upload_stage", "--inspect", str(path)],
            cwd=Path(__file__).resolve().parents[2],
            env=env, capture_output=True, timeout=INSPECTION_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(422, "PDF inspection timed out.") from None
    except OSError:
        raise HTTPException(503, "PDF inspection unavailable.") from None
    if result.returncode == 2:
        raise HTTPException(422, "PDF rejected: unreadable, encrypted, repaired, embedded files, or unsupported page count.") from None
    if result.returncode != 0 or len(result.stdout) > 100:
        raise HTTPException(503, "PDF inspection unavailable.") from None
    try:
        pages = json.loads(result.stdout)["pages"]
        if type(pages) is not int or not 1 <= pages <= MAX_PAGES:
            raise ValueError
        return pages
    except (ValueError, KeyError, TypeError):
        raise HTTPException(503, "PDF inspection unavailable.") from None


def file_digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def publish_pdf(root: Path, temp_path: Path, digest: str, size: int, pages: int) -> StageReceipt:
    target = root / (digest + ".pdf")
    if target.is_symlink():
        raise HTTPException(503, "Staging storage unavailable.")
    if target.exists():
        if not target.is_file() or target.stat().st_size != size or file_digest(target) != digest:
            raise HTTPException(503, "Stored upload integrity check failed.")
        return StageReceipt(stage_id=digest, size_bytes=size, pages=pages, duplicate=True)

    staged = [p for p in root.iterdir() if re.fullmatch(r"[a-f0-9]{64}\.pdf", p.name)]
    if any(p.is_symlink() or not p.is_file() for p in staged):
        raise HTTPException(503, "Staging storage unavailable.")
    if len(staged) >= MAX_FILES or sum(p.stat().st_size for p in staged) + size > MAX_TOTAL_BYTES:
        raise HTTPException(507, "Staging capacity reached. Contact the local administrator.")
    # Atomic no-overwrite publication on the same local filesystem.
    try:
        os.link(temp_path, target)
    except FileExistsError:
        if target.is_symlink() or not target.is_file() or target.stat().st_size != size or file_digest(target) != digest:
            raise HTTPException(503, "Stored upload integrity check failed.") from None
        return StageReceipt(stage_id=digest, size_bytes=size, pages=pages, duplicate=True)
    return StageReceipt(stage_id=digest, size_bytes=size, pages=pages, duplicate=False)


def mount_upload_routes(app: FastAPI, require_admin, institution_id: int, *,
                        enabled: bool = False, extraction_enabled: bool = False, scan_headers_enabled: bool = False, scan_body_enabled: bool = False, preflight_enabled: bool = False, collisions_enabled: bool = False, sandbox_enabled: bool = False, storage_root: Path | None = None):
    """Mount only staging; no database connection or read of academic records."""
    root = storage_root if storage_root is not None else stage_directory(institution_id)
    lock = asyncio.Lock()

    def check_scope(principal):
        if principal.role != "ADMIN" or principal.institution_id != institution_id:
            raise HTTPException(403, "Administrator access required.")

    @app.get("/api/v1/admin/uploads/status", response_model=UploadStatus, tags=["PDF staging"])
    def status(principal=Depends(require_admin)):
        check_scope(principal)
        return UploadStatus(staging_enabled=enabled, extraction_enabled=enabled and extraction_enabled,
                            scan_headers_enabled=enabled and extraction_enabled and scan_headers_enabled,
                            scan_body_enabled=enabled and extraction_enabled and scan_headers_enabled and scan_body_enabled,
                            preflight_enabled=enabled and extraction_enabled and preflight_enabled,
                            collisions_enabled=enabled and extraction_enabled and preflight_enabled and collisions_enabled,
                            sandbox_enabled=enabled and extraction_enabled and preflight_enabled and sandbox_enabled)

    @app.post("/api/v1/admin/uploads/stage", response_model=StageReceipt, tags=["PDF staging"],
              openapi_extra={"requestBody":{"required":True,"content":{"application/pdf":{"schema":{"type":"string","format":"binary"}}}}})
    async def stage(request: Request, principal=Depends(require_admin)):
        check_scope(principal)
        if not enabled:
            raise HTTPException(403, "PDF staging is disabled.")
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/pdf":
            raise HTTPException(415, "Upload a PDF with Content-Type application/pdf.")
        if request.headers.get("content-encoding", "identity").lower() != "identity":
            raise HTTPException(415, "Compressed request bodies are not accepted.")
        declared = request.headers.get("content-length")
        if declared is not None:
            if not re.fullmatch(r"[0-9]{1,12}", declared):
                raise HTTPException(400, "Invalid content length.")
            if not 0 < int(declared) <= MAX_BYTES:
                raise HTTPException(413, "PDF exceeds the staging limit or is empty.")
        if lock.locked():
            raise HTTPException(429, "Another upload is being staged. Try again later.")
        async with lock:
            temp_path = None
            try:
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
                if root.is_symlink() or not root.is_dir():
                    raise HTTPException(503, "Staging storage unavailable.")
                # Limit stale temp files after a crash; never delete arbitrary files.
                if any(root.glob(".incoming-*.tmp")):
                    raise HTTPException(503, "An unfinished staging file exists. Ask the local administrator to inspect it.")
                fd, name = tempfile.mkstemp(prefix=".incoming-", suffix=".tmp", dir=root)
                temp_path = Path(name)
                size = 0
                digest = hashlib.sha256()
                with os.fdopen(fd, "wb") as handle:
                    try:
                        async with asyncio.timeout(UPLOAD_TIMEOUT):
                            async for chunk in request.stream():
                                size += len(chunk)
                                if size > MAX_BYTES:
                                    raise HTTPException(413, "PDF exceeds the staging size limit.")
                                if chunk:
                                    handle.write(chunk)
                                    digest.update(chunk)
                    except TimeoutError:
                        raise HTTPException(408, "Upload timed out.") from None
                    except ClientDisconnect:
                        raise HTTPException(400, "Upload disconnected.") from None
                    if size == 0 or (declared is not None and int(declared) != size):
                        raise HTTPException(400, "Empty or incomplete upload.")
                    handle.flush()
                    os.fsync(handle.fileno())
                pages = await asyncio.to_thread(inspect_subprocess, temp_path)
                return publish_pdf(root, temp_path, digest.hexdigest(), size, pages)
            except HTTPException:
                raise
            except OSError as exc:
                logger.warning("PDF staging unavailable: %s", type(exc).__name__)
                raise HTTPException(503, "Staging storage unavailable.") from None
            finally:
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        logger.warning("Temporary staging file could not be removed.")


def make_test_pdf() -> Path:
    """Create a synthetic, one-page PDF with no real records or institutional seal."""
    import fitz
    fd, name = tempfile.mkstemp(prefix="AcademiQ_SYNTHETIC_", suffix=".pdf")
    os.close(fd)
    path = Path(name)
    try:
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((65, 75), "ACADEMIQ SYNTHETIC UPLOAD TEST", fontsize=17)
            page.insert_text((65, 110), "Fictional fixture. Not an academic result document.", fontsize=11)
            page.insert_text((65, 135), "No real student names, grades or registration numbers.", fontsize=11)
            doc.save(str(path))
        return path
    except Exception:
        path.unlink(missing_ok=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="AcademiQ PDF staging utilities")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--make-test-pdf", action="store_true")
    group.add_argument("--inspect", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.make_test_pdf:
        try:
            path = make_test_pdf()
            print("SYNTHETIC PDF READY")
            print("File:", path)
            print("No database connection used.")
            return 0
        except Exception as exc:
            print("TEST PDF CREATION FAILED:", type(exc).__name__)
            return 1
    try:
        print(json.dumps({"pages": inspect_pdf(args.inspect)}))
        return 0
    except StageError:
        return 2
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

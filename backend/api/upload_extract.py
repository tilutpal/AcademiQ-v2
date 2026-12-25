"""Stage 92: classify and validate uploaded digital PDFs without database writes.

Uses only the existing in-memory classifier, digital parser, record validator
and disposition router. Non-digital documents are held in their entirety. The
older scan CLI and its document-specific header corrections are never invoked.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import redirect_stdout, redirect_stderr
import copy
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Path as APIPath
from pydantic import BaseModel, ConfigDict, Field

from backend.api.upload_stage import (
    MAX_BYTES, MAX_PAGES, file_digest, inspect_pdf, stage_directory,
)

logger = logging.getLogger("academiq.upload_extract")
ID_PATTERN = r"^[a-f0-9]{64}$"
RUN_PATTERN = r"^[a-f0-9]{32}$"
MAX_RUN_BYTES = 16 * 1024 * 1024
MAX_RUNS = 30
MAX_RUN_TOTAL_BYTES = 200 * 1024 * 1024
MAX_ROWS = 10000
TIMEOUT_SECONDS = 180
POLICY = "digital-staging-v1"
PAGE_TYPES = ("DIGITAL", "SCANNED", "MIXED", "UNKNOWN")
DISPOSITIONS = ("FULLY_CONSISTENT_CANDIDATE", "VISIBLE_GRADES_ONLY_REVIEW",
                "REVIEW_REQUIRED", "HELD_BEFORE_VALIDATION")
# Source fingerprint from the reviewed, user-supplied source archive. Prevent
# accidentally reusing an adapter with incompatible future parser edits.
PARSER_SHA = {'backend/extraction/pdf_classifier.py': 'bf6aecc817a67764088a1332d9166741bd2680c3983f99bdb518c363bf430fb1', 'backend/extraction/blackout_detector.py': 'a990e1207c4d07a1e31c46c151c705434741b3d57f87e831ee0f4906b9da171c', 'backend/extraction/table_detector.py': 'af9524643223d0acf168447ab1f4f434cb935c9d18a260ccc49486f30fe2fc2e', 'backend/extraction/header_parser.py': '03ec565db6cd5971681cab87ded3d10d053339eed1f19198e66e32bb5b501614', 'backend/extraction/digital_parser.py': 'd0dc551458cf478c4a7acb94ad72ca7839322681afe6f9737dacf770bedf1687', 'backend/validation/result_validator.py': 'f3b764818e8b4a36ad12dcb502916c3d0067339878beb7cafb36ad5aa14932d6', 'backend/integration/unified_dataset.py': 'fbb64c1b0c5216a21f72f824a59ac3970183259e0a0d1d9cc85855b9fb02c04c'}


class ExtractRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    semester: int = Field(strict=True, ge=1, le=8)
    confirmed_semester: Literal[True]


class ExtractionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stage_id: str = Field(pattern=ID_PATTERN)
    run_id: str = Field(pattern=RUN_PATTERN)
    semester: int = Field(ge=1, le=8)
    status: Literal["DIGITAL_STAGED", "HELD_NON_DIGITAL", "HELD_NO_ROWS"]
    policy: Literal["digital-staging-v1"] = POLICY
    pages: int = Field(gt=0, le=MAX_PAGES)
    page_types: dict[Literal["DIGITAL","SCANNED","MIXED","UNKNOWN"], int]
    extracted_rows: int = Field(ge=0, le=MAX_ROWS)
    dispositions: dict[Literal["FULLY_CONSISTENT_CANDIDATE","VISIBLE_GRADES_ONLY_REVIEW","REVIEW_REQUIRED","HELD_BEFORE_VALIDATION"], int]
    extraction_issue_counts: dict[str, int]
    validation_issue_counts: dict[str, int]
    document_review_required: bool
    document_contains_unprocessed_pages: bool
    import_enabled: Literal[False] = False
    academic_records_modified: Literal[False] = False

    def reconcile(self):
        counts = [*self.page_types.values(), *self.dispositions.values(),
                  *self.extraction_issue_counts.values(), *self.validation_issue_counts.values()]
        if any(type(x) is not int or x < 0 for x in counts):
            raise ValueError("Negative or invalid count.")
        if set(self.page_types) != set(PAGE_TYPES) or sum(self.page_types.values()) != self.pages:
            raise ValueError("Page coverage mismatch.")
        if set(self.dispositions) != set(DISPOSITIONS) or sum(self.dispositions.values()) != self.extracted_rows:
            raise ValueError("Row disposition mismatch.")
        for k in (*self.extraction_issue_counts, *self.validation_issue_counts):
            if not re.fullmatch(r"[A-Z0-9_]{1,90}", k):
                raise ValueError("Unexpected issue code.")
        if self.status == "HELD_NON_DIGITAL":
            if self.page_types["DIGITAL"] == self.pages or self.extracted_rows != 0 or not self.document_contains_unprocessed_pages:
                raise ValueError("Unexpected non-digital routing.")
        elif self.page_types["DIGITAL"] != self.pages:
            raise ValueError("Unexpected digital routing.")
        if self.status == "HELD_NO_ROWS" and self.extracted_rows != 0:
            raise ValueError("Unexpected empty routing.")
        if self.status == "DIGITAL_STAGED" and self.extracted_rows <= 0:
            raise ValueError("Unexpected digital row count.")
        # This adapter never independently verifies the cohort, semester, all
        # enrollment or cross-document conflicts. Every staged run needs review.
        if self.document_review_required is not True:
            raise ValueError("All uploaded runs require review.")
        return self


def normalized_source_digest(path: Path) -> str:
    content = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").rstrip("\n") + "\n"
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def verify_parser_sources():
    project = Path(__file__).resolve().parents[2]
    for relative, expected in PARSER_SHA.items():
        path = project / relative
        if not path.is_file() or normalized_source_digest(path) != expected:
            raise RuntimeError("Parser source differs from reviewed version.")


def safe_issue(code) -> str:
    # Never expose student identity, grade values or course labels in an API response.
    safe = str(code).split(":", 1)[0]
    return safe if re.fullmatch(r"[A-Z0-9_]{1,90}", safe) else "UNCLASSIFIED_ISSUE"


def count_dict(keys, counter):
    return {key: int(counter.get(key, 0)) for key in keys}


def build_artifact(pdf_path: Path, stage_id: str, run_id: str, semester: int):
    verify_parser_sources()
    if not re.fullmatch(ID_PATTERN, stage_id) or not re.fullmatch(RUN_PATTERN, run_id):
        raise ValueError("Invalid source or run identity.")
    if type(semester) is not int or not 1 <= semester <= 8:
        raise ValueError("Invalid semester.")
    if pdf_path.is_symlink() or pdf_path.name != stage_id + ".pdf" or not pdf_path.is_file():
        raise ValueError("Invalid staged source.")
    if not 0 < pdf_path.stat().st_size <= MAX_BYTES or file_digest(pdf_path) != stage_id:
        raise ValueError("Staged source integrity mismatch.")
    pages = inspect_pdf(pdf_path)
    import pymupdf
    from backend.extraction.pdf_classifier import classify_page
    from backend.extraction.digital_parser import extract_pdf
    from backend.validation.result_validator import validate_record
    from backend.integration.unified_dataset import route_records

    page_rows = []
    with pymupdf.open(pdf_path) as doc:
        for page in doc:
            r = page.rect
            # Blackout detection renders pages at 2x. Reject unreasonable pages
            # before invoking the renderer. This is not a sandbox.
            if (not all(math.isfinite(v) for v in (r.width, r.height)) or
                r.width <= 0 or r.height <= 0 or
                max(r.width, r.height) > 2500 or r.width * r.height > 4_000_000):
                raise ValueError("Unsupported page geometry.")
            # The current digital detector does not resolve rotated coordinates.
            kind = classify_page(page) if page.rotation == 0 else "UNKNOWN"
            page_rows.append({"page": page.number + 1, "kind": kind if kind in PAGE_TYPES else "UNKNOWN"})
    if len(page_rows) != pages:
        raise ValueError("Page coverage mismatch.")
    types = count_dict(PAGE_TYPES, Counter(x["kind"] for x in page_rows))
    records = []
    review_issues = []
    entries = []
    unsafe_pages = types["DIGITAL"] != pages
    extraction_issues = Counter()
    validation_issues = Counter()

    if unsafe_pages:
        state = "HELD_NON_DIGITAL"
        for item in page_rows:
            if item["kind"] != "DIGITAL":
                extraction_issues[item["kind"] + "_REQUIRES_SEPARATE_REVIEW"] += 1
        # Deliberately hold the entire document instead of losing unprocessed pages.
        review_issues = [{"page": item["page"], "reason": item["kind"] + "_REQUIRES_SEPARATE_REVIEW"}
                         for item in page_rows if item["kind"] != "DIGITAL"]
    else:
        raw = extract_pdf(pdf_path, semester)
        originals = raw["students"]
        if raw.get("semester") != semester or not isinstance(originals, list) or len(originals) > MAX_ROWS:
            raise ValueError("Unexpected extraction dataset.")
        review_issues = raw["review_issues"]
        if not isinstance(review_issues, list):
            raise ValueError("Unexpected review issue list.")
        for issue in review_issues:
            if not isinstance(issue, dict) or type(issue.get("page")) is not int or not 1 <= issue["page"] <= pages:
                raise ValueError("Invalid issue provenance.")
            extraction_issues[safe_issue(issue.get("reason"))] += 1
        identities = Counter((r.get("semester"),r.get("registration_no")) for r in originals)
        for row in originals:
            # Validator mutates some grades to None for uncertain cells. Preserve
            # original extraction evidence separately and never invent values.
            record = copy.deepcopy(row)
            source = record.get("source", {})
            if (record.get("semester") != semester or source.get("sha256") != stage_id
                or source.get("file") != pdf_path.name or type(source.get("page")) is not int
                or not 1 <= source["page"] <= pages or type(source.get("row")) is not int
                or source["row"] < 0):
                raise ValueError("Unexpected source provenance.")
            record["validation"] = validate_record(record, duplicate=identities[(semester,record.get("registration_no"))] > 1)
            for issue in record["validation"]["issues"]:
                validation_issues[safe_issue(issue)] += 1
            records.append(record)
        # Existing strict router detects repeated physical rows and duplicates in
        # this upload. No claim of deduplication against other uploads/DB records.
        entries = route_records([("DIGITAL_VALIDATED", record) for record in records])
        if len(entries) != len(records):
            raise ValueError("Record conservation failed.")
        state = "DIGITAL_STAGED" if records else "HELD_NO_ROWS"

    if file_digest(pdf_path) != stage_id:
        raise ValueError("Staged source changed during processing.")
    dispositions = count_dict(DISPOSITIONS, Counter(x["disposition"] for x in entries))
    report = ExtractionSummary(
        stage_id=stage_id, run_id=run_id, semester=semester, status=state,
        pages=pages, page_types=types, extracted_rows=len(records), dispositions=dispositions,
        extraction_issue_counts=dict(extraction_issues), validation_issue_counts=dict(validation_issues),
        document_review_required=True,
        document_contains_unprocessed_pages=unsafe_pages or any(
            i.get("reason") in {"INVALID_HEADER", "NO_SUPPORTED_RESULT_TABLE",
                                "SCANNED_REQUIRES_REVIEW", "MIXED_REQUIRES_REVIEW", "UNKNOWN_REQUIRES_REVIEW"}
            for i in review_issues),
    ).reconcile()
    return {
        "schema_version": 1,
        "summary": report.model_dump(),
        "page_classification": page_rows,
        "review_issues": review_issues,
        "entries": entries,
        # Extracted evidence is private to local staging and never returned by the API.
        "original_records": originals if not unsafe_pages else [],
        "parser_source_sha256": PARSER_SHA,
        "scope": "within_one_uploaded_pdf_only",
    }


def run_worker(pdf_path: Path, output: Path, stage_id: str, run_id: str, semester: int):
    allow = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE",
             "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL", "LD_LIBRARY_PATH"}
    env = {k:v for k,v in os.environ.items() if k.upper() in allow}
    try:
        result = subprocess.run(
            [sys.executable,"-m","backend.api.upload_extract","--worker",
             str(pdf_path),str(output),stage_id,run_id,str(semester)],
            cwd=Path(__file__).resolve().parents[2], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(422,"Extraction timed out. No run was published.") from None
    except OSError:
        raise HTTPException(503,"Extraction worker unavailable.") from None
    if result.returncode != 0:
        raise HTTPException(422,"Extraction could not reconcile the staged document. No run was published.") from None
    try:
        if output.is_symlink() or not output.is_file() or not 0 < output.stat().st_size <= MAX_RUN_BYTES:
            raise ValueError
        artifact = json.loads(output.read_text(encoding="utf-8"))
        report = ExtractionSummary.model_validate(artifact["summary"]).reconcile()
        if (report.stage_id,report.run_id,report.semester)!=(stage_id,run_id,semester):
            raise ValueError
        if artifact.get("schema_version") != 1 or len(artifact["entries"]) != report.extracted_rows:
            raise ValueError
        return report
    except (OSError, ValueError, TypeError, KeyError):
        raise HTTPException(503,"Processing result unavailable or inconsistent.") from None


def mount_extraction_routes(app: FastAPI, require_admin, institution_id: int, *,
                            enabled=False, storage_root: Path | None=None):
    root = storage_root if storage_root is not None else stage_directory(institution_id)
    lock = asyncio.Lock()

    @app.post("/api/v1/admin/uploads/{stage_id}/extract", response_model=ExtractionSummary,
              tags=["PDF staging"])
    async def extract(body: ExtractRequest, stage_id: str=APIPath(pattern=ID_PATTERN),
                      principal=Depends(require_admin)):
        if principal.role!="ADMIN" or principal.institution_id!=institution_id or not enabled:
            raise HTTPException(403,"Administrator access and enabled processing required.")
        if lock.locked():
            raise HTTPException(429,"Another document is being processed.")
        async with lock:
            temp_path = None
            try:
                if root.is_symlink():
                    raise HTTPException(503,"Staging storage unavailable.")
                pdf_path = root/(stage_id+".pdf")
                if pdf_path.is_symlink() or not pdf_path.is_file():
                    raise HTTPException(404,"Staged PDF not found.")
                verify_parser_sources()
                if pdf_path.stat().st_size > MAX_BYTES or await asyncio.to_thread(file_digest,pdf_path)!=stage_id:
                    raise HTTPException(409,"Staged PDF failed integrity verification.")
                runs_dir = root/"extraction-runs"
                runs_dir.mkdir(mode=0o700,parents=True,exist_ok=True)
                if runs_dir.is_symlink() or not runs_dir.is_dir():
                    raise HTTPException(503,"Processing storage unavailable.")
                if any(runs_dir.glob(".processing-*.tmp")):
                    raise HTTPException(503,"Unfinished processing file exists. Local inspection required.")
                saved = list(runs_dir.glob("*.json"))
                if any(p.is_symlink() or not p.is_file() for p in saved):
                    raise HTTPException(503,"Processing storage unavailable.")
                occupied = sum(p.stat().st_size for p in saved)
                if len(saved)>=MAX_RUNS or occupied>=MAX_RUN_TOTAL_BYTES:
                    raise HTTPException(507,"Processing storage limit reached.")
                run_id=uuid4().hex
                fd,name=tempfile.mkstemp(prefix=".processing-", suffix=".tmp",dir=runs_dir)
                os.close(fd)
                temp_path=Path(name)
                report=await asyncio.to_thread(run_worker,pdf_path,temp_path,stage_id,run_id,body.semester)
                if occupied+temp_path.stat().st_size>MAX_RUN_TOTAL_BYTES:
                    raise HTTPException(507,"Processing storage limit reached.")
                os.link(temp_path,runs_dir/(run_id+".json"))
                return report
            except HTTPException:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("Staged extraction unavailable: %s",type(exc).__name__)
                raise HTTPException(503,"Processing unavailable. Check parser source version and local storage.") from None
            finally:
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        logger.warning("Temporary processing file could not be removed.")


def make_synthetic_pdf(kind="digital") -> Path:
    """Original fictional table or a rasterized version, not an institutional PDF."""
    import pymupdf
    fd,name=tempfile.mkstemp(prefix="AcademiQ_SYNTHETIC_RESULTS_",suffix=".pdf")
    os.close(fd)
    path=Path(name)
    try:
        with pymupdf.open() as doc:
            page=doc.new_page(width=842,height=595)
            page.insert_text((42,36),"ACADEMIQ SYNTHETIC TEST - SEMESTER 3",fontsize=15)
            page.insert_text((42,56),"Fictional records only. Not an institution-issued result.",fontsize=10)
            x=[42,136,220,282,366,428,506,584,662]
            y=[86,121,156,191,226,261]
            # Visible cells are explicit. The blank row has no asserted enrollment.
            rows=[
                ["Regn No","ZZ 101","(3)","ZZ 102","(2)","GP","SGPA","CGPA"],
                ["9900001","10","AA","9","AB","48","9.60","9.20"],
                ["9900002","10","AA","9","AB","47","9.60","9.20"],
                ["9900003","10","AA","","","30","10.00","9.20"],
                ["9900004","10","AA","","","48","9.60","9.20"],
            ]
            for a in x: page.draw_line((a,y[0]),(a,y[-1]),width=.65)
            for b in y: page.draw_line((x[0],b),(x[-1],b),width=.65)
            for i,row in enumerate(rows):
                for j,cell in enumerate(row):
                    if cell: page.insert_text((x[j]+8,y[i]+20),cell,fontsize=10)
            page.draw_rect(pymupdf.Rect(x[3]+1,y[4]+1,x[5]-1,y[5]-1),color=(0,0,0),fill=(0,0,0),width=0)
            if kind=="scanned":
                pix=page.get_pixmap(matrix=pymupdf.Matrix(1.5,1.5))
                with pymupdf.open() as image_doc:
                    p=image_doc.new_page(width=842,height=595)
                    p.insert_image(p.rect,stream=pix.tobytes("png"))
                    image_doc.save(path)
            else:
                doc.save(path)
        return path
    except Exception:
        path.unlink(missing_ok=True)
        raise


def main():
    parser=argparse.ArgumentParser(description="AcademiQ staged extraction utilities")
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--make-test-pdf",action="store_true")
    group.add_argument("--make-scanned-test-pdf",action="store_true")
    group.add_argument("--worker",nargs=5,help=argparse.SUPPRESS)
    args=parser.parse_args()
    if args.worker:
        try:
            pdf,output,stage_id,run_id,semester=args.worker
            # Never emit existing extractor diagnostics or student information.
            with open(os.devnull,"w") as null, redirect_stdout(null), redirect_stderr(null):
                data=build_artifact(Path(pdf),stage_id,run_id,int(semester))
                raw=json.dumps(data,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode("utf-8")
                if not 0<len(raw)<=MAX_RUN_BYTES: raise ValueError("Artifact too large.")
                Path(output).write_bytes(raw)
            return 0
        except Exception:
            return 1
    try:
        path=make_synthetic_pdf("scanned" if args.make_scanned_test_pdf else "digital")
        print("SYNTHETIC RESULT PDF READY")
        print("File:",path)
        print("Select semester 3. No real academic data or database connection.")
        return 0
    except Exception as exc:
        print("TEST PDF CREATION FAILED:", type(exc).__name__)
        return 1


if __name__=="__main__":
    raise SystemExit(main())

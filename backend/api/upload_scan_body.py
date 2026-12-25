"""Step 94: source-bound, explicitly attested scanned body OCR, staging only."""
from __future__ import annotations
import argparse
import asyncio
from collections import Counter
import copy
import json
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
from backend.api.upload_stage import MAX_BYTES, file_digest, stage_directory
from backend.api.upload_extract import (
    ID_PATTERN, RUN_PATTERN, normalized_source_digest, safe_issue, count_dict,
    DISPOSITIONS, MAX_RUN_BYTES, MAX_RUN_TOTAL_BYTES, MAX_RUNS,
)
from backend.api.upload_scan import (
    ScanReport, MAX_SCAN_PAGES, MAX_CELLS, MAX_REPORT_BYTES, DPI, analyze, verify_sources,
)

BODY_SHA = {'backend/extraction/scan_result_ocr.py': 'ecc4ea739ea2533f4be0c66c5ddd8f98c7d4ae4ff6845340640b367e8b3f4abf', 'backend/extraction/scan_blank_resolver.py': '8567d43436619f022b13944b5f7c19724d5128d11435a85866383ed14541cad2', 'backend/extraction/scan_blank_refiner.py': '24b754c4d83067443949bfab2fab1e702b1e20905f5e7834830a0fe3123dcf01', 'backend/extraction/scan_record_assembler.py': '447d1cba6f3d4960e35b97417fac42f4bfd9ec87d0c838a22188c041e4fd7fad', 'backend/extraction/scan_ocr_retry.py': '2b55d1090d051c704eddf1f37c94ce194376301867f33a12f8f12ce180762846'}
TIMEOUT = 240
OCR_STATES = ("OCR_READ_CANDIDATE", "OCR_REVIEW_REQUIRED", "OCR_BLOCKED")


class BodyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    semester: int = Field(strict=True,ge=1,le=8)
    header_run_id: str = Field(pattern=RUN_PATTERN)
    confirmed_source_headers: Literal[True]


class BodyReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stage_id: str = Field(pattern=ID_PATTERN)
    run_id: str = Field(pattern=RUN_PATTERN)
    header_run_id: str = Field(pattern=RUN_PATTERN)
    semester: int = Field(ge=1,le=8)
    pages: int = Field(ge=1,le=MAX_SCAN_PAGES)
    status: Literal["SCANNED_OCR_STAGED"] = "SCANNED_OCR_STAGED"
    body_cells: int = Field(ge=1,le=MAX_CELLS)
    masked_cells: int = Field(ge=0,le=MAX_CELLS)
    blank_candidate_cells: int = Field(ge=0,le=MAX_CELLS)
    ocr_counts: dict[str,int]
    extracted_rows: int = Field(ge=1,le=MAX_CELLS)
    dispositions: dict[str,int]
    validation_issue_counts: dict[str,int]
    prevalidation_issue_counts: dict[str,int]
    document_review_required: Literal[True] = True
    academic_records_modified: Literal[False] = False
    import_enabled: Literal[False] = False

    def reconcile(self):
        if set(self.ocr_counts)!=set(OCR_STATES) or sum(self.ocr_counts.values())!=self.body_cells:
            raise ValueError("Cell counts do not reconcile.")
        if self.masked_cells+self.blank_candidate_cells>self.ocr_counts["OCR_BLOCKED"]:
            raise ValueError("Protected cell counts do not reconcile.")
        if set(self.dispositions)!=set(DISPOSITIONS) or sum(self.dispositions.values())!=self.extracted_rows:
            raise ValueError("Row counts do not reconcile.")
        for counts in (self.ocr_counts,self.dispositions,self.validation_issue_counts,self.prevalidation_issue_counts):
            if any(not re.fullmatch(r"[A-Z0-9_]{1,90}",k) or type(v) is not int or v<0 for k,v in counts.items()):
                raise ValueError("Invalid report count.")
        return self


class HeaderChanged(ValueError):
    pass


def verify_body_sources():
    verify_sources()
    root=Path(__file__).resolve().parents[2]
    for relative,digest in BODY_SHA.items():
        if normalized_source_digest(root/relative)!=digest:
            raise ValueError("Body parser version differs.")


def load_header(path,stage_id,header_id,semester):
    if path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=MAX_REPORT_BYTES:
        raise HeaderChanged("Header report unavailable.")
    report=ScanReport.model_validate_json(path.read_text(encoding="utf-8")).reconcile()
    if (report.stage_id,report.run_id,report.semester)!=(stage_id,header_id,semester):
        raise HeaderChanged("Header report belongs to a different document or semester.")
    if report.status!="SCAN_HEADERS_READY_FOR_REVIEW":
        raise HeaderChanged("Unresolved header mapping.")
    return report


def extract_body(pdf,header_path,stage_id,header_id,run_id,semester,header_sha):
    verify_body_sources()
    if not re.fullmatch(RUN_PATTERN,header_id) or not re.fullmatch(RUN_PATTERN,run_id):
        raise ValueError("Invalid run identity.")
    if header_path.name!=header_id+".json" or file_digest(header_path)!=header_sha:
        raise HeaderChanged("Header report changed.")
    approved=load_header(header_path,stage_id,header_id,semester)
    # Repeat the original header run using the same source, not a mapping
    # supplied by the client. A changed or held report blocks all body OCR.
    current=analyze(pdf,stage_id,header_id,semester)
    if approved.model_dump()!=current.model_dump():
        raise HeaderChanged("Header analysis no longer matches the confirmed report.")

    import pymupdf
    from backend.extraction.scan_preprocessor import render_page
    from backend.extraction.grid_reconstructor import reconstruct_grid
    from backend.extraction.cell_segmenter import segment_cells
    from backend.extraction.scan_cell_classifier import classify_page
    from backend.extraction.scan_result_ocr import process_page as read_body
    from backend.extraction.scan_ocr_retry import can_retry, retry_cell
    from backend.extraction.scan_blank_resolver import process_page as resolve_pairs
    from backend.extraction.scan_blank_refiner import refine_page
    from backend.extraction.scan_record_assembler import assemble_page,finalize_records
    from backend.validation.result_validator import validate_record
    from backend.integration.unified_dataset import route_records

    # Rebuild all page geometry and classify cells before OCR. The header
    # candidate contract fixes serial / registration / paired subjects / GP /
    # SGPA / CGPA positions. No legacy PDF-specific overrides are used.
    prepared=[]
    with pymupdf.open(pdf) as document:
        if len(document)!=approved.pages:
            raise HeaderChanged("Page count changed.")
        for page,header in zip(document,approved.page_reports):
            gray=render_page(page,dpi=DPI)
            grid=reconstruct_grid(gray,page.number+1)
            rows,cols=len(grid.y_positions)-1,len(grid.x_positions)-1
            if grid.status!="GRID_CANDIDATE" or (rows,cols)!=(header.rows,header.columns):
                raise HeaderChanged("Grid differs from confirmed header report.")
            cells=[{"row_index":c.row_index,"column_index":c.column_index,
                    "bbox":list(c.bbox),"inner_bbox":list(c.inner_bbox)}
                   for c in segment_cells(gray,grid.x_positions,grid.y_positions)]
            data={"rows":rows,"columns":cols,"page_number":page.number+1,"cell_count":len(cells),"cells":cells}
            classified,counts,_=classify_page(gray,data)
            if (len(classified),sum(counts.values()),counts.get("MASKED",0),counts.get("BLANK_CANDIDATE",0)) != (
                header.cells,header.cells,header.masked_cells,header.blank_candidate_cells):
                raise HeaderChanged("Cell classification changed.")
            coords={(c["row_index"],c["column_index"]) for c in classified}
            if coords!={(r,c) for r in range(rows) for c in range(cols)}:
                raise ValueError("Incomplete grid coverage.")
            mapping={"serial_column":0,"registration_column":1,
                     "subjects":[s.model_dump() for s in header.subjects],
                     "gp_column":cols-3,"sgpa_column":cols-2,"cgpa_column":cols-1}
            data.update(cells=classified,column_mapping=mapping)
            prepared.append((gray,data))
        if file_digest(pdf)!=stage_id or file_digest(header_path)!=header_sha:
            raise HeaderChanged("Source changed before OCR.")
        students=[]
        ocr_counts=Counter()
        masked=blank=0
        page_audits=[]
        retry_budget=50
        for gray,data in prepared:
            original={(c["row_index"],c["column_index"]):c for c in data["cells"] if c["row_index"]!=0}
            cells,counts=read_body(gray,data,data["column_mapping"])
            # Existing two-pass agreement retry. Never retry blank, masked,
            # or otherwise blocked cells; a bounded budget leaves excess uncertain.
            attempted=0
            for i,cell in enumerate(cells):
                if retry_budget and can_retry(cell):
                    x0,y0,x1,y1=cell["inner_bbox"]
                    cells[i]=retry_cell(gray[y0:y1,x0:x1],cell)
                    retry_budget-=1
                    attempted+=1
            counts=Counter(c["ocr_status"] for c in cells)
            actual={(c["row_index"],c["column_index"]):c for c in cells}
            if len(actual)!=len(cells) or actual.keys()!=original.keys():
                raise ValueError("Body cell coverage mismatch.")
            for key,old in original.items():
                new=actual[key]
                if old["status"]=="MASKED": masked+=1
                if old["status"]=="BLANK_CANDIDATE": blank+=1
                if old["status"]!="OCR_CANDIDATE" or old["ocr_allowed"] is not True:
                    if new["ocr_status"]!="OCR_BLOCKED" or new.get("value") is not None:
                        raise ValueError("Protected cell entered OCR.")
            if set(counts)-set(OCR_STATES) or sum(counts.values())!=len(cells):
                raise ValueError("Unexpected OCR status.")
            ocr_counts.update(counts)
            data["cells"]=cells
            resolve_pairs(data,gray)
            refine_page(data,gray)
            assembled=assemble_page(data,pdf.name,stage_id,semester,DPI)
            if len(assembled)!=data["rows"]-1:
                raise ValueError("Assembled row coverage mismatch.")
            students.extend(assembled)
            page_audits.append({"page":data["page_number"],"body_cells":len(cells),
                "ocr_counts":dict(counts),"retry_attempts":attempted,"grid_refinement_status":data.get("grid_refinement_status")})
    finalize_records(students)
    originals=copy.deepcopy(students)
    records=[]
    pre=Counter();validation=Counter()
    for record in students:
        if record["prevalidation_status"]!="READY_FOR_VALIDATION" or record["review_reasons"]:
            for issue in record["review_reasons"]: pre[safe_issue(issue)]+=1
            records.append(("SCANNED_HELD",record))
        else:
            record["validation"]=validate_record(record,duplicate=False)
            for issue in record["validation"]["issues"]: validation[safe_issue(issue)]+=1
            records.append(("SCANNED_VALIDATED",record))
    entries=route_records(records)
    if (len(entries)!=len(students) or not students or file_digest(pdf)!=stage_id
        or file_digest(header_path)!=header_sha):
        raise ValueError("Source or record reconciliation failed.")
    report=BodyReport(stage_id=stage_id,header_run_id=header_id,run_id=run_id,semester=semester,
        pages=approved.pages,body_cells=sum(ocr_counts.values()),masked_cells=masked,
        blank_candidate_cells=blank,ocr_counts=count_dict(OCR_STATES,ocr_counts),
        extracted_rows=len(entries),dispositions=count_dict(DISPOSITIONS,Counter(e["disposition"] for e in entries)),
        validation_issue_counts=dict(validation),prevalidation_issue_counts=dict(pre)).reconcile()
    return {"schema_version":1,"summary":report.model_dump(),"header_report_sha256":header_sha,
            "source_headers_attested":True,"page_audits":page_audits,"original_records":originals,
            "entries":entries,"scope":"within_one_uploaded_pdf_only"}


def run_worker(pdf,header,output,stage_id,header_id,run_id,semester,header_sha):
    allowed={"PATH","SYSTEMROOT","WINDIR","TEMP","TMP","HOME","USERPROFILE","LOCALAPPDATA",
             "APPDATA","LANG","LC_ALL","LD_LIBRARY_PATH","TESSERACT_CMD","TESSDATA_PREFIX"}
    env={k:v for k,v in os.environ.items() if k.upper() in allowed}
    try:
        process=subprocess.run([sys.executable,"-m","backend.api.upload_scan_body","--worker",
            str(pdf),str(header),str(output),stage_id,header_id,run_id,str(semester),header_sha],
            cwd=Path(__file__).resolve().parents[2],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            timeout=TIMEOUT,check=False)
    except subprocess.TimeoutExpired:
        raise HTTPException(422,"Scanned OCR timed out. No run published.") from None
    except OSError:
        raise HTTPException(503,"Scanned OCR worker unavailable.") from None
    if process.returncode==2:
        raise HTTPException(409,"Header analysis changed or is unresolved. Repeat header review.")
    if process.returncode:
        raise HTTPException(422,"Scanned OCR stopped. No run published.")
    try:
        if output.is_symlink() or not output.is_file() or not 0<output.stat().st_size<=MAX_RUN_BYTES:
            raise ValueError
        artifact=json.loads(output.read_text(encoding="utf-8"))
        report=BodyReport.model_validate(artifact["summary"]).reconcile()
        if ((report.stage_id,report.header_run_id,report.run_id,report.semester)!=(stage_id,header_id,run_id,semester)
            or artifact["schema_version"]!=1 or artifact["header_report_sha256"]!=header_sha
            or len(artifact["entries"])!=report.extracted_rows):
            raise ValueError
        return report
    except (OSError,ValueError,TypeError,KeyError):
        raise HTTPException(503,"Scanned OCR report unavailable.") from None


def mount_scan_body_routes(app:FastAPI,require_admin,institution_id:int,*,enabled=False,storage_root=None):
    root=storage_root if storage_root is not None else stage_directory(institution_id)
    lock=asyncio.Lock()

    @app.post("/api/v1/admin/uploads/{stage_id}/scan-body",response_model=BodyReport,tags=["PDF staging"])
    async def scan_body(body:BodyRequest,stage_id:str=APIPath(pattern=ID_PATTERN),principal=Depends(require_admin)):
        if principal.role!="ADMIN" or principal.institution_id!=institution_id or not enabled:
            raise HTTPException(403,"Administrator access and enabled staged body OCR required.")
        if lock.locked():
            raise HTTPException(429,"Another scanned OCR run is in progress.")
        async with lock:
            temp=None
            try:
                if root.is_symlink():
                    raise HTTPException(503,"Staging storage unavailable.")
                pdf=root/(stage_id+".pdf")
                header_dir=root/"scan-header-runs"
                header=header_dir/(body.header_run_id+".json")
                if pdf.is_symlink() or not pdf.is_file() or header_dir.is_symlink() or header.is_symlink() or not header.is_file():
                    raise HTTPException(404,"Source or header run not found.")
                if not 0<pdf.stat().st_size<=MAX_BYTES or await asyncio.to_thread(file_digest,pdf)!=stage_id:
                    raise HTTPException(409,"Staged PDF integrity mismatch.")
                try:
                    load_header(header,stage_id,body.header_run_id,body.semester)
                    header_sha=await asyncio.to_thread(file_digest,header)
                except (ValueError,OSError):
                    raise HTTPException(409,"Header report is unresolved or does not match the source.") from None
                folder=root/"scan-body-runs"
                folder.mkdir(mode=0o700,parents=True,exist_ok=True)
                if folder.is_symlink() or not folder.is_dir() or any(folder.glob(".ocr-*.tmp")):
                    raise HTTPException(503,"OCR storage requires local inspection.")
                saved=list(folder.glob("*.json"))
                if any(p.is_symlink() or not p.is_file() for p in saved):
                    raise HTTPException(503,"OCR storage unavailable.")
                occupied=sum(p.stat().st_size for p in saved)
                if len(saved)>=MAX_RUNS or occupied>=MAX_RUN_TOTAL_BYTES:
                    raise HTTPException(507,"OCR storage limit reached.")
                run_id=uuid4().hex
                fd,name=tempfile.mkstemp(prefix=".ocr-",suffix=".tmp",dir=folder);os.close(fd);temp=Path(name)
                report=await asyncio.to_thread(run_worker,pdf,header,temp,stage_id,body.header_run_id,run_id,body.semester,header_sha)
                if occupied+temp.stat().st_size>MAX_RUN_TOTAL_BYTES:
                    raise HTTPException(507,"OCR storage limit reached.")
                os.link(temp,folder/(run_id+".json"))
                return report
            except HTTPException:
                raise
            except (OSError,ValueError,RuntimeError):
                raise HTTPException(503,"Scanned OCR unavailable.") from None
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--worker",nargs=8,required=True)
    args=parser.parse_args()
    try:
        pdf,header,output,stage_id,header_id,run_id,semester,header_sha=args.worker
        artifact=extract_body(Path(pdf),Path(header),stage_id,header_id,run_id,int(semester),header_sha)
        Path(output).write_text(json.dumps(artifact,ensure_ascii=False,allow_nan=False),encoding="utf-8")
        return 0
    except HeaderChanged:
        return 2
    except Exception:
        return 1


if __name__=="__main__":
    raise SystemExit(main())

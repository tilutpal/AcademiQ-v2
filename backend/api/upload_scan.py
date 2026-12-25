"""Step 93: bounded, administrator-only, staged scanned header analysis.

No body OCR, grade extraction, approval, import or database connection.
No use of document-specific header overrides or legacy file-writing CLIs.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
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
from backend.api.upload_stage import MAX_BYTES, file_digest, inspect_pdf, stage_directory
from backend.api.upload_extract import (
    ID_PATTERN, RUN_PATTERN, ExtractRequest, normalized_source_digest,
    verify_parser_sources,
)

MAX_SCAN_PAGES = 5
MAX_CELLS = 2000
MAX_COLUMNS = 45
MAX_REPORT_BYTES = 1024 * 1024
MAX_REPORTS = 30
TIMEOUT = 180
DPI = 200
SCAN_SHA = {'backend/extraction/scan_preprocessor.py': '394ffde41bafd42a7df07a33f5c639bbef3b81a8d19d348b7ed81f40edff0d65', 'backend/extraction/grid_reconstructor.py': 'a52d6d005d7dd7ac82fe9156cb1f03bacc160781e7d7671a8c51ed614c6e4915', 'backend/extraction/cell_segmenter.py': 'f40ee1d38bcefcba370f549664d466630845c22747524f3c065b5ca6cb640377', 'backend/extraction/scan_cell_classifier.py': '3598951489e4d3bac0a425496ece24f00ff8a8844fe15f3081fb5921bbe31284', 'backend/extraction/scan_header_ocr.py': '6d7d9a669f3dbfb3d928b509e651014bcb14e705a9b628b56f3738b734704bd2', 'backend/extraction/ocr_engine.py': '0141202430d74d0239e71c04316374256891cbe150d4a3b8e3f02cc5f2ef54a1'}


class SubjectHeader(BaseModel):
    model_config = ConfigDict(extra="forbid")
    course_code: str = Field(pattern=r"^[A-Z]{2,4} ?[0-9]{2,4}[A-Z]?$", max_length=10)
    credits: int = Field(ge=0, le=12)
    points_column: int = Field(ge=2, lt=MAX_COLUMNS)
    grade_column: int = Field(ge=3, lt=MAX_COLUMNS)


class ScanPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page: int = Field(ge=1, le=MAX_SCAN_PAGES)
    status: Literal["HEADER_MAPPING_CANDIDATE", "HEADER_REVIEW_REQUIRED", "GRID_REVIEW_REQUIRED", "UNSUPPORTED_DOCUMENT"]
    rows: int = Field(ge=0, le=MAX_CELLS)
    columns: int = Field(ge=0, le=MAX_COLUMNS)
    cells: int = Field(ge=0, le=MAX_CELLS)
    masked_cells: int = Field(ge=0, le=MAX_CELLS)
    blank_candidate_cells: int = Field(ge=0, le=MAX_CELLS)
    header_candidate_count: int = Field(ge=0, le=MAX_COLUMNS)
    subjects: list[SubjectHeader]
    unresolved_columns: list[int]

    def reconcile(self):
        if (self.cells != self.rows * self.columns or
            self.masked_cells + self.blank_candidate_cells > self.cells or
            self.header_candidate_count > self.columns or
            any(not 0 <= c < self.columns for c in self.unresolved_columns) or
            len(set(self.unresolved_columns)) != len(self.unresolved_columns)):
            raise ValueError("Invalid scanned page counts.")
        if self.status == "HEADER_MAPPING_CANDIDATE":
            if (self.rows < 2 or self.columns < 7 or self.header_candidate_count != self.columns
                or self.unresolved_columns or len(self.subjects)*2+5 != self.columns):
                raise ValueError("Inconsistent header mapping.")
            for i, subject in enumerate(self.subjects):
                if (subject.points_column, subject.grade_column) != (2+2*i,3+2*i):
                    raise ValueError("Invalid header position.")
            if len({s.course_code.replace(" ","") for s in self.subjects}) != len(self.subjects):
                raise ValueError("Repeated header course.")
        elif self.subjects:
            raise ValueError("Unresolved mapping must not be exposed.")
        return self


class ScanReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stage_id: str = Field(pattern=ID_PATTERN)
    run_id: str = Field(pattern=RUN_PATTERN)
    semester: int = Field(ge=1, le=8)
    pages: int = Field(ge=1, le=MAX_SCAN_PAGES)
    status: Literal["SCAN_HEADERS_READY_FOR_REVIEW", "SCAN_HEADERS_HELD"]
    page_reports: list[ScanPage]
    policy: Literal["scan-header-staging-v1"] = "scan-header-staging-v1"
    grade_ocr_started: Literal[False] = False
    academic_records_modified: Literal[False] = False
    import_enabled: Literal[False] = False
    human_review_required: Literal[True] = True

    def reconcile(self):
        if [p.page for p in self.page_reports] != list(range(1,self.pages+1)):
            raise ValueError("Incomplete page coverage.")
        for page in self.page_reports:
            page.reconcile()
        if sum(p.cells for p in self.page_reports)>MAX_CELLS:
            raise ValueError("Cell budget exceeded.")
        ready=all(p.status=="HEADER_MAPPING_CANDIDATE" for p in self.page_reports)
        if ready != (self.status=="SCAN_HEADERS_READY_FOR_REVIEW"):
            raise ValueError("Invalid document status.")
        return self


def verify_sources():
    verify_parser_sources()
    project=Path(__file__).resolve().parents[2]
    for relative, sha in SCAN_SHA.items():
        if normalized_source_digest(project/relative)!=sha:
            raise ValueError("Scanned parser source differs.")


def held_page(page, status):
    return ScanPage(page=page,status=status,rows=0,columns=0,cells=0,
                    masked_cells=0,blank_candidate_cells=0,header_candidate_count=0,
                    subjects=[],unresolved_columns=[])


def analyze(pdf, stage_id, run_id, semester):
    verify_sources()
    if (not re.fullmatch(ID_PATTERN,stage_id) or pdf.name!=stage_id+".pdf"
        or pdf.is_symlink() or not pdf.is_file() or file_digest(pdf)!=stage_id):
        raise ValueError("Source integrity mismatch.")
    pages=inspect_pdf(pdf)
    if pages>MAX_SCAN_PAGES:
        raise ValueError("Pilot page limit exceeded.")
    import pymupdf
    from backend.extraction.pdf_classifier import classify_page as classify_pdf
    reports=[]
    with pymupdf.open(pdf) as doc:
        unsupported=False
        for page in doc:
            r=page.rect
            if (not all(math.isfinite(v) for v in (r.width,r.height))
                or min(r.width,r.height)<=0 or max(r.width,r.height)>1600
                or r.width*r.height>1_200_000 or page.rotation!=0):
                unsupported=True
                break
            # The earlier classifier can call a page with a short hidden text
            # layer scanned. Such files are outside this image-only pilot.
            if page.get_text("text").strip() or classify_pdf(page)!="SCANNED":
                unsupported=True
                break
        if unsupported:
            reports=[held_page(n,"UNSUPPORTED_DOCUMENT") for n in range(1,pages+1)]
        else:
            from backend.extraction.ocr_engine import configure_tesseract
            from backend.extraction.scan_preprocessor import render_page
            from backend.extraction.grid_reconstructor import reconstruct_grid
            from backend.extraction.cell_segmenter import segment_cells
            from backend.extraction.scan_cell_classifier import classify_page
            from backend.extraction.scan_header_ocr import extract_page_header
            configure_tesseract()
            total=0
            for page in doc:
                n=page.number+1
                gray=render_page(page,dpi=DPI)
                g=reconstruct_grid(gray,n)
                rows=len(g.y_positions)-1
                cols=len(g.x_positions)-1
                if (g.status!="GRID_CANDIDATE" or rows<2 or cols<7
                    or cols>MAX_COLUMNS or (cols-5)%2 or total+rows*cols>MAX_CELLS):
                    reports.append(held_page(n,"GRID_REVIEW_REQUIRED"))
                    continue
                total+=rows*cols
                cells=[{"row_index":c.row_index,"column_index":c.column_index,
                         "bbox":list(c.bbox),"inner_bbox":list(c.inner_bbox)}
                        for c in segment_cells(gray,g.x_positions,g.y_positions)]
                if len(cells)!=rows*cols:
                    raise ValueError("Incomplete grid.")
                data={"rows":rows,"columns":cols,"cell_count":len(cells),"cells":cells}
                classified, counts, _=classify_page(gray,data)
                if len(classified)!=len(cells) or sum(counts.values())!=len(cells):
                    raise ValueError("Incomplete cell classification.")
                data["cells"]=classified
                headers,mapping=extract_page_header(gray,data)
                if len(headers)!=cols:
                    raise ValueError("Incomplete header coverage.")
                unresolved=[h["column_index"] for h in headers if h["status"]!="HEADER_CANDIDATE"]
                subjects=[]
                if mapping is not None and not unresolved:
                    try:
                        subjects=[SubjectHeader.model_validate(s) for s in mapping["subjects"]]
                        if len({s.course_code.replace(" ","") for s in subjects})!=len(subjects):
                            raise ValueError("Repeated course.")
                    except ValueError:
                        mapping=None
                        subjects=[]
                ready=mapping is not None and not unresolved
                reports.append(ScanPage(page=n,status="HEADER_MAPPING_CANDIDATE" if ready else "HEADER_REVIEW_REQUIRED",
                    rows=rows,columns=cols,cells=len(cells),masked_cells=counts.get("MASKED",0),
                    blank_candidate_cells=counts.get("BLANK_CANDIDATE",0),header_candidate_count=cols-len(unresolved),
                    subjects=subjects if ready else [],unresolved_columns=unresolved))
    if file_digest(pdf)!=stage_id:
        raise ValueError("Source changed during analysis.")
    ready=all(p.status=="HEADER_MAPPING_CANDIDATE" for p in reports)
    return ScanReport(stage_id=stage_id,run_id=run_id,semester=semester,pages=pages,
                      status="SCAN_HEADERS_READY_FOR_REVIEW" if ready else "SCAN_HEADERS_HELD",
                      page_reports=reports).reconcile()


def run_worker(pdf, output, stage_id, run_id, semester):
    # Separate process with no database settings inherited. Not a security sandbox.
    allowed={"PATH","SYSTEMROOT","WINDIR","TEMP","TMP","HOME","USERPROFILE","LOCALAPPDATA",
             "APPDATA","LANG","LC_ALL","LD_LIBRARY_PATH","TESSERACT_CMD","TESSDATA_PREFIX"}
    env={k:v for k,v in os.environ.items() if k.upper() in allowed}
    try:
        result=subprocess.run([sys.executable,"-m","backend.api.upload_scan","--worker",
            str(pdf),str(output),stage_id,run_id,str(semester)],cwd=Path(__file__).resolve().parents[2],
            env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=TIMEOUT,check=False)
    except subprocess.TimeoutExpired:
        raise HTTPException(422,"Header analysis timed out. No report published.") from None
    except OSError:
        raise HTTPException(503,"Header analysis worker unavailable.") from None
    if result.returncode!=0:
        raise HTTPException(422,"Header analysis stopped. Check parser version, OCR dependencies and the pilot limits. No report published.")
    try:
        if output.is_symlink() or not output.is_file() or not 0<output.stat().st_size<=MAX_REPORT_BYTES:
            raise ValueError
        report=ScanReport.model_validate_json(output.read_text(encoding="utf-8")).reconcile()
        if (report.stage_id,report.run_id,report.semester)!=(stage_id,run_id,semester):
            raise ValueError
        return report
    except (ValueError,OSError):
        raise HTTPException(503,"Header analysis report unavailable.") from None


def mount_scan_routes(app: FastAPI, require_admin, institution_id: int, *, enabled=False,storage_root=None):
    root=storage_root if storage_root is not None else stage_directory(institution_id)
    lock=asyncio.Lock()

    @app.post("/api/v1/admin/uploads/{stage_id}/scan-headers",response_model=ScanReport,tags=["PDF staging"])
    async def scan_headers(body:ExtractRequest,stage_id:str=APIPath(pattern=ID_PATTERN),
                           principal=Depends(require_admin)):
        if principal.role!="ADMIN" or principal.institution_id!=institution_id or not enabled:
            raise HTTPException(403,"Administrator access and enabled scanned header analysis required.")
        if lock.locked():
            raise HTTPException(429,"Another header analysis is running.")
        async with lock:
            temp=None
            try:
                if root.is_symlink():
                    raise HTTPException(503,"Staging storage unavailable.")
                source=root/(stage_id+".pdf")
                if source.is_symlink() or not source.is_file():
                    raise HTTPException(404,"Staged PDF not found.")
                if not 0<source.stat().st_size<=MAX_BYTES or await asyncio.to_thread(file_digest,source)!=stage_id:
                    raise HTTPException(409,"Staged source integrity mismatch.")
                directory=root/"scan-header-runs"
                directory.mkdir(mode=0o700,parents=True,exist_ok=True)
                if directory.is_symlink() or not directory.is_dir() or any(directory.glob(".scan-*.tmp")):
                    raise HTTPException(503,"Header storage requires local inspection.")
                files=list(directory.glob("*.json"))
                if any(p.is_symlink() or not p.is_file() or p.stat().st_size>MAX_REPORT_BYTES for p in files):
                    raise HTTPException(503,"Header storage unavailable.")
                if len(files)>=MAX_REPORTS:
                    raise HTTPException(507,"Header report limit reached.")
                run_id=uuid4().hex
                fd,name=tempfile.mkstemp(prefix=".scan-",suffix=".tmp",dir=directory)
                os.close(fd)
                temp=Path(name)
                report=await asyncio.to_thread(run_worker,source,temp,stage_id,run_id,body.semester)
                os.link(temp,directory/(run_id+".json"))
                return report
            except HTTPException:
                raise
            except (ValueError,OSError,RuntimeError):
                raise HTTPException(503,"Scanned header analysis unavailable.") from None
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)


def make_test_pdf():
    """Create a fictional image-only table; never use real registration data."""
    import pymupdf
    folder=Path(tempfile.mkdtemp(prefix="academiq-scan-test-"))
    output=folder/"AcademiQ_Synthetic_Scanned_Table.pdf"
    with pymupdf.open() as doc:
        page=doc.new_page(width=842,height=430)
        page.insert_text((37,29),"ACADEMIQ SYNTHETIC OCR TEST / SEMESTER 3",fontsize=14)
        page.insert_text((37,46),"Fictional data; not an institution-issued result.",fontsize=10)
        x=[36,100,216,300,362,446,508,595,686,796]
        y=[68,122,180,238,296,354]
        rows=[["SL NO","REGN NO","ZZ101","(3)","ZZ102","(2)","GP","SGPA","CGPA"],
              ["1","9900001","10","AA","9","AB","48","9.60","9.20"],
              ["2","9900002","10","AA","9","AB","47","9.60","9.20"],
              ["3","9900003","10","AA","","","30","10.00","9.20"],
              ["4","9900004","10","AA","","","48","9.60","9.20"]]
        for a in x: page.draw_line((a,y[0]),(a,y[-1]),width=1.2)
        for b in y: page.draw_line((x[0],b),(x[-1],b),width=1.2)
        for i,row in enumerate(rows):
            for j,value in enumerate(row):
                if value:
                    width=pymupdf.get_text_length(value,fontname="hebo",fontsize=15)
                    page.insert_text(((x[j]+x[j+1]-width)/2,(y[i]+y[i+1])/2+5),value,fontname="hebo",fontsize=15)
        # Masked cells have no underlying text.
        page.draw_rect(pymupdf.Rect(x[4]+1,y[4]+1,x[6]-1,y[5]-1),color=(0,0,0),fill=(0,0,0),width=0)
        pix=page.get_pixmap(matrix=pymupdf.Matrix(3,3))
        with pymupdf.open() as scan:
            p=scan.new_page(width=842,height=430)
            p.insert_image(p.rect,stream=pix.tobytes("png"))
            scan.save(output,deflate=True)
    return output


def main():
    parser=argparse.ArgumentParser()
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--make-test-pdf",action="store_true")
    mode.add_argument("--worker",nargs=5,metavar=("PDF","OUTPUT","STAGE","RUN","SEMESTER"))
    args=parser.parse_args()
    if args.make_test_pdf:
        print("Synthetic scanned PDF:",make_test_pdf())
        return 0
    try:
        pdf,output,stage_id,run_id,semester=args.worker
        report=analyze(Path(pdf),stage_id,run_id,int(semester))
        Path(output).write_text(report.model_dump_json(),encoding="utf-8")
        return 0
    except Exception:
        return 1


if __name__=="__main__":
    raise SystemExit(main())

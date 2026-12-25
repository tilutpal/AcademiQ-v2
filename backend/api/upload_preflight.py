"""Read-only comparison of a staged extraction run against accepted result views."""
from __future__ import annotations
import asyncio
from collections import Counter
import copy
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Path as APIPath
from pydantic import BaseModel, ConfigDict, Field
from backend.api.upload_stage import MAX_BYTES, file_digest, stage_directory
from backend.api.upload_extract import (ID_PATTERN, RUN_PATTERN, DISPOSITIONS, MAX_RUN_BYTES,
    MAX_ROWS, ExtractionSummary, verify_parser_sources)
from backend.api.upload_scan import MAX_REPORT_BYTES
from backend.api.upload_scan_body import BodyReport, verify_body_sources, load_header

OUTCOMES=("NO_ACCEPTED_DIRECTORY_MATCH","DIRECTORY_MATCH_NO_ACCEPTED_SEMESTER",
          "EXACT_ACCEPTED_RESULT_MATCH","ACCEPTED_RESULT_CONFLICT","SOURCE_COVERAGE_REVIEW_REQUIRED")
MAX_CANDIDATES=2000
BATCH_SIZE=100


class PreflightRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    run_id:str=Field(pattern=RUN_PATTERN)
    run_kind:Literal["DIGITAL","SCANNED"]


class PreflightReport(BaseModel):
    model_config=ConfigDict(extra="forbid")
    stage_id:str=Field(pattern=ID_PATTERN)
    run_id:str=Field(pattern=RUN_PATTERN)
    run_kind:Literal["DIGITAL","SCANNED"]
    artifact_sha256:str=Field(pattern=ID_PATTERN)
    semester:int=Field(ge=1,le=8)
    extracted_rows:int=Field(ge=1,le=MAX_ROWS)
    dispositions:dict[str,int]
    comparison_counts:dict[str,int]
    candidates:int=Field(ge=0,le=MAX_CANDIDATES)
    noncandidate_rows:int=Field(ge=0,le=MAX_ROWS)
    comparison_scope:Literal["accepted_records_only"]="accepted_records_only"
    pending_review_collision_check:Literal["NOT_PERFORMED"]="NOT_PERFORMED"
    independent_enrollment_verification:Literal["NOT_PERFORMED"]="NOT_PERFORMED"
    cohort_policy_verification:Literal["NOT_PERFORMED"]="NOT_PERFORMED"
    cross_upload_duplicate_check:Literal["NOT_PERFORMED"]="NOT_PERFORMED"
    eligible_for_import:Literal[0]=0
    import_enabled:Literal[False]=False
    academic_records_modified:Literal[False]=False

    def reconcile(self):
        require(set(self.dispositions)==set(DISPOSITIONS) and set(self.comparison_counts)==set(OUTCOMES))
        require(all(type(v) is int and v>=0 for v in [*self.dispositions.values(),*self.comparison_counts.values()]))
        require(sum(self.dispositions.values())==self.extracted_rows and sum(self.comparison_counts.values())==self.candidates)
        require(self.candidates==self.dispositions["FULLY_CONSISTENT_CANDIDATE"] and self.candidates+self.noncandidate_rows==self.extracted_rows)
        return self


class EvidenceError(ValueError):
    pass


def require(ok):
    if not ok: raise EvidenceError("Staged evidence or accepted records inconsistent.")


def read_private(path,limit):
    require(path.is_file() and not path.is_symlink() and 0<path.stat().st_size<=limit)
    blob=path.read_bytes()
    require(0<len(blob)<=limit)
    return blob,hashlib.sha256(blob).hexdigest()


def validate_artifact(root,stage_id,request,*,include_records=False):
    verify_parser_sources()
    kind=request.run_kind
    if kind=="SCANNED": verify_body_sources()
    folder=root/("extraction-runs" if kind=="DIGITAL" else "scan-body-runs")
    source=root/(stage_id+".pdf")
    require(not root.is_symlink() and not folder.is_symlink() and not source.is_symlink()
            and source.is_file() and 0<source.stat().st_size<=MAX_BYTES and file_digest(source)==stage_id)
    artifact_path=folder/(request.run_id+".json")
    blob,digest=read_private(artifact_path,MAX_RUN_BYTES)
    artifact=json.loads(blob)
    require(type(artifact) is dict and artifact.get("schema_version")==1
            and artifact.get("scope")=="within_one_uploaded_pdf_only")
    if kind=="DIGITAL":
        summary=ExtractionSummary.model_validate(artifact["summary"]).reconcile()
        require(summary.status=="DIGITAL_STAGED")
        coverage_blocked=summary.document_contains_unprocessed_pages or bool(summary.extraction_issue_counts)
    else:
        summary=BodyReport.model_validate(artifact["summary"]).reconcile()
        header_dir=root/"scan-header-runs"
        require(not header_dir.is_symlink())
        header_path=header_dir/(summary.header_run_id+".json")
        _,header_sha=read_private(header_path,MAX_REPORT_BYTES)
        require(artifact.get("source_headers_attested") is True and artifact.get("header_report_sha256")==header_sha)
        header=load_header(header_path,stage_id,summary.header_run_id,summary.semester)
        require(header.pages==summary.pages and sum(p.rows-1 for p in header.page_reports)==summary.extracted_rows)
        coverage_blocked=False
    require((summary.stage_id,summary.run_id)==(stage_id,request.run_id) and summary.extracted_rows>0)
    originals,entries=artifact["original_records"],artifact["entries"]
    require(isinstance(originals,list) and isinstance(entries,list)
            and len(originals)==len(entries)==summary.extracted_rows<=MAX_ROWS)
    from backend.validation.result_validator import validate_record
    from backend.integration.unified_dataset import route_records
    raw=copy.deepcopy(originals)
    for row in raw:
        s=row["source"]
        require(row.get("semester")==summary.semester and s.get("sha256")==stage_id and s.get("file")==source.name
                and type(s.get("page")) is int and 1<=s["page"]<=summary.pages
                and type(s.get("row")) is int and s["row"]>=0 and "validation" not in row)
    identities=Counter((r["semester"],r.get("registration_no")) for r in raw)
    routed=[]
    for row in raw:
        if kind=="SCANNED":
            ready=(row.get("prevalidation_status")=="READY_FOR_VALIDATION" and row.get("review_reasons")==[]
                   and isinstance(row.get("registration_no"),str)
                   and identities[(row["semester"],row.get("registration_no"))]==1)
            if not ready:
                routed.append(("SCANNED_HELD",row));continue
            row["validation"]=validate_record(row,duplicate=False)
            routed.append(("SCANNED_VALIDATED",row))
        else:
            row["validation"]=validate_record(row,duplicate=identities[(row["semester"],row.get("registration_no"))]>1)
            routed.append(("DIGITAL_VALIDATED",row))
    reproduced=route_records(routed)
    require(reproduced==entries)
    dispositions=Counter(e["disposition"] for e in reproduced)
    require(all(dispositions.get(d,0)==summary.dispositions[d] for d in DISPOSITIONS) and not(set(dispositions)-set(DISPOSITIONS)))
    candidates=[e["record"] for e in reproduced if e["disposition"]=="FULLY_CONSISTENT_CANDIDATE"]
    require(len(candidates)<=MAX_CANDIDATES)
    for r in candidates:
        require(isinstance(r.get("registration_no"),str) and re.fullmatch(r"[0-9]{7,10}",r["registration_no"]) is not None)
    require(len({r["registration_no"] for r in candidates})==len(candidates))
    require(file_digest(source)==stage_id and file_digest(artifact_path)==digest)
    result=(summary,candidates,digest,coverage_blocked)
    return (*result,[e["record"] for e in reproduced]) if include_records else result


def decimal(value,maximum=None):
    require(value is not None and not isinstance(value,bool))
    try: n=Decimal(str(value))
    except (InvalidOperation,ValueError): raise EvidenceError("Invalid metric.") from None
    require(n.is_finite() and n>=0 and (maximum is None or n<=maximum))
    return n


def subject_signature(code,credits,point,grade):
    require(isinstance(code,str) and isinstance(grade,str) and bool(grade.strip()) and type(credits) is int and credits>0)
    key=re.sub(r"\s+","",code).upper()
    require(bool(key) and len(key)<=40)
    return key,(credits,decimal(point,10),grade.strip().upper())


def staged_signature(row):
    subjects={}
    for s in row["subjects"]:
        require(s["status"]=="EXTRACTED")
        k,v=subject_signature(s["subject_code"],s["credits"],s["grade_point"],s["grade"])
        require(k not in subjects);subjects[k]=v
    require(bool(subjects) and all(row["summary"][k]["status"]=="EXTRACTED" for k in ("gp","sgpa","cgpa")))
    metrics=tuple(decimal(row["summary"][k]["value"],10 if k!="gp" else None) for k in ("gp","sgpa","cgpa"))
    return metrics,subjects


def fetch(cursor,sql,params):
    cursor.execute(sql,tuple(params))
    return cursor.fetchall()


def batches(items):
    for i in range(0,len(items),BATCH_SIZE):yield items[i:i+BATCH_SIZE]


def placeholders(chunk):return ",".join(["%s"]*len(chunk))


def compare_candidates(cursor,candidates,semester):
    counts=Counter();wanted={r["registration_no"]:staged_signature(r) for r in candidates}
    directory={}
    for chunk in batches(sorted(wanted)):
        rows=fetch(cursor,"SELECT student_id, registration_no FROM api_student_directory WHERE registration_no IN ("+
                   placeholders(chunk)+")",chunk)
        for r in rows:
            reg,sid=r["registration_no"],r["student_id"]
            require(reg in chunk and reg not in directory and type(sid) is int and sid>0);directory[reg]=sid
    require(len(set(directory.values()))==len(directory))
    semester_rows={};subjects={}
    for chunk in batches(sorted(directory.values())):
        rows=fetch(cursor,"SELECT student_id, semester_no, gp, sgpa, cgpa FROM api_student_semester_results "
                   "WHERE semester_no = %s AND student_id IN ("+placeholders(chunk)+")",[semester,*chunk])
        for r in rows:
            sid=r["student_id"]
            require(sid in chunk and r["semester_no"]==semester and sid not in semester_rows)
            semester_rows[sid]=tuple(decimal(r[k],10 if k!="gp" else None) for k in ("gp","sgpa","cgpa"))
            subjects[sid]={}
    for chunk in batches(sorted(semester_rows)):
        rows=fetch(cursor,"SELECT student_id, semester_no, subject_code, credits, grade_point, letter_grade "
                   "FROM api_student_subject_results WHERE semester_no = %s AND student_id IN ("+
                   placeholders(chunk)+")",[semester,*chunk])
        for r in rows:
            sid=r["student_id"]
            require(sid in chunk and r["semester_no"]==semester)
            key,val=subject_signature(r["subject_code"],r["credits"],r["grade_point"],r["letter_grade"])
            require(key not in subjects[sid]);subjects[sid][key]=val
    require(all(subjects[sid] for sid in semester_rows))
    for reg,signature in wanted.items():
        if reg not in directory:counts["NO_ACCEPTED_DIRECTORY_MATCH"]+=1;continue
        sid=directory[reg]
        if sid not in semester_rows:counts["DIRECTORY_MATCH_NO_ACCEPTED_SEMESTER"]+=1
        elif signature==(semester_rows[sid],subjects[sid]):counts["EXACT_ACCEPTED_RESULT_MATCH"]+=1
        else:counts["ACCEPTED_RESULT_CONFLICT"]+=1
    return counts


def preflight(root,stage_id,request,cursor_factory):
    summary,candidates,digest,coverage_blocked=validate_artifact(root,stage_id,request)
    if coverage_blocked:counts=Counter({"SOURCE_COVERAGE_REVIEW_REQUIRED":len(candidates)})
    elif candidates:
        with cursor_factory() as cursor:counts=compare_candidates(cursor,candidates,summary.semester)
    else:counts=Counter()
    folder=root/("extraction-runs" if request.run_kind=="DIGITAL" else "scan-body-runs")
    require(file_digest(folder/(request.run_id+".json"))==digest and file_digest(root/(stage_id+".pdf"))==stage_id)
    return PreflightReport(stage_id=stage_id,run_id=request.run_id,run_kind=request.run_kind,
        artifact_sha256=digest,semester=summary.semester,extracted_rows=summary.extracted_rows,
        dispositions=summary.dispositions,comparison_counts={k:counts.get(k,0) for k in OUTCOMES},
        candidates=len(candidates),noncandidate_rows=summary.extracted_rows-len(candidates)).reconcile()


def mount_preflight_routes(app:FastAPI,cursor_factory,require_admin,institution_id:int,*,enabled=False,storage_root=None):
    root=storage_root if storage_root is not None else stage_directory(institution_id)
    lock=asyncio.Lock()

    @app.post("/api/v1/admin/uploads/{stage_id}/preflight",response_model=PreflightReport,tags=["PDF staging"])
    async def check(body:PreflightRequest,stage_id:str=APIPath(pattern=ID_PATTERN),principal=Depends(require_admin)):
        if not enabled or principal.role!="ADMIN" or principal.institution_id!=institution_id:
            raise HTTPException(403,"Administrator access and enabled preflight required.")
        if lock.locked():raise HTTPException(429,"Another preflight is running.")
        async with lock:
            try:return await asyncio.to_thread(preflight,root,stage_id,body,cursor_factory)
            except (ValueError,TypeError,KeyError,OSError):
                raise HTTPException(409,"Staged evidence or accepted records could not be reconciled. No changes made.") from None
            except Exception:
                raise HTTPException(503,"Read-only preflight unavailable. No changes made.") from None

"""Step 96: read-only possible-collision audit of pending reviews and retained runs.

The absence of an identifiable collision is not a confirmation of identity,
enrollment, source authenticity or clearance to import. No rows are written.
"""
from __future__ import annotations
import asyncio
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from typing import Literal
from fastapi import Depends, FastAPI, HTTPException, Path as APIPath
from pydantic import BaseModel, ConfigDict, Field
from backend.api.upload_stage import MAX_BYTES, file_digest, stage_directory
from backend.api.upload_extract import (ID_PATTERN,RUN_PATTERN,MAX_RUN_BYTES,MAX_RUNS,
    MAX_RUN_TOTAL_BYTES,MAX_ROWS,ExtractionSummary)
from backend.api.upload_scan_body import BodyReport
from backend.api.upload_preflight import (PreflightRequest,validate_artifact,read_private,
    require,fetch,batches,placeholders)

MAX_RETAINED_ROWS=50000
PENDING=("OPEN","IN_PROGRESS")


class CollisionReport(BaseModel):
    model_config=ConfigDict(extra="forbid")
    stage_id:str=Field(pattern=ID_PATTERN)
    run_id:str=Field(pattern=RUN_PATTERN)
    run_kind:Literal["DIGITAL","SCANNED"]
    artifact_sha256:str=Field(pattern=ID_PATTERN)
    semester:int=Field(ge=1,le=8)
    extracted_rows:int=Field(ge=1,le=MAX_ROWS)
    identifiable_rows:int=Field(ge=0,le=MAX_ROWS)
    identity_unavailable_rows:int=Field(ge=0,le=MAX_ROWS)
    possible_pending_match_rows:int=Field(ge=0,le=MAX_ROWS)
    no_pending_identity_match_rows:int=Field(ge=0,le=MAX_ROWS)
    matched_pending_review_items:int=Field(ge=0)
    pending_items_with_incomplete_identity_or_semester:int=Field(ge=0)
    possible_other_upload_match_rows:int=Field(ge=0,le=MAX_ROWS)
    no_other_upload_identity_match_rows:int=Field(ge=0,le=MAX_ROWS)
    other_matching_source_documents:int=Field(ge=0,le=MAX_RUNS*2)
    other_source_documents_checked:int=Field(ge=0,le=MAX_RUNS*2)
    other_extracted_runs_checked:int=Field(ge=0,le=MAX_RUNS*2)
    repeated_same_source_runs:int=Field(ge=0,le=MAX_RUNS*2)
    same_source_other_semester_runs:int=Field(ge=0,le=MAX_RUNS*2)
    unprocessed_or_empty_runs:int=Field(ge=0,le=MAX_RUNS*2)
    coverage_review_runs:int=Field(ge=0,le=MAX_RUNS*2)
    retained_artifact_scope:Literal["retained_extraction_runs_only"]="retained_extraction_runs_only"
    pending_scope:Literal["possible_matches_from_unverified_pending_evidence"]="possible_matches_from_unverified_pending_evidence"
    independent_enrollment_verification:Literal["NOT_PERFORMED"]="NOT_PERFORMED"
    cohort_policy_verification:Literal["NOT_PERFORMED"]="NOT_PERFORMED"
    official_source_verification:Literal["NOT_PERFORMED"]="NOT_PERFORMED"
    eligible_for_import:Literal[0]=0
    import_enabled:Literal[False]=False
    academic_records_modified:Literal[False]=False

    def reconcile(self):
        require(self.identifiable_rows+self.identity_unavailable_rows==self.extracted_rows)
        require(self.possible_pending_match_rows+self.no_pending_identity_match_rows==self.identifiable_rows)
        require(self.possible_other_upload_match_rows+self.no_other_upload_identity_match_rows==self.identifiable_rows)
        require(self.other_matching_source_documents<=self.other_source_documents_checked<=self.other_extracted_runs_checked)
        require(self.same_source_other_semester_runs<=self.repeated_same_source_runs)
        require(self.coverage_review_runs<=self.other_extracted_runs_checked+self.repeated_same_source_runs)
        return self


def candidate_registration(record):
    reg=record.get("registration_no")
    return reg if isinstance(reg,str) and re.fullmatch(r"[0-9]{7,10}",reg) else None


def pending_matches(cursor,registration_counts,semester):
    # Counts are over possible, unverified registration candidates; null
    # semester is ambiguous and must not be treated as distinct.
    matches=defaultdict(set)
    review_ids=set()
    for chunk in batches(sorted(registration_counts)):
        rows=fetch(cursor,"SELECT review_id, registration_candidate, semester_candidate "
            "FROM api_review_evidence WHERE review_status IN ('OPEN','IN_PROGRESS') "
            "AND registration_candidate IN ("+placeholders(chunk)+") "
            "AND (semester_candidate = %s OR semester_candidate IS NULL)",[*chunk,semester])
        for row in rows:
            reg,rid,sem=row["registration_candidate"],row["review_id"],row["semester_candidate"]
            require(reg in chunk and type(rid) is int and rid>0 and rid not in review_ids and sem in (None,semester))
            review_ids.add(rid);matches[reg].add(rid)
    counts=fetch(cursor,"SELECT COUNT(*) AS n FROM api_review_evidence WHERE "
        "review_status IN ('OPEN','IN_PROGRESS') AND (registration_candidate IS NULL OR "
        "registration_candidate NOT REGEXP '^[0-9]{7,10}$' OR semester_candidate IS NULL "
        "OR semester_candidate < 1 OR semester_candidate > 8)",[])
    require(len(counts)==1 and type(counts[0]["n"]) is int and counts[0]["n"]>=0)
    return sum(registration_counts[r] for r in matches),len(review_ids),counts[0]["n"]


def inventories(root):
    files=[]
    for kind,folder_name in (("DIGITAL","extraction-runs"),("SCANNED","scan-body-runs")):
        folder=root/folder_name
        if not folder.exists():continue
        require(not folder.is_symlink() and folder.is_dir())
        # An unfinished concurrent extraction prevents a complete snapshot.
        require(not any(folder.glob(".processing-*.tmp")) and not any(folder.glob(".ocr-*.tmp")))
        entries=sorted(folder.glob("*.json"))
        require(len(entries)<=MAX_RUNS)
        size=0
        for p in entries:
            require(not p.is_symlink() and p.is_file() and re.fullmatch(RUN_PATTERN,p.stem)
                    and 0<p.stat().st_size<=MAX_RUN_BYTES)
            size+=p.stat().st_size
        require(size<=MAX_RUN_TOTAL_BYTES)
        files.extend((kind,p) for p in entries)
    return files


def check_retained(root,stage_id,request,semester,registration_counts,current_digest):
    # No use of the legacy data/raw or data/processed directories. Verify the
    # complete local inventory of retained completed runs, never raw grades
    # in the report. Comparing repeated runs of the same SHA is separate.
    initial=inventories(root)
    fingerprints={}
    sources=set();matching_sources=set();matched_regs=set()
    same=other_sem=others=empty=coverage=total=0
    for kind,path in initial:
        blob,digest=read_private(path,MAX_RUN_BYTES)
        artifact=json.loads(blob)
        require(artifact.get("schema_version")==1 and artifact.get("scope")=="within_one_uploaded_pdf_only")
        summary=(ExtractionSummary.model_validate(artifact["summary"]).reconcile() if kind=="DIGITAL"
                 else BodyReport.model_validate(artifact["summary"]).reconcile())
        require(summary.run_id==path.stem)
        fingerprints[path]=digest
        if kind==request.run_kind and path.stem==request.run_id:
            require(summary.stage_id==stage_id and digest==current_digest)
            continue
        # Step 92 deliberately retains held/empty classification runs. They
        # do not establish absence of collisions and are counted separately.
        if kind=="DIGITAL" and summary.status!="DIGITAL_STAGED":
            require(summary.extracted_rows==0 and artifact.get("entries")==[] and artifact.get("original_records")==[])
            source=root/(summary.stage_id+".pdf")
            require(not source.is_symlink() and source.is_file() and 0<source.stat().st_size<=MAX_BYTES
                    and file_digest(source)==summary.stage_id)
            empty+=1
            continue
        total+=summary.extracted_rows
        require(total<=MAX_RETAINED_ROWS)
        checked,_,verified_digest,coverage_blocked,records=validate_artifact(root,summary.stage_id,
            PreflightRequest(run_kind=kind,run_id=summary.run_id),include_records=True)
        require(verified_digest==digest and checked.model_dump()==summary.model_dump())
        if coverage_blocked:coverage+=1
        if summary.stage_id==stage_id:
            same+=1
            if summary.semester!=semester:other_sem+=1
            continue
        others+=1;sources.add(summary.stage_id)
        if summary.semester!=semester:continue
        hits={reg for r in records if (reg:=candidate_registration(r)) is not None and reg in registration_counts}
        if hits:
            matched_regs.update(hits);matching_sources.add(summary.stage_id)
    require(any(kind==request.run_kind and p.stem==request.run_id for kind,p in initial))
    # Detect publication or removal of an artifact during this audit.
    require(inventories(root)==initial)
    require(all(file_digest(p)==digest for p,digest in fingerprints.items()))
    return {"possible_other_upload_match_rows":sum(registration_counts[r] for r in matched_regs),
        "other_matching_source_documents":len(matching_sources),"other_source_documents_checked":len(sources),
        "other_extracted_runs_checked":others,"repeated_same_source_runs":same,
        "same_source_other_semester_runs":other_sem,"unprocessed_or_empty_runs":empty,
        "coverage_review_runs":coverage}


def audit(root,stage_id,request,cursor_factory):
    summary,_,digest,_,records=validate_artifact(root,stage_id,request,include_records=True)
    registrations=Counter(reg for r in records if (reg:=candidate_registration(r)) is not None)
    identifiable=sum(registrations.values())
    with cursor_factory() as cursor:
        pending,matched_items,incomplete=pending_matches(cursor,registrations,summary.semester)
    retained=check_retained(root,stage_id,request,summary.semester,registrations,digest)
    require(file_digest(root/(stage_id+".pdf"))==stage_id)
    return CollisionReport(stage_id=stage_id,run_id=request.run_id,run_kind=request.run_kind,
      artifact_sha256=digest,semester=summary.semester,extracted_rows=summary.extracted_rows,
      identifiable_rows=identifiable,identity_unavailable_rows=summary.extracted_rows-identifiable,
      possible_pending_match_rows=pending,no_pending_identity_match_rows=identifiable-pending,
      matched_pending_review_items=matched_items,pending_items_with_incomplete_identity_or_semester=incomplete,
      no_other_upload_identity_match_rows=identifiable-retained["possible_other_upload_match_rows"],
      **retained).reconcile()


def mount_collision_routes(app:FastAPI,cursor_factory,require_admin,institution_id:int,*,enabled=False,storage_root=None):
    root=storage_root if storage_root is not None else stage_directory(institution_id)
    lock=asyncio.Lock()

    @app.post("/api/v1/admin/uploads/{stage_id}/collisions",response_model=CollisionReport,tags=["PDF staging"])
    async def check(body:PreflightRequest,stage_id:str=APIPath(pattern=ID_PATTERN),principal=Depends(require_admin)):
        if not enabled or principal.role!="ADMIN" or principal.institution_id!=institution_id:
            raise HTTPException(403,"Administrator scope and enabled collision checks required.")
        if lock.locked():raise HTTPException(429,"Another collision audit is running.")
        async with lock:
            try:return await asyncio.to_thread(audit,root,stage_id,body,cursor_factory)
            except (ValueError,TypeError,KeyError,OSError):
                raise HTTPException(409,"Staged inventory or pending evidence did not reconcile. No changes made.") from None
            except Exception:
                raise HTTPException(503,"Read-only collision audit unavailable. No changes made.") from None

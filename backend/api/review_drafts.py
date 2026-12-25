"""AcademiQ v2: administrator-only correction draft API.

Run the local smoke test after starting backend.api.main:
    python -m backend.api.review_drafts --smoke-test

Draft persistence is behind an explicit server-side flag (off by default).
Approval is not exposed.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from getpass import getpass, GetPassWarning
from datetime import datetime
import json
import logging
import os
import sys
from typing import Literal
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
import warnings

from fastapi import Depends, FastAPI, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field

from backend.database.connection import DatabaseConfig, connect
from backend.api.auth import Principal
from backend.api.reviews import MAX_ID, ReviewNotFound, ReviewStatus, fetch, read_evidence, utc
from backend.api.review_workflow import (
    ACCOUNT, INSTITUTION, DraftInput, DraftSubject, DecimalGP, DecimalGrade,
    validate_draft, verify_review_database,
)

logger = logging.getLogger("academiq.review_drafts")
UINT_MAX = 4294967295


class DraftState(BaseModel):
    review_id: int = Field(gt=0)
    review_status: ReviewStatus
    current_revision: int = Field(ge=0, le=UINT_MAX)
    writes_enabled: bool = False
    approval_enabled: Literal[False] = False


class PreviewValidation(BaseModel):
    scope: Literal["PROVISIONAL_CORRECTION_DRAFT"]
    enrolled_subjects: int = Field(ge=0)
    not_enrolled_subjects: int = Field(ge=0)
    unresolved_subjects: int = Field(ge=0)
    calculated_gp: str | None
    calculated_sgpa: str | None
    gp_sgpa_arithmetic_consistent: bool
    blocking_issues: list[str]
    grade_mapping_verified: Literal[False] = False
    cgpa_verified: Literal[False] = False
    eligible_for_approval: Literal[False] = False
    writes_enabled: Literal[False] = False


class DraftPreview(BaseModel):
    review_id: int = Field(gt=0)
    current_revision: int = Field(ge=0, le=UINT_MAX)
    validation: PreviewValidation
    saved: Literal[False] = False


class StoredCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1]
    scope: Literal["PROVISIONAL_CORRECTION_DRAFT"]
    source_record_id: int = Field(gt=0)
    verified_against_source: Literal[True]
    subjects: list[DraftSubject] = Field(min_length=1, max_length=300)
    gp: DecimalGP | None
    sgpa: DecimalGrade | None
    cgpa: DecimalGrade | None


class StoredDraftRecord(BaseModel):
    correction_id: int = Field(gt=0)
    revision_no: int = Field(gt=0, le=UINT_MAX)
    candidate: StoredCandidate
    validation: PreviewValidation
    source_document_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    evidence_note: str = Field(min_length=10, max_length=512)
    created_at: datetime


class DraftLatest(BaseModel):
    state: DraftState
    draft: StoredDraftRecord | None


class DraftSaved(BaseModel):
    saved: Literal[True] = True
    review_id: int = Field(gt=0)
    correction_id: int = Field(gt=0)
    revision_no: int = Field(gt=0, le=UINT_MAX)
    review_status: Literal["IN_PROGRESS"] = "IN_PROGRESS"
    eligible_for_approval: Literal[False] = False


class ForbiddenScope(Exception):
    pass


def review_config(*, prompt: bool = False) -> DatabaseConfig:
    password = os.environ.get("ACADEMIQ_REVIEW_DB_PASSWORD")
    if not password and prompt:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("AcademiQ REVIEW database password: ")
    if not password:
        raise RuntimeError("The review database password is required.")
    return DatabaseConfig(password=password, user=ACCOUNT)


@contextmanager
def review_cursor(config: DatabaseConfig):
    if config.user != ACCOUNT:
        raise ValueError("Use only the dedicated review account.")
    connection = connect(config)
    cursor = None
    try:
        connection.start_transaction(isolation_level="REPEATABLE READ", readonly=True)
        cursor = connection.cursor(dictionary=True)
        yield cursor
    finally:
        try:
            if cursor is not None:
                cursor.close()
        finally:
            try:
                connection.rollback()
            finally:
                connection.close()


def verify_draft_startup(config: DatabaseConfig, institution_id: int, expected_pending: int):
    if config.user != ACCOUNT:
        raise ValueError("Wrong review account.")
    readiness = verify_review_database(config.password)
    if readiness["pending"] != expected_pending:
        raise RuntimeError("Review database pending count does not reconcile.")
    with review_cursor(config) as cursor:
        rows = fetch(cursor, """SELECT institution_id FROM api_auth_institution
                                WHERE institution_code = %s""", (INSTITUTION,))
        if rows != [{"institution_id": institution_id}]:
            raise RuntimeError("Review database and authentication institution mismatch.")


def check_admin(cursor, principal: Principal, institution_id: int):
    if principal.role != "ADMIN" or principal.institution_id != institution_id or principal.student_id is not None:
        raise ForbiddenScope()
    # Recheck the current account in the review transaction, without reading hashes.
    rows = fetch(cursor, """SELECT auth_user_id, auth_version, username, role_code,
                              student_id, is_active
                            FROM auth_users WHERE institution_id = %s
                            AND auth_user_id = %s""",
                 (institution_id, principal.auth_user_id))
    if len(rows) != 1:
        raise ForbiddenScope()
    row = rows[0]
    if (row["auth_user_id"] != principal.auth_user_id
            or row["auth_version"] != principal.auth_version
            or row["username"] != principal.username
            or row["role_code"] != "ADMIN" or row["student_id"] is not None
            or row["is_active"] != 1):
        raise ForbiddenScope()


def scoped_state(cursor, institution_id: int, review_id: int, *,
                 writes_enabled: bool = False) -> tuple[DraftState, int]:
    queue = fetch(cursor, """SELECT review_id, source_record_id, review_status
                             FROM review_queue WHERE institution_id = %s AND review_id = %s""",
                  (institution_id, review_id))
    if not queue:
        raise ReviewNotFound()
    if len(queue) != 1 or queue[0]["review_id"] != review_id:
        raise RuntimeError("Review identity mismatch.")
    row = queue[0]
    revisions = fetch(cursor, """SELECT COALESCE(MAX(revision_no),0) AS current_revision
                                 FROM review_corrections
                                 WHERE institution_id = %s AND review_id = %s""",
                      (institution_id, review_id))
    if len(revisions) != 1:
        raise RuntimeError("Review revision lookup failed.")
    revision = revisions[0]["current_revision"]
    state = DraftState(review_id=review_id, review_status=row["review_status"],
                       current_revision=revision, writes_enabled=writes_enabled)
    return state, row["source_record_id"]


def unavailable(exc):
    errno = getattr(exc, "errno", None)
    logger.warning("Draft preview unavailable: %s%s", type(exc).__name__,
                   f" ({errno})" if type(errno) is int else "")
    return HTTPException(status_code=503, detail="Draft preview unavailable.")


def read_latest(cursor, institution_id: int, review_id: int, *, writes_enabled: bool) -> DraftLatest:
    state, source_record_id = scoped_state(cursor, institution_id, review_id,
                                           writes_enabled=writes_enabled)
    if state.current_revision == 0:
        return DraftLatest(state=state, draft=None)
    rows = fetch(cursor, """SELECT correction_id, revision_no, candidate_json, validation_json,
                              source_document_sha256, evidence_note, created_at
                           FROM review_corrections WHERE institution_id = %s
                             AND review_id = %s AND revision_no = %s""",
                 (institution_id, review_id, state.current_revision))
    if len(rows) != 1 or rows[0]["revision_no"] != state.current_revision:
        raise RuntimeError("Stored draft identity mismatch.")
    row = rows[0]
    candidate = StoredCandidate.model_validate(json.loads(row["candidate_json"])
                    if isinstance(row["candidate_json"], (str, bytes, bytearray)) else row["candidate_json"])
    validation = PreviewValidation.model_validate(json.loads(row["validation_json"])
                    if isinstance(row["validation_json"], (str, bytes, bytearray)) else row["validation_json"])
    evidence = read_evidence(cursor, review_id)
    if (candidate.source_record_id != source_record_id
            or evidence.source_record_id != source_record_id
            or row["source_document_sha256"] != evidence.source.sha256
            or evidence.review_status != state.review_status):
        raise RuntimeError("Stored draft evidence mismatch.")
    return DraftLatest(state=state,draft=StoredDraftRecord(
        correction_id=row["correction_id"], revision_no=row["revision_no"],
        candidate=candidate, validation=validation,
        source_document_sha256=row["source_document_sha256"],
        evidence_note=row["evidence_note"], created_at=utc(row["created_at"])))


def mount_draft_routes(app: FastAPI, config: DatabaseConfig, require_admin, institution_id: int,
                       *, writes_enabled: bool = False):
    if (type(institution_id) is not int or institution_id <= 0
            or config.user != ACCOUNT or type(writes_enabled) is not bool):
        raise ValueError("Invalid draft service configuration.")
    # Import lazily: the transaction module reuses this module's scope checks.
    from backend.api import review_writer as writer

    @app.get("/api/v1/admin/reviews/{review_id}/draft-state",
             response_model=DraftState, tags=["Admin correction drafts"])
    def draft_state(review_id: int = Path(gt=0, le=MAX_ID),
                    principal: Principal = Depends(require_admin)):
        try:
            with review_cursor(config) as cursor:
                check_admin(cursor, principal, institution_id)
                state, _ = scoped_state(cursor, institution_id, review_id, writes_enabled=writes_enabled)
                return state
        except ForbiddenScope:
            raise HTTPException(status_code=403, detail="Administrator access required.") from None
        except ReviewNotFound:
            raise HTTPException(status_code=404, detail="Review item not found.") from None
        except Exception as exc:
            raise unavailable(exc) from None

    @app.post("/api/v1/admin/reviews/{review_id}/draft-preview",
              response_model=DraftPreview, tags=["Admin correction drafts"])
    def draft_preview(body: DraftInput, review_id: int = Path(gt=0, le=MAX_ID),
                      principal: Principal = Depends(require_admin)):
        try:
            with review_cursor(config) as cursor:
                check_admin(cursor, principal, institution_id)
                state, source_record_id = scoped_state(cursor, institution_id, review_id, writes_enabled=writes_enabled)
                if state.review_status not in {"OPEN", "IN_PROGRESS"}:
                    raise HTTPException(status_code=409, detail="Review item is closed.")
                if body.expected_revision != state.current_revision:
                    raise HTTPException(status_code=409, detail="Draft revision changed; refresh the draft state.")
                # Evidence view is read only, and the review ID was scoped above.
                evidence = read_evidence(cursor, review_id)
                if (evidence.source_record_id != source_record_id
                        or evidence.review_status != state.review_status):
                    raise RuntimeError("Evidence and scoped review metadata do not match.")
                result = validate_draft(evidence.model_dump(mode="python"), body)
                return DraftPreview(review_id=review_id, current_revision=state.current_revision,
                                    validation=PreviewValidation.model_validate(result))
        except HTTPException:
            raise
        except ForbiddenScope:
            raise HTTPException(status_code=403, detail="Administrator access required.") from None
        except ReviewNotFound:
            raise HTTPException(status_code=404, detail="Review item not found.") from None
        except Exception as exc:
            raise unavailable(exc) from None


    @app.get("/api/v1/admin/reviews/{review_id}/draft-latest",
             response_model=DraftLatest, tags=["Admin correction drafts"])
    def latest_draft(review_id: int = Path(gt=0, le=MAX_ID),
                     principal: Principal = Depends(require_admin)):
        try:
            with review_cursor(config) as cursor:
                check_admin(cursor, principal, institution_id)
                return read_latest(cursor, institution_id, review_id,
                                   writes_enabled=writes_enabled)
        except ForbiddenScope:
            raise HTTPException(status_code=403, detail="Administrator access required.") from None
        except ReviewNotFound:
            raise HTTPException(status_code=404, detail="Review item not found.") from None
        except Exception as exc:
            raise unavailable(exc) from None

    @app.post("/api/v1/admin/reviews/{review_id}/drafts",
              response_model=DraftSaved, status_code=201, tags=["Admin correction drafts"])
    def save_new_draft(body: DraftInput, review_id: int = Path(gt=0, le=MAX_ID),
                       principal: Principal = Depends(require_admin)):
        if (principal.role != "ADMIN" or principal.institution_id != institution_id
                or principal.student_id is not None):
            raise HTTPException(status_code=403, detail="Administrator access required.")
        if not writes_enabled:
            # No writer connection or transaction is opened on the disabled path.
            raise HTTPException(status_code=403, detail="Draft saving is disabled.")
        try:
            receipt = writer.save_draft(config, institution_id, review_id, principal,
                                        body, writes_enabled=True)
            return DraftSaved(review_id=receipt.review_id, correction_id=receipt.correction_id,
                              revision_no=receipt.revision_no)
        except (ForbiddenScope, writer.DraftWritesDisabled):
            raise HTTPException(status_code=403, detail="Draft saving not permitted.") from None
        except ReviewNotFound:
            raise HTTPException(status_code=404, detail="Review item not found.") from None
        except writer.DraftConflict:
            raise HTTPException(status_code=409, detail="Review or draft state changed; refresh before retrying.") from None
        except writer.DraftUnsafe as exc:
            raise HTTPException(status_code=422, detail={"message":"Draft cannot be saved.",
                                 "blocking_issues":list(exc.issues)}) from None
        except (writer.CommitOutcomeUnknown, writer.RollbackOutcomeUnknown):
            raise HTTPException(status_code=503, detail="Save outcome uncertain. Reload draft state before retrying.") from None
        except Exception as exc:
            raise unavailable(exc) from None


# The smoke test sends requests only to the local development service.
# It never prints credentials, tokens, student IDs, grades or evidence JSON.
BASE = "http://127.0.0.1:8000"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def smoke_test():
    opener = build_opener(ProxyHandler({}), NoRedirect())
    token = None

    def request(path, method="GET", body=None, *, auth=True, expected=200):
        headers = {"Accept": "application/json"}
        if auth and token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, allow_nan=False).encode("utf-8")
        req = Request(BASE + path, data=data, headers=headers, method=method)
        try:
            with opener.open(req, timeout=30) as response:
                status = response.status
                raw = response.read()
        except HTTPError as exc:
            status = exc.code
            exc.close()
            raw = b""
        if status != expected:
            raise RuntimeError(f"Unexpected HTTP {status}; expected {expected}.")
        return json.loads(raw) if raw else None

    def require(condition, name):
        if not condition:
            raise RuntimeError("Smoke test failed: " + name)

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("Application admin password: ")
        login = request("/api/v1/auth/login", "POST",
                        {"username": "admin", "password": password}, auth=False)
        del password
        token = login["access_token"]
        del login
        me = request("/api/v1/auth/me")
        require(me["role"] == "ADMIN" and me["institution_code"] == INSTITUTION, "administrator scope")
        print("Authenticated administrator: PASSED")
        before_overview = request("/api/v1/overview")
        before_summary = request("/api/v1/admin/reviews/summary")
        page = request("/api/v1/admin/reviews?review_status=OPEN&limit=10")
        chosen = None
        for item in page["items"]:
            review_id = item["review_id"]
            path = f"/api/v1/admin/reviews/{review_id}"
            evidence = request(path + "/evidence")
            if 1 <= len(evidence["subjects"]) <= 300:
                chosen = (path, evidence)
                break
        if chosen is None:
            raise RuntimeError("No suitable open review for the unresolved-only test.")
        path, evidence = chosen
        state = request(path + "/draft-state")
        require(state["writes_enabled"] is False and state["approval_enabled"] is False, "writes disabled")
        print("Draft state retrieval: PASSED")
        latest_before = request(path + "/draft-latest")
        require(latest_before["state"] == state
                and (latest_before["draft"] is None if state["current_revision"] == 0
                     else latest_before["draft"]["revision_no"] == state["current_revision"]),
                "latest draft retrieval")
        print("Latest draft retrieval: PASSED")
        request(path + "/draft-latest", auth=False, expected=401)
        print("Unauthenticated latest-draft access blocked: PASSED")
        request(path + "/draft-state", auth=False, expected=401)
        print("Unauthenticated access blocked: PASSED")

        # Intentionally unresolved-only. No grade is supplied or changed.
        body = {
            "expected_revision": state["current_revision"],
            "source_document_sha256": evidence["source"]["sha256"],
            "evidence_note": "Read-only smoke test; no evidence verification claimed.",
            "verified_against_source": False,
            "subjects": [{"subject_index": sub["subject_index"], "decision": "UNRESOLVED"}
                         for sub in evidence["subjects"]],
            "gp": None, "sgpa": None, "cgpa": None,
        }
        del evidence, chosen
        result = request(path + "/draft-preview", "POST", body)
        v = result["validation"]
        require(result["saved"] is False and v["eligible_for_approval"] is False
                and v["writes_enabled"] is False and v["calculated_sgpa"] is None
                and v["enrolled_subjects"] == 0
                and v["unresolved_subjects"] == len(body["subjects"])
                and "UNRESOLVED_SUBJECTS" in v["blocking_issues"]
                and "SOURCE_CHECK_NOT_ATTESTED" in v["blocking_issues"], "unresolved draft blocked")
        print("Unresolved-only correction preview: PASSED")
        # This body explicitly lacks the source inspection attestation, so even
        # a mistakenly enabled writer would independently reject it.
        request(path + "/drafts", "POST", body, expected=403)
        print("Disabled draft-save endpoint blocked: PASSED")
        request(path + "/drafts", "POST", body, auth=False, expected=401)
        print("Unauthenticated draft saving blocked: PASSED")
        body["expected_revision"] += 1
        request(path + "/draft-preview", "POST", body, expected=409)
        print("Stale revision rejected: PASSED")
        request(path + "/draft-preview", "POST", body, auth=False, expected=401)
        print("Unauthenticated preview blocked: PASSED")
        require(request(path + "/draft-state") == state, "revision unchanged")
        require(request(path + "/draft-latest") == latest_before, "latest draft unchanged")
        require(request("/api/v1/overview") == before_overview, "academic totals unchanged")
        require(request("/api/v1/admin/reviews/summary") == before_summary, "review totals and history unchanged")
        print("Draft revision unchanged: PASSED")
        print("Academic totals and review history unchanged: PASSED")
        print("Accepted semester results:", before_overview["semester_results"])
        print("Pending reviews:", before_overview["pending_reviews"])
        print("REVIEW PREVIEW SMOKE TEST PASSED")
        print("No correction drafts saved. No academic records modified.")
    finally:
        if token:
            request("/api/v1/auth/logout", "POST", expected=204)
            token = None


def main():
    parser = argparse.ArgumentParser(description="Local review preview smoke test.")
    parser.add_argument("--smoke-test", action="store_true", required=True)
    parser.parse_args()
    try:
        smoke_test()
        return 0
    except (KeyboardInterrupt, EOFError):
        print("Smoke test cancelled.", file=sys.stderr)
        return 1
    except Exception as exc:
        # Exception messages from HTTP or DB libraries may contain private data.
        # Only our own explicitly sanitized HTTP status error is safe to print.
        message = str(exc)
        if type(exc) is RuntimeError and (
            message.startswith("Unexpected HTTP ") or message.startswith("Smoke test failed:")
            or message == "No suitable open review for the unresolved-only test."
        ):
            print("SMOKE TEST STOPPED:", message, file=sys.stderr)
        else:
            print("SMOKE TEST STOPPED:", type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

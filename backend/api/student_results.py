"""Read-only, institution-scoped accepted student results for AcademiQ v2."""
from __future__ import annotations

from decimal import Decimal
import logging
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field

from backend.api.auth import Principal

logger = logging.getLogger("academiq.student_results")

DIRECTORY_FIELDS = "student_id, registration_no, accepted_semesters"
SEARCH_SQL = f"""
SELECT {DIRECTORY_FIELDS}
FROM api_student_directory
WHERE LEFT(registration_no, CHAR_LENGTH(%s)) = %s
ORDER BY registration_no, student_id
LIMIT %s OFFSET %s
"""
DIRECTORY_SQL = f"""
SELECT {DIRECTORY_FIELDS}
FROM api_student_directory
WHERE student_id = %s
"""
SEMESTER_SQL = """
SELECT student_id, semester_no, gp, sgpa, cgpa, approval_method
FROM api_student_semester_results
WHERE student_id = %s
ORDER BY semester_no
"""
SUBJECT_SQL = """
SELECT student_id, semester_no, subject_code, credits, grade_point, letter_grade
FROM api_student_subject_results
WHERE student_id = %s
ORDER BY semester_no, subject_code
"""


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    registration_prefix: str = Field(min_length=3, max_length=64,
                                     pattern=r"^[A-Za-z0-9._-]+$")
    limit: int = Field(default=20, strict=True, ge=1, le=50)
    offset: int = Field(default=0, strict=True, ge=0, le=10000)


class DirectoryEntry(BaseModel):
    student_id: int = Field(gt=0)
    registration_no: str = Field(min_length=1, max_length=64)
    accepted_semesters: int = Field(gt=0)


class SearchResponse(BaseModel):
    scope: Literal["accepted_results_only"] = "accepted_results_only"
    students: list[DirectoryEntry]
    returned: int = Field(ge=0)
    has_more: bool
    next_offset: int | None


class SubjectResult(BaseModel):
    subject_code: str = Field(min_length=1, max_length=40)
    credits: int = Field(gt=0)
    grade_point: Decimal = Field(ge=0, le=10)
    letter_grade: str = Field(min_length=1, max_length=16)


class SemesterHeader(BaseModel):
    semester_no: int = Field(gt=0)
    gp: Decimal = Field(ge=0)
    sgpa: Decimal = Field(ge=0, le=10)
    cgpa: Decimal = Field(ge=0, le=10)
    approval_method: Literal["AUTO_VALIDATED", "MANUAL_REVIEW"]


class SemesterResult(SemesterHeader):
    subjects: list[SubjectResult] = Field(min_length=1)


class StudentResults(BaseModel):
    scope: Literal["accepted_results_only"] = "accepted_results_only"
    student_id: int = Field(gt=0)
    registration_no: str = Field(min_length=1, max_length=64)
    accepted_semester_count: int = Field(gt=0)
    semesters: list[SemesterResult] = Field(min_length=1)


class StudentNotFound(Exception):
    pass


def fetch(cursor, sql, params=()):
    cursor.execute(sql, params)
    return cursor.fetchall()


def verify_student_views(cursor, overview):
    """Run under the restricted API account during startup."""
    checks = (
        ("SELECT COUNT(*) AS n FROM api_student_directory", overview.students),
        ("SELECT COUNT(*) AS n FROM api_student_semester_results", overview.semester_results),
        ("SELECT COUNT(*) AS n FROM api_student_subject_results", overview.subject_results),
    )
    for sql, expected in checks:
        rows = fetch(cursor, sql)
        if len(rows) != 1 or rows[0]["n"] != expected:
            raise RuntimeError("Student result view counts do not reconcile.")


def search_students(cursor, request: SearchRequest) -> SearchResponse:
    prefix = request.registration_prefix
    # LEFT comparison treats '_' literally, not as a LIKE wildcard.
    rows = fetch(cursor, SEARCH_SQL, (prefix, prefix, request.limit + 1, request.offset))
    if len(rows) > request.limit + 1:
        raise RuntimeError("Student search exceeded its bound.")
    entries = [DirectoryEntry.model_validate(row) for row in rows]
    if len({entry.student_id for entry in entries}) != len(entries):
        raise RuntimeError("Repeated student directory identity.")
    more = len(entries) > request.limit
    page = entries[:request.limit]
    return SearchResponse(students=page, returned=len(page), has_more=more,
                          next_offset=request.offset + request.limit if more else None)


def get_student_results(cursor, student_id: int) -> StudentResults:
    rows = fetch(cursor, DIRECTORY_SQL, (student_id,))
    if not rows:
        raise StudentNotFound()
    if len(rows) != 1:
        raise RuntimeError("Repeated student directory identity.")
    student = DirectoryEntry.model_validate(rows[0])
    if student.student_id != student_id:
        raise RuntimeError("Student directory scope mismatch.")

    semester_rows = fetch(cursor, SEMESTER_SQL, (student_id,))
    if len(semester_rows) != student.accepted_semesters:
        raise RuntimeError("Student semester count mismatch.")
    headers = {}
    subjects = {}
    for row in semester_rows:
        if row["student_id"] != student_id:
            raise RuntimeError("Semester scope mismatch.")
        header = SemesterHeader.model_validate(row)
        if header.semester_no in headers:
            raise RuntimeError("Duplicate accepted semester.")
        headers[header.semester_no] = header
        subjects[header.semester_no] = {}

    for row in fetch(cursor, SUBJECT_SQL, (student_id,)):
        semester = row["semester_no"]
        if row["student_id"] != student_id or semester not in headers:
            raise RuntimeError("Subject scope mismatch.")
        subject = SubjectResult.model_validate(row)
        if subject.subject_code in subjects[semester]:
            raise RuntimeError("Duplicate accepted subject.")
        subjects[semester][subject.subject_code] = subject

    # Do not fabricate missing semesters or subject grades.
    semesters = [
        SemesterResult(**header.model_dump(), subjects=list(subjects[number].values()))
        for number, header in headers.items()
    ]
    return StudentResults(student_id=student_id, registration_no=student.registration_no,
                          accepted_semester_count=len(semesters), semesters=semesters)


def unavailable(exc):
    errno = getattr(exc, "errno", None)
    logger.warning("Student results unavailable: %s%s", type(exc).__name__,
                   f" ({errno})" if type(errno) is int else "")
    return HTTPException(status_code=503, detail="Student results unavailable.")


def mount_student_routes(app: FastAPI, cursor_factory, require_principal,
                         require_admin, institution_id: int):
    """Use the existing auth dependencies and API-account read-only cursor."""
    if type(institution_id) is not int or institution_id <= 0:
        raise ValueError("Invalid institution scope.")

    def check_scope(principal: Principal, role: str):
        if principal.institution_id != institution_id or principal.role != role:
            raise HTTPException(status_code=403, detail="Access denied.")

    def detail(student_id):
        try:
            with cursor_factory() as cursor:
                return get_student_results(cursor, student_id)
        except StudentNotFound:
            raise HTTPException(status_code=404, detail="Accepted student results not found.") from None
        except Exception as exc:
            raise unavailable(exc) from None

    @app.post("/api/v1/admin/students/search", response_model=SearchResponse,
              tags=["Student results"])
    def admin_search(body: SearchRequest,
                     principal: Principal = Depends(require_admin)):
        check_scope(principal, "ADMIN")
        try:
            with cursor_factory() as cursor:
                return search_students(cursor, body)
        except Exception as exc:
            raise unavailable(exc) from None

    @app.get("/api/v1/admin/students/{student_id}/results", response_model=StudentResults,
             tags=["Student results"])
    def admin_results(student_id: int = Path(gt=0, le=18446744073709551615),
                      principal: Principal = Depends(require_admin)):
        check_scope(principal, "ADMIN")
        return detail(student_id)

    @app.get("/api/v1/students/me/results", response_model=StudentResults,
             tags=["Student results"])
    def my_results(principal: Principal = Depends(require_principal)):
        check_scope(principal, "STUDENT")
        if type(principal.student_id) is not int or principal.student_id <= 0:
            raise HTTPException(status_code=403, detail="Access denied.")
        return detail(principal.student_id)

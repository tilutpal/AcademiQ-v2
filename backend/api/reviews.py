"""AcademiQ v2: administrator-only, read-only review queue and evidence."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
import re
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Path, Query
from pydantic import BaseModel, Field, field_validator

from backend.api.auth import Principal

logger = logging.getLogger("academiq.reviews")
MAX_ID = 18446744073709551615
ReviewStatus = Literal["OPEN", "IN_PROGRESS", "APPROVED", "REJECTED"]
Disposition = Literal["FULLY_CONSISTENT_CANDIDATE", "VISIBLE_GRADES_ONLY_REVIEW",
                      "REVIEW_REQUIRED", "HELD_BEFORE_VALIDATION"]
SourceKind = Literal["DIGITAL_VALIDATED", "SCANNED_VALIDATED", "SCANNED_HELD"]
EventType = Literal["OPENED", "ASSIGNED", "CORRECTED", "APPROVED", "REJECTED", "REOPENED"]
STATUSES = ("OPEN", "IN_PROGRESS", "APPROVED", "REJECTED")
DISPOSITIONS = ("FULLY_CONSISTENT_CANDIDATE", "VISIBLE_GRADES_ONLY_REVIEW",
                "REVIEW_REQUIRED", "HELD_BEFORE_VALIDATION")
QUEUE_FIELDS = """review_id, review_status, source_kind, disposition,
    semester_candidate, validation_status, integration_review_reasons,
    source_document_id, source_page, source_row, opened_at, updated_at"""
HISTORY_FIELDS = """review_event_id, review_id, event_type, previous_status,
    new_status, event_at"""


def utc(value: datetime) -> datetime:
    # The existing connection module sets the MySQL session time zone to UTC.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class ReviewSummary(BaseModel):
    scope: Literal["review_metadata_only"] = "review_metadata_only"
    total_reviews: int = Field(ge=0)
    pending_reviews: int = Field(ge=0)
    status_counts: dict[ReviewStatus, int]
    pending_by_disposition: dict[Disposition, int]
    history_events: int = Field(ge=0)


class ReviewItem(BaseModel):
    review_id: int = Field(gt=0)
    review_status: ReviewStatus
    source_kind: SourceKind
    disposition: Disposition
    semester_candidate: int | None
    validation_status: str | None
    integration_review_reasons: list[str]
    source_document_id: int = Field(gt=0)
    source_page: int = Field(ge=1)
    source_row: int = Field(ge=0)
    opened_at: datetime
    updated_at: datetime

    @field_validator("integration_review_reasons", mode="before")
    @classmethod
    def parse_reason_codes(cls, value):
        if isinstance(value, (str, bytes, bytearray)):
            value = json.loads(value)
        if not isinstance(value, list) or any(
            not isinstance(v, str) or re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", v) is None
            for v in value
        ):
            raise ValueError("Expected integration reason codes.")
        return value

    @field_validator("opened_at", "updated_at")
    @classmethod
    def normalize_utc(cls, value):
        return utc(value)


class ReviewPage(BaseModel):
    scope: Literal["review_metadata_only"] = "review_metadata_only"
    items: list[ReviewItem]
    returned: int = Field(ge=0)
    has_more: bool
    next_offset: int | None


class ReviewEvent(BaseModel):
    review_event_id: int = Field(gt=0)
    review_id: int = Field(gt=0)
    event_type: EventType
    previous_status: ReviewStatus | None
    new_status: ReviewStatus
    event_at: datetime

    @field_validator("event_at")
    @classmethod
    def normalize_utc(cls, value):
        return utc(value)


class HistoryPage(BaseModel):
    scope: Literal["review_metadata_only"] = "review_metadata_only"
    review_id: int = Field(gt=0)
    events: list[ReviewEvent]
    returned: int = Field(ge=0)
    has_more: bool
    next_offset: int | None


class ReviewNotFound(Exception):
    pass


def fetch(cursor, sql, params=()):
    cursor.execute(sql, params)
    return cursor.fetchall()


def count(cursor, sql, params=()):
    rows = fetch(cursor, sql, params)
    if len(rows) != 1 or type(rows[0]["n"]) is not int or rows[0]["n"] < 0:
        raise RuntimeError("Invalid review count.")
    return rows[0]["n"]


def read_summary(cursor) -> ReviewSummary:
    status_counts = dict.fromkeys(STATUSES, 0)
    dispositions = dict.fromkeys(DISPOSITIONS, 0)
    for row in fetch(cursor, """SELECT review_status, COUNT(*) AS n
                               FROM api_review_queue GROUP BY review_status"""):
        key, n = row["review_status"], row["n"]
        if key not in status_counts or status_counts[key] != 0 or type(n) is not int or n <= 0:
            raise RuntimeError("Invalid review status aggregation.")
        status_counts[key] = n
    for row in fetch(cursor, """SELECT disposition, COUNT(*) AS n
                              FROM api_review_queue
                              WHERE review_status IN ('OPEN','IN_PROGRESS')
                              GROUP BY disposition"""):
        key, n = row["disposition"], row["n"]
        if key not in dispositions or dispositions[key] != 0 or type(n) is not int or n <= 0:
            raise RuntimeError("Invalid review disposition aggregation.")
        dispositions[key] = n
    pending = status_counts["OPEN"] + status_counts["IN_PROGRESS"]
    if pending != sum(dispositions.values()):
        raise RuntimeError("Review disposition counts do not reconcile.")
    total = sum(status_counts.values())
    history = count(cursor, "SELECT COUNT(*) AS n FROM api_review_history")
    if history < total:
        raise RuntimeError("Missing review history events.")
    return ReviewSummary(total_reviews=total, pending_reviews=pending,
                         status_counts=status_counts, pending_by_disposition=dispositions,
                         history_events=history)


def verify_review_views(cursor, expected_pending: int):
    summary = read_summary(cursor)
    if summary.pending_reviews != expected_pending:
        raise RuntimeError("Pending review counts do not reconcile.")
    # Exactly one original OPENED event per item, even after later review events.
    opened = count(cursor, """SELECT COUNT(*) AS n FROM api_review_history
                           WHERE event_type = 'OPENED'""")
    opened_items = count(cursor, """SELECT COUNT(DISTINCT review_id) AS n
                                  FROM api_review_history WHERE event_type = 'OPENED'""")
    orphans = count(cursor, """SELECT COUNT(*) AS n FROM api_review_history h
                            LEFT JOIN api_review_queue q ON h.review_id = q.review_id
                            WHERE q.review_id IS NULL""")
    if opened != summary.total_reviews or opened_items != summary.total_reviews or orphans:
        raise RuntimeError("Review history opening events do not reconcile.")
    verify_evidence_view(cursor, summary.total_reviews)


def page_result(rows, limit, offset):
    if len(rows) > limit + 1:
        raise RuntimeError("Review page exceeded its bound.")
    more = len(rows) > limit
    return rows[:limit], more, offset + limit if more else None


def read_reviews(cursor, review_status, disposition, source_kind, semester,
                 limit: int, offset: int) -> ReviewPage:
    # All clauses are fixed code; user-supplied values are SQL parameters.
    where, params = [], []
    for clause, value in (
        ("review_status = %s", review_status),
        ("disposition = %s", disposition),
        ("source_kind = %s", source_kind),
        ("semester_candidate = %s", semester),
    ):
        if value is not None:
            where.append(clause)
            params.append(value)
    sql = f"SELECT {QUEUE_FIELDS} FROM api_review_queue"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY review_id LIMIT %s OFFSET %s"
    params.extend((limit + 1, offset))
    raw = fetch(cursor, sql, tuple(params))
    data = [ReviewItem.model_validate(row) for row in raw]
    if len({r.review_id for r in data}) != len(data):
        raise RuntimeError("Repeated review identity.")
    if any((review_status is not None and r.review_status != review_status)
           or (disposition is not None and r.disposition != disposition)
           or (source_kind is not None and r.source_kind != source_kind)
           or (semester is not None and r.semester_candidate != semester)
           for r in data):
        raise RuntimeError("Review filter scope mismatch.")
    page, more, next_offset = page_result(data, limit, offset)
    return ReviewPage(items=page, returned=len(page), has_more=more, next_offset=next_offset)


def read_history(cursor, review_id: int, limit: int, offset: int) -> HistoryPage:
    exists = fetch(cursor, "SELECT review_id FROM api_review_queue WHERE review_id = %s",
                   (review_id,))
    if not exists:
        raise ReviewNotFound()
    if exists != [{"review_id": review_id}]:
        raise RuntimeError("Review identity mismatch.")
    data = [ReviewEvent.model_validate(row) for row in fetch(
        cursor, f"""SELECT {HISTORY_FIELDS} FROM api_review_history
                    WHERE review_id = %s ORDER BY event_at, review_event_id
                    LIMIT %s OFFSET %s""", (review_id, limit + 1, offset))]
    if ((offset == 0 and not data) or any(r.review_id != review_id for r in data)
            or len({r.review_event_id for r in data}) != len(data)):
        raise RuntimeError("Review history scope mismatch.")
    page, more, next_offset = page_result(data, limit, offset)
    return HistoryPage(review_id=review_id, events=page, returned=len(page),
                       has_more=more, next_offset=next_offset)


# Evidence is a deliberately limited projection of the immutable record_json.
# Unverified values remain candidates; never return hidden/masked grade values.
EvidenceValue = str | int | float | None
VISIBLE_VALUE_STATES = {"EXTRACTED", "REVIEW_REQUIRED", "INCOMPLETE"}


class EvidenceSource(BaseModel):
    document_id: int = Field(gt=0)
    filename: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    page: int = Field(ge=1)
    row: int = Field(ge=0)
    bbox: list[float] | None


class SubjectEvidence(BaseModel):
    subject_index: int = Field(ge=0)
    subject_code: EvidenceValue
    credits: EvidenceValue
    grade_candidate: EvidenceValue
    grade_point_candidate: EvidenceValue
    extraction_status: str | None
    bbox: list[float] | None


class SummaryEvidence(BaseModel):
    value_candidate: EvidenceValue
    extraction_status: str | None


class ReviewEvidence(BaseModel):
    scope: Literal["unverified_extraction_evidence"] = "unverified_extraction_evidence"
    review_id: int = Field(gt=0)
    source_record_id: int = Field(gt=0)
    review_status: ReviewStatus
    registration_candidate: str | None
    semester_candidate: int | None
    source_kind: SourceKind
    disposition: Disposition
    validation_status: str | None
    integration_review_reasons: list[str]
    source: EvidenceSource
    subjects: list[SubjectEvidence]
    summary: dict[str, SummaryEvidence]
    gp_check: str | None
    sgpa_check: str | None
    validation_issue_count: int | None
    format_warnings: list[str]

    @field_validator("integration_review_reasons", mode="before")
    @classmethod
    def parse_reason_codes(cls, value):
        return ReviewItem.parse_reason_codes(value)


def candidate_scalar(value) -> EvidenceValue:
    # Do not coerce OCR text, invent defaults, or serialize arbitrary objects.
    if type(value) is str and len(value) <= 256:
        return value
    if type(value) is int and abs(value) <= 10**12:
        return value
    if type(value) is float and math.isfinite(value) and abs(value) <= 10**12:
        return value
    return None


def candidate_status(value):
    if isinstance(value, dict):
        value = value.get("status")
    if isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", value):
        return value
    return None


def candidate_bbox(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    if not all(type(v) in (int, float) and math.isfinite(v) for v in value):
        return None
    return list(value)


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def subject_evidence(index: int, raw) -> SubjectEvidence:
    subject = object_or_empty(raw)
    status = candidate_status(subject.get("status"))
    visible = status in VISIBLE_VALUE_STATES
    return SubjectEvidence(
        subject_index=index,
        subject_code=candidate_scalar(subject.get("subject_code")),
        credits=candidate_scalar(subject.get("credits")),
        grade_candidate=candidate_scalar(subject.get("grade")) if visible else None,
        grade_point_candidate=candidate_scalar(subject.get("grade_point")) if visible else None,
        extraction_status=status, bbox=candidate_bbox(subject.get("bbox")),
    )


def summary_evidence(raw) -> SummaryEvidence:
    field = object_or_empty(raw)
    status = candidate_status(field.get("status"))
    return SummaryEvidence(
        value_candidate=candidate_scalar(field.get("value")) if status in VISIBLE_VALUE_STATES else None,
        extraction_status=status,
    )


def read_evidence(cursor, review_id: int) -> ReviewEvidence:
    rows = fetch(cursor, """SELECT review_id, review_status, source_record_id,
                 registration_candidate, semester_candidate, source_kind, disposition,
                 validation_status, integration_review_reasons, record_json,
                 source_document_id, original_filename, document_sha256,
                 source_page, source_row
                 FROM api_review_evidence WHERE review_id = %s""", (review_id,))
    if not rows:
        raise ReviewNotFound()
    if len(rows) != 1 or rows[0]["review_id"] != review_id:
        raise RuntimeError("Review evidence scope mismatch.")
    row = rows[0]
    record = row["record_json"]
    if isinstance(record, (str, bytes, bytearray)):
        record = json.loads(record)
    if not isinstance(record, dict):
        raise RuntimeError("Expected a source evidence object.")
    warnings = []
    subjects = record.get("subjects")
    if not isinstance(subjects, list):
        warnings.append("SUBJECT_LIST_UNAVAILABLE")
        subjects = []
    elif any(not isinstance(subject, dict) for subject in subjects):
        warnings.append("MALFORMED_SUBJECT_ENTRY")
    summary = record.get("summary")
    if not isinstance(summary, dict):
        warnings.append("SUMMARY_UNAVAILABLE")
    summary = object_or_empty(summary)
    validation = object_or_empty(record.get("validation"))
    source = object_or_empty(record.get("source"))
    issues = validation.get("issues")
    return ReviewEvidence(
        review_id=review_id, source_record_id=row["source_record_id"],
        review_status=row["review_status"], registration_candidate=row["registration_candidate"],
        semester_candidate=row["semester_candidate"], source_kind=row["source_kind"],
        disposition=row["disposition"], validation_status=row["validation_status"],
        integration_review_reasons=row["integration_review_reasons"],
        source=EvidenceSource(document_id=row["source_document_id"],
            filename=row["original_filename"], sha256=row["document_sha256"],
            page=row["source_page"], row=row["source_row"],
            bbox=candidate_bbox(source.get("bbox"))),
        subjects=[subject_evidence(i, s) for i, s in enumerate(subjects)],
        summary={name: summary_evidence(summary.get(name)) for name in ("gp", "sgpa", "cgpa")},
        gp_check=candidate_status(validation.get("gp_check")),
        sgpa_check=candidate_status(validation.get("sgpa_check")),
        validation_issue_count=len(issues) if isinstance(issues, list) else None,
        format_warnings=warnings,
    )


def verify_evidence_view(cursor, expected_total):
    rows = fetch(cursor, """SELECT COUNT(*) AS total, COUNT(DISTINCT review_id) AS reviews,
      COUNT(DISTINCT source_record_id) AS sources,
      COUNT(CASE WHEN JSON_TYPE(record_json) = 'OBJECT' THEN 1 END) AS objects
      FROM api_review_evidence""")
    if rows != [{"total": expected_total, "reviews": expected_total,
                 "sources": expected_total, "objects": expected_total}]:
        raise RuntimeError("Review evidence counts do not reconcile.")
    orphans = count(cursor, """SELECT COUNT(*) AS n
      FROM api_review_evidence e LEFT JOIN api_review_queue q ON e.review_id = q.review_id
      WHERE q.review_id IS NULL""")
    if orphans:
        raise RuntimeError("Review evidence has an unmatched review identity.")


def unavailable(exc):
    errno = getattr(exc, "errno", None)
    logger.warning("Review metadata unavailable: %s%s", type(exc).__name__,
                   f" ({errno})" if type(errno) is int else "")
    return HTTPException(status_code=503, detail="Review metadata unavailable.")


def mount_review_routes(app: FastAPI, cursor_factory, require_admin, institution_id: int):
    if type(institution_id) is not int or institution_id <= 0:
        raise ValueError("Invalid institution scope.")

    def check(principal: Principal):
        if principal.institution_id != institution_id or principal.role != "ADMIN":
            raise HTTPException(status_code=403, detail="Administrator access required.")

    @app.get("/api/v1/admin/reviews/summary", response_model=ReviewSummary, tags=["Admin reviews"])
    def summary(principal: Principal = Depends(require_admin)):
        check(principal)
        try:
            with cursor_factory() as cursor:
                return read_summary(cursor)
        except Exception as exc:
            raise unavailable(exc) from None

    @app.get("/api/v1/admin/reviews", response_model=ReviewPage, tags=["Admin reviews"])
    def queue(review_status: ReviewStatus | None = Query(default=None),
              disposition: Disposition | None = Query(default=None),
              source_kind: SourceKind | None = Query(default=None),
              semester: int | None = Query(default=None, ge=1, le=32767),
              limit: int = Query(default=20, ge=1, le=50),
              offset: int = Query(default=0, ge=0, le=100000),
              principal: Principal = Depends(require_admin)):
        check(principal)
        try:
            with cursor_factory() as cursor:
                return read_reviews(cursor, review_status, disposition, source_kind,
                                    semester, limit, offset)
        except Exception as exc:
            raise unavailable(exc) from None

    @app.get("/api/v1/admin/reviews/{review_id}/history",
             response_model=HistoryPage, tags=["Admin reviews"])
    def history(review_id: int = Path(gt=0, le=MAX_ID),
                limit: int = Query(default=20, ge=1, le=50),
                offset: int = Query(default=0, ge=0, le=100000),
                principal: Principal = Depends(require_admin)):
        check(principal)
        try:
            with cursor_factory() as cursor:
                return read_history(cursor, review_id, limit, offset)
        except ReviewNotFound:
            raise HTTPException(status_code=404, detail="Review item not found.") from None
        except Exception as exc:
            raise unavailable(exc) from None

    @app.get("/api/v1/admin/reviews/{review_id}/evidence",
             response_model=ReviewEvidence, tags=["Admin reviews"])
    def evidence(review_id: int = Path(gt=0, le=MAX_ID),
                 principal: Principal = Depends(require_admin)):
        check(principal)
        try:
            with cursor_factory() as cursor:
                return read_evidence(cursor, review_id)
        except ReviewNotFound:
            raise HTTPException(status_code=404, detail="Review item not found.") from None
        except Exception as exc:
            raise unavailable(exc) from None


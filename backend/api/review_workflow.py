"""AcademiQ v2: read-only review-draft validation (Step 82).

Run from project root:
    python -m backend.api.review_workflow
    python -m backend.api.review_workflow --self-test

This module has no INSERT, UPDATE, DELETE, approval, API route, or commit.
A consistent calculation is not proof of a correct academic result.
"""
from __future__ import annotations

import argparse
from decimal import Decimal, ROUND_HALF_UP
from getpass import getpass, GetPassWarning
import re
import sys
import warnings
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

INSTITUTION = "NIT_SILCHAR"
ACCOUNT = "academiq_review"
VISIBLE_STATES = {"EXTRACTED", "REVIEW_REQUIRED", "INCOMPLETE"}
DecimalGrade = Annotated[Decimal, Field(ge=0, le=10, max_digits=6, decimal_places=4)]
DecimalGP = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=4)]
Qty = Annotated[int, Field(strict=True, ge=1, le=65535)]


def decimal_input(value):
    # Accept explicit decimal inputs without binary-float arithmetic.
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError("Expected a numeric value.")
    if isinstance(value, str) and len(value) > 48:
        raise ValueError("Numeric input too long.")
    number = Decimal(str(value)) if not isinstance(value, Decimal) else value
    if not number.is_finite():
        raise ValueError("Numeric values must be finite.")
    return number


class DraftSubject(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    subject_index: int = Field(strict=True, ge=0)
    decision: Literal["ENROLLED", "NOT_ENROLLED", "UNRESOLVED"]
    subject_code: str | None = Field(default=None, min_length=1, max_length=40)
    credits: Qty | None = None
    letter_grade: str | None = Field(default=None, min_length=1, max_length=16)
    grade_point: DecimalGrade | None = None

    @field_validator("grade_point", mode="before")
    @classmethod
    def parse_grade_point(cls, value):
        try:
            return decimal_input(value)
        except ArithmeticError as exc:
            raise ValueError("Invalid numeric value.") from exc

    @model_validator(mode="after")
    def check_decision(self):
        fields = (self.subject_code, self.credits, self.letter_grade, self.grade_point)
        if self.decision == "ENROLLED":
            if any(value is None for value in fields):
                raise ValueError("Enrolled subjects require explicit code, credits, grade and points.")
        elif any(value is not None for value in fields):
            raise ValueError("Non-enrolled or unresolved rows must not carry academic values.")
        return self


class DraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_revision: int = Field(strict=True, ge=0)
    source_document_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    evidence_note: str = Field(min_length=10, max_length=512)
    verified_against_source: bool = Field(strict=True)
    subjects: list[DraftSubject] = Field(min_length=1, max_length=300)
    gp: DecimalGP | None = None
    sgpa: DecimalGrade | None = None
    cgpa: DecimalGrade | None = None

    @field_validator("gp", "sgpa", "cgpa", mode="before")
    @classmethod
    def parse_summary(cls, value):
        try:
            return decimal_input(value)
        except ArithmeticError as exc:
            raise ValueError("Invalid numeric value.") from exc


def validate_draft(evidence: dict, draft: DraftInput) -> dict:
    """Compare a proposed draft with the server's projected ReviewEvidence.

    Caller supplies evidence returned by reviews.read_evidence(...).model_dump().
    Never trust a client-provided evidence projection. Institution authorization,
    revision locking, persistence and approval belong to later workflow steps.
    """
    blockers = set()
    if evidence.get("scope") != "unverified_extraction_evidence":
        raise ValueError("Expected the server-side review evidence projection.")
    if evidence.get("review_status") not in {"OPEN", "IN_PROGRESS"}:
        blockers.add("REVIEW_NOT_OPEN")
    if evidence.get("source", {}).get("sha256") != draft.source_document_sha256:
        blockers.add("SOURCE_DIGEST_MISMATCH")
    if not draft.verified_against_source:
        blockers.add("SOURCE_CHECK_NOT_ATTESTED")
    reg = evidence.get("registration_candidate")
    sem = evidence.get("semester_candidate")
    if not isinstance(reg, str) or not reg.strip() or len(reg) > 64 or type(sem) is not int or not 1 <= sem <= 65535:
        blockers.add("SOURCE_IDENTITY_UNRESOLVED")
    if evidence.get("format_warnings"):
        blockers.add("SOURCE_FORMAT_WARNINGS")
    original = evidence.get("subjects")
    if not isinstance(original, list) or not original:
        blockers.add("SOURCE_SUBJECTS_UNAVAILABLE")
        original = []
    indices = [item["subject_index"] for item in original]
    submitted = [item.subject_index for item in draft.subjects]
    if len(set(indices)) != len(indices) or len(set(submitted)) != len(submitted) or set(indices) != set(submitted):
        blockers.add("SUBJECT_INDEX_COVERAGE_INVALID")
    source_by_index = {item["subject_index"]: item for item in original}
    codes = set()
    total_credits = 0
    weighted_points = Decimal("0")
    unresolved = 0
    enrolled = 0
    not_enrolled = 0
    valid_inputs = True
    for item in draft.subjects:
        source = source_by_index.get(item.subject_index)
        if source is None:
            valid_inputs = False
            continue
        status = source.get("extraction_status")
        if item.decision == "UNRESOLVED":
            unresolved += 1
            continue
        if item.decision == "NOT_ENROLLED":
            not_enrolled += 1
            # A blank or unknown cell is not proof of non-enrollment.
            # Independent enrollment evidence is not supported yet.
            if status != "NOT_ENROLLED":
                blockers.add("NON_ENROLLMENT_NOT_PROVEN")
                valid_inputs = False
            continue
        enrolled += 1
        if status not in VISIBLE_STATES:
            blockers.add("HIDDEN_OR_UNKNOWN_SUBJECT_MUST_REMAIN_UNRESOLVED")
            valid_inputs = False
        assert item.subject_code is not None and item.credits is not None and item.grade_point is not None
        code = re.sub(r"\s+", "", item.subject_code.upper())
        if code in codes:
            blockers.add("DUPLICATE_SUBJECT_CODE")
            valid_inputs = False
        codes.add(code)
        total_credits += item.credits
        weighted_points += Decimal(item.credits) * item.grade_point
    if unresolved:
        blockers.add("UNRESOLVED_SUBJECTS")
    if not enrolled:
        blockers.add("NO_ENROLLED_SUBJECTS")
    for field in ("gp", "sgpa", "cgpa"):
        supplied = getattr(draft, field)
        source_status = evidence.get("summary", {}).get(field, {}).get("extraction_status")
        if supplied is None:
            blockers.add(f"{field.upper()}_UNRESOLVED")
        elif source_status not in VISIBLE_STATES:
            blockers.add(f"{field.upper()}_HIDDEN_OR_UNKNOWN")
    # Calculate only for complete and structurally valid subject decisions.
    calculated_gp = None
    calculated_sgpa = None
    arithmetic_consistent = False
    if (total_credits > 0 and not unresolved and valid_inputs
            and "SUBJECT_INDEX_COVERAGE_INVALID" not in blockers):
        calculated_gp = weighted_points
        raw_sgpa = weighted_points / Decimal(total_credits)
        calculated_sgpa = raw_sgpa.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        # This is a deliberately strict provisional two-decimal check.
        # It is not a claim about an institution's official rounding policy.
        gp_match = draft.gp is not None and draft.gp == calculated_gp
        sgpa_match = draft.sgpa is not None and draft.sgpa == calculated_sgpa
        if draft.gp is not None and not gp_match:
            blockers.add("GP_MISMATCH")
        if draft.sgpa is not None and not sgpa_match:
            blockers.add("SGPA_MISMATCH")
        arithmetic_consistent = gp_match and sgpa_match
    return {
        "scope": "PROVISIONAL_CORRECTION_DRAFT",
        "enrolled_subjects": enrolled,
        "not_enrolled_subjects": not_enrolled,
        "unresolved_subjects": unresolved,
        "calculated_gp": str(calculated_gp) if calculated_gp is not None else None,
        "calculated_sgpa": str(calculated_sgpa) if calculated_sgpa is not None else None,
        "gp_sgpa_arithmetic_consistent": arithmetic_consistent,
        "blocking_issues": sorted(blockers),
        "grade_mapping_verified": False,
        "cgpa_verified": False,
        "eligible_for_approval": False,
        "writes_enabled": False,
    }


def synthetic_self_test() -> int:
    from copy import deepcopy
    from pydantic import ValidationError

    digest = "a" * 64
    evidence = {
        "scope": "unverified_extraction_evidence",
        "review_status": "OPEN",
        "source": {"sha256": digest},
        "registration_candidate": "SYNTHETIC-ONLY",
        "semester_candidate": 2,
        "format_warnings": [],
        "subjects": [
            {"subject_index": 0, "extraction_status": "EXTRACTED"},
            {"subject_index": 1, "extraction_status": "EXTRACTED"},
        ],
        "summary": {field: {"extraction_status": "EXTRACTED"} for field in ("gp", "sgpa", "cgpa")},
    }
    sample = {
        "expected_revision": 0,
        "source_document_sha256": digest,
        "evidence_note": "Fictional example for tests only.",
        "verified_against_source": True,
        "subjects": [
            {"subject_index": 0, "decision": "ENROLLED", "subject_code": "TEST101",
             "credits": 3, "letter_grade": "A", "grade_point": "8"},
            {"subject_index": 1, "decision": "ENROLLED", "subject_code": "TEST102",
             "credits": 2, "letter_grade": "B", "grade_point": "7"},
        ],
        "gp": "38", "sgpa": "7.60", "cgpa": "7.50",
    }

    def run(e=None, s=None):
        return validate_draft(e if e is not None else evidence,
                              DraftInput.model_validate(s if s is not None else sample))

    def require(condition, name):
        if not condition:
            raise RuntimeError("Synthetic check failed: " + name)

    result = run()
    require(result["gp_sgpa_arithmetic_consistent"] and not result["blocking_issues"], "valid arithmetic")
    require(not result["eligible_for_approval"] and not result["cgpa_verified"]
            and not result["grade_mapping_verified"] and not result["writes_enabled"], "approval disabled")

    changed = deepcopy(sample); changed["sgpa"] = "9.50"
    require("SGPA_MISMATCH" in run(s=changed)["blocking_issues"], "SGPA mismatch")

    changed = deepcopy(sample); changed["gp"] = "40"
    require("GP_MISMATCH" in run(s=changed)["blocking_issues"], "GP mismatch")

    modified = deepcopy(evidence); modified["subjects"][0]["extraction_status"] = "MASKED"
    require("HIDDEN_OR_UNKNOWN_SUBJECT_MUST_REMAIN_UNRESOLVED" in run(e=modified)["blocking_issues"], "masked protected")

    changed = deepcopy(sample); changed["subjects"][0] = {"subject_index": 0, "decision": "UNRESOLVED"}
    result = run(e=modified, s=changed)
    require("UNRESOLVED_SUBJECTS" in result["blocking_issues"] and result["calculated_sgpa"] is None, "unresolved blocks calculations")

    modified = deepcopy(evidence); modified["subjects"][0]["extraction_status"] = "UNKNOWN_ENROLLMENT"
    changed = deepcopy(sample); changed["subjects"][0] = {"subject_index": 0, "decision": "NOT_ENROLLED"}
    require("NON_ENROLLMENT_NOT_PROVEN" in run(e=modified, s=changed)["blocking_issues"], "blank not enrollment proof")

    changed = deepcopy(sample); changed["subjects"][1]["subject_index"] = 0
    require("SUBJECT_INDEX_COVERAGE_INVALID" in run(s=changed)["blocking_issues"], "duplicate index")

    changed = deepcopy(sample); changed["subjects"][1]["subject_code"] = "test101"
    require("DUPLICATE_SUBJECT_CODE" in run(s=changed)["blocking_issues"], "duplicate course")

    changed = deepcopy(sample); changed["source_document_sha256"] = "b" * 64
    require("SOURCE_DIGEST_MISMATCH" in run(s=changed)["blocking_issues"], "wrong document")

    changed = deepcopy(sample); changed["verified_against_source"] = False
    require("SOURCE_CHECK_NOT_ATTESTED" in run(s=changed)["blocking_issues"], "source attestation")

    modified = deepcopy(evidence); modified["summary"]["cgpa"]["extraction_status"] = "MASKED"
    require("CGPA_HIDDEN_OR_UNKNOWN" in run(e=modified)["blocking_issues"], "masked summary")

    changed = deepcopy(sample); changed["subjects"][0]["grade_point"] = "NaN"
    try:
        run(s=changed)
    except ValidationError:
        pass
    else:
        raise RuntimeError("Synthetic check failed: non-finite grade point")
    return 13


def verify_review_database(password: str) -> dict:
    from backend.database.connection import DatabaseConfig, connect
    config = DatabaseConfig(password=password, user=ACCOUNT)
    connection = connect(config)
    try:
        connection.start_transaction(isolation_level="REPEATABLE READ", readonly=True)
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute("SELECT DATABASE() AS database_name, CURRENT_USER() AS account")
            metadata = cursor.fetchone()
            if metadata["database_name"] != config.database or metadata["account"] != ACCOUNT + "@127.0.0.1":
                raise RuntimeError("Unexpected database or authenticated review account.")
            cursor.execute("SELECT institution_id FROM api_auth_institution WHERE institution_code = %s", (INSTITUTION,))
            institutions = cursor.fetchall()
            if len(institutions) != 1:
                raise RuntimeError("Expected exactly one institution.")
            institution = institutions[0]["institution_id"]
            cursor.execute("""SELECT COUNT(*) AS total,
                        COALESCE(SUM(review_status IN ('OPEN','IN_PROGRESS')),0) AS pending
                        FROM review_queue WHERE institution_id = %s""", (institution,))
            queue = cursor.fetchone()
            cursor.execute("""SELECT COUNT(*) AS joined_rows,
                        COUNT(e.review_id) AS matched_rows,
                        COUNT(DISTINCT e.review_id) AS unique_reviews
                        FROM review_queue q LEFT JOIN api_review_evidence e
                          ON e.review_id = q.review_id AND e.source_record_id = q.source_record_id
                        WHERE q.institution_id = %s""", (institution,))
            evidence = cursor.fetchone()
            if any(evidence[k] != queue["total"] for k in ("joined_rows", "matched_rows", "unique_reviews")):
                raise RuntimeError("Review evidence reconciliation failed.")
            cursor.execute("SELECT COUNT(*) AS total FROM review_corrections WHERE institution_id = %s", (institution,))
            corrections = cursor.fetchone()["total"]
            cursor.execute("""SELECT COUNT(*) AS total FROM auth_users
                        WHERE institution_id = %s AND role_code = 'ADMIN'
                          AND is_active = 1 AND student_id IS NULL""", (institution,))
            admins = cursor.fetchone()["total"]
            if admins < 1:
                raise RuntimeError("No active institution administrator.")
            # Verify the history view is readable without retrieving individual records.
            cursor.execute("SELECT COUNT(*) AS total FROM api_review_history")
            history = cursor.fetchone()["total"]
            return {"account": metadata["account"], "total": queue["total"],
                    "pending": int(queue["pending"]), "evidence": evidence["matched_rows"],
                    "corrections": corrections, "admins": admins, "history_view_readable": history >= 0}
        finally:
            cursor.close()
    finally:
        try:
            connection.rollback()
        finally:
            connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only review workflow checks.")
    parser.add_argument("--self-test", action="store_true", help="Use synthetic tests only; do not connect to MySQL.")
    args = parser.parse_args()
    try:
        passed = synthetic_self_test()
        print(f"Synthetic validation checks: {passed}/{passed} PASSED")
        if args.self_test:
            print("No database connection. No changes made.")
            return 0
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("AcademiQ REVIEW database password: ")
        stats = verify_review_database(password)
        del password
        print("\nACADEMIQ REVIEW WORKFLOW READY")
        print("Database account:", stats["account"])
        print("Institution:", INSTITUTION)
        print("Total review items:", stats["total"])
        print("Pending review items:", stats["pending"])
        print("Matched evidence records:", stats["evidence"])
        print("Saved correction drafts:", stats["corrections"])
        print("Active administrators:", stats["admins"])
        print("Review history view: READABLE")
        print("Read-only check: PASSED")
        print("Draft writes: DISABLED")
        print("Approval: DISABLED")
        print("No database changes made.")
        return 0
    except (KeyboardInterrupt, EOFError):
        print("\nCheck cancelled. No changes made.", file=sys.stderr)
        return 1
    except Exception as exc:
        # Avoid printing raw exception messages or database credentials.
        print(f"CHECK STOPPED: {type(exc).__name__}", file=sys.stderr)
        errno = getattr(exc, "errno", None)
        if isinstance(errno, int):
            print(f"MySQL error code: {errno}", file=sys.stderr)
        print("No changes requested.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

"""AcademiQ: NIT Silchar pre-2025 B.Tech grading-policy compatibility checks.

Source: Ordinance and Regulations for B.Tech Degree, effective 2018 entry
batch, sections 15.1, 16, 17, 18:
https://old.nits.ac.in/academics/info/Regulations/BTech_Regulations_NITS_2018.pdf

The institute separately publishes rules effective from the 2025 entry batch:
https://www.nits.ac.in/courses/rules-and-regulations

Run from project root:
  python -m backend.api.academic_policy --audit
  python -m backend.api.academic_policy --self-test

No grades are changed. This is not official grade certification. Cohort,
identity and authoritative enrollment/source verification must be supplied
by a future trusted administrative workflow, never inferred from roll numbers.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from backend.api.review_workflow import DraftInput, validate_draft

POLICY_ID = "NITS_BTECH_2018_REGULAR_CREDIT_COURSES_V1"
GRADE_POINTS = {key: Decimal(value) for key,value in
                (("AA",10),("AB",9),("BB",8),("BC",7),("CC",6),("CD",5),("DD",4),("F",0))}
# W and I are not ordinary numeric final grades. PP/NP and audit/EAA
# courses need a separate representation, not a fabricated point value.
SPECIAL_GRADES = frozenset({"W","I","PP","NP"})


def classify_grade(letter_grade, grade_point):
    if letter_grade in SPECIAL_GRADES:
        return "SPECIAL_GRADE_NOT_SUPPORTED"
    if letter_grade not in GRADE_POINTS:
        return "UNKNOWN_GRADE_CODE"
    if grade_point != GRADE_POINTS[letter_grade]:
        return "GRADE_POINT_MISMATCH"
    return "MATCH"


@dataclass(frozen=True)
class VerifiedPolicyContext:
    """Internal input for a future trusted administrative workflow.

    Not accepted from an untrusted API request. This class only carries
    verification results; it cannot itself establish that evidence is genuine.
    """
    program: str
    entry_year: int
    result_kind: Literal["REGULAR","REVISED","UNKNOWN"]
    registration_no: str
    semester_no: int
    source_document_sha256: str
    identity_and_enrollment_verified: bool
    reported_cgpa_verified: Decimal | None


def assess_draft_policy(evidence: dict, draft: DraftInput,
                        context: VerifiedPolicyContext | None = None) -> dict:
    """Read-only eligibility assessment, never an approval operation."""
    provisional = validate_draft(evidence,draft)
    blockers = set(provisional["blocking_issues"])
    mapping_issues = {}
    checked = 0
    for subject in draft.subjects:
        if subject.decision != "ENROLLED":
            continue
        checked += 1
        verdict = classify_grade(subject.letter_grade, subject.grade_point)
        if verdict != "MATCH":
            mapping_issues[verdict] = mapping_issues.get(verdict, 0) + 1
            blockers.add(verdict)

    scope_verified = False
    cgpa_source_match = False
    if context is None:
        blockers.add("TRUSTED_POLICY_CONTEXT_MISSING")
        blockers.add("AUTHORITATIVE_CGPA_UNVERIFIED")
    else:
        # Only regular credited-course records for the 2018-to-2024 entry
        # cohorts are supported by this initial policy module. Other cohorts,
        # exceptional rules and backlog/revised cards require separate policies.
        scope_verified = (
            context.program == "BTECH"
            and type(context.entry_year) is int and 2018 <= context.entry_year <= 2024
            and context.result_kind == "REGULAR"
        )
        if not scope_verified:
            blockers.add("POLICY_SCOPE_NOT_SUPPORTED")
        if (context.identity_and_enrollment_verified is not True
                or context.registration_no != evidence.get("registration_candidate")
                or context.semester_no != evidence.get("semester_candidate")
                or context.source_document_sha256 != evidence.get("source",{}).get("sha256")):
            blockers.add("IDENTITY_ENROLLMENT_OR_SOURCE_UNVERIFIED")

        # Compare the explicitly verified institution-reported CGPA.
        # Do not recompute cumulative performance from a partial database.
        cgpa_source_match = (
            isinstance(context.reported_cgpa_verified,Decimal)
            and context.reported_cgpa_verified.is_finite()
            and draft.cgpa is not None and draft.cgpa == context.reported_cgpa_verified
        )
        if not cgpa_source_match:
            blockers.add("AUTHORITATIVE_CGPA_UNVERIFIED")
    if checked == 0:
        blockers.add("NO_GRADE_PAIRS_TO_CHECK")
    return {
        "policy_id": POLICY_ID,
        "policy_scope_verified": scope_verified,
        "grade_pairs_checked": checked,
        "grade_mapping_compatible": checked > 0 and not mapping_issues,
        "grade_mapping_issues": mapping_issues,
        "reported_cgpa_source_match": cgpa_source_match,
        "gp_sgpa_arithmetic_consistent": provisional["gp_sgpa_arithmetic_consistent"],
        "blocking_issues": sorted(blockers),
        "policy_checks_passed": not blockers,
        "eligible_for_approval": False,
        "cgpa_recomputed": False,
        "approval_enabled": False,
    }


def synthetic_self_test():
    from copy import deepcopy
    from dataclasses import replace

    digest = "a"*64
    evidence = {
        "scope":"unverified_extraction_evidence","review_status":"IN_PROGRESS",
        "registration_candidate":"SYNTHETIC-ONLY","semester_candidate":2,
        "source":{"sha256":digest},"format_warnings":[],
        "subjects":[{"subject_index":0,"extraction_status":"EXTRACTED"},
                    {"subject_index":1,"extraction_status":"EXTRACTED"}],
        "summary":{field:{"extraction_status":"EXTRACTED"} for field in ("gp","sgpa","cgpa")},
    }
    sample = {
        "expected_revision":1,"source_document_sha256":digest,
        "evidence_note":"Fictional source inspection for tests only.",
        "verified_against_source":True,
        "subjects":[
            {"subject_index":0,"decision":"ENROLLED","subject_code":"FIXTURE101",
             "credits":3,"letter_grade":"AB","grade_point":"9"},
            {"subject_index":1,"decision":"ENROLLED","subject_code":"FIXTURE102",
             "credits":2,"letter_grade":"F","grade_point":"0"},
        ],
        "gp":"27","sgpa":"5.40","cgpa":"7.25",
    }
    verified = VerifiedPolicyContext(program="BTECH",entry_year=2023,result_kind="REGULAR",
        registration_no="SYNTHETIC-ONLY",semester_no=2,source_document_sha256=digest,
        identity_and_enrollment_verified=True,reported_cgpa_verified=Decimal("7.25"))

    count=0
    def check(condition,label):
        nonlocal count
        if not condition:
            raise RuntimeError("Synthetic check failed: "+label)
        print(label+": PASSED")
        count+=1

    def run(s=None,e=None,context=verified):
        return assess_draft_policy(e or evidence,DraftInput.model_validate(s or sample),context)

    r=run()
    check(r["policy_checks_passed"] and not r["eligible_for_approval"], "Verified synthetic policy checks")
    check(all(classify_grade(g,p)=="MATCH" for g,p in GRADE_POINTS.items()), "All eight official grade pairs")
    check(classify_grade("F",Decimal(0))=="MATCH", "Explicit zero-point failing grade")
    check(all(classify_grade(g,Decimal(0))=="SPECIAL_GRADE_NOT_SUPPORTED" for g in SPECIAL_GRADES),
          "Special grades not converted to numeric credit grades")
    check(classify_grade("A",Decimal(9))=="UNKNOWN_GRADE_CODE","Unknown grade rejected")
    changed=deepcopy(sample);changed["subjects"][0]["letter_grade"]="AA"
    check("GRADE_POINT_MISMATCH" in run(s=changed)["blocking_issues"], "Letter-grade versus point mismatch")
    changed=deepcopy(sample);changed["sgpa"]="5.41"
    check("SGPA_MISMATCH" in run(s=changed)["blocking_issues"], "SGPA mismatch")
    changed=deepcopy(sample);changed["gp"]="28"
    check("GP_MISMATCH" in run(s=changed)["blocking_issues"], "GP mismatch")
    check("TRUSTED_POLICY_CONTEXT_MISSING" in run(context=None)["blocking_issues"], "Unknown cohort blocked")
    check("POLICY_SCOPE_NOT_SUPPORTED" in run(context=replace(verified,entry_year=2025))["blocking_issues"],
          "2025 cohort not assigned old policy")
    check("POLICY_SCOPE_NOT_SUPPORTED" in run(context=replace(verified,result_kind="REVISED"))["blocking_issues"],
          "Revised/backlog result routed outside current policy")
    check("IDENTITY_ENROLLMENT_OR_SOURCE_UNVERIFIED" in
          run(context=replace(verified,identity_and_enrollment_verified=False))["blocking_issues"],
          "Enrollment proof required")
    check("IDENTITY_ENROLLMENT_OR_SOURCE_UNVERIFIED" in
          run(context=replace(verified,source_document_sha256="b"*64))["blocking_issues"],
          "Source identity proof required")
    check("AUTHORITATIVE_CGPA_UNVERIFIED" in
          run(context=replace(verified,reported_cgpa_verified=None))["blocking_issues"],
          "Missing reported CGPA proof blocked")
    check("AUTHORITATIVE_CGPA_UNVERIFIED" in
          run(context=replace(verified,reported_cgpa_verified=Decimal("7.26")))["blocking_issues"],
          "Different reported CGPA blocked")
    check(not r["cgpa_recomputed"] and r["approval_enabled"] is False,
          "No CGPA recalculation or approval")
    return count


def audit_accepted_results():
    """Aggregate compatibility audit through existing restricted views only."""
    from backend.api.main import api_config, read_cursor, select_overview, ACCOUNT
    from backend.api.reviews import fetch
    config=api_config(prompt=True)
    with read_cursor(config) as cursor:
        rows=fetch(cursor,"SELECT DATABASE() AS db,CURRENT_USER() AS account")
        if len(rows)!=1 or rows[0]["db"]!="academiq_v2" or rows[0]["account"].split("@",1)[0]!=ACCOUNT:
            raise RuntimeError("Wrong API database or account.")
        overview=select_overview(cursor)
        groups=fetch(cursor,"""SELECT letter_grade,grade_point,COUNT(*) AS n
                              FROM api_student_subject_results
                              GROUP BY letter_grade,grade_point""")
        counts={"MATCH":0,"GRADE_POINT_MISMATCH":0,
                "SPECIAL_GRADE_NOT_SUPPORTED":0,"UNKNOWN_GRADE_CODE":0}
        for row in groups:
            n=row["n"]
            if type(n) is not int or n<=0:
                raise RuntimeError("Invalid aggregate count.")
            key=classify_grade(row["letter_grade"],Decimal(str(row["grade_point"])))
            counts[key]+=n
        if sum(counts.values())!=overview.subject_results:
            raise RuntimeError("Subject totals do not reconcile.")
        rows=fetch(cursor,"""SELECT COUNT(*) AS semester_count,
                   COALESCE(SUM(a.student_id IS NULL),0) AS missing_subjects,
                   COALESCE(SUM(a.student_id IS NOT NULL AND a.points<>s.gp),0) AS gp_mismatches,
                   COALESCE(SUM(a.student_id IS NOT NULL AND
                      (a.credits<=0 OR ROUND(a.points/NULLIF(a.credits,0),2)<>s.sgpa)),0)
                      AS sgpa_mismatches
                   FROM api_student_semester_results s
                   LEFT JOIN (SELECT student_id,semester_no,SUM(credits) AS credits,
                                     SUM(credits*grade_point) AS points
                              FROM api_student_subject_results GROUP BY student_id,semester_no) a
                    ON a.student_id=s.student_id AND a.semester_no=s.semester_no""")
        if len(rows)!=1 or rows[0]["semester_count"]!=overview.semester_results:
            raise RuntimeError("Semester totals do not reconcile.")
        summary=rows[0]
    # Only aggregate counts leave the database audit. Never show identifiers,
    # actual grade cards, source rows or individual marks in the report.
    print("\nACADEMIQ ACADEMIC POLICY COMPATIBILITY AUDIT")
    print("Policy:",POLICY_ID)
    print("Accepted subject rows:",overview.subject_results)
    print("Grade pairs compatible with 2018 scale:",counts["MATCH"])
    print("Grade-point mismatches:",counts["GRADE_POINT_MISMATCH"])
    print("Special unsupported grades:",counts["SPECIAL_GRADE_NOT_SUPPORTED"])
    print("Unknown grade codes:",counts["UNKNOWN_GRADE_CODE"])
    print("Accepted semester results:",overview.semester_results)
    print("Semesters with no subject rows:",int(summary["missing_subjects"]))
    print("Exact GP mismatches:",int(summary["gp_mismatches"]))
    print("Two-decimal SGPA mismatches:",int(summary["sgpa_mismatches"]))
    print("Cohort and enrollment verification: NOT PERFORMED")
    print("CGPA recomputation: NOT PERFORMED")
    print("Approval: DISABLED")
    print("Read-only aggregate audit: COMPLETE")
    print("No academic records changed.")
    return 0


def main():
    parser=argparse.ArgumentParser(description="Grading policy compatibility and synthetic approval checks.")
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--self-test",action="store_true")
    mode.add_argument("--audit",action="store_true")
    args=parser.parse_args()
    try:
        count=synthetic_self_test()
        print(f"\nSynthetic academic policy checks: {count}/{count} PASSED")
        if args.audit:
            return audit_accepted_results()
        print("No database connection. No changes made.")
        return 0
    except (Exception,KeyboardInterrupt) as exc:
        code=getattr(exc,"errno",None)
        print("ACADEMIC POLICY CHECK STOPPED:",type(exc).__name__,
              f"(MySQL error {code})" if type(code) is int else "")
        print("No record changes requested.")
        return 1


if __name__=="__main__":
    raise SystemExit(main())

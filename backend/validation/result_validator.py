import argparse
import json
import re

from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

from backend.extraction.digital_parser import GRADE_POINTS


BASE_DIR = Path(__file__).resolve().parents[2]

PROCESSED_DIR = BASE_DIR / "data" / "processed"

SGPA_TOLERANCE = Decimal("0.01")


# ==========================================
# 1. SAFE NUMERIC CONVERSION
# ==========================================

def safe_decimal(value):

    if value is None or isinstance(value, bool):
        return None

    try:

        number = Decimal(str(value))

        if not number.is_finite():
            return None

        return number

    except (InvalidOperation, ValueError):

        return None


# ==========================================
# 2. READ PUBLISHED SUMMARY METRICS
# ==========================================

def get_summary_value(record, field):

    metric = record.get("summary", {}).get(field, {})

    if metric.get("status") != "EXTRACTED":
        return None

    return safe_decimal(metric.get("value"))


# ==========================================
# 3. VALIDATE INDIVIDUAL STUDENT RECORD
# ==========================================

def validate_record(record, duplicate=False):

    issues = []

    total_credits = 0
    total_grade_points = Decimal("0")

    unknown_enrollments = 0

    calculation_blocked = False

    seen_subjects = set()

    registration = record.get("registration_no", "")

    if not re.fullmatch(
        r"\d{7,10}", registration
    ):

        issues.append("INVALID_REGISTRATION")

    if duplicate or record.get("status") == "REVIEW":

        issues.append("DUPLICATE_OR_FLAGGED_RECORD")

    # ======================================
    # Validate individual subjects
    # ======================================

    for subject in record.get("subjects", []):

        code = subject.get("subject_code")

        grade = subject.get("grade")

        gp = safe_decimal(subject.get("grade_point"))

        credits = subject.get("credits")

        status = subject.get("status")

        # Check duplicate subject codes
        if code in seen_subjects:

            issues.append(f"DUPLICATE_SUBJECT:{code}")

            calculation_blocked = True

        seen_subjects.add(code)

        # Validate credits
        if (
            type(credits) is not int
            or credits < 0
        ):

            issues.append(f"INVALID_CREDITS:{code}")

            calculation_blocked = True

            continue

        # Case 1: Unknown enrollment
        if status == "UNKNOWN_ENROLLMENT":

            unknown_enrollments += 1

            if grade is not None or subject.get("grade_point") is not None:

                issues.append(f"UNEXPECTED_GRADE:{code}")

                calculation_blocked = True

            subject["grade"] = None
            subject["grade_point"] = None

            continue

        # Case 2: Masked or unreliable result
        if status in {"MASKED", "REVIEW"}:

            subject["grade"] = None
            subject["grade_point"] = None

            issues.append(f"{status}:{code}")

            calculation_blocked = True

            continue

        # Case 3: Incomplete result
        if status == "INCOMPLETE":

            issues.append(f"INCOMPLETE:{code}")

            calculation_blocked = True

            continue

        # Case 4: Unexpected extraction status
        if status != "EXTRACTED":

            issues.append(f"UNKNOWN_STATUS:{code}")

            calculation_blocked = True

            continue

        # Case 5: Validate grade-point consistency
        if (
            not isinstance(grade, str)
            or grade not in GRADE_POINTS
            or gp != GRADE_POINTS[grade]
        ):

            issues.append(f"GRADE_POINT_MISMATCH:{code}")

            calculation_blocked = True

            continue

        # Exclude non-credit courses from GPA
        if credits == 0:
            continue

        total_credits += credits

        total_grade_points += credits * gp

    # ======================================
    # 4. Validate published summary values
    # ======================================

    published_gp = get_summary_value(record, "gp")

    published_sgpa = get_summary_value(record, "sgpa")

    published_cgpa = get_summary_value(record, "cgpa")

    if published_gp is None or published_gp < 0:

        issues.append("GP_UNAVAILABLE_OR_INVALID")

    if (
        published_sgpa is None
        or not 0 <= published_sgpa <= 10
    ):

        issues.append("SGPA_UNAVAILABLE_OR_INVALID")

    if "cgpa" in record.get("summary", {}):

        if (
            published_cgpa is None
            or not 0 <= published_cgpa <= 10
        ):

            issues.append("CGPA_UNAVAILABLE_OR_INVALID")

    # ======================================
    # 5. Mathematical consistency checks
    # ======================================

    calculated_gp = None

    calculated_sgpa = None

    gp_check = "NOT_CHECKED"

    sgpa_check = "NOT_CHECKED"

    if not calculation_blocked and total_credits > 0:

        calculated_gp = total_grade_points

        calculated_sgpa = (
            total_grade_points / total_credits
        )

        if published_gp is not None:

            if calculated_gp == published_gp:

                gp_check = "MATCH"

            else:

                gp_check = "MISMATCH"

                issues.append("GP_MISMATCH")

        if published_sgpa is not None:

            difference = abs(
                calculated_sgpa - published_sgpa
            )

            if difference <= SGPA_TOLERANCE:

                sgpa_check = "MATCH"

            else:

                sgpa_check = "MISMATCH"

                issues.append("SGPA_MISMATCH")

    elif total_credits == 0:

        issues.append("NO_CONFIRMED_CREDIT_BEARING_GRADES")

    # ======================================
    # 6. Determine validation status
    # ======================================

    if issues:

        validation_status = "REVIEW_REQUIRED"

    elif unknown_enrollments > 0:

        validation_status = "VISIBLE_GRADES_CONSISTENT"

    else:

        validation_status = "CONSISTENT"

    return {

        "status": validation_status,

        "observed_credits": total_credits,

        "unknown_enrollments": unknown_enrollments,

        "calculated_gp": (
            float(calculated_gp)
            if calculated_gp is not None
            else None
        ),

        "calculated_sgpa": (
            round(float(calculated_sgpa), 4)
            if calculated_sgpa is not None
            else None
        ),

        "gp_check": gp_check,

        "sgpa_check": sgpa_check,

        "issues": issues
    }


# ==========================================
# 7. VALIDATE STAGED JSON FILES
# ==========================================

def validate_files(files):

    datasets = []

    registration_counts = Counter()

    # Read all selected datasets
    for path in files:

        with path.open(
            "r", encoding="utf-8"
        ) as file:

            data = json.load(file)

        datasets.append((path, data))

        # Detect duplicates across documents
        for student in data["students"]:

            key = (
                student["semester"],
                student["registration_no"]
            )

            registration_counts[key] += 1

    # Validate each dataset
    for path, data in datasets:

        status_counts = Counter()

        issue_counts = Counter()

        gp_checks = Counter()

        sgpa_checks = Counter()

        for student in data["students"]:

            key = (
                student["semester"],
                student["registration_no"]
            )

            duplicate = registration_counts[key] > 1

            validation = validate_record(
                student,
                duplicate=duplicate
            )

            student["validation"] = validation

            status_counts.update([
                validation["status"]
            ])

            gp_checks.update([
                validation["gp_check"]
            ])

            sgpa_checks.update([
                validation["sgpa_check"]
            ])

            issue_counts.update(
                issue.split(":")[0]
                for issue in validation["issues"]
            )

        data["validation_summary"] = {
            "statuses": dict(status_counts),
            "gp_checks": dict(gp_checks),
            "sgpa_checks": dict(sgpa_checks),
            "issues": dict(issue_counts)
        }

        output_path = path.with_name(
            path.name.replace(
                "_staged.json",
                "_validated.json"
            )
        )

        with output_path.open(
            "w", encoding="utf-8"
        ) as file:

            json.dump(
                data,
                file,
                indent=2,
                allow_nan=False
            )

        print("\n" + "=" * 60)

        print(f"Dataset: {path.name}")

        print(
            "Students:",
            len(data["students"])
        )

        print("\nVALIDATION STATUS")

        for status, count in status_counts.items():

            print(f"{status}: {count}")

        print("\nGP CHECKS")

        for status, count in gp_checks.items():

            print(f"{status}: {count}")

        print("\nSGPA CHECKS")

        for status, count in sgpa_checks.items():

            print(f"{status}: {count}")

        print("\nVALIDATION ISSUES")

        for issue, count in issue_counts.items():

            print(f"{issue}: {count}")

        print("\nSaved:", output_path)


# ==========================================
# 8. RUN VALIDATION ENGINE
# ==========================================

if __name__ == "__main__":

    parser = argparse.ArgumentParser()

    parser.add_argument(

        "--match",

        default="*_staged.json"
    )

    args = parser.parse_args()

    files = sorted(
        PROCESSED_DIR.glob(args.match)
    )

    if not files:

        print("No staged datasets found.")

    else:

        validate_files(files)
        
import re
import argparse
import pymupdf

from backend.extraction.pdf_classifier import classify_page

from backend.extraction.table_detector import (
    inspect_table,
    compact_header,
    RAW_DIR
)


REGISTRATION_HEADERS = {
    "REGN",
    "REGNNO",
    "REGISTRATIONNO",
    "REGISTRATIONNUMBER",
    "ROLLNO",
    "ROLLNUMBER"
}

SUBJECT_PATTERN = re.compile(
    r"([A-Z]{2,4})\s*(\d{2,5}[A-Z]?)"
)

CREDIT_PATTERN = re.compile(
    r"\(\s*(\d+)\s*\)"
)


def parse_header(table_information):

    headers = sorted(
        table_information["headers"],
        key=lambda header: header["x0"]
    )

    registration = None
    registration_index = None
    gp_index = None

    subjects = []
    summary = {}
    issues = []

    # Identify registration and summary columns
    for index, header in enumerate(headers):

        label = compact_header(header["label"])

        if label in REGISTRATION_HEADERS:

            if registration is not None:
                issues.append(
                    "Duplicate registration header"
                )

            registration = header
            registration_index = index

        elif label in {
            "GP", "SGPA", "CGPA", "EAA"
        } and not any(
            char.isdigit()
            for char in header["label"]
        ):

            if label in summary:
                issues.append(
                    f"Duplicate summary header: {label}"
                )

            summary[label] = header

            if label == "GP":
                gp_index = index

    # Validate required columns
    if registration_index is None:
        issues.append("Registration header missing")

    if gp_index is None:
        issues.append("GP header missing")

    if "SGPA" not in summary:
        issues.append("SGPA header missing")

    if issues:
        return {
            "valid": False,
            "issues": issues,
            "subjects": [],
            "registration": registration,
            "summary": summary
        }

    if gp_index <= registration_index:
        return {
            "valid": False,
            "issues": ["Invalid header order"],
            "subjects": [],
            "registration": registration,
            "summary": summary
        }

    # Extract subject-related headers
    course_headers = headers[
        registration_index + 1:gp_index
    ]

    index = 0
    seen_subjects = set()

    while index < len(course_headers):

        subject_header = course_headers[index]

        subject_match = SUBJECT_PATTERN.fullmatch(
            subject_header["label"]
        )

        if not subject_match:

            issues.append(
                f"Unrecognized subject header: "
                f"{subject_header['label']}"
            )

            index += 1
            continue

        subject_code = (
            f"{subject_match.group(1)} "
            f"{subject_match.group(2)}"
        )

        # Find the corresponding credit header
        if index + 1 >= len(course_headers):

            issues.append(
                f"Missing credits for {subject_code}"
            )

            break

        credit_header = course_headers[index + 1]

        credit_match = CREDIT_PATTERN.fullmatch(
            credit_header["label"]
        )

        if not credit_match:

            issues.append(
                f"Invalid credit header for "
                f"{subject_code}"
            )

            index += 1
            continue

        credits = int(credit_match.group(1))

        # Verify physical adjacency
        gap = abs(
            subject_header["x1"]
            - credit_header["x0"]
        )

        if gap > 2:

            issues.append(
                f"Non-adjacent columns for "
                f"{subject_code}"
            )

        # Check for duplicate subjects
        if subject_code in seen_subjects:

            issues.append(
                f"Duplicate subject: {subject_code}"
            )

        seen_subjects.add(subject_code)

        # Store physical column mapping
        subjects.append({

            "subject_code": subject_code,

            "credits": credits,

            "grade_point_column": {
                "index": subject_header["column_index"],
                "x0": subject_header["x0"],
                "x1": subject_header["x1"]
            },

            "grade_column": {
                "index": credit_header["column_index"],
                "x0": credit_header["x0"],
                "x1": credit_header["x1"]
            },

            "credit_bearing": credits > 0
        })

        index += 2

    if not subjects:
        issues.append("No subjects detected")

    return {
        "valid": len(issues) == 0,
        "issues": issues,
        "registration": registration,
        "subjects": subjects,
        "summary": summary
    }


def inspect_pdf_headers(pdf_path):

    with pymupdf.open(pdf_path) as document:

        for page in document:

            if classify_page(page) != "DIGITAL":
                continue

            tables = page.find_tables().tables

            for table in tables:

                table_info = inspect_table(table)

                if table_info is None:
                    print(
                        f"Page {page.number + 1}: "
                        "Unrecognized table"
                    )
                    continue

                result = parse_header(table_info)

                print(f"\nPage: {page.number + 1}")

                print("Header valid:", result["valid"])

                print(
                    "Subject slots:",
                    len(result["subjects"])
                )

                for subject in result["subjects"]:

                    print(
                        f"{subject['subject_code']:12} | "
                        f"Credits: {subject['credits']} | "
                        f"GP col: "
                        f"{subject['grade_point_column']['index']} | "
                        f"Grade col: "
                        f"{subject['grade_column']['index']}"
                    )

                print(
                    "Summary columns:",
                    list(result["summary"].keys())
                )

                if result["issues"]:

                    print("Issues:")

                    for issue in result["issues"]:
                        print("-", issue)


if __name__ == "__main__":

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--match",
        default="*.pdf"
    )

    args = parser.parse_args()

    for pdf_path in sorted(
        RAW_DIR.glob(args.match)
    ):

        print("\n" + "=" * 60)
        print(f"PDF: {pdf_path.name}")
        print("=" * 60)

        inspect_pdf_headers(pdf_path)
import argparse
import fnmatch
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

from backend.extraction.scan_blank_resolver import (
    file_hash,
    find_source_pdf,
    eligible_for_blank_check,
)


BASE_DIR = Path(__file__).resolve().parents[2]

INPUT_DIR = BASE_DIR / "data/processed/scan_ocr_refined"

OUTPUT_DIR = BASE_DIR / "data/processed/scan_staged"


GRADE_POINTS = {
    "AA": 10,
    "AB": 9,
    "BB": 8,
    "BC": 7,
    "CC": 6,
    "CD": 5,
    "DD": 4,
    "F": 0,
}

VALID_GRADES = set(GRADE_POINTS) | {"I"}


def candidate(cell):
    if (
        cell.get("status") == "OCR_CANDIDATE"
        and cell.get("ocr_allowed") is True
        and cell.get("ocr_status") == "OCR_READ_CANDIDATE"
    ):
        return cell.get("value")

    return None


def number(value, minimum, maximum, integer=False):
    if value is None or isinstance(value, bool):
        return None

    try:
        n = float(value)

    except (TypeError, ValueError, OverflowError):
        return None

    if (
        not math.isfinite(n)
        or not minimum <= n <= maximum
    ):
        return None

    if integer and not n.is_integer():
        return None

    return int(n) if integer else n


def evidence_tokens(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():

            if key in ("value", "text") or key.endswith("_text"):
                if isinstance(value, (str, int, float)):
                    yield str(value).strip()

            if isinstance(value, (dict, list)):
                yield from evidence_tokens(value)

    elif isinstance(obj, list):
        for item in obj:
            yield from evidence_tokens(item)


def plausible_evidence(cell, field):
    evidence = {
        key: cell.get(key)
        for key in (
            "value",
            "raw_text",
            "fallback_text",
            "primary_text",
            "retry_evidence",
        )
    }

    for token in evidence_tokens(evidence):

        token = re.sub(
            r"\s+",
            "",
            token.upper(),
        )

        if field == "grade" and token in VALID_GRADES:
            return True

        if field == "points" and re.fullmatch(
            r"(?:[0-9]|10)(?:\.0+)?",
            token,
        ):
            return True

    return False


def visual_blank(pair):
    aligned = pair.get("aligned_visual_evidence", {})

    points = (
        aligned.get("points")
        or pair.get("points_visual")
        or {}
    )

    grade = (
        aligned.get("grade")
        or pair.get("grade_visual")
        or {}
    )

    return all(
        evidence.get("visually_blank") is True
        and evidence.get("ink_ratio", 1) <= 0.001
        and evidence.get("faint_ratio", 1) <= 0.04
        for evidence in (points, grade)
    )


def combined_bbox(cells, dpi):
    boxes = [
        cell["bbox"]
        for cell in cells
        if cell.get("bbox")
    ]

    if not boxes:
        return None

    bounds = [
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    ]

    return [
        round(v * 72 / dpi, 3)
        for v in bounds
    ]


def build_subject(
    meta,
    pair,
    points_cell,
    grade_cell,
    dpi,
):
    subject = {
        "subject_code": meta["course_code"],
        "credits": meta["credits"],
        "grade_point": None,
        "grade": None,
        "status": "REVIEW_REQUIRED",
        "bbox": combined_bbox(
            [points_cell, grade_cell],
            dpi,
        ),
        "extraction_reason": (
            "UNRESOLVED_SUBJECT_PAIR"
        ),
    }

    # Rule 1: Never extract masked results.

    if (
        pair.get("status") == "MASKED_PAIR"
        or any(
            c.get("status") == "MASKED"
            for c in (points_cell, grade_cell)
        )
    ):
        subject.update(
            status="MASKED",
            extraction_reason="REDACTED",
        )

        return subject

    # Rule 2: Handle visually empty subject pairs.

    if pair.get("status") in (
        "BLANK_PAIR_CANDIDATE",
        "VISUAL_BLANK_OCR_CONFLICT",
    ):
        if (
            eligible_for_blank_check(points_cell)
            and eligible_for_blank_check(grade_cell)
            and visual_blank(pair)
            and not plausible_evidence(
                points_cell,
                "points",
            )
            and not plausible_evidence(
                grade_cell,
                "grade",
            )
        ):
            subject.update(
                status="UNKNOWN_ENROLLMENT",
                extraction_reason=(
                    "VISUALLY_EMPTY_PAIR_NO_PLAUSIBLE_OCR"
                ),
            )

        else:
            subject["extraction_reason"] = (
                "BLANK_PAIR_EVIDENCE_CONFLICT"
            )

        return subject

    # Rule 3: Refuse unresolved subject pairs.

    if pair.get("status") != "OCR_PAIR_CANDIDATE":
        return subject

    points = number(
        candidate(points_cell),
        0,
        10,
        integer=True,
    )

    raw_grade = candidate(grade_cell)

    grade = (
        raw_grade.strip().upper()
        if isinstance(raw_grade, str)
        else None
    )

    # Rule 4: Validate the observed grade-point pair.

    if points is None or grade not in VALID_GRADES:

        subject["extraction_reason"] = (
            "INVALID_OCR_CANDIDATE"
        )

    elif grade == "I":

        subject.update(
            grade=grade,
            grade_point=float(points),
            status="INCOMPLETE",
            extraction_reason="REPORTED_INCOMPLETE",
        )

    elif GRADE_POINTS[grade] != points:

        subject["extraction_reason"] = (
            "GRADE_POINT_MISMATCH"
        )

    else:

        subject.update(
            grade=grade,
            grade_point=float(points),
            status="EXTRACTED",
            extraction_reason="GRADE_POINT_MATCH",
        )

    return subject


def summary_value(cell, maximum):
    value = number(
        candidate(cell),
        0,
        maximum,
    )

    if cell.get("status") == "MASKED":
        return {
            "value": None,
            "status": "MASKED",
        }

    if value is None:
        return {
            "value": None,
            "status": "REVIEW_REQUIRED",
        }

    return {
        "value": value,
        "status": "EXTRACTED",
    }


def assemble_page(
    page,
    pdf_name,
    sha256,
    semester,
    dpi,
):
    mapping = page["column_mapping"]

    by_row = defaultdict(dict)

    for cell in page["cells"]:
        row = cell["row_index"]
        col = cell["column_index"]

        if col in by_row[row]:
            raise ValueError(
                "Duplicate cell coordinate"
            )

        by_row[row][col] = cell

    pair_lookup = {}

    for pair in page["subject_pair_resolution"]:
        key = (
            pair["row_index"],
            pair["points_column"],
            pair["grade_column"],
        )

        if key in pair_lookup:
            raise ValueError(
                "Duplicate pair coordinate"
            )

        pair_lookup[key] = pair

    courses = mapping["subjects"]

    course_keys = []

    used_columns = [
        mapping[k]
        for k in (
            "serial_column",
            "registration_column",
            "gp_column",
            "sgpa_column",
            "cgpa_column",
        )
    ]

    for meta in courses:

        code = meta["course_code"]
        credits = meta["credits"]

        if (
            not isinstance(code, str)
            or not code.strip()
            or type(credits) is not int
            or credits < 0
        ):
            raise ValueError(
                "Invalid course metadata"
            )

        course_keys.append(
            re.sub(r"\s+", "", code.upper())
        )

        used_columns.extend([
            meta["points_column"],
            meta["grade_column"],
        ])

    if len(used_columns) != len(set(used_columns)):
        raise ValueError(
            "Overlapping field columns"
        )

    duplicate_courses = (
        len(course_keys)
        != len(set(course_keys))
    )

    students = []

    for row, cells in sorted(by_row.items()):

        def cell(column):
            return cells.get(column, {})

        # Extract registration number.

        registration = candidate(
            cell(mapping["registration_column"])
        )

        if (
            not isinstance(registration, str)
            or not re.fullmatch(
                r"[0-9]{7,10}",
                registration,
            )
        ):
            registration = None

        # Extract serial number.

        serial = number(
            candidate(
                cell(mapping["serial_column"])
            ),
            1,
            9999,
            integer=True,
        )

        # Assemble subject records.

        subjects = []

        for meta in courses:

            p = meta["points_column"]
            g = meta["grade_column"]

            pair = pair_lookup.get(
                (row, p, g),
                {},
            )

            subjects.append(
                build_subject(
                    meta,
                    pair,
                    cell(p),
                    cell(g),
                    dpi,
                )
            )

        # Extract GP, SGPA and CGPA.

        summary = {
            key: summary_value(
                cell(mapping[key + "_column"]),
                maximum,
            )
            for key, maximum in (
                ("gp", 1000),
                ("sgpa", 10),
                ("cgpa", 10),
            )
        }

        # Perform preliminary quality checks.

        issues = []

        if registration is None:
            issues.append(
                "REGISTRATION_UNAVAILABLE_OR_INVALID"
            )

        if serial is None:
            issues.append(
                "SERIAL_UNAVAILABLE_OR_INVALID"
            )

        if duplicate_courses:
            issues.append(
                "DUPLICATE_COURSE_HEADERS"
            )

        if page.get("grid_refinement_status") != "ALIGNED":
            issues.append(
                "GRID_ALIGNMENT_REVIEW"
            )

        if set(cells) != set(used_columns):
            issues.append(
                "UNEXPECTED_OR_MISSING_COLUMNS"
            )

        for subject in subjects:

            if subject["status"] not in (
                "EXTRACTED",
                "UNKNOWN_ENROLLMENT",
            ):
                issues.append(
                    subject["status"]
                    + ":"
                    + subject["subject_code"]
                )

        if not any(
            s["status"] == "EXTRACTED"
            and s["credits"] > 0
            for s in subjects
        ):
            issues.append(
                "NO_CONFIRMED_CREDIT_BEARING_GRADES"
            )

        for key, value in summary.items():

            if value["status"] != "EXTRACTED":
                issues.append(
                    key.upper()
                    + "_UNAVAILABLE_OR_MASKED"
                )

        students.append({
            "registration_no": registration,
            "semester": semester,
            "serial_no": serial,
            "subjects": subjects,
            "summary": summary,

            "source": {
                "file": pdf_name,
                "sha256": sha256,
                "page": page["page_number"],
                "row": row,

                "bbox": combined_bbox(
                    list(cells.values()),
                    dpi,
                ),

                "bbox_coordinate_space": (
                    "RENDERED_PDF_POINTS"
                ),

                "dpi": dpi,
                "method": "SCANNED_OCR",
            },

            "review_reasons": issues,
        })

    return students


def finalize_records(students):
    registration_counts = Counter(
        s["registration_no"]
        for s in students
        if s["registration_no"] is not None
    )

    serial_counts = Counter(
        (
            s["source"]["page"],
            s["serial_no"],
        )
        for s in students
        if s["serial_no"] is not None
    )

    for student in students:

        registration = student["registration_no"]

        if (
            registration
            and registration_counts[registration] > 1
        ):
            student["review_reasons"].append(
                "DUPLICATE_REGISTRATION_IN_PDF"
            )

        serial_key = (
            student["source"]["page"],
            student["serial_no"],
        )

        if (
            student["serial_no"]
            and serial_counts[serial_key] > 1
        ):
            student["review_reasons"].append(
                "DUPLICATE_SERIAL_ON_PAGE"
            )

        student["status"] = (
            "REVIEW_REQUIRED"
            if student["review_reasons"]
            else "STAGED"
        )

        student["prevalidation_status"] = (
            "REVIEW_REQUIRED"
            if student["review_reasons"]
            else "READY_FOR_VALIDATION"
        )


def write_json(path, data):
    temp = path.with_suffix(".tmp")

    temp.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    temp.replace(path)


def make_dataset(
    students,
    semester,
    manifest_hash,
    page_issues,
):
    counts = Counter(
        subject["status"]
        for student in students
        for subject in student["subjects"]
    )

    issues = list(page_issues)

    for student in students:

        for reason in student["review_reasons"]:

            issues.append({
                "page": student["source"]["page"],
                "row": student["source"]["row"],
                "reason": reason,
            })

    return {
        "semester": semester,
        "students": students,
        "subject_status_counts": dict(counts),
        "review_issues": issues,
        "source_manifest_sha256": manifest_hash,
        "extraction_method": "SCANNED_OCR",
    }


def process_pdf(path, semester):
    data = json.loads(
        path.read_text(encoding="utf-8")
    )

    pdf = find_source_pdf(
        data,
        path.parent.name,
    )

    dpi = int(data["dpi"])

    if dpi <= 0:
        raise ValueError(
            "Invalid source DPI"
        )

    students = []
    page_issues = []

    for page in data["pages"]:

        if page.get("status") != "OCR_PROCESSED":

            page_issues.append({
                "page": page["page_number"],
                "row": None,
                "reason": "PAGE_NOT_PROCESSED",
            })

            continue

        students.extend(
            assemble_page(
                page,
                pdf.name,
                data["source_sha256"],
                semester,
                dpi,
            )
        )

    finalize_records(students)

    ready = [
        student
        for student in students
        if (
            student["prevalidation_status"]
            == "READY_FOR_VALIDATION"
        )
    ]

    manifest_hash = file_hash(path)

    dataset = make_dataset(
        students,
        semester,
        manifest_hash,
        page_issues,
    )

    # Hold the upload if an included page
    # has not been processed.

    ready_dataset = make_dataset(
        ready if not page_issues else [],
        semester,
        manifest_hash,
        page_issues,
    )

    folder = OUTPUT_DIR / path.parent.name

    folder.mkdir(
        parents=True,
        exist_ok=True,
    )

    prefix = path.stem.removesuffix("_ocr")

    staged_path = folder / (
        prefix + "_staged.json"
    )

    ready_path = folder / (
        prefix + "_validation_ready.json"
    )

    write_json(staged_path, dataset)

    write_json(ready_path, ready_dataset)

    print("\n" + "=" * 60)
    print("PDF:", pdf.name)
    print("=" * 60)

    print("Student rows:", len(students))

    print(
        "Ready for validation:",
        len(ready_dataset["students"]),
    )

    print(
        "Held student rows:",
        len(students) - len(
            ready_dataset["students"]
        ),
    )

    print("Page issues:", len(page_issues))

    print("\nSUBJECT STATUS COUNTS")

    for key, count in (
        dataset["subject_status_counts"].items()
    ):
        print(f"{key}: {count}")

    print("\nStaged:", staged_path)

    print(
        "Validation-ready subset:",
        ready_path,
    )


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--match",
        default="*",
    )

    parser.add_argument(
        "--semester",
        type=int,
        required=True,
    )

    parser.add_argument(
        "--page",
        type=int,
    )

    args = parser.parse_args()

    if (
        args.semester < 1
        or (
            args.page is not None
            and args.page < 1
        )
    ):
        parser.error(
            "Semester and page must be positive"
        )

    filename = (
        f"page_{args.page:03d}_ocr.json"
        if args.page is not None
        else "ocr_cells.json"
    )

    files = [
        path
        for path in INPUT_DIR.glob(f"*/{filename}")
        if fnmatch.fnmatch(
            path.parent.name.lower(),
            args.match.lower(),
        )
    ]

    if len(files) != 1:
        parser.error(
            "Select exactly one matching PDF with --match"
        )

    process_pdf(
        files[0],
        args.semester,
    )


if __name__ == "__main__":
    main()
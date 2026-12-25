import argparse
import hashlib
import json
import re
import pymupdf

from collections import Counter

from backend.extraction.pdf_classifier import classify_page
from backend.extraction.table_detector import inspect_table, RAW_DIR
from backend.extraction.header_parser import parse_header
from backend.extraction.blackout_detector import BlackoutDetector


OUTPUT_DIR = RAW_DIR.parent / "processed"

GRADE_POINTS = {
    "AA": 10,
    "AB": 9,
    "BB": 8,
    "BC": 7,
    "CC": 6,
    "CD": 5,
    "DD": 4,
    "F": 0
}

EMPTY_VALUES = {
    "",
    "-",
    "—",
    "NA",
    "N/A"
}


# ==========================================
# 1. CONSTRUCT PHYSICAL CELL COORDINATES
# ==========================================

def cell_rectangle(column, row_rect):

    return pymupdf.Rect(
        column["x0"],
        row_rect.y0,
        column["x1"],
        row_rect.y1
    )


# ==========================================
# 2. READ A SINGLE CELL
# ==========================================

def read_cell(column, row_rect, row_words, detector):

    rect = cell_rectangle(column, row_rect)

    # Check visibility before reading the value
    visibility = detector.inspect_cell(rect)

    if visibility != "CLEAR":
        return None, visibility

    selected = []

    for word in row_words:

        center_x = (word[0] + word[2]) / 2

        if rect.x0 <= center_x < rect.x1:

            # Reject words crossing cell boundaries
            if (
                word[0] < rect.x0 - 1.5
                or word[2] > rect.x1 + 1.5
                or word[1] < rect.y0 - 1.5
                or word[3] > rect.y1 + 1.5
            ):

                return None, "REVIEW"

            selected.append(word)

    selected.sort(key=lambda word: word[0])

    text = " ".join(
        word[4] for word in selected
    ).strip().upper()

    if text in EMPTY_VALUES:

        return None, "EMPTY"

    return text, "VISIBLE"


# ==========================================
# 3. VALIDATE NUMERIC VALUES
# ==========================================

def numeric_value(text, maximum):

    if text is None:
        return None

    if not re.fullmatch(
        r"\d+(?:\.\d+)?", text
    ):
        return None

    number = float(text)

    if 0 <= number <= maximum:
        return number

    return None


# ==========================================
# 4. EXTRACT INDIVIDUAL SUBJECT RESULTS
# ==========================================

def extract_subject(
    subject,
    row_rect,
    row_words,
    detector
):

    point_text, point_state = read_cell(
        subject["grade_point_column"],
        row_rect,
        row_words,
        detector
    )

    grade, grade_state = read_cell(
        subject["grade_column"],
        row_rect,
        row_words,
        detector
    )

    states = {point_state, grade_state}

    result = {

        "subject_code": subject["subject_code"],

        "credits": subject["credits"],

        "grade_point": None,

        "grade": None,

        "status": "REVIEW",

        "bbox": [
            subject["grade_point_column"]["x0"],
            row_rect.y0,
            subject["grade_column"]["x1"],
            row_rect.y1
        ]
    }

    # Case 1: One or both cells are blacked out
    if "MASKED" in states:

        result["status"] = "MASKED"

    # Case 2: Uncertain extraction
    elif "REVIEW" in states:

        result["status"] = "REVIEW"

    # Case 3: Both subject cells are empty
    elif states == {"EMPTY"}:

        result["status"] = "UNKNOWN_ENROLLMENT"

    # Case 4: Non-credit subjects
    elif not subject["credit_bearing"]:

        result["status"] = "REVIEW"

    # Case 5: Explicit incomplete result
    elif grade == "I" and point_text in (None, "0"):

        result["grade"] = "I"
        result["status"] = "INCOMPLETE"

    # Case 6: Normal subject result
    else:

        gp = numeric_value(point_text, 10)

        if (
            grade in GRADE_POINTS
            and gp == GRADE_POINTS[grade]
        ):

            result.update(
                grade=grade,
                grade_point=gp,
                status="EXTRACTED"
            )

    return result


# ==========================================
# 5. EXTRACT GP, SGPA, CGPA AND EAA
# ==========================================

def extract_summary(
    header_map,
    row_rect,
    row_words,
    detector
):

    summary = {}

    for name, column in header_map["summary"].items():

        text, state = read_cell(
            column,
            row_rect,
            row_words,
            detector
        )

        value = None

        if state == "VISIBLE":

            if name == "EAA":

                value = text

            else:

                maximum = 1000 if name == "GP" else 10

                value = numeric_value(text, maximum)

            if value is not None:

                state = "EXTRACTED"

            else:

                state = "REVIEW"

        summary[name.lower()] = {
            "value": value,
            "status": state
        }

    return summary


# ==========================================
# 6. PROCESS AN ENTIRE PDF
# ==========================================

def extract_pdf(pdf_path, semester):

    records = []
    issues = []
    counts = Counter()

    seen = {}

    source_hash = hashlib.sha256(
        pdf_path.read_bytes()
    ).hexdigest()

    with pymupdf.open(pdf_path) as document:

        for page in document:

            page_number = page.number + 1

            page_type = classify_page(page)

            # Scanned and mixed pages will be
            # handled by our future OCR engine

            if page_type != "DIGITAL":

                issues.append({
                    "page": page_number,
                    "reason": page_type + "_REQUIRES_REVIEW"
                })

                continue

            detector = BlackoutDetector(page)

            words = page.get_text("words")

            recognized = False

            tables = page.find_tables().tables

            for table in tables:

                table_info = inspect_table(table)

                if table_info is None:
                    continue

                header_map = parse_header(table_info)

                if not header_map["valid"]:

                    issues.append({
                        "page": page_number,
                        "reason": "INVALID_HEADER"
                    })

                    continue

                recognized = True

                start = table_info["header_row"] + 1

                for row_number, row in enumerate(
                    table.rows[start:],
                    start=start
                ):

                    row_rect = pymupdf.Rect(row.bbox)

                    # Identify words belonging
                    # to the current student row

                    row_words = [

                        word for word in words

                        if row_rect.y0
                        <= (word[1] + word[3]) / 2
                        < row_rect.y1
                    ]

                    registration, state = read_cell(

                        header_map["registration"],
                        row_rect,
                        row_words,
                        detector
                    )

                    # Validate registration number
                    if (
                        state != "VISIBLE"
                        or not re.fullmatch(
                            r"\d{7,10}",
                            registration or ""
                        )
                    ):

                        issues.append({
                            "page": page_number,
                            "row": row_number + 1,
                            "reason": "REGISTRATION_NOT_CONFIRMED"
                        })

                        continue

                    # Extract all available subject slots
                    subjects = [

                        extract_subject(
                            subject,
                            row_rect,
                            row_words,
                            detector
                        )

                        for subject in header_map["subjects"]
                    ]

                    counts.update(
                        subject["status"]
                        for subject in subjects
                    )

                    record = {

                        "registration_no": registration,

                        "semester": semester,

                        "subjects": subjects,

                        "summary": extract_summary(
                            header_map,
                            row_rect,
                            row_words,
                            detector
                        ),

                        "source": {
                            "file": pdf_path.name,
                            "sha256": source_hash,
                            "page": page_number,
                            "row": row_number + 1,
                            "bbox": list(row_rect)
                        },

                        "status": "STAGED"
                    }

                    # Detect duplicate registration numbers
                    if registration in seen:

                        seen[registration]["status"] = "REVIEW"

                        record["status"] = "REVIEW"

                        issues.append({
                            "page": page_number,
                            "row": row_number + 1,
                            "reason": "DUPLICATE_REGISTRATION"
                        })

                    else:

                        seen[registration] = record

                    records.append(record)

            if not recognized:

                issues.append({
                    "page": page_number,
                    "reason": "NO_SUPPORTED_RESULT_TABLE"
                })

    return {

        "semester": semester,

        "students": records,

        "subject_status_counts": dict(counts),

        "review_issues": issues
    }


# ==========================================
# 7. RUN THE EXTRACTION PIPELINE
# ==========================================

if __name__ == "__main__":

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--match",
        required=True
    )

    parser.add_argument(
        "--semester",
        type=int,
        choices=range(1, 9),
        required=True
    )

    args = parser.parse_args()

    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    pdf_files = sorted(
        RAW_DIR.glob(args.match)
    )

    if not pdf_files:

        print("No matching PDF files found.")

    for pdf_path in pdf_files:

        result = extract_pdf(
            pdf_path,
            args.semester
        )

        output_path = OUTPUT_DIR / (
            pdf_path.stem + "_staged.json"
        )

        with output_path.open(
            "w", encoding="utf-8"
        ) as file:

            json.dump(
                result,
                file,
                indent=2,
                allow_nan=False
            )

        print(f"\nPDF: {pdf_path.name}")

        print(
            "Student rows:",
            len(result["students"])
        )

        print("Subject status counts:")

        for status, count in result[
            "subject_status_counts"
        ].items():

            print(f"{status}: {count}")

        print(
            "Review issues:",
            len(result["review_issues"])
        )

        print("Saved:", output_path)

from pathlib import Path
from collections import Counter, defaultdict
import argparse
import json

import pymupdf

from backend.extraction.ocr_engine import (
    configure_tesseract
)

from backend.extraction.scan_preprocessor import (
    render_page
)

from backend.extraction.cell_segmenter import (
    calculate_file_hash
)

from backend.extraction.scan_cell_classifier import (
    validate_bbox
)

from backend.extraction.scan_header_ocr import (
    recognize_tiles
)

from backend.extraction.scan_result_ocr import (
    recognize_grid_batch,
    validate_ocr_value,
    MIN_CONFIDENCE
)


BASE_DIR = Path(__file__).resolve().parents[2]

RAW_DIR = BASE_DIR / "data" / "raw"

PROCESSED_DIR = BASE_DIR / "data" / "processed"

OCR_DIR = PROCESSED_DIR / "scan_ocr"

HEADER_DIR = PROCESSED_DIR / "scan_headers"

CLASSIFIED_DIR = PROCESSED_DIR / "scan_classified"

OUTPUT_DIR = PROCESSED_DIR / "scan_ocr_retried"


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


# ==========================================================
# DETERMINE IF RETRY IS PERMITTED
# ==========================================================

def can_retry(cell: dict) -> bool:

    return (
        cell["status"] == "OCR_CANDIDATE"
        and cell["ocr_allowed"] is True
        and cell["ocr_status"] == "OCR_REVIEW_REQUIRED"
    )


# ==========================================================
# VALIDATE AN INDIVIDUAL READING
# ==========================================================

def accepted_value(
    reading: dict,
    field_type: str
):

    if reading["ambiguous"]:

        return None

    if reading["confidence"] < MIN_CONFIDENCE:

        return None

    return validate_ocr_value(
        reading["text"],
        field_type
    )


# ==========================================================
# RETRY ONE UNCERTAIN CELL
# ==========================================================

def retry_cell(
    image,
    cell: dict
) -> dict:

    result = dict(cell)

    if not can_retry(cell):

        return result

    field_type = cell["field_type"]

    # First pass: thresholded, tightly cropped image.
    first = recognize_grid_batch(
        [image],
        psm=7
    )[0]

    first_value = accepted_value(
        first,
        field_type
    )

    # Second pass: grayscale image with another
    # preprocessing strategy.
    second = recognize_tiles(
        [image],
        psm=7
    )[0]

    second_value = accepted_value(
        second,
        field_type
    )

    result["retry_evidence"] = {
        "binary_reading": first,
        "grayscale_reading": second,
        "previous_text": cell.get("raw_text"),
        "previous_fallback_text": cell.get(
            "fallback_text"
        ),
        "previous_confidence": cell.get(
            "confidence"
        ),
        "previous_reason": cell.get(
            "ocr_reason"
        )
    }

    # Both new readings must agree.
    if (
        first_value is None
        or second_value is None
        or first_value != second_value
    ):

        result["value"] = None

        result["ocr_status"] = (
            "OCR_REVIEW_REQUIRED"
        )

        result["retry_status"] = "UNRESOLVED"

        result["ocr_reason"] = (
            "RETRY_NO_RELIABLE_CONSENSUS"
        )

        return result

    # Do not automatically overwrite contradictory
    # valid readings from the previous OCR attempts.
    previous_values = set()

    for key in [
        "raw_text",
        "fallback_text",
        "primary_text"
    ]:

        value = validate_ocr_value(
            cell.get(key, "") or "",
            field_type
        )

        if value is not None:

            previous_values.add(value)

    if any(
        value != first_value
        for value in previous_values
    ):

        result["value"] = None

        result["ocr_status"] = (
            "OCR_REVIEW_REQUIRED"
        )

        result["retry_status"] = "UNRESOLVED"

        result["ocr_reason"] = (
            "CONFLICT_WITH_PREVIOUS_READING"
        )

        return result

    # Both new readings agree and do not conflict
    # with any prior format-valid reading.
    result["value"] = first_value

    result["ocr_status"] = (
        "OCR_READ_CANDIDATE"
    )

    result["raw_text"] = first["text"]

    result["confidence"] = min(
        first["confidence"],
        second["confidence"]
    )

    result["ocr_method"] = (
        "INDIVIDUAL_PSM7_CONSENSUS"
    )

    result["retry_status"] = "RECOVERED"

    result.pop("ocr_reason", None)

    return result


# ==========================================================
# AUDIT GRADE AND POINT AGREEMENT
# ==========================================================

def audit_grade_pairs(
    cells: list[dict],
    mapping: dict
):

    row_groups = defaultdict(dict)

    for cell in cells:

        row_groups[
            cell["row_index"]
        ][
            cell["column_index"]
        ] = cell

    counts = Counter()

    for row in row_groups.values():

        for subject in mapping["subjects"]:

            grade_cell = row.get(
                subject["grade_column"]
            )

            points_cell = row.get(
                subject["points_column"]
            )

            if (
                grade_cell is None
                or points_cell is None
            ):

                counts["UNAVAILABLE"] += 1

                continue

            if (
                grade_cell["ocr_status"]
                != "OCR_READ_CANDIDATE"
                or points_cell["ocr_status"]
                != "OCR_READ_CANDIDATE"
            ):

                counts["UNAVAILABLE"] += 1

                continue

            grade = grade_cell.get("value")

            points = points_cell.get("value")

            if (
                grade not in GRADE_POINTS
                or points is None
            ):

                counts["UNAVAILABLE"] += 1

                continue

            if GRADE_POINTS[grade] == int(points):

                counts["MATCH"] += 1

            else:

                counts["MISMATCH"] += 1

    return counts


# ==========================================================
# PRINT FIELD-WISE OCR SUMMARY
# ==========================================================

def print_field_audit(
    cells: list[dict]
):

    fields = defaultdict(Counter)

    for cell in cells:

        fields[
            cell["field_type"]
        ][
            cell["ocr_status"]
        ] += 1

    print("\nFIELD-WISE AUDIT")

    for field_type in sorted(fields):

        counts = fields[field_type]

        recognized = counts[
            "OCR_READ_CANDIDATE"
        ]

        review = counts[
            "OCR_REVIEW_REQUIRED"
        ]

        blocked = counts[
            "OCR_BLOCKED"
        ]

        print(
            f"{field_type:14} | "
            f"Candidates: {recognized:4} | "
            f"Review: {review:4} | "
            f"Blocked: {blocked:4}"
        )


# ==========================================================
# PROCESS PDF
# ==========================================================

def process_pdf(
    pdf_path: Path,
    selected_page: int | None = None
):

    if selected_page is None:

        filename = "ocr_cells.json"

    else:

        filename = (
            f"page_{selected_page:03d}_ocr.json"
        )

    input_path = (
        OCR_DIR
        / pdf_path.stem
        / filename
    )

    header_path = (
        HEADER_DIR
        / pdf_path.stem
        / "headers.json"
    )

    classified_path = (
        CLASSIFIED_DIR
        / pdf_path.stem
        / "classified_cells.json"
    )

    if not (
        input_path.exists()
        and header_path.exists()
        and classified_path.exists()
    ):

        print(
            f"Required files missing for "
            f"{pdf_path.name}"
        )

        return

    with input_path.open(
        "r",
        encoding="utf-8"
    ) as file:

        source = json.load(file)

    source_hash = calculate_file_hash(
        pdf_path
    )

    if (
        source["source_pdf"] != pdf_path.name
        or source["source_sha256"] != source_hash
        or source["selected_page"] != selected_page
    ):

        raise ValueError(
            "OCR source mismatch."
        )

    if (
        source["source_header_sha256"]
        != calculate_file_hash(header_path)
    ):

        raise ValueError(
            "Header manifest has changed."
        )

    if (
        source["source_classification_sha256"]
        != calculate_file_hash(classified_path)
    ):

        raise ValueError(
            "Classification manifest has changed."
        )

    dpi = source["dpi"]

    total_before = Counter()

    total_after = Counter()

    total_pair_checks = Counter()

    attempted = 0

    recovered = 0

    all_cells = []

    page_results = []

    print("\n" + "=" * 60)
    print(f"PDF: {pdf_path.name}")
    print("=" * 60)

    with pymupdf.open(pdf_path) as document:

        for page_data in source["pages"]:

            if page_data["status"] != "OCR_PROCESSED":

                page_results.append(page_data)

                continue

            page_number = page_data["page_number"]

            print(f"\nPage: {page_number}")

            page = document[
                page_number - 1
            ]

            gray = render_page(
                page,
                dpi=dpi
            )

            height, width = gray.shape

            cells = page_data["cells"]

            before_counts = Counter(
                cell["ocr_status"]
                for cell in cells
            )

            total_before.update(
                before_counts
            )

            retry_count = sum(
                can_retry(cell)
                for cell in cells
            )

            print(
                "Eligible retry cells:",
                retry_count,
                flush=True
            )

            updated_cells = []

            page_attempted = 0

            page_recovered = 0

            for cell in cells:

                if not can_retry(cell):

                    updated_cells.append(
                        dict(cell)
                    )

                    continue

                bbox = cell["inner_bbox"]

                validate_bbox(
                    bbox,
                    width,
                    height
                )

                x0, y0, x1, y1 = bbox

                crop = gray[
                    y0:y1,
                    x0:x1
                ]

                updated = retry_cell(
                    crop,
                    cell
                )

                updated_cells.append(
                    updated
                )

                attempted += 1

                page_attempted += 1

                if updated.get(
                    "retry_status"
                ) == "RECOVERED":

                    recovered += 1

                    page_recovered += 1

                if (
                    page_attempted % 25 == 0
                    or page_attempted == retry_count
                ):

                    print(
                        f"Retry progress: "
                        f"{page_attempted}/{retry_count}"
                        f" | Recovered: {page_recovered}",
                        flush=True
                    )

            after_counts = Counter(
                cell["ocr_status"]
                for cell in updated_cells
            )

            # Verify that blocked cells were not changed.
            if (
                before_counts["OCR_BLOCKED"]
                != after_counts["OCR_BLOCKED"]
            ):

                raise RuntimeError(
                    "Blocked cell count changed."
                )

            if len(updated_cells) != len(cells):

                raise RuntimeError(
                    "Cell count changed during retry."
                )

            total_after.update(
                after_counts
            )

            pair_checks = audit_grade_pairs(
                updated_cells,
                page_data["column_mapping"]
            )

            total_pair_checks.update(
                pair_checks
            )

            all_cells.extend(
                updated_cells
            )

            page_results.append({
                **page_data,
                "status_counts": dict(after_counts),
                "retry_attempted": page_attempted,
                "retry_recovered": page_recovered,
                "grade_pair_checks": dict(pair_checks),
                "cells": updated_cells
            })

    output_folder = (
        OUTPUT_DIR / pdf_path.stem
    )

    output_folder.mkdir(
        parents=True,
        exist_ok=True
    )

    output_path = (
        output_folder / filename
    )

    with output_path.open(
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            {
                **source,
                "source_ocr_sha256": (
                    calculate_file_hash(input_path)
                ),
                "retry_attempted": attempted,
                "retry_recovered": recovered,
                "pages": page_results
            },
            file,
            indent=2
        )

    print_field_audit(all_cells)

    print("\nSUMMARY")

    print(
        "Original OCR candidates:",
        total_before["OCR_READ_CANDIDATE"]
    )

    print(
        "Original review cells:",
        total_before["OCR_REVIEW_REQUIRED"]
    )

    print("Retried cells:", attempted)

    print("Recovered candidates:", recovered)

    print(
        "Final OCR candidates:",
        total_after["OCR_READ_CANDIDATE"]
    )

    print(
        "Remaining review cells:",
        total_after["OCR_REVIEW_REQUIRED"]
    )

    print(
        "Blocked cells:",
        total_after["OCR_BLOCKED"]
    )

    eligible = (
        total_after["OCR_READ_CANDIDATE"]
        + total_after["OCR_REVIEW_REQUIRED"]
    )

    if eligible > 0:

        coverage = (
            total_after["OCR_READ_CANDIDATE"]
            / eligible
            * 100
        )

        print(
            f"OCR candidate coverage: "
            f"{coverage:.2f}%"
        )

    print("\nGRADE POINT PAIR CHECKS")

    for status in [
        "MATCH",
        "MISMATCH",
        "UNAVAILABLE"
    ]:

        print(
            f"{status}: "
            f"{total_pair_checks[status]}"
        )

    print("\nSaved:", output_path)


# ==========================================================
# MAIN FUNCTION
# ==========================================================

def main():

    parser = argparse.ArgumentParser(
        description="Retry uncertain scanned OCR cells"
    )

    parser.add_argument(
        "--match",
        default="*.pdf"
    )

    parser.add_argument(
        "--page",
        type=int,
        default=None
    )

    args = parser.parse_args()

    configure_tesseract()

    pdf_files = sorted(
        RAW_DIR.glob(args.match)
    )

    if not pdf_files:

        print("No matching PDFs found.")

        return

    for pdf_path in pdf_files:

        process_pdf(
            pdf_path,
            selected_page=args.page
        )


if __name__ == "__main__":

    main()

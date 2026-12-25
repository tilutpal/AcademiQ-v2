
from pathlib import Path
from collections import Counter
from math import ceil
import argparse
import json

import cv2
import numpy as np
import pymupdf

from backend.extraction.scan_preprocessor import render_page
from backend.extraction.cell_segmenter import calculate_file_hash


BASE_DIR = Path(__file__).resolve().parents[2]

RAW_DIR = BASE_DIR / "data" / "raw"

CELL_DIR = (
    BASE_DIR / "data" / "processed" / "scan_cells"
)

OUTPUT_DIR = (
    BASE_DIR / "data" / "processed" / "scan_classified"
)


# ==========================================================
# CLASSIFICATION STATUS CONSTANTS
# ==========================================================

MASKED = "MASKED"

BLANK = "BLANK_CANDIDATE"

VISIBLE = "OCR_CANDIDATE"

REVIEW = "REVIEW_REQUIRED"


# ==========================================================
# FIND LONG CONSECUTIVE DARK REGION
# ==========================================================

def longest_run(flags: np.ndarray) -> int:

    positions = np.flatnonzero(flags)

    if len(positions) == 0:
        return 0

    groups = np.split(
        positions,
        np.where(
            np.diff(positions) > 1
        )[0] + 1
    )

    return max(
        len(group)
        for group in groups
    )


# ==========================================================
# DETECT SOLID DARK RECTANGLES
# ==========================================================

def contains_filled_rectangle(
    dark: np.ndarray
) -> bool:

    height, width = dark.shape

    binary = dark.astype(np.uint8)

    count, labels, stats, centroids = (
        cv2.connectedComponentsWithStats(
            binary,
            connectivity=8
        )
    )

    for index in range(1, count):

        component_width = int(
            stats[index, cv2.CC_STAT_WIDTH]
        )

        component_height = int(
            stats[index, cv2.CC_STAT_HEIGHT]
        )

        area = int(
            stats[index, cv2.CC_STAT_AREA]
        )

        if component_width < max(
            4,
            ceil(width * 0.25)
        ):
            continue

        if component_height < max(
            3,
            ceil(height * 0.25)
        ):
            continue

        if area < max(
            12,
            ceil(dark.size * 0.06)
        ):
            continue

        rectangle_area = (
            component_width * component_height
        )

        fill_ratio = area / rectangle_area

        if fill_ratio >= 0.80:

            return True

    return False


# ==========================================================
# CLASSIFY AN INDIVIDUAL CELL
# ==========================================================

def classify_cell(
    image: np.ndarray
) -> dict:

    if (
        image.ndim != 2
        or image.size == 0
        or image.dtype != np.uint8
    ):

        return {
            "status": REVIEW,
            "reason": "INVALID_CELL_IMAGE",
            "ocr_allowed": False,
            "dark_ratio": None,
            "ink_ratio": None,
            "faint_ink_ratio": None
        }

    height, width = image.shape

    dark = image < 150

    dark_ratio = float(
        np.mean(dark)
    )

    ink_ratio = float(
        np.mean(image < 200)
    )

    faint_ink_ratio = float(
        np.mean(image < 235)
    )

    # ------------------------------------------------------
    # Fully or substantially blacked-out cell.
    # ------------------------------------------------------

    if dark_ratio >= 0.50:

        status = MASKED
        reason = "DENSE_DARK_REGION"

    # ------------------------------------------------------
    # Suspiciously dense foreground.
    # ------------------------------------------------------

    elif dark_ratio >= 0.22 or ink_ratio >= 0.65:

        status = REVIEW
        reason = "SUSPICIOUS_INK_DENSITY"

    # ------------------------------------------------------
    # Detect horizontal partial blackout strips.
    # ------------------------------------------------------

    elif longest_run(
        np.mean(dark, axis=1) >= 0.75
    ) >= max(2, ceil(height * 0.12)):

        status = REVIEW
        reason = "POSSIBLE_HORIZONTAL_MASK"

    # ------------------------------------------------------
    # Detect vertical partial blackout strips.
    # ------------------------------------------------------

    elif longest_run(
        np.mean(dark, axis=0) >= 0.75
    ) >= max(2, ceil(width * 0.12)):

        status = REVIEW
        reason = "POSSIBLE_VERTICAL_MASK"

    # ------------------------------------------------------
    # Detect solid dark rectangular components.
    # ------------------------------------------------------

    elif contains_filled_rectangle(dark):

        status = REVIEW
        reason = "POSSIBLE_RECTANGULAR_MASK"

    # ------------------------------------------------------
    # Visually empty cell.
    # ------------------------------------------------------

    elif (
        ink_ratio <= 0.002
        and faint_ink_ratio <= 0.04
    ):

        status = BLANK
        reason = "MINIMAL_VISIBLE_INK"

    # ------------------------------------------------------
    # Very faint or unreadable content.
    # ------------------------------------------------------

    elif ink_ratio <= 0.002:

        status = REVIEW
        reason = "LOW_CONTRAST_CONTENT"

    # ------------------------------------------------------
    # Cell contains potentially readable content.
    # ------------------------------------------------------

    else:

        status = VISIBLE
        reason = "VISIBLE_FOREGROUND"

    return {
        "status": status,
        "reason": reason,
        "ocr_allowed": status == VISIBLE,
        "dark_ratio": round(dark_ratio, 4),
        "ink_ratio": round(ink_ratio, 4),
        "faint_ink_ratio": round(
            faint_ink_ratio,
            4
        )
    }


# ==========================================================
# PROTECT BLACKED-OUT ROWS
# ==========================================================

def apply_row_mask_guard(
    cells: list[dict]
) -> bool:

    # Result columns begin after serial number
    # and registration number.
    result_cells = [
        cell
        for cell in cells
        if cell["column_index"] >= 2
    ]

    if not result_cells:
        return False

    masked_count = sum(
        cell["status"] == MASKED
        for cell in result_cells
    )

    masked_ratio = (
        masked_count / len(result_cells)
    )

    row_mask_candidate = (
        masked_count >= 3
        and masked_ratio >= 0.50
    )

    if not row_mask_candidate:
        return False

    # Do not attempt OCR on other result cells
    # inside a substantially masked row.
    for cell in result_cells:

        if cell["status"] != MASKED:

            cell["status"] = REVIEW

            cell["reason"] = (
                "ROW_MASK_CONTEXT"
            )

        cell["ocr_allowed"] = False

    return True


# ==========================================================
# VALIDATE CELL BOUNDING BOX
# ==========================================================

def validate_bbox(
    bbox: list[int],
    width: int,
    height: int
):

    if len(bbox) != 4:
        raise ValueError(
            "Invalid bounding box length."
        )

    if not all(
        isinstance(value, int)
        for value in bbox
    ):
        raise ValueError(
            "Non-integer bounding box."
        )

    x0, y0, x1, y1 = bbox

    if not (
        0 <= x0 < x1 <= width
        and 0 <= y0 < y1 <= height
    ):

        raise ValueError(
            "Bounding box outside image."
        )


# ==========================================================
# CLASSIFY ALL CELLS ON ONE PAGE
# ==========================================================

def classify_page(
    gray: np.ndarray,
    page_data: dict
):

    height, width = gray.shape

    rows = page_data["rows"]
    columns = page_data["columns"]

    original_cells = page_data["cells"]

    if rows <= 0 or columns <= 0:
        raise ValueError(
            "Invalid table dimensions."
        )

    expected_count = rows * columns

    if (
        len(original_cells) != expected_count
        or page_data["cell_count"] != expected_count
    ):

        raise ValueError(
            "Cell manifest count mismatch."
        )

    classified_cells = []

    row_groups = {}

    for index, cell in enumerate(original_cells):

        expected_row = index // columns
        expected_column = index % columns

        if (
            cell["row_index"] != expected_row
            or cell["column_index"] != expected_column
        ):

            raise ValueError(
                "Missing or misordered cell."
            )

        bbox = cell["bbox"]

        inner_bbox = cell["inner_bbox"]

        validate_bbox(
            bbox,
            width,
            height
        )

        validate_bbox(
            inner_bbox,
            width,
            height
        )

        bx0, by0, bx1, by1 = bbox

        x0, y0, x1, y1 = inner_bbox

        if not (
            bx0 <= x0 < x1 <= bx1
            and by0 <= y0 < y1 <= by1
        ):

            raise ValueError(
                "Invalid interior crop."
            )

        # Read pixels directly from the rendered
        # original page. No enhancement is applied.
        image = gray[
            y0:y1,
            x0:x1
        ]

        classification = classify_cell(
            image
        )

        record = {
            **cell,
            **classification
        }

        classified_cells.append(
            record
        )

        row_groups.setdefault(
            cell["row_index"],
            []
        ).append(record)

    masked_rows = 0

    for row_cells in row_groups.values():

        if apply_row_mask_guard(row_cells):

            masked_rows += 1

    status_counts = Counter(
        cell["status"]
        for cell in classified_cells
    )

    return (
        classified_cells,
        status_counts,
        masked_rows
    )


# ==========================================================
# PROCESS PDF
# ==========================================================

def process_pdf(
    pdf_path: Path
):

    manifest_path = (
        CELL_DIR
        / pdf_path.stem
        / "cells.json"
    )

    if not manifest_path.exists():

        print(
            f"No cell manifest found for "
            f"{pdf_path.name}"
        )

        return

    with manifest_path.open(
        "r",
        encoding="utf-8"
    ) as file:

        manifest = json.load(file)

    source_hash = calculate_file_hash(
        pdf_path
    )

    if (
        manifest["source_pdf"] != pdf_path.name
        or manifest["source_sha256"] != source_hash
    ):

        raise ValueError(
            "PDF has changed since cell segmentation."
        )

    dpi = manifest["dpi"]

    pages = manifest["pages"]

    page_numbers = [
        page["page_number"]
        for page in pages
    ]

    if len(page_numbers) != len(set(page_numbers)):
        raise ValueError(
            "Duplicate page in cell manifest."
        )

    output_folder = (
        OUTPUT_DIR / pdf_path.stem
    )

    output_folder.mkdir(
        parents=True,
        exist_ok=True
    )

    page_results = []

    total_counts = Counter()

    total_masked_rows = 0

    classified_pages = 0

    review_pages = 0

    print("\n" + "=" * 60)
    print(f"PDF: {pdf_path.name}")
    print("=" * 60)

    with pymupdf.open(pdf_path) as document:

        expected_pages = {
            index + 1
            for index, page in enumerate(document)
            if not page.get_text("words")
        }

        if set(page_numbers) != expected_pages:

            raise ValueError(
                "Scanned page coverage mismatch."
            )

        for page_data in pages:

            page_number = page_data["page_number"]

            print(f"\nPage: {page_number}")

            if page_data["status"] != "SEGMENTED":

                review_pages += 1

                page_results.append({
                    "page_number": page_number,
                    "status": REVIEW,
                    "reason": "SEGMENTATION_NOT_VERIFIED"
                })

                print(
                    "Status: REVIEW_REQUIRED"
                )

                continue

            page = document[page_number - 1]

            gray = render_page(
                page,
                dpi=dpi
            )

            (
                classified_cells,
                status_counts,
                masked_rows
            ) = classify_page(
                gray,
                page_data
            )

            total_counts.update(
                status_counts
            )

            total_masked_rows += masked_rows

            classified_pages += 1

            page_results.append({
                "page_number": page_number,
                "status": "CLASSIFIED",
                "rows": page_data["rows"],
                "columns": page_data["columns"],
                "cell_count": len(classified_cells),
                "masked_row_candidates": masked_rows,
                "status_counts": dict(status_counts),
                "cells": classified_cells
            })

            for status in [
                VISIBLE,
                BLANK,
                MASKED,
                REVIEW
            ]:

                print(
                    f"{status}: "
                    f"{status_counts[status]}"
                )

            print(
                "Masked row candidates:",
                masked_rows
            )

    output_path = (
        output_folder
        / "classified_cells.json"
    )

    with output_path.open(
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            {
                "source_pdf": pdf_path.name,
                "source_sha256": source_hash,
                "source_cells_sha256": (
                    calculate_file_hash(
                        manifest_path
                    )
                ),
                "dpi": dpi,
                "pages": page_results
            },
            file,
            indent=2
        )

    print("\nSUMMARY")

    print(
        "Classified pages:",
        classified_pages
    )

    print(
        "Review pages:",
        review_pages
    )

    print(
        "Total classified cells:",
        sum(total_counts.values())
    )

    for status in [
        VISIBLE,
        BLANK,
        MASKED,
        REVIEW
    ]:

        print(
            f"{status}: "
            f"{total_counts[status]}"
        )

    print(
        "Masked row candidates:",
        total_masked_rows
    )

    print("Saved:", output_path)


# ==========================================================
# MAIN FUNCTION
# ==========================================================

def main():

    parser = argparse.ArgumentParser(
        description=(
            "Classify scanned cells before OCR"
        )
    )

    parser.add_argument(
        "--match",
        default="*.pdf"
    )

    args = parser.parse_args()

    pdf_files = sorted(
        RAW_DIR.glob(args.match)
    )

    if not pdf_files:

        print("No matching PDFs found.")

        return

    for pdf_path in pdf_files:

        process_pdf(pdf_path)


if __name__ == "__main__":

    main()

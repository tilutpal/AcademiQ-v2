
from pathlib import Path
from collections import Counter, defaultdict
from decimal import Decimal
import argparse
import json
import re

import cv2
import numpy as np
import pymupdf
import pytesseract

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
    prepare_ocr_image,
    recognize_tiles
)


BASE_DIR = Path(__file__).resolve().parents[2]

RAW_DIR = BASE_DIR / "data" / "raw"

PROCESSED_DIR = BASE_DIR / "data" / "processed"

CLASSIFIED_DIR = PROCESSED_DIR / "scan_classified"

HEADER_DIR = PROCESSED_DIR / "scan_headers"

OUTPUT_DIR = PROCESSED_DIR / "scan_ocr"

MIN_CONFIDENCE = 70.0

BATCH_SIZE = 36

VALID_GRADES = {
    "AA", "AB", "BB", "BC",
    "CC", "CD", "DD", "F", "I"
}


# ==========================================================
# VALIDATE RECOGNIZED VALUES
# ==========================================================

def validate_ocr_value(
    text: str,
    field_type: str
):

    text = text.strip()

    if not text:
        return None

    if field_type == "grade":

        value = text.upper()

        if value in VALID_GRADES:
            return value

        return None

    if field_type == "registration":

        if re.fullmatch(r"[0-9]{7,10}", text):
            return text

        return None

    if field_type == "serial":

        if (
            re.fullmatch(r"[0-9]{1,4}", text)
            and int(text) > 0
        ):
            return text

        return None

    if field_type == "points":

        if (
            re.fullmatch(r"[0-9]{1,2}", text)
            and 0 <= int(text) <= 10
        ):
            return text

        return None

    if field_type == "gp":

        if (
            re.fullmatch(r"[0-9]{1,4}", text)
            and 0 <= int(text) <= 1000
        ):
            return text

        return None

    if field_type in {"sgpa", "cgpa"}:

        if re.fullmatch(
            r"[0-9]{1,2}\.[0-9]{1,2}",
            text
        ):

            value = Decimal(text)

            if Decimal("0") <= value <= Decimal("10"):
                return text

        return None

    return None


# ==========================================================
# PREPROCESS SHORT VALUES FOR OCR
# ==========================================================

def prepare_short_value(
    image: np.ndarray
) -> np.ndarray:

    prepared = prepare_ocr_image(
        image
    )

    _, binary = cv2.threshold(
        prepared,
        169,
        255,
        cv2.THRESH_BINARY
    )

    foreground = np.where(
        binary < 255
    )

    if len(foreground[0]) == 0:

        return np.full(
            (1, 1),
            255,
            dtype=np.uint8
        )

    y0 = int(np.min(foreground[0]))
    y1 = int(np.max(foreground[0])) + 1

    x0 = int(np.min(foreground[1]))
    x1 = int(np.max(foreground[1])) + 1

    return binary[
        y0:y1,
        x0:x1
    ]


# ==========================================================
# MULTI-COLUMN OCR BATCH
# ==========================================================

def recognize_grid_batch(
    images: list[np.ndarray],
    psm: int = 6
) -> list[dict]:

    if not images:
        return []

    prepared = [
        prepare_short_value(image)
        for image in images
    ]

    tile_width = max(
        image.shape[1]
        for image in prepared
    ) + 40

    tile_height = max(
        image.shape[0]
        for image in prepared
    ) + 40

    columns = min(
        6,
        len(prepared)
    )

    rows = (
        len(prepared) + columns - 1
    ) // columns

    sheet = np.full(
        (
            rows * tile_height,
            columns * tile_width
        ),
        255,
        dtype=np.uint8
    )

    for index, image in enumerate(prepared):

        row = index // columns

        column = index % columns

        height, width = image.shape

        x0 = (
            column * tile_width
            + (tile_width - width) // 2
        )

        y0 = (
            row * tile_height
            + (tile_height - height) // 2
        )

        sheet[
            y0:y0 + height,
            x0:x0 + width
        ] = image

    data = pytesseract.image_to_data(
        sheet,
        lang="eng",
        config=f"--oem 3 --psm {psm}",
        output_type=pytesseract.Output.DICT,
        timeout=60
    )

    words = [
        []
        for _ in prepared
    ]

    ambiguous = set()

    for index, raw_text in enumerate(data["text"]):

        text = str(raw_text).strip()

        if not text:
            continue

        confidence = float(
            data["conf"][index]
        )

        if confidence < 0:
            continue

        x0 = int(data["left"][index])

        y0 = int(data["top"][index])

        width = int(data["width"][index])

        height = int(data["height"][index])

        if width <= 0 or height <= 0:
            continue

        x1 = x0 + width - 1

        y1 = y0 + height - 1

        first_column = x0 // tile_width

        last_column = x1 // tile_width

        first_row = y0 // tile_height

        last_row = y1 // tile_height

        # Reject words crossing a tile boundary.
        if (
            first_column != last_column
            or first_row != last_row
        ):

            for row in range(
                first_row,
                last_row + 1
            ):

                for column in range(
                    first_column,
                    last_column + 1
                ):

                    tile_index = (
                        row * columns + column
                    )

                    if (
                        0 <= column < columns
                        and 0 <= tile_index < len(prepared)
                    ):

                        ambiguous.add(
                            tile_index
                        )

            continue

        tile_index = (
            first_row * columns
            + first_column
        )

        if not (
            0 <= first_column < columns
            and 0 <= tile_index < len(prepared)
        ):
            continue

        words[tile_index].append({
            "text": text,
            "confidence": confidence,
            "left": x0
        })

    results = []

    for index, tokens in enumerate(words):

        tokens.sort(
            key=lambda token: token["left"]
        )

        text = " ".join(
            token["text"]
            for token in tokens
        )

        confidence = min(
            (
                token["confidence"]
                for token in tokens
            ),
            default=-1.0
        )

        results.append({
            "text": text,
            "confidence": round(
                confidence,
                2
            ),
            "ambiguous": index in ambiguous
        })

    return results


# ==========================================================
# ACCEPT OR REVIEW OCR READING
# ==========================================================

def assess_reading(
    reading: dict,
    field_type: str
):

    normalized = validate_ocr_value(
        reading["text"],
        field_type
    )

    if (
        normalized is not None
        and reading["confidence"] >= MIN_CONFIDENCE
        and not reading["ambiguous"]
    ):

        return {
            "ocr_status": "OCR_READ_CANDIDATE",
            "value": normalized,
            "raw_text": reading["text"],
            "confidence": reading["confidence"]
        }

    return {
        "ocr_status": "OCR_REVIEW_REQUIRED",
        "value": None,
        "raw_text": reading["text"],
        "confidence": reading["confidence"],
        "ocr_reason": (
            "LOW_CONFIDENCE_OR_INVALID_FORMAT"
        )
    }


# ==========================================================
# OCR BATCH WITH FALLBACK
# ==========================================================

def read_batch(
    images: list[np.ndarray],
    field_type: str
):

    short_fields = {
        "grade",
        "points",
        "serial"
    }

    if field_type in short_fields:

        primary = recognize_grid_batch(
            images,
            psm=6
        )

        primary_method = "GRID_PSM6"

    else:

        primary = recognize_tiles(
            images,
            psm=11
        )

        primary_method = "VERTICAL_PSM11"

    if len(primary) != len(images):

        raise RuntimeError(
            "Primary OCR batch length mismatch."
        )

    results = []

    retry_indexes = []

    for index, reading in enumerate(primary):

        result = assess_reading(
            reading,
            field_type
        )

        result["ocr_method"] = primary_method

        results.append(result)

        if result["ocr_status"] != "OCR_READ_CANDIDATE":

            retry_indexes.append(index)

    if not retry_indexes:

        return results

    retry_images = [
        images[index]
        for index in retry_indexes
    ]

    if field_type in short_fields:

        fallback = recognize_grid_batch(
            retry_images,
            psm=11
        )

        fallback_method = "GRID_PSM11"

    else:

        fallback = recognize_grid_batch(
            retry_images,
            psm=6
        )

        fallback_method = "GRID_PSM6"

    if len(fallback) != len(retry_indexes):

        raise RuntimeError(
            "Fallback OCR batch length mismatch."
        )

    for index, reading in zip(
        retry_indexes,
        fallback
    ):

        primary_value = validate_ocr_value(
            primary[index]["text"],
            field_type
        )

        fallback_value = validate_ocr_value(
            reading["text"],
            field_type
        )

        disagreement = (
            primary_value is not None
            and fallback_value is not None
            and primary_value != fallback_value
        )

        if disagreement:

            results[index]["ocr_reason"] = (
                "OCR_DISAGREEMENT"
            )

            results[index]["fallback_text"] = (
                reading["text"]
            )

            results[index]["fallback_confidence"] = (
                reading["confidence"]
            )

            continue

        retry_result = assess_reading(
            reading,
            field_type
        )

        if (
            retry_result["ocr_status"]
            == "OCR_READ_CANDIDATE"
        ):

            retry_result["ocr_method"] = (
                fallback_method
            )

            retry_result["primary_text"] = (
                primary[index]["text"]
            )

            retry_result["primary_confidence"] = (
                primary[index]["confidence"]
            )

            results[index] = retry_result

        else:

            results[index]["fallback_text"] = (
                reading["text"]
            )

            results[index]["fallback_confidence"] = (
                reading["confidence"]
            )

    return results


# ==========================================================
# IDENTIFY FIELD TYPES
# ==========================================================

def build_field_types(
    mapping: dict,
    column_count: int
):

    fields = {
        mapping["serial_column"]: "serial",
        mapping["registration_column"]: "registration",
        mapping["gp_column"]: "gp",
        mapping["sgpa_column"]: "sgpa",
        mapping["cgpa_column"]: "cgpa"
    }

    for subject in mapping["subjects"]:

        points_column = subject["points_column"]

        grade_column = subject["grade_column"]

        if grade_column != points_column + 1:

            raise ValueError(
                "Invalid grade and points column order."
            )

        if (
            points_column in fields
            or grade_column in fields
        ):

            raise ValueError(
                "Duplicate column assignment."
            )

        fields[points_column] = "points"

        fields[grade_column] = "grade"

    if set(fields) != set(range(column_count)):

        raise ValueError(
            "Incomplete column mapping."
        )

    return fields


# ==========================================================
# OCR STUDENT CELLS ON ONE PAGE
# ==========================================================

def process_page(
    gray: np.ndarray,
    page_data: dict,
    mapping: dict
):

    height, width = gray.shape

    column_count = page_data["columns"]

    fields = build_field_types(
        mapping,
        column_count
    )

    records = []

    groups = defaultdict(list)

    for cell in page_data["cells"]:

        # Skip header row.
        if cell["row_index"] == 0:
            continue

        field_type = fields[
            cell["column_index"]
        ]

        record = {
            **cell,
            "field_type": field_type,
            "value": None
        }

        record_index = len(records)

        records.append(record)

        # Never pass blocked cells to OCR.
        if (
            cell["status"] != "OCR_CANDIDATE"
            or cell["ocr_allowed"] is not True
        ):

            record["ocr_status"] = "OCR_BLOCKED"

            record["ocr_reason"] = cell["status"]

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

        groups[field_type].append(
            (record_index, crop)
        )

    expected_body_count = (
        page_data["rows"] - 1
    ) * column_count

    if len(records) != expected_body_count:

        raise ValueError(
            "Unexpected student cell count."
        )

    for field_type, items in groups.items():

        print(
            f"  Reading {field_type}: "
            f"{len(items)} cells",
            flush=True
        )

        for start in range(
            0,
            len(items),
            BATCH_SIZE
        ):

            batch = items[
                start:start + BATCH_SIZE
            ]

            images = [
                crop
                for _, crop in batch
            ]

            readings = read_batch(
                images,
                field_type
            )

            for (
                record_index,
                _
            ), reading in zip(
                batch,
                readings
            ):

                records[record_index].update(
                    reading
                )

    counts = Counter(
        record["ocr_status"]
        for record in records
    )

    return records, counts


# ==========================================================
# PROCESS PDF
# ==========================================================

def process_pdf(
    pdf_path: Path,
    selected_page: int | None = None
):

    classified_path = (
        CLASSIFIED_DIR
        / pdf_path.stem
        / "classified_cells.json"
    )

    header_path = (
        HEADER_DIR
        / pdf_path.stem
        / "headers.json"
    )

    if not (
        classified_path.exists()
        and header_path.exists()
    ):

        print(
            f"Required manifests missing for "
            f"{pdf_path.name}"
        )

        return

    with classified_path.open(
        "r",
        encoding="utf-8"
    ) as file:

        classified = json.load(file)

    with header_path.open(
        "r",
        encoding="utf-8"
    ) as file:

        headers = json.load(file)

    source_hash = calculate_file_hash(
        pdf_path
    )

    if (
        classified["source_sha256"] != source_hash
        or headers["source_sha256"] != source_hash
        or classified["source_pdf"] != pdf_path.name
        or headers["source_pdf"] != pdf_path.name
    ):

        raise ValueError(
            "Source PDF mismatch."
        )

    if (
        headers["source_classification_sha256"]
        != calculate_file_hash(classified_path)
    ):

        raise ValueError(
            "Classification manifest has changed."
        )

    dpi = classified["dpi"]

    if headers["dpi"] != dpi:

        raise ValueError(
            "Manifest DPI mismatch."
        )

    header_pages = {
        page["page_number"]: page
        for page in headers["pages"]
    }

    if len(header_pages) != len(headers["pages"]):

        raise ValueError(
            "Duplicate header page."
        )

    classified_page_numbers = [
        page["page_number"]
        for page in classified["pages"]
    ]

    if (
        len(classified_page_numbers)
        != len(set(classified_page_numbers))
        or set(classified_page_numbers)
        != set(header_pages)
    ):

        raise ValueError(
            "Page manifest mismatch."
        )

    if (
        selected_page is not None
        and selected_page not in classified_page_numbers
    ):

        raise ValueError(
            "Selected scanned page not found."
        )

    total_counts = Counter()

    processed_pages = 0

    review_pages = 0

    page_results = []

    print("\n" + "=" * 60)
    print(f"PDF: {pdf_path.name}")
    print("=" * 60)

    with pymupdf.open(pdf_path) as document:

        for page_data in classified["pages"]:

            page_number = page_data["page_number"]

            if (
                selected_page is not None
                and page_number != selected_page
            ):
                continue

            print(f"\nPage: {page_number}")

            header = header_pages[
                page_number
            ]

            if (
                page_data["status"] != "CLASSIFIED"
                or header["status"]
                != "HEADER_LAYOUT_CANDIDATE"
            ):

                review_pages += 1

                page_results.append({
                    "page_number": page_number,
                    "status": "REVIEW_REQUIRED",
                    "reason": "HEADER_OR_LAYOUT_UNCERTAIN"
                })

                print(
                    "Page skipped: header or layout "
                    "requires review."
                )

                continue

            page = document[
                page_number - 1
            ]

            gray = render_page(
                page,
                dpi=dpi
            )

            records, counts = process_page(
                gray,
                page_data,
                header["column_mapping"]
            )

            total_counts.update(counts)

            processed_pages += 1

            page_results.append({
                "page_number": page_number,
                "status": "OCR_PROCESSED",
                "column_mapping": header["column_mapping"],
                "body_cell_count": len(records),
                "status_counts": dict(counts),
                "cells": records
            })

            for status, count in counts.items():

                print(
                    f"{status}: {count}"
                )

    output_folder = (
        OUTPUT_DIR / pdf_path.stem
    )

    output_folder.mkdir(
        parents=True,
        exist_ok=True
    )

    # Pilot runs do not overwrite full extraction.
    if selected_page is None:

        filename = "ocr_cells.json"

    else:

        filename = (
            f"page_{selected_page:03d}_ocr.json"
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
                "source_pdf": pdf_path.name,
                "source_sha256": source_hash,
                "source_header_sha256": (
                    calculate_file_hash(
                        header_path
                    )
                ),
                "source_classification_sha256": (
                    calculate_file_hash(
                        classified_path
                    )
                ),
                "dpi": dpi,
                "selected_page": selected_page,
                "pages": page_results
            },
            file,
            indent=2
        )

    print("\nSUMMARY")

    print("Processed pages:", processed_pages)

    print("Review pages:", review_pages)

    print(
        "Total body cells:",
        sum(total_counts.values())
    )

    for status in [
        "OCR_READ_CANDIDATE",
        "OCR_REVIEW_REQUIRED",
        "OCR_BLOCKED"
    ]:

        print(
            f"{status}: {total_counts[status]}"
        )

    print("Saved:", output_path)


# ==========================================================
# MAIN FUNCTION
# ==========================================================

def main():

    parser = argparse.ArgumentParser(
        description="OCR scanned student result cells"
    )

    parser.add_argument(
        "--match",
        default="*.pdf"
    )

    parser.add_argument(
        "--page",
        type=int,
        default=None,
        help="Process one scanned page for testing"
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


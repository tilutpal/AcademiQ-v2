
from pathlib import Path
from collections import Counter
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


BASE_DIR = Path(__file__).resolve().parents[2]

RAW_DIR = BASE_DIR / "data" / "raw"

CLASSIFIED_DIR = (
    BASE_DIR
    / "data"
    / "processed"
    / "scan_classified"
)

CELL_DIR = (
    BASE_DIR
    / "data"
    / "processed"
    / "scan_cells"
)

OUTPUT_DIR = (
    BASE_DIR
    / "data"
    / "processed"
    / "scan_headers"
)

MIN_HEADER_CONFIDENCE = 70.0


# ==========================================================
# PREPARE AN ELIGIBLE CELL FOR OCR
# ==========================================================

def prepare_ocr_image(
    image: np.ndarray
) -> np.ndarray:

    if image.ndim != 2 or image.size == 0:

        raise ValueError(
            "Invalid OCR image."
        )

    cleaned = image.copy()

    height, width = cleaned.shape

    # Remove long vertical border remnants
    # only near the left and right edges.

    positions = np.arange(width)

    edge_width = max(
        2,
        round(width * 0.15)
    )

    edge_columns = (
        (positions < edge_width)
        | (positions >= width - edge_width)
    )

    dark_coverage = np.mean(
        cleaned < 200,
        axis=0
    )

    border_columns = (
        edge_columns
        & (dark_coverage >= 0.70)
    )

    cleaned[:, border_columns] = 255

    # Upscale small characters for OCR.
    resized = cv2.resize(
        cleaned,
        None,
        fx=3,
        fy=3,
        interpolation=cv2.INTER_CUBIC
    )

    return resized


# ==========================================================
# BATCH OCR
# ==========================================================

def recognize_tiles(
    images: list[np.ndarray],
    psm: int = 11
) -> list[dict]:

    if not images:
        return []

    prepared = [
        prepare_ocr_image(image)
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

    # Place each cell in its own vertical tile.
    sheet = np.full(
        (
            tile_height * len(prepared),
            tile_width
        ),
        255,
        dtype=np.uint8
    )

    for index, image in enumerate(prepared):

        height, width = image.shape

        x0 = (tile_width - width) // 2

        y0 = (
            index * tile_height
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

        left = int(data["left"][index])

        top = int(data["top"][index])

        height = int(data["height"][index])

        if height <= 0:
            continue

        first_tile = top // tile_height

        last_tile = (
            top + height - 1
        ) // tile_height

        # Do not assign words that cross tile
        # boundaries to either cell.
        if first_tile != last_tile:

            for tile_index in range(
                first_tile,
                last_tile + 1
            ):

                if 0 <= tile_index < len(prepared):

                    ambiguous.add(
                        tile_index
                    )

            continue

        if not (
            0 <= first_tile < len(prepared)
        ):
            continue

        words[first_tile].append({
            "text": text,
            "confidence": confidence,
            "left": left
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
# NORMALIZE AND VALIDATE HEADERS
# ==========================================================

def normalize_header(
    text: str,
    column_index: int,
    column_count: int
):

    # Remove whitespace and minor boundary artifacts.
    # Do not substitute letters for numbers.

    cleaned = re.sub(
        r"\s+",
        "",
        text.upper().strip(" |.")
    )

    label = cleaned.replace(".", "")

    # Serial number column.
    if column_index == 0:

        if label in {
            "SLNO",
            "SINO",
            "SNO"
        }:

            return "SLNO"

        return None

    # Registration number column.
    if column_index == 1:

        if label in {
            "REGNNO",
            "REGNO",
            "REGISTRATIONNO"
        }:

            return "REGN_NO"

        return None

    # Final three summary columns.
    if column_index >= column_count - 3:

        expected = [
            "GP",
            "SGPA",
            "CGPA"
        ][
            column_index - (column_count - 3)
        ]

        if label == expected:

            return expected

        return None

    # Course code columns.
    if column_index % 2 == 0:

        match = re.fullmatch(
            r"([A-Z]{2,4})([0-9]{3,4})",
            cleaned
        )

        if match:

            return (
                f"{match.group(1)} "
                f"{match.group(2)}"
            )

        return None

    # Course credit columns.
    match = re.fullmatch(
        r"(?:\(([0-9]{1,2})\)|([0-9]{1,2}))",
        cleaned
    )

    if match:

        credits = int(
            match.group(1)
            or match.group(2)
        )

        if 0 <= credits <= 12:

            return str(credits)

    return None


# ==========================================================
# VERIFY INDIVIDUAL OCR HEADER
# ==========================================================

def verify_header(
    primary: dict,
    image: np.ndarray,
    column_index: int,
    column_count: int
) -> dict:

    primary_value = normalize_header(
        primary["text"],
        column_index,
        column_count
    )

    if (
        primary_value is not None
        and not primary["ambiguous"]
        and primary["confidence"] >= MIN_HEADER_CONFIDENCE
    ):

        return {
            "status": "HEADER_CANDIDATE",
            "value": primary_value,
            "raw_text": primary["text"],
            "confidence": primary["confidence"],
            "method": "BATCH_PSM11"
        }

    # Retry uncertain headers individually.
    fallback = recognize_tiles(
        [image],
        psm=7
    )[0]

    fallback_value = normalize_header(
        fallback["text"],
        column_index,
        column_count
    )

    conflict = (
        primary_value is not None
        and fallback_value is not None
        and primary_value != fallback_value
    )

    if (
        fallback_value is not None
        and fallback["confidence"] >= MIN_HEADER_CONFIDENCE
        and not fallback["ambiguous"]
        and not conflict
    ):

        return {
            "status": "HEADER_CANDIDATE",
            "value": fallback_value,
            "raw_text": fallback["text"],
            "confidence": fallback["confidence"],
            "method": "INDIVIDUAL_PSM7"
        }

    return {
        "status": "REVIEW_REQUIRED",
        "value": None,
        "raw_text": primary["text"],
        "confidence": primary["confidence"],
        "fallback_text": fallback["text"],
        "fallback_confidence": fallback["confidence"],
        "reason": (
            "OCR_DISAGREEMENT"
            if conflict
            else "INVALID_OR_LOW_CONFIDENCE_HEADER"
        )
    }


# ==========================================================
# BUILD SUBJECT COLUMN MAPPING
# ==========================================================

def build_column_mapping(
    headers: list[dict],
    column_count: int
):

    if (
        column_count < 7
        or (column_count - 5) % 2 != 0
    ):

        return None

    if len(headers) != column_count:

        return None

    if any(
        header["status"] != "HEADER_CANDIDATE"
        for header in headers
    ):

        return None

    subjects = []

    seen_codes = set()

    for column_index in range(
        2,
        column_count - 3,
        2
    ):

        course_code = headers[
            column_index
        ]["value"]

        credits = int(
            headers[
                column_index + 1
            ]["value"]
        )

        if course_code in seen_codes:

            return None

        seen_codes.add(
            course_code
        )

        subjects.append({
            "course_code": course_code,
            "credits": credits,
            "points_column": column_index,
            "grade_column": column_index + 1
           
        })

    return {
        "serial_column": 0,
        "registration_column": 1,
        "subjects": subjects,
        "gp_column": column_count - 3,
        "sgpa_column": column_count - 2,
        "cgpa_column": column_count - 1
    }


# ==========================================================
# EXTRACT PAGE HEADER
# ==========================================================

def extract_page_header(
    gray: np.ndarray,
    page_data: dict
):

    height, width = gray.shape

    column_count = page_data["columns"]

    header_cells = sorted(
        [
            cell
            for cell in page_data["cells"]
            if cell["row_index"] == 0
        ],
        key=lambda cell: cell["column_index"]
    )

    if len(header_cells) != column_count:

        raise ValueError(
            "Incomplete header row."
        )

    if [
        cell["column_index"]
        for cell in header_cells
    ] != list(range(column_count)):

        raise ValueError(
            "Header column index mismatch."
        )

    eligible_images = []

    eligible_columns = []

    headers = {}

    for cell in header_cells:

        column_index = cell["column_index"]

        # Mandatory safety gate.
        if (
            cell["status"] != "OCR_CANDIDATE"
            or cell["ocr_allowed"] is not True
        ):

            headers[column_index] = {
                "column_index": column_index,
                "status": "REVIEW_REQUIRED",
                "value": None,
                "reason": (
                    "HEADER_OCR_BLOCKED"
                ),
                "cell_status": cell["status"]
            }

            continue

        bbox = cell["inner_bbox"]

        validate_bbox(
            bbox,
            width,
            height
        )

        x0, y0, x1, y1 = bbox

        image = gray[
            y0:y1,
            x0:x1
        ]

        eligible_images.append(
            image
        )

        eligible_columns.append(
            column_index
        )

    # OCR only the eligible header images.
    recognized = recognize_tiles(
        eligible_images,
        psm=11
    )

    for column_index, image, primary in zip(
        eligible_columns,
        eligible_images,
        recognized
    ):

        result = verify_header(
            primary,
            image,
            column_index,
            column_count
        )

        headers[column_index] = {
            "column_index": column_index,
            **result
        }

    ordered_headers = [
        headers[index]
        for index in range(column_count)
    ]

    mapping = build_column_mapping(
        ordered_headers,
        column_count
    )

    return (
        ordered_headers,
        mapping
    )


# ==========================================================
# PROCESS PDF
# ==========================================================

def process_pdf(
    pdf_path: Path
):

    manifest_path = (
        CLASSIFIED_DIR
        / pdf_path.stem
        / "classified_cells.json"
    )

    cells_path = (
        CELL_DIR
        / pdf_path.stem
        / "cells.json"
    )

    if not (
        manifest_path.exists()
        and cells_path.exists()
    ):

        print(
            f"No classified cells found for "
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
            "Source PDF mismatch."
        )

    if (
        manifest["source_cells_sha256"]
        != calculate_file_hash(cells_path)
    ):

        raise ValueError(
            "Cell manifest has changed."
        )

    dpi = manifest["dpi"]

    page_results = []

    complete_pages = 0

    review_pages = 0

    total_headers = 0

    counts = Counter()

    print("\n" + "=" * 60)
    print(f"PDF: {pdf_path.name}")
    print("=" * 60)

    with pymupdf.open(pdf_path) as document:

        expected_pages = {
            index + 1
            for index, page in enumerate(document)
            if not page.get_text("words")
        }

        actual_pages = [
            page["page_number"]
            for page in manifest["pages"]
        ]

        if (
            len(actual_pages) != len(set(actual_pages))
            or set(actual_pages) != expected_pages
        ):

            raise ValueError(
                "Scanned page coverage mismatch."
            )

        for page_data in manifest["pages"]:

            page_number = page_data["page_number"]

            print(f"\nPage: {page_number}")

            if page_data["status"] != "CLASSIFIED":

                review_pages += 1

                page_results.append({
                    "page_number": page_number,
                    "status": "REVIEW_REQUIRED",
                    "reason": "CELL_CLASSIFICATION_INCOMPLETE"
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
                headers,
                mapping
            ) = extract_page_header(
                gray,
                page_data
            )

            status_counts = Counter(
                header["status"]
                for header in headers
            )

            counts.update(
                status_counts
            )

            total_headers += len(headers)

            if mapping is not None:

                complete_pages += 1

                status = "HEADER_LAYOUT_CANDIDATE"

            else:

                review_pages += 1

                status = "HEADER_REVIEW_REQUIRED"

            page_results.append({
                "page_number": page_number,
                "status": status,
                "column_count": page_data["columns"],
                "headers": headers,
                "column_mapping": mapping
            })

            print(
                "Physical columns:",
                page_data["columns"]
            )

            print(
                "Header candidates:",
                status_counts["HEADER_CANDIDATE"]
            )

            print(
                "Header review:",
                status_counts["REVIEW_REQUIRED"]
            )

            if mapping is not None:

                print(
                    "Subjects detected:",
                    len(mapping["subjects"])
                )

            else:

                for header in headers:

                    if header["status"] == "REVIEW_REQUIRED":

                        print(
                            "Review column:",
                            header["column_index"],
                            "|",
                            header.get(
                                "reason",
                                "UNKNOWN"
                            )
                        )

            print("Status:", status)

    output_folder = (
        OUTPUT_DIR / pdf_path.stem
    )

    output_folder.mkdir(
        parents=True,
        exist_ok=True
    )

    output_path = (
        output_folder / "headers.json"
    )

    with output_path.open(
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            {
                "source_pdf": pdf_path.name,
                "source_sha256": source_hash,
                "source_classification_sha256": (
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
        "Header layout candidates:",
        complete_pages
    )

    print(
        "Review pages:",
        review_pages
    )

    print(
        "Total header cells:",
        total_headers
    )

    print(
        "Header candidates:",
        counts["HEADER_CANDIDATE"]
    )

    print(
        "Header cells requiring review:",
        counts["REVIEW_REQUIRED"]
    )

    print("Saved:", output_path)


# ==========================================================
# MAIN FUNCTION
# ==========================================================

def main():

    parser = argparse.ArgumentParser(
        description=(
            "Extract scanned result table headers"
        )
    )

    parser.add_argument(
        "--match",
        default="*.pdf"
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

        process_pdf(pdf_path)


if __name__ == "__main__":

    main()

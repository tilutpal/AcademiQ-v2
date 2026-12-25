
from pathlib import Path
from dataclasses import dataclass
from typing import Iterator
import argparse
import hashlib
import json

import cv2
import numpy as np
import pymupdf

from backend.extraction.scan_preprocessor import render_page
from backend.extraction.grid_reconstructor import reconstruct_grid


BASE_DIR = Path(__file__).resolve().parents[2]

RAW_DIR = BASE_DIR / "data" / "raw"

LAYOUT_DIR = (
    BASE_DIR / "data" / "processed" / "scan_layouts"
)

OUTPUT_DIR = (
    BASE_DIR / "data" / "processed" / "scan_cells"
)


@dataclass
class CellCrop:

    row_index: int
    column_index: int

    bbox: tuple[int, int, int, int]
    inner_bbox: tuple[int, int, int, int]

    original_crop: np.ndarray
    inner_crop: np.ndarray


def validate_boundaries(
    positions: list[int],
    image_limit: int
):

    if len(positions) < 2:
        raise ValueError("Insufficient boundaries")

    if any(
        position < 0 or position >= image_limit
        for position in positions
    ):
        raise ValueError("Boundary outside image")

    if any(
        b - a < 8
        for a, b in zip(
            positions,
            positions[1:]
        )
    ):
        raise ValueError(
            "Invalid or excessively small cell"
        )


def segment_cells(
    gray: np.ndarray,
    x_positions: list[int],
    y_positions: list[int]
) -> Iterator[CellCrop]:

    height, width = gray.shape

    validate_boundaries(
        x_positions,
        width
    )

    validate_boundaries(
        y_positions,
        height
    )

    row_count = len(y_positions) - 1

    column_count = len(x_positions) - 1

    for row_index in range(row_count):

        for column_index in range(column_count):

            x0 = x_positions[column_index]
            x1 = x_positions[column_index + 1]

            y0 = y_positions[row_index]
            y1 = y_positions[row_index + 1]

            cell_width = x1 - x0
            cell_height = y1 - y0

            original_crop = gray[
                y0:y1,
                x0:x1
            ]

            # Small proportional inset to avoid
            # including table borders in later OCR.
            margin = max(
                2,
                round(
                    min(
                        cell_width,
                        cell_height
                    ) * 0.12
                )
            )

            inner_x0 = x0 + margin
            inner_x1 = x1 - margin

            inner_y0 = y0 + margin
            inner_y1 = y1 - margin

            inner_crop = gray[
                inner_y0:inner_y1,
                inner_x0:inner_x1
            ]

            if inner_crop.size == 0:
                raise ValueError(
                    "Empty interior cell crop"
                )

            yield CellCrop(
                row_index=row_index,
                column_index=column_index,

                bbox=(x0, y0, x1, y1),

                inner_bbox=(
                    inner_x0,
                    inner_y0,
                    inner_x1,
                    inner_y1
                ),

                original_crop=original_crop,
                inner_crop=inner_crop
            )


def calculate_file_hash(
    pdf_path: Path
) -> str:

    with pdf_path.open("rb") as file:

        return hashlib.file_digest(
            file,
            "sha256"
        ).hexdigest()


def save_debug_overlay(
    gray: np.ndarray,
    x_positions: list[int],
    y_positions: list[int],
    output_path: Path
):

    preview = cv2.cvtColor(
        gray,
        cv2.COLOR_GRAY2BGR
    )

    colour = (0, 170, 0)

    for x in x_positions:

        cv2.line(
            preview,
            (x, y_positions[0]),
            (x, y_positions[-1]),
            colour,
            2
        )

    for y in y_positions:

        cv2.line(
            preview,
            (x_positions[0], y),
            (x_positions[-1], y),
            colour,
            2
        )

    success, encoded = cv2.imencode(
        ".png",
        preview
    )

    if not success:
        raise RuntimeError(
            "Could not encode overlay."
        )

    encoded.tofile(str(output_path))


def process_pdf(
    pdf_path: Path,
    debug: bool = False
):

    layout_path = (
        LAYOUT_DIR
        / pdf_path.stem
        / "geometry.json"
    )

    if not layout_path.exists():

        print(
            f"No saved grid geometry for "
            f"{pdf_path.name}"
        )
        return

    with layout_path.open(
        "r",
        encoding="utf-8"
    ) as file:

        layout = json.load(file)

    if layout["source_pdf"] != pdf_path.name:
        raise ValueError("Source PDF mismatch")

    dpi = layout["dpi"]

    layouts = {
        page["page_number"]: page
        for page in layout["pages"]
    }

    if len(layouts) != len(layout["pages"]):
        raise ValueError("Duplicate page geometry")

    output_folder = OUTPUT_DIR / pdf_path.stem

    output_folder.mkdir(
        parents=True,
        exist_ok=True
    )

    page_results = []

    segmented_pages = 0
    review_pages = 0
    total_cells = 0

    source_hash = calculate_file_hash(
        pdf_path
    )

    print("\n" + "=" * 60)
    print(f"PDF: {pdf_path.name}")
    print("=" * 60)

    with pymupdf.open(pdf_path) as document:

        for page_index, page in enumerate(document):

            if page.get_text("words"):
                continue

            page_number = page_index + 1

            print(f"\nPage: {page_number}")

            geometry = layouts.get(
                page_number
            )

            try:

                if geometry is None:
                    raise ValueError(
                        "Missing page geometry"
                    )

                if geometry["status"] != "GRID_CANDIDATE":
                    raise ValueError(
                        "Grid requires review"
                    )

                gray = render_page(
                    page,
                    dpi=dpi
                )

                height, width = gray.shape

                if (
                    height != geometry["height"]
                    or width != geometry["width"]
                ):
                    raise ValueError(
                        "Image dimensions changed"
                    )

                xs = geometry["x_positions"]
                ys = geometry["y_positions"]

                # Verify that the saved geometry
                # still matches the current page.
                fresh = reconstruct_grid(
                    gray,
                    page_number
                )

                if (
                    fresh.status != "GRID_CANDIDATE"
                    or fresh.x_positions != xs
                    or fresh.y_positions != ys
                ):
                    raise ValueError(
                        "Saved geometry is outdated"
                    )

                cells = []

                for cell in segment_cells(
                    gray,
                    xs,
                    ys
                ):

                    # Save coordinates only.
                    # Original image crops remain in memory.
                    cells.append({
                        "row_index": cell.row_index,
                        "column_index": cell.column_index,
                        "bbox": cell.bbox,
                        "inner_bbox": cell.inner_bbox
                    })

                row_count = len(ys) - 1

                column_count = len(xs) - 1

                expected_cells = (
                    row_count * column_count
                )

                if len(cells) != expected_cells:
                    raise ValueError(
                        "Unexpected cell count"
                    )

                if debug:

                    save_debug_overlay(
                        gray,
                        xs,
                        ys,
                        output_folder
                        / f"page_{page_number:03d}_overlay.png"
                    )

                page_results.append({
                    "page_number": page_number,
                    "status": "SEGMENTED",
                    "rows": row_count,
                    "columns": column_count,
                    "cell_count": len(cells),
                    "cells": cells
                })

                segmented_pages += 1
                total_cells += len(cells)

                print("Rows:", row_count)
                print("Columns:", column_count)
                print("Cells:", len(cells))
                print("Status: SEGMENTED")

            except ValueError as error:

                review_pages += 1

                page_results.append({
                    "page_number": page_number,
                    "status": "REVIEW_REQUIRED",
                    "reason": str(error)
                })

                print("Status: REVIEW_REQUIRED")
                print("Reason:", error)

    output_path = output_folder / "cells.json"

    with output_path.open(
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            {
                "source_pdf": pdf_path.name,
                "source_sha256": source_hash,
                "dpi": dpi,
                "pages": page_results
            },
            file,
            indent=2
        )

    print("\nSUMMARY")
    print("Segmented pages:", segmented_pages)
    print("Review pages:", review_pages)
    print("Total physical cells:", total_cells)
    print("Saved:", output_path)


def main():

    parser = argparse.ArgumentParser(
        description="Segment scanned result table cells"
    )

    parser.add_argument(
        "--match",
        default="*.pdf"
    )

    parser.add_argument(
        "--debug",
        action="store_true"
    )

    args = parser.parse_args()

    pdf_files = sorted(
        RAW_DIR.glob(args.match)
    )

    if not pdf_files:
        print("No matching PDFs found.")
        return

    for pdf_path in pdf_files:

        process_pdf(
            pdf_path,
            debug=args.debug
        )


if __name__ == "__main__":
    main()

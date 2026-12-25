
from pathlib import Path
from dataclasses import dataclass
import argparse

import pymupdf
import cv2
import numpy as np


BASE_DIR = Path(__file__).resolve().parents[2]

RAW_DIR = BASE_DIR / "data" / "raw"

DEBUG_DIR = (
    BASE_DIR / "data" / "processed" / "scan_debug"
)


@dataclass
class ScanPage:

    original_gray: np.ndarray
    binary: np.ndarray
    horizontal_lines: np.ndarray
    vertical_lines: np.ndarray
    grid: np.ndarray

    horizontal_positions: list[int]
    vertical_positions: list[int]

    status: str


def render_page(
    page: pymupdf.Page,
    dpi: int = 200
) -> np.ndarray:

    pixmap = page.get_pixmap(
        dpi=dpi,
        colorspace=pymupdf.csGRAY,
        alpha=False,
        annots=True
    )

    gray = np.frombuffer(
        pixmap.samples,
        dtype=np.uint8
    ).reshape(
        pixmap.height,
        pixmap.width
    ).copy()

    return gray


def binarize_image(
    gray: np.ndarray
) -> np.ndarray:

    _, binary = cv2.threshold(
        gray,
        0,
        255,
        cv2.THRESH_BINARY_INV
        + cv2.THRESH_OTSU
    )

    return binary


def detect_table_lines(
    binary: np.ndarray
):

    height, width = binary.shape

    horizontal_kernel = cv2.getStructuringElement(
        cv2.MORPH_RECT,
        (max(20, width // 35), 1)
    )

    vertical_kernel = cv2.getStructuringElement(
        cv2.MORPH_RECT,
        (1, max(20, height // 35))
    )

    horizontal_lines = cv2.morphologyEx(
        binary,
        cv2.MORPH_OPEN,
        horizontal_kernel
    )

    vertical_lines = cv2.morphologyEx(
        binary,
        cv2.MORPH_OPEN,
        vertical_kernel
    )

    grid = cv2.bitwise_or(
        horizontal_lines,
        vertical_lines
    )

    return (
        horizontal_lines,
        vertical_lines,
        grid
    )


def group_coordinates(
    coordinates: np.ndarray
) -> list[int]:

    if len(coordinates) == 0:
        return []

    groups = np.split(
        coordinates,
        np.where(
            np.diff(coordinates) > 1
        )[0] + 1
    )

    return [
        int(np.mean(group))
        for group in groups
        if len(group) > 0
    ]


def detect_line_positions(
    horizontal_lines: np.ndarray,
    vertical_lines: np.ndarray
):

    height, width = horizontal_lines.shape

    horizontal_projection = np.count_nonzero(
        horizontal_lines,
        axis=1
    )

    vertical_projection = np.count_nonzero(
        vertical_lines,
        axis=0
    )

    horizontal_candidates = np.where(
        horizontal_projection >= width * 0.40
    )[0]

    vertical_candidates = np.where(
        vertical_projection >= height * 0.40
    )[0]

    horizontal_positions = group_coordinates(
        horizontal_candidates
    )

    vertical_positions = group_coordinates(
        vertical_candidates
    )

    return (
        horizontal_positions,
        vertical_positions
    )


def preprocess_page(
    page: pymupdf.Page,
    dpi: int = 200
) -> ScanPage:

    original_gray = render_page(
        page,
        dpi
    )

    binary = binarize_image(
        original_gray
    )

    (
        horizontal_lines,
        vertical_lines,
        grid
    ) = detect_table_lines(binary)

    (
        horizontal_positions,
        vertical_positions
    ) = detect_line_positions(
        horizontal_lines,
        vertical_lines
    )

    if (
        len(horizontal_positions) >= 3
        and len(vertical_positions) >= 3
    ):
        status = "GRID_CANDIDATE"

    else:
        status = "LAYOUT_REVIEW_REQUIRED"

    return ScanPage(
        original_gray=original_gray,
        binary=binary,
        horizontal_lines=horizontal_lines,
        vertical_lines=vertical_lines,
        grid=grid,
        horizontal_positions=horizontal_positions,
        vertical_positions=vertical_positions,
        status=status
    )


def save_debug_image(
    result: ScanPage,
    pdf_path: Path,
    page_number: int
):

    output_dir = DEBUG_DIR / pdf_path.stem

    output_dir.mkdir(
        parents=True,
        exist_ok=True
    )

    output_path = (
        output_dir
        / f"page_{page_number:03d}_grid.png"
    )

    success, encoded = cv2.imencode(
        ".png",
        result.grid
    )

    if not success:
        raise RuntimeError(
            "Failed to encode debug image."
        )

    encoded.tofile(str(output_path))


def process_pdf(
    pdf_path: Path,
    dpi: int = 200,
    debug: bool = False
):

    scanned_pages = 0
    grid_candidates = 0
    review_pages = 0

    print("\n" + "=" * 60)
    print(f"PDF: {pdf_path.name}")
    print("=" * 60)

    with pymupdf.open(pdf_path) as document:

        for page_index, page in enumerate(document):

            # For the current dataset, scanned pages
            # contain no selectable words.
            if page.get_text("words"):
                continue

            page_number = page_index + 1

            scanned_pages += 1

            result = preprocess_page(
                page,
                dpi
            )

            if result.status == "GRID_CANDIDATE":
                grid_candidates += 1

            else:
                review_pages += 1

            height, width = result.original_gray.shape

            print(f"\nPage: {page_number}")
            print(f"Resolution: {width} x {height}")

            print(
                "Horizontal line candidates:",
                len(result.horizontal_positions)
            )

            print(
                "Vertical line candidates:",
                len(result.vertical_positions)
            )

            print(f"Status: {result.status}")

            if debug:
                save_debug_image(
                    result,
                    pdf_path,
                    page_number
                )

    print("\nSUMMARY")
    print(f"Scanned pages: {scanned_pages}")
    print(f"Grid candidates: {grid_candidates}")
    print(f"Layout review: {review_pages}")


def main():

    parser = argparse.ArgumentParser(
        description="Preprocess scanned result PDFs"
    )

    parser.add_argument(
        "--match",
        default="*.pdf",
        help="PDF filename pattern"
    )

    parser.add_argument(
        "--dpi",
        type=int,
        choices=[150, 200, 300],
        default=200
    )

    parser.add_argument(
        "--debug",
        action="store_true",
        help="Save detected grid images locally"
    )

    args = parser.parse_args()

    pdf_files = sorted(
        RAW_DIR.glob(args.match)
    )

    if not pdf_files:

        print("No matching PDF files found.")
        print(f"Directory: {RAW_DIR}")
        return

    for pdf_path in pdf_files:

        process_pdf(
            pdf_path,
            dpi=args.dpi,
            debug=args.debug
        )


if __name__ == "__main__":
    main()


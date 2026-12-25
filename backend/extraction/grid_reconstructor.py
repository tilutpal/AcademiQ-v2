
from pathlib import Path
from dataclasses import dataclass, asdict
import argparse
import json

import cv2
import numpy as np
import pymupdf

from backend.extraction.scan_preprocessor import render_page


BASE_DIR = Path(__file__).resolve().parents[2]

RAW_DIR = BASE_DIR / "data" / "raw"

OUTPUT_DIR = (
    BASE_DIR / "data" / "processed" / "scan_layouts"
)


@dataclass
class GridGeometry:

    page_number: int
    width: int
    height: int

    x_positions: list[int]
    y_positions: list[int]

    threshold_stable: bool
    intersection_support: float

    status: str


# ==========================================================
# MERGE NEIGHBOURING COORDINATES
# ==========================================================

def merge_coordinates(
    coordinates: np.ndarray,
    max_gap: int
) -> list[int]:

    if len(coordinates) == 0:
        return []

    groups = np.split(
        coordinates,
        np.where(
            np.diff(coordinates) > max_gap
        )[0] + 1
    )

    return [
        int(np.median(group))
        for group in groups
        if len(group) > 0
    ]


# ==========================================================
# REFINE HORIZONTAL BOUNDARIES
# ==========================================================

def refine_horizontal_boundaries(
    horizontal: np.ndarray,
    x_positions: list[int],
    original_y: list[int]
) -> list[int]:

    height, width = horizontal.shape

    if len(x_positions) < 3 or len(original_y) < 2:
        return []

    # Use serial number and registration number
    # columns as geometric anchors.
    left = x_positions[0] + 3
    right = x_positions[2] - 3

    if not (0 <= left < right <= width):
        return []

    anchor_region = horizontal[:, left:right]

    projection = np.mean(
        anchor_region > 0,
        axis=1
    )

    candidates = projection >= 0.75

    # Restrict the search to the original table area.
    start = max(
        0,
        original_y[0] - 10
    )

    end = min(
        height,
        original_y[-1] + 11
    )

    candidates[:start] = False
    candidates[end:] = False

    refined_y = merge_coordinates(
        np.flatnonzero(candidates),
        max_gap=max(3, height // 550)
    )

    if len(refined_y) < 3:
        return []

    # Verify the outer table boundaries.
    if (
        abs(refined_y[0] - original_y[0]) > 10
        or abs(refined_y[-1] - original_y[-1]) > 10
    ):
        return []

    # Verify that the reconstructed rows have
    # reasonably consistent heights.
    row_heights = np.diff(refined_y)

    median_height = np.median(row_heights)

    if (
        np.any(row_heights < median_height * 0.65)
        or np.any(row_heights > median_height * 1.35)
    ):
        return []

    return refined_y


# ==========================================================
# DETECT HORIZONTAL AND VERTICAL LINES
# ==========================================================

def detect_lines(
    gray: np.ndarray,
    threshold: int
):

    height, width = gray.shape

    _, binary = cv2.threshold(
        gray,
        threshold - 1,
        255,
        cv2.THRESH_BINARY_INV
    )

    horizontal_closed = cv2.morphologyEx(
        binary,
        cv2.MORPH_CLOSE,
        cv2.getStructuringElement(
            cv2.MORPH_RECT,
            (5, 1)
        )
    )

    vertical_closed = cv2.morphologyEx(
        binary,
        cv2.MORPH_CLOSE,
        cv2.getStructuringElement(
            cv2.MORPH_RECT,
            (1, 5)
        )
    )

    horizontal_size = max(
        21,
        width // 40
    ) | 1

    vertical_size = max(
        21,
        height // 40
    ) | 1

    horizontal = cv2.morphologyEx(
        horizontal_closed,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(
            cv2.MORPH_RECT,
            (horizontal_size, 1)
        )
    )

    vertical = cv2.morphologyEx(
        vertical_closed,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(
            cv2.MORPH_RECT,
            (1, vertical_size)
        )
    )

    horizontal_projection = np.count_nonzero(
        horizontal,
        axis=1
    )

    vertical_projection = np.count_nonzero(
        vertical,
        axis=0
    )

    raw_y = np.where(
        horizontal_projection >= width * 0.45
    )[0]

    raw_x = np.where(
        vertical_projection >= height * 0.30
    )[0]

    y_positions = merge_coordinates(
        raw_y,
        max_gap=max(3, height // 550)
    )

    x_positions = merge_coordinates(
        raw_x,
        max_gap=max(3, width // 550)
    )

    # Correct row boundaries affected by blackouts.
    y_positions = refine_horizontal_boundaries(
        horizontal,
        x_positions,
        y_positions
    )

    return (
        x_positions,
        y_positions,
        horizontal,
        vertical
    )


# ==========================================================
# COMPARE COORDINATES ACROSS THRESHOLDS
# ==========================================================

def coordinates_agree(
    first: list[int],
    second: list[int],
    tolerance: int
) -> bool:

    if not first or len(first) != len(second):
        return False

    return all(
        abs(a - b) <= tolerance
        for a, b in zip(first, second)
    )


# ==========================================================
# CALCULATE GRID INTERSECTION SUPPORT
# ==========================================================

def calculate_intersection_support(
    horizontal: np.ndarray,
    vertical: np.ndarray,
    x_positions: list[int],
    y_positions: list[int]
) -> float:

    height, width = horizontal.shape

    radius = max(
        3,
        min(height, width) // 500
    )

    total = len(x_positions) * len(y_positions)

    if total == 0:
        return 0.0

    confirmed = 0

    for y in y_positions:

        for x in x_positions:

            x0 = max(0, x - radius)
            x1 = min(width, x + radius + 1)

            y0 = max(0, y - radius)
            y1 = min(height, y + radius + 1)

            horizontal_found = np.any(
                horizontal[y0:y1, x0:x1]
            )

            vertical_found = np.any(
                vertical[y0:y1, x0:x1]
            )

            if horizontal_found and vertical_found:
                confirmed += 1

    return confirmed / total


# ==========================================================
# RECONSTRUCT GRID
# ==========================================================

def reconstruct_grid(
    gray: np.ndarray,
    page_number: int
) -> GridGeometry:

    height, width = gray.shape

    # First threshold.
    (
        x1,
        y1,
        horizontal,
        vertical
    ) = detect_lines(
        gray,
        threshold=200
    )

    # Second threshold.
    (
        x2,
        y2,
        _,
        _
    ) = detect_lines(
        gray,
        threshold=225
    )

    x_stable = coordinates_agree(
        x1,
        x2,
        tolerance=max(3, width // 550)
    )

    y_stable = coordinates_agree(
        y1,
        y2,
        tolerance=max(3, height // 550)
    )

    threshold_stable = (
        x_stable and y_stable
    )

    intersection_support = (
        calculate_intersection_support(
            horizontal,
            vertical,
            x1,
            y1
        )
    )

    enough_lines = (
        len(x1) >= 3
        and len(y1) >= 3
    )

    if (
        enough_lines
        and threshold_stable
        and intersection_support >= 0.85
    ):

        status = "GRID_CANDIDATE"

    else:

        status = "LAYOUT_REVIEW_REQUIRED"

    return GridGeometry(
        page_number=page_number,
        width=width,
        height=height,
        x_positions=x1,
        y_positions=y1,
        threshold_stable=threshold_stable,
        intersection_support=round(
            intersection_support,
            4
        ),
        status=status
    )


# ==========================================================
# SAVE GRID PREVIEW
# ==========================================================

def save_grid_preview(
    geometry: GridGeometry,
    output_path: Path
):

    # Create a blank image containing only
    # reconstructed table geometry.
    canvas = np.full(
        (geometry.height, geometry.width),
        255,
        dtype=np.uint8
    )

    xs = geometry.x_positions
    ys = geometry.y_positions

    if len(xs) < 2 or len(ys) < 2:
        return

    for x in xs:

        cv2.line(
            canvas,
            (x, ys[0]),
            (x, ys[-1]),
            0,
            2
        )

    for y in ys:

        cv2.line(
            canvas,
            (xs[0], y),
            (xs[-1], y),
            0,
            2
        )

    success, encoded = cv2.imencode(
        ".png",
        canvas
    )

    if not success:
        raise RuntimeError(
            "Could not encode grid preview."
        )

    encoded.tofile(str(output_path))


# ==========================================================
# PROCESS PDF
# ==========================================================

def process_pdf(
    pdf_path: Path,
    debug: bool = False
):

    output_folder = OUTPUT_DIR / pdf_path.stem

    output_folder.mkdir(
        parents=True,
        exist_ok=True
    )

    geometries = []

    candidate_count = 0
    review_count = 0

    print("\n" + "=" * 60)
    print(f"PDF: {pdf_path.name}")
    print("=" * 60)

    with pymupdf.open(pdf_path) as document:

        for page_index, page in enumerate(document):

            # Scanned pages in the current dataset
            # contain no selectable words.
            if page.get_text("words"):
                continue

            page_number = page_index + 1

            gray = render_page(
                page,
                dpi=200
            )

            geometry = reconstruct_grid(
                gray,
                page_number
            )

            geometries.append(
                asdict(geometry)
            )

            if geometry.status == "GRID_CANDIDATE":

                candidate_count += 1

            else:

                review_count += 1

            print(f"\nPage: {page_number}")

            print(
                "Horizontal boundaries:",
                len(geometry.y_positions)
            )

            print(
                "Vertical boundaries:",
                len(geometry.x_positions)
            )

            print(
                "Physical row bands:",
                max(
                    0,
                    len(geometry.y_positions) - 1
                )
            )

            print(
                "Physical column bands:",
                max(
                    0,
                    len(geometry.x_positions) - 1
                )
            )

            print(
                "Threshold stable:",
                geometry.threshold_stable
            )

            print(
                "Intersection support:",
                f"{geometry.intersection_support:.2%}"
            )

            print(
                f"Status: {geometry.status}"
            )

            if debug:

                save_grid_preview(
                    geometry,
                    output_folder
                    / f"page_{page_number:03d}_grid.png"
                )

    json_path = (
        output_folder / "geometry.json"
    )

    with json_path.open(
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            {
                "source_pdf": pdf_path.name,
                "dpi": 200,
                "pages": geometries
            },
            file,
            indent=2
        )

    print("\nSUMMARY")

    print(
        "Scanned pages:",
        len(geometries)
    )

    print(
        "Grid candidates:",
        candidate_count
    )

    print(
        "Layout review:",
        review_count
    )

    print("Saved:", json_path)


# ==========================================================
# MAIN FUNCTION
# ==========================================================

def main():

    parser = argparse.ArgumentParser(
        description=(
            "Reconstruct scanned PDF table grids"
        )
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

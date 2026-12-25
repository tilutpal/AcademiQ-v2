
import argparse
import fnmatch
import json
from collections import Counter
from pathlib import Path

import numpy as np
import pymupdf

from backend.extraction.scan_blank_resolver import (
    find_source_pdf,
    file_hash,
    load_json,
    inspect_blank_pixels,
    eligible_for_blank_check,
    has_ocr_evidence,
)


BASE_DIR = Path(__file__).resolve().parents[2]

INPUT_DIR = (
    BASE_DIR
    / "data"
    / "processed"
    / "scan_ocr_resolved"
)

OUTPUT_DIR = (
    BASE_DIR
    / "data"
    / "processed"
    / "scan_ocr_refined"
)

MIN_LINE_SUPPORT = 0.75


def render_page(page, dpi):
    pixmap = page.get_pixmap(
        dpi=dpi,
        colorspace=pymupdf.csGRAY,
        alpha=False,
        annots=True,
    )

    return np.frombuffer(
        pixmap.samples,
        dtype=np.uint8,
    ).reshape(
        pixmap.height,
        pixmap.width,
    )


def expected_boundaries(cells, index_key, start, end):
    groups = {}

    for cell in cells:
        index = cell[index_key]
        bbox = cell["bbox"]

        groups.setdefault(index, []).append(bbox)

    indices = sorted(groups)

    if not indices:
        raise ValueError("No cell boundaries available")

    starts = []
    ends = []

    for index in indices:
        boxes = groups[index]

        starts.append(
            int(round(np.median([
                box[start] for box in boxes
            ])))
        )

        ends.append(
            int(round(np.median([
                box[end] for box in boxes
            ])))
        )

    boundaries = [starts[0]]

    for i in range(len(indices) - 1):
        boundary = int(round(
            (ends[i] + starts[i + 1]) / 2
        ))

        boundaries.append(boundary)

    boundaries.append(ends[-1])

    if any(
        right <= left
        for left, right in zip(
            boundaries,
            boundaries[1:],
        )
    ):
        raise ValueError(
            "Invalid expected boundary order"
        )

    return indices, np.array(
        boundaries,
        dtype=int,
    )


def detect_supported_lines(
    projection,
    expected,
    merge_gap,
):
    median_spacing = float(
        np.median(np.diff(expected))
    )

    tolerance = max(
        4,
        min(
            12,
            int(round(median_spacing * 0.15)),
        ),
    )

    positions = np.arange(len(projection))

    candidates = np.flatnonzero(
        (projection >= MIN_LINE_SUPPORT)
        & (positions >= expected[0] - tolerance)
        & (positions <= expected[-1] + tolerance)
    )

    if candidates.size == 0:
        raise ValueError(
            "No strongly supported grid lines"
        )

    groups = np.split(
        candidates,
        np.where(
            np.diff(candidates) > merge_gap
        )[0] + 1,
    )

    detected = np.array([
        int(round(
            (group[0] + group[-1]) / 2
        ))
        for group in groups
        if group.size
    ], dtype=int)

    if len(detected) != len(expected):
        raise ValueError(
            "Grid boundary count mismatch: "
            f"expected {len(expected)}, "
            f"detected {len(detected)}"
        )

    shifts = np.abs(detected - expected)

    if np.any(shifts > tolerance):
        raise ValueError(
            "Detected boundaries differ excessively "
            "from original geometry"
        )

    return detected, {
        "boundary_count": len(detected),
        "maximum_shift": int(shifts.max()),
        "mean_shift": round(
            float(shifts.mean()),
            2,
        ),
    }


def align_grid(image, page):
    cells = page["cells"]

    row_ids, expected_y = expected_boundaries(
        cells,
        index_key="row_index",
        start=1,
        end=3,
    )

    column_ids, expected_x = expected_boundaries(
        cells,
        index_key="column_index",
        start=0,
        end=2,
    )

    height, width = image.shape

    x0 = int(expected_x[0])
    x1 = int(expected_x[-1])

    y0 = int(expected_y[0])
    y1 = int(expected_y[-1])

    if not (
        0 <= x0 < x1 <= width
        and 0 <= y0 < y1 <= height
    ):
        raise ValueError(
            "Original grid lies outside the image"
        )

    mapping = page["column_mapping"]

    registration_column = mapping[
        "registration_column"
    ]

    reg_index = column_ids.index(
        registration_column
    )

    anchor_right = int(
        expected_x[reg_index + 1]
    )

    if anchor_right - x0 <= 10:
        raise ValueError(
            "Insufficient registration anchor area"
        )

    dark = image < 200

    # Vertical boundaries are detected across
    # the complete student table.
    vertical_projection = dark[
        y0 + 5:y1 - 5,
        :
    ].mean(axis=0)

    # Horizontal boundaries are detected in the
    # serial and registration number area.
    # This avoids relying on blacked-out grades.
    horizontal_projection = dark[
        :,
        x0 + 5:anchor_right - 5
    ].mean(axis=1)

    aligned_x, x_audit = detect_supported_lines(
        vertical_projection,
        expected_x,
        merge_gap=max(3, width // 550),
    )

    aligned_y, y_audit = detect_supported_lines(
        horizontal_projection,
        expected_y,
        merge_gap=max(3, height // 550),
    )

    if not (
        0 <= aligned_x[0]
        < aligned_x[-1] <= width
        and 0 <= aligned_y[0]
        < aligned_y[-1] <= height
    ):
        raise ValueError(
            "Aligned grid outside image"
        )

    row_lookup = {
        index: position
        for position, index in enumerate(row_ids)
    }

    column_lookup = {
        index: position
        for position, index in enumerate(column_ids)
    }

    return {
        "x": aligned_x,
        "y": aligned_y,
        "rows": row_lookup,
        "columns": column_lookup,
        "audit": {
            "horizontal": y_audit,
            "vertical": x_audit,
        },
    }


def aligned_crop(image, geometry, cell):
    row_position = geometry["rows"][
        cell["row_index"]
    ]

    col_position = geometry["columns"][
        cell["column_index"]
    ]

    xs = geometry["x"]
    ys = geometry["y"]

    x0 = int(xs[col_position])
    x1 = int(xs[col_position + 1])

    y0 = int(ys[row_position])
    y1 = int(ys[row_position + 1])

    width = x1 - x0
    height = y1 - y0

    # Exclude only the border region after
    # independently aligning the table lines.
    inset = max(
        2,
        int(round(min(width, height) * 0.12)),
    )

    x0 += inset
    x1 -= inset

    y0 += inset
    y1 -= inset

    if not (x0 < x1 and y0 < y1):
        raise ValueError(
            "Aligned cell crop is too small"
        )

    crop = image[y0:y1, x0:x1]

    return crop, [x0, y0, x1, y1]


def refine_page(page_data, image):
    pairs = page_data.get(
        "subject_pair_resolution",
        [],
    )

    original_counts = Counter(
        pair["status"] for pair in pairs
    )

    try:
        geometry = align_grid(
            image,
            page_data,
        )

    except ValueError as error:
        page_data["grid_refinement_status"] = (
            "REVIEW_REQUIRED"
        )

        page_data["grid_refinement_reason"] = str(error)

        print("Grid alignment: REVIEW_REQUIRED")
        print("Reason:", error)

        return original_counts, 0, 0

    page_data["grid_refinement_status"] = "ALIGNED"

    page_data["grid_alignment_audit"] = (
        geometry["audit"]
    )

    print("\nGRID ALIGNMENT")

    for axis, audit in geometry["audit"].items():
        print(
            f"{axis}: "
            f"{audit['boundary_count']} boundaries, "
            f"max shift = {audit['maximum_shift']} px, "
            f"mean shift = {audit['mean_shift']} px"
        )

    lookup = {
        (
            cell["row_index"],
            cell["column_index"],
        ): cell
        for cell in page_data["cells"]
    }

    attempted = 0
    new_blank_pairs = 0
    new_blank_review_cells = 0
    visual_conflicts = 0

    for pair in pairs:
        # Do not modify accepted, masked,
        # already blank, or partial pairs.
        if pair["status"] != "REVIEW_REQUIRED":
            continue

        if pair.get("reason") != "VISIBLE_INK_PRESENT":
            continue

        row_index = pair["row_index"]

        points_cell = lookup.get((
            row_index,
            pair["points_column"],
        ))

        grade_cell = lookup.get((
            row_index,
            pair["grade_column"],
        ))

        if not points_cell or not grade_cell:
            continue

        if not (
            eligible_for_blank_check(points_cell)
            and eligible_for_blank_check(grade_cell)
        ):
            continue

        attempted += 1

        try:
            points_crop, points_bbox = aligned_crop(
                image,
                geometry,
                points_cell,
            )

            grade_crop, grade_bbox = aligned_crop(
                image,
                geometry,
                grade_cell,
            )

        except ValueError:
            continue

        points_visual = inspect_blank_pixels(
            points_crop
        )

        grade_visual = inspect_blank_pixels(
            grade_crop
        )

        pair["aligned_visual_evidence"] = {
            "points": points_visual,
            "grade": grade_visual,
            "points_bbox": points_bbox,
            "grade_bbox": grade_bbox,
        }

        if not (
            points_visual["visually_blank"]
            and grade_visual["visually_blank"]
        ):
            continue

        pair["previous_status"] = pair["status"]
        pair["previous_reason"] = pair["reason"]

        # Preserve disagreement with previous
        # OCR evidence for human review.
        if (
            has_ocr_evidence(points_cell)
            or has_ocr_evidence(grade_cell)
        ):
            pair["status"] = (
                "VISUAL_BLANK_OCR_CONFLICT"
            )

            pair["reason"] = (
                "ALIGNED_CROPS_BLANK_BUT_OCR_EVIDENCE_PRESENT"
            )

            visual_conflicts += 1
            continue

        pair["status"] = "BLANK_PAIR_CANDIDATE"

        pair["reason"] = (
            "ALIGNED_ORIGINAL_CROPS_NEAR_EMPTY"
        )

        new_blank_pairs += 1

        for cell in (points_cell, grade_cell):
            if (
                cell.get("ocr_status")
                == "OCR_REVIEW_REQUIRED"
            ):
                new_blank_review_cells += 1

    final_counts = Counter(
        pair["status"] for pair in pairs
    )

    page_data["pair_resolution_counts"] = dict(
        final_counts
    )

    page_data["geometry_refinement_summary"] = {
        "attempted_pairs": attempted,
        "new_blank_pairs": new_blank_pairs,
        "new_blank_review_cells": (
            new_blank_review_cells
        ),
        "visual_conflicts": visual_conflicts,
        "original_counts": dict(original_counts),
        "final_counts": dict(final_counts),
    }

    print("\nREFINEMENT RESULTS")
    print("Attempted pairs:", attempted)
    print("New blank candidates:", new_blank_pairs)
    print("Visual/OCR conflicts:", visual_conflicts)

    print(
        "Review cells associated with new blanks:",
        new_blank_review_cells,
    )

    print("\nFINAL SUBJECT PAIR STATUS")

    for status, count in final_counts.most_common():
        print(f"{status}: {count}")

    print("Total pairs:", len(pairs))

    return (
        final_counts,
        new_blank_pairs,
        new_blank_review_cells,
    )


def process_pdf(input_path):
    data = load_json(input_path)

    folder_name = input_path.parent.name

    pdf_path = find_source_pdf(
        data,
        folder_name,
    )

    dpi = int(data["dpi"])

    print("\n" + "=" * 60)
    print("PDF:", pdf_path.name)
    print("=" * 60)

    total_counts = Counter()

    total_new_blanks = 0
    total_new_blank_reviews = 0

    aligned_pages = 0
    alignment_review_pages = 0

    with pymupdf.open(pdf_path) as document:
        for page_data in data["pages"]:
            if (
                page_data.get("status")
                != "OCR_PROCESSED"
            ):
                continue

            page_number = page_data["page_number"]

            print("\nPage:", page_number)

            image = render_page(
                document[page_number - 1],
                dpi,
            )

            (
                counts,
                blanks,
                blank_reviews,
            ) = refine_page(
                page_data,
                image,
            )

            total_counts.update(counts)

            total_new_blanks += blanks
            total_new_blank_reviews += blank_reviews

            if (
                page_data["grid_refinement_status"]
                == "ALIGNED"
            ):
                aligned_pages += 1
            else:
                alignment_review_pages += 1

    data["source_resolved_sha256"] = file_hash(
        input_path
    )

    data["geometry_refinement_summary"] = {
        "aligned_pages": aligned_pages,
        "alignment_review_pages": (
            alignment_review_pages
        ),
        "new_blank_pairs": total_new_blanks,
        "new_blank_review_cells": (
            total_new_blank_reviews
        ),
        "final_pair_counts": dict(total_counts),
    }

    output_folder = OUTPUT_DIR / folder_name

    output_folder.mkdir(
        parents=True,
        exist_ok=True,
    )

    output_path = output_folder / input_path.name

    with output_path.open(
        "w",
        encoding="utf-8",
    ) as file:
        json.dump(
            data,
            file,
            indent=2,
            ensure_ascii=False,
        )

    print("\nSUMMARY")
    print("Aligned pages:", aligned_pages)

    print(
        "Alignment review pages:",
        alignment_review_pages,
    )

    print("New blank pairs:", total_new_blanks)

    print(
        "New blank review cells:",
        total_new_blank_reviews,
    )

    for status, count in total_counts.most_common():
        print(f"{status}: {count}")

    print("Saved:", output_path)


def main():
    parser = argparse.ArgumentParser(
        description="Geometry-aware blank refinement"
    )

    parser.add_argument(
        "--match",
        default="*",
    )

    parser.add_argument(
        "--page",
        type=int,
        default=None,
    )

    args = parser.parse_args()

    filename = (
        f"page_{args.page:03d}_ocr.json"
        if args.page is not None
        else "ocr_cells.json"
    )

    input_files = [
        path
        for path in INPUT_DIR.glob(f"*/{filename}")
        if fnmatch.fnmatch(
            path.parent.name.lower(),
            args.match.lower(),
        )
    ]

    if not input_files:
        print("No matching resolved OCR files found.")
        return

    for path in sorted(input_files):
        process_pdf(path)


if __name__ == "__main__":
    main()

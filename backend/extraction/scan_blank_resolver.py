
import argparse
import fnmatch
import hashlib
import json
from collections import Counter
from pathlib import Path

import fitz
import numpy as np


BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "data"

INPUT_DIR = DATA_DIR / "processed" / "scan_ocr_retried"

OUTPUT_DIR = DATA_DIR / "processed" / "scan_ocr_resolved"


MAX_INK_RATIO = 0.001
MAX_FAINT_RATIO = 0.04


def file_hash(path):
    sha = hashlib.sha256()

    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            sha.update(chunk)

    return sha.hexdigest()


def load_json(path):
    with path.open("r", encoding="utf-8") as file:
        return json.load(file)


def render_page(page, dpi):
    pixmap = page.get_pixmap(
        dpi=dpi,
        colorspace=fitz.csGRAY,
        alpha=False,
        annots=True,
    )

    return np.frombuffer(
        pixmap.samples,
        dtype=np.uint8,
    ).reshape(pixmap.height, pixmap.width)


def crop_original_cell(image, cell):
    bbox = cell.get("inner_bbox")

    if bbox is None or len(bbox) != 4:
        raise ValueError("Missing or invalid inner_bbox")

    x0, y0, x1, y1 = map(int, bbox)

    height, width = image.shape

    if not (
        0 <= x0 < x1 <= width
        and 0 <= y0 < y1 <= height
    ):
        raise ValueError("Cell coordinates outside the image")

    return image[y0:y1, x0:x1]


def inspect_blank_pixels(image):
    if image.size == 0:
        raise ValueError("Empty image crop")

    ink_ratio = float(np.mean(image < 200))
    faint_ratio = float(np.mean(image < 235))
    dark_ratio = float(np.mean(image < 150))

    visually_blank = (
        ink_ratio <= MAX_INK_RATIO
        and faint_ratio <= MAX_FAINT_RATIO
    )

    return {
        "visually_blank": bool(visually_blank),
        "ink_ratio": round(ink_ratio, 6),
        "faint_ratio": round(faint_ratio, 6),
        "dark_ratio": round(dark_ratio, 6),
    }


def contains_ocr_text(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "text" or key.endswith("_text"):
                if item is not None and str(item).strip():
                    return True

            if isinstance(item, (dict, list)):
                if contains_ocr_text(item):
                    return True

    elif isinstance(value, list):
        return any(
            contains_ocr_text(item)
            for item in value
        )

    return False


def has_ocr_evidence(cell):
    for key in (
        "value",
        "raw_text",
        "fallback_text",
        "primary_text",
    ):
        value = cell.get(key)

        if value is not None and str(value).strip():
            return True

    return contains_ocr_text(
        cell.get("retry_evidence", {})
    )


def eligible_for_blank_check(cell):
    status = cell.get("status")
    ocr_status = cell.get("ocr_status")

    if status == "MASKED":
        return False

    if (
        status == "BLANK_CANDIDATE"
        and ocr_status == "OCR_BLOCKED"
    ):
        return True

    if (
        status == "OCR_CANDIDATE"
        and cell.get("ocr_allowed") is True
        and ocr_status == "OCR_REVIEW_REQUIRED"
    ):
        return True

    return False


def resolve_subject_pair(image, points_cell, grade_cell):
    result = {
        "status": "REVIEW_REQUIRED",
        "points_visual": None,
        "grade_visual": None,
    }

    if not points_cell or not grade_cell:
        result["reason"] = "MISSING_CELL"
        return result

    # Masked cells must never be sent to OCR
    # or interpreted as missing electives.
    if (
        points_cell.get("status") == "MASKED"
        or grade_cell.get("status") == "MASKED"
    ):
        result["status"] = "MASKED_PAIR"
        result["reason"] = "MASKED_CELL_PRESENT"
        return result

    points_status = points_cell.get("ocr_status")
    grade_status = grade_cell.get("ocr_status")

    # Preserve existing OCR candidates.
    if (
        points_status == "OCR_READ_CANDIDATE"
        and grade_status == "OCR_READ_CANDIDATE"
    ):
        result["status"] = "OCR_PAIR_CANDIDATE"
        result["reason"] = "BOTH_CELLS_HAVE_CANDIDATES"
        return result

    # A known value in one cell prevents automatic
    # classification of the entire pair as blank.
    if (
        points_status == "OCR_READ_CANDIDATE"
        or grade_status == "OCR_READ_CANDIDATE"
    ):
        result["reason"] = "PARTIAL_OCR_PAIR"
        return result

    if not (
        eligible_for_blank_check(points_cell)
        and eligible_for_blank_check(grade_cell)
    ):
        result["reason"] = "PAIR_NOT_ELIGIBLE"
        return result

    points_crop = crop_original_cell(
        image, points_cell
    )

    grade_crop = crop_original_cell(
        image, grade_cell
    )

    points_visual = inspect_blank_pixels(points_crop)
    grade_visual = inspect_blank_pixels(grade_crop)

    result["points_visual"] = points_visual
    result["grade_visual"] = grade_visual

    if not (
        points_visual["visually_blank"]
        and grade_visual["visually_blank"]
    ):
        result["reason"] = "VISIBLE_INK_PRESENT"
        return result

    # Never discard previous OCR evidence silently.
    if (
        has_ocr_evidence(points_cell)
        or has_ocr_evidence(grade_cell)
    ):
        result["status"] = "VISUAL_BLANK_OCR_CONFLICT"
        result["reason"] = "PREVIOUS_OCR_EVIDENCE_PRESENT"
        return result

    result["status"] = "BLANK_PAIR_CANDIDATE"
    result["reason"] = "BOTH_ORIGINAL_CROPS_NEAR_EMPTY"

    return result


def find_source_pdf(data, folder_name):
    source_name = Path(
        data.get("source_pdf", folder_name + ".pdf")
    ).name

    matches = [
        path
        for path in DATA_DIR.rglob("*.pdf")
        if path.name.lower() == source_name.lower()
    ]

    if not matches:
        raise FileNotFoundError(
            f"Source PDF not found: {source_name}"
        )

    expected_hash = data.get("source_sha256")

    if not expected_hash:
        raise ValueError("Source PDF hash is missing")

    valid_matches = [
        path
        for path in matches
        if file_hash(path) == expected_hash
    ]

    if len(valid_matches) != 1:
        raise ValueError(
            "Expected exactly one PDF matching the source hash"
        )

    return valid_matches[0]


def process_page(page_data, image):
    cells = page_data.get("cells", [])

    lookup = {}

    for cell in cells:
        key = (
            cell["row_index"],
            cell["column_index"],
        )

        if key in lookup:
            raise ValueError("Duplicate cell coordinates")

        lookup[key] = cell

    rows = sorted({
        cell["row_index"]
        for cell in cells
    })

    subjects = page_data["column_mapping"]["subjects"]

    pair_results = []
    status_counts = Counter()
    reason_counts = Counter()

    new_blank_review_cells = 0

    for row in rows:
        for subject in subjects:
            points_column = subject["points_column"]
            grade_column = subject["grade_column"]

            points_cell = lookup.get(
                (row, points_column)
            )

            grade_cell = lookup.get(
                (row, grade_column)
            )

            result = resolve_subject_pair(
                image,
                points_cell,
                grade_cell,
            )

            result.update({
                "row_index": row,
                "course_code": subject["course_code"],
                "credits": subject["credits"],
                "points_column": points_column,
                "grade_column": grade_column,
            })

            pair_results.append(result)

            status_counts[result["status"]] += 1
            reason_counts[result["reason"]] += 1

            if result["status"] == "BLANK_PAIR_CANDIDATE":
                for cell in (points_cell, grade_cell):
                    if (
                        cell.get("ocr_status")
                        == "OCR_REVIEW_REQUIRED"
                    ):
                        new_blank_review_cells += 1

    page_data["subject_pair_resolution"] = pair_results

    page_data["pair_resolution_counts"] = dict(
        status_counts
    )

    page_data["blank_resolution_reason_counts"] = dict(
        reason_counts
    )

    page_data["review_cells_in_blank_candidate_pairs"] = (
        new_blank_review_cells
    )

    print("\nSUBJECT PAIR RESOLUTION")

    for status, count in status_counts.most_common():
        print(f"{status}: {count}")

    print("\nRESOLUTION REASONS")

    for reason, count in reason_counts.most_common():
        print(f"{reason}: {count}")

    print(
        "\nReview cells now associated with blank candidates:",
        new_blank_review_cells,
    )

    print("Total subject pairs:", len(pair_results))

    return status_counts, new_blank_review_cells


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
    total_blank_reviews = 0
    processed_pages = 0
    skipped_pages = 0

    with fitz.open(pdf_path) as document:
        for page_data in data["pages"]:
            page_number = page_data["page_number"]

            if page_data.get("status") != "OCR_PROCESSED":
                skipped_pages += 1
                print(f"\nPage {page_number}: SKIPPED")
                continue

            print("\nPage:", page_number)

            image = render_page(
                document[page_number - 1],
                dpi,
            )

            counts, blank_reviews = process_page(
                page_data,
                image,
            )

            total_counts.update(counts)
            total_blank_reviews += blank_reviews
            processed_pages += 1

    data["source_retry_sha256"] = file_hash(input_path)

    data["blank_resolution_summary"] = {
        "processed_pages": processed_pages,
        "skipped_pages": skipped_pages,
        "pair_counts": dict(total_counts),
        "review_cells_in_blank_candidate_pairs": (
            total_blank_reviews
        ),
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
    print("Processed pages:", processed_pages)
    print("Skipped pages:", skipped_pages)

    for status, count in total_counts.most_common():
        print(f"{status}: {count}")

    print(
        "Review cells associated with blank candidates:",
        total_blank_reviews,
    )

    print("Saved:", output_path)


def main():
    parser = argparse.ArgumentParser(
        description="Resolve visually blank subject pairs"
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
        print("No matching OCR files found.")
        return

    for input_path in sorted(input_files):
        process_pdf(input_path)


if __name__ == "__main__":
    main()

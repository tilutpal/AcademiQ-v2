import pymupdf
from pathlib import Path
from collections import Counter


BASE_DIR = Path(__file__).resolve().parents[2]
RAW_DIR = BASE_DIR / "data" / "raw"

MIN_WORDS = 15
MIN_IMAGE_COVERAGE = 0.5


def calculate_union_area(rectangles):

    if not rectangles:
        return 0

    # Collect all horizontal boundaries
    x_coordinates = sorted({
        x
        for rect in rectangles
        for x in (rect.x0, rect.x1)
    })

    total_area = 0

    for left, right in zip(
        x_coordinates,
        x_coordinates[1:]
    ):

        width = right - left

        # Find images intersecting this vertical strip
        intervals = []

        for rect in rectangles:

            if rect.x0 < right and rect.x1 > left:
                intervals.append((rect.y0, rect.y1))

        if not intervals:
            continue

        intervals.sort()

        # Merge overlapping vertical intervals
        start, end = intervals[0]

        covered_height = 0

        for current_start, current_end in intervals[1:]:

            if current_start <= end:

                end = max(end, current_end)

            else:

                covered_height += end - start

                start = current_start
                end = current_end

        covered_height += end - start

        total_area += width * covered_height

    return total_area


def classify_page(page):

    words = page.get_text("words")
    word_count = len(words)

    images = page.get_image_info()

    # Use unrotated page coordinates
    page_rect = page.rect * page.derotation_matrix

    page_area = page_rect.get_area()

    if page_area <= 0:
        return "UNKNOWN"

    image_rectangles = []

    for image in images:

        image_rect = pymupdf.Rect(image["bbox"])

        visible_rect = image_rect & page_rect

        if not visible_rect.is_empty:
            image_rectangles.append(visible_rect)

    # Combined image coverage
    covered_area = calculate_union_area(
        image_rectangles
    )

    image_coverage = covered_area / page_area

    # Classification
    if word_count >= MIN_WORDS:

        if image_coverage >= MIN_IMAGE_COVERAGE:
            page_type = "MIXED"

        else:
            page_type = "DIGITAL"

    elif image_coverage >= MIN_IMAGE_COVERAGE:

        page_type = "SCANNED"

    else:

        page_type = "UNKNOWN"

    # Diagnostic information
    if page_type != "DIGITAL":

        print(
            f"Page: {page.number + 1} | "
            f"Words: {word_count} | "
            f"Images: {len(images)} | "
            f"Coverage: {image_coverage:.2%} | "
            f"Type: {page_type}"
        )

    return page_type


def classify_pdf(pdf_path):

    page_types = []

    with pymupdf.open(pdf_path) as document:

        for page in document:

            page_type = classify_page(page)

            page_types.append(page_type)

    return Counter(page_types)


if __name__ == "__main__":

    for pdf_path in sorted(RAW_DIR.glob("*.pdf")):

        print(f"\nPDF: {pdf_path.name}")

        result = classify_pdf(pdf_path)

        print(f"Total pages: {sum(result.values())}")

        for page_type, count in result.items():

            print(f"{page_type}: {count}")
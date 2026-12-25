import argparse
import re
import pymupdf

from pathlib import Path
from collections import Counter

from backend.extraction.pdf_classifier import classify_page


BASE_DIR = Path(__file__).resolve().parents[2]
RAW_DIR = BASE_DIR / "data" / "raw"


def normalize_header(value):

    if value is None:
        return ""

    return " ".join(
        str(value).split()
    ).upper()


def compact_header(value):

    return re.sub(
        r"[^A-Z]",
        "",
        normalize_header(value)
    )


def find_result_header(table):

    rows = table.extract()

    registration_headers = {
        "REGN",
        "REGNNO",
        "REGISTRATIONNO",
        "REGISTRATIONNUMBER",
        "ROLLNO",
        "ROLLNUMBER"
    }

    # Search the first six rows for a result header
    for row_index, row in enumerate(rows[:6]):

        labels = [
            compact_header(cell)
            for cell in row
        ]

        has_registration = any(
            label in registration_headers
            for label in labels
        )

        has_sgpa = "SGPA" in labels

        if has_registration and has_sgpa:

            return row_index, row

    return None, None


def inspect_table(table):

    header_index, header = find_result_header(table)

    if header is None:
        return None

    header_cells = []

    physical_cells = table.rows[header_index].cells

    for column_index, (label, coordinates) in enumerate(
        zip(header, physical_cells)
    ):

        label = normalize_header(label)

        if not label or coordinates is None:
            continue

        rect = pymupdf.Rect(coordinates)

        header_cells.append({
            "column_index": column_index,
            "label": label,
            "x0": round(rect.x0, 2),
            "x1": round(rect.x1, 2),
            "y0": round(rect.y0, 2),
            "y1": round(rect.y1, 2)
        })

    return {
        "total_rows": table.row_count,
        "physical_columns": table.col_count,
        "logical_headers": len(header_cells),
        "header_row": header_index,
        "headers": header_cells,
        "bbox": table.bbox
    }


def inspect_pdf(pdf_path):

    statistics = Counter()

    with pymupdf.open(pdf_path) as document:

        for page in document:

            page_type = classify_page(page)

            statistics[page_type] += 1

            # Only process digital pages for now
            if page_type != "DIGITAL":
                continue

            tables = page.find_tables().tables

            print(f"\nPage {page.number + 1}")
            print(f"Tables detected: {len(tables)}")

            recognized = 0

            for table_number, table in enumerate(
                tables, start=1
            ):

                information = inspect_table(table)

                if information is None:

                    print(
                        f"Table {table_number}: "
                        "Unrecognized structure"
                    )

                    continue

                recognized += 1
                statistics["RESULT_TABLES"] += 1

                print(f"\nResult table {table_number}")

                print(
                    "Physical columns:",
                    information["physical_columns"]
                )

                print(
                    "Logical headers:",
                    information["logical_headers"]
                )

                print(
                    "Total rows:",
                    information["total_rows"]
                )

                print("\nHeaders:")

                for header in information["headers"]:

                    print(
                        f"{header['column_index']:2} | "
                        f"{header['label']:15} | "
                        f"X: {header['x0']} "
                        f"to {header['x1']}"
                    )

            if recognized == 0:

                statistics["REVIEW_REQUIRED"] += 1

    return statistics


if __name__ == "__main__":

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--match",
        default="*.pdf"
    )

    args = parser.parse_args()

    pdf_files = sorted(
        RAW_DIR.glob(args.match)
    )

    if not pdf_files:

        print("No matching PDF files found.")

    for pdf_path in pdf_files:

        print("\n" + "=" * 60)
        print(f"PDF: {pdf_path.name}")
        print("=" * 60)

        result = inspect_pdf(pdf_path)

        print("\nSUMMARY")

        for key, value in result.items():

            print(f"{key}: {value}")
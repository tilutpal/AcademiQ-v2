import pymupdf
import pytest

from backend.extraction.pdf_classifier import (
    classify_page,
    classify_pdf,
    calculate_union_area
)


# Helper function to generate selectable text
def add_text(page):

    for i in range(4):

        page.insert_text(
            (15, 25 + i * 15),
            "This is a digital result document",
            fontsize=8
        )


# Generate a synthetic scanned image
@pytest.fixture
def scan_image():

    with pymupdf.open() as document:

        page = document.new_page(
            width=200,
            height=200
        )

        add_text(page)

        return page.get_pixmap()


# Test 1: Digital page
def test_digital_page():

    with pymupdf.open() as document:

        page = document.new_page(
            width=200,
            height=200
        )

        add_text(page)

        assert classify_page(page) == "DIGITAL"


# Test 2: Single scanned image
def test_scanned_page(scan_image):

    with pymupdf.open() as document:

        page = document.new_page(
            width=200,
            height=200
        )

        page.insert_image(
            page.rect,
            pixmap=scan_image
        )

        assert classify_page(page) == "SCANNED"


# Test 3: Fragmented scanned page
def test_fragmented_scan(scan_image):

    with pymupdf.open() as document:

        page = document.new_page(
            width=200,
            height=200
        )

        rectangles = [
            pymupdf.Rect(0, 0, 100, 100),
            pymupdf.Rect(100, 0, 200, 100),
            pymupdf.Rect(0, 100, 100, 200),
            pymupdf.Rect(100, 100, 200, 200)
        ]

        for rect in rectangles:

            page.insert_image(
                rect,
                pixmap=scan_image
            )

        assert classify_page(page) == "SCANNED"


# Test 4: Mixed page
def test_mixed_page(scan_image):

    with pymupdf.open() as document:

        page = document.new_page(
            width=200,
            height=200
        )

        page.insert_image(
            page.rect,
            pixmap=scan_image
        )

        add_text(page)

        assert classify_page(page) == "MIXED"


# Test 5: Blank page
def test_blank_page():

    with pymupdf.open() as document:

        page = document.new_page()

        assert classify_page(page) == "UNKNOWN"


# Test 6: Overlapping image areas
def test_overlapping_rectangles():

    rectangles = [
        pymupdf.Rect(0, 0, 100, 100),
        pymupdf.Rect(50, 0, 150, 100)
    ]

    assert calculate_union_area(rectangles) == 15000


# Test 7: Non-overlapping image areas
def test_non_overlapping_rectangles():

    rectangles = [
        pymupdf.Rect(0, 0, 100, 100),
        pymupdf.Rect(100, 0, 200, 100)
    ]

    assert calculate_union_area(rectangles) == 20000


# Test 8: Multi-page PDF
def test_multiple_pages(tmp_path, scan_image):

    pdf_path = tmp_path / "sample.pdf"

    with pymupdf.open() as document:

        digital_page = document.new_page(
            width=200,
            height=200
        )

        add_text(digital_page)

        scanned_page = document.new_page(
            width=200,
            height=200
        )

        scanned_page.insert_image(
            scanned_page.rect,
            pixmap=scan_image
        )

        document.save(pdf_path)

    result = classify_pdf(pdf_path)

    assert result["DIGITAL"] == 1
    assert result["SCANNED"] == 1
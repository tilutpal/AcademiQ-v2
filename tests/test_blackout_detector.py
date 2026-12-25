import pymupdf

from backend.extraction.blackout_detector import (
    BlackoutDetector
)


def test_clear_cell():

    with pymupdf.open() as doc:

        page = doc.new_page()

        cell = pymupdf.Rect(20, 20, 100, 50)

        page.insert_text(
            (40, 39),
            "AA",
            fontsize=11
        )

        detector = BlackoutDetector(page)

        assert detector.inspect_cell(cell) == "CLEAR"


def test_empty_cell():

    with pymupdf.open() as doc:

        page = doc.new_page()

        cell = pymupdf.Rect(20, 20, 100, 50)

        detector = BlackoutDetector(page)

        assert detector.inspect_cell(cell) == "CLEAR"


def test_complete_blackout():

    with pymupdf.open() as doc:

        page = doc.new_page()

        cell = pymupdf.Rect(20, 20, 100, 50)

        page.draw_rect(
            cell,
            color=None,
            fill=(0, 0, 0)
        )

        detector = BlackoutDetector(page)

        assert detector.inspect_cell(cell) == "MASKED"


def test_partial_blackout():

    with pymupdf.open() as doc:

        page = doc.new_page()

        cell = pymupdf.Rect(20, 20, 100, 50)

        black_rect = pymupdf.Rect(
            35, 28, 85, 40
        )

        page.draw_rect(
            black_rect,
            color=None,
            fill=(0, 0, 0)
        )

        detector = BlackoutDetector(page)

        assert detector.inspect_cell(cell) == "MASKED"


def test_hidden_grade():

    with pymupdf.open() as doc:

        page = doc.new_page()

        cell = pymupdf.Rect(20, 20, 100, 50)

        # Synthetic grade drawn first
        page.insert_text(
            (40, 39),
            "AA",
            fontsize=11
        )

        # Black rectangle drawn over it
        page.draw_rect(
            cell,
            color=None,
            fill=(0, 0, 0),
            overlay=True
        )

        detector = BlackoutDetector(page)

        assert detector.inspect_cell(cell) == "MASKED"


def test_adjacent_cell():

    with pymupdf.open() as doc:

        page = doc.new_page()

        first_cell = pymupdf.Rect(
            20, 20, 100, 50
        )

        second_cell = pymupdf.Rect(
            100, 20, 180, 50
        )

        page.draw_rect(
            first_cell,
            color=None,
            fill=(0, 0, 0)
        )

        page.insert_text(
            (130, 39),
            "BB",
            fontsize=11
        )

        detector = BlackoutDetector(page)

        assert detector.inspect_cell(first_cell) == "MASKED"

        assert detector.inspect_cell(second_cell) == "CLEAR"


def test_redaction_annotation():

    with pymupdf.open() as doc:

        page = doc.new_page()

        cell = pymupdf.Rect(20, 20, 100, 50)

        page.add_redact_annot(cell)

        detector = BlackoutDetector(page)

        assert detector.inspect_cell(cell) == "MASKED"
        

import numpy as np
import cv2

from backend.extraction.scan_cell_classifier import (
    classify_cell,
    apply_row_mask_guard
)


def test_blackout():

    image = np.zeros(
        (50, 100),
        dtype=np.uint8
    )

    result = classify_cell(image)

    assert result["status"] == "MASKED"

    assert result["ocr_allowed"] is False


def test_empty_cell():

    image = np.full(
        (50, 100),
        255,
        dtype=np.uint8
    )

    result = classify_cell(image)

    assert result["status"] == "BLANK_CANDIDATE"

    assert result["ocr_allowed"] is False


def test_visible_grade():

    image = np.full(
        (90, 150),
        255,
        dtype=np.uint8
    )

    cv2.putText(
        image,
        "AB",
        (20, 50),
        cv2.FONT_HERSHEY_SIMPLEX,
        1,
        0,
        2
    )

    result = classify_cell(image)

    assert result["status"] == "OCR_CANDIDATE"

    assert result["ocr_allowed"] is True


def test_partial_blackout():

    image = np.full(
        (50, 100),
        255,
        dtype=np.uint8
    )

    image[10:30, 20:50] = 0

    result = classify_cell(image)

    assert result["status"] == "REVIEW_REQUIRED"

    assert result["ocr_allowed"] is False


def test_low_contrast():

    image = np.full(
        (50, 100),
        255,
        dtype=np.uint8
    )

    image[10:30, 20:50] = 220

    result = classify_cell(image)

    assert result["status"] == "REVIEW_REQUIRED"

    assert result["ocr_allowed"] is False


def test_invalid_image():

    image = np.empty(
        (0, 0),
        dtype=np.uint8
    )

    result = classify_cell(image)

    assert result["status"] == "REVIEW_REQUIRED"

    assert result["ocr_allowed"] is False


def test_row_mask_guard():

    statuses = [
        "OCR_CANDIDATE",
        "OCR_CANDIDATE",
        "MASKED",
        "MASKED",
        "MASKED",
        "OCR_CANDIDATE"
    ]

    cells = [
        {
            "column_index": index,
            "status": status,
            "ocr_allowed": status == "OCR_CANDIDATE"
        }
        for index, status in enumerate(statuses)
    ]

    assert apply_row_mask_guard(cells) is True

    # Serial and registration number stay available.
    assert cells[0]["ocr_allowed"] is True
    assert cells[1]["ocr_allowed"] is True

    # All result cells in the masked row are blocked.
    assert all(
        not cell["ocr_allowed"]
        for cell in cells[2:]
    )

    assert cells[5]["status"] == "REVIEW_REQUIRED"

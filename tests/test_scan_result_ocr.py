from backend.extraction.scan_result_ocr import (
    validate_ocr_value,
    assess_reading
)


def test_valid_grade():

    assert validate_ocr_value(
        "AB", "grade"
    ) == "AB"


def test_invalid_grade():

    assert validate_ocr_value(
        "A8", "grade"
    ) is None


def test_valid_registration():

    assert validate_ocr_value(
        "12345678", "registration"
    ) == "12345678"


def test_invalid_registration():

    assert validate_ocr_value(
        "12345O78", "registration"
    ) is None


def test_invalid_grade_points():

    assert validate_ocr_value(
        "15", "points"
    ) is None


def test_valid_sgpa():

    assert validate_ocr_value(
        "9.42", "sgpa"
    ) == "9.42"


def test_invalid_sgpa():

    assert validate_ocr_value(
        "12.50", "sgpa"
    ) is None


def test_low_confidence():

    result = assess_reading(
        {
            "text": "AB",
            "confidence": 35.0,
            "ambiguous": False
        },
        "grade"
    )

    assert result["value"] is None

    assert (
        result["ocr_status"]
        == "OCR_REVIEW_REQUIRED"
    )


def test_ambiguous_ocr():

    result = assess_reading(
        {
            "text": "AB",
            "confidence": 99.0,
            "ambiguous": True
        },
        "grade"
    )

    assert result["value"] is None
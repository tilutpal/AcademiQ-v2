from backend.extraction.scan_header_ocr import (
    normalize_header
)


def test_serial_header():

    assert normalize_header(
        "SLNO", 0, 23
    ) == "SLNO"


def test_registration_header():

    assert normalize_header(
        "Regn. No.", 1, 23
    ) == "REGN_NO"


def test_course_code():

    assert normalize_header(
        "CE 206", 2, 23
    ) == "CE 206"


def test_credit_header():

    assert normalize_header(
        "(4)", 3, 23
    ) == "4"


def test_invalid_course_code():

    assert normalize_header(
        "CE 2O6", 2, 23
    ) is None


def test_summary_header():

    assert normalize_header(
        "SGPA", 21, 23
    ) == "SGPA"


def test_invalid_credit():

    assert normalize_header(
        "(99)", 3, 23
    ) is None
    
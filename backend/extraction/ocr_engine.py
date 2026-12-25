
from pathlib import Path
import os
import shutil

import cv2
import numpy as np
import pytesseract


def configure_tesseract() -> str:

    configured_path = os.getenv("TESSERACT_CMD")

    if configured_path:

        executable = configured_path

    else:

        executable = shutil.which("tesseract")

        if executable is None:

            possible_paths = [
                Path(
                    r"C:\Program Files\Tesseract-OCR\tesseract.exe"
                ),
                Path(
                    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"
                )
            ]

            executable = next(
                (
                    str(path)
                    for path in possible_paths
                    if path.is_file()
                ),
                None
            )

    if executable is None:

        raise RuntimeError(
            "Tesseract OCR executable not found. "
            "Install Tesseract or configure TESSERACT_CMD."
        )

    pytesseract.pytesseract.tesseract_cmd = executable

    return executable


def create_test_image(
    text: str
) -> np.ndarray:

    image = np.full(
        (100, 400),
        255,
        dtype=np.uint8
    )

    cv2.putText(
        image,
        text,
        (20, 65),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.5,
        0,
        2,
        cv2.LINE_AA
    )

    return image


def test_ocr_engine():

    executable = configure_tesseract()

    print("=" * 60)
    print("ACADEMIQ OCR ENGINE CHECK")
    print("=" * 60)

    version = pytesseract.get_tesseract_version()

    languages = pytesseract.get_languages()

    print("Executable:", executable)
    print("Tesseract version:", version)
    print("Available languages:", languages)

    if "eng" not in languages:

        raise RuntimeError(
            "English language data is missing."
        )

    test_values = [
        "AA",
        "AB",
        "BC",
        "8.75",
        "9.42",
        "12345678",
        "CS 306"
    ]

    passed = 0

    print("\nOCR TESTS")

    for expected in test_values:

        image = create_test_image(expected)

        extracted = pytesseract.image_to_string(
            image,
            lang="eng",
            config="--oem 3 --psm 7",
            timeout=10
        ).strip()

        if extracted == expected:

            status = "PASS"
            passed += 1

        else:

            status = "FAIL"

        print(
            f"Expected: {expected:10} | "
            f"Extracted: {extracted:10} | "
            f"Status: {status}"
        )

    print("\nSUMMARY")
    print("Total tests:", len(test_values))
    print("Passed:", passed)
    print("Failed:", len(test_values) - passed)

    if passed == len(test_values):

        print("\nOCR ENGINE READY")

    else:

        print("\nOCR ENGINE NEEDS REVIEW")


if __name__ == "__main__":

    test_ocr_engine()

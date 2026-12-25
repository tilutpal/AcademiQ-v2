import json

from pathlib import Path


BASE_DIR = Path(__file__).resolve().parents[2]

PROCESSED_DIR = BASE_DIR / "data" / "processed"


for path in sorted(
    PROCESSED_DIR.glob("*_validated.json")
):

    with path.open("r", encoding="utf-8") as file:

        data = json.load(file)

    for student in data["students"]:

        validation = student.get("validation", {})

        if validation.get("sgpa_check") != "MISMATCH":

            continue

        published = student["summary"]["sgpa"]["value"]

        calculated = validation["calculated_sgpa"]

        source = student["source"]

        print("\n" + "=" * 50)

        print("Semester:", student["semester"])

        print("Source page:", source["page"])

        print("Table row:", source["row"])

        print("Observed credits:",
              validation["observed_credits"])

        print("Published SGPA:", published)

        print("Calculated SGPA:", calculated)

        print(
            "Difference:",
            round(abs(published - calculated), 4)
        )
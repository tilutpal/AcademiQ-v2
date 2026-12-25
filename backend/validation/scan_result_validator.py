import argparse
import fnmatch
import json
from pathlib import Path
from uuid import uuid4

from backend.validation.result_validator import (
    validate_files,
)


BASE_DIR = Path(__file__).resolve().parents[2]

PROCESSED_DIR = BASE_DIR / "data" / "processed"

INPUT_DIR = PROCESSED_DIR / "scan_staged"

OUTPUT_DIR = PROCESSED_DIR / "scan_validation"


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def record_key(record):
    source = record["source"]

    return (
        source["sha256"],
        source["page"],
        source["row"],
        record["registration_no"],
        record["semester"],
    )


def indexed_records(records):
    result = {}

    for record in records:

        key = record_key(record)

        if key in result:
            raise ValueError(
                "Duplicate record provenance"
            )

        result[key] = record

    return result


def check_subset(staged, ready):
    # Ensure that both staging files belong
    # to the same extraction run.

    for key in (
        "semester",
        "source_manifest_sha256",
    ):
        if (
            key not in staged
            or staged[key] != ready.get(key)
        ):
            raise ValueError(
                "Staging metadata mismatch"
            )

    full = indexed_records(
        staged["students"]
    )

    selected = indexed_records(
        ready["students"]
    )

    expected = {
        key
        for key, record in full.items()
        if (
            record.get("prevalidation_status")
            == "READY_FOR_VALIDATION"
        )
    }

    # If an included page was not processed,
    # the upload must remain on hold.

    if any(
        issue.get("reason") == "PAGE_NOT_PROCESSED"
        for issue in staged.get("review_issues", [])
    ):
        expected = set()

    if set(selected) != expected:
        raise ValueError(
            "Validation-ready subset does not match staging"
        )

    # Prevent held or modified records from
    # entering the mathematical validator.

    for key, record in selected.items():

        if (
            record != full[key]
            or record.get("prevalidation_status")
            != "READY_FOR_VALIDATION"
            or record.get("review_reasons")
            or not record.get("registration_no")
        ):
            raise ValueError(
                "Ineligible record in validation subset"
            )

    return selected


def process_file(ready_path):
    staged_path = ready_path.with_name(
        ready_path.name.replace(
            "_validation_ready.json",
            "_staged.json",
        )
    )

    staged = read_json(staged_path)

    ready = read_json(ready_path)

    selected = check_subset(
        staged,
        ready,
    )

    total = len(staged["students"])

    print("\n" + "=" * 60)
    print("PDF:", ready_path.parent.name)
    print("=" * 60)

    print(
        "Total assembled rows:",
        total,
    )

    print(
        "Sent to result validator:",
        len(selected),
    )

    print(
        "Held rows excluded:",
        total - len(selected),
    )

    if not selected:
        print(
            "No records eligible for validation."
        )
        return

    # Give each validation run an independent
    # directory and unique filename.

    run_id = uuid4().hex[:12]

    run_dir = (
        OUTPUT_DIR
        / ready_path.parent.name
        / run_id
    )

    run_dir.mkdir(
        parents=True,
        exist_ok=False,
    )

    prefix = ready_path.stem.removesuffix(
        "_validation_ready"
    )

    filename = (
        f"scan_{prefix}_{run_id}_staged.json"
    )

    isolated_input = run_dir / filename

    isolated_input.write_text(
        json.dumps(
            ready,
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    print("\nRUNNING EXISTING RESULT VALIDATOR")

    # Reuse the digital result validator
    # without changing its existing code.

    validate_files([isolated_input])

    validated_name = filename.replace(
        "_staged.json",
        "_validated.json",
    )

    # Locate the output whether the existing
    # validator saves beside the input or in
    # the normal processed directory.

    candidates = [
        path
        for path in (
            run_dir / validated_name,
            PROCESSED_DIR / validated_name,
        )
        if path.is_file()
    ]

    if len(candidates) != 1:
        raise RuntimeError(
            "Cannot identify the isolated validator output. "
            "Inspect the validator's saved-file message."
        )

    validated_path = candidates[0]

    validated = read_json(validated_path)

    output_records = indexed_records(
        validated["students"]
    )

    # Verify that no student was added,
    # removed, or assigned a changed identity.

    if set(output_records) != set(selected):
        raise ValueError(
            "Validator output changed the record identities"
        )

    # Keep scanned validation outputs separate
    # from the existing digital datasets.

    if validated_path.parent != run_dir:

        destination = (
            run_dir / validated_name
        )

        validated_path.replace(destination)

        validated_path = destination

    print("\nPILOT VALIDATION AUDIT")

    print(
        "Input rows:",
        len(selected),
    )

    print(
        "Output rows:",
        len(output_records),
    )

    print(
        "Record identities preserved:",
        "YES",
    )

    print(
        "Held rows supplied to validator:",
        0,
    )

    print(
        "Result:",
        validated_path,
    )


def main():
    parser = argparse.ArgumentParser(
        description="Validate assembled scanned results"
    )

    parser.add_argument(
        "--match",
        required=True,
    )

    parser.add_argument(
        "--page",
        type=int,
    )

    args = parser.parse_args()

    if (
        args.page is not None
        and args.page < 1
    ):
        parser.error(
            "Page number must be positive"
        )

    filename = (
        f"page_{args.page:03d}_validation_ready.json"
        if args.page is not None
        else "ocr_cells_validation_ready.json"
    )

    files = [
        path
        for path in INPUT_DIR.glob(f"*/{filename}")
        if fnmatch.fnmatch(
            path.parent.name.lower(),
            args.match.lower(),
        )
    ]

    if len(files) != 1:
        parser.error(
            "Choose exactly one matching "
            "scanned dataset with --match"
        )

    process_file(files[0])


if __name__ == "__main__":
    main()
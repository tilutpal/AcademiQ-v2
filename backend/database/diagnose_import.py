"""Read-only investigation of evidence round-tripping through MySQL JSON.
Run from AcademiQ-v2 with python -m backend.database.diagnose_import --run-id ...
No student values or credentials are printed. No database writes.
"""
from __future__ import annotations

import argparse
from collections import Counter
import math
import sys

from backend.database import initial_import as imp
from backend.database.connection import load_config, connect

# Only publicly known schema field names are printed. Other keys are grouped.
SAFE_KEYS = {
    "record", "source", "file", "sha256", "page", "row", "bbox",
    "registration_no", "semester", "serial_no", "subjects", "subject_code",
    "credits", "grade", "grade_point", "status", "summary", "gp", "sgpa",
    "cgpa", "value", "validation", "calculated_gp", "calculated_sgpa",
    "gp_check", "sgpa_check", "issues", "observed_credits",
    "unknown_enrollments", "review_reasons", "prevalidation_status",
    "integration_review_reasons", "confidence", "grade_bbox", "points_bbox",
}


def differences(expected, actual, path, counts):
    if isinstance(expected, dict) and isinstance(actual, dict):
        if expected.keys() != actual.keys():
            counts[(path, "OBJECT_KEYS_DIFFER")] += 1
        for key in expected.keys() & actual.keys():
            label = key if key in SAFE_KEYS else "(other_field)"
            differences(expected[key], actual[key], f"{path}.{label}", counts)
        return

    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            counts[(path, "ARRAY_LENGTH_DIFFERS")] += 1
        for left, right in zip(expected, actual):
            differences(left, right, path + "[]", counts)
        return

    if expected == actual:
        return

    if type(expected) in (int, float) and type(actual) in (int, float):
        if type(expected) is float and type(actual) is float and (
            math.isfinite(expected) and math.isfinite(actual)
        ):
            distance = abs(expected - actual)
            unit = max(math.ulp(expected), math.ulp(actual))
            category = ("FLOAT_DIFFERENCE_WITHIN_1_ULP" if distance <= unit
                        else "FLOAT_DIFFERENCE_WITHIN_4_ULP" if distance <= 4 * unit
                        else "FLOAT_DIFFERENCE_LARGER")
        else:
            category = "NUMBER_DIFFERS"
    elif type(expected) is not type(actual):
        category = "TYPE_DIFFERS"
    elif isinstance(expected, str):
        category = "STRING_DIFFERS"
    else:
        category = "VALUE_DIFFERS"
    counts[(path, category)] += 1


def investigate(cur, rows):
    counts = Counter()
    kinds = Counter()
    affected = 0
    for index, p in enumerate(rows, 1):
        # CAST uses the server's actual JSON parser and serializer,
        # without requiring any INSERT or CREATE permission.
        values = imp.query(cur, """SELECT CAST(%s AS JSON), CAST(%s AS JSON),
             CAST(%s AS CHAR CHARACTER SET utf8mb4), CAST(%s AS SIGNED),
             CAST(%s AS CHAR CHARACTER SET utf8mb4)""",
            (imp.canonical(p.record), imp.canonical(p.reasons),
             p.registration, p.semester, p.validation))
        imp.need(len(values) == 1, "Unexpected diagnostic query response.")
        record, reasons, reg, semester, status = values[0]
        record = imp.sql_json(record)
        reasons = imp.sql_json(reasons)
        item_counts = Counter()
        differences(p.record, record, "record", item_counts)
        differences(p.reasons, reasons, "integration_review_reasons", item_counts)
        for label, expected, actual in (
            ("registration_candidate", p.registration, reg),
            ("semester_candidate", p.semester, semester),
            ("validation_status", p.validation, status),
        ):
            differences(expected, actual, label, item_counts)
        if item_counts:
            affected += 1
            kinds[p.kind] += 1
            counts.update(item_counts)
        if index % 1000 == 0 or index == len(rows):
            print(f"Checked {index}/{len(rows)}; affected records: {affected}", flush=True)
    print("\nROUND-TRIP DIAGNOSTIC")
    print("Records checked:", len(rows))
    print("Records with differences:", affected)
    print("Records without differences:", len(rows) - affected)
    print("Affected source kinds:", dict(kinds))
    for (path, category), n in sorted(counts.items()):
        print(f"{path} | {category}: {n}")
    if not counts:
        print("CAST comparison passed. Actual column audit needs more detailed diagnostics.")
    else:
        print("Differences detected; no audit checks have been relaxed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    connection = None
    try:
        _, _, rows = imp.load_plan(args.run_id)
        config = load_config(prompt=True)
        imp.need(config.user == "academiq_ingest", "Use the restricted ingestion account.")
        connection = connect(config)
        connection.start_transaction(isolation_level="REPEATABLE READ", readonly=True)
        cur = connection.cursor()
        try:
            imp.audit_schema(cur)
            print("\nDATABASE ROLLBACK CHECK")
            counts = imp.initial_counts(cur)
            for name, value in counts.items():
                print(f"{name}: {value}")
            imp.need(not any(counts.values()), "Target is not empty. Do not retry import.")
            print("Empty-target check: PASSED")
            investigate(cur, rows)
        finally:
            cur.close()
        connection.rollback()
        print("\nREAD-ONLY DIAGNOSTIC COMPLETE. No changes made.")
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        msg = str(exc) if isinstance(exc, imp.ImportStopped) else type(exc).__name__
        errno = getattr(exc, "errno", None)
        if type(errno) is int:
            msg += f" (MySQL error {errno})"
        print("DIAGNOSTIC STOPPED:", msg, file=sys.stderr)
        return 1
    finally:
        if connection is not None:
            try:
                connection.rollback()
            finally:
                connection.close()


if __name__ == "__main__":
    raise SystemExit(main())

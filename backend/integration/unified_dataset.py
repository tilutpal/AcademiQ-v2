"""Consolidate validation results without releasing uncertain student records."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

PROCESSED = Path(__file__).resolve().parents[2] / "data" / "processed"
POLICY_VERSION = "unified-v1"
CORE_FIELDS = ("registration_no", "semester", "source", "subjects", "summary")
BUCKET_CANDIDATE = "FULLY_CONSISTENT_CANDIDATE"
BUCKET_VISIBLE = "VISIBLE_GRADES_ONLY_REVIEW"
BUCKET_REVIEW = "REVIEW_REQUIRED"
BUCKET_HELD = "HELD_BEFORE_VALIDATION"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def stable_json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def read_input(path, inputs):
    raw = path.read_bytes()
    document = json.loads(raw.decode("utf-8-sig"))
    records = document.get("students")
    require(isinstance(records, list), f"{path.name}: missing students list")
    require(all(isinstance(r, dict) for r in records),
            f"{path.name}: invalid student record")
    inputs[str(path.relative_to(PROCESSED)).replace("\\", "/")] = digest(raw)
    return records


def identity(record):
    reg = record.get("registration_no")
    sem = record.get("semester")
    if not isinstance(reg, str) or not reg.strip():
        return None
    if not isinstance(sem, int) or isinstance(sem, bool) or sem <= 0:
        return None
    return (sem, reg.strip())


def physical_identity(record):
    source = record.get("source")
    require(isinstance(source, dict), "Missing source provenance")
    sha = source.get("sha256")
    page, row = source.get("page"), source.get("row")
    require(isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{64}", sha),
            "Invalid source PDF SHA-256")
    require(type(page) is int and page >= 1 and type(row) is int and row >= 0,
            "Invalid source PDF page or row")
    return (sha.lower(), page, row)


def indexed(records, label):
    result = {}
    for record in records:
        key = physical_identity(record)
        require(key not in result, f"{label}: repeated physical source row")
        result[key] = record
    return result


def same_core(a, b):
    return all(a.get(field) == b.get(field) for field in CORE_FIELDS)


def scan_rows(staged_file, inputs):
    folder = staged_file.parent
    full = indexed(read_input(staged_file, inputs), folder.name)
    ready_file = folder / "ocr_cells_validation_ready.json"
    ready = indexed(read_input(ready_file, inputs), "Validation-ready subset")

    require(set(ready).issubset(full),
            f"{folder.name}: ready subset contains a foreign source row")
    require(all(same_core(full[key], record) for key, record in ready.items()),
            f"{folder.name}: ready subset differs from assembled records")

    # Select a validation run by matching the entire current ready subset,
    # not just a timestamp, filename, or number of records.
    validation_dir = PROCESSED / "scan_validation" / folder.name
    matches = []
    for path in sorted(validation_dir.glob("*/scan_ocr_cells_*_validated.json")):
        candidate_inputs = {}
        records = read_input(path, candidate_inputs)
        validated = indexed(records, "Scanned validator output")
        if set(validated) == set(ready) and all(
            same_core(ready[key], record) for key, record in validated.items()
        ):
            matches.append((path, validated, candidate_inputs))

    require(len(matches) > 0,
            f"{folder.name}: no validation output matches the current full ready subset")
    # Multiple identical outputs are interchangeable, but conflicting
    # validation outputs must be reviewed before integration.
    first = matches[0][1]
    require(all(other == first for _, other, _ in matches),
            f"{folder.name}: conflicting matching validation runs")
    path, validated, selected_inputs = matches[0]
    inputs.update(selected_inputs)

    rows = []
    for key, record in full.items():
        if key in validated:
            rows.append(("SCANNED_VALIDATED", validated[key]))
        else:
            rows.append(("SCANNED_HELD", record))

    print(f"{folder.name}: assembled={len(full)}, "
          f"validated={len(validated)}, held={len(full)-len(validated)}")
    print("  Matched validation:", path.name)
    return rows


def status_of(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("status", "UNKNOWN")
    return "UNKNOWN"


def valid_number(value, maximum=None):
    if type(value) not in (int, float) or not math.isfinite(value):
        return False
    return value >= 0 and (maximum is None or value <= maximum)


def reasons_for(record):
    reasons = set()
    if identity(record) is None:
        reasons.add("INVALID_OR_MISSING_IDENTITY")

    validation = record.get("validation")
    if not isinstance(validation, dict):
        reasons.add("NOT_VALIDATED")
        return reasons

    if validation.get("status") != "CONSISTENT":
        reasons.add("VALIDATION_NOT_FULLY_CONSISTENT")
    if status_of(validation.get("gp_check")) != "MATCH":
        reasons.add("GP_NOT_CONFIRMED")
    if status_of(validation.get("sgpa_check")) != "MATCH":
        reasons.add("SGPA_NOT_CONFIRMED")
    if validation.get("issues"):
        reasons.add("VALIDATION_ISSUES_PRESENT")
    if validation.get("unknown_enrollments"):
        reasons.add("UNKNOWN_ENROLMENTS_PRESENT")
    if record.get("review_reasons"):
        reasons.add("PREVALIDATION_REVIEW_REASONS")

    subjects = record.get("subjects")
    if not isinstance(subjects, list) or not subjects:
        reasons.add("MISSING_SUBJECTS")
    else:
        course_keys = set()
        for subject in subjects:
            if not isinstance(subject, dict):
                reasons.add("INVALID_SUBJECT")
                continue
            if subject.get("status") != "EXTRACTED":
                reasons.add("SUBJECTS_NOT_FULLY_EXTRACTED")
            code = subject.get("subject_code")
            if not isinstance(code, str) or not code.strip():
                reasons.add("MISSING_SUBJECT_CODE")
            else:
                normalized = re.sub(r"\s+", "", code.upper())
                if normalized in course_keys:
                    reasons.add("DUPLICATE_SUBJECT_CODE")
                course_keys.add(normalized)
            if type(subject.get("credits")) is not int or subject["credits"] <= 0:
                reasons.add("INVALID_SUBJECT_CREDITS")
            if not valid_number(subject.get("grade_point"), 10):
                reasons.add("MISSING_OR_INVALID_GRADE_POINT")
            grade = subject.get("grade")
            if not isinstance(grade, str) or not grade.strip():
                reasons.add("MISSING_GRADE")

    summary = record.get("summary")
    if not isinstance(summary, dict):
        reasons.add("MISSING_SUMMARY")
    else:
        for field, limit in (("gp", None), ("sgpa", 10), ("cgpa", 10)):
            item = summary.get(field)
            if (not isinstance(item, dict)
                    or item.get("status") != "EXTRACTED"
                    or not valid_number(item.get("value"), limit)):
                reasons.add(f"{field.upper()}_NOT_FULLY_EXTRACTED")

    return reasons


def route_records(rows):
    source_keys = set()
    confirmed_counts = Counter()
    held_counts = Counter()
    for kind, record in rows:
        physical = physical_identity(record)
        require(physical not in source_keys,
                "Repeated physical source row across input datasets")
        source_keys.add(physical)
        key = identity(record)
        if key is not None:
            (held_counts if kind == "SCANNED_HELD" else confirmed_counts)[key] += 1

    output = []
    for kind, record in rows:
        key = identity(record)
        reasons = set()
        validation = record.get("validation")
        validation_status = (validation.get("status", "UNKNOWN")
                             if isinstance(validation, dict) else "NOT_VALIDATED")
        if kind == "SCANNED_HELD":
            reasons.add("HELD_BEFORE_VALIDATION")
            bucket = BUCKET_HELD
        else:
            reasons.update(reasons_for(record))
            if validation_status == "VISIBLE_GRADES_CONSISTENT":
                bucket = BUCKET_VISIBLE
            elif reasons:
                bucket = BUCKET_REVIEW
            else:
                bucket = BUCKET_CANDIDATE

        if key is not None:
            if confirmed_counts[key] > 1:
                reasons.add("DUPLICATE_VALIDATED_IDENTITY")
            if held_counts[key] and (confirmed_counts[key] or held_counts[key] > 1):
                reasons.add("POSSIBLE_IDENTITY_COLLISION_WITH_HELD")
            if reasons and bucket == BUCKET_CANDIDATE:
                bucket = BUCKET_REVIEW

        output.append({
            "source_kind": kind,
            "disposition": bucket,
            "integration_review_reasons": sorted(reasons),
            "record": record,
        })

    return output


def build():
    inputs = {}
    rows = []
    digital_paths = sorted(PROCESSED.glob("*_validated.json"))
    require(bool(digital_paths), "No digital validation datasets found")
    for path in digital_paths:
        rows.extend(("DIGITAL_VALIDATED", r) for r in read_input(path, inputs))

    full_scan_paths = sorted(
        (PROCESSED / "scan_staged").glob("*/ocr_cells_staged.json")
    )
    require(bool(full_scan_paths), "No full scanned staging datasets found")
    for path in full_scan_paths:
        rows.extend(scan_rows(path, inputs))

    entries = route_records(rows)
    sources = Counter(e["source_kind"] for e in entries)
    buckets = Counter(e["disposition"] for e in entries)
    reasons = Counter(reason for entry in entries
                      for reason in entry["integration_review_reasons"])
    semesters = Counter(str(entry["record"].get("semester")) for entry in entries)
    candidates = [e for e in entries if e["disposition"] == BUCKET_CANDIDATE]
    review = [e for e in entries if e["disposition"] != BUCKET_CANDIDATE]
    require(len(entries) == len(candidates) + len(review), "Partition mismatch")

    run_id = digest(stable_json({"policy": POLICY_VERSION, "inputs": inputs}).encode())[:16]
    summary = {
        "policy_version": POLICY_VERSION,
        "run_id": run_id,
        "input_sha256": inputs,
        "total_records": len(entries),
        "source_counts": dict(sources),
        "disposition_counts": dict(buckets),
        "semester_counts": dict(semesters),
        "review_reason_counts": dict(reasons),
        "candidate_count": len(candidates),
        "review_count": len(review),
        "database_import_performed": False,
    }

    print("\nSOURCE INVENTORY")
    for key, count in sorted(sources.items()):
        print(f"{key}: {count}")
    checks = [e["record"].get("validation", {}) for e in entries
              if e["source_kind"] != "SCANNED_HELD"]
    print("\nVALIDATION STATUS AUDIT")
    print("Validation statuses:", dict(Counter(status_of(v) for v in checks)))
    for field in ("gp_check", "sgpa_check"):
        print(field + ":", dict(Counter(status_of(v.get(field)) if isinstance(v, dict)
                                          else "UNKNOWN" for v in checks)))
    print("\nSUMMARY FIELD STATUS AUDIT")
    for field in ("gp", "sgpa", "cgpa"):
        counts = Counter(status_of(e["record"].get("summary", {}).get(field))
                         if isinstance(e["record"].get("summary"), dict)
                         else "UNKNOWN" for e in entries)
        print(field + ":", dict(counts))
    print("\nDISPOSITIONS")
    for key, count in sorted(buckets.items()):
        print(f"{key}: {count}")
    print("\nREVIEW REASONS (may overlap)")
    for key, count in sorted(reasons.items()):
        print(f"{key}: {count}")
    print("\nSUMMARY")
    print("Total records:", len(entries))
    print("Fully consistent candidates:", len(candidates))
    print("Review queue:", len(review))
    print("Record conservation:", "PASSED")
    print("Run ID:", run_id)

    return summary, entries, candidates, review


def write_run(summary, entries, candidates, review):
    root = PROCESSED / "unified"
    destination = root / summary["run_id"]
    files = {
        "integration_manifest.json": summary,
        "unified_results.json": {"run_id": summary["run_id"], "records": entries},
        "database_candidates.json": {"run_id": summary["run_id"], "records": candidates},
        "review_queue.json": {"run_id": summary["run_id"], "records": review},
    }
    payloads = {
        name: (json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True,
                          allow_nan=False) + "\n").encode("utf-8")
        for name, doc in files.items()
    }
    if destination.exists():
        require(all((destination / name).is_file()
                    and (destination / name).read_bytes() == data
                    for name, data in payloads.items()),
                "Existing run differs; refusing to overwrite")
        print("Identical completed run already exists:", destination)
        return

    root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".unified-", dir=root))
    try:
        for name, data in payloads.items():
            (temporary / name).write_bytes(data)
        os.rename(temporary, destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)

    print("Saved:", destination)
    print("No database writes were performed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true",
                        help="Write an immutable, fingerprinted output run")
    args = parser.parse_args()
    try:
        result = build()
        if args.write:
            write_run(*result)
        else:
            print("\nDRY RUN: no output files written.")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.exit(1, f"\nSTOPPED: {exc}\n")


if __name__ == "__main__":
    main()

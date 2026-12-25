"""AcademiQ v2: first transactional import of a verified unified dataset.

Default is read-only. --apply is required to insert. Designed for the first
import into schema v1; changed datasets and later review state need a separate
incremental ingestion workflow. Never prints student data or credentials.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path, PureWindowsPath
import re
import sys

from backend.database.connection import connect, load_config, EXPECTED_TABLES
from backend.integration import unified_dataset as unified


class ImportStopped(Exception):
    """A safe, non-record-specific diagnostic."""


def need(condition, message):
    if not condition:
        raise ImportStopped(message)


def canonical(value):
    return unified.stable_json(value)


def read_json(path):
    return json.loads(path.read_bytes().decode("utf-8-sig"))


def text_value(value, limit):
    return value if isinstance(value, str) and len(value) <= limit else None


def decimal_value(value, max_value):
    need(type(value) in (int, float), "Candidate contains a missing numeric value.")
    number = Decimal(str(value))
    need(number.is_finite() and 0 <= number <= max_value,
         "Candidate numeric value is outside the database range.")
    need(number == number.quantize(Decimal("0.0001")),
         "Candidate numeric precision exceeds four decimal places; no rounding performed.")
    return number


@dataclass
class PlannedRow:
    kind: str
    disposition: str
    reasons: list
    record: dict
    physical: tuple
    filename: str
    registration: str | None
    semester: int | None
    validation: str | None
    summary: tuple | None
    subjects: list


def plan_row(entry):
    record = entry["record"]
    sha, page, row = unified.physical_identity(record)
    need(page <= 4294967295 and row <= 4294967295,
         "Source page or row exceeds the database range.")
    file = record["source"].get("file")
    need(isinstance(file, str) and bool(file.strip()),
         "Source filename missing.")
    filename = PureWindowsPath(file).name
    need(bool(filename) and len(filename) <= 512,
         "Unsupported source filename.")
    ident = unified.identity(record)
    registration = text_value(ident[1], 64) if ident else None
    sem = record.get("semester")
    semester = sem if type(sem) is int and -32768 <= sem <= 32767 else None
    validation_obj = record.get("validation")
    validation = text_value(validation_obj.get("status"), 64) if isinstance(validation_obj, dict) else None
    subjects = []
    summary = None

    if entry["disposition"] == unified.BUCKET_CANDIDATE:
        need(not unified.reasons_for(record),
             "Candidate failed the original integration policy.")
        need(registration is not None and semester is not None and semester > 0,
             "Candidate identity exceeds the schema limits.")
        summary = tuple(decimal_value(record["summary"][k]["value"], limit)
                        for k, limit in (("gp", Decimal("99999999.9999")),
                                         ("sgpa", 10), ("cgpa", 10)))
        used_codes = set()
        for subject in record["subjects"]:
            code = re.sub(r"\s+", "", subject["subject_code"].upper())
            grade = subject["grade"].strip()
            credits = subject["credits"]
            need(0 < len(code) <= 40 and code not in used_codes,
                 "Candidate contains an invalid or repeated subject code.")
            need(0 < len(grade) <= 16 and type(credits) is int and 0 < credits <= 65535,
                 "Candidate contains an invalid grade or credit field.")
            used_codes.add(code)
            subjects.append((code, credits, decimal_value(subject["grade_point"], 10), grade))

    return PlannedRow(entry["source_kind"], entry["disposition"],
                      entry["integration_review_reasons"], record,
                      (sha, page, row), filename, registration,
                      semester, validation, summary, subjects)


def load_plan(run_id):
    need(re.fullmatch(r"[0-9a-f]{16}", run_id) is not None,
         "Run ID must be a 16-character lowercase hexadecimal fingerprint.")
    folder = unified.PROCESSED / "unified" / run_id
    manifest_bytes = (folder / "integration_manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    need(manifest.get("run_id") == run_id and
         manifest.get("policy_version") == unified.POLICY_VERSION == "unified-v1",
         "Run ID or policy version mismatch.")

    # Rebuild in memory from the actual currently validated and staged files.
    # This verifies original input hashes, ready subsets, and all dispositions.
    print("Rechecking current integration inputs...")
    rebuilt, entries, candidates, review = unified.build()
    need(canonical(rebuilt) == canonical(manifest),
         "The saved manifest differs from current inputs. Stop and investigate.")
    for name, expected in (
        ("unified_results.json", entries),
        ("database_candidates.json", candidates),
        ("review_queue.json", review),
    ):
        actual = read_json(folder / name)
        need(canonical(actual) == canonical({"run_id": run_id, "records": expected}),
             f"Saved {name} differs from the reconstructed dataset.")

    rows = [plan_row(entry) for entry in entries]
    need(len({r.physical for r in rows}) == len(rows), "Repeated source row.")
    candidate_rows = [r for r in rows if r.summary is not None]
    need(len(candidate_rows) == manifest["candidate_count"], "Candidate count mismatch.")
    need(len({(r.registration, r.semester) for r in candidate_rows}) == len(candidate_rows),
         "Repeated candidate identity.")
    need(len(rows) == manifest["total_records"] == len(candidate_rows) + manifest["review_count"],
         "Record conservation failed.")
    return manifest, hashlib.sha256(manifest_bytes).hexdigest(), rows


def query(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchall()


def scalar(cur, sql, args=()):
    records = query(cur, sql, args)
    need(len(records) == 1 and len(records[0]) == 1, "Unexpected database query result.")
    return records[0][0]


def insert(cur, sql, args):
    cur.execute(sql, args)
    need(cur.rowcount == 1 and cur.lastrowid, "Expected exactly one new database row.")
    return cur.lastrowid


DATA_TABLES = ("ingestion_runs", "source_documents", "source_records",
               "students", "subjects", "semester_results", "subject_results",
               "review_queue", "review_history")


def audit_schema(cur):
    need(scalar(cur, "SELECT DATABASE()") == "academiq_v2", "Wrong database.")
    need(query(cur, "SELECT version_no FROM schema_metadata") == [(1,)],
         "Expected schema version 1.")
    engines = dict(query(cur, """SELECT TABLE_NAME, ENGINE FROM INFORMATION_SCHEMA.TABLES
                                 WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE'"""))
    need(all(engines.get(table) == "InnoDB" for table in EXPECTED_TABLES),
         "A required table is missing or is not transactional InnoDB.")
    return scalar(cur, "SELECT institution_id FROM institutions WHERE institution_code = %s",
                  ("NIT_SILCHAR",))


def initial_counts(cur):
    # Only fixed, trusted table names appear in SQL identifiers.
    return {name: scalar(cur, f"SELECT COUNT(*) FROM {name}") for name in DATA_TABLES}


def sql_json(value):
    # MySQL Connector returns JSON as text; a driver may decode it already.
    return json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value


def evidence_coordinate_differences(expected, actual):
    """Return accepted coordinate differences; reject all other discrepancies.

    MySQL's binary JSON serialization can change a float by one local ULP.
    Only the four coordinates of source.bbox and subjects[i].bbox are eligible.
    The immutable unified JSON files remain the exact original evidence.
    All other values (including all academic numbers) require exact equality.
    """
    adjusted = 0

    def compare(left, right, path=()):
        nonlocal adjusted
        if isinstance(left, dict):
            need(isinstance(right, dict) and left.keys() == right.keys(),
                 "Database evidence object keys or types differ.")
            for key, child in left.items():
                compare(child, right[key], path + (key,))
            return
        if isinstance(left, list):
            need(isinstance(right, list) and len(left) == len(right),
                 "Database evidence array length or type differs.")
            # Require a standard, flat four-coordinate bounding box.
            is_box = (
                path == ("source", "bbox")
                or (len(path) == 3 and path[0] == "subjects"
                    and type(path[1]) is int and path[2] == "bbox")
            )
            if is_box and len(left) == 4:
                for original, returned in zip(left, right):
                    if type(original) in (int, float) and type(returned) in (int, float):
                        if original == returned:
                            continue
                        if (type(original) is float and type(returned) is float
                            and math.isfinite(original) and math.isfinite(returned)
                            and abs(original - returned)
                                <= max(math.ulp(original), math.ulp(returned))):
                            adjusted += 1
                            continue
                    need(type(original) is type(returned) and original == returned,
                         "Bounding-box coordinate differs beyond allowed precision.")
                return
            for index, (a, b) in enumerate(zip(left, right)):
                compare(a, b, path + (index,))
            return

        # int/float JSON numbers may be represented differently but may not
        # differ numerically. Booleans are not accepted as numbers.
        if type(left) in (int, float) and type(right) in (int, float):
            need(left == right, "Non-coordinate numeric evidence differs.")
        else:
            need(type(left) is type(right) and left == right,
                 "Non-coordinate evidence value or type differs.")

    compare(expected, actual)
    return adjusted


def print_coordinate_audit(affected, adjusted):
    print("Evidence rows with allowed coordinate precision differences:", affected)
    print("Coordinate values within one ULP:", adjusted)
    print("All other evidence values: EXACT MATCH")


def preflight_json_roundtrip(cur, rows):
    """Read-only test using the server JSON parser before any insertion."""
    affected = adjusted = 0
    for index, p in enumerate(rows, 1):
        values = query(cur, "SELECT CAST(%s AS JSON), CAST(%s AS JSON)",
                       (canonical(p.record), canonical(p.reasons)))
        need(len(values) == 1, "Unexpected JSON preflight result.")
        record, reasons = values[0]
        need(canonical(sql_json(reasons)) == canonical(p.reasons),
             "Review reasons differ during JSON preflight.")
        count = evidence_coordinate_differences(p.record, sql_json(record))
        affected += bool(count)
        adjusted += count
        if index % 1000 == 0 or index == len(rows):
            print(f"JSON preflight: {index}/{len(rows)} verified.", flush=True)
    print_coordinate_audit(affected, adjusted)
    print("JSON round-trip preflight: PASSED")


def audit_run(cur, run, manifest, rows):
    expected = {r.physical: r for r in rows}
    found = {}
    affected = adjusted = 0
    for record_id, sha, page, row, kind, disposition, reg, sem, status, reasons, record in query(
        cur, """SELECT sr.source_record_id, sd.sha256, sr.source_page, sr.source_row,
                       sr.source_kind, sr.disposition, sr.registration_candidate,
                       sr.semester_candidate, sr.validation_status,
                       sr.integration_review_reasons, sr.record_json
                FROM source_records sr JOIN source_documents sd
                  ON sr.source_document_id = sd.source_document_id
                WHERE sr.ingestion_run_id = %s""", (run,)):
        key = (sha, page, row)
        need(key in expected and key not in found, "Database evidence identity mismatch.")
        p = expected[key]
        need((kind, disposition, reg, sem, status) ==
             (p.kind, p.disposition, p.registration, p.semester, p.validation)
             and canonical(sql_json(reasons)) == canonical(p.reasons),
             "Database evidence metadata or review reason mismatch.")
        count = evidence_coordinate_differences(p.record, sql_json(record))
        affected += bool(count)
        adjusted += count
        found[key] = record_id
    need(set(found) == set(expected), "Database evidence inventory mismatch.")
    print_coordinate_audit(affected, adjusted)

    expected_results = {found[r.physical]: r for r in rows if r.summary is not None}
    expected_reviews = {found[r.physical] for r in rows if r.summary is None}
    result_ids = {}
    for evidence, result, reg, sem, gp, sgpa, cgpa, method in query(
        cur, """SELECT sr.source_record_id, s.semester_result_id, st.registration_no,
                       s.semester_no, s.gp, s.sgpa, s.cgpa, s.approval_method
                FROM semester_results s JOIN source_records sr
                   ON s.source_record_id = sr.source_record_id
                JOIN students st ON s.student_id = st.student_id
                WHERE sr.ingestion_run_id = %s""", (run,)):
        need(evidence in expected_results and result not in result_ids,
             "An unexpected canonical result exists.")
        p = expected_results[evidence]
        need((reg, sem, gp, sgpa, cgpa, method) ==
             (p.registration, p.semester, *p.summary, "AUTO_VALIDATED"),
             "Canonical semester result differs from source candidate.")
        result_ids[result] = evidence
    need(set(result_ids.values()) == set(expected_results) and
         len(result_ids) == len(expected_results), "Canonical result inventory mismatch.")

    expected_subjects = {
        (result, code): (credits, point, grade)
        for result, evidence in result_ids.items()
        for code, credits, point, grade in expected_results[evidence].subjects
    }
    seen_subjects = set()
    for result, code, credits, point, grade in query(
        cur, """SELECT s.semester_result_id, c.subject_code, s.credits,
                       s.grade_point, s.letter_grade
                FROM subject_results s JOIN subjects c ON s.subject_id = c.subject_id
                JOIN semester_results sem ON s.semester_result_id = sem.semester_result_id
                JOIN source_records sr ON sem.source_record_id = sr.source_record_id
                WHERE sr.ingestion_run_id = %s""", (run,)):
        key = (result, code)
        need(key not in seen_subjects and expected_subjects.get(key) == (credits, point, grade),
             "Canonical subject result differs from candidate.")
        seen_subjects.add(key)
    need(seen_subjects == set(expected_subjects), "Subject inventory mismatch.")

    queue = query(cur, """SELECT q.source_record_id, q.review_id, q.review_status
                          FROM review_queue q JOIN source_records sr
                            ON q.source_record_id = sr.source_record_id
                          WHERE sr.ingestion_run_id = %s""", (run,))
    need(len(queue) == len(expected_reviews) and
         {row[0] for row in queue} == expected_reviews and
         all(row[2] == "OPEN" for row in queue),
         "Initial review queue inventory or status differs.")
    review_ids = {row[1]: row[0] for row in queue}
    reviews_by_evidence = {found[r.physical]: r for r in rows if r.summary is None}
    events = query(cur, """SELECT h.review_id, h.actor_identifier, h.event_type,
                                  h.previous_status, h.new_status, h.change_details
                           FROM review_history h
                           JOIN review_queue q ON h.review_id = q.review_id
                           JOIN source_records sr ON q.source_record_id = sr.source_record_id
                           WHERE sr.ingestion_run_id = %s""", (run,))
    seen_reviews = set()
    for review_id, actor, event, previous, new, changes in events:
        need(review_id in review_ids and review_id not in seen_reviews and
             (actor, event, previous, new) == ("system:ingestion", "OPENED", None, "OPEN"),
             "Initial review history mismatch.")
        p = reviews_by_evidence[review_ids[review_id]]
        need(canonical(sql_json(changes)) ==
             canonical({"disposition": p.disposition, "reasons": p.reasons}),
             "Review history details differ from source.")
        seen_reviews.add(review_id)
    need(seen_reviews == set(review_ids), "Review history inventory mismatch.")

    print("Evidence records:", len(found))
    print("Canonical semester results:", len(result_ids))
    print("Canonical subject results:", len(seen_subjects))
    print("Open review items:", len(queue))
    print("Review history events:", len(events))
    print("Evidence, canonical data and review audit: PASSED")


def execute_plan(cur, institution, manifest, fingerprint, rows):
    run = insert(cur, """INSERT INTO ingestion_runs
        (institution_id, run_key, manifest_sha256, policy_version, run_status,
        total_records, candidate_count, review_count)
        VALUES (%s,%s,%s,%s,'IMPORTING',%s,%s,%s)""",
        (institution, manifest["run_id"], fingerprint, manifest["policy_version"],
         manifest["total_records"], manifest["candidate_count"], manifest["review_count"]))
    documents, students, subjects = {}, {}, {}

    for index, p in enumerate(rows, 1):
        sha, page, row = p.physical
        if sha not in documents:
            documents[sha] = insert(cur, """INSERT INTO source_documents
                (institution_id, sha256, original_filename) VALUES (%s,%s,%s)""",
                (institution, sha, p.filename))
        evidence = insert(cur, """INSERT INTO source_records
            (institution_id, ingestion_run_id, source_document_id, source_page,
             source_row, source_kind, disposition, registration_candidate,
             semester_candidate, validation_status, integration_review_reasons, record_json)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (institution, run, documents[sha], page, row, p.kind, p.disposition,
             p.registration, p.semester, p.validation, canonical(p.reasons), canonical(p.record)))

        if p.summary is not None:
            if p.registration not in students:
                students[p.registration] = insert(cur, """INSERT INTO students
                    (institution_id, registration_no) VALUES (%s,%s)""",
                    (institution, p.registration))
            result = insert(cur, """INSERT INTO semester_results
                (institution_id, student_id, semester_no, source_record_id, gp, sgpa, cgpa,
                 approval_method) VALUES (%s,%s,%s,%s,%s,%s,%s,'AUTO_VALIDATED')""",
                (institution, students[p.registration], p.semester, evidence, *p.summary))
            for code, credits, point, grade in p.subjects:
                if code not in subjects:
                    subjects[code] = insert(cur, """INSERT INTO subjects
                        (institution_id, subject_code) VALUES (%s,%s)""", (institution, code))
                insert(cur, """INSERT INTO subject_results
                    (institution_id, semester_result_id, subject_id, credits, grade_point, letter_grade)
                    VALUES (%s,%s,%s,%s,%s,%s)""",
                    (institution, result, subjects[code], credits, point, grade))
        else:
            review = insert(cur, """INSERT INTO review_queue
                (institution_id, source_record_id, review_status) VALUES (%s,%s,'OPEN')""",
                (institution, evidence))
            insert(cur, """INSERT INTO review_history
                (institution_id, review_id, actor_identifier, event_type, previous_status,
                 new_status, change_details)
                VALUES (%s,%s,'system:ingestion','OPENED',NULL,'OPEN',%s)""",
                (institution, review, canonical({"disposition": p.disposition, "reasons": p.reasons})))

        if index % 500 == 0 or index == len(rows):
            print(f"Prepared {index}/{len(rows)} evidence rows (not committed).", flush=True)

    audit_run(cur, run, manifest, rows)
    cur.execute("""UPDATE ingestion_runs SET run_status='COMPLETED',
                   completed_at=CURRENT_TIMESTAMP(6)
                   WHERE ingestion_run_id=%s AND run_status='IMPORTING'""", (run,))
    need(cur.rowcount == 1, "Could not complete ingestion run.")
    return run


def expected_counts(rows):
    candidates = [r for r in rows if r.summary is not None]
    return {
        "ingestion_runs": 1,
        "source_documents": len({r.physical[0] for r in rows}),
        "source_records": len(rows),
        "students": len({r.registration for r in candidates}),
        "subjects": len({code for r in candidates for code, *_ in r.subjects}),
        "semester_results": len(candidates),
        "subject_results": sum(len(r.subjects) for r in candidates),
        "review_queue": len(rows) - len(candidates),
        "review_history": len(rows) - len(candidates),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--apply", action="store_true", help="Commit the initial import.")
    args = parser.parse_args()
    print("AcademiQ initial importer: coordinate-audit revision 2")
    connection = None
    committed = False
    committing = False
    try:
        manifest, fingerprint, rows = load_plan(args.run_id)
        planned = expected_counts(rows)
        print("\nPLANNED DATABASE ROW COUNTS")
        for name, count in planned.items():
            print(f"{name}: {count}")
        config = load_config(prompt=True)
        need(config.user == "academiq_ingest", "Use the restricted academiq_ingest account.")
        connection = connect(config)
        connection.start_transaction(
            isolation_level="SERIALIZABLE" if args.apply else "REPEATABLE READ",
            readonly=not args.apply)
        cur = connection.cursor()
        try:
            institution = audit_schema(cur)
            existing = query(cur, """SELECT ingestion_run_id, manifest_sha256, policy_version,
                                      run_status, total_records, candidate_count, review_count
                                      FROM ingestion_runs WHERE institution_id=%s AND run_key=%s""",
                             (institution, args.run_id))
            counts = initial_counts(cur)
            if existing:
                need(len(existing) == 1 and existing[0][1:] ==
                    (fingerprint, manifest["policy_version"], "COMPLETED",
                     manifest["total_records"], manifest["candidate_count"], manifest["review_count"]),
                    "Existing run is not an identical completed import.")
                need(counts == planned, "Database counts differ from initial imported state.")
                audit_run(cur, existing[0][0], manifest, rows)
                connection.rollback()
                print("\nIDENTICAL IMPORT ALREADY COMPLETE. No changes made.")
                return 0

            need(not any(counts.values()),
                 "Database is not empty. This initial importer will not merge or overwrite records.")
            print("\nDatabase schema and empty-target checks: PASSED")
            if not args.apply:
                preflight_json_roundtrip(cur, rows)
                connection.rollback()
                print("DRY RUN PASSED. No database rows inserted.")
                return 0
            execute_plan(cur, institution, manifest, fingerprint, rows)
            need(initial_counts(cur) == planned, "Final table counts differ from plan.")
            committing = True
            connection.commit()
            committed = True
            print("\nIMPORT COMMITTED SUCCESSFULLY")
            print("All planned records accounted for. No review records promoted.")
            return 0
        finally:
            cur.close()
    except (Exception, KeyboardInterrupt) as exc:
        if isinstance(exc, ImportStopped):
            message = str(exc)
        else:
            # Do not print a traceback or SQL error text containing private values.
            message = type(exc).__name__
            errno = getattr(exc, "errno", None)
            if type(errno) is int:
                message += f" (MySQL error {errno})"
        print(f"STOPPED: {message}", file=sys.stderr)
        if committing and not committed:
            print("Commit outcome not confirmed. Re-run without --apply to audit.",
                  file=sys.stderr)
        elif committed:
            print("Commit succeeded before this diagnostic. Re-run read-only to audit.",
                  file=sys.stderr)
        else:
            print("No commit requested by this attempt.", file=sys.stderr)
        return 1
    finally:
        if connection is not None:
            try:
                if not committed:
                    connection.rollback()
            except Exception:
                print("Rollback acknowledgement unavailable; audit before any retry.",
                      file=sys.stderr)
            finally:
                try:
                    connection.close()
                except Exception:
                    pass


if __name__ == "__main__":
    raise SystemExit(main())

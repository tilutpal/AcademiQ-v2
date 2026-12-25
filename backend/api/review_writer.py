"""AcademiQ v2: transactional correction-draft persistence.

Step 84: test the transaction logic with fake connections and fictional evidence.
Run: python -m backend.api.review_writer --self-test

No HTTP routes are mounted here. The save service is disabled by default.
The self-test does not connect to MySQL or change real academic records.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass
import json
import logging
from unittest.mock import patch

from backend.database.connection import DatabaseConfig, connect
from backend.api.auth import Principal
from backend.api.reviews import MAX_ID, ReviewNotFound, fetch, read_evidence
from backend.api.review_drafts import check_admin, ForbiddenScope, UINT_MAX
from backend.api.review_workflow import ACCOUNT, INSTITUTION, DraftInput, validate_draft

logger = logging.getLogger("academiq.review_writer")

# Incomplete or arithmetically inconsistent drafts may remain in review.
# Unsupported source inference, structurally invalid drafts and unverified
# source inspection cannot be persisted.
DRAFT_SAVE_BLOCKERS = frozenset({
    "REVIEW_NOT_OPEN", "SOURCE_DIGEST_MISMATCH", "SOURCE_CHECK_NOT_ATTESTED",
    "SOURCE_FORMAT_WARNINGS", "SOURCE_SUBJECTS_UNAVAILABLE",
    "SUBJECT_INDEX_COVERAGE_INVALID", "NON_ENROLLMENT_NOT_PROVEN",
    "HIDDEN_OR_UNKNOWN_SUBJECT_MUST_REMAIN_UNRESOLVED", "DUPLICATE_SUBJECT_CODE",
    "GP_HIDDEN_OR_UNKNOWN", "SGPA_HIDDEN_OR_UNKNOWN", "CGPA_HIDDEN_OR_UNKNOWN",
})


class DraftWritesDisabled(Exception):
    pass


class DraftConflict(Exception):
    pass


class DraftUnsafe(Exception):
    def __init__(self, issues):
        self.issues = tuple(sorted(set(issues)))
        super().__init__("Draft cannot be saved.")


class CommitOutcomeUnknown(Exception):
    """A commit failed to confirm. Read back the current revision before retrying."""


class RollbackOutcomeUnknown(Exception):
    """A rollback could not be confirmed. Reconcile before retrying."""


@dataclass(frozen=True)
class SavedDraft:
    review_id: int
    correction_id: int
    revision_no: int
    review_status: str = "IN_PROGRESS"
    eligible_for_approval: bool = False


def json_object(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def one_row(cursor, sql, params=()):
    rows = fetch(cursor, sql, params)
    if len(rows) != 1:
        raise RuntimeError("Expected exactly one row.")
    return rows[0]


def exactly_one_change(cursor):
    if cursor.rowcount != 1:
        raise RuntimeError("Unexpected number of affected rows.")


def stage_draft(cursor, institution_id: int, review_id: int,
                principal: Principal, body: DraftInput) -> SavedDraft:
    """Stage a draft, queue transition and audit event in one transaction.

    Private implementation: only save_draft owns the transaction. Never call
    directly on a live connection. A later HTTP layer must authenticate the
    principal using the existing session service before invoking save_draft.
    """
    check_admin(cursor, principal, institution_id)
    # Serialize all draft writers for the same review. Revision checks happen
    # after the lock is acquired, not against stale client data.
    queue = fetch(cursor, """SELECT review_id, source_record_id, review_status, assigned_to
                            FROM review_queue
                            WHERE institution_id = %s AND review_id = %s FOR UPDATE""",
                  (institution_id, review_id))
    if not queue:
        raise ReviewNotFound()
    if len(queue) != 1 or queue[0]["review_id"] != review_id:
        raise RuntimeError("Review identity mismatch.")
    row = queue[0]
    previous_status = row["review_status"]
    if previous_status not in ("OPEN", "IN_PROGRESS"):
        raise DraftConflict("Review is closed.")
    actor = f"auth_user:{principal.auth_user_id}"
    previous_owner = row["assigned_to"]
    if previous_owner not in (None, actor):
        raise DraftConflict("Review is assigned to another administrator.")

    latest = one_row(cursor, """SELECT COALESCE(MAX(revision_no),0) AS revision_no
                               FROM review_corrections
                               WHERE institution_id = %s AND review_id = %s""",
                     (institution_id, review_id))["revision_no"]
    if type(latest) is not int or not 0 <= latest <= UINT_MAX:
        raise RuntimeError("Invalid draft revision.")
    if body.expected_revision != latest:
        raise DraftConflict("Draft revision changed; refresh the review.")
    if latest == UINT_MAX:
        raise DraftConflict("Revision limit reached.")
    revision = latest + 1

    # Always re-read original evidence and recalculate on the server.
    evidence = read_evidence(cursor, review_id)
    if (evidence.source_record_id != row["source_record_id"]
            or evidence.review_status != previous_status):
        raise RuntimeError("Review evidence identity mismatch.")
    validation = validate_draft(evidence.model_dump(mode="python"), body)
    unsafe = set(validation["blocking_issues"]) & DRAFT_SAVE_BLOCKERS
    if unsafe:
        raise DraftUnsafe(unsafe)
    if validation["eligible_for_approval"] is not False:
        raise RuntimeError("Unexpected approval state.")

    # Preserve candidate data separately; original source and academic tables
    # are never modified. Do not store arbitrary request fields.
    candidate = {
        "schema_version": 1,
        "scope": "PROVISIONAL_CORRECTION_DRAFT",
        "source_record_id": row["source_record_id"],
        "verified_against_source": body.verified_against_source,
        "subjects": [subject.model_dump(mode="json") for subject in body.subjects],
        "gp": str(body.gp) if body.gp is not None else None,
        "sgpa": str(body.sgpa) if body.sgpa is not None else None,
        "cgpa": str(body.cgpa) if body.cgpa is not None else None,
    }
    cursor.execute("""INSERT INTO review_corrections
        (institution_id, review_id, revision_no, reviewer_auth_user_id,
         candidate_json, validation_json, source_document_sha256, evidence_note)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (institution_id, review_id, revision, principal.auth_user_id,
         json_object(candidate), json_object(validation),
         evidence.source.sha256, body.evidence_note))
    exactly_one_change(cursor)
    correction_id = cursor.lastrowid
    if type(correction_id) is not int or correction_id <= 0:
        raise RuntimeError("Invalid correction identity.")

    # Avoid a no-op UPDATE rowcount failure when the reviewer already owns an
    # IN_PROGRESS review. Its new revision and history event are still saved.
    if previous_status != "IN_PROGRESS" or previous_owner is None:
        cursor.execute("""UPDATE review_queue SET review_status = 'IN_PROGRESS',
                          assigned_to = %s
                          WHERE institution_id = %s AND review_id = %s
                            AND review_status = %s AND assigned_to <=> %s""",
                       (actor, institution_id, review_id, previous_status, previous_owner))
        exactly_one_change(cursor)

    change = {"schema_version": 1, "correction_id": correction_id,
              "revision_no": revision, "blocking_issues": validation["blocking_issues"],
              "eligible_for_approval": False}
    cursor.execute("""INSERT INTO review_history
        (institution_id, review_id, actor_identifier, event_type,
         previous_status, new_status, change_details)
        VALUES (%s,%s,%s,'CORRECTED',%s,'IN_PROGRESS',%s)""",
        (institution_id, review_id, actor, previous_status, json_object(change)))
    exactly_one_change(cursor)
    # A fresh account check in READ COMMITTED before the commit is an
    # additional guard. Session verification remains the API's responsibility.
    check_admin(cursor, principal, institution_id)
    return SavedDraft(review_id=review_id, correction_id=correction_id, revision_no=revision)


def save_draft(config: DatabaseConfig, institution_id: int, review_id: int,
               principal: Principal, body: DraftInput, *, writes_enabled: bool = False) -> SavedDraft:
    """The only transaction entry point. Disabled unless explicitly enabled.

    This revision is not mounted in the running API. Do not enable real writes
    until the SQL path is tested on an isolated MySQL fixture and institutional
    authorization is in place.
    """
    if writes_enabled is not True:
        raise DraftWritesDisabled()
    if config.user != ACCOUNT:
        raise ValueError("Use only the restricted review account.")
    if type(institution_id) is not int or institution_id <= 0:
        raise ValueError("Invalid institution ID.")
    if type(review_id) is not int or not 1 <= review_id <= MAX_ID:
        raise ValueError("Invalid review ID.")
    if not isinstance(body, DraftInput):
        raise TypeError("Expected a validated draft.")
    if principal.role != "ADMIN" or principal.institution_id != institution_id or principal.student_id is not None:
        raise ForbiddenScope()

    conn = connect(config)
    cursor = None
    try:
        conn.start_transaction(isolation_level="READ COMMITTED", readonly=False)
        cursor = conn.cursor(dictionary=True)
        metadata = one_row(cursor, "SELECT DATABASE() AS db_name, CURRENT_USER() AS account")
        if metadata != {"db_name": config.database, "account": ACCOUNT + "@127.0.0.1"}:
            raise RuntimeError("Unexpected database or review account.")
        scope = one_row(cursor, """SELECT institution_id FROM api_auth_institution
                                  WHERE institution_code = %s""", (INSTITUTION,))
        if scope["institution_id"] != institution_id:
            raise ForbiddenScope()
        receipt = stage_draft(cursor, institution_id, review_id, principal, body)
        try:
            conn.commit()
        except Exception:
            # A lost acknowledgement is not proof that the commit failed.
            raise CommitOutcomeUnknown("Reload the draft state before retrying.") from None
        return receipt
    except BaseException as exc:
        try:
            conn.rollback()
        except Exception:
            if isinstance(exc, CommitOutcomeUnknown):
                raise exc
            raise RollbackOutcomeUnknown("Reconcile the draft state before retrying.") from None
        raise
    finally:
        # A cleanup error must not turn a confirmed successful commit into an
        # apparent failed save that a client may blindly retry.
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                logger.warning("Draft cursor cleanup failed.")
        try:
            conn.close()
        except Exception:
            logger.warning("Draft connection cleanup failed.")


# Synthetic transaction test doubles. No connector, root account, live schema,
# actual student identifier, or actual grade is used by the self-test.
class FakeDatabase:
    def __init__(self):
        self.committed = {"queue": {"review_id": 7, "source_record_id": 8,
                                    "review_status": "OPEN", "assigned_to": None},
                          "corrections": [], "history": []}
        self.fail_at = None
        self.opened = 0
        self.commits = 0
        self.rollbacks = 0
        self.sql = []
        self.admin_active = True

    def connect(self, config):
        self.opened += 1
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, db):
        self.db = db
        self.pending = None

    def start_transaction(self, *, isolation_level, readonly):
        if isolation_level != "READ COMMITTED" or readonly:
            raise RuntimeError("Wrong test transaction mode.")
        self.pending = deepcopy(self.db.committed)

    def cursor(self, *, dictionary):
        return FakeCursor(self)

    def commit(self):
        if self.db.fail_at == "commit":
            raise RuntimeError("Synthetic connection failure.")
        self.db.committed = deepcopy(self.pending)
        self.db.commits += 1

    def rollback(self):
        self.pending = None
        self.db.rollbacks += 1

    def close(self):
        pass


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows = []
        self.lastrowid = None
        self.rowcount = -1

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.conn.db.sql.append(sql)
        store = self.conn.pending
        q = store["queue"]
        self.rowcount = -1
        self.rows = []
        if sql.startswith("SELECT DATABASE()"):
            self.rows = [{"db_name": "academiq_v2", "account": "academiq_review@127.0.0.1"}]
        elif "FROM api_auth_institution" in sql:
            self.rows = [{"institution_id": 1}]
        elif "FROM auth_users" in sql:
            if params == (1, 1):
                self.rows = [{"auth_user_id": 1, "auth_version": 1, "username": "admin",
                              "role_code": "ADMIN", "student_id": None,
                              "is_active": int(self.conn.db.admin_active)}]
        elif "FROM review_queue" in sql:
            if not sql.endswith("FOR UPDATE"):
                raise AssertionError("Missing review lock.")
            self.rows = [deepcopy(q)] if params == (1, 7) else []
        elif "FROM review_corrections" in sql:
            self.rows = [{"revision_no": len(store["corrections"])}]
        elif "FROM api_review_evidence" in sql:
            summary = {k: {"status": "UNKNOWN", "value": None} for k in ("gp", "sgpa", "cgpa")}
            self.rows = [{
                "review_id": 7, "review_status": q["review_status"], "source_record_id": 8,
                "registration_candidate": "SYNTHETIC-ONLY", "semester_candidate": 2,
                "source_kind": "DIGITAL_VALIDATED", "disposition": "REVIEW_REQUIRED",
                "validation_status": "REVIEW_REQUIRED", "integration_review_reasons": ["MISSING_GRADE"],
                "source_document_id": 9, "original_filename": "SYNTHETIC.pdf",
                "document_sha256": "a" * 64, "source_page": 1, "source_row": 0,
                "record_json": json_object({"subjects": [{"status": "MASKED"}],
                    "summary": summary, "source": {}, "validation": {"issues": []}}),
            }]
        elif sql.startswith("INSERT INTO review_corrections"):
            if self.conn.db.fail_at == "correction":
                raise RuntimeError("Synthetic correction insert failure.")
            store["corrections"].append(deepcopy(params))
            self.lastrowid = len(store["corrections"])
            self.rowcount = 1
        elif sql.startswith("UPDATE review_queue"):
            if self.conn.db.fail_at == "queue":
                raise RuntimeError("Synthetic queue update failure.")
            if params[1:3] != (1, 7) or params[3:] != (q["review_status"], q["assigned_to"]):
                self.rowcount = 0
            else:
                q["review_status"] = "IN_PROGRESS"
                q["assigned_to"] = params[0]
                self.rowcount = 1
        elif sql.startswith("INSERT INTO review_history"):
            if self.conn.db.fail_at == "history":
                raise RuntimeError("Synthetic history insert failure.")
            store["history"].append(deepcopy(params))
            self.rowcount = 1
        else:
            raise AssertionError("Unexpected SQL in synthetic test.")

    def fetchall(self):
        return self.rows

    def close(self):
        pass


def synthetic_self_test() -> int:
    config = DatabaseConfig(password="NOT_A_REAL_PASSWORD", user=ACCOUNT)
    principal = Principal(1, 1, "admin", "ADMIN", None, 1, b"")
    sample = {
        "expected_revision": 0, "source_document_sha256": "a" * 64,
        "verified_against_source": True, "evidence_note": "Fictional evidence, test only.",
        "subjects": [{"subject_index": 0, "decision": "UNRESOLVED"}],
    }
    passed = 0

    def check(condition, label):
        nonlocal passed
        if not condition:
            raise RuntimeError("Synthetic check failed: " + label)
        passed += 1
        print(label + ": PASSED")

    def attempt(db, *, expected=None, body=None, user=principal, enabled=True, review_id=7):
        with patch(__name__ + ".connect", side_effect=db.connect):
            try:
                result = save_draft(config, 1, review_id, user, DraftInput.model_validate(body or sample),
                                    writes_enabled=enabled)
            except Exception as exc:
                if expected is not None and type(exc) is expected:
                    return exc
                raise
            if expected is not None:
                raise RuntimeError("Expected rejection was not raised.")
            return result

    db = FakeDatabase()
    attempt(db, expected=DraftWritesDisabled, enabled=False)
    check(db.opened == 0, "Default write protection")
    result = attempt(db)
    check(result.revision_no == 1 and db.commits == 1
          and len(db.committed["corrections"]) == len(db.committed["history"]) == 1
          and db.committed["queue"]["review_status"] == "IN_PROGRESS",
          "Atomic draft, queue and audit save")
    candidate = json.loads(db.committed["corrections"][0][4])
    validation = json.loads(db.committed["corrections"][0][5])
    check(candidate["subjects"][0]["grade_point"] is None
          and validation["eligible_for_approval"] is False
          and "UNRESOLVED_SUBJECTS" in validation["blocking_issues"],
          "Unresolved grades remain unapproved")
    saved = deepcopy(db.committed)
    attempt(db, expected=DraftConflict)
    check(db.committed == saved and db.commits == 1, "Stale revision blocked")
    result = attempt(db, body={**sample, "expected_revision": 1})
    check(result.revision_no == 2 and len(db.committed["corrections"]) == 2
          and len(db.committed["history"]) == 2, "Append-only second revision")
    for failure in ("correction", "queue", "history"):
        db = FakeDatabase()
        baseline = deepcopy(db.committed)
        db.fail_at = failure
        attempt(db, expected=RuntimeError)
        check(db.committed == baseline and db.commits == 0 and db.rollbacks == 1,
              f"Rollback after {failure} failure")
    db = FakeDatabase()
    attempt(db, expected=DraftUnsafe, body={**sample, "verified_against_source": False})
    check(not db.committed["corrections"] and db.commits == 0, "Source inspection required")
    db = FakeDatabase()
    attempt(db, expected=DraftUnsafe,
            body={**sample, "subjects": [{"subject_index": 0, "decision": "ENROLLED",
                 "subject_code": "TEST101", "credits": 3, "letter_grade": "A", "grade_point": "8"}]})
    check(not db.committed["corrections"] and db.commits == 0, "Masked grade invention blocked")
    db = FakeDatabase()
    db.committed["queue"]["assigned_to"] = "auth_user:99"
    attempt(db, expected=DraftConflict)
    check(db.commits == 0, "Another reviewer assignment protected")
    db = FakeDatabase()
    db.committed["queue"]["review_status"] = "APPROVED"
    attempt(db, expected=DraftConflict)
    check(db.commits == 0, "Closed review protected")
    db = FakeDatabase()
    attempt(db, expected=ForbiddenScope, user=Principal(1, 2, "admin", "ADMIN", None, 1, b""))
    check(db.opened == 0, "Cross-institution access blocked")
    db = FakeDatabase()
    db.admin_active = False
    attempt(db, expected=ForbiddenScope)
    check(db.commits == 0, "Inactive administrator blocked")
    db = FakeDatabase()
    attempt(db, expected=ReviewNotFound, review_id=9)
    check(db.commits == 0, "Missing review blocked")
    db = FakeDatabase()
    db.fail_at = "commit"
    attempt(db, expected=CommitOutcomeUnknown)
    check(db.commits == 0, "Commit uncertainty detected")
    db = FakeDatabase()
    attempt(db)
    mutations = [s for s in db.sql if s.startswith(("INSERT", "UPDATE", "DELETE"))]
    check(len(mutations) == 3 and all(s.startswith(prefix) for s, prefix in zip(
        mutations, ("INSERT INTO review_corrections", "UPDATE review_queue", "INSERT INTO review_history"))),
        "Only permitted review table writes")
    return passed


def main():
    parser = argparse.ArgumentParser(description="AcademiQ synthetic draft transaction test.")
    parser.add_argument("--self-test", action="store_true", required=True)
    parser.parse_args()
    try:
        passed = synthetic_self_test()
        print(f"\nSynthetic transaction checks: {passed}/{passed} PASSED")
        print("Live database connection: NOT USED")
        print("Live draft writes: DISABLED")
        print("Approval: DISABLED")
        print("No real academic records modified.")
        return 0
    except Exception as exc:
        print("TRANSACTION SELF-TEST STOPPED:", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

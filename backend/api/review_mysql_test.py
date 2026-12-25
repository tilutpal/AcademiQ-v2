"""AcademiQ Step 85: actual MySQL transaction tests in an isolated fixture.

Run: python -m backend.api.review_mysql_test --integration-test

Creates a fresh random-named database and account on local MySQL, populates
only synthetic evidence, exercises the existing review_writer.stage_draft
SQL path in real transactions, and removes the fixture on completion.

Never connects to, selects from, or mutates academiq_v2. The real application
writer stays disabled and is not mounted in the API.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from getpass import getpass, GetPassWarning
import json
import re
import secrets
from threading import Barrier
import warnings

from backend.api.auth import Principal
from backend.api.review_workflow import DraftInput
from backend.api.review_writer import stage_draft, DraftConflict, DraftUnsafe
from backend.api.review_drafts import ForbiddenScope
from backend.api.reviews import ReviewNotFound

TABLE_DDL = (
    '''CREATE TABLE institutions (
    institution_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_code VARCHAR(50) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    institution_name VARCHAR(255) NOT NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_institution_code UNIQUE (institution_code),
    CONSTRAINT ck_institution_code CHECK (CHAR_LENGTH(TRIM(institution_code)) > 0)
) ENGINE=InnoDB''',
    '''CREATE TABLE source_documents (
    source_document_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    original_filename VARCHAR(512) NOT NULL,
    stored_relative_path VARCHAR(1024) NULL,
    received_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_document_sha UNIQUE (institution_id, sha256),
    CONSTRAINT uq_document_scope UNIQUE (institution_id, source_document_id),
    CONSTRAINT ck_document_sha_length CHECK (CHAR_LENGTH(sha256) = 64),
    CONSTRAINT fk_document_institution FOREIGN KEY (institution_id)
        REFERENCES institutions (institution_id)
) ENGINE=InnoDB''',
    '''CREATE TABLE ingestion_runs (
    ingestion_run_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    run_key VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    manifest_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    policy_version VARCHAR(64) NOT NULL,
    run_status ENUM('PLANNED','IMPORTING','COMPLETED','FAILED') NOT NULL DEFAULT 'PLANNED',
    total_records INT UNSIGNED NOT NULL,
    candidate_count INT UNSIGNED NOT NULL,
    review_count INT UNSIGNED NOT NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    completed_at TIMESTAMP(6) NULL,
    CONSTRAINT uq_run_key UNIQUE (institution_id, run_key),
    CONSTRAINT uq_run_scope UNIQUE (institution_id, ingestion_run_id),
    CONSTRAINT ck_run_manifest_sha CHECK (CHAR_LENGTH(manifest_sha256) = 64),
    CONSTRAINT ck_run_counts CHECK (total_records = candidate_count + review_count),
    CONSTRAINT fk_run_institution FOREIGN KEY (institution_id)
        REFERENCES institutions (institution_id)
) ENGINE=InnoDB''',
    '''CREATE TABLE source_records (
    source_record_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    ingestion_run_id BIGINT UNSIGNED NOT NULL,
    source_document_id BIGINT UNSIGNED NOT NULL,
    source_page INT UNSIGNED NOT NULL,
    source_row INT UNSIGNED NOT NULL,
    source_kind ENUM('DIGITAL_VALIDATED','SCANNED_VALIDATED','SCANNED_HELD') NOT NULL,
    disposition ENUM(
        'FULLY_CONSISTENT_CANDIDATE',
        'VISIBLE_GRADES_ONLY_REVIEW',
        'REVIEW_REQUIRED',
        'HELD_BEFORE_VALIDATION'
    ) NOT NULL,
    registration_candidate VARCHAR(64) COLLATE utf8mb4_0900_as_cs NULL,
    semester_candidate SMALLINT NULL,
    validation_status VARCHAR(64) NULL,
    integration_review_reasons JSON NOT NULL,
    record_json JSON NOT NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_source_row_run UNIQUE
        (ingestion_run_id, source_document_id, source_page, source_row),
    CONSTRAINT uq_record_scope UNIQUE (institution_id, source_record_id),
    INDEX idx_record_identity (institution_id, registration_candidate, semester_candidate),
    INDEX idx_record_disposition (ingestion_run_id, disposition),
    CONSTRAINT ck_source_page CHECK (source_page >= 1),
    CONSTRAINT ck_record_json CHECK (JSON_TYPE(record_json) = 'OBJECT'),
    CONSTRAINT ck_review_reason_json CHECK (JSON_TYPE(integration_review_reasons) = 'ARRAY'),
    CONSTRAINT ck_record_hold_route CHECK (
        (source_kind = 'SCANNED_HELD' AND disposition = 'HELD_BEFORE_VALIDATION') OR
        (source_kind <> 'SCANNED_HELD' AND disposition <> 'HELD_BEFORE_VALIDATION')
    ),
    CONSTRAINT fk_record_run FOREIGN KEY (institution_id, ingestion_run_id)
        REFERENCES ingestion_runs (institution_id, ingestion_run_id),
    CONSTRAINT fk_record_document FOREIGN KEY (institution_id, source_document_id)
        REFERENCES source_documents (institution_id, source_document_id)
) ENGINE=InnoDB''',
    '''CREATE TABLE students (
    student_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    registration_no VARCHAR(64) COLLATE utf8mb4_0900_as_cs NOT NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_student_registration UNIQUE (institution_id, registration_no),
    CONSTRAINT uq_student_scope UNIQUE (institution_id, student_id),
    CONSTRAINT ck_student_registration CHECK (CHAR_LENGTH(TRIM(registration_no)) > 0),
    CONSTRAINT fk_student_institution FOREIGN KEY (institution_id)
        REFERENCES institutions (institution_id)
) ENGINE=InnoDB''',
    '''CREATE TABLE subjects (
    subject_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    subject_code VARCHAR(40) COLLATE utf8mb4_0900_as_cs NOT NULL,
    subject_name VARCHAR(255) NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_subject_code UNIQUE (institution_id, subject_code),
    CONSTRAINT uq_subject_scope UNIQUE (institution_id, subject_id),
    CONSTRAINT ck_subject_code CHECK (CHAR_LENGTH(TRIM(subject_code)) > 0),
    CONSTRAINT fk_subject_institution FOREIGN KEY (institution_id)
        REFERENCES institutions (institution_id)
) ENGINE=InnoDB''',
    '''CREATE TABLE semester_results (
    semester_result_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    student_id BIGINT UNSIGNED NOT NULL,
    semester_no SMALLINT UNSIGNED NOT NULL,
    source_record_id BIGINT UNSIGNED NOT NULL,
    gp DECIMAL(12,4) NOT NULL,
    sgpa DECIMAL(6,4) NOT NULL,
    cgpa DECIMAL(6,4) NOT NULL,
    approval_method ENUM('AUTO_VALIDATED','MANUAL_REVIEW') NOT NULL,
    approved_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_student_semester UNIQUE (institution_id, student_id, semester_no),
    CONSTRAINT uq_semester_evidence UNIQUE (source_record_id),
    CONSTRAINT uq_semester_scope UNIQUE (institution_id, semester_result_id),
    CONSTRAINT ck_semester_no CHECK (semester_no > 0),
    CONSTRAINT ck_semester_gp CHECK (gp >= 0),
    CONSTRAINT ck_semester_sgpa CHECK (sgpa BETWEEN 0 AND 10),
    CONSTRAINT ck_semester_cgpa CHECK (cgpa BETWEEN 0 AND 10),
    CONSTRAINT fk_semester_student FOREIGN KEY (institution_id, student_id)
        REFERENCES students (institution_id, student_id),
    CONSTRAINT fk_semester_evidence FOREIGN KEY (institution_id, source_record_id)
        REFERENCES source_records (institution_id, source_record_id)
) ENGINE=InnoDB''',
    '''CREATE TABLE subject_results (
    subject_result_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    semester_result_id BIGINT UNSIGNED NOT NULL,
    subject_id BIGINT UNSIGNED NOT NULL,
    credits SMALLINT UNSIGNED NOT NULL,
    grade_point DECIMAL(6,4) NOT NULL,
    letter_grade VARCHAR(16) COLLATE utf8mb4_0900_as_cs NOT NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_result_subject UNIQUE (semester_result_id, subject_id),
    CONSTRAINT ck_result_credits CHECK (credits > 0),
    CONSTRAINT ck_result_grade_point CHECK (grade_point BETWEEN 0 AND 10),
    CONSTRAINT ck_result_letter_grade CHECK (CHAR_LENGTH(TRIM(letter_grade)) > 0),
    CONSTRAINT fk_subject_result_semester FOREIGN KEY (institution_id, semester_result_id)
        REFERENCES semester_results (institution_id, semester_result_id),
    CONSTRAINT fk_subject_result_subject FOREIGN KEY (institution_id, subject_id)
        REFERENCES subjects (institution_id, subject_id)
) ENGINE=InnoDB''',
    '''CREATE TABLE review_queue (
    review_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    source_record_id BIGINT UNSIGNED NOT NULL,
    review_status ENUM('OPEN','IN_PROGRESS','APPROVED','REJECTED') NOT NULL DEFAULT 'OPEN',
    assigned_to VARCHAR(128) NULL,
    resolution_note TEXT NULL,
    opened_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    resolved_at TIMESTAMP(6) NULL,
    updated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
        ON UPDATE CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_review_evidence UNIQUE (source_record_id),
    CONSTRAINT uq_review_scope UNIQUE (institution_id, review_id),
    INDEX idx_review_status (institution_id, review_status, opened_at),
    CONSTRAINT fk_review_evidence FOREIGN KEY (institution_id, source_record_id)
        REFERENCES source_records (institution_id, source_record_id)
) ENGINE=InnoDB''',
    '''CREATE TABLE review_history (
    review_event_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    review_id BIGINT UNSIGNED NOT NULL,
    actor_identifier VARCHAR(128) NOT NULL,
    event_type ENUM('OPENED','ASSIGNED','CORRECTED','APPROVED','REJECTED','REOPENED') NOT NULL,
    previous_status ENUM('OPEN','IN_PROGRESS','APPROVED','REJECTED') NULL,
    new_status ENUM('OPEN','IN_PROGRESS','APPROVED','REJECTED') NOT NULL,
    change_details JSON NOT NULL,
    event_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    INDEX idx_review_timeline (review_id, event_at),
    CONSTRAINT ck_review_actor CHECK (CHAR_LENGTH(TRIM(actor_identifier)) > 0),
    CONSTRAINT ck_review_changes CHECK (JSON_TYPE(change_details) = 'OBJECT'),
    CONSTRAINT fk_history_review FOREIGN KEY (institution_id, review_id)
        REFERENCES review_queue (institution_id, review_id)
) ENGINE=InnoDB''',
)

# Fixture auth table contains the columns used by the draft writer, not live
# users or login credentials. No auth sessions or web server are created.
EXTRA_DDL = (
    """CREATE TABLE auth_users (
        auth_user_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        institution_id BIGINT UNSIGNED NOT NULL,
        username VARCHAR(64) NOT NULL,
        password_hash VARCHAR(255) NOT NULL,
        role_code ENUM('ADMIN','STUDENT') NOT NULL,
        student_id BIGINT UNSIGNED NULL,
        is_active TINYINT NOT NULL,
        auth_version INT UNSIGNED NOT NULL,
        CONSTRAINT uq_auth_identity_scope UNIQUE(institution_id,auth_user_id),
        CONSTRAINT fk_fixture_auth_institution FOREIGN KEY(institution_id)
            REFERENCES institutions(institution_id)
    ) ENGINE=InnoDB""",
    """CREATE TABLE review_corrections (
        correction_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        institution_id BIGINT UNSIGNED NOT NULL,
        review_id BIGINT UNSIGNED NOT NULL,
        revision_no INT UNSIGNED NOT NULL,
        reviewer_auth_user_id BIGINT UNSIGNED NOT NULL,
        candidate_json JSON NOT NULL,
        validation_json JSON NOT NULL,
        source_document_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        evidence_note VARCHAR(512) NOT NULL,
        created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        CONSTRAINT uq_review_revision UNIQUE(review_id,revision_no),
        CONSTRAINT fk_correction_review FOREIGN KEY(institution_id,review_id)
            REFERENCES review_queue(institution_id,review_id),
        CONSTRAINT fk_correction_reviewer FOREIGN KEY(institution_id,reviewer_auth_user_id)
            REFERENCES auth_users(institution_id,auth_user_id),
        CHECK(revision_no>0), CHECK(JSON_TYPE(candidate_json)='OBJECT'),
        CHECK(JSON_TYPE(validation_json)='OBJECT'),
        CHECK(CHAR_LENGTH(TRIM(evidence_note))>=10)
    ) ENGINE=InnoDB""",
    """CREATE SQL SECURITY DEFINER VIEW api_auth_institution AS
       SELECT institution_id,institution_code FROM institutions
       WHERE institution_code='NIT_SILCHAR'""",
    """CREATE SQL SECURITY DEFINER VIEW api_review_evidence AS
       SELECT q.review_id,q.review_status,q.source_record_id,
              r.registration_candidate,r.semester_candidate,r.source_kind,r.disposition,
              r.validation_status,r.integration_review_reasons,r.record_json,
              d.source_document_id,d.original_filename,d.sha256 AS document_sha256,
              r.source_page,r.source_row
       FROM review_queue q
       JOIN source_records r ON q.institution_id=r.institution_id
           AND q.source_record_id=r.source_record_id
       JOIN source_documents d ON r.institution_id=d.institution_id
           AND r.source_document_id=d.source_document_id
       JOIN institutions i ON q.institution_id=i.institution_id
       WHERE i.institution_code='NIT_SILCHAR'""",
    """CREATE SQL SECURITY DEFINER VIEW api_review_history AS
       SELECT h.review_event_id,h.review_id,h.event_type,h.previous_status,
              h.new_status,h.event_at
       FROM review_history h JOIN institutions i ON h.institution_id=i.institution_id
       WHERE i.institution_code='NIT_SILCHAR'""",
)

HISTORY_COLS = (
    "actor_identifier,change_details,event_type,institution_id,new_status,"
    "previous_status,review_id"
)
HASH = "a" * 64
ADMIN = Principal(1, 1, "fixture_admin", "ADMIN", None, 1, b"")
SAMPLE = {
    "expected_revision": 0,
    "source_document_sha256": HASH,
    "verified_against_source": True,
    "evidence_note": "Synthetic fixture evidence; no real student.",
    "subjects": [{"subject_index": 0, "decision": "UNRESOLVED"}],
}
DENIED_CODES = {1142, 1143}


def fixture_names():
    suffix = secrets.token_hex(8)
    schema = "academiq_reviewtest_" + suffix
    user = "aq_reviewtest_" + suffix
    if not re.fullmatch(r"academiq_reviewtest_[0-9a-f]{16}", schema):
        raise RuntimeError("Unsafe fixture name.")
    if not re.fullmatch(r"aq_reviewtest_[0-9a-f]{16}", user):
        raise RuntimeError("Unsafe fixture account.")
    return schema, user


def as_json(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


class Fixture:
    def __init__(self, root, connector):
        self.root = root
        self.connector = connector
        self.schema, self.user = fixture_names()
        self.account = f"'{self.user}'@'127.0.0.1'"
        self.password = "Aa9!" + secrets.token_urlsafe(36)
        self.schema_created = False
        self.user_created = False
        self.phase = "fixture initialization"

    @contextmanager
    def root_cursor(self):
        cursor = self.root.cursor(dictionary=True, buffered=True)
        try:
            yield cursor
        finally:
            cursor.close()

    def execute(self, sql, params=()):
        with self.root_cursor() as cursor:
            cursor.execute(sql, params)
            if cursor.with_rows:
                return cursor.fetchall()
            return []

    def check_schema(self):
        rows = self.execute("SELECT DATABASE() AS db")
        if rows != [{"db": self.schema}] or not self.schema_created:
            raise RuntimeError("Fixture database guard failed.")

    def setup(self):
        # CREATE is deliberately without IF NOT EXISTS. On a collision the
        # test stops rather than reusing/deleting any pre-existing database.
        self.phase = "create temporary database"
        self.execute(f"CREATE DATABASE `{self.schema}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")
        self.schema_created = True
        self.execute(f"USE `{self.schema}`")
        self.check_schema()
        for ddl in TABLE_DDL + EXTRA_DDL:
            object_name = re.search(r"(?:TABLE|VIEW) ([a-z_]+)", ddl)
            self.phase = "create fixture object: " + (object_name.group(1) if object_name else "unknown")
            self.execute(ddl)
        self.phase = "seed fictional records"
        self.seed()
        self.phase = "create restricted fixture account"
        self.execute(f"CREATE USER {self.account} IDENTIFIED BY %s", (self.password,))
        self.user_created = True
        self.phase = "grant fixture permissions"
        self.grant_permissions()
        self.phase = "integration checks"
        print("Isolated MySQL fixture created: PASSED", flush=True)

    def seed(self):
        self.check_schema()
        self.execute("""INSERT INTO institutions(institution_id,institution_code,institution_name)
            VALUES (1,'NIT_SILCHAR','SYNTHETIC TEST ONLY'),
                   (2,'FIXTURE_OTHER','SYNTHETIC OTHER INSTITUTION')""")
        self.execute("""INSERT INTO auth_users
            (auth_user_id,institution_id,username,password_hash,role_code,student_id,is_active,auth_version)
            VALUES (1,1,'fixture_admin','NOT_A_LOGIN_HASH','ADMIN',NULL,1,1),
                   (2,2,'other_fixture_admin','NOT_A_LOGIN_HASH','ADMIN',NULL,1,1)""")
        self.execute("""INSERT INTO source_documents
            (source_document_id,institution_id,sha256,original_filename)
            VALUES (1,1,%s,'SYNTHETIC_ONLY.pdf')""", (HASH,))
        self.execute("""INSERT INTO ingestion_runs
            (ingestion_run_id,institution_id,run_key,manifest_sha256,policy_version,
             run_status,total_records,candidate_count,review_count)
            VALUES (1,1,'SYNTHETIC',%s,'fixture','COMPLETED',3,0,3)""", ("b"*64,))
        summary = {k: {"status": "UNKNOWN", "value": None} for k in ("gp","sgpa","cgpa")}
        for review_id in (1,2,3):
            evidence = {"subjects":[{"subject_code":"FIXTURE101","status":"MASKED",
                                     "grade":None,"grade_point":None}],
                        "summary":summary,"source":{},"validation":{"issues":[]}}
            self.execute("""INSERT INTO source_records
                (source_record_id,institution_id,ingestion_run_id,source_document_id,source_page,
                 source_row,source_kind,disposition,registration_candidate,semester_candidate,
                 validation_status,integration_review_reasons,record_json)
                VALUES (%s,1,1,1,1,%s,'DIGITAL_VALIDATED','REVIEW_REQUIRED',%s,2,
                        'REVIEW_REQUIRED',%s,%s)""",
                (review_id,review_id,f"FICTIONAL-{review_id}",as_json(["MISSING_GRADE"]),as_json(evidence)))
            self.execute("""INSERT INTO review_queue(review_id,institution_id,source_record_id)
                            VALUES (%s,1,%s)""", (review_id,review_id))
            self.execute("""INSERT INTO review_history
                (institution_id,review_id,actor_identifier,event_type,previous_status,new_status,change_details)
                VALUES (1,%s,'fixture','OPENED',NULL,'OPEN',%s)""", (review_id,as_json({})))

    def grant_history(self):
        self.execute(f"GRANT INSERT ({HISTORY_COLS}) ON `{self.schema}`.`review_history` TO {self.account}")

    def revoke_history(self):
        self.execute(f"REVOKE INSERT ({HISTORY_COLS}) ON `{self.schema}`.`review_history` FROM {self.account}")

    def grant_permissions(self):
        for view in ("api_auth_institution","api_review_evidence","api_review_history"):
            self.execute(f"GRANT SELECT ON `{self.schema}`.`{view}` TO {self.account}")
        self.execute(f"""GRANT SELECT (auth_user_id,auth_version,institution_id,is_active,
                       role_code,student_id,username) ON `{self.schema}`.`auth_users`
                       TO {self.account}""")
        self.execute(f"""GRANT SELECT, INSERT (candidate_json,evidence_note,institution_id,
                       review_id,reviewer_auth_user_id,revision_no,source_document_sha256,validation_json)
                       ON `{self.schema}`.`review_corrections` TO {self.account}""")
        self.execute(f"""GRANT SELECT, UPDATE (assigned_to,resolution_note,resolved_at,review_status)
                        ON `{self.schema}`.`review_queue` TO {self.account}""")
        self.grant_history()

    @contextmanager
    def test_transaction(self):
        # The generated account has no privileges on the real application's DB.
        connection = self.connector.connect(
            host="127.0.0.1",port=3306,user=self.user,password=self.password,
            database=self.schema,charset="utf8mb4",autocommit=False,
            connection_timeout=10,raise_on_warnings=True,
            sql_mode="STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION",time_zone="+00:00",
        )
        cursor = None
        try:
            cursor = connection.cursor(dictionary=True,buffered=True)
            cursor.execute("SET SESSION innodb_lock_wait_timeout = 5")
            connection.start_transaction(isolation_level="READ COMMITTED",readonly=False)
            cursor.execute("SELECT DATABASE() AS db,CURRENT_USER() AS account")
            if cursor.fetchall() != [{"db":self.schema,"account":self.user+"@127.0.0.1"}]:
                raise RuntimeError("Wrong fixture database or account.")
            yield connection,cursor
        finally:
            try:
                connection.rollback()
            finally:
                try:
                    if cursor is not None:
                        cursor.close()
                finally:
                    connection.close()

    def save(self, review_id, body=None, principal=ADMIN, barrier=None):
        with self.test_transaction() as (conn,cursor):
            if barrier is not None:
                barrier.wait(timeout=15)
            receipt = stage_draft(cursor,1,review_id,principal,DraftInput.model_validate(body or SAMPLE))
            conn.commit()
            return receipt

    def snapshot(self):
        self.check_schema()
        return {
            "queue":self.execute("SELECT review_id,review_status,assigned_to FROM review_queue ORDER BY review_id"),
            "corrections":self.execute("SELECT review_id,revision_no,candidate_json,validation_json FROM review_corrections ORDER BY review_id,revision_no"),
            "history":self.execute("SELECT review_id,event_type,previous_status,new_status,change_details FROM review_history ORDER BY review_event_id"),
            "evidence":self.execute("SELECT source_record_id,record_json FROM source_records ORDER BY source_record_id"),
            "semester":self.execute("SELECT COUNT(*) AS n FROM semester_results")[0]["n"],
            "subject":self.execute("SELECT COUNT(*) AS n FROM subject_results")[0]["n"],
        }

    def cleanup(self):
        problems = []
        if self.user_created:
            try:
                self.execute(f"DROP USER {self.account}")
                self.user_created = False
            except Exception:
                problems.append("Temporary account: "+self.user)
        if self.schema_created:
            try:
                self.execute(f"DROP DATABASE `{self.schema}`")
                self.schema_created = False
            except Exception:
                problems.append("Temporary database: "+self.schema)
        return problems


def tests(fixture):
    count = 0
    def check(condition, label):
        nonlocal count
        if not condition:
            raise RuntimeError("Assertion failed: "+label)
        count += 1
        print(label+": PASSED",flush=True)

    def reject(action, error):
        try:
            action()
        except error:
            return
        raise RuntimeError("Expected rejection was not raised.")

    before = fixture.snapshot()
    saved = fixture.save(1)
    after = fixture.snapshot()
    check(saved.revision_no == 1 and len(after["corrections"]) == 1
          and len(after["history"]) == len(before["history"])+1
          and after["queue"][0]["review_status"] == "IN_PROGRESS",
          "Real MySQL atomic commit")
    validation = json.loads(after["corrections"][0]["validation_json"])
    candidate = json.loads(after["corrections"][0]["candidate_json"])
    check(validation["eligible_for_approval"] is False
          and candidate["subjects"][0]["grade_point"] is None,
          "Unresolved grades remain unapproved")

    reject(lambda:fixture.save(1),DraftConflict)
    check(fixture.snapshot()==after,"Stale revision leaves database unchanged")
    second = fixture.save(1,{**SAMPLE,"expected_revision":1})
    baseline = fixture.snapshot()
    check(second.revision_no==2 and [x["revision_no"] for x in baseline["corrections"]]==[1,2],
          "Append-only revision history")

    # A real permission error on the last INSERT, after correction and queue
    # statements execute. Re-grant only on the synthetic schema afterwards.
    fixture.revoke_history()
    try:
        try:
            fixture.save(2)
        except fixture.connector.Error as exc:
            if exc.errno not in DENIED_CODES:
                raise
        else:
            raise RuntimeError("Expected audit insert denial.")
        check(fixture.snapshot()==baseline,"Real MySQL rollback after audit INSERT denial")
    finally:
        fixture.grant_history()

    # Wrong institution and missing item cannot produce corrections.
    wrong = Principal(2,2,"other_fixture_admin","ADMIN",None,1,b"")
    reject(lambda:fixture.save(2,principal=wrong),ForbiddenScope)
    reject(lambda:fixture.save(999),ReviewNotFound)
    check(fixture.snapshot()==baseline,"Scoped reviewer and missing-item protections")
    invalid = {**SAMPLE,"subjects":[{"subject_index":0,"decision":"ENROLLED",
                "subject_code":"FIXTURE101","credits":3,"letter_grade":"A","grade_point":"8"}]}
    reject(lambda:fixture.save(2,invalid),DraftUnsafe)
    check(fixture.snapshot()==baseline,"Masked grade correction blocked")

    # Both clients submit revision 0 for the same review through separate
    # real connections; row locking makes one succeed and one stale.
    barrier = Barrier(2)
    def concurrent_attempt():
        try:
            fixture.save(3,barrier=barrier)
            return "SAVED"
        except DraftConflict:
            return "STALE"
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(concurrent_attempt) for _ in range(2)]
        outcomes = sorted(f.result(timeout=40) for f in futures)
    current = fixture.snapshot()
    rows = [c for c in current["corrections"] if c["review_id"]==3]
    check(outcomes==["SAVED","STALE"] and len(rows)==1 and rows[0]["revision_no"]==1,
          "Concurrent same-revision protection")

    # These statements target empty/synthetic tables ONLY; no production
    # permissions are probed, and the transaction is always rolled back.
    for sql,label in (
        ("UPDATE semester_results SET gp=gp WHERE 1=0","Canonical writes denied"),
        ("UPDATE source_records SET record_json=record_json WHERE 1=0","Evidence writes denied"),
        ("SELECT password_hash FROM auth_users WHERE 1=0","Password hash reads denied"),
    ):
        try:
            with fixture.test_transaction() as (_,cursor):
                cursor.execute(sql)
        except fixture.connector.Error as exc:
            if exc.errno not in DENIED_CODES:
                raise
        else:
            raise RuntimeError("Unexpected test account permission.")
        check(True,label)
    final = fixture.snapshot()
    check(final["evidence"]==before["evidence"] and final["semester"]==before["semester"]==0
          and final["subject"]==before["subject"]==0 and len(final["corrections"])==3
          and len(final["history"])==6 and final["queue"][1]["review_status"]=="OPEN",
          "Original evidence and canonical tables unchanged")
    return count


def main():
    parser = argparse.ArgumentParser(description="Real MySQL test using a temporary synthetic fixture.")
    parser.add_argument("--integration-test",action="store_true",required=True)
    parser.parse_args()
    root = fixture = None
    passed = None
    cleanup_problems = []
    failure = None
    try:
        import mysql.connector as connector
        with warnings.catch_warnings():
            warnings.simplefilter("error",GetPassWarning)
            password = getpass("Existing local MySQL ROOT password: ")
        # No default database: root is used for isolated DDL/fixture setup only.
        root = connector.connect(host="127.0.0.1",port=3306,user="root",password=password,
                                 autocommit=True,connection_timeout=10,charset="utf8mb4",
                                 raise_on_warnings=True)
        del password
        fixture = Fixture(root,connector)
        fixture.setup()
        passed = tests(fixture)
    except (Exception,KeyboardInterrupt) as exc:
        failure = type(exc).__name__
        code = getattr(exc,"errno",None)
        if isinstance(code,int):
            failure += f" (MySQL error {code})"
    finally:
        if fixture is not None:
            cleanup_problems = fixture.cleanup()
        if root is not None:
            try:
                root.close()
            except Exception:
                cleanup_problems.append("Root connection cleanup could not be confirmed.")
    if failure or cleanup_problems:
        print("ISOLATED MYSQL TEST STOPPED:",failure or "Cleanup incomplete")
        if failure and fixture is not None:
            print("Test phase:",fixture.phase)
        for problem in cleanup_problems:
            print("Cleanup requires attention:",problem)
        if not cleanup_problems:
            print("Temporary fixture cleanup: COMPLETE")
        print("No operations targeted the live AcademiQ database.")
        return 1
    print(f"\nReal MySQL integration checks: {passed}/{passed} PASSED")
    print("Temporary database and restricted account: REMOVED")
    print("Live draft writes and approval: DISABLED")
    print("No live academic records modified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

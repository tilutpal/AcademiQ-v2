-- AcademiQ v2 | schema version 1 | MySQL 8.0.16 or newer
-- Fresh database only. No DROP, no user passwords, no student data.
-- If academiq_v2 already exists, stop and inspect it instead of overwriting.
CREATE DATABASE academiq_v2
    CHARACTER SET utf8mb4
    COLLATE utf8mb4_0900_ai_ci;
USE academiq_v2;

CREATE TABLE schema_metadata (
    version_no INT UNSIGNED NOT NULL PRIMARY KEY,
    installed_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    description VARCHAR(255) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE institutions (
    institution_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_code VARCHAR(50) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    institution_name VARCHAR(255) NOT NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_institution_code UNIQUE (institution_code),
    CONSTRAINT ck_institution_code CHECK (CHAR_LENGTH(TRIM(institution_code)) > 0)
) ENGINE=InnoDB;

CREATE TABLE source_documents (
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
) ENGINE=InnoDB;

CREATE TABLE ingestion_runs (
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
) ENGINE=InnoDB;

-- Evidence table: includes EVERY assembled record, including held rows.
-- Raw JSON is preserved, never silently edited or promoted to a grade.
-- A new extraction run may retain the same physical source row as a
-- new evidence version; repeated rows within a single run are rejected.
CREATE TABLE source_records (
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
) ENGINE=InnoDB;

-- Canonical identity: registration number is text so leading zeros survive.
-- An uncertain OCR registration must stay in source_records, not students.
CREATE TABLE students (
    student_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    registration_no VARCHAR(64) COLLATE utf8mb4_0900_as_cs NOT NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_student_registration UNIQUE (institution_id, registration_no),
    CONSTRAINT uq_student_scope UNIQUE (institution_id, student_id),
    CONSTRAINT ck_student_registration CHECK (CHAR_LENGTH(TRIM(registration_no)) > 0),
    CONSTRAINT fk_student_institution FOREIGN KEY (institution_id)
        REFERENCES institutions (institution_id)
) ENGINE=InnoDB;

-- Canonical subject code is normalized by the importer. Actual credits
-- are stored with the student subject result, not guessed from a catalog.
CREATE TABLE subjects (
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
) ENGINE=InnoDB;

-- Canonical results only. The importer/review workflow must enforce
-- approval policy; a matching GP/SGPA alone does not prove extraction accuracy.
-- The current policy allows one canonical result per student and semester.
-- A later conflicting/revised source must enter review, never overwrite silently.
CREATE TABLE semester_results (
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
) ENGINE=InnoDB;

-- No fabricated grade, zero default, or confirmed non-enrolment records:
-- only actually extracted and accepted subject results belong here.
CREATE TABLE subject_results (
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
) ENGINE=InnoDB;

-- One review item per uncertain evidence row. The original review
-- reasons remain in source_records.integration_review_reasons.
CREATE TABLE review_queue (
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
) ENGINE=InnoDB;

-- Append-only through the future application permissions and service layer.
-- The actor identifier must come from authenticated reviewer identity.
-- Corrections are retained here rather than modifying original evidence JSON.
CREATE TABLE review_history (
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
) ENGINE=InnoDB;

-- Only institutional metadata is seeded. No student records imported yet.
INSERT INTO institutions (institution_code, institution_name)
VALUES ('NIT_SILCHAR', 'National Institute of Technology Silchar');

-- Written last, only after all schema construction statements succeed.
INSERT INTO schema_metadata (version_no, description)
VALUES (1, 'Initial AcademiQ evidence, canonical results, and review schema');

SELECT 'AcademiQ v2 schema created' AS message;
SHOW TABLES;

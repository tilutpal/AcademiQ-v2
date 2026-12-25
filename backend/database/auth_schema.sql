-- AcademiQ v2 | authentication component schema version 1
-- MySQL 8.0.16+. Run once as the local database administrator.
-- Additive only: no drops, no academic-table modifications, no seeded passwords.
-- MySQL DDL commits individual statements; inspect any error before retrying.
USE academiq_v2;

CREATE TABLE auth_schema_metadata (
    version_no INT UNSIGNED NOT NULL PRIMARY KEY,
    installed_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    description VARCHAR(255) NOT NULL
) ENGINE=InnoDB;

-- App identities are separate from MySQL service accounts.
-- Only a verified, institution-provisioned student gets a student_id mapping.
-- Multiple administrators are allowed; each student can have one app identity.
CREATE TABLE auth_users (
    auth_user_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    institution_id BIGINT UNSIGNED NOT NULL,
    username VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    password_hash VARCHAR(255) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    role_code ENUM('ADMIN','STUDENT') NOT NULL,
    student_id BIGINT UNSIGNED NULL,
    is_active TINYINT UNSIGNED NOT NULL DEFAULT 1,
    auth_version INT UNSIGNED NOT NULL DEFAULT 1,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT uq_auth_username UNIQUE (institution_id, username),
    CONSTRAINT uq_auth_student UNIQUE (institution_id, student_id),
    CONSTRAINT fk_auth_institution FOREIGN KEY (institution_id)
        REFERENCES institutions (institution_id),
    CONSTRAINT fk_auth_student FOREIGN KEY (institution_id, student_id)
        REFERENCES students (institution_id, student_id),
    CONSTRAINT ck_auth_username CHECK (
        CHAR_LENGTH(username) BETWEEN 3 AND 64
        AND username = LOWER(username) AND username = TRIM(username)
    ),
    CONSTRAINT ck_auth_hash CHECK (
        LEFT(password_hash, 10) = '$argon2id$'
    ),
    CONSTRAINT ck_auth_role_mapping CHECK (
        (role_code = 'ADMIN' AND student_id IS NULL)
        OR (role_code = 'STUDENT' AND student_id IS NOT NULL)
    ),
    CONSTRAINT ck_auth_user_active CHECK (is_active IN (0,1)),
    CONSTRAINT ck_auth_version CHECK (auth_version > 0)
) ENGINE=InnoDB;

-- Store only SHA-256 digests of cryptographically random session tokens.
-- SHA-256 is for these high-entropy tokens, not for human passwords.
-- Increment auth_users.auth_version on password reset/privilege changes so
-- previously issued sessions are invalidated by application verification.
-- Application code will always use a UTC connection and verify expiry,
-- revocation, account activation, institution scope and auth_version.
CREATE TABLE auth_sessions (
    auth_session_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    auth_user_id BIGINT UNSIGNED NOT NULL,
    token_sha256 BINARY(32) NOT NULL,
    auth_version INT UNSIGNED NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    expires_at DATETIME(6) NOT NULL,
    revoked_at DATETIME(6) NULL,
    CONSTRAINT uq_auth_session_token UNIQUE (token_sha256),
    CONSTRAINT fk_auth_session_user FOREIGN KEY (auth_user_id)
        REFERENCES auth_users (auth_user_id),
    CONSTRAINT ck_auth_session_version CHECK (auth_version > 0),
    CONSTRAINT ck_auth_session_expiry CHECK (expires_at > created_at),
    CONSTRAINT ck_auth_session_revocation CHECK (
        revoked_at IS NULL OR revoked_at >= created_at
    ),
    INDEX idx_auth_session_user (auth_user_id, revoked_at),
    INDEX idx_auth_session_expiry (expires_at)
) ENGINE=InnoDB;

-- Separate version marker preserves the original core schema v1 contract.
INSERT INTO auth_schema_metadata (version_no, description)
VALUES (1, 'Institution-scoped user identities and revocable opaque sessions');

SELECT version_no AS auth_schema_version FROM auth_schema_metadata;
SELECT COUNT(*) AS auth_users FROM auth_users;
SELECT COUNT(*) AS auth_sessions FROM auth_sessions;

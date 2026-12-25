"""AcademiQ v2: local operator-only student account provisioning.

Default invocation is a read-only readiness check. --create requires verified
institutional authorization and a participating student. No public signup.
Never use a registration number alone as proof of identity.
"""
from __future__ import annotations

import argparse
from getpass import getpass, GetPassWarning
import re
import sys
import warnings

INSTITUTION = "NIT_SILCHAR"


class ProvisionStopped(Exception):
    """Safe operator diagnostic, without identifiers, passwords, or hashes."""


def require(condition, message):
    if not condition:
        raise ProvisionStopped(message)


def rows(cursor, sql, params=()):
    cursor.execute(sql, params)
    return cursor.fetchall()


def scalar(cursor, sql, params=()):
    found = rows(cursor, sql, params)
    require(len(found) == 1 and len(found[0]) == 1, "Unexpected database response.")
    return found[0][0]


def prompt_secret(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        return getpass(prompt)


def validate_username(value):
    normalized = value.strip().lower()
    require(re.fullmatch(r"[a-z0-9_.-]{3,64}", normalized) is not None,
            "Username must be 3-64 ASCII letters, digits, dots, underscores or hyphens.")
    return normalized


def validate_registration(value):
    require(re.fullmatch(r"[A-Za-z0-9._-]{3,64}", value) is not None,
            "Enter a complete registration number using ASCII letters, digits, dots, underscores or hyphens.")
    return value


def validate_hash(password_hash):
    require(isinstance(password_hash, str) and password_hash.isascii()
            and password_hash.startswith("$argon2id$") and len(password_hash) <= 255,
            "Expected an Argon2id password hash.")


def institution_id(cursor, *, lock=False):
    metadata = rows(cursor, "SELECT DATABASE(), CURRENT_USER()")
    require(len(metadata) == 1 and metadata[0][0] == "academiq_v2"
            and metadata[0][1].split("@", 1)[0] == "root",
            "This local operator command requires the existing MySQL root account.")
    require(rows(cursor, "SELECT version_no FROM auth_schema_metadata") == [(1,)],
            "Expected authentication schema version 1.")
    sql = "SELECT institution_id FROM institutions WHERE institution_code = %s"
    if lock:
        sql += " FOR UPDATE"
    key = scalar(cursor, sql, (INSTITUTION,))
    require(type(key) is int and key > 0, "Invalid institution scope.")
    admins = scalar(cursor, """SELECT COUNT(*) FROM auth_users
                    WHERE institution_id = %s AND role_code = 'ADMIN' AND is_active = 1""",
                    (key,))
    require(admins > 0, "No active application administrator.")
    return key


def readiness(connection):
    """Counts only; no user identities, grades or password hashes leave MySQL."""
    connection.start_transaction(isolation_level="REPEATABLE READ", readonly=True)
    cursor = connection.cursor()
    try:
        key = institution_id(cursor)
        total = scalar(cursor, "SELECT COUNT(*) FROM api_student_directory")
        accounts = scalar(cursor, """SELECT COUNT(*) FROM auth_users
                          WHERE institution_id = %s AND role_code = 'STUDENT'""", (key,))
        active = scalar(cursor, """SELECT COUNT(*) FROM auth_users
                        WHERE institution_id = %s AND role_code = 'STUDENT' AND is_active = 1""",
                        (key,))
        require(active <= accounts, "Student account counts do not reconcile.")
        return total, accounts, active
    finally:
        cursor.close()


def provision_student(connection, registration, username, password_hash):
    """Create exactly one mapped STUDENT identity; caller controls commit."""
    validate_registration(registration)
    require(validate_username(username) == username, "Username is not normalized.")
    validate_hash(password_hash)
    connection.start_transaction(isolation_level="SERIALIZABLE", readonly=False)
    cursor = connection.cursor()
    try:
        key = institution_id(cursor, lock=True)
        matches = rows(cursor, """SELECT student_id, registration_no FROM students
                       WHERE institution_id = %s AND registration_no = %s FOR UPDATE""",
                       (key, registration))
        require(len(matches) == 1 and matches[0][1] == registration,
                "No exact, institution-scoped student match.")
        student_id = matches[0][0]
        require(type(student_id) is int and student_id > 0, "Invalid student identity.")
        count = scalar(cursor, """SELECT COUNT(*) FROM semester_results
                        WHERE institution_id = %s AND student_id = %s""", (key, student_id))
        require(count > 0, "This student has no accepted results yet.")
        conflicts = rows(cursor, """SELECT auth_user_id FROM auth_users
                         WHERE institution_id = %s AND (username = %s OR student_id = %s)
                         FOR UPDATE""", (key, username, student_id))
        require(not conflicts, "Username or student mapping already exists; no replacement allowed.")
        cursor.execute("""INSERT INTO auth_users
                       (institution_id, username, password_hash, role_code, student_id,
                        is_active, auth_version)
                       VALUES (%s, %s, %s, 'STUDENT', %s, 1, 1)""",
                       (key, username, password_hash, student_id))
        require(cursor.rowcount == 1 and cursor.lastrowid is not None,
                "Expected exactly one new account.")
        created = rows(cursor, """SELECT institution_id, username, password_hash,
                       role_code, student_id, is_active, auth_version
                       FROM auth_users WHERE auth_user_id = %s""", (cursor.lastrowid,))
        require(created == [(key, username, password_hash, "STUDENT", student_id, 1, 1)],
                "Student account verification failed.")
        return count
    finally:
        cursor.close()


def open_local_root(password):
    import mysql.connector
    return mysql.connector.connect(
        user="root", password=password, host="127.0.0.1", port=3306,
        database="academiq_v2", charset="utf8mb4", autocommit=False,
        connection_timeout=10, raise_on_warnings=True,
        sql_mode="STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION",
        time_zone="+00:00",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--create", action="store_true",
                        help="Create one approved, participating student's account.")
    args = parser.parse_args()
    connection = None
    committing = committed = False
    try:
        if args.create:
            print("Operator-only account creation. Verify the student's identity and authorization first.")
            print("The participating student must choose and privately enter their own password.")
            require(input("Type VERIFIED only if identity and authorization are confirmed: ")
                    .strip() == "VERIFIED", "Authorization not confirmed.")
            registration = validate_registration(input("Verified student's registration number: ").strip())
            username = validate_username(input("Choose an application username: "))
            password = prompt_secret("Student's new application password: ")
            confirmation = prompt_secret("Repeat student's application password: ")
            require(password == confirmation and 15 <= len(password) <= 128 and bool(password.strip()),
                    "Passwords must match and contain 15-128 characters.")
            root_password = prompt_secret("Existing MySQL ROOT password: ")
            require(bool(root_password) and root_password != password,
                    "Use distinct application and database credentials.")
            from pwdlib import PasswordHash
            hasher = PasswordHash.recommended()
            password_hash = hasher.hash(password)
            validate_hash(password_hash)
            require(hasher.verify(password, password_hash), "Password hash self-check failed.")
            del password, confirmation
        else:
            root_password = prompt_secret("Existing MySQL ROOT password: ")
            require(bool(root_password), "MySQL root password is required.")
        connection = open_local_root(root_password)
        del root_password
        if not args.create:
            total, accounts, active = readiness(connection)
            connection.rollback()
            print("\nSTUDENT ACCOUNT PROVISIONING READY")
            print("Institution:", INSTITUTION)
            print("Students with accepted results:", total)
            print("Existing student accounts:", accounts)
            print("Active student accounts:", active)
            print("Read-only check: PASSED")
            print("No accounts created. No academic records modified.")
            return 0
        accepted = provision_student(connection, registration, username, password_hash)
        committing = True
        connection.commit()
        committed = True
        print("\nSTUDENT ACCOUNT CREATED")
        print("Institution:", INSTITUTION)
        print("Role: STUDENT")
        print("Verified student mapping: PASSED")
        print("Accepted semesters:", accepted)
        print("No academic records modified. No default sessions created.")
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        if isinstance(exc, ProvisionStopped):
            message = str(exc)
        else:
            errno = getattr(exc, "errno", None)
            message = type(exc).__name__ + (f" (MySQL error {errno})" if type(errno) is int else "")
        print("PROVISIONING STOPPED:", message, file=sys.stderr)
        if committing and not committed:
            print("Commit outcome unknown. Inspect account inventory before retrying.", file=sys.stderr)
        elif not committed:
            print("No commit requested by this attempt.", file=sys.stderr)
        return 1
    finally:
        if connection is not None:
            try:
                if not committed:
                    connection.rollback()
            except Exception:
                print("Rollback acknowledgement unavailable.", file=sys.stderr)
            finally:
                try:
                    connection.close()
                except Exception:
                    pass


if __name__ == "__main__":
    raise SystemExit(main())

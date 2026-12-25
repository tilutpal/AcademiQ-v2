"""Create the first local NIT Silchar application administrator.

One-time operator-only command, not part of the API process.
Uses the administrator's local MySQL root login solely for provisioning.
No default secrets, no public account registration, no grade-table writes.
"""
from __future__ import annotations

import argparse
from getpass import getpass, GetPassWarning
import re
import sys
import warnings


class BootstrapStopped(Exception):
    """Operator-safe diagnostic, containing no credentials or hashes."""


def require(ok, message):
    if not ok:
        raise BootstrapStopped(message)


def secure_prompt(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        return getpass(prompt)


def normalized_username(value):
    username = value.strip().lower()
    require(re.fullmatch(r"[a-z0-9_.-]{3,64}", username) is not None,
            "Username must contain 3-64 lowercase ASCII letters, digits, dots, underscores or hyphens.")
    return username


def validate_password(password, confirmation):
    require(password == confirmation, "Application passwords do not match.")
    require(15 <= len(password) <= 128 and bool(password.strip()),
            "Choose a unique application password or passphrase of 15-128 characters.")


def rows(cursor, sql, params=()):
    cursor.execute(sql, params)
    return cursor.fetchall()


def scalar(cursor, sql, params=()):
    found = rows(cursor, sql, params)
    require(len(found) == 1 and len(found[0]) == 1, "Unexpected database response.")
    return found[0][0]


def provision_admin(connection, username, password_hash):
    """Insert exactly one initial admin; caller must commit or roll back."""
    require(normalized_username(username) == username, "Username is not normalized.")
    require(isinstance(password_hash, str) and password_hash.isascii()
            and password_hash.startswith("$argon2id$") and len(password_hash) <= 255,
            "Expected an Argon2id password hash.")
    connection.start_transaction(isolation_level="SERIALIZABLE", readonly=False)
    cursor = connection.cursor()
    try:
        metadata = rows(cursor, "SELECT DATABASE(), CURRENT_USER()")
        require(len(metadata) == 1 and metadata[0][0] == "academiq_v2"
                and metadata[0][1].split("@", 1)[0] == "root",
                "This one-time provisioning command requires local database administration.")
        require(rows(cursor, "SELECT version_no FROM auth_schema_metadata") == [(1,)],
                "Expected authentication schema version 1.")
        # Serialize simultaneous bootstrap attempts for this institution.
        institution = scalar(cursor, """SELECT institution_id FROM institutions
                              WHERE institution_code = %s FOR UPDATE""", ("NIT_SILCHAR",))
        admin_count = scalar(cursor, """SELECT COUNT(*) FROM auth_users
                                WHERE institution_id = %s AND role_code = 'ADMIN'""",
                             (institution,))
        require(admin_count == 0,
                "An administrator already exists. Bootstrap will not create or replace another.")
        require(scalar(cursor, """SELECT COUNT(*) FROM auth_users
                             WHERE institution_id = %s AND username = %s""",
                       (institution, username)) == 0,
                "This username already exists.")
        cursor.execute("""INSERT INTO auth_users
                       (institution_id, username, password_hash, role_code, student_id,
                        is_active, auth_version)
                       VALUES (%s, %s, %s, 'ADMIN', NULL, 1, 1)""",
                       (institution, username, password_hash))
        require(cursor.rowcount == 1 and cursor.lastrowid is not None,
                "Expected exactly one administrator to be created.")
        admin_id = cursor.lastrowid
        created = rows(cursor, """SELECT institution_id, username, password_hash,
                                        role_code, student_id, is_active, auth_version
                                 FROM auth_users WHERE auth_user_id = %s""", (admin_id,))
        require(created == [(institution, username, password_hash, "ADMIN", None, 1, 1)],
                "Administrator record did not pass verification.")
        require(scalar(cursor, """SELECT COUNT(*) FROM auth_users
                             WHERE institution_id = %s AND role_code = 'ADMIN'""",
                       (institution,)) == 1, "Administrator inventory mismatch.")
        return admin_id
    finally:
        cursor.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", required=True)
    args = parser.parse_args()
    connection = None
    committed = False
    committing = False
    try:
        username = normalized_username(args.username)
        from pwdlib import PasswordHash
        import mysql.connector

        print("One-time application administrator setup.")
        print("Application username:", username)
        print("Choose a new password distinct from all database passwords.")
        password = secure_prompt("New APPLICATION admin password: ")
        confirmation = secure_prompt("Repeat APPLICATION admin password: ")
        validate_password(password, confirmation)
        root_password = secure_prompt("Existing MySQL ROOT password: ")
        require(bool(root_password), "A MySQL root password is required.")
        require(password != root_password, "Application and MySQL root passwords must be different.")

        hasher = PasswordHash.recommended()
        password_hash = hasher.hash(password)
        require(hasher.verify(password, password_hash), "Password hash self-check failed.")
        # No password or hash is printed or supplied on the command line.
        del password, confirmation

        connection = mysql.connector.connect(
            user="root", password=root_password, host="127.0.0.1", port=3306,
            database="academiq_v2", charset="utf8mb4", autocommit=False,
            connection_timeout=10, raise_on_warnings=True,
            sql_mode="STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION",
            time_zone="+00:00",
        )
        del root_password
        provision_admin(connection, username, password_hash)
        committing = True
        connection.commit()
        committed = True
        print("\nAPPLICATION ADMIN CREATED")
        print("Institution: NIT_SILCHAR")
        print("Username:", username)
        print("Role: ADMIN")
        print("Password hash verification: PASSED")
        print("Default sessions created: 0")
        print("No academic records modified.")
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        if isinstance(exc, BootstrapStopped):
            message = str(exc)
        else:
            errno = getattr(exc, "errno", None)
            message = type(exc).__name__ + (f" (MySQL error {errno})" if type(errno) is int else "")
        print("BOOTSTRAP STOPPED:", message, file=sys.stderr)
        if committing and not committed:
            print("Commit outcome not confirmed. Inspect the admin count before retrying.", file=sys.stderr)
        elif not committed:
            print("No commit requested by this attempt.", file=sys.stderr)
        return 1
    finally:
        if connection is not None:
            try:
                if not committed:
                    connection.rollback()
            except Exception:
                print("Rollback acknowledgement unavailable. Inspect the admin count.", file=sys.stderr)
            finally:
                try:
                    connection.close()
                except Exception:
                    pass


if __name__ == "__main__":
    raise SystemExit(main())

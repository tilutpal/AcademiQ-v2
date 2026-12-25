"""Local MySQL connections for AcademiQ v2.

No credentials are stored in source code. CLI tools may request a password
interactively; future services can obtain it from a protected environment.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from getpass import getpass
import os
import sys


EXPECTED_TABLES = {
    "schema_metadata", "institutions", "source_documents",
    "ingestion_runs", "source_records", "students", "subjects",
    "semester_results", "subject_results", "review_queue", "review_history",
}


@dataclass(frozen=True)
class DatabaseConfig:
    password: str = field(repr=False)
    host: str = "127.0.0.1"
    port: int = 3306
    user: str = "academiq_ingest"
    database: str = "academiq_v2"

    def __post_init__(self):
        if self.host != "127.0.0.1":
            raise ValueError("This development connection must use 127.0.0.1.")
        if not 1 <= self.port <= 65535:
            raise ValueError("Invalid MySQL port.")
        if not self.user.strip() or self.user.strip().lower() == "root":
            raise ValueError("Use a dedicated restricted database account, not root.")
        if self.database != "academiq_v2":
            raise ValueError("Connection must target academiq_v2.")
        if not self.password:
            raise ValueError("A database password is required.")


def load_config(*, prompt: bool = False) -> DatabaseConfig:
    password = os.environ.get("ACADEMIQ_DB_PASSWORD")
    if not password and prompt:
        password = getpass("AcademiQ database password: ")
    if not password:
        raise ValueError("Set ACADEMIQ_DB_PASSWORD securely or enable a local prompt.")

    return DatabaseConfig(
        password=password,
        host=os.environ.get("ACADEMIQ_DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("ACADEMIQ_DB_PORT", "3306")),
        user=os.environ.get("ACADEMIQ_DB_USER", "academiq_ingest"),
        database=os.environ.get("ACADEMIQ_DB_NAME", "academiq_v2"),
    )


def connect(config: DatabaseConfig | None = None):
    """Open a connection with autocommit disabled. Caller owns the transaction."""
    try:
        import mysql.connector
    except ImportError as exc:
        raise RuntimeError(
            "Install mysql-connector-python in the AcademiQ virtual environment."
        ) from exc

    cfg = config or load_config()
    return mysql.connector.connect(
        host=cfg.host,
        port=cfg.port,
        user=cfg.user,
        password=cfg.password,
        database=cfg.database,
        charset="utf8mb4",
        autocommit=False,
        connection_timeout=10,
        raise_on_warnings=True,
        sql_mode="STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION",
        time_zone="+00:00",
    )


def verify_connection(config: DatabaseConfig) -> None:
    """Read-only connection and schema verification; no record data is printed."""
    connection = connect(config)
    try:
        cursor = connection.cursor()
        try:
            cursor.execute("SELECT VERSION(), DATABASE(), CURRENT_USER()")
            server, database, account = cursor.fetchone()

            if database != config.database:
                raise RuntimeError("Connected to the wrong database.")
            if account.split("@", 1)[0] != config.user:
                raise RuntimeError("Authenticated account does not match configuration.")

            cursor.execute(
                "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
                "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'",
                (config.database,),
            )
            actual_tables = {row[0] for row in cursor.fetchall()}
            missing = EXPECTED_TABLES - actual_tables
            if missing:
                raise RuntimeError("Missing required tables: " + ", ".join(sorted(missing)))

            cursor.execute("SELECT version_no FROM schema_metadata ORDER BY version_no")
            versions = [row[0] for row in cursor.fetchall()]
            if versions != [1]:
                raise RuntimeError("Expected database schema version 1.")

            cursor.execute(
                "SELECT institution_name FROM institutions WHERE institution_code = %s",
                ("NIT_SILCHAR",),
            )
            institution = cursor.fetchone()
            if institution is None:
                raise RuntimeError("Missing NIT Silchar institution metadata.")

            counts = {}
            for table in ("source_records", "semester_results", "review_queue"):
                # Names are fixed constants, not untrusted input.
                cursor.execute(f"SELECT COUNT(*) FROM {table}")
                counts[table] = cursor.fetchone()[0]

            print("\nDATABASE CONNECTION VERIFIED")
            print("Server version:", server)
            print("Database:", database)
            print("Authenticated account:", account)
            print("Required tables:", len(EXPECTED_TABLES))
            print("Schema version:", versions[0])
            print("Institution:", institution[0])
            for table, count in counts.items():
                print(f"{table}: {count}")
            print("Read-only check: PASSED")
        finally:
            cursor.close()
    finally:
        try:
            connection.rollback()
        finally:
            connection.close()


def main() -> int:
    config = None
    try:
        config = load_config(prompt=True)
        verify_connection(config)
        return 0
    except Exception as exc:
        message = str(exc)
        if config is not None and config.password:
            message = message.replace(config.password, "<redacted>")
        print("Connection check failed:", message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

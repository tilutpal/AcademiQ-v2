"""AcademiQ v2 local dashboard API.

Start from the project root: python -m backend.api.main
Only the restricted API-view account is supported. Authenticated, scoped
student reads and scoped administrator correction drafts are supported.
Draft writes and PDF staging default to disabled; approval is not exposed.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from getpass import getpass, GetPassWarning
import logging
import os
import sys
from typing import Literal
import warnings

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field
import uvicorn

from backend.database.connection import DatabaseConfig, connect
from backend.api.auth import AuthService, Principal, auth_config, mount_auth_routes
from backend.api.student_results import mount_student_routes, verify_student_views
from backend.api.reviews import mount_review_routes, verify_review_views
from backend.api.review_drafts import (mount_draft_routes, review_config, verify_draft_startup)
from backend.api.upload_stage import mount_upload_routes
from backend.api.upload_extract import mount_extraction_routes
from backend.api.upload_scan import mount_scan_routes
from backend.api.upload_scan_body import mount_scan_body_routes
from backend.api.upload_preflight import mount_preflight_routes
from backend.api.upload_collisions import mount_collision_routes
from backend.api.upload_sandbox import mount_sandbox_routes
from backend.database.import_sandbox import SandboxConfig, sandbox_config, verify_sandbox

logger = logging.getLogger("academiq.api")
ACCOUNT = "academiq_api"
INSTITUTION = "NIT_SILCHAR"

OVERVIEW_SQL = """
SELECT institution_code, institution_name, students, subjects,
       semester_results, subject_results, source_documents,
       source_records, pending_reviews
FROM api_overview
WHERE institution_code = %s
"""
SEMESTERS_SQL = """
SELECT semester_no, accepted_results
FROM api_semester_overview
ORDER BY semester_no
"""


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    database: Literal["reachable"] = "reachable"


class OverviewResponse(BaseModel):
    institution_code: str
    institution_name: str
    students: int = Field(ge=0)
    subjects: int = Field(ge=0)
    semester_results: int = Field(ge=0)
    subject_results: int = Field(ge=0)
    source_documents: int = Field(ge=0)
    source_records: int = Field(ge=0)
    pending_reviews: int = Field(ge=0)


class SemesterCount(BaseModel):
    semester_no: int = Field(gt=0)
    accepted_results: int = Field(ge=0)


class SemestersResponse(BaseModel):
    institution_code: Literal["NIT_SILCHAR"] = "NIT_SILCHAR"
    scope: Literal["accepted_results_only"] = "accepted_results_only"
    semesters: list[SemesterCount]
    total_accepted_results: int = Field(ge=0)


def api_config(*, prompt: bool = False) -> DatabaseConfig:
    """Separate credentials: never reuse the ingestion-account environment."""
    password = os.environ.get("ACADEMIQ_API_DB_PASSWORD")
    if not password and prompt:
        # Do not fall back to visible password entry in a noninteractive shell.
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("AcademiQ API database password: ")
    if not password:
        raise RuntimeError("An API database password is required.")
    return DatabaseConfig(password=password, user=ACCOUNT,
                          host="127.0.0.1", database="academiq_v2", port=3306)


def safe_error(exc: Exception) -> str:
    code = getattr(exc, "errno", None)
    return type(exc).__name__ + (f" (MySQL error {code})" if type(code) is int else "")


@contextmanager
def read_cursor(config: DatabaseConfig):
    if config.user != ACCOUNT:
        raise RuntimeError("The dashboard API requires academiq_api.")
    conn = connect(config)
    cursor = None
    try:
        conn.start_transaction(isolation_level="REPEATABLE READ", readonly=True)
        cursor = conn.cursor(dictionary=True)
        yield cursor
    finally:
        try:
            if cursor is not None:
                cursor.close()
        finally:
            try:
                conn.rollback()
            finally:
                conn.close()


def select_overview(cursor) -> OverviewResponse:
    cursor.execute(OVERVIEW_SQL, (INSTITUTION,))
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise RuntimeError("Expected exactly one institution overview.")
    data = OverviewResponse.model_validate(rows[0])
    if data.institution_code != INSTITUTION:
        raise RuntimeError("Unexpected institution.")
    if data.semester_results > data.source_records or data.pending_reviews > data.source_records:
        raise RuntimeError("Unexpected aggregate counts.")
    return data


def select_semesters(cursor) -> SemestersResponse:
    cursor.execute(SEMESTERS_SQL)
    semesters = [SemesterCount.model_validate(row) for row in cursor.fetchall()]
    if len({r.semester_no for r in semesters}) != len(semesters):
        raise RuntimeError("Repeated semester in dashboard view.")
    return SemestersResponse(semesters=semesters,
                             total_accepted_results=sum(r.accepted_results for r in semesters))


def verify_startup(config: DatabaseConfig) -> tuple[OverviewResponse, SemestersResponse]:
    """Check account, both views and record reconciliation before serving."""
    with read_cursor(config) as cursor:
        cursor.execute("SELECT DATABASE() AS db_name, CURRENT_USER() AS account")
        metadata = cursor.fetchone()
        if (metadata is None or metadata["db_name"] != config.database
                or metadata["account"].split("@", 1)[0] != ACCOUNT):
            raise RuntimeError("Unexpected database or authenticated account.")
        overview = select_overview(cursor)
        semesters = select_semesters(cursor)
        if semesters.total_accepted_results != overview.semester_results:
            raise RuntimeError("Semester counts do not reconcile.")
        verify_student_views(cursor, overview)
        verify_review_views(cursor, overview.pending_reviews)
        return overview, semesters


def create_app(config: DatabaseConfig, auth_service: AuthService,
               draft_config: DatabaseConfig | None = None, *,
               draft_writes_enabled: bool = False,
               upload_staging_enabled: bool = False,
               upload_extraction_enabled: bool = False,
               scan_headers_enabled: bool = False,
               scan_body_enabled: bool = False,
               upload_preflight_enabled: bool = False,
               upload_collisions_enabled: bool = False,
               import_demo_config: SandboxConfig | None = None) -> FastAPI:
    """Build the local authenticated application without reading secrets on import."""
    if config.user != ACCOUNT:
        raise ValueError("Only academiq_api may serve the dashboard.")
    app = FastAPI(
        title="AcademiQ v2",
        version="0.13.0",
        description="Local, authenticated NIT Silchar dashboard, student-results correction-draft and PDF staging API. "
                    "Only accepted academic results are counted in semester and subject totals.",
        redoc_url=None,
        debug=False,
    )
    # Keep the prototype local. Do not add open CORS or public binding.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def prevent_cache(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        # Validation errors must never echo a supplied password or token.
        return JSONResponse(status_code=422, content={"detail": "Invalid request."})

    require_principal, require_admin = mount_auth_routes(app, auth_service)
    mount_student_routes(app, lambda: read_cursor(config), require_principal,
                         require_admin, auth_service.institution_id)
    mount_review_routes(app, lambda: read_cursor(config), require_admin,
                        auth_service.institution_id)
    if draft_config is not None:
        mount_draft_routes(app, draft_config, require_admin, auth_service.institution_id,
                           writes_enabled=draft_writes_enabled)

    mount_upload_routes(app, require_admin, auth_service.institution_id,
                        enabled=upload_staging_enabled, extraction_enabled=upload_staging_enabled and upload_extraction_enabled,
                        scan_headers_enabled=upload_staging_enabled and upload_extraction_enabled and scan_headers_enabled,
                        scan_body_enabled=upload_staging_enabled and upload_extraction_enabled and scan_headers_enabled and scan_body_enabled,
                        preflight_enabled=upload_staging_enabled and upload_extraction_enabled and upload_preflight_enabled,
                        collisions_enabled=upload_staging_enabled and upload_extraction_enabled and upload_preflight_enabled and upload_collisions_enabled,
                        sandbox_enabled=upload_staging_enabled and upload_extraction_enabled and upload_preflight_enabled and import_demo_config is not None)
    mount_extraction_routes(app, require_admin, auth_service.institution_id,
                            enabled=upload_staging_enabled and upload_extraction_enabled)

    mount_scan_routes(app, require_admin, auth_service.institution_id,
                      enabled=upload_staging_enabled and upload_extraction_enabled and scan_headers_enabled)

    mount_scan_body_routes(app, require_admin, auth_service.institution_id,
                           enabled=upload_staging_enabled and upload_extraction_enabled and scan_headers_enabled and scan_body_enabled)

    mount_preflight_routes(app, lambda: read_cursor(config), require_admin, auth_service.institution_id,
                           enabled=upload_staging_enabled and upload_extraction_enabled and upload_preflight_enabled)

    mount_collision_routes(app, lambda: read_cursor(config), require_admin, auth_service.institution_id,
                           enabled=upload_staging_enabled and upload_extraction_enabled and upload_preflight_enabled and upload_collisions_enabled)

    mount_sandbox_routes(app, require_admin, auth_service.institution_id,
                         config=import_demo_config if upload_staging_enabled and upload_extraction_enabled and upload_preflight_enabled else None)

    def unavailable(exc: Exception):
        # Neither SQL exception contents nor credentials enter API responses.
        logger.warning("Dashboard data unavailable: %s", safe_error(exc))
        return HTTPException(status_code=503, detail="Dashboard data unavailable.")

    @app.get("/health", response_model=HealthResponse, tags=["Health"])
    def health() -> HealthResponse:
        try:
            with read_cursor(config) as cursor:
                cursor.execute("SELECT institution_code FROM api_overview WHERE institution_code = %s",
                               (INSTITUTION,))
                rows = cursor.fetchall()
                if len(rows) != 1 or rows[0]["institution_code"] != INSTITUTION:
                    raise RuntimeError("Overview view unavailable.")
            return HealthResponse()
        except Exception as exc:
            raise unavailable(exc) from None

    @app.get("/api/v1/overview", response_model=OverviewResponse, tags=["Dashboard"])
    def overview(principal: Principal = Depends(require_principal)) -> OverviewResponse:
        try:
            with read_cursor(config) as cursor:
                return select_overview(cursor)
        except Exception as exc:
            raise unavailable(exc) from None

    @app.get("/api/v1/semesters", response_model=SemestersResponse, tags=["Dashboard"])
    def semester_overview(principal: Principal = Depends(require_principal)) -> SemestersResponse:
        try:
            with read_cursor(config) as cursor:
                return select_semesters(cursor)
        except Exception as exc:
            raise unavailable(exc) from None

    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="Local AcademiQ development API")
    parser.add_argument("--enable-review-draft-writes", action="store_true",
                        help="Enable draft saving only for authorized reviews; never enables approval.")
    parser.add_argument("--enable-upload-staging", action="store_true",
                        help="Enable administrator-only local PDF staging; never extracts or imports grades.")
    parser.add_argument("--enable-upload-extraction", action="store_true",
                        help="Enable staged digital extraction and classification; never imports results.")
    parser.add_argument("--enable-scan-headers", action="store_true",
                        help="Enable image-only scanned header analysis; never reads body grades or imports.")
    parser.add_argument("--enable-scan-body", action="store_true",
                        help="Enable explicitly confirmed scanned body OCR; staging only.")
    parser.add_argument("--enable-upload-preflight", action="store_true",
                        help="Read-only comparison against accepted academic views.")
    parser.add_argument("--enable-upload-collisions", action="store_true",
                        help="Read-only checks of pending review evidence and retained extraction runs.")
    parser.add_argument("--enable-import-demo", action="store_true", help="Enable isolated synthetic-only MySQL import demo.")
    args = parser.parse_args()
    if args.enable_import_demo and not (args.enable_upload_staging and args.enable_upload_extraction and args.enable_upload_preflight):
        parser.error("--enable-import-demo requires upload staging, extraction and preflight")
    if args.enable_upload_collisions and not (args.enable_upload_staging and args.enable_upload_extraction and args.enable_upload_preflight):
        parser.error("--enable-upload-collisions requires upload staging, extraction and preflight")
    if args.enable_upload_preflight and not (args.enable_upload_staging and args.enable_upload_extraction):
        parser.error("--enable-upload-preflight requires upload staging and extraction")
    if args.enable_scan_body and not (args.enable_scan_headers and args.enable_upload_staging and args.enable_upload_extraction):
        parser.error("--enable-scan-body requires upload staging, extraction and scan headers")
    if args.enable_scan_headers and not (args.enable_upload_staging and args.enable_upload_extraction):
        parser.error("--enable-scan-headers requires both upload staging and extraction")
    if args.enable_upload_extraction and not args.enable_upload_staging:
        parser.error("--enable-upload-extraction requires --enable-upload-staging")
    try:
        config = api_config(prompt=True)
        overview, semesters = verify_startup(config)
        auth_service = AuthService(auth_config(prompt=True))
        draft_config = review_config(prompt=True)
        verify_draft_startup(draft_config, auth_service.institution_id, overview.pending_reviews)
        import_demo = sandbox_config(prompt=True) if args.enable_import_demo else None
        if import_demo is not None:
            verify_sandbox(import_demo)
        print("\nACADEMIQ API DATABASE VERIFIED", flush=True)
        print("Database account:", ACCOUNT, flush=True)
        print("Accepted semester results:", overview.semester_results, flush=True)
        print("Semester count reconciliation:", semesters.total_accepted_results, flush=True)
        print("Pending reviews:", overview.pending_reviews, flush=True)
        print("Student result views: VERIFIED", flush=True)
        print("Review queue and history views: VERIFIED", flush=True)
        print("Authentication database and institution scope: VERIFIED", flush=True)
        print("Correction preview service: VERIFIED (read-only)", flush=True)
        print("Correction draft retrieval: ENABLED", flush=True)
        print("Draft writes:", "ENABLED (authorized reviews only)" if args.enable_review_draft_writes else "DISABLED", flush=True)
        print("Approval: DISABLED", flush=True)
        print("PDF staging:", "ENABLED (local files only)" if args.enable_upload_staging else "DISABLED", flush=True)
        print("Staged digital extraction:", "ENABLED" if args.enable_upload_extraction else "DISABLED", flush=True)
        print("Scanned header analysis:", "ENABLED" if args.enable_scan_headers else "DISABLED", flush=True)
        print("Scanned body OCR:", "ENABLED (staging only)" if args.enable_scan_body else "DISABLED", flush=True)
        print("Upload preflight:", "ENABLED (accepted-record reads only)" if args.enable_upload_preflight else "DISABLED", flush=True)
        print("Upload collision audit:", "ENABLED (read-only)" if args.enable_upload_collisions else "DISABLED", flush=True)
        print("Production PDF import: DISABLED", flush=True)
        print("Synthetic import demo:", "ENABLED (isolated MySQL only)" if import_demo else "DISABLED", flush=True)
        print("Dashboard access requires an authenticated session.", flush=True)
        print("Local API docs: http://127.0.0.1:8000/docs", flush=True)
        # Programmatic startup avoids passing any secrets to the command line.
        # Single worker, no reload; local development only.
        uvicorn.run(create_app(config, auth_service, draft_config,
                               draft_writes_enabled=args.enable_review_draft_writes,
                               upload_staging_enabled=args.enable_upload_staging,
                               upload_extraction_enabled=args.enable_upload_extraction,
                               scan_headers_enabled=args.enable_scan_headers,
                               scan_body_enabled=args.enable_scan_body,
                               upload_preflight_enabled=args.enable_upload_preflight,
                               upload_collisions_enabled=args.enable_upload_collisions,
                               import_demo_config=import_demo), host="127.0.0.1", port=8000,
                    log_level="info", proxy_headers=False, access_log=False)
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print("API STARTUP STOPPED:", safe_error(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

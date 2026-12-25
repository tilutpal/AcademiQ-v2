"""Local, institution-scoped authentication for AcademiQ v2.

Uses pwdlib's Argon2id password verification and opaque random 30-minute
sessions. Only SHA-256 session token digests are stored. No signup or
password/role mutation endpoints. This is a local single-worker prototype.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from getpass import getpass, GetPassWarning
import hashlib
import logging
import os
import re
import secrets
import threading
import time
from typing import Literal
import warnings

from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, SecretStr

from backend.database.connection import DatabaseConfig, connect

ACCOUNT = "academiq_auth"
INSTITUTION = "NIT_SILCHAR"
SESSION_SECONDS = 30 * 60
logger = logging.getLogger("academiq.auth")
USERNAME_PATTERN = re.compile(r"[a-z0-9_.-]{3,64}")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


class InvalidCredentials(Exception):
    pass


class RateLimited(Exception):
    pass


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=128)


class LoginResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = SESSION_SECONDS


class MeResponse(BaseModel):
    username: str
    role: Literal["ADMIN", "STUDENT"]
    institution_code: Literal["NIT_SILCHAR"] = INSTITUTION


class AdminCheckResponse(BaseModel):
    authorized: Literal[True] = True
    role: Literal["ADMIN"] = "ADMIN"


@dataclass(frozen=True)
class Principal:
    auth_user_id: int
    institution_id: int
    username: str
    role: Literal["ADMIN", "STUDENT"]
    student_id: int | None
    auth_version: int
    token_digest: bytes = field(repr=False)


def auth_config(*, prompt=False):
    password = os.environ.get("ACADEMIQ_AUTH_DB_PASSWORD")
    if not password and prompt:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("AcademiQ AUTH database password: ")
    if not password:
        raise RuntimeError("The authentication database password is required.")
    return DatabaseConfig(password=password, user=ACCOUNT, host="127.0.0.1",
                          database="academiq_v2", port=3306)


@contextmanager
def auth_cursor(config, *, write=False):
    if config.user != ACCOUNT:
        raise RuntimeError("Authentication requires the restricted academiq_auth account.")
    conn = connect(config)
    cursor = None
    try:
        conn.start_transaction(isolation_level="READ COMMITTED", readonly=not write)
        cursor = conn.cursor(dictionary=True)
        yield cursor
        if write:
            conn.commit()
        else:
            conn.rollback()
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            if cursor is not None:
                cursor.close()
        finally:
            conn.close()


def select(cursor, sql, params=()):
    cursor.execute(sql, params)
    return cursor.fetchall()


def require_one(rows):
    if len(rows) != 1:
        raise RuntimeError("Authentication database invariant failed.")
    return rows[0]


def normalize_username(username):
    return username.strip().lower()


# Bind digests as 64 ASCII hexadecimal characters and use MySQL UNHEX()
# in every digest query. The stored value is still exactly 32 binary bytes.
def token_digest(token):
    if not isinstance(token, str) or TOKEN_PATTERN.fullmatch(token) is None:
        raise InvalidCredentials()
    return hashlib.sha256(token.encode("ascii")).digest()


class LoginThrottle:
    """Bounded in-memory throttling for the local, single-worker prototype."""
    def __init__(self, window=60, per_user=5, global_limit=30):
        self.window = window
        self.per_user = per_user
        self.global_limit = global_limit
        self.all_attempts = deque()
        self.users = {}
        self.lock = threading.Lock()

    def admit(self, username):
        now = time.monotonic()
        cutoff = now - self.window
        with self.lock:
            while self.all_attempts and self.all_attempts[0] <= cutoff:
                self.all_attempts.popleft()
            for key, attempts in list(self.users.items()):
                while attempts and attempts[0] <= cutoff:
                    attempts.popleft()
                if not attempts:
                    del self.users[key]
            if len(self.all_attempts) >= self.global_limit:
                raise RateLimited()
            self.all_attempts.append(now)
            attempts = self.users.setdefault(username, deque())
            if len(attempts) >= self.per_user:
                raise RateLimited()
            attempts.append(now)


USER_FIELDS = """auth_user_id, institution_id, username, password_hash, role_code,
                 student_id, is_active, auth_version"""
USER_BY_NAME = f"""SELECT {USER_FIELDS} FROM auth_users
                    WHERE institution_id = %s AND username = %s"""
USER_BY_ID = f"""SELECT {USER_FIELDS} FROM auth_users
                  WHERE institution_id = %s AND auth_user_id = %s"""
SESSION_LOOKUP = """
SELECT u.auth_user_id, u.institution_id, u.username, u.role_code,
       u.student_id, u.auth_version
FROM auth_sessions s
JOIN auth_users u ON u.auth_user_id = s.auth_user_id
WHERE s.token_sha256 = UNHEX(%s) AND u.institution_id = %s
  AND u.is_active = 1 AND s.auth_version = u.auth_version
  AND s.revoked_at IS NULL AND s.expires_at > UTC_TIMESTAMP(6)
"""


def check_role_mapping(row):
    role = row["role_code"]
    student = row["student_id"]
    if role == "ADMIN" and student is None:
        return
    if role == "STUDENT" and type(student) is int and student > 0:
        return
    raise InvalidCredentials()


class AuthService:
    def __init__(self, config, *, hasher=None):
        if config.user != ACCOUNT:
            raise ValueError("Wrong authentication account.")
        self.config = config
        if hasher is None:
            from pwdlib import PasswordHash
            hasher = PasswordHash.recommended()
        self.hasher = hasher
        self.dummy_hash = self.hasher.hash(secrets.token_urlsafe(32))
        self.throttle = LoginThrottle()
        # Bound expensive Argon2 operations to avoid many concurrent hashes.
        self.hash_slots = threading.BoundedSemaphore(2)
        self.institution_id = self.verify_database()

    def verify_database(self):
        with auth_cursor(self.config) as cursor:
            metadata = require_one(select(cursor, "SELECT DATABASE() AS db_name, CURRENT_USER() AS account"))
            if metadata["db_name"] != "academiq_v2" or metadata["account"].split("@", 1)[0] != ACCOUNT:
                raise RuntimeError("Unexpected authentication database account.")
            if select(cursor, "SELECT version_no FROM auth_schema_metadata") != [{"version_no": 1}]:
                raise RuntimeError("Unexpected authentication schema version.")
            institution = require_one(select(cursor, """SELECT institution_id, institution_code
                                      FROM api_auth_institution WHERE institution_code = %s""", (INSTITUTION,)))
            if institution["institution_code"] != INSTITUTION:
                raise RuntimeError("Unexpected institution scope.")
            key = int(institution["institution_id"])
            if key <= 0:
                raise RuntimeError("Invalid institution ID.")
            admin = require_one(select(cursor, """SELECT COUNT(*) AS admins FROM auth_users
                               WHERE institution_id = %s AND role_code = 'ADMIN' AND is_active = 1""", (key,)))
            if admin["admins"] < 1:
                raise RuntimeError("No active application administrator.")
            # Check the session table's SELECT permission without reading secrets.
            select(cursor, "SELECT auth_session_id FROM auth_sessions LIMIT 0")
            return key

    def login(self, username, password):
        normalized = normalize_username(username)
        valid_username = USERNAME_PATTERN.fullmatch(normalized) is not None
        self.throttle.admit(normalized if valid_username else "(invalid)")
        user = None
        if valid_username:
            with auth_cursor(self.config) as cursor:
                matches = select(cursor, USER_BY_NAME, (self.institution_id, normalized))
            if len(matches) > 1:
                raise RuntimeError("Repeated authentication identity.")
            if matches:
                user = matches[0]

        # Use an equivalent Argon2 cost even for unknown or inactive accounts.
        active = user is not None and user["is_active"] == 1
        hashed = user["password_hash"] if active else self.dummy_hash
        if not self.hash_slots.acquire(blocking=False):
            raise RateLimited()
        try:
            verified = self.hasher.verify(password, hashed)
        finally:
            self.hash_slots.release()
        if not active or not verified:
            raise InvalidCredentials()
        check_role_mapping(user)

        token = secrets.token_urlsafe(32)
        digest = token_digest(token)
        with auth_cursor(self.config, write=True) as cursor:
            # Refetch after password verification, since the account can change.
            current = select(cursor, USER_BY_ID, (self.institution_id, user["auth_user_id"]))
            if len(current) != 1 or current[0] != user:
                raise InvalidCredentials()
            cursor.execute("""INSERT INTO auth_sessions
                (auth_user_id, token_sha256, auth_version, created_at, expires_at)
                VALUES (%s,UNHEX(%s),%s,UTC_TIMESTAMP(6),
                        TIMESTAMPADD(SECOND,%s,UTC_TIMESTAMP(6)))""",
                (user["auth_user_id"], digest.hex(), user["auth_version"], SESSION_SECONDS))
            if cursor.rowcount != 1:
                raise RuntimeError("Session creation did not affect exactly one row.")
        # Return the token only after successful commit; never return its digest.
        return LoginResponse(access_token=token)

    def principal(self, token):
        digest = token_digest(token)
        with auth_cursor(self.config) as cursor:
            matched = select(cursor, SESSION_LOOKUP, (digest.hex(), self.institution_id))
        if len(matched) != 1:
            raise InvalidCredentials()
        row = matched[0]
        if row["institution_id"] != self.institution_id:
            raise InvalidCredentials()
        check_role_mapping(row)
        return Principal(
            auth_user_id=row["auth_user_id"], institution_id=row["institution_id"],
            username=row["username"], role=row["role_code"], student_id=row["student_id"],
            auth_version=row["auth_version"], token_digest=digest,
        )

    def logout(self, principal):
        if principal.institution_id != self.institution_id:
            raise InvalidCredentials()
        with auth_cursor(self.config, write=True) as cursor:
            cursor.execute("""UPDATE auth_sessions SET revoked_at=UTC_TIMESTAMP(6)
                          WHERE token_sha256=UNHEX(%s) AND auth_user_id=%s
                            AND revoked_at IS NULL""",
                           (principal.token_digest.hex(), principal.auth_user_id))
            if cursor.rowcount not in (0, 1):
                raise RuntimeError("Unexpected session revocation count.")


def invalid_auth():
    return HTTPException(status_code=401, detail="Invalid credentials or session.",
                         headers={"WWW-Authenticate": "Bearer"})


def auth_failure(exc):
    errno = getattr(exc, "errno", None)
    logger.warning("Authentication service unavailable: %s%s", type(exc).__name__,
                   f" ({errno})" if type(errno) is int else "")
    return HTTPException(status_code=503, detail="Authentication service unavailable.")


def mount_auth_routes(app: FastAPI, service: AuthService):
    """Register endpoints and return reusable authentication/authorization dependencies."""
    bearer = HTTPBearer(auto_error=False, scheme_name="AcademiQSession",
                        description="Enter the opaque session token returned by login.")

    def require_principal(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Principal:
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise invalid_auth()
        try:
            return service.principal(credentials.credentials)
        except InvalidCredentials:
            raise invalid_auth() from None
        except Exception as exc:
            raise auth_failure(exc) from None

    def require_admin(principal: Principal = Depends(require_principal)) -> Principal:
        if principal.role != "ADMIN":
            raise HTTPException(status_code=403, detail="Administrator access required.")
        return principal

    @app.post("/api/v1/auth/login", response_model=LoginResponse, tags=["Authentication"])
    def login(body: LoginRequest) -> LoginResponse:
        try:
            return service.login(body.username, body.password.get_secret_value())
        except InvalidCredentials:
            raise invalid_auth() from None
        except RateLimited:
            raise HTTPException(status_code=429, detail="Too many login attempts. Try again shortly.",
                                headers={"Retry-After": "60"}) from None
        except Exception as exc:
            raise auth_failure(exc) from None

    @app.get("/api/v1/auth/me", response_model=MeResponse, tags=["Authentication"])
    def me(principal: Principal = Depends(require_principal)) -> MeResponse:
        return MeResponse(username=principal.username, role=principal.role)

    @app.post("/api/v1/auth/logout", status_code=204, response_class=Response, tags=["Authentication"])
    def logout(principal: Principal = Depends(require_principal)):
        try:
            service.logout(principal)
        except InvalidCredentials:
            raise invalid_auth() from None
        except Exception as exc:
            raise auth_failure(exc) from None
        return Response(status_code=204)

    @app.get("/api/v1/auth/admin-check", response_model=AdminCheckResponse, tags=["Authentication"])
    def admin_check(principal: Principal = Depends(require_admin)) -> AdminCheckResponse:
        return AdminCheckResponse()

    return require_principal, require_admin

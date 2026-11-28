"""
Session authentication, role checks and rate limiting.

Sessions are signed JWTs stored in httpOnly cookies — one for external users
(`atperf_user`) and one for internal staff (`atperf_staff`), since the same
browser can hold both. The server re-reads the account on every request, so a
suspended account or a role change takes effect immediately. Each token also
carries a fingerprint of the account's password, so changing or resetting the
password ends every other session.

The StrAP tools save their work under an external user account. So that staff
can use every tool, a staff session also acts as the staff member's "tool
account" (see staff_tool_account) whenever no client is logged in, and staff
do not spend credits.
"""
import hashlib
import hmac
import os
import secrets
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import models
from database import GCPSessionLocal, get_gcp_db
from dependencies import hash_password, logger, verify_password

# ── Configuration ─────────────────────────────────────────────────────────────
JWT_SECRET = os.getenv("JWT_SECRET")
if not JWT_SECRET:
    JWT_SECRET = secrets.token_urlsafe(48)
    logger.warning("JWT_SECRET is not set: using a random key — all sessions end when the server restarts.")
JWT_ALGORITHM = "HS256"
SESSION_DAYS = int(os.getenv("SESSION_DAYS", "7"))

USER_COOKIE = "atperf_user"
STAFF_COOKIE = "atperf_staff"

INTERNAL_COMPANY_ID = "atperf_internal"
INTERNAL_COMPANY_NAME = "Atperf (interne)"

ADMIN_ROLES = {"admin", "super_admin"}
COMPANY_EDITOR_ROLES = {"collaborator", "developer", "admin", "super_admin"}
# Staff roles that may see client accounts, companies, the staff list and client data.
# "member" is content only: use cases, gallery and comments, plus the tools on their own account.
CLIENT_DATA_ROLES = {"collaborator", "developer", "admin", "super_admin"}

OTP_MINUTES = 15


# ── Tokens & cookies ──────────────────────────────────────────────────────────
def _password_fingerprint(password_hash: str) -> str:
    return hmac.new(JWT_SECRET.encode(), (password_hash or "").encode(), hashlib.sha256).hexdigest()[:24]


def _encode(subject: str, kind: str, password_hash: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {"sub": subject, "kind": kind, "pv": _password_fingerprint(password_hash),
               "iat": now, "exp": now + timedelta(days=SESSION_DAYS)}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _decode(token: Optional[str], kind: str) -> Optional[dict]:
    if not token:
        return None
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None
    return payload if payload.get("kind") == kind and payload.get("sub") else None


def _matches_password(payload: dict, password_hash: str) -> bool:
    return hmac.compare_digest(str(payload.get("pv", "")), _password_fingerprint(password_hash))


def session_subject(request: Request, kind: str) -> Optional[str]:
    """The account id a session cookie names (signature checked, password fingerprint not)."""
    payload = _decode(request.cookies.get(USER_COOKIE if kind == "user" else STAFF_COOKIE), kind)
    return payload["sub"] if payload else None


def _is_https(request: Request) -> bool:
    # Behind Nginx the scheme arrives in X-Forwarded-Proto.
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    return proto.split(",")[0].strip() == "https"


def set_session_cookie(response: Response, request: Request, kind: str, subject: str, password_hash: str) -> None:
    response.set_cookie(
        key=USER_COOKIE if kind == "user" else STAFF_COOKIE,
        value=_encode(subject, kind, password_hash),
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        secure=_is_https(request),
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response, kind: str) -> None:
    response.delete_cookie(key=USER_COOKIE if kind == "user" else STAFF_COOKIE, path="/")


# ── Principal ─────────────────────────────────────────────────────────────────
@dataclass
class Principal:
    user: Optional[models.ExternalUser] = None
    staff: Optional[models.InternalUser] = None
    user_from_staff: bool = False  # `user` is the staff member's tool account, not a client login

    @property
    def is_external_admin(self) -> bool:
        return self.user is not None and not self.user_from_staff and self.user.role in ADMIN_ROLES

    @property
    def is_staff_admin(self) -> bool:
        return self.staff is not None and self.staff.internal_role in ADMIN_ROLES

    @property
    def is_admin(self) -> bool:
        """May manage users and staff (mirrors the Admin panel rules)."""
        return self.is_external_admin or self.is_staff_admin

    @property
    def is_super_admin(self) -> bool:
        return (self.is_external_admin and self.user.role == "super_admin") or \
               (self.staff is not None and self.staff.internal_role == "super_admin")

    @property
    def can_open_admin_panel(self) -> bool:
        return self.staff is not None or self.is_external_admin

    @property
    def can_view_client_data(self) -> bool:
        """Client accounts, companies, the staff list and every client's tool data."""
        return self.is_external_admin or (self.staff is not None and self.staff.internal_role in CLIENT_DATA_ROLES)

    @property
    def can_edit_companies(self) -> bool:
        return self.is_external_admin or (self.staff is not None and self.staff.internal_role in COMPANY_EDITOR_ROLES)


def get_principal(request: Request, gcp_db: Session = Depends(get_gcp_db)) -> Principal:
    principal = Principal()

    payload = _decode(request.cookies.get(USER_COOKIE), "user")
    if payload:
        user = gcp_db.query(models.ExternalUser).filter(models.ExternalUser.user_id == payload["sub"]).first()
        if user and user.status == "active" and user.is_email_verified and _matches_password(payload, user.password_hash):
            principal.user = user

    payload = _decode(request.cookies.get(STAFF_COOKIE), "staff")
    if payload:
        staff = gcp_db.query(models.InternalUser).filter(models.InternalUser.staff_id == payload["sub"]).first()
        if staff and staff.status == "active" and staff.deleted_at is None and _matches_password(payload, staff.password_hash):
            principal.staff = staff

    # Staff with no client logged in use the tools through their own tool account.
    if principal.user is None and principal.staff is not None:
        tool_user = staff_tool_account(principal.staff, gcp_db)
        if tool_user is not None:
            principal.user = tool_user
            principal.user_from_staff = True

    return principal


# ── Staff tool accounts ───────────────────────────────────────────────────────
def _internal_company(gcp_db: Session) -> models.GCPCompany:
    company = gcp_db.query(models.GCPCompany).filter(models.GCPCompany.company_id == INTERNAL_COMPANY_ID).first()
    if company is None:
        # STRAP Maintenance is on, so every staff member can use it on internal data.
        company = models.GCPCompany(company_id=INTERNAL_COMPANY_ID, company_name=INTERNAL_COMPANY_NAME,
                                    plan_type="enterprise", max_users=1000, maintenance_pilot=1)
        gcp_db.add(company)
        gcp_db.flush()
    elif not company.maintenance_pilot:
        company.maintenance_pilot = 1
    return company


def staff_tool_account(staff: models.InternalUser, gcp_db: Session) -> Optional[models.ExternalUser]:
    """The external account a staff member's tool work is saved under, created on first use.

    An existing client account with the same address is reused, so earlier work stays
    visible. Staff addresses are verified, so an unverified account squatting the
    address is taken over: its password is replaced and it is marked verified.
    """
    user = gcp_db.query(models.ExternalUser).filter(models.ExternalUser.staff_id == staff.staff_id).first()
    if user is not None:
        return user if user.status == "active" else None

    try:
        user = gcp_db.query(models.ExternalUser).filter(models.ExternalUser.email == staff.email).first()
        if user is not None:
            if not user.is_email_verified:
                user.password_hash = hash_password(secrets.token_urlsafe(32))
                user.is_email_verified = 1
            user.staff_id = staff.staff_id
        else:
            user = models.ExternalUser(
                user_id=str(uuid.uuid4()),
                company_id=_internal_company(gcp_db).company_id,
                first_name=staff.first_name,
                last_name=staff.last_name,
                email=staff.email,
                # No usable password: the account is only reached through the staff session.
                password_hash=hash_password(secrets.token_urlsafe(32)),
                role="user",
                status="active",
                plan_type="enterprise",
                credit_balance=0,
                is_email_verified=1,
                staff_id=staff.staff_id,
            )
            gcp_db.add(user)
        gcp_db.commit()
    except IntegrityError:
        # Another request created it at the same moment.
        gcp_db.rollback()
        user = gcp_db.query(models.ExternalUser).filter(models.ExternalUser.staff_id == staff.staff_id).first()
    if user is None or user.status != "active":
        return None
    return user


# ── Credits ───────────────────────────────────────────────────────────────────
def has_unlimited_credits(user: models.ExternalUser, gcp_db: Session) -> bool:
    """Tool accounts of active staff members never run out of credits."""
    if not user.staff_id:
        return False
    staff = gcp_db.query(models.InternalUser).filter(models.InternalUser.staff_id == user.staff_id).first()
    return bool(staff and staff.status == "active" and staff.deleted_at is None)


def has_credit(user: models.ExternalUser, gcp_db: Session) -> bool:
    return has_unlimited_credits(user, gcp_db) or (user.credit_balance or 0) >= 1


def spend_credit(user: models.ExternalUser, gcp_db: Session) -> None:
    if not has_unlimited_credits(user, gcp_db):
        user.credit_balance = (user.credit_balance or 0) - 1


def _unauthenticated() -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated. Please log in.")


def _forbidden() -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have permission to do this.")


def require_user(principal: Principal = Depends(get_principal)) -> models.ExternalUser:
    if principal.user is None:
        raise _unauthenticated()
    return principal.user


def require_admin_panel(principal: Principal = Depends(get_principal)) -> Principal:
    """Any active staff member, or an external admin."""
    if principal.user is None and principal.staff is None:
        raise _unauthenticated()
    if not principal.can_open_admin_panel:
        raise _forbidden()
    return principal


def require_admin(principal: Principal = Depends(require_admin_panel)) -> Principal:
    if not principal.is_admin:
        raise _forbidden()
    return principal


def require_super_admin(principal: Principal = Depends(require_admin_panel)) -> Principal:
    if not principal.is_super_admin:
        raise _forbidden()
    return principal


def require_company_editor(principal: Principal = Depends(require_admin_panel)) -> Principal:
    if not principal.can_edit_companies:
        raise _forbidden()
    return principal


def require_client_data(principal: Principal = Depends(require_admin_panel)) -> Principal:
    if not principal.can_view_client_data:
        raise _forbidden()
    return principal


# ── One-time codes ────────────────────────────────────────────────────────────
# Purposes: "signup" (client or staff), "reset" (client), "staff-reset",
# "email-change:<user_id>". A code only works for the purpose it was sent for.
def issue_otp(gcp_db: Session, email: str, purpose: str) -> str:
    """Store a new 6-digit code for this address (replacing any pending one) and return it."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    gcp_db.query(models.EmailVerification).filter(models.EmailVerification.email == email).delete()
    gcp_db.add(models.EmailVerification(
        email=email, purpose=purpose, otp_hash=hash_password(code),
        expires_at=datetime.utcnow() + timedelta(minutes=OTP_MINUTES),
    ))
    return code


def consume_otp(gcp_db: Session, email: str, purpose: str, code: str) -> None:
    """Check a code and delete it, or raise 400. The caller commits."""
    row = gcp_db.query(models.EmailVerification).filter(models.EmailVerification.email == email).first()
    if row is None or row.purpose != purpose:
        raise HTTPException(status_code=400, detail="Invalid or expired code.")
    if row.expires_at < datetime.utcnow():
        gcp_db.delete(row)
        gcp_db.commit()
        raise HTTPException(status_code=400, detail="Invalid or expired code.")
    if not verify_password(code, row.otp_hash):
        raise HTTPException(status_code=400, detail="Invalid or expired code.")
    gcp_db.delete(row)


# ── Rate limiting ─────────────────────────────────────────────────────────────
# Counters live in the database, so they hold across restarts and server processes.
# If the database cannot be reached, a per-process counter is used instead.
_hits: dict[str, deque] = defaultdict(deque)
_hits_lock = Lock()


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


def _too_many() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many requests. Please wait a few minutes and try again.",
    )


def _check_rate_in_memory(key: str, limit: int, window_seconds: int) -> None:
    now = time.monotonic()
    with _hits_lock:
        q = _hits[key]
        while q and now - q[0] > window_seconds:
            q.popleft()
        if len(q) >= limit:
            raise _too_many()
        q.append(now)


def check_rate(key: str, limit: int, window_seconds: int) -> None:
    digest = hashlib.sha256(key.encode()).hexdigest()
    db = GCPSessionLocal()
    try:
        now = datetime.utcnow()
        row = db.query(models.RateLimit).filter(models.RateLimit.key == digest).with_for_update().first()
        if row is None:
            db.add(models.RateLimit(key=digest, window_start=now, hits=1))
        elif (now - row.window_start).total_seconds() > window_seconds:
            row.window_start, row.hits = now, 1
        elif row.hits >= limit:
            raise _too_many()
        else:
            row.hits += 1
        if secrets.randbelow(200) == 0:  # now and then, drop counters older than a day
            db.query(models.RateLimit).filter(models.RateLimit.window_start < now - timedelta(days=1)).delete()
        db.commit()
    except HTTPException:
        raise
    except IntegrityError:
        db.rollback()  # another request created the counter at the same moment: count this one in memory
        _check_rate_in_memory(key, limit, window_seconds)
    except Exception as e:  # database unavailable: never lock people out because of it
        db.rollback()
        logger.warning("Rate limit store unavailable, using in-memory counters: %s", e)
        _check_rate_in_memory(key, limit, window_seconds)
    finally:
        db.close()


def rate_limit(scope: str, limit: int, window_seconds: int):
    """Dependency: at most `limit` calls per client IP per window for this scope."""
    def dependency(request: Request) -> None:
        check_rate(f"{scope}:{client_ip(request)}", limit, window_seconds)
    return dependency


def reset_rate_limits() -> None:
    with _hits_lock:
        _hits.clear()
    db = GCPSessionLocal()
    try:
        db.query(models.RateLimit).delete()
        db.commit()
    finally:
        db.close()

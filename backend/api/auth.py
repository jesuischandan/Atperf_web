from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
import uuid

import models
import schemas
from database import get_gcp_db
from email_utils import send_otp_email, notify_admins_new_request
from dependencies import hash_password, verify_password
from security import (
    Principal, check_rate, clear_session_cookie, client_ip, consume_otp, get_principal, issue_otp,
    rate_limit, require_user, session_subject, set_session_cookie,
)

router = APIRouter(tags=["Authentication"])

GENERIC_RESET_MESSAGE = "If an account exists for this address, a code has been sent."


def _is_reserved_email(gcp_db: Session, email: str) -> bool:
    """Atperf and staff addresses can only be given to a client account by an admin."""
    return email.strip().lower().endswith("@atperf.com") or \
        gcp_db.query(models.InternalUser).filter(models.InternalUser.email == email.strip()).first() is not None


@router.post("/register", response_model=schemas.UserResponse, status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(rate_limit("register", 5, 3600))])
def register(user_in: schemas.UserCreate, gcp_db: Session = Depends(get_gcp_db)):
    existing = gcp_db.query(models.ExternalUser).filter(models.ExternalUser.email == user_in.email).first()
    # An unverified sign-up proves nothing about who owns the address: a new sign-up
    # replaces it, so nobody can block an address by registering it first.
    if existing and (existing.is_email_verified or existing.staff_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Email is already registered.")

    # ── Find or create company in GCP ────────────────────────────────
    company_name = (user_in.company_name or "Independent").strip()
    company = gcp_db.query(models.GCPCompany).filter(
        models.GCPCompany.company_name == company_name
    ).first()

    if company is None:
        new_company_id = company_name.replace(" ", "_").lower()
        if new_company_id == "independent":
            new_company_id = str(uuid.uuid4())
        else:
            # Check for ID collisions (e.g. if another company name collapsed to the same ID)
            existing_id = gcp_db.query(models.GCPCompany).filter(models.GCPCompany.company_id == new_company_id).first()
            if existing_id:
                new_company_id = f"{new_company_id}_{uuid.uuid4().hex[:8]}"

        # Auto-fill using OpenAI
        from prompts.CompanyInfo import guess_company_info
        ai_info = None
        if company_name.lower() != "independent":
            ai_info = guess_company_info(company_name, user_location=user_in.location)

        company = models.GCPCompany(
            company_id=new_company_id,
            company_name=company_name,
            industry_sector=ai_info.industry_sectors if ai_info and ai_info.industry_sectors else user_in.company_industry,
            company_ho=ai_info.company_ho if ai_info else None
        )
        gcp_db.add(company)
        gcp_db.flush()

    # ── Create (or replace the unverified) external user ──────────────
    user = existing or models.ExternalUser(user_id=str(uuid.uuid4()), email=user_in.email)
    user.company_id = company.company_id
    user.first_name = user_in.first_name
    user.last_name = user_in.last_name
    user.password_hash = hash_password(user_in.password)
    user.role = "user"
    user.status = "active"
    user.plan_type = "free"
    user.credit_balance = 100   # starter credits
    user.is_email_verified = 0  # requires OTP verification
    if existing is None:
        gcp_db.add(user)

    otp_code = issue_otp(gcp_db, user_in.email, "signup")
    gcp_db.commit()
    gcp_db.refresh(user)
    send_otp_email(user_in.email, otp_code)

    user_dict = {c.name: getattr(user, c.name) for c in user.__table__.columns}
    user_dict["company_name"] = company.company_name
    return user_dict


@router.post("/verify-otp")
def verify_otp(payload: schemas.OTPVerify, request: Request, gcp_db: Session = Depends(get_gcp_db)):
    check_rate(f"otp-ip:{client_ip(request)}", 10, 900)
    check_rate(f"otp-email:{payload.email.lower()}", 5, 900)
    consume_otp(gcp_db, payload.email, "signup", payload.otp)

    notify_type = None
    notify_name = None

    # Check external user
    ext_user = gcp_db.query(models.ExternalUser).filter(models.ExternalUser.email == payload.email).first()
    if ext_user and ext_user.is_email_verified == 0:
        ext_user.is_email_verified = 1
        notify_type = "External User"
        notify_name = f"{ext_user.first_name} {ext_user.last_name}"

    # Check internal staff
    staff = gcp_db.query(models.InternalUser).filter(models.InternalUser.email == payload.email).first()
    if staff and staff.status == "pending":
        from datetime import datetime
        staff.is_email_verified = 1
        staff.email_verified_at = datetime.utcnow()
        # status stays pending — requires admin approval
        notify_type = "Internal Staff"
        notify_name = f"{staff.first_name} {staff.last_name}"

    gcp_db.commit()

    # Notify admins
    if notify_type and notify_name:
        import threading
        all_admin_emails = [
            s.email for s in gcp_db.query(models.InternalUser).filter(
                models.InternalUser.internal_role.in_(["admin", "super_admin"]),
                models.InternalUser.status == "active"
            ).all()
        ]
        threading.Thread(
            target=notify_admins_new_request,
            args=(all_admin_emails, notify_name, payload.email, notify_type),
            daemon=True
        ).start()

    return {"message": "Email verified successfully."}


@router.post("/login", response_model=schemas.UserResponse)
def login(login_in: schemas.UserLogin, request: Request, response: Response, gcp_db: Session = Depends(get_gcp_db)):
    check_rate(f"login-ip:{client_ip(request)}", 20, 900)
    check_rate(f"login-email:{login_in.email.lower()}", 10, 900)
    user = gcp_db.query(models.ExternalUser).filter(models.ExternalUser.email == login_in.email).first()
    if user is None or not verify_password(login_in.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")

    if user.is_email_verified == 0:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Please verify your email via the OTP sent to you.")

    if user.status != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is suspended or expired. Please contact support.",
        )

    company = gcp_db.query(models.GCPCompany).filter(models.GCPCompany.company_id == user.company_id).first()
    user_dict = {c.name: getattr(user, c.name) for c in user.__table__.columns}
    if company:
        user_dict["company_name"] = company.company_name
        user_dict["maintenance_pilot"] = company.maintenance_pilot or 0

    set_session_cookie(response, request, "user", user.user_id, user.password_hash)
    return user_dict


@router.post("/logout", status_code=204)
def logout(response: Response):
    clear_session_cookie(response, "user")


@router.get("/me", response_model=schemas.UserResponse)
def me(user: models.ExternalUser = Depends(require_user), gcp_db: Session = Depends(get_gcp_db)):
    company = gcp_db.query(models.GCPCompany).filter(models.GCPCompany.company_id == user.company_id).first()
    user_dict = {c.name: getattr(user, c.name) for c in user.__table__.columns}
    if company:
        user_dict["company_name"] = company.company_name
        user_dict["maintenance_pilot"] = company.maintenance_pilot or 0
    return user_dict


# ── Client password reset (staff use /staff/forgot-password) ─────────────────
@router.post("/api/auth/forgot-password/send-otp", dependencies=[Depends(rate_limit("forgot-send", 5, 3600))])
def forgot_password_send_otp(payload: schemas.ForgotPasswordRequest, gcp_db: Session = Depends(get_gcp_db)):
    user = gcp_db.query(models.ExternalUser).filter(models.ExternalUser.email == payload.email).first()
    # Same answer whether or not the address has an account, so it reveals nothing.
    # Staff tool accounts have no password of their own: staff reset theirs on the staff page.
    if user is None or user.staff_id or not user.is_email_verified:
        return {"message": GENERIC_RESET_MESSAGE}

    otp_code = issue_otp(gcp_db, payload.email, "reset")
    gcp_db.commit()
    send_otp_email(payload.email, otp_code)
    return {"message": GENERIC_RESET_MESSAGE}


@router.post("/api/auth/forgot-password/reset")
def forgot_password_reset(payload: schemas.PasswordResetRequest, request: Request, response: Response,
                          gcp_db: Session = Depends(get_gcp_db)):
    check_rate(f"otp-ip:{client_ip(request)}", 10, 900)
    check_rate(f"otp-email:{payload.email.lower()}", 5, 900)
    consume_otp(gcp_db, payload.email, "reset", payload.otp)

    user = gcp_db.query(models.ExternalUser).filter(models.ExternalUser.email == payload.email).first()
    if user is None:
        raise HTTPException(status_code=400, detail="Invalid or expired code.")
    user.password_hash = hash_password(payload.new_password)
    gcp_db.commit()

    # The new password ends every other session; keep the one that made the change.
    if session_subject(request, "user") == user.user_id:
        set_session_cookie(response, request, "user", user.user_id, user.password_hash)
    return {"message": "Password has been reset successfully."}


# ── Client email change, confirmed with a code sent to the new address ───────
class EmailChangeRequest(BaseModel):
    email: str


class EmailChangeConfirm(BaseModel):
    email: str
    otp: str


def _check_new_email(gcp_db: Session, user: models.ExternalUser, email: str) -> str:
    email = email.strip()
    if "@" not in email or email.lower() == (user.email or "").lower():
        raise HTTPException(status_code=400, detail="Please enter a new email address.")
    if _is_reserved_email(gcp_db, email):
        raise HTTPException(status_code=403, detail="This email address is reserved. Please contact support to use it.")
    if gcp_db.query(models.ExternalUser).filter(models.ExternalUser.email == email,
                                                models.ExternalUser.user_id != user.user_id).first():
        raise HTTPException(status_code=400, detail="Email is already in use.")
    return email


@router.post("/me/email/request", dependencies=[Depends(rate_limit("email-change", 5, 3600))])
def request_email_change(payload: EmailChangeRequest, principal: Principal = Depends(get_principal),
                         gcp_db: Session = Depends(get_gcp_db)):
    user = require_user(principal)
    if principal.user_from_staff:
        raise HTTPException(status_code=403, detail="Staff tool accounts use the staff email address.")
    email = _check_new_email(gcp_db, user, payload.email)
    otp_code = issue_otp(gcp_db, email, f"email-change:{user.user_id}")
    gcp_db.commit()
    send_otp_email(email, otp_code)
    return {"message": "A code has been sent to the new address."}


@router.post("/me/email/confirm", response_model=schemas.UserResponse)
def confirm_email_change(payload: EmailChangeConfirm, request: Request, principal: Principal = Depends(get_principal),
                         gcp_db: Session = Depends(get_gcp_db)):
    user = require_user(principal)
    check_rate(f"otp-ip:{client_ip(request)}", 10, 900)
    check_rate(f"otp-email:{payload.email.lower()}", 5, 900)
    email = _check_new_email(gcp_db, user, payload.email)
    consume_otp(gcp_db, email, f"email-change:{user.user_id}", payload.otp)
    user.email = email
    gcp_db.commit()
    gcp_db.refresh(user)
    company = gcp_db.query(models.GCPCompany).filter(models.GCPCompany.company_id == user.company_id).first()
    user_dict = {c.name: getattr(user, c.name) for c in user.__table__.columns}
    if company:
        user_dict["company_name"] = company.company_name
        user_dict["maintenance_pilot"] = company.maintenance_pilot or 0
    return user_dict

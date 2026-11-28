"""Login hardening: separate reset flows, secure single-purpose codes, sessions ended by a
password change, confirmed email changes, no address squatting, shared rate limits."""
import pytest

import models
import security
from dependencies import verify_password
from tests.conftest import PASSWORD, login_staff, login_user

NEW_PASSWORD = "New-Secret-456"


@pytest.fixture
def outbox(monkeypatch):
    """Codes e-mailed during the test, by address (latest last)."""
    sent: dict[str, list[str]] = {}

    def fake_send(email, code):
        sent.setdefault(email, []).append(code)

    monkeypatch.setattr("api.auth.send_otp_email", fake_send)
    monkeypatch.setattr("api.staff.send_otp_email", fake_send)
    return sent


# ── 1. The client reset flow is for client accounts only ─────────────────────
def test_client_reset_ignores_staff_and_unknown_addresses(client, db, outbox, make_staff):
    make_staff(email="boss@atperf.com")
    for email in ("boss@atperf.com", "nobody@client.com"):
        res = client.post("/api/auth/forgot-password/send-otp", json={"email": email})
        assert res.status_code == 200 and "If an account exists" in res.json()["message"]
    assert outbox == {}
    # Even with a valid staff reset code, the client endpoint cannot change a staff password.
    client.post("/staff/forgot-password", json={"email": "boss@atperf.com"})
    code = outbox["boss@atperf.com"][-1]
    res = client.post("/api/auth/forgot-password/reset",
                      json={"email": "boss@atperf.com", "otp": code, "new_password": NEW_PASSWORD})
    assert res.status_code == 400
    db.expire_all()
    staff = db.query(models.InternalUser).filter_by(email="boss@atperf.com").first()
    assert verify_password(PASSWORD, staff.password_hash)


def test_client_reset_works_for_clients(client, outbox, make_user):
    make_user()
    client.post("/api/auth/forgot-password/send-otp", json={"email": "user@client.com"})
    code = outbox["user@client.com"][-1]
    res = client.post("/api/auth/forgot-password/reset",
                      json={"email": "user@client.com", "otp": code, "new_password": NEW_PASSWORD})
    assert res.status_code == 200
    assert client.post("/login", json={"email": "user@client.com", "password": NEW_PASSWORD}).status_code == 200


# ── 2 & 4. Codes are random 6-digit numbers that only work for their purpose ─
def test_codes_are_six_digits(db):
    codes = {security.issue_otp(db, f"u{i}@x.com", "signup") for i in range(20)}
    assert all(len(c) == 6 and c.isdigit() for c in codes) and len(codes) > 1


def test_signup_code_cannot_reset_a_password(client, db, outbox):
    res = client.post("/register", json={"first_name": "A", "last_name": "B", "email": "new@client.com",
                                         "password": PASSWORD})
    assert res.status_code == 201
    code = outbox["new@client.com"][-1]
    res = client.post("/api/auth/forgot-password/reset",
                      json={"email": "new@client.com", "otp": code, "new_password": NEW_PASSWORD})
    assert res.status_code == 400
    assert client.post("/verify-otp", json={"email": "new@client.com", "otp": code}).status_code == 200


def test_staff_reset_code_cannot_verify_a_signup(client, outbox, make_staff):
    make_staff()
    client.post("/staff/forgot-password", json={"email": "staff@atperf.com"})
    code = outbox["staff@atperf.com"][-1]
    assert client.post("/verify-otp", json={"email": "staff@atperf.com", "otp": code}).status_code == 400


# ── 3. A password change ends every other session ───────────────────────────
def test_client_password_reset_ends_other_sessions(client, outbox, make_user):
    from fastapi.testclient import TestClient
    import main
    make_user()
    other_device = TestClient(main.app)
    login_user(other_device)
    login_user(client)
    client.post("/api/auth/forgot-password/send-otp", json={"email": "user@client.com"})
    code = outbox["user@client.com"][-1]
    client.post("/api/auth/forgot-password/reset",
                json={"email": "user@client.com", "otp": code, "new_password": NEW_PASSWORD})
    assert client.get("/me").status_code == 200          # the device that made the change stays in
    assert other_device.get("/me").status_code == 401    # every other session ends


def test_staff_password_reset_ends_other_sessions(client, outbox, make_staff):
    from fastapi.testclient import TestClient
    import main
    make_staff()
    other_device = TestClient(main.app)
    login_staff(other_device)
    assert other_device.get("/staff/me").status_code == 200
    client.post("/staff/forgot-password", json={"email": "staff@atperf.com"})
    code = outbox["staff@atperf.com"][-1]
    assert client.post("/staff/reset-password", json={"email": "staff@atperf.com", "otp": code,
                                                       "new_password": NEW_PASSWORD}).status_code == 200
    assert other_device.get("/staff/me").status_code == 401
    login_staff_new = client.post("/staff/login", json={"email": "staff@atperf.com", "password": NEW_PASSWORD})
    assert login_staff_new.status_code == 200


# ── 5. A client confirms a new address with a code sent to it ───────────────
def test_email_change_needs_the_code_sent_to_the_new_address(client, db, outbox, make_user, make_staff):
    make_user()
    make_staff(email="boss@atperf.com")
    login_user(client)
    # Direct change is refused for the owner.
    assert client.patch("/users/user@client.com", json={"email": "new@client.com"}).status_code == 403
    # Sending back the unchanged address (as the profile form does) is fine.
    assert client.patch("/users/user@client.com", json={"first_name": "Al", "email": "user@client.com"}).status_code == 200
    # Reserved addresses are refused.
    for email in ("boss@atperf.com", "someone@atperf.com", "BOSS@ATPERF.COM"):
        assert client.post("/me/email/request", json={"email": email}).status_code == 403, email
    # The real flow.
    assert client.post("/me/email/request", json={"email": "new@client.com"}).status_code == 200
    code = outbox["new@client.com"][-1]
    assert client.post("/me/email/confirm", json={"email": "new@client.com", "otp": "000000"}).status_code == 400
    res = client.post("/me/email/confirm", json={"email": "new@client.com", "otp": code})
    assert res.status_code == 200 and res.json()["email"] == "new@client.com"


def test_admin_can_still_change_an_email_directly(client, make_user, make_staff):
    make_user()
    make_staff(role="admin")
    login_staff(client)
    res = client.patch("/users/user@client.com", json={"email": "fixed@client.com"})
    assert res.status_code == 200 and res.json()["email"] == "fixed@client.com"


def test_staff_email_must_stay_an_atperf_address(client, make_staff):
    make_staff(role="admin")
    make_staff(email="junior@atperf.com", role="member")
    login_staff(client)
    assert client.patch("/staff/junior@atperf.com", json={"email": "junior@gmail.com"}).status_code == 400
    assert client.patch("/staff/junior@atperf.com", json={"email": "j@atperf.com"}).status_code == 200


# ── 6. An unverified sign-up cannot block an address ─────────────────────────
def test_unverified_client_signup_can_be_replaced(client, db, outbox):
    body = {"first_name": "Squat", "last_name": "Ter", "email": "real@client.com", "password": "Squatter-1"}
    assert client.post("/register", json=body).status_code == 201
    body.update(first_name="Real", password=PASSWORD)
    assert client.post("/register", json=body).status_code == 201
    code = outbox["real@client.com"][-1]
    assert client.post("/verify-otp", json={"email": "real@client.com", "otp": code}).status_code == 200
    assert client.post("/login", json={"email": "real@client.com", "password": "Squatter-1"}).status_code == 401
    assert client.post("/login", json={"email": "real@client.com", "password": PASSWORD}).json()["first_name"] == "Real"
    # Once verified, the address is taken.
    assert client.post("/register", json=body).status_code == 400


def test_unverified_staff_signup_can_be_replaced(client, db, outbox):
    body = {"first_name": "Squat", "last_name": "Ter", "email": "new@atperf.com", "password": "Squatter-1"}
    assert client.post("/staff/register", json=body).status_code == 201
    body.update(first_name="Real", password=PASSWORD)
    assert client.post("/staff/register", json=body).status_code == 201
    db.expire_all()
    staff = db.query(models.InternalUser).filter_by(email="new@atperf.com").first()
    assert staff.first_name == "Real" and verify_password(PASSWORD, staff.password_hash)


# ── 7. Rate limits are shared through the database ───────────────────────────
def test_rate_limits_survive_a_restart(client, make_user):
    make_user()
    for _ in range(10):
        client.post("/login", json={"email": "user@client.com", "password": "wrong"})
    security._hits.clear()  # what a restart or another server process would see
    res = client.post("/login", json={"email": "user@client.com", "password": "wrong"})
    assert res.status_code == 429

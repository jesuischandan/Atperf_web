"""Staff use every StrAP tool through their own tool account, without spending credits."""
import pytest

import models
import security
from dependencies import openai_client
from tests.conftest import PASSWORD, login_staff, login_user

RADAR = {"user_id": "ignored", "language": "en",
         "topics": [{"name": "Scrap", "impact": 4, "frequency": 3, "cross_functionality": 2, "anticipation": 1}]}


@pytest.fixture(autouse=True)
def no_openai(monkeypatch):
    # The radar falls back to a fixed text when no key is configured: no network call in tests.
    monkeypatch.setattr(openai_client, "api_key", "your_openai_api_key_here")


def tool_account(db, staff_id="staff@atperf.com"):
    db.expire_all()
    return db.query(models.ExternalUser).filter_by(staff_id=staff_id).first()


def test_staff_login_alone_opens_the_tools(client, db, make_staff):
    make_staff()
    login_staff(client)
    me = client.get("/me")
    assert me.status_code == 200
    assert me.json()["email"] == "staff@atperf.com"
    assert me.json()["staff_id"] == "staff@atperf.com"
    assert me.json()["company_name"] == security.INTERNAL_COMPANY_NAME
    for path in ("/api/decision-radar/history", "/api/strap-diagnostics/history", "/api/strapilot/history"):
        assert client.get(path).status_code == 200, path


def test_staff_tool_use_spends_no_credit(client, db, make_staff):
    make_staff()
    login_staff(client)
    for _ in range(2):
        assert client.post("/api/decision-radar/analyze", json=RADAR).status_code == 200
    account = tool_account(db)
    assert account.credit_balance == 0
    assert account.total_reports_generated == 2
    assert len(client.get("/api/decision-radar/history").json()) == 2


def test_clients_still_spend_and_run_out_of_credits(client, db, make_user):
    user = make_user()
    user.credit_balance = 1
    db.commit()
    login_user(client)
    assert client.post("/api/decision-radar/analyze", json=RADAR).status_code == 200
    assert client.post("/api/decision-radar/analyze", json=RADAR).status_code == 403


def test_existing_client_account_with_the_staff_address_is_reused(client, db, make_user, make_staff):
    make_user(email="staff@atperf.com", user_id="old-account")
    make_staff()
    login_staff(client)
    assert client.get("/me").json()["user_id"] == "old-account"
    assert tool_account(db).user_id == "old-account"


def test_unverified_account_squatting_the_staff_address_is_taken_over(client, db, make_user, make_staff):
    squatter = make_user(email="staff@atperf.com", user_id="squatter")
    squatter.is_email_verified = 0
    db.commit()
    make_staff()
    login_staff(client)
    assert client.get("/me").json()["user_id"] == "squatter"
    # The squatter's password no longer opens the account.
    client.cookies.clear()
    res = client.post("/login", json={"email": "staff@atperf.com", "password": PASSWORD})
    assert res.status_code == 401


def test_suspended_staff_loses_tools_and_free_credits(client, db, make_staff):
    staff = make_staff()
    login_staff(client)
    assert client.get("/me").status_code == 200
    staff.status = "suspended"
    db.commit()
    assert client.get("/me").status_code == 401
    assert not security.has_unlimited_credits(tool_account(db), db)


def test_client_login_takes_priority_over_the_staff_account(client, make_user, make_staff):
    make_user()
    make_staff()
    login_staff(client)
    login_user(client)
    assert client.get("/me").json()["email"] == "user@client.com"


def test_tool_account_gives_no_admin_rights(client, db, make_user, make_staff):
    make_user(email="staff@atperf.com", role="super_admin", user_id="old-admin")
    make_user(email="other@client.com")
    make_staff(role="member")
    login_staff(client)
    # A staff "member" stays a member even if their reused client account was an admin.
    assert client.patch("/users/other@client.com", json={"status": "suspended"}).status_code == 403


def test_member_uses_maintenance_on_internal_data_only(client, db, make_user, make_staff):
    make_staff(email="lead@atperf.com", role="collaborator")
    login_staff(client, "lead@atperf.com")
    db.add(models.GCPCompany(company_id="acme", company_name="Acme", maintenance_pilot=1))
    db.commit()
    client.post("/api/maintenance/datasets/sample", json={"company_id": "acme"})
    client.cookies.clear()

    make_staff(role="member")
    login_staff(client)
    assert client.get("/api/maintenance/datasets").json() == []      # a client's data stays hidden
    own = client.post("/api/maintenance/datasets/sample", json={}).json()
    listed = client.get("/api/maintenance/datasets").json()
    assert [d["id"] for d in listed] == [own["id"]]
    assert listed[0]["company_id"] == security.INTERNAL_COMPANY_ID

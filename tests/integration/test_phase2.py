import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from cbs_portal.models.audit import AuditLog
from cbs_portal.models.banking import BankAccount
from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import Role, User
from cbs_portal.models.projects import Project, ProjectAssignment
from cbs_portal.models.vendors import Vendor
from cbs_portal.services.contractors import ContractorData, upsert_profile
from cbs_portal.services.users import create_user
from tests.integration.conftest import TEST_PASSWORD, csrf_from, log_in, make_user

NUMBER = "12345678904521"


def login(app, client, email, roles):
    make_user(app, email, roles)
    assert log_in(client, email).status_code == 303


def post(client, page, action, data):
    token = csrf_from(client, page)
    return client.post(action, data={**data, "csrf_token": token}, follow_redirects=False)


def user_id(app, email) -> uuid.UUID:
    with app.state.session_factory() as db:
        return db.scalar(select(User.id).where(User.email == email))


def make_contractor(app, email="jane@t.test", name="Jane Contractor") -> uuid.UUID:
    with app.state.session_factory() as db:
        user = create_user(db, email=email, full_name=name, password=TEST_PASSWORD,
                           roles=[Role.CONTRACTOR])
        upsert_profile(db, actor=user, user=user, data=ContractorData(
            legal_name=name, engagement_type="CONTRACT", default_currency="USD",
            start_date=date(2026, 1, 1),
            default_hourly_rate=Decimal("85.00")))
        db.commit()
        return user.id


def make_project(app, code="PRJ-1") -> uuid.UUID:
    with app.state.session_factory() as db:
        project = Project(code=code, name=f"Project {code}", status="ACTIVE", billable=True)
        db.add(project)
        db.commit()
        return project.id


def bank_form(contractor_id, number=NUMBER):
    return {
        "owner_type": "CONTRACTOR", "owner_id": str(contractor_id), "label": "CBS Ops",
        "bank_name": "Chase", "account_holder_name": "Jane Contractor",
        "account_type": "CHECKING", "country": "US", "currency": "USD",
        "account_number": number, "routing_or_sort": "", "iban": "", "swift_bic": "",
    }


def audit_actions(app, entity_type=None):
    with app.state.session_factory() as db:
        stmt = select(AuditLog.action)
        if entity_type:
            stmt = stmt.where(AuditLog.entity_type == entity_type)
        return set(db.scalars(stmt).all())


# ---- admin: users, profiles, vendors, projects ------------------------------

def test_admin_creates_contractor_with_profile_and_employee_code(app, client):
    login(app, client, "admin@t.test", [Role.ADMIN])
    response = post(client, "/admin/users/new", "/admin/users/new", {
        "email": "new.contractor@t.test", "full_name": "New Contractor",
        "password": TEST_PASSWORD, "roles": ["CONTRACTOR"], "timezone": "Asia/Kolkata",
        "legal_name": "New Contractor", "engagement_type": "CONTRACT",
        "status": "ACTIVE", "default_currency": "USD", "start_date": "2026-02-01",
        "default_hourly_rate": "90.00", "manager_user_id": "", "phone": "",
    })
    assert response.status_code == 303
    with app.state.session_factory() as db:
        profile = db.scalar(select(ContractorProfile).join(
            User, User.id == ContractorProfile.user_id).where(
            User.email == "new.contractor@t.test"))
        assert profile is not None
        assert profile.employee_code.startswith("CBS-C-")
    assert {"USER_CREATED", "CONTRACTOR_PROFILE_CREATED"} <= audit_actions(app)


def test_short_password_is_rejected(app, client):
    login(app, client, "admin@t.test", [Role.ADMIN])
    response = post(client, "/admin/users/new", "/admin/users/new", {
        "email": "weak@t.test", "full_name": "Weak", "password": "short", "roles": ["INTERNAL"],
        "timezone": "UTC",
    })
    assert response.status_code == 400
    assert "at least 12 characters" in response.text


def test_admin_cannot_remove_own_admin_role(app, client):
    login(app, client, "admin@t.test", [Role.ADMIN])
    me = user_id(app, "admin@t.test")
    response = post(client, f"/admin/users/{me}", f"/admin/users/{me}", {
        "full_name": "Admin", "is_active": "on", "roles": ["INTERNAL"], "timezone": "UTC",
    })
    assert response.status_code == 400
    assert "cannot remove your own admin role" in response.text


def test_non_admin_cannot_create_users(app, client):
    login(app, client, "internal@t.test", [Role.INTERNAL])
    assert client.get("/admin/users").status_code == 403
    response = client.post("/admin/users/new", data={"email": "x@t.test"})
    assert response.status_code == 403


def test_admin_creates_vendor_and_internal_cannot_see_vendors(app, client):
    login(app, client, "admin@t.test", [Role.ADMIN])
    response = post(client, "/admin/vendors/new", "/admin/vendors/new",
                    {"code": "acme", "name": "Acme Corp", "status": "ACTIVE"})
    assert response.status_code == 303
    with app.state.session_factory() as db:
        assert db.scalar(select(Vendor.code)) == "ACME"

    client.cookies.clear()
    login(app, client, "internal@t.test", [Role.INTERNAL])
    assert client.get("/admin/vendors").status_code == 403


def test_overlapping_assignment_is_rejected(app, client):
    contractor_id = make_contractor(app)
    project_id = make_project(app)
    login(app, client, "admin@t.test", [Role.ADMIN])
    page = f"/admin/projects/{project_id}"
    action = f"/admin/projects/{project_id}/assignments"

    first = post(client, page, action, {"user_id": str(contractor_id), "currency": "USD",
                                        "start_date": "2026-01-01", "end_date": "2026-06-30"})
    assert first.status_code == 303

    second = post(client, page, action, {"user_id": str(contractor_id), "currency": "USD",
                                         "start_date": "2026-03-01", "end_date": ""})
    assert second.status_code == 400
    assert "overlapping" in second.text

    with app.state.session_factory() as db:
        count = len(db.scalars(select(ProjectAssignment)).all())
        assert count == 1


def test_only_contractors_can_be_assigned(app, client):
    make_user(app, "internal@t.test", [Role.INTERNAL])
    internal_id = user_id(app, "internal@t.test")
    project_id = make_project(app)
    login(app, client, "admin@t.test", [Role.ADMIN])
    response = post(client, f"/admin/projects/{project_id}",
                    f"/admin/projects/{project_id}/assignments",
                    {"user_id": str(internal_id), "currency": "USD", "start_date": "2026-01-01"})
    assert response.status_code == 400
    assert "Choose a contractor" in response.text


# ---- contractor and internal visibility -------------------------------------

def test_contractor_sees_own_profile_only(app, client):
    own_id = make_contractor(app, "jane@t.test", "Jane Contractor")
    other_id = make_contractor(app, "other@t.test", "Other Contractor")
    assert log_in(client, "jane@t.test").status_code == 303
    page = client.get("/contractor/profile")
    assert page.status_code == 200
    assert "Jane Contractor" in page.text
    # Contractors use /contractor/profile; the internal area is closed to them, even for themselves.
    assert client.get(f"/internal/contractors/{own_id}").status_code == 403
    assert client.get(f"/internal/contractors/{other_id}").status_code == 403
    assert client.get("/internal/contractors").status_code == 403


def test_internal_views_any_profile_and_the_view_is_audited(app, client):
    contractor_id = make_contractor(app)
    login(app, client, "internal@t.test", [Role.INTERNAL])
    response = client.get(f"/internal/contractors/{contractor_id}")
    assert response.status_code == 200
    assert "Jane Contractor" in response.text
    assert "PROFILE_VIEWED" in audit_actions(app)


def test_approver_sees_profile_but_not_bank_accounts(app, client):
    contractor_id = make_contractor(app)
    login(app, client, "approver@t.test", [Role.APPROVER])
    response = client.get(f"/internal/contractors/{contractor_id}")
    assert response.status_code == 200
    assert "Bank accounts (masked)" not in response.text
    assert client.get("/internal/bank-accounts").status_code == 403


# ---- bank accounts ----------------------------------------------------------

def test_bank_account_is_masked_and_encrypted_at_rest(app, client):
    contractor_id = make_contractor(app)
    login(app, client, "internal@t.test", [Role.INTERNAL])
    response = post(client, "/internal/bank-accounts/new", "/internal/bank-accounts/new",
                    bank_form(contractor_id))
    assert response.status_code == 303

    listing = client.get("/internal/bank-accounts")
    assert "•••• 4521" in listing.text
    assert NUMBER not in listing.text
    profile_page = client.get(f"/internal/contractors/{contractor_id}")
    assert NUMBER not in profile_page.text
    assert "•••• 4521" in profile_page.text

    with app.state.session_factory() as db:
        account = db.scalar(select(BankAccount))
        assert account.account_number_last4 == "4521"
        assert NUMBER.encode() not in account.account_number_enc
        assert account.verification_status == "PENDING_VERIFICATION"
    assert NUMBER not in str(audit_actions(app, "BANK_ACCOUNT"))


def test_contractor_cannot_see_or_enter_bank_accounts(app, client):
    make_contractor(app)
    assert log_in(client, "jane@t.test").status_code == 303
    assert client.get("/internal/bank-accounts").status_code == 403
    assert client.get("/internal/bank-accounts/new").status_code == 403
    assert "Bank" not in client.get("/contractor/profile").text


def test_creator_cannot_verify_own_account(app, client):
    contractor_id = make_contractor(app)
    login(app, client, "internal@t.test", [Role.INTERNAL])
    post(client, "/internal/bank-accounts/new", "/internal/bank-accounts/new",
         bank_form(contractor_id))
    with app.state.session_factory() as db:
        account_id = db.scalar(select(BankAccount.id))

    response = post(client, "/internal/bank-accounts", f"/internal/bank-accounts/{account_id}/verify", {})
    assert response.status_code == 400
    assert "cannot verify it" in response.text
    with app.state.session_factory() as db:
        assert db.get(BankAccount, account_id).verification_status == "PENDING_VERIFICATION"


def test_a_colleague_can_verify_the_account(app, client):
    contractor_id = make_contractor(app)
    login(app, client, "internal@t.test", [Role.INTERNAL])
    post(client, "/internal/bank-accounts/new", "/internal/bank-accounts/new",
         bank_form(contractor_id))
    with app.state.session_factory() as db:
        account_id = db.scalar(select(BankAccount.id))

    client.cookies.clear()
    login(app, client, "internal2@t.test", [Role.INTERNAL])
    response = post(client, "/internal/bank-accounts", f"/internal/bank-accounts/{account_id}/verify", {})
    assert response.status_code == 303
    with app.state.session_factory() as db:
        account = db.get(BankAccount, account_id)
        assert account.verification_status == "VERIFIED"
        assert account.verified_by == user_id(app, "internal2@t.test")


def test_reveal_is_restricted_requires_reason_and_is_audited(app, client):
    contractor_id = make_contractor(app)
    login(app, client, "internal@t.test", [Role.INTERNAL])
    post(client, "/internal/bank-accounts/new", "/internal/bank-accounts/new",
         bank_form(contractor_id))
    with app.state.session_factory() as db:
        account_id = db.scalar(select(BankAccount.id))

    assert client.get(f"/internal/bank-accounts/{account_id}/reveal").status_code == 403

    client.cookies.clear()
    login(app, client, "finance@t.test", [Role.FINANCE])
    page = client.get(f"/internal/bank-accounts/{account_id}/reveal")
    assert page.status_code == 200
    no_reason = post(client, f"/internal/bank-accounts/{account_id}/reveal",
                     f"/internal/bank-accounts/{account_id}/reveal", {"reason": "x"})
    assert no_reason.status_code == 400
    assert NUMBER not in no_reason.text

    revealed = post(client, f"/internal/bank-accounts/{account_id}/reveal",
                    f"/internal/bank-accounts/{account_id}/reveal",
                    {"reason": "Payout for invoice CBS-INV-2026-000123"})
    assert revealed.status_code == 200
    assert NUMBER in revealed.text
    assert revealed.headers["cache-control"] == "no-store"

    with app.state.session_factory() as db:
        row = db.scalar(select(AuditLog).where(AuditLog.action == "BANK_ACCOUNT_REVEALED"))
        assert row.reason == "Payout for invoice CBS-INV-2026-000123"
        assert NUMBER not in str(row.before_data) + str(row.after_data)


def test_internal_cannot_reveal_even_with_a_valid_form(app, client):
    contractor_id = make_contractor(app)
    login(app, client, "internal@t.test", [Role.INTERNAL])
    post(client, "/internal/bank-accounts/new", "/internal/bank-accounts/new",
         bank_form(contractor_id))
    with app.state.session_factory() as db:
        account_id = db.scalar(select(BankAccount.id))
    response = client.post(f"/internal/bank-accounts/{account_id}/reveal",
                           data={"reason": "please", "csrf_token": "forged"})
    assert response.status_code == 403
    assert NUMBER not in response.text

"""Phase 5: vendor receipts, contractor payouts, reports and CSV export."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from cbs_portal.models.audit import AuditLog
from cbs_portal.models.identity import Role
from cbs_portal.models.invoices import Invoice
from cbs_portal.models.money import ContractorPayout, VendorReceipt
from cbs_portal.models.vendors import Vendor
from cbs_portal.security.errors import Forbidden
from cbs_portal.services import approvals, decisions, invoices, payouts, receipts, reports
from cbs_portal.services.bank_accounts import (
    BankAccountData,
    create_bank_account,
    verify_bank_account,
)
from cbs_portal.services.users import create_user
from tests.integration.conftest import TEST_PASSWORD, csrf_from, log_in, make_user
from tests.integration.test_phase3 import (  # noqa: F401  (world is a pytest fixture)
    _actor,
    _with_session,
    world,
)
from tests.integration.test_phase4 import (
    _admin_invoice_template,
    _approved_week,
    _create,
)

COMPANY_NUMBER = "99887766554433"
CONTRACTOR_NUMBER = "12345678904521"
VENDOR_NUMBER = "55544433322211"
TODAY = datetime.now(UTC).date()  # match the UTC timestamps the services store


def _account(db, app, *, actor, owner_type, label, currency, number, user_id=None,
             vendor_id=None):
    return create_bank_account(
        db, cipher=app.state.bank_cipher, actor=actor,
        data=BankAccountData(
            owner_type=owner_type, owner_user_id=user_id, owner_vendor_id=vendor_id,
            label=label, bank_name="Test Bank", account_holder_name="Holder",
            account_type="CHECKING", country="US", currency=currency, account_number=number,
            routing_or_sort=None, iban=None, swift_bic=None))


@pytest.fixture
def money(app, world):
    """Users for each money role, a CBS company account, a vendor with an account, and a
    verified contractor account for Jane."""
    with app.state.session_factory() as db:
        ops = create_user(db, email="ops@t.test", full_name="Ops", password=TEST_PASSWORD,
                          roles=[Role.INTERNAL])
        fin = create_user(db, email="fin@t.test", full_name="Finance", password=TEST_PASSWORD,
                          roles=[Role.FINANCE])
        db.commit()
        admin = _actor(db, world["admin"])
        company = _account(db, app, actor=ops, owner_type="COMPANY", label="CBS Operating",
                           currency="USD", number=COMPANY_NUMBER)
        db.commit()
        verify_bank_account(db, actor=admin, account=company)
        vendor = Vendor(code="ACME", name="Acme Corp", status="ACTIVE")
        db.add(vendor)
        db.flush()
        vendor_account = _account(db, app, actor=ops, owner_type="VENDOR", label="Acme main",
                                  currency="USD", number=VENDOR_NUMBER, vendor_id=vendor.id)
        contractor_account = _account(db, app, actor=ops, owner_type="CONTRACTOR",
                                      label="Jane personal", currency="USD",
                                      number=CONTRACTOR_NUMBER, user_id=world["contractor"])
        db.commit()
        verify_bank_account(db, actor=admin, account=contractor_account)
        db.commit()
        return {"ops": ops.id, "fin": fin.id, "company": company.id, "vendor": vendor.id,
                "vendor_account": vendor_account.id, "contractor_account": contractor_account.id}


def _unverified_contractor_account(app, world, money):
    with app.state.session_factory() as db:
        ops = _actor(db, money["ops"])
        account = _account(db, app, actor=ops, owner_type="CONTRACTOR", label="Pending",
                           currency="USD", number="11112222333344",
                           user_id=world["contractor"])
        db.commit()
        return account.id


def _invoice_approved(app, world):
    """An approved invoice for 680.00 USD (8 hours at 85.00): TDS 68.00, net pay 612.00."""
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Finance", "ANY", [world["a2"]])])
    inv_id = _create(app, world)

    def submit(db):
        invoices.submit(db, actor=_actor(db, world["contractor"]), invoice_id=inv_id)
    _with_session(app, submit)

    def approve(db):
        task = approvals.open_tasks_for(db, _actor(db, world["a2"]))[0]
        decisions.decide(db, actor=_actor(db, world["a2"]), task_id=task.id,
                         decision="APPROVED", comment=None)
    _with_session(app, approve)
    return inv_id


def _invoice(app, inv_id):
    with app.state.session_factory() as db:
        inv = db.get(Invoice, inv_id)
        db.expunge_all()
        return inv


def _record_receipt(app, money, *, amount="250.00", reference="WIRE-1", currency="USD",
                    received_into=None):
    def go(db):
        return receipts.record_receipt(
            db, actor=_actor(db, money["ops"]), vendor_id=money["vendor"], project_id=None,
            amount=amount, currency=currency, received_on=TODAY, method="WIRE",
            received_into_account_id=received_into or money["company"],
            paid_from_account_id=money["vendor_account"], external_reference=reference).id
    return _with_session(app, go)


def _plan(app, money, inv_id, amount, *, paid_to=None):
    def go(db):
        return payouts.plan_payout(
            db, actor=_actor(db, money["fin"]), invoice_id=inv_id, amount=amount,
            method="ACH", paid_from_account_id=money["company"],
            paid_to_account_id=paid_to or money["contractor_account"]).id
    return _with_session(app, go)


def _mark_paid(app, money, payout_id, *, when=None, reference="BANK-REF-9"):
    def go(db):
        payouts.mark_paid(db, actor=_actor(db, money["fin"]), payout_id=payout_id,
                          paid_at=when or datetime.now(UTC) - timedelta(hours=1),
                          external_reference=reference)
    _with_session(app, go)


def _payout(app, payout_id) -> ContractorPayout:
    with app.state.session_factory() as db:
        p = db.get(ContractorPayout, payout_id)
        db.expunge_all()
        return p


def _receipt(app, receipt_id) -> VendorReceipt:
    with app.state.session_factory() as db:
        r = db.get(VendorReceipt, receipt_id)
        db.expunge_all()
        return r


# ---- vendor receipts ---------------------------------------------------------

def test_receipt_is_recorded_with_masked_snapshot_then_reconciled_and_voided(app, world, money):
    rid = _record_receipt(app, money)
    r = _receipt(app, rid)
    assert r.status == "RECORDED"
    assert r.receipt_number.startswith("RCPT-")
    assert r.bank_snapshot["received_into"]["last4"] == "4433"
    assert VENDOR_NUMBER not in str(r.bank_snapshot)
    assert COMPANY_NUMBER not in str(r.bank_snapshot)

    _with_session(app, lambda db: receipts.reconcile(
        db, actor=_actor(db, money["ops"]), receipt_id=rid))
    assert _receipt(app, rid).status == "RECONCILED"

    with pytest.raises(ValueError, match="at least 5"):
        _with_session(app, lambda db: receipts.void(
            db, actor=_actor(db, money["ops"]), receipt_id=rid, reason="oops"))
    _with_session(app, lambda db: receipts.void(
        db, actor=_actor(db, money["ops"]), receipt_id=rid,
        reason="Recorded against the wrong vendor"))
    voided = _receipt(app, rid)
    assert voided.status == "VOIDED"
    assert voided.void_reason == "Recorded against the wrong vendor"


def test_same_bank_reference_cannot_be_recorded_twice_for_a_vendor(app, world, money):
    _record_receipt(app, money, reference="DUP-1")
    with pytest.raises(ValueError, match="already recorded"):
        _record_receipt(app, money, reference="DUP-1")


def test_receipt_needs_a_company_account_in_the_same_currency(app, world, money):
    with pytest.raises(ValueError, match="company account"):
        _record_receipt(app, money, received_into=money["vendor_account"], reference="A")
    with pytest.raises(ValueError, match="holds USD"):
        _record_receipt(app, money, currency="EUR", reference="B")


def test_paying_account_must_belong_to_the_vendor(app, world, money):
    def go(db):
        return receipts.record_receipt(
            db, actor=_actor(db, money["ops"]), vendor_id=money["vendor"], project_id=None,
            amount="10", currency="USD", received_on=TODAY, method="ACH",
            received_into_account_id=money["company"],
            paid_from_account_id=money["contractor_account"], external_reference=None)
    with pytest.raises(ValueError, match="this vendor"):
        _with_session(app, go)


def test_finance_cannot_record_receipts(app, world, money):
    def go(db):
        return receipts.record_receipt(
            db, actor=_actor(db, money["fin"]), vendor_id=money["vendor"], project_id=None,
            amount="10", currency="USD", received_on=TODAY, method="ACH",
            received_into_account_id=money["company"], paid_from_account_id=None,
            external_reference=None)
    with pytest.raises(Forbidden):
        _with_session(app, go)


# ---- contractor payouts ------------------------------------------------------

def test_planning_a_payout_moves_the_invoice_to_payment_in_progress(app, world, money):
    inv_id = _invoice_approved(app, world)
    pid = _plan(app, money, inv_id, "612.00")
    assert _payout(app, pid).status == "PLANNED"
    assert _payout(app, pid).payment_number.startswith("PAY-")
    assert _invoice(app, inv_id).status == "PAYMENT_IN_PROGRESS"
    assert CONTRACTOR_NUMBER not in str(_payout(app, pid).bank_snapshot)


def test_cannot_plan_more_than_the_balance_due(app, world, money):
    inv_id = _invoice_approved(app, world)
    with pytest.raises(ValueError, match="balance"):
        _plan(app, money, inv_id, "700.00")
    _plan(app, money, inv_id, "300.00")
    _plan(app, money, inv_id, "312.00")
    with pytest.raises(ValueError, match="balance"):
        _plan(app, money, inv_id, "0.01")


def test_payout_needs_a_verified_contractor_account_in_the_invoice_currency(app, world, money):
    inv_id = _invoice_approved(app, world)
    pending = _unverified_contractor_account(app, world, money)
    with pytest.raises(ValueError, match="verified"):
        _plan(app, money, inv_id, "100.00", paid_to=pending)


def test_only_approved_invoices_can_be_paid(app, world, money):
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Finance", "ANY", [world["a2"]])])
    draft = _create(app, world)
    with pytest.raises(ValueError, match="approved invoice"):
        _plan(app, money, draft, "10.00")


def test_marking_the_full_amount_paid_marks_the_invoice_paid(app, world, money):
    inv_id = _invoice_approved(app, world)
    pid = _plan(app, money, inv_id, "612.00")
    _mark_paid(app, money, pid)
    inv = _invoice(app, inv_id)
    assert _payout(app, pid).status == "PAID"
    assert inv.status == "PAID"
    assert inv.amount_paid == Decimal("612.00")
    assert inv.paid_at is not None


def test_partial_payments_keep_the_invoice_in_progress(app, world, money):
    inv_id = _invoice_approved(app, world)
    first = _plan(app, money, inv_id, "300.00")
    _mark_paid(app, money, first)
    inv = _invoice(app, inv_id)
    assert inv.status == "PAYMENT_IN_PROGRESS"
    assert inv.amount_paid == Decimal("300.00")
    assert inv.paid_at is None


def test_paid_date_cannot_be_in_the_future(app, world, money):
    inv_id = _invoice_approved(app, world)
    pid = _plan(app, money, inv_id, "100.00")
    with pytest.raises(ValueError, match="future"):
        _mark_paid(app, money, pid, when=datetime.now(UTC) + timedelta(days=2))


def test_voiding_the_last_planned_payout_returns_the_invoice_to_approved(app, world, money):
    inv_id = _invoice_approved(app, world)
    pid = _plan(app, money, inv_id, "100.00")
    _with_session(app, lambda db: payouts.void(
        db, actor=_actor(db, money["fin"]), payout_id=pid, reason="Entered twice"))
    assert _payout(app, pid).status == "VOIDED"
    assert _invoice(app, inv_id).status == "APPROVED"


def test_a_paid_payout_cannot_be_voided(app, world, money):
    inv_id = _invoice_approved(app, world)
    pid = _plan(app, money, inv_id, "100.00")
    _mark_paid(app, money, pid)
    with pytest.raises(ValueError, match="cannot be voided"):
        _with_session(app, lambda db: payouts.void(
            db, actor=_actor(db, money["fin"]), payout_id=pid, reason="Mistake"))


def test_only_finance_plans_payouts(app, world, money):
    inv_id = _invoice_approved(app, world)
    with pytest.raises(Forbidden):
        _with_session(app, lambda db: payouts.plan_payout(
            db, actor=_actor(db, money["ops"]), invoice_id=inv_id, amount="10",
            method="ACH", paid_from_account_id=money["company"],
            paid_to_account_id=money["contractor_account"]))


# ---- reports -----------------------------------------------------------------

def test_reports_summarise_money_and_exports_are_audited(app, world, money):
    inv_id = _invoice_approved(app, world)
    _record_receipt(app, money, amount="125.50", reference="R-1")
    pid = _plan(app, money, inv_id, "612.00")
    _mark_paid(app, money, pid)

    with app.state.session_factory() as db:
        ops = _actor(db, money["ops"])
        receivables = reports.build(db, ops, "receivables", TODAY.replace(day=1), TODAY)
        paid = reports.build(db, ops, "payouts", TODAY.replace(day=1), TODAY)
        invoices_report = reports.build(db, ops, "invoices", TODAY.replace(day=1), TODAY)
    assert receivables.rows[0][0] == "Acme Corp"
    assert receivables.rows[0][4] == "125.50"
    assert paid.rows[0][0] == "CBS Operating"
    assert paid.rows[0][4] == "612.00"
    assert invoices_report.rows[0][3] == "PAID"

    with app.state.session_factory() as db:
        text = reports.export(db, _actor(db, money["ops"]), "payouts",
                              TODAY.replace(day=1), TODAY)
        db.commit()
        actions = set(db.scalars(select(AuditLog.action)).all())
    assert text.splitlines()[0].startswith("Paying account,")
    assert "REPORT_EXPORTED" in actions


def test_hours_report_splits_invoiced_and_unbilled_hours(app, world, money):
    _invoice_approved(app, world)  # 8 hours, all invoiced
    with app.state.session_factory() as db:
        rows = reports.build(db, _actor(db, money["ops"]), "hours",
                             date(2026, 12, 1), date(2026, 12, 31)).rows
    assert rows == [["PRJ-1", "Project 1", "8.00", "8.00", "0.00"]]


def test_contractor_cannot_build_money_reports(app, world, money):
    with app.state.session_factory() as db, pytest.raises(Forbidden):
        reports.build(db, _actor(db, world["contractor"]), "hours", TODAY, TODAY)


# ---- HTTP --------------------------------------------------------------------

def _login(app, client, email, roles=None):
    if roles is not None:
        make_user(app, email, roles)
    assert log_in(client, email).status_code == 303


def _post(client, page, action, data):
    token = csrf_from(client, page)
    return client.post(action, data={**data, "csrf_token": token}, follow_redirects=False)


def test_money_pages_follow_the_role_matrix(app, client, world, money):
    from fastapi.testclient import TestClient

    _login(app, client, "fin@t.test")
    assert client.get("/internal/payouts/new").status_code == 200
    assert client.get("/internal/reports").status_code == 200
    csv_resp = client.get("/internal/reports/payouts.csv?start=2026-01-01&end=2026-12-31")
    assert csv_resp.status_code == 200
    assert csv_resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in csv_resp.headers["content-disposition"]

    ops = TestClient(app)
    _login(app, ops, "ops@t.test")
    assert ops.get("/internal/receipts/new").status_code == 200
    assert ops.get("/internal/payouts/new").status_code == 403
    assert ops.get("/internal/payouts").status_code == 200

    contractor = TestClient(app)
    _login(app, contractor, "jane@t.test")
    assert contractor.get("/internal/receipts").status_code == 403
    assert contractor.get("/internal/reports").status_code == 403


def test_owner_sees_payouts_without_bank_details(app, client, world, money):
    inv_id = _invoice_approved(app, world)
    pid = _plan(app, money, inv_id, "612.00")
    _mark_paid(app, money, pid)
    _login(app, client, "jane@t.test")
    page = client.get(f"/contractor/invoices/{inv_id}")
    assert page.status_code == 200
    assert _payout(app, pid).payment_number in page.text
    assert "CBS Operating" not in page.text
    assert "Paid from" not in page.text


def test_plan_payout_form_round_trip_over_http(app, client, world, money):
    inv_id = _invoice_approved(app, world)
    _login(app, client, "fin@t.test")
    page = client.get(f"/internal/payouts/new?invoice_id={inv_id}")
    assert page.status_code == 200
    assert "balance still due" in page.text
    resp = _post(client, f"/internal/payouts/new?invoice_id={inv_id}", "/internal/payouts/new", {
        "invoice_id": str(inv_id), "amount": "612.00", "method": "ACH",
        "paid_from_account_id": str(money["company"]),
        "paid_to_account_id": str(money["contractor_account"])})
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/internal/payouts/")
    assert _invoice(app, inv_id).status == "PAYMENT_IN_PROGRESS"


def test_tds_is_ten_percent_of_subtotal_and_payouts_pay_net_pay(app, world, money):
    inv_id = _invoice_approved(app, world)
    inv = _invoice(app, inv_id)
    assert inv.subtotal == Decimal("680.00")
    assert inv.tds_amount == Decimal("68.00")
    assert inv.total_amount == Decimal("680.00")
    assert inv.net_payable == Decimal("612.00")
    with pytest.raises(ValueError, match="balance"):
        _plan(app, money, inv_id, "612.01")
    pid = _plan(app, money, inv_id, "612.00")
    _mark_paid(app, money, pid)
    assert _invoice(app, inv_id).status == "PAID"

"""Phase 4: invoices built from approved hours, edited until approved, approved through the engine."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from cbs_portal.models.approvals import ApprovalInstance
from cbs_portal.models.identity import Role, User
from cbs_portal.models.invoices import Invoice, InvoiceLine, InvoiceRevision
from cbs_portal.models.timesheets import Timesheet
from cbs_portal.models.workflow import WorkflowEvent
from cbs_portal.security.errors import Forbidden
from cbs_portal.services import approvals, decisions, invoices, timesheets
from cbs_portal.services.contractors import ContractorData, upsert_profile
from cbs_portal.services.users import create_user
from tests.integration.conftest import TEST_PASSWORD, csrf_from, log_in, make_user
from tests.integration.test_phase3 import (  # noqa: F401  (world is a pytest fixture)
    MONDAY,
    _actor,
    _decide,
    _submitted_week,
    _template,
    _with_session,
    world,
)

END = date(2026, 12, 31)


def _invoice_chain(db, admin_id, steps, *, default=True, name="Invoice chain"):
    admin = db.get(User, admin_id)
    template = approvals.create_template(db, actor=admin, name=name, entity_type="INVOICE",
                                         is_default=default, contractor_user_id=None,
                                         project_id=None)
    for step_name, rule, approver_ids in steps:
        approvals.add_step(db, actor=admin, template=template, name=step_name, rule=rule,
                           approver_ids=approver_ids)
    db.flush()
    return template


def _approved_week(app, w, hours="8"):
    """A timesheet with one entry, approved through a one-approver chain."""
    _with_session(app, lambda db: _template(db, w["admin"], [("Lead", "ANY", [w["a1"]])]))
    ts = _submitted_week(app, w, hours=hours)
    _decide(app, w["a1"], ts, "APPROVED")
    return ts


def _eligible_ids(app, w):
    with app.state.session_factory() as db:
        return [e.id for e in invoices.eligible_entries(db, w["contractor"], MONDAY, END)]


def _create(app, w, entry_ids=None):
    ids = entry_ids if entry_ids is not None else _eligible_ids(app, w)

    def go(db):
        return invoices.create_invoice(db, actor=_actor(db, w["contractor"]), start=MONDAY,
                                       end=END, entry_ids=ids, notes="June work").id
    return _with_session(app, go)


def _invoice(app, invoice_id) -> Invoice:
    with app.state.session_factory() as db:
        inv = db.get(Invoice, invoice_id)
        db.expunge_all()
        return inv


def _status(app, invoice_id):
    return _invoice(app, invoice_id).status


def _run(app, fn):
    return _with_session(app, fn)


def _admin_invoice_template(app, w, steps, default=True):
    return _with_session(app, lambda db: _invoice_chain(
        db, w["admin"], steps, default=default).id)


# ---- builder ----------------------------------------------------------------

def test_builder_offers_only_approved_hours(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [("Lead", "ANY", [world["a1"]])]))
    # submitted but not yet approved: must not be offered
    _submitted_week(app, world, hours="5")
    assert _eligible_ids(app, world) == []

    _decide(app, world["a1"], _submitted_timesheet_id(app, world), "APPROVED")
    assert len(_eligible_ids(app, world)) == 1


def _submitted_timesheet_id(app, world):
    with app.state.session_factory() as db:
        return db.scalar(select(Timesheet.id).where(Timesheet.status == "SUBMITTED"))


def test_invoice_lines_are_priced_from_the_assignment_and_totalled(app, world):
    _approved_week(app, world, hours="8")
    inv_id = _create(app, world)
    inv = _invoice(app, inv_id)
    assert inv.invoice_number.startswith("CBS-INV-2026-")
    assert inv.status == "DRAFT"
    assert inv.currency == "USD"
    assert len(inv.lines) == 1
    line = inv.lines[0]
    assert line.line_type == "TIMESHEET"
    assert line.quantity == Decimal("8.00")
    assert line.unit_rate == Decimal("85.00")
    assert line.amount == Decimal("680.00")
    assert inv.total_amount == Decimal("680.00")


def test_hours_are_billed_only_once(app, world):
    _approved_week(app, world, hours="8")
    _create(app, world)
    with pytest.raises(ValueError):
        _create(app, world)  # the same hours are no longer offered
    assert _eligible_ids(app, world) == []


def test_removing_a_line_frees_the_hours(app, world):
    _approved_week(app, world, hours="8")
    inv_id = _create(app, world)
    line_id = _invoice(app, inv_id).lines[0].id

    def remove(db):
        invoices.remove_line(db, actor=_actor(db, world["contractor"]), invoice_id=inv_id,
                             line_id=line_id)
    _run(app, remove)
    assert _invoice(app, inv_id).total_amount == Decimal("0.00")
    assert len(_eligible_ids(app, world)) == 1


def test_adjustment_adds_to_the_total(app, world):
    _approved_week(app, world, hours="8")
    inv_id = _create(app, world)

    def add(db):
        invoices.add_adjustment(db, actor=_actor(db, world["contractor"]), invoice_id=inv_id,
                                description="Equipment reimbursement", amount="250.00")
    _run(app, add)
    inv = _invoice(app, inv_id)
    assert inv.subtotal == Decimal("930.00")
    assert inv.total_amount == Decimal("930.00")


def test_adjustment_needs_a_positive_amount(app, world):
    _approved_week(app, world, hours="8")
    inv_id = _create(app, world)
    with pytest.raises(ValueError):
        _run(app, lambda db: invoices.add_adjustment(
            db, actor=_actor(db, world["contractor"]), invoice_id=inv_id,
            description="Oops", amount="-5"))


# ---- submit, approve, lock ---------------------------------------------------

def test_submit_then_approval_locks_the_invoice(app, world):
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Finance", "ANY", [world["a2"]])])
    inv_id = _create(app, world)

    _run(app, lambda db: invoices.submit(db, actor=_actor(db, world["contractor"]),
                                         invoice_id=inv_id))
    inv = _invoice(app, inv_id)
    assert inv.status == "SUBMITTED"
    assert inv.submitted_at is not None
    assert inv.current_instance_id is not None

    def approve(db):
        task = approvals.open_tasks_for(db, _actor(db, world["a2"]))[0]
        return decisions.decide(db, actor=_actor(db, world["a2"]), task_id=task.id,
                                decision="APPROVED", comment=None)
    assert _run(app, approve).result == "APPROVED"
    inv = _invoice(app, inv_id)
    assert inv.status == "APPROVED"
    assert inv.approved_at is not None

    # the service refuses edits once approved
    with pytest.raises(ValueError, match="can no longer be changed"):
        _run(app, lambda db: invoices.add_adjustment(
            db, actor=_actor(db, world["contractor"]), invoice_id=inv_id,
            description="Late", amount="10"))

    # and the database refuses direct edits to its lines
    with app.state.session_factory() as db:
        line = db.scalar(select(InvoiceLine).where(InvoiceLine.invoice_id == inv_id))
        line.description = "changed behind the app's back"
        with pytest.raises(DBAPIError, match="locked"):
            db.flush()
        db.rollback()


def test_edit_during_review_restarts_the_active_step(app, world):
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Both", "ALL", [world["a1"], world["a2"]])])
    inv_id = _create(app, world)
    _run(app, lambda db: invoices.submit(db, actor=_actor(db, world["contractor"]),
                                         invoice_id=inv_id))
    _run(app, lambda db: decisions.decide(
        db, actor=_actor(db, world["a1"]),
        task_id=approvals.open_tasks_for(db, _actor(db, world["a1"]))[0].id,
        decision="APPROVED", comment=None))

    _run(app, lambda db: invoices.add_adjustment(
        db, actor=_actor(db, world["contractor"]), invoice_id=inv_id,
        description="Extra", amount="20"))

    inv = _invoice(app, inv_id)
    assert inv.status == "SUBMITTED"
    with app.state.session_factory() as db:
        inst = db.get(ApprovalInstance, inv.current_instance_id)
        chain = approvals.chain_view(db, inst)
        decisions_now = [t["decision"] for t in chain[0]["tasks"]]
        comments = [e.comment for e in db.scalars(select(WorkflowEvent).where(
            WorkflowEvent.entity_id == inv_id)).all()]
    assert decisions_now == ["PENDING", "PENDING"]
    assert any(c and "restarted" in c for c in comments)


def test_returned_invoice_roundtrip_records_revisions_and_new_round(app, world):
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Lead", "ANY", [world["a1"]])])
    inv_id = _create(app, world)
    _run(app, lambda db: invoices.submit(db, actor=_actor(db, world["contractor"]),
                                         invoice_id=inv_id))

    def return_it(db):
        task = approvals.open_tasks_for(db, _actor(db, world["a1"]))[0]
        return decisions.decide(db, actor=_actor(db, world["a1"]), task_id=task.id,
                                decision="RETURNED", comment="Please add the receipt")
    _run(app, return_it)
    inv = _invoice(app, inv_id)
    assert inv.status == "RETURNED"
    assert inv.decision_comment == "Please add the receipt"

    _run(app, lambda db: invoices.add_adjustment(
        db, actor=_actor(db, world["contractor"]), invoice_id=inv_id,
        description="Receipt fee", amount="15"))
    _run(app, lambda db: invoices.submit(db, actor=_actor(db, world["contractor"]),
                                         invoice_id=inv_id))
    inv = _invoice(app, inv_id)
    assert inv.status == "SUBMITTED"
    assert inv.decision_comment is None
    with app.state.session_factory() as db:
        rounds = db.scalars(select(ApprovalInstance.round_no).where(
            ApprovalInstance.entity_id == inv_id)).all()
        reasons = [r.reason for r in db.scalars(select(InvoiceRevision).where(
            InvoiceRevision.invoice_id == inv_id).order_by(InvoiceRevision.revision_no)).all()]
    assert sorted(rounds) == [1, 2]
    assert reasons[0] == "CREATED"
    assert reasons[-1] == "RESUBMITTED"


def test_rejection_releases_the_hours(app, world):
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Lead", "ANY", [world["a1"]])])
    inv_id = _create(app, world)
    _run(app, lambda db: invoices.submit(db, actor=_actor(db, world["contractor"]),
                                         invoice_id=inv_id))

    def reject(db):
        task = approvals.open_tasks_for(db, _actor(db, world["a1"]))[0]
        return decisions.decide(db, actor=_actor(db, world["a1"]), task_id=task.id,
                                decision="REJECTED", comment="Not billable")
    _run(app, reject)
    inv = _invoice(app, inv_id)
    assert inv.status == "REJECTED"
    assert inv.lines == []
    assert invoices.bucket_for(inv.status) == "closed"
    assert len(_eligible_ids(app, world)) == 1  # the hours can be billed again


def test_cancel_releases_the_hours(app, world):
    _approved_week(app, world, hours="8")
    inv_id = _create(app, world)
    _run(app, lambda db: invoices.cancel(db, actor=_actor(db, world["contractor"]),
                                         invoice_id=inv_id))
    inv = _invoice(app, inv_id)
    assert inv.status == "CANCELLED"
    assert inv.cancelled_at is not None
    assert len(_eligible_ids(app, world)) == 1


def test_withdraw_returns_the_invoice_to_draft_and_it_is_editable(app, world):
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Lead", "ANY", [world["a1"]])])
    inv_id = _create(app, world)
    _run(app, lambda db: invoices.submit(db, actor=_actor(db, world["contractor"]),
                                         invoice_id=inv_id))
    _run(app, lambda db: invoices.withdraw(db, actor=_actor(db, world["contractor"]),
                                           invoice_id=inv_id))
    inv = _invoice(app, inv_id)
    assert inv.status == "DRAFT"
    assert inv.current_instance_id is None
    with app.state.session_factory() as db:
        assert approvals.open_round_for(db, "INVOICE", inv_id) is None
    _run(app, lambda db: invoices.add_adjustment(
        db, actor=_actor(db, world["contractor"]), invoice_id=inv_id,
        description="Fix", amount="5"))


def test_submit_needs_a_chain(app, world):
    _approved_week(app, world, hours="8")
    inv_id = _create(app, world)  # no INVOICE chain exists yet
    with pytest.raises(ValueError, match="No approval chain"):
        _run(app, lambda db: invoices.submit(db, actor=_actor(db, world["contractor"]),
                                             invoice_id=inv_id))


# ---- timesheet corrections and billed hours ---------------------------------

def test_timesheet_cannot_be_reopened_while_its_hours_are_billed(app, world):
    ts = _approved_week(app, world, hours="8")
    _create(app, world)
    with pytest.raises(ValueError, match="on an invoice"):
        _run(app, lambda db: timesheets.admin_reopen(
            db, actor=_actor(db, world["admin"]), timesheet=db.get(Timesheet, ts),
            reason="Correct the hours"))


# ---- reading and visibility -------------------------------------------------

def test_buckets_group_statuses_for_the_tabs(app, world):
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Lead", "ANY", [world["a1"]])])
    _create(app, world)  # draft
    with app.state.session_factory() as db:
        counts = invoices.bucket_counts(db, world["contractor"])
    assert counts == {"draft": 1, "in_progress": 0, "paid": 0, "closed": 0}


def test_progress_text_shows_step_and_approvals(app, world):
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Lead", "ANY", [world["a1"]]),
                                         ("Finance", "ALL", [world["a2"], world["a3"]])])
    inv_id = _create(app, world)
    _run(app, lambda db: invoices.submit(db, actor=_actor(db, world["contractor"]),
                                         invoice_id=inv_id))
    with app.state.session_factory() as db:
        text_value = invoices.progress_text(db, db.get(Invoice, inv_id))
    assert text_value == "Step 1 of 2: Lead, 0 of 1 approved"


def test_contractor_cannot_open_another_contractors_invoice(app, world):
    _approved_week(app, world, hours="8")
    inv_id = _create(app, world)
    with app.state.session_factory() as db:
        make_other = create_user(db, email="other@t.test", full_name="Other",
                                 password=TEST_PASSWORD, roles=[Role.CONTRACTOR])
        upsert_profile(db, actor=make_other, user=make_other, data=ContractorData(
            legal_name="Other", engagement_type="CONTRACT", default_currency="USD",
            start_date=date(2026, 1, 1)))
        db.commit()
        other = make_other.id
    with app.state.session_factory() as db, pytest.raises(Forbidden):
        invoices.get_invoice_for_viewer(db, db.get(User, other), inv_id)


def test_internal_view_is_read_only_and_audited(app, world):
    from cbs_portal.models.audit import AuditLog
    _approved_week(app, world, hours="8")
    inv_id = _create(app, world)
    with app.state.session_factory() as db:
        viewer = _actor(db, world["admin"])
        invoices.get_invoice_for_viewer(db, viewer, inv_id)
        db.commit()
        actions = set(db.scalars(select(AuditLog.action)).all())
    assert "INVOICE_VIEWED" in actions


# ---- HTTP -------------------------------------------------------------------

def _login(app, client, email, roles=None):
    if roles is not None:
        make_user(app, email, roles)
    assert log_in(client, email).status_code == 303


def _post(client, page, action, data):
    token = csrf_from(client, page)
    return client.post(action, data={**data, "csrf_token": token}, follow_redirects=False)


def test_contractor_builds_and_submits_an_invoice_over_http(app, client, world):
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Lead", "ANY", [world["a1"]])])
    _login(app, client, "jane@t.test")

    page = client.get("/contractor/invoices/new?start=2026-12-07&end=2026-12-31")
    assert page.status_code == 200
    assert "PRJ-1" in page.text

    created = _post(client, "/contractor/invoices/new", "/contractor/invoices", {
        "period_start": "2026-12-07", "period_end": "2026-12-31",
        "entry_ids": _eligible_ids(app, world), "notes": "June"})
    assert created.status_code == 303
    inv_id = uuid_from_location(created.headers["location"])

    detail = client.get(f"/contractor/invoices/{inv_id}")
    assert detail.status_code == 200
    assert "680.00" in detail.text

    submitted = _post(client, f"/contractor/invoices/{inv_id}",
                      f"/contractor/invoices/{inv_id}/submit", {})
    assert submitted.status_code == 303
    assert _status(app, inv_id) == "SUBMITTED"

    listing = client.get("/contractor/invoices?bucket=in_progress")
    assert listing.status_code == 200
    assert "Step 1 of 1" in listing.text


def uuid_from_location(location: str):
    import uuid
    return uuid.UUID(location.split("/contractor/invoices/")[1].split("?")[0])


def test_invoice_pages_are_role_restricted(app, client, world):
    from fastapi.testclient import TestClient

    _login(app, client, "jane@t.test")
    assert client.get("/internal/invoices").status_code == 403
    ops = TestClient(app)
    _login(app, ops, "ops@t.test", [Role.INTERNAL])
    assert ops.get("/contractor/invoices").status_code == 403
    assert ops.get("/internal/invoices").status_code == 200

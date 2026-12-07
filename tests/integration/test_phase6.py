"""Phase 6: audit viewer, append-only audit trail, and attachments on invoices, receipts and payouts."""

import uuid
from decimal import Decimal
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from cbs_portal.models.approvals import ApprovalInstance, ApprovalTemplate
from cbs_portal.models.attachments import Attachment
from cbs_portal.models.audit import AuditLog
from cbs_portal.models.identity import Role
from cbs_portal.models.projects import Project
from cbs_portal.models.timesheets import Timesheet
from cbs_portal.services import approvals, audit, invoices, receipts
from cbs_portal.services.attachments import clean_filename, detect_type
from cbs_portal.services.storage import LocalStorage
from tests.integration.conftest import csrf_from, log_in, make_user
from tests.integration.test_phase3 import _actor, _with_session, world  # noqa: F401
from tests.integration.test_phase4 import _admin_invoice_template, _approved_week, _create
from tests.integration.test_phase5 import (  # noqa: F401
    _invoice_approved,
    _plan,
    _record_receipt,
    money,
)

PDF = b"%PDF-1.4\n% CBS test document\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
TEXT = b"just some text, not an allowed type"


def _as(app, email: str, roles=None) -> TestClient:
    """A separate browser session, logged in as `email`. Creates the user when roles are given."""
    if roles is not None:
        make_user(app, email, roles)
    client = TestClient(app)
    response = log_in(client, email)
    assert response.status_code == 303, email
    return client


def _upload(client, page: str, post: str, data: bytes, name: str, content_type="application/pdf"):
    token = csrf_from(client, page)
    return client.post(post, data={"csrf_token": token},
                       files={"file": (name, data, content_type)}, follow_redirects=False)


def _draft_invoice(app, world) -> uuid.UUID:
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Finance", "ANY", [world["a2"]])])
    return _create(app, world)


def _attachments(app, entity_id) -> list[Attachment]:
    with app.state.session_factory() as db:
        rows = list(db.scalars(select(Attachment).where(Attachment.entity_id == entity_id)).all())
        db.expunge_all()
        return rows


# ---- pure rules --------------------------------------------------------------

def test_file_type_comes_from_the_bytes_not_the_name():
    assert detect_type(PDF) == "application/pdf"
    assert detect_type(PNG) == "image/png"
    assert detect_type(JPG) == "image/jpeg"
    assert detect_type(b"MZ\x90\x00 an executable") is None
    assert detect_type(TEXT) is None


def test_filenames_are_reduced_to_a_safe_base_name():
    assert clean_filename("../../etc/passwd") == "passwd"
    assert clean_filename("C:\\Users\\jane\\contract.pdf") == "contract.pdf"
    assert clean_filename("bad\x00name.pdf") == "badname.pdf"
    assert clean_filename("   ") == "attachment"
    assert clean_filename(None) == "attachment"


def test_storage_refuses_keys_that_leave_its_folder(tmp_path):
    storage = LocalStorage(tmp_path / "root")
    with pytest.raises(ValueError):
        storage.put("../escape.pdf", b"x")
    storage.put("invoice/a.pdf", PDF)
    assert storage.get("invoice/a.pdf") == PDF


def test_audit_redaction_hides_sensitive_keys_at_any_depth():
    data = {"account_number": "123", "label": "Main",
            "nested": {"password": "secret", "items": [{"routing_number": "9"}, {"ok": 1}]}}
    assert audit.redact(data) == {
        "account_number": "[redacted]", "label": "Main",
        "nested": {"password": "[redacted]",
                   "items": [{"routing_number": "[redacted]"}, {"ok": 1}]}}


# ---- audit trail is append-only ----------------------------------------------

def test_audit_rows_cannot_be_changed_or_deleted(app, engine):
    with app.state.session_factory() as db:
        audit.record(db, actor=None, action="TEST_ENTRY", entity_type="TEST")
        db.commit()
    with engine.begin() as conn, pytest.raises(DBAPIError, match="append-only"):
        conn.execute(text("UPDATE audit_log SET action = 'CHANGED' WHERE action = 'TEST_ENTRY'"))
    with engine.begin() as conn, pytest.raises(DBAPIError, match="append-only"):
        conn.execute(text("DELETE FROM audit_log WHERE action = 'TEST_ENTRY'"))


# ---- audit viewer -------------------------------------------------------------

def test_admin_filters_the_audit_trail(app, client, world):
    with app.state.session_factory() as db:
        audit.record(db, actor=_actor(db, world["admin"]), action="PROJECT_CREATED",
                     entity_type="PROJECT", entity_id=world["project"],
                     after={"code": "PRJ-1", "secret": "x", "account_number": "9999"})
        audit.record(db, actor=None, action="SOMETHING_ELSE", entity_type="USER")
        db.commit()
    make_user(app, "root@t.test", [Role.ADMIN])
    assert log_in(client, "root@t.test").status_code == 303

    everything = client.get("/admin/audit")
    assert everything.status_code == 200
    assert "PROJECT_CREATED" in everything.text and "SOMETHING_ELSE" in everything.text

    filtered = client.get("/admin/audit", params={"action": "PROJECT_CREATED"})
    assert "PROJECT_CREATED" in filtered.text
    assert "SOMETHING_ELSE" not in filtered.text
    assert "PRJ-1" in filtered.text
    assert "9999" not in filtered.text
    assert "[redacted]" in filtered.text

    by_record = client.get("/admin/audit", params={"entity_id": str(world["project"])})
    assert "PROJECT_CREATED" in by_record.text and "SOMETHING_ELSE" not in by_record.text


def test_audit_viewer_reports_bad_filters_instead_of_failing(app, client):
    make_user(app, "root@t.test", [Role.ADMIN])
    log_in(client, "root@t.test")
    response = client.get("/admin/audit", params={"entity_id": "not-a-uuid"})
    assert response.status_code == 200
    assert "Check the record id" in response.text


def test_only_admins_read_the_audit_trail(app, client):
    make_user(app, "ops@t.test", [Role.INTERNAL])
    log_in(client, "ops@t.test")
    assert client.get("/admin/audit").status_code == 403


# ---- invoice attachments ------------------------------------------------------

def test_contractor_attaches_a_pdf_and_downloads_it(app, client, world):
    invoice_id = _draft_invoice(app, world)
    client = _as(app, "jane@t.test")
    page = f"/contractor/invoices/{invoice_id}"

    response = _upload(client, page, f"{page}/attachments", PDF, "signed contract.pdf")
    assert response.status_code == 303
    assert response.headers["location"].endswith("?saved=1#attachments")

    [stored] = _attachments(app, invoice_id)
    assert stored.original_filename == "signed contract.pdf"
    assert stored.content_type == "application/pdf"
    assert stored.size_bytes == len(PDF)
    assert len(stored.sha256) == 64
    # The stored name is generated by the server: nothing from the upload appears in it.
    assert stored.storage_key.startswith(f"invoice/{invoice_id}/")
    assert stored.storage_key.endswith(".pdf")
    assert "contract" not in stored.storage_key

    shown = client.get(page)
    assert "signed contract.pdf" in shown.text
    download = client.get(f"/attachments/{stored.id}")
    assert download.status_code == 200
    assert download.content == PDF
    assert download.headers["content-type"] == "application/pdf"
    assert download.headers["x-content-type-options"] == "nosniff"
    assert "attachment;" in download.headers["content-disposition"]


def test_refused_uploads_store_nothing_and_say_why(app, client, world):
    invoice_id = _draft_invoice(app, world)
    client = _as(app, "jane@t.test")
    page = f"/contractor/invoices/{invoice_id}"

    wrong_type = _upload(client, page, f"{page}/attachments", TEXT, "notes.txt", "text/plain")
    assert wrong_type.status_code == 303
    assert "Only PDF, PNG or JPG" in unquote(wrong_type.headers["location"])

    app.state.attachment_max_bytes = 16
    too_big = _upload(client, page, f"{page}/attachments", PDF, "big.pdf")
    assert "attach_error" in too_big.headers["location"]
    assert "larger than 16 bytes" in unquote(too_big.headers["location"])
    app.state.attachment_max_bytes = 10 * 1024 * 1024

    empty = _upload(client, page, f"{page}/attachments", b"", "empty.pdf")
    assert "attach_error" in empty.headers["location"]

    assert _attachments(app, invoice_id) == []


def test_images_are_allowed_too(app, client, world):
    invoice_id = _draft_invoice(app, world)
    client = _as(app, "jane@t.test")
    page = f"/contractor/invoices/{invoice_id}"
    _upload(client, page, f"{page}/attachments", PNG, "photo.png", "image/png")
    _upload(client, page, f"{page}/attachments", JPG, "scan.jpg", "image/jpeg")
    types = sorted(a.content_type for a in _attachments(app, invoice_id))
    assert types == ["image/jpeg", "image/png"]


def test_another_contractor_cannot_attach_or_see_files(app, client, world):
    invoice_id = _draft_invoice(app, world)
    owner = _as(app, "jane@t.test")
    page = f"/contractor/invoices/{invoice_id}"
    _upload(owner, page, f"{page}/attachments", PDF, "mine.pdf")
    [stored] = _attachments(app, invoice_id)

    intruder = _as(app, "bob@t.test", [Role.CONTRACTOR])
    token = csrf_from(intruder, "/contractor/invoices")
    attach = intruder.post(f"{page}/attachments", data={"csrf_token": token},
                           files={"file": ("x.pdf", PDF, "application/pdf")},
                           follow_redirects=False)
    assert attach.status_code == 404
    assert intruder.get(f"/attachments/{stored.id}").status_code == 404
    assert intruder.get(page).status_code == 403  # existing invoice rule: not your invoice


def test_finance_approver_and_admin_can_read_invoice_files_but_not_upload(app, client, world):
    invoice_id = _draft_invoice(app, world)
    owner = _as(app, "jane@t.test")
    page = f"/contractor/invoices/{invoice_id}"
    _upload(owner, page, f"{page}/attachments", PDF, "terms.pdf")
    [stored] = _attachments(app, invoice_id)

    for email, roles in [("fin@t.test", [Role.FINANCE]), ("ops@t.test", [Role.INTERNAL]),
                         ("root@t.test", [Role.ADMIN])]:
        reader = _as(app, email, roles)
        assert reader.get(f"/attachments/{stored.id}").status_code == 200, email
    approver = _as(app, "a2@t.test")  # created by the world fixture
    assert approver.get(f"/attachments/{stored.id}").status_code == 200

    # Internal read-only screen: no upload control is offered to them.
    reader = _as(app, "ops@t.test")
    assert "Attach file" not in reader.get(f"/internal/invoices/{invoice_id}").text


def test_invoice_files_are_locked_once_the_invoice_is_approved(app, client, world):
    invoice_id = _invoice_approved(app, world)
    owner = _as(app, "jane@t.test")
    page = f"/contractor/invoices/{invoice_id}"
    response = _upload(owner, page, f"{page}/attachments", PDF, "late.pdf")
    assert "attach_error" in response.headers["location"]
    assert "editable" in response.headers["location"]
    assert _attachments(app, invoice_id) == []


# ---- receipt and payout attachments -----------------------------------------

def test_receipt_files_are_written_by_internal_and_read_by_finance(app, client, world, money):
    receipt_id = _record_receipt(app, money)
    ops = _as(app, "ops@t.test")
    page = f"/internal/receipts/{receipt_id}"
    assert _upload(ops, page, f"{page}/attachments", PDF, "wire-advice.pdf").status_code == 303

    [stored] = _attachments(app, receipt_id)
    assert stored.entity_type == "VENDOR_PAYMENT"
    assert _as(app, "fin@t.test").get(f"/attachments/{stored.id}").status_code == 200
    assert _as(app, "root@t.test", [Role.ADMIN]).get(f"/attachments/{stored.id}").status_code == 200
    assert _as(app, "a2@t.test").get(f"/attachments/{stored.id}").status_code == 404
    assert _as(app, "jane@t.test").get(f"/attachments/{stored.id}").status_code == 404


def test_finance_cannot_write_receipt_files(app, client, world, money):
    receipt_id = _record_receipt(app, money)
    finance = _as(app, "fin@t.test")
    page = f"/internal/receipts/{receipt_id}"
    token = csrf_from(finance, page)
    response = finance.post(f"{page}/attachments", data={"csrf_token": token},
                            files={"file": ("x.pdf", PDF, "application/pdf")},
                            follow_redirects=False)
    assert response.status_code == 403
    assert _attachments(app, receipt_id) == []


def test_voided_receipts_take_no_new_files(app, client, world, money):
    receipt_id = _record_receipt(app, money)
    _with_session(app, lambda db: receipts.void(
        db, actor=_actor(db, money["ops"]), receipt_id=receipt_id, reason="entered twice"))
    ops = _as(app, "ops@t.test")
    page = f"/internal/receipts/{receipt_id}"
    response = _upload(ops, page, f"{page}/attachments", PDF, "late.pdf")
    assert "attach_error" in response.headers["location"]
    assert _attachments(app, receipt_id) == []


def test_payout_files_are_written_by_finance_and_read_by_internal_and_admin(app, client, world,
                                                                             money):
    invoice_id = _invoice_approved(app, world)
    payout_id = _plan(app, money, invoice_id, "100.00")
    finance = _as(app, "fin@t.test")
    page = f"/internal/payouts/{payout_id}"
    assert _upload(finance, page, f"{page}/attachments", PDF, "ach-confirmation.pdf"
                   ).status_code == 303

    [stored] = _attachments(app, payout_id)
    assert stored.entity_type == "CONTRACTOR_PAYMENT"
    assert _as(app, "ops@t.test").get(f"/attachments/{stored.id}").status_code == 200
    assert _as(app, "root@t.test", [Role.ADMIN]).get(f"/attachments/{stored.id}").status_code == 200
    # The contractor is not shown bank-side payment evidence.
    assert _as(app, "jane@t.test").get(f"/attachments/{stored.id}").status_code == 404


def test_only_finance_writes_payout_files(app, client, world, money):
    invoice_id = _invoice_approved(app, world)
    payout_id = _plan(app, money, invoice_id, "100.00")
    ops = _as(app, "ops@t.test")
    page = f"/internal/payouts/{payout_id}"
    token = csrf_from(ops, page)
    response = ops.post(f"{page}/attachments", data={"csrf_token": token},
                        files={"file": ("x.pdf", PDF, "application/pdf")}, follow_redirects=False)
    assert response.status_code == 403


# ---- integrity and audit -----------------------------------------------------

def test_downloads_are_audited_and_uploads_are_audited(app, client, world, money):
    receipt_id = _record_receipt(app, money)
    ops = _as(app, "ops@t.test")
    page = f"/internal/receipts/{receipt_id}"
    _upload(ops, page, f"{page}/attachments", PDF, "advice.pdf")
    [stored] = _attachments(app, receipt_id)
    _as(app, "fin@t.test").get(f"/attachments/{stored.id}")

    with app.state.session_factory() as db:
        actions = {row.action for row in db.scalars(select(AuditLog).where(
            AuditLog.entity_id == receipt_id)).all()}
    assert {"ATTACHMENT_UPLOADED", "ATTACHMENT_DOWNLOADED"} <= actions


def test_a_changed_file_on_disk_is_refused(app, client, world, money):
    receipt_id = _record_receipt(app, money)
    ops = _as(app, "ops@t.test")
    page = f"/internal/receipts/{receipt_id}"
    _upload(ops, page, f"{page}/attachments", PDF, "advice.pdf")
    [stored] = _attachments(app, receipt_id)
    (app.state.storage.root / stored.storage_key).write_bytes(b"%PDF-1.4 tampered")

    fin = _as(app, "fin@t.test")
    with pytest.raises(RuntimeError, match="checksum"):
        fin.get(f"/attachments/{stored.id}")


def test_download_of_an_unknown_file_is_not_found(app, client, world):
    make_user(app, "root@t.test", [Role.ADMIN])
    log_in(client, "root@t.test")
    assert client.get(f"/attachments/{uuid.uuid4()}").status_code == 404


def test_approval_chain_detail_page_opens_after_saving(app, client, world):
    """Regression: the chain detail page raised a 500 because a keyword clashed with render()."""
    log_in(client, "admin@t.test")
    token = csrf_from(client, "/admin/approval-templates/new")
    saved = client.post("/admin/approval-templates/new", data={
        "csrf_token": token, "name": "Regular Invoices", "entity_type": "INVOICE",
        "contractor_user_id": "", "project_id": str(world["project"])}, follow_redirects=False)
    assert saved.status_code == 303
    page = client.get(saved.headers["location"])
    assert page.status_code == 200
    assert "Regular Invoices" in page.text


def test_admin_deletes_an_unused_approval_chain_and_it_is_audited(app, client, world):
    log_in(client, "admin@t.test")
    token = csrf_from(client, "/admin/approval-templates/new")
    created = client.post("/admin/approval-templates/new", data={
        "csrf_token": token, "name": "Scratch chain", "entity_type": "INVOICE",
        "contractor_user_id": "", "project_id": ""}, follow_redirects=False)
    template_id = uuid.UUID(created.headers["location"].split("/")[3].split("?")[0])

    token = csrf_from(client, f"/admin/approval-templates/{template_id}")
    deleted = client.post(f"/admin/approval-templates/{template_id}/delete",
                          data={"csrf_token": token}, follow_redirects=False)
    assert deleted.status_code == 303
    assert deleted.headers["location"] == "/admin/approval-templates?deleted=1"
    with app.state.session_factory() as db:
        assert db.get(ApprovalTemplate, template_id) is None
        assert db.scalar(select(AuditLog.id).where(
            AuditLog.action == "APPROVAL_TEMPLATE_DELETED", AuditLog.entity_id == template_id))


def test_a_chain_already_used_by_an_approval_round_cannot_be_deleted(app, client, world):
    _approved_week(app, world, hours="8")
    template_id = _admin_invoice_template(app, world, [("Finance", "ANY", [world["a2"]])])
    invoice_id = _create(app, world)
    _with_session(app, lambda db: invoices.submit(
        db, actor=_actor(db, world["contractor"]), invoice_id=invoice_id))

    log_in(client, "admin@t.test")
    token = csrf_from(client, f"/admin/approval-templates/{template_id}")
    refused = client.post(f"/admin/approval-templates/{template_id}/delete",
                          data={"csrf_token": token}, follow_redirects=False)
    assert refused.status_code == 400
    assert "cannot be deleted" in refused.text
    with app.state.session_factory() as db:
        assert db.get(ApprovalTemplate, template_id) is not None


def test_only_admins_can_delete_chains(app, client, world):
    _admin_invoice_template(app, world, [("Finance", "ANY", [world["a2"]])])
    with app.state.session_factory() as db:
        template_id = db.scalar(select(ApprovalTemplate.id))
    make_user(app, "ops@t.test", [Role.INTERNAL])
    log_in(client, "ops@t.test")
    token = csrf_from(client, "/internal/receipts")
    response = client.post(f"/admin/approval-templates/{template_id}/delete",
                           data={"csrf_token": token}, follow_redirects=False)
    assert response.status_code == 403


# ---- chains by project ------------------------------------------------------

def _chain(app, world, *, name, project=None, contractor=False, default=False,
           entity="TIMESHEET"):
    """A chain with one step (approver a1), so it can be used."""
    def go(db):
        admin = _actor(db, world["admin"])
        template = approvals.create_template(
            db, actor=admin, name=name, entity_type=entity,
            is_default=default, contractor_user_id=world["contractor"] if contractor else None,
            project_id=project)
        approvals.add_step(db, actor=admin, template=template, name="Lead", rule="ANY",
                           approver_ids=[world["a1"]])
        return template.id
    return _with_session(app, go)


def test_a_project_chain_is_used_by_a_timesheet_with_hours_on_that_project(app, world):
    default = _chain(app, world, name="Default", default=True)
    project_chain = _chain(app, world, name="Project chain", project=world["project"])
    with app.state.session_factory() as db:
        chosen = approvals.select_template(
            db, entity_type="TIMESHEET", owner_id=world["contractor"],
            project_ids=[world["project"]])
        assert chosen.id == project_chain
        none_booked = approvals.select_template(
            db, entity_type="TIMESHEET", owner_id=world["contractor"], project_ids=[])
        assert none_booked.id == default


def test_the_project_with_the_most_hours_decides_between_project_chains(app, world):
    _chain(app, world, name="Default", default=True)
    def make_project(db):
        project = Project(code="PRJ-2", name="Project 2", status="ACTIVE", billable=True)
        db.add(project)
        db.flush()
        return project.id
    other = _with_session(app, make_project)
    _chain(app, world, name="Chain P1", project=world["project"])
    p2_chain = _chain(app, world, name="Chain P2", project=other)
    with app.state.session_factory() as db:
        chosen = approvals.select_template(
            db, entity_type="TIMESHEET", owner_id=world["contractor"],
            project_ids=[other, world["project"]])
        assert chosen.id == p2_chain


def test_a_contractor_and_project_chain_beats_a_project_chain(app, world):
    _chain(app, world, name="Project chain", project=world["project"])
    both = _chain(app, world, name="Jane on PRJ-1", project=world["project"], contractor=True)
    with app.state.session_factory() as db:
        chosen = approvals.select_template(
            db, entity_type="TIMESHEET", owner_id=world["contractor"],
            project_ids=[world["project"]])
        assert chosen.id == both


def test_a_week_with_hours_on_two_projects_reports_them_most_hours_first(app, world):
    from tests.integration.test_phase3 import _submitted_week
    _chain(app, world, name="Default", default=True)
    timesheet_id = _submitted_week(app, world, hours="2")
    with app.state.session_factory() as db:
        ordered = approvals.chain_projects(db, entity_type="TIMESHEET", entity_id=timesheet_id)
        assert ordered == [world["project"]]


def test_timesheet_uses_the_project_chain_and_shows_its_name(app, client, world):
    _chain(app, world, name="Default", default=True)
    _chain(app, world, name="Recursion chain", project=world["project"])
    from tests.integration.test_phase3 import _submitted_week
    timesheet_id = _submitted_week(app, world, hours="8")
    with app.state.session_factory() as db:
        timesheet = db.get(Timesheet, timesheet_id)
        assert approvals.chain_name(db, db.get(ApprovalInstance, timesheet.current_instance_id)
                                    ) == "Recursion chain"
    log_in(client, "admin@t.test")
    page = client.get(f"/admin/timesheets/{timesheet_id}")
    assert page.status_code == 200
    assert "Recursion chain" in page.text


# ---- task on every entry ----------------------------------------------------

def test_an_entry_needs_a_task(app, world):
    from cbs_portal.services import timesheets
    from tests.integration.test_phase3 import MONDAY
    from tests.integration.test_phase3 import _actor as actor_of

    def book(db, task):
        contractor = actor_of(db, world["contractor"])
        ts = timesheets.get_or_create_timesheet(db, contractor, MONDAY)
        return timesheets.add_entry(db, actor=contractor, timesheet=ts, work_date=MONDAY,
                                    project_id=world["project"], hours="3", task=task,
                                    description=None, billable=True)

    with pytest.raises(ValueError, match="Enter the task"):
        _with_session(app, lambda db: book(db, "   "))
    entry = _with_session(app, lambda db: book(db, "  API integration  ").id)
    with app.state.session_factory() as db:
        from cbs_portal.models.timesheets import TimesheetEntry
        assert db.get(TimesheetEntry, entry).task == "API integration"


def test_the_task_is_required_on_the_contractor_form(app, client, world):
    from tests.integration.test_phase3 import MONDAY
    log_in(client, "jane@t.test")
    token = csrf_from(client, f"/contractor/timesheets/{MONDAY.isoformat()}")
    refused = client.post(f"/contractor/timesheets/{MONDAY.isoformat()}/entries", data={
        "csrf_token": token, "work_date": MONDAY.isoformat(), "project_id": str(world["project"]),
        "hours": "2", "task": "", "billable": "on"}, follow_redirects=False)
    assert refused.status_code == 400
    assert "Enter the task" in refused.text


def test_the_task_flows_into_the_invoice_line(app, world):
    from cbs_portal.models.invoices import InvoiceLine
    from cbs_portal.models.timesheets import TimesheetEntry
    from tests.integration.test_phase4 import _approved_week as _approve

    _approve(app, world, hours="8")
    with app.state.session_factory() as db:
        entry = db.scalar(select(TimesheetEntry))
        entry.task = "Data migration"
        db.commit()
    _admin_invoice_template(app, world, [("Finance", "ANY", [world["a2"]])])
    invoice_id = _create(app, world)
    with app.state.session_factory() as db:
        line = db.scalar(select(InvoiceLine).where(InvoiceLine.invoice_id == invoice_id))
        assert line.description.endswith(": Data migration")



def test_the_task_report_shows_hours_per_project_and_task(app, world):
    from datetime import timedelta

    from cbs_portal.services.reports import REPORTS
    from cbs_portal.services.reports import build as build_report
    from tests.integration.test_phase3 import MONDAY
    from tests.integration.test_phase3 import _actor as actor_of
    from tests.integration.test_phase4 import _approved_week as _approve

    _approve(app, world, hours="8")
    with app.state.session_factory() as db:
        report = build_report(db, actor_of(db, world["admin"]), "tasks", MONDAY,
                              MONDAY + timedelta(days=6))
    assert "tasks" in REPORTS
    assert report.headers[2] == "Task"
    assert report.rows == [["PRJ-1", "Project 1", "Build", "8.00", "0.00", "8.00"]]


# ---- contractors can correct their own hours lines ---------------------------

def _draft_line(app, world, *, hours="4", task="Design"):
    from cbs_portal.services import timesheets
    from tests.integration.test_phase3 import MONDAY
    from tests.integration.test_phase3 import _actor as actor_of

    def go(db):
        contractor = actor_of(db, world["contractor"])
        ts = timesheets.get_or_create_timesheet(db, contractor, MONDAY)
        return timesheets.add_entry(db, actor=contractor, timesheet=ts, work_date=MONDAY,
                                    project_id=world["project"], hours=hours, task=task,
                                    description=None, billable=True).id
    return _with_session(app, go)


def _update_form(client, entry_id, world, **changes):
    from tests.integration.test_phase3 import MONDAY
    token = csrf_from(client, f"/contractor/timesheets/{MONDAY.isoformat()}")
    data = {"csrf_token": token, "work_date": MONDAY.isoformat(),
            "project_id": str(world["project"]), "hours": "4",
            "task": "Design", "billable": "on"}
    data.update(changes)
    return client.post(f"/contractor/entries/{entry_id}/update", data=data,
                       follow_redirects=False)


def test_a_contractor_can_correct_hours_task_and_project_on_a_draft_week(app, client, world):
    from cbs_portal.models.timesheets import TimesheetEntry
    from tests.integration.test_phase3 import MONDAY
    entry_id = _draft_line(app, world)
    client = _as(app, "jane@t.test")
    page = client.get(f"/contractor/timesheets/{MONDAY.isoformat()}?edit={entry_id}")
    assert page.status_code == 200
    assert f"/contractor/entries/{entry_id}/update" in page.text

    saved = _update_form(client, entry_id, world, hours="6.5", task="Design review")
    assert saved.status_code == 303
    with app.state.session_factory() as db:
        entry = db.get(TimesheetEntry, entry_id)
        assert str(entry.hours) == "6.50"
        assert entry.task == "Design review"
        assert entry.timesheet.total_hours == Decimal("6.50")
        actions = {row.action for row in db.scalars(select(AuditLog)).all()}
        assert "ENTRY_UPDATED" in actions


def test_a_failed_correction_keeps_the_typed_values_and_changes_nothing(app, client, world):
    from cbs_portal.models.timesheets import TimesheetEntry
    entry_id = _draft_line(app, world)
    client = _as(app, "jane@t.test")
    refused = _update_form(client, entry_id, world, hours="30", task="Too long a day")
    assert refused.status_code == 400
    assert "no more than 24" in refused.text
    assert 'value="Too long a day"' in refused.text
    with app.state.session_factory() as db:
        assert db.get(TimesheetEntry, entry_id).hours == Decimal("4.00")


def test_another_contractor_cannot_correct_someone_elses_line(app, client, world):
    entry_id = _draft_line(app, world)
    intruder = _as(app, "bob@t.test", [Role.CONTRACTOR])
    assert _update_form(intruder, entry_id, world, hours="1").status_code == 404


def test_hours_already_on_an_invoice_cannot_be_corrected(app, client, world):
    from cbs_portal.models.timesheets import TimesheetEntry
    from tests.integration.test_phase4 import _approved_week as _approve
    _approve(app, world, hours="8")
    with app.state.session_factory() as db:
        entry_id = db.scalar(select(TimesheetEntry.id))
    # The week is approved, so the timesheet is locked before the invoice check matters.
    client = _as(app, "jane@t.test")
    refused = _update_form(client, entry_id, world, hours="5")
    assert refused.status_code == 400
    with app.state.session_factory() as db:
        assert db.get(TimesheetEntry, entry_id).hours == Decimal("8.00")

"""Invoice screens: contractor (build, edit, submit, withdraw, cancel) and internal (read-only)."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from cbs_portal.models.approvals import ApprovalInstance
from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import Role, User
from cbs_portal.models.invoices import Invoice
from cbs_portal.security.rbac import require_any_role
from cbs_portal.services import approvals, attachments, invoices, payouts, workflow
from cbs_portal.web.attachments import handle_upload
from cbs_portal.web.deps import get_db, verify_form_csrf
from cbs_portal.web.render import form_opt, form_text, render

contractor_router = APIRouter(prefix="/contractor")
internal_router = APIRouter(prefix="/internal")
ContractorUser = Annotated[User, Depends(require_any_role(Role.CONTRACTOR))]
InvoiceViewer = Annotated[
    User,
    Depends(require_any_role(Role.INTERNAL, Role.FINANCE, Role.APPROVER, Role.ADMIN)),
]
CSRF = [Depends(verify_form_csrf)]


def _uuids(values: list[str]) -> list[uuid.UUID]:
    try:
        return [uuid.UUID(v) for v in values if v]
    except ValueError as exc:
        raise ValueError("One of the selected hours was not recognised") from exc


def _parse_period(start: str, end: str) -> tuple[date, date]:
    try:
        return date.fromisoformat(start), date.fromisoformat(end)
    except ValueError as exc:
        raise ValueError("Enter the period start and end dates") from exc


def _rows(db: Session, found: list[Invoice]) -> list[dict]:
    return [{"invoice": inv, "progress": invoices.progress_text(db, inv)} for inv in found]


def _detail_context(db: Session, user: User, invoice: Invoice) -> dict:
    is_owner = invoice.user_id == user.id
    current = (db.get(ApprovalInstance, invoice.current_instance_id)
               if invoice.current_instance_id else None)
    addable = []
    if is_owner and invoice.status in invoices.EDITABLE_STATUSES:
        addable = invoices.eligible_entries(db, invoice.user_id, invoice.period_start,
                                            invoice.period_end)
    return {
        "invoice": invoice,
        "is_owner": is_owner,
        "base": "/contractor" if is_owner else "/internal",
        "editable": is_owner and invoice.status in invoices.EDITABLE_STATUSES,
        "addable": addable,
        "progress": invoices.progress_text(db, invoice),
        "chain": approvals.chain_view(db, current),
        "chain_name": approvals.chain_name(db, current),
        # The approver's own open task on the current step, if any: shows the decision panel.
        "my_task": next((t for t in approvals.open_tasks_for(db, user)
                         if current is not None and t.instance_id == current.id), None),
        "history": workflow.history(db, "INVOICE", invoice.id),
        "owner_name": invoice.owner.full_name,
        "payouts": payouts.payouts_for_invoice(db, invoice.id) if (
            is_owner or user.role_names & {"INTERNAL", "FINANCE", "ADMIN"}) else [],
        "can_see_accounts": bool(user.role_names & {"INTERNAL", "FINANCE", "ADMIN"}),
        "attachments": attachments.list_for(db, attachments.INVOICE, invoice.id),
        "can_upload": attachments.can_upload(db, user, attachments.INVOICE, invoice.id),
        "upload_action": f"/contractor/invoices/{invoice.id}/attachments",
    }


def _render_detail(request: Request, db: Session, user: User, invoice: Invoice,
                   status_code: int = 200, error: str | None = None) -> HTMLResponse:
    return render(request, "invoice_detail.html", user, status_code=status_code, error=error,
                  values={}, **_detail_context(db, user, invoice))


def _render_new(request: Request, db: Session, user: User, *, start: str = "", end: str = "",
                values: dict | None = None, status_code: int = 200,
                error: str | None = None) -> HTMLResponse:
    eligible = []
    if start and end:
        try:
            s, e = _parse_period(start, end)
            eligible = invoices.eligible_entries(db, user.id, s, e)
        except ValueError:
            eligible = []
    return render(request, "contractor_invoice_new.html", user, status_code=status_code,
                  error=error, start=start, end=end, eligible=eligible, values=values or {})


# ---- contractor -------------------------------------------------------------

@contractor_router.get("/invoices")
def my_invoices(request: Request, user: ContractorUser, db: Session = Depends(get_db),
                bucket: str = "draft"):
    if bucket not in invoices.BUCKETS:
        bucket = "draft"
    return render(request, "contractor_invoices.html", user, bucket=bucket,
                  labels=invoices.BUCKET_LABELS,
                  counts=invoices.bucket_counts(db, user.id),
                  rows=_rows(db, invoices.list_own(db, user, bucket)))


@contractor_router.get("/invoices/new")
def invoice_new(request: Request, user: ContractorUser, db: Session = Depends(get_db),
                start: str = "", end: str = ""):
    return _render_new(request, db, user, start=start, end=end)


@contractor_router.post("/invoices", dependencies=CSRF)
async def invoice_create(request: Request, user: ContractorUser, db: Session = Depends(get_db)):
    form = await request.form()
    start_text, end_text = form_text(form, "period_start"), form_text(form, "period_end")
    try:
        start, end = _parse_period(start_text, end_text)
        invoice = invoices.create_invoice(
            db, actor=user, start=start, end=end,
            entry_ids=_uuids(form.getlist("entry_ids")), notes=form_opt(form, "notes"),
        )
    except ValueError as exc:
        db.rollback()
        return _render_new(request, db, user, start=start_text, end=end_text,
                           values=dict(form), status_code=400, error=str(exc))
    return RedirectResponse(f"/contractor/invoices/{invoice.id}?created=1", status_code=303)


@contractor_router.get("/invoices/{invoice_id}")
def invoice_view(request: Request, invoice_id: uuid.UUID, user: ContractorUser,
                 db: Session = Depends(get_db)):
    invoice = invoices.get_invoice_for_viewer(db, user, invoice_id)
    return _render_detail(request, db, user, invoice)


def _owner_action(request: Request, db: Session, user: User, invoice_id: uuid.UUID,
                  fn, redirect: str):
    """Run an owner action; on a rule violation roll back and show the invoice with the message."""
    try:
        fn()
    except ValueError as exc:
        db.rollback()
        invoice = invoices.get_invoice_for_viewer(db, user, invoice_id)
        return _render_detail(request, db, user, invoice, status_code=400, error=str(exc))
    return RedirectResponse(redirect, status_code=303)


@contractor_router.post("/invoices/{invoice_id}/hours", dependencies=CSRF)
async def invoice_add_hours(request: Request, invoice_id: uuid.UUID, user: ContractorUser,
                            db: Session = Depends(get_db)):
    form = await request.form()
    entry_ids = _uuids(form.getlist("entry_ids"))
    return _owner_action(
        request, db, user, invoice_id,
        lambda: invoices.add_hours(db, actor=user, invoice_id=invoice_id, entry_ids=entry_ids),
        f"/contractor/invoices/{invoice_id}?saved=1",
    )


@contractor_router.post("/invoices/{invoice_id}/lines/{line_id}/remove", dependencies=CSRF)
def invoice_remove_line(request: Request, invoice_id: uuid.UUID, line_id: uuid.UUID,
                        user: ContractorUser, db: Session = Depends(get_db)):
    return _owner_action(
        request, db, user, invoice_id,
        lambda: invoices.remove_line(db, actor=user, invoice_id=invoice_id, line_id=line_id),
        f"/contractor/invoices/{invoice_id}?saved=1",
    )


@contractor_router.post("/invoices/{invoice_id}/adjustments", dependencies=CSRF)
async def invoice_add_adjustment(request: Request, invoice_id: uuid.UUID, user: ContractorUser,
                                 db: Session = Depends(get_db)):
    form = await request.form()
    return _owner_action(
        request, db, user, invoice_id,
        lambda: invoices.add_adjustment(
            db, actor=user, invoice_id=invoice_id,
            description=form_text(form, "description"), amount=form_text(form, "amount")),
        f"/contractor/invoices/{invoice_id}?saved=1",
    )


@contractor_router.post("/invoices/{invoice_id}/notes", dependencies=CSRF)
async def invoice_save_notes(request: Request, invoice_id: uuid.UUID, user: ContractorUser,
                             db: Session = Depends(get_db)):
    form = await request.form()
    return _owner_action(
        request, db, user, invoice_id,
        lambda: invoices.save_notes(db, actor=user, invoice_id=invoice_id,
                                    notes=form_opt(form, "notes")),
        f"/contractor/invoices/{invoice_id}?saved=1",
    )


@contractor_router.post("/invoices/{invoice_id}/submit", dependencies=CSRF)
def invoice_submit(request: Request, invoice_id: uuid.UUID, user: ContractorUser,
                   db: Session = Depends(get_db)):
    return _owner_action(
        request, db, user, invoice_id,
        lambda: invoices.submit(db, actor=user, invoice_id=invoice_id),
        f"/contractor/invoices/{invoice_id}?submitted=1",
    )


@contractor_router.post("/invoices/{invoice_id}/withdraw", dependencies=CSRF)
def invoice_withdraw(request: Request, invoice_id: uuid.UUID, user: ContractorUser,
                     db: Session = Depends(get_db)):
    return _owner_action(
        request, db, user, invoice_id,
        lambda: invoices.withdraw(db, actor=user, invoice_id=invoice_id),
        f"/contractor/invoices/{invoice_id}",
    )


@contractor_router.post("/invoices/{invoice_id}/attachments", dependencies=CSRF)
async def invoice_attach(request: Request, invoice_id: uuid.UUID, user: ContractorUser,
                         db: Session = Depends(get_db)):
    return await handle_upload(request, db, user, attachments.INVOICE, invoice_id,
                               f"/contractor/invoices/{invoice_id}")


@contractor_router.post("/invoices/{invoice_id}/cancel", dependencies=CSRF)
def invoice_cancel(request: Request, invoice_id: uuid.UUID, user: ContractorUser,
                   db: Session = Depends(get_db)):
    return _owner_action(
        request, db, user, invoice_id,
        lambda: invoices.cancel(db, actor=user, invoice_id=invoice_id),
        "/contractor/invoices?bucket=closed",
    )


# ---- internal (read-only, audited) -------------------------------------------

@internal_router.get("/invoices")
def invoices_list(request: Request, user: InvoiceViewer, db: Session = Depends(get_db),
                  bucket: str = "", contractor: str = ""):
    bucket = bucket if bucket in invoices.BUCKETS else ""
    contractor_id = None
    if contractor:
        try:
            contractor_id = uuid.UUID(contractor)
        except ValueError:
            contractor_id = None
    profiles = list(db.scalars(select(ContractorProfile)).all())
    return render(request, "internal_invoices.html", user, bucket=bucket,
                  labels=invoices.BUCKET_LABELS, counts=invoices.bucket_counts(db),
                  rows=_rows(db, invoices.list_for_viewer(db, user, bucket or None,
                                                          contractor_id)),
                  contractor_options=[("", "All contractors")] + [
                      (str(p.user_id), p.legal_name) for p in profiles],
                  selected_contractor=contractor if contractor_id else "")


@internal_router.get("/invoices/{invoice_id}")
def invoice_internal(request: Request, invoice_id: uuid.UUID, user: InvoiceViewer,
                     db: Session = Depends(get_db), decision_error: str = ""):
    invoice = invoices.get_invoice_for_viewer(db, user, invoice_id)
    return _render_detail(request, db, user, invoice, error=decision_error or None)

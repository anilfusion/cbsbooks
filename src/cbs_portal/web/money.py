"""Money screens: vendor receipts, contractor payouts, and reports with CSV export."""

import uuid
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from cbs_portal.models.banking import BankAccount
from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import Role, User
from cbs_portal.models.invoices import Invoice
from cbs_portal.models.projects import Project
from cbs_portal.models.vendors import Vendor
from cbs_portal.security.rbac import require_any_role
from cbs_portal.services import attachments, payouts, receipts, reports
from cbs_portal.services.invoices import BUCKET_LABELS
from cbs_portal.services.money import (
    company_account_options,
)
from cbs_portal.timeutil import as_local, from_local_input, today_in
from cbs_portal.web.attachments import handle_upload
from cbs_portal.web.deps import get_db, verify_form_csrf
from cbs_portal.web.render import form_opt, form_text, render

router = APIRouter(prefix="/internal")
ReceiptWriter = Annotated[User, Depends(require_any_role(Role.INTERNAL))]
ReceiptReader = Annotated[User, Depends(require_any_role(Role.INTERNAL, Role.FINANCE, Role.ADMIN))]
PayoutWriter = Annotated[User, Depends(require_any_role(Role.FINANCE))]
PayoutReader = Annotated[User, Depends(require_any_role(Role.INTERNAL, Role.FINANCE, Role.ADMIN))]
CSRF = [Depends(verify_form_csrf)]

RECEIPT_METHODS = [("ACH", "ACH"), ("WIRE", "Wire"), ("CHECK", "Check"), ("CARD", "Card"),
                   ("CASH", "Cash"), ("OTHER", "Other")]
PAYOUT_METHODS = [("ACH", "ACH"), ("WIRE", "Wire"), ("CHECK", "Check"), ("OTHER", "Other")]
REPORT_KEYS = ("invoices", "hours", "tasks", "receivables", "payouts")


def _uuid_or_none(value: str | None) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ValueError("That selection was not recognised") from exc


def _vendor_options(db: Session) -> list[tuple[str, str]]:
    return [(str(v.id), v.name) for v in db.scalars(select(Vendor).order_by(Vendor.name)).all()]


def _project_options(db: Session) -> list[tuple[str, str]]:
    return [("", "- none -")] + [(str(p.id), f"{p.code} {p.name}")
                                 for p in db.scalars(select(Project)).all()]


def _vendor_account_options(db: Session) -> list[tuple[str, str]]:
    """Every active vendor account. The service checks it belongs to the chosen vendor."""
    rows = db.scalars(select(BankAccount).where(BankAccount.owner_type == "VENDOR",
                                                BankAccount.status == "ACTIVE")
                      .order_by(BankAccount.label)).all()
    names = {v.id: v.name for v in db.scalars(select(Vendor)).all()}
    return [("", "- unknown -")] + [
        (str(a.id), f"{names.get(a.owner_vendor_id, '')} · {a.label} •••• {a.account_number_last4}")
        for a in rows]


def _receipt_form(request: Request, db: Session, user: User, *, values: dict,
                  status_code: int = 200, error: str | None = None) -> HTMLResponse:
    return render(request, "receipt_new.html", user, status_code=status_code, error=error,
                  values=values, vendor_options=[("", "Choose a vendor")] + _vendor_options(db),
                  project_options=_project_options(db),
                  company_options=[("", "Choose the CBS account")] + company_account_options(db),
                  paid_from_options=_vendor_account_options(db),
                  methods=RECEIPT_METHODS, today=today_in(user.timezone).isoformat())


# ---- vendor receipts ---------------------------------------------------------

@router.get("/receipts")
def receipts_list(request: Request, user: ReceiptReader, db: Session = Depends(get_db),
                  status: str = ""):
    status = status if status in ("RECORDED", "RECONCILED", "VOIDED") else ""
    return render(request, "receipts_list.html", user, status_filter=status,
                  rows=receipts.list_receipts(db, user, status or None),
                  can_write=Role.INTERNAL.value in user.role_names)


@router.get("/receipts/new")
def receipt_new(request: Request, user: ReceiptWriter, db: Session = Depends(get_db)):
    return _receipt_form(request, db, user, values={"currency": "USD"})


@router.post("/receipts/new", dependencies=CSRF)
async def receipt_create(request: Request, user: ReceiptWriter, db: Session = Depends(get_db)):
    form = await request.form()
    values = dict(form)
    try:
        receipt = receipts.record_receipt(
            db, actor=user,
            vendor_id=_uuid_or_none(form_text(form, "vendor_id")),
            project_id=_uuid_or_none(form_opt(form, "project_id") or ""),
            amount=form_text(form, "amount"),
            currency=form_text(form, "currency"),
            received_on=date.fromisoformat(form_text(form, "received_on")),
            method=form_text(form, "method"),
            received_into_account_id=_uuid_or_none(form_text(form, "received_into_account_id")),
            paid_from_account_id=_uuid_or_none(form_opt(form, "paid_from_account_id") or ""),
            external_reference=form_opt(form, "external_reference"),
        )
    except ValueError as exc:
        db.rollback()
        return _receipt_form(request, db, user, values=values, status_code=400, error=str(exc))
    return RedirectResponse(f"/internal/receipts/{receipt.id}?saved=1", status_code=303)


def _receipt_detail(request: Request, db: Session, user: User, receipt_id: uuid.UUID,
                    status_code: int = 200, error: str | None = None) -> HTMLResponse:
    receipt = receipts.get_receipt(db, user, receipt_id)
    vendor = db.get(Vendor, receipt.vendor_id)
    return render(request, "receipt_detail.html", user, status_code=status_code, error=error,
                  receipt=receipt, vendor=vendor,
                  can_write=Role.INTERNAL.value in user.role_names,
                  attachments=attachments.list_for(db, attachments.VENDOR_PAYMENT, receipt.id),
                  can_upload=attachments.can_upload(db, user, attachments.VENDOR_PAYMENT,
                                                    receipt.id),
                  upload_action=f"/internal/receipts/{receipt.id}/attachments")


@router.get("/receipts/{receipt_id}")
def receipt_detail(request: Request, receipt_id: uuid.UUID, user: ReceiptReader,
                   db: Session = Depends(get_db)):
    return _receipt_detail(request, db, user, receipt_id)


@router.post("/receipts/{receipt_id}/attachments", dependencies=CSRF)
async def receipt_attach(request: Request, receipt_id: uuid.UUID, user: ReceiptWriter,
                         db: Session = Depends(get_db)):
    return await handle_upload(request, db, user, attachments.VENDOR_PAYMENT, receipt_id,
                               f"/internal/receipts/{receipt_id}")


@router.post("/receipts/{receipt_id}/reconcile", dependencies=CSRF)
def receipt_reconcile(request: Request, receipt_id: uuid.UUID, user: ReceiptWriter,
                      db: Session = Depends(get_db)):
    try:
        receipts.reconcile(db, actor=user, receipt_id=receipt_id)
    except ValueError as exc:
        db.rollback()
        return _receipt_detail(request, db, user, receipt_id, status_code=400, error=str(exc))
    return RedirectResponse(f"/internal/receipts/{receipt_id}?saved=1", status_code=303)


@router.post("/receipts/{receipt_id}/void", dependencies=CSRF)
async def receipt_void(request: Request, receipt_id: uuid.UUID, user: ReceiptWriter,
                       db: Session = Depends(get_db)):
    form = await request.form()
    try:
        receipts.void(db, actor=user, receipt_id=receipt_id,
                      reason=form_text(form, "reason"))
    except ValueError as exc:
        db.rollback()
        return _receipt_detail(request, db, user, receipt_id, status_code=400, error=str(exc))
    return RedirectResponse(f"/internal/receipts/{receipt_id}?saved=1", status_code=303)


# ---- contractor payouts -------------------------------------------------------

def _payable_invoices(db: Session) -> list[Invoice]:
    return list(db.scalars(select(Invoice).where(
        Invoice.status.in_(("APPROVED", "PAYMENT_IN_PROGRESS"))).order_by(Invoice.created_at)).all())


def _payout_form(request: Request, db: Session, user: User, *, values: dict,
                 status_code: int = 200, error: str | None = None) -> HTMLResponse:
    invoice_id = _uuid_or_none(values.get("invoice_id"))
    invoice = db.get(Invoice, invoice_id) if invoice_id else None
    balance = payouts.balance_due(db, invoice) if invoice else None
    invoice_options = [("", "Choose an invoice")] + [
        (str(i.id), f"{i.invoice_number} · {i.owner.full_name} · net pay {i.net_payable} {i.currency}")
        for i in _payable_invoices(db)]
    to_options = [("", "Choose a verified contractor account")]
    if invoice is not None:
        to_options += [(str(a.id), f"{a.label} •••• {a.account_number_last4} ({a.verification_status.lower()})")
                       for a in db.scalars(select(BankAccount).where(
                           BankAccount.owner_type == "CONTRACTOR",
                           BankAccount.owner_user_id == invoice.user_id,
                           BankAccount.status == "ACTIVE")).all()]
    return render(request, "payout_new.html", user, status_code=status_code, error=error,
                  values=values, invoice_options=invoice_options, selected=invoice,
                  balance=balance, company_options=[("", "Choose the CBS account")] + company_account_options(db),
                  to_options=to_options, methods=PAYOUT_METHODS)


@router.get("/payouts")
def payouts_list(request: Request, user: PayoutReader, db: Session = Depends(get_db),
                 status: str = ""):
    status = status if status in ("PLANNED", "PAID", "VOIDED") else ""
    return render(request, "payouts_list.html", user, status_filter=status,
                  rows=payouts.list_payouts(db, user, status or None),
                  can_write=Role.FINANCE.value in user.role_names)


@router.get("/payouts/new")
def payout_new(request: Request, user: PayoutWriter, db: Session = Depends(get_db),
               invoice_id: str = ""):
    return _payout_form(request, db, user, values={"invoice_id": invoice_id, "method": "ACH"})


@router.post("/payouts/new", dependencies=CSRF)
async def payout_create(request: Request, user: PayoutWriter, db: Session = Depends(get_db)):
    form = await request.form()
    values = dict(form)
    try:
        payout = payouts.plan_payout(
            db, actor=user,
            invoice_id=_uuid_or_none(form_text(form, "invoice_id")),
            amount=form_text(form, "amount"),
            method=form_text(form, "method"),
            paid_from_account_id=_uuid_or_none(form_text(form, "paid_from_account_id")),
            paid_to_account_id=_uuid_or_none(form_text(form, "paid_to_account_id")),
        )
    except ValueError as exc:
        db.rollback()
        return _payout_form(request, db, user, values=values, status_code=400, error=str(exc))
    return RedirectResponse(f"/internal/payouts/{payout.id}?saved=1", status_code=303)


def _payout_detail(request: Request, db: Session, user: User, payout_id: uuid.UUID,
                   status_code: int = 200, error: str | None = None) -> HTMLResponse:
    payout = payouts.get_payout(db, user, payout_id)
    invoice = db.get(Invoice, payout.invoice_id)
    return render(request, "payout_detail.html", user, status_code=status_code, error=error,
                  payout=payout, invoice=invoice,
                  can_write=Role.FINANCE.value in user.role_names,
                  now=as_local(datetime.now(UTC), user.timezone).strftime("%Y-%m-%dT%H:%M"),
                  attachments=attachments.list_for(db, attachments.CONTRACTOR_PAYMENT, payout.id),
                  can_upload=attachments.can_upload(db, user, attachments.CONTRACTOR_PAYMENT,
                                                    payout.id),
                  upload_action=f"/internal/payouts/{payout.id}/attachments")


@router.get("/payouts/{payout_id}")
def payout_detail(request: Request, payout_id: uuid.UUID, user: PayoutReader,
                  db: Session = Depends(get_db)):
    return _payout_detail(request, db, user, payout_id)


@router.post("/payouts/{payout_id}/attachments", dependencies=CSRF)
async def payout_attach(request: Request, payout_id: uuid.UUID, user: PayoutWriter,
                        db: Session = Depends(get_db)):
    return await handle_upload(request, db, user, attachments.CONTRACTOR_PAYMENT, payout_id,
                               f"/internal/payouts/{payout_id}")


@router.post("/payouts/{payout_id}/paid", dependencies=CSRF)
async def payout_mark_paid(request: Request, payout_id: uuid.UUID, user: PayoutWriter,
                           db: Session = Depends(get_db)):
    form = await request.form()
    try:
        raw = form_text(form, "paid_at")
        # The time is typed in the paying user's zone; it is stored in UTC.
        paid_at = from_local_input(raw, user.timezone) if raw else None
        payouts.mark_paid(db, actor=user, payout_id=payout_id, paid_at=paid_at,
                          external_reference=form_opt(form, "external_reference"))
    except ValueError as exc:
        db.rollback()
        return _payout_detail(request, db, user, payout_id, status_code=400, error=str(exc))
    return RedirectResponse(f"/internal/payouts/{payout_id}?saved=1", status_code=303)


@router.post("/payouts/{payout_id}/void", dependencies=CSRF)
async def payout_void(request: Request, payout_id: uuid.UUID, user: PayoutWriter,
                      db: Session = Depends(get_db)):
    form = await request.form()
    try:
        payouts.void(db, actor=user, payout_id=payout_id, reason=form_text(form, "reason"))
    except ValueError as exc:
        db.rollback()
        return _payout_detail(request, db, user, payout_id, status_code=400, error=str(exc))
    return RedirectResponse(f"/internal/payouts/{payout_id}?saved=1", status_code=303)


# ---- reports ------------------------------------------------------------------

def _period(start: str, end: str, tz: str) -> tuple[date, date]:
    today = today_in(tz)
    try:
        s = date.fromisoformat(start) if start else date(today.year, 1, 1)
        e = date.fromisoformat(end) if end else today
    except ValueError as exc:
        raise ValueError("Enter the report dates as YYYY-MM-DD") from exc
    if e < s:
        raise ValueError("The end date must be on or after the start date")
    return s, e


def _optional_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if value else None
    except ValueError:
        return None


def _report_filter(contractor: str, project: str) -> reports.ReportFilter:
    return reports.ReportFilter(contractor_id=_optional_uuid(contractor),
                                project_id=_optional_uuid(project))


@router.get("/reports")
def reports_page(request: Request, user: PayoutReader, db: Session = Depends(get_db),
                 start: str = "", end: str = "", contractor: str = "", project: str = ""):
    flt = _report_filter(contractor, project)
    try:
        s, e = _period(start, end, user.timezone)
        error = None
    except ValueError as exc:
        s, e, error = today_in(user.timezone), today_in(user.timezone), str(exc)
    built = [] if error else [reports.build(db, user, key, s, e, flt) for key in REPORT_KEYS]
    profiles = db.scalars(select(ContractorProfile).order_by(ContractorProfile.legal_name)).all()
    project_rows = db.scalars(select(Project).order_by(Project.code)).all()
    return render(request, "reports.html", user, error=error, start=s.isoformat(),
                  end=e.isoformat(), reports=built, labels=BUCKET_LABELS,
                  contractor_options=[("", "All contractors")] + [
                      (str(p.user_id), p.legal_name) for p in profiles],
                  project_options=[("", "All projects")] + [
                      (str(p.id), f"{p.code} {p.name}") for p in project_rows],
                  selected_contractor=str(flt.contractor_id or ""),
                  selected_project=str(flt.project_id or ""))


@router.get("/reports/{key}.csv")
def report_csv(request: Request, key: str, user: PayoutReader, db: Session = Depends(get_db),
               start: str = "", end: str = "", contractor: str = "", project: str = ""):
    if key not in REPORT_KEYS:
        return Response("Unknown report", status_code=404)
    try:
        s, e = _period(start, end, user.timezone)
    except ValueError as exc:
        return Response(str(exc), status_code=400)
    text = reports.export(db, user, key, s, e, _report_filter(contractor, project))
    filename = f"cbs-{key}-{s.isoformat()}-{e.isoformat()}.csv"
    return Response(content=text, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})

"""Internal area: approvals inbox, timesheet views, contractor profiles, bank accounts."""

import re
import uuid
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from cbs_portal.models.approvals import ApprovalInstance
from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import Role, User
from cbs_portal.models.invoices import Invoice
from cbs_portal.models.timesheets import Timesheet
from cbs_portal.models.vendors import Vendor
from cbs_portal.security.rbac import require_any_role
from cbs_portal.services import (
    approvals,
    bank_accounts,
    contractors,
    decisions,
    projects,
    timesheets,
    workflow,
)
from cbs_portal.services.bank_accounts import BankAccountData
from cbs_portal.web.deps import get_db, verify_form_csrf
from cbs_portal.web.render import form_opt, form_text, render

router = APIRouter(prefix="/internal")
InternalUser = Annotated[
    User,
    Depends(require_any_role(Role.INTERNAL, Role.FINANCE, Role.APPROVER, Role.ADMIN)),
]
ApproverUser = Annotated[User, Depends(require_any_role(Role.APPROVER))]
BankReader = Annotated[
    User, Depends(require_any_role(Role.INTERNAL, Role.FINANCE, Role.ADMIN))
]
BankWriter = Annotated[User, Depends(require_any_role(Role.INTERNAL, Role.ADMIN))]
BankRevealer = Annotated[User, Depends(require_any_role(Role.FINANCE, Role.ADMIN))]
CSRF = [Depends(verify_form_csrf)]


# ---- approvals inbox --------------------------------------------------------

def _inbox_rows(db: Session, approver: User) -> list[dict]:
    rows = []
    for task in approvals.open_tasks_for(db, approver):
        instance = db.get(ApprovalInstance, task.instance_id)
        if instance.entity_type == "INVOICE":
            invoice = db.get(Invoice, instance.entity_id)
            rows.append({
                "task": task,
                "kind": "Invoice",
                "owner": invoice.owner.full_name,
                "title": invoice.invoice_number,
                "subtitle": (f"Period {invoice.period_start} to {invoice.period_end} "
                             f"&middot; net pay {invoice.net_payable} {invoice.currency}"),
                "link": f"/internal/invoices/{invoice.id}",
            })
        else:
            timesheet = db.get(Timesheet, instance.entity_id)
            rows.append({
                "task": task,
                "kind": "Timesheet",
                "owner": timesheet.owner.full_name,
                "title": f"Week of {timesheet.week_start}",
                "subtitle": f"{len(timesheet.entries)} entries &middot; {timesheet.total_hours} h",
                "link": f"/internal/timesheets/{timesheet.id}",
            })
    return rows


def _render_inbox(request: Request, db: Session, user: User, status_code: int = 200,
                  error: str | None = None) -> HTMLResponse:
    return render(request, "internal_approvals.html", user, status_code=status_code,
                  error=error, rows=_inbox_rows(db, user))


@router.get("/approvals")
def approvals_inbox(request: Request, user: ApproverUser, db: Session = Depends(get_db)):
    return _render_inbox(request, db, user)


INVOICE_PAGE = re.compile(r"/internal/invoices/[0-9a-fA-F-]{36}")


@router.post("/approvals/{task_id}/decide", dependencies=CSRF)
async def decide(request: Request, task_id: uuid.UUID, user: ApproverUser,
                 db: Session = Depends(get_db)):
    form = await request.form()
    # Decisions made from an invoice page come back to that page; only invoice pages are allowed.
    back = form_text(form, "next")
    back = back if INVOICE_PAGE.fullmatch(back) else ""
    try:
        decisions.decide(
            db, actor=user, task_id=task_id,
            decision=form_text(form, "decision"), comment=form_opt(form, "comment"),
        )
    except ValueError as exc:
        db.rollback()
        if back:
            return RedirectResponse(f"{back}?decision_error={quote(str(exc))}", status_code=303)
        return _render_inbox(request, db, user, status_code=400, error=str(exc))
    return RedirectResponse(f"{back}?done=1" if back else "/internal/approvals?done=1",
                            status_code=303)


# ---- timesheets (read-only for internal viewers) ---------------------------

@router.get("/timesheets")
def timesheets_list(request: Request, user: InternalUser, db: Session = Depends(get_db),
                    status: str | None = None):
    status = status or None
    return render(request, "timesheet_list.html", user, base="/internal",
                  rows=timesheets.list_timesheets(db, user, status=status),
                  status_filter=status or "", statuses=timesheets.STATUSES)


@router.get("/timesheets/{timesheet_id}")
def timesheet_detail(request: Request, timesheet_id: uuid.UUID, user: InternalUser,
                     db: Session = Depends(get_db)):
    timesheet = timesheets.get_timesheet_for_viewer(db, user, timesheet_id)
    current = timesheets.current_round(db, timesheet)
    return render(request, "timesheet_detail.html", user, base="/internal",
                  timesheet=timesheet, chain=approvals.chain_view(db, current),
                  chain_name=approvals.chain_name(db, current),
                  round_status=current.status if current else None,
                  history=workflow.history(db, "TIMESHEET", timesheet.id),
                  is_admin=False)


# ---- contractor profiles ----------------------------------------------------

@router.get("/contractors")
def contractors_list(request: Request, user: InternalUser, db: Session = Depends(get_db)):
    return render(request, "internal_contractors.html", user,
                  profiles=contractors.list_contractors(db, user))


@router.get("/contractors/{user_id}")
def contractor_profile(request: Request, user_id: uuid.UUID, user: InternalUser,
                       db: Session = Depends(get_db)):
    contractor_user, profile = contractors.get_profile_for_viewer(db, user, user_id)
    can_see_bank = bool(user.role_names & {"INTERNAL", "FINANCE", "ADMIN"})
    accounts = (
        [{"account": a, "owner": bank_accounts.owner_label(db, a)}
         for a in bank_accounts.list_bank_accounts(db, user, owner_user_id=user_id)]
        if can_see_bank else []
    )
    return render(request, "internal_contractor_profile.html", user,
                  contractor=contractor_user, profile=profile,
                  assignments=projects.list_assignments_for_user(db, user_id),
                  can_see_bank=can_see_bank, accounts=accounts,
                  recent_timesheets=timesheets.list_own_timesheets_for_user(db, user_id))


# ---- bank accounts ----------------------------------------------------------

def _bank_rows(db: Session, viewer: User) -> list[dict]:
    rows = []
    for account in bank_accounts.list_bank_accounts(db, viewer):
        pending = account.verification_status == "PENDING_VERIFICATION"
        rows.append({
            "account": account,
            "owner": bank_accounts.owner_label(db, account),
            "can_verify": pending and account.created_by != viewer.id
            and bool(viewer.role_names & {"INTERNAL", "ADMIN"}),
            "can_deactivate": account.status == "ACTIVE"
            and bool(viewer.role_names & {"INTERNAL", "ADMIN"}),
            "can_reveal": bool(viewer.role_names & {"FINANCE", "ADMIN"}),
        })
    return rows


def _owner_options(db: Session) -> dict:
    profiles = list(db.scalars(select(ContractorProfile)).all())
    return {"contractor_options": [(str(p.user_id), f"{p.legal_name} ({p.employee_code})")
                                   for p in profiles],
            "vendor_options": [(str(v.id), v.name) for v in db.scalars(select(Vendor)).all()]}


@router.get("/bank-accounts")
def bank_accounts_list(request: Request, user: BankReader, db: Session = Depends(get_db)):
    return render(request, "internal_bank_accounts.html", user, rows=_bank_rows(db, user))


@router.get("/bank-accounts/new")
def bank_account_new(request: Request, user: BankWriter, db: Session = Depends(get_db)):
    return render(request, "internal_bank_account_form.html", user, values={},
                  **_owner_options(db))


@router.post("/bank-accounts/new", dependencies=CSRF)
async def bank_account_create(request: Request, user: BankWriter, db: Session = Depends(get_db)):
    form = await request.form()
    owner_type = form_text(form, "owner_type")
    owner_id = form_opt(form, "owner_id")
    try:
        owner_uuid = uuid.UUID(owner_id) if owner_id else None
    except ValueError:
        owner_uuid = None
    try:
        account = bank_accounts.create_bank_account(
            db,
            cipher=request.app.state.bank_cipher,
            actor=user,
            data=BankAccountData(
                owner_type=owner_type,
                owner_user_id=owner_uuid if owner_type == "CONTRACTOR" else None,
                owner_vendor_id=owner_uuid if owner_type == "VENDOR" else None,
                label=form_text(form, "label"),
                bank_name=form_text(form, "bank_name"),
                account_holder_name=form_text(form, "account_holder_name"),
                account_type=form_text(form, "account_type") or "CHECKING",
                country=form_text(form, "country"),
                currency=form_text(form, "currency"),
                account_number=str(form.get("account_number", "")),
                routing_or_sort=form_opt(form, "routing_or_sort"),
                iban=form_opt(form, "iban"),
                swift_bic=form_opt(form, "swift_bic"),
            ),
        )
    except ValueError as exc:
        db.rollback()
        return render(request, "internal_bank_account_form.html", user, status_code=400,
                      error=str(exc), values=dict(form), **_owner_options(db))
    return RedirectResponse(f"/internal/bank-accounts?saved={account.id}", status_code=303)


def _rerender_list(request: Request, db: Session, user: User, error: str) -> HTMLResponse:
    db.rollback()
    return render(request, "internal_bank_accounts.html", user, status_code=400,
                  rows=_bank_rows(db, user), error=error)


@router.post("/bank-accounts/{account_id}/verify", dependencies=CSRF)
def bank_account_verify(request: Request, account_id: uuid.UUID, user: BankWriter,
                        db: Session = Depends(get_db)):
    account = bank_accounts.get_bank_account(db, account_id)
    try:
        bank_accounts.verify_bank_account(db, actor=user, account=account)
    except ValueError as exc:
        return _rerender_list(request, db, user, str(exc))
    return RedirectResponse("/internal/bank-accounts?verified=1", status_code=303)


@router.post("/bank-accounts/{account_id}/deactivate", dependencies=CSRF)
def bank_account_deactivate(request: Request, account_id: uuid.UUID, user: BankWriter,
                            db: Session = Depends(get_db)):
    account = bank_accounts.get_bank_account(db, account_id)
    try:
        bank_accounts.deactivate_bank_account(db, actor=user, account=account)
    except ValueError as exc:
        return _rerender_list(request, db, user, str(exc))
    return RedirectResponse("/internal/bank-accounts?deactivated=1", status_code=303)


@router.get("/bank-accounts/{account_id}/reveal")
def bank_account_reveal_form(request: Request, account_id: uuid.UUID, user: BankRevealer,
                             db: Session = Depends(get_db)):
    account = bank_accounts.get_bank_account(db, account_id)
    return render(request, "internal_bank_reveal.html", user, account=account,
                  owner=bank_accounts.owner_label(db, account), number=None, error=None)


@router.post("/bank-accounts/{account_id}/reveal", dependencies=CSRF)
async def bank_account_reveal(request: Request, account_id: uuid.UUID, user: BankRevealer,
                              db: Session = Depends(get_db)):
    account = bank_accounts.get_bank_account(db, account_id)
    form = await request.form()
    number, error = None, None
    try:
        number = bank_accounts.reveal_account_number(
            db, cipher=request.app.state.bank_cipher, actor=user, account=account,
            reason=str(form.get("reason", "")),
        )
    except ValueError as exc:
        db.rollback()
        error = str(exc)
    response = render(request, "internal_bank_reveal.html", user, account=account,
                      owner=bank_accounts.owner_label(db, account), number=number,
                      error=error, status_code=400 if error else 200)
    response.headers["Cache-Control"] = "no-store"
    return response

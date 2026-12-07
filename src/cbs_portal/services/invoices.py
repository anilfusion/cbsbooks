"""Contractor invoices.

An invoice is built from APPROVED, not-yet-billed timesheet hours (and optional adjustment lines).
It can be edited until it is APPROVED. Submitting starts an INVOICE approval round through the
same engine as timesheets. Returned invoices can be edited and resubmitted. Rejected and
cancelled invoices release their hours so they can be billed again.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cbs_portal.models.approvals import ApprovalInstance
from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import Role, User
from cbs_portal.models.invoices import Invoice, InvoiceLine, InvoiceRevision
from cbs_portal.models.projects import ProjectAssignment
from cbs_portal.models.timesheets import Timesheet, TimesheetEntry
from cbs_portal.security.errors import Forbidden, NotFound
from cbs_portal.security.permissions import PROFILE_VIEWERS
from cbs_portal.services import approvals, audit, workflow

ENTITY = "INVOICE"
EDITABLE_STATUSES = ("DRAFT", "SUBMITTED", "RETURNED")
CENT = Decimal("0.01")
BUCKETS = {
    "draft": ("DRAFT",),
    "in_progress": ("SUBMITTED", "RETURNED", "APPROVED", "PAYMENT_IN_PROGRESS"),
    "paid": ("PAID",),
    "closed": ("REJECTED", "CANCELLED"),
}
PROFILE_VIEWERS_VALUES = frozenset(r.value for r in PROFILE_VIEWERS)
BUCKET_LABELS = {
    "draft": "Draft",
    "in_progress": "In progress",
    "paid": "Paid",
    "closed": "Closed",
}


@dataclass(frozen=True)
class Priced:
    entry: TimesheetEntry
    rate: Decimal
    currency: str


def money(value) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def bucket_for(status: str) -> str:
    for bucket, statuses in BUCKETS.items():
        if status in statuses:
            return bucket
    return "in_progress"


def _roles(user: User) -> set[str]:
    return user.role_names


def _require_contractor(actor: User) -> None:
    if Role.CONTRACTOR.value not in _roles(actor):
        raise Forbidden()


def _clean(text_value: str | None) -> str | None:
    cleaned = (text_value or "").strip()
    return cleaned or None


# ---- pricing and eligibility ------------------------------------------------

def _assignment_for(db: Session, user_id: uuid.UUID, project_id: uuid.UUID,
                    day: date) -> ProjectAssignment | None:
    return db.scalar(select(ProjectAssignment).where(
        ProjectAssignment.user_id == user_id,
        ProjectAssignment.project_id == project_id,
        ProjectAssignment.is_active.is_(True),
        ProjectAssignment.start_date <= day,
        or_(ProjectAssignment.end_date.is_(None), ProjectAssignment.end_date >= day),
    ))


def eligible_entries(db: Session, owner_id: uuid.UUID, start: date,
                     end: date) -> list[TimesheetEntry]:
    """Approved hours in the period that are not on any invoice and whose project the
    contractor was assigned to on that day."""
    billed = select(InvoiceLine.timesheet_entry_id).where(
        InvoiceLine.timesheet_entry_id.is_not(None))
    rows = db.scalars(
        select(TimesheetEntry)
        .join(Timesheet, Timesheet.id == TimesheetEntry.timesheet_id)
        .where(
            Timesheet.user_id == owner_id,
            Timesheet.status == "APPROVED",
            TimesheetEntry.work_date >= start,
            TimesheetEntry.work_date <= end,
            ~TimesheetEntry.id.in_(billed),
        )
        .order_by(TimesheetEntry.work_date, TimesheetEntry.created_at)
    ).all()
    return [e for e in rows
            if _assignment_for(db, owner_id, e.project_id, e.work_date) is not None]


def _price(db: Session, owner_id: uuid.UUID, entry: TimesheetEntry) -> Priced:
    assignment = _assignment_for(db, owner_id, entry.project_id, entry.work_date)
    if assignment is None:
        raise ValueError(f"You were not assigned to {entry.project.code} on {entry.work_date}")
    profile = db.get(ContractorProfile, owner_id)
    rate = assignment.hourly_rate
    if rate is None and profile is not None:
        rate = profile.default_hourly_rate
    currency = assignment.currency or (profile.default_currency if profile else None)
    if rate is None or not currency:
        raise ValueError(f"No hourly rate is set for {entry.project.code}. Ask an admin.")
    return Priced(entry=entry, rate=Decimal(rate), currency=currency)


TDS_RATE = Decimal("0.10")


def _recalculate(invoice: Invoice) -> None:
    subtotal = sum((line.amount for line in invoice.lines), Decimal(0))
    invoice.subtotal = subtotal
    invoice.total_amount = subtotal + (invoice.tax_amount or Decimal(0))
    invoice.tds_amount = (subtotal * TDS_RATE).quantize(CENT, rounding=ROUND_HALF_UP)
    invoice.net_payable = invoice.total_amount - invoice.tds_amount


def _next_number(db: Session, today: date) -> str:
    sequence_value = db.scalar(text("SELECT nextval('invoice_number_seq')"))
    return f"CBS-INV-{today.year}-{sequence_value:06d}"


def _append_entry_lines(db: Session, invoice: Invoice, priced: list[Priced]) -> None:
    next_no = max((line.line_no for line in invoice.lines), default=0) + 1
    for item in priced:
        entry = item.entry
        invoice.lines.append(InvoiceLine(
            line_no=next_no,
            line_type="TIMESHEET",
            timesheet_entry_id=entry.id,
            project_id=entry.project_id,
            work_date=entry.work_date,
            description=f"{entry.project.code} {entry.project.name}: {entry.task}",
            quantity=entry.hours,
            unit_rate=item.rate,
            amount=money(entry.hours * item.rate),
        ))
        next_no += 1
    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError as exc:
        raise ValueError("Some of these hours were just billed on another invoice. "
                         "Refresh the page and try again.") from exc
    _recalculate(invoice)


def _selected_priced(db: Session, owner: User, start: date, end: date,
                     entry_ids: list[uuid.UUID]) -> list[Priced]:
    eligible = {e.id: e for e in eligible_entries(db, owner.id, start, end)}
    missing = [i for i in entry_ids if i not in eligible]
    if missing:
        raise ValueError("Some selected hours are no longer available for invoicing. "
                         "Refresh the page and select again.")
    entries = sorted((eligible[i] for i in set(entry_ids)),
                     key=lambda e: (e.work_date, e.created_at))
    return [_price(db, owner.id, e) for e in entries]


# ---- snapshots and revisions ------------------------------------------------

def _snapshot(invoice: Invoice) -> dict:
    return {
        "invoice_number": invoice.invoice_number,
        "status": invoice.status,
        "period_start": invoice.period_start.isoformat(),
        "period_end": invoice.period_end.isoformat(),
        "currency": invoice.currency,
        "subtotal": str(invoice.subtotal),
        "total_amount": str(invoice.total_amount),
        "tds_amount": str(invoice.tds_amount),
        "net_payable": str(invoice.net_payable),
        "notes": invoice.notes,
        "lines": [{
            "line_no": line.line_no,
            "line_type": line.line_type,
            "description": line.description,
            "quantity": str(line.quantity),
            "unit_rate": str(line.unit_rate),
            "amount": str(line.amount),
            "timesheet_entry_id": str(line.timesheet_entry_id) if line.timesheet_entry_id else None,
        } for line in invoice.lines],
    }


def _revision(db: Session, actor: User, invoice: Invoice, reason: str) -> None:
    last = db.scalar(select(func.max(InvoiceRevision.revision_no)).where(
        InvoiceRevision.invoice_id == invoice.id)) or 0
    db.add(InvoiceRevision(invoice_id=invoice.id, revision_no=last + 1,
                           snapshot=_snapshot(invoice), reason=reason, created_by=actor.id))
    db.flush()


# ---- loading and guards -----------------------------------------------------

def _lock_own(db: Session, actor: User, invoice_id: uuid.UUID) -> Invoice:
    _require_contractor(actor)
    invoice = db.scalar(select(Invoice).where(Invoice.id == invoice_id)
                        .with_for_update(of=Invoice))
    if invoice is None or invoice.user_id != actor.id:
        raise NotFound()
    return invoice


def _assert_editable(invoice: Invoice) -> None:
    if invoice.status not in EDITABLE_STATUSES:
        raise ValueError(f"This invoice is {invoice.status.replace('_', ' ').lower()} "
                         "and can no longer be changed.")


def _after_edit(db: Session, actor: User, invoice: Invoice, change: str) -> None:
    """Common tail for every edit: bump the version, save a revision, and restart the
    active approval step if the invoice is under review (D4)."""
    _recalculate(invoice)
    invoice.version += 1
    db.flush()
    _revision(db, actor, invoice, "EDITED")
    audit.record(db, actor=actor, action="INVOICE_EDITED", entity_type=ENTITY,
                 entity_id=invoice.id, reason=None,
                 after={"change": change, "status": invoice.status,
                        "total": str(invoice.total_amount)})
    if invoice.status == "SUBMITTED" and invoice.current_instance_id:
        instance = db.get(ApprovalInstance, invoice.current_instance_id)
        approvals.reset_current_step(db, actor=actor, instance=instance)
        workflow.record_transition(
            db, entity_type=ENTITY, entity_id=invoice.id, from_status="SUBMITTED",
            to_status="SUBMITTED", actor=actor,
            comment=f"Edited during review: step {instance.current_step_no} restarted")


# ---- contractor operations --------------------------------------------------

def create_invoice(db: Session, *, actor: User, start: date, end: date,
                   entry_ids: list[uuid.UUID], notes: str | None = None) -> Invoice:
    _require_contractor(actor)
    if end < start:
        raise ValueError("The period end must be on or after the start")
    if not entry_ids:
        raise ValueError("Select at least one hour entry")
    priced = _selected_priced(db, actor, start, end, entry_ids)
    currencies = {p.currency for p in priced}
    if len(currencies) > 1:
        raise ValueError("Hours in different currencies cannot go on one invoice. "
                         "Split them into two invoices.")
    invoice = Invoice(
        invoice_number=_next_number(db, date.today()),
        user_id=actor.id,
        period_start=start,
        period_end=end,
        currency=currencies.pop(),
        subtotal=Decimal(0),
        tax_amount=Decimal(0),
        total_amount=Decimal(0),
        tds_amount=Decimal(0),
        net_payable=Decimal(0),
        status="DRAFT",
        notes=_clean(notes),
        version=1,
    )
    db.add(invoice)
    db.flush()
    _append_entry_lines(db, invoice, priced)
    _revision(db, actor, invoice, "CREATED")
    workflow.record_transition(db, entity_type=ENTITY, entity_id=invoice.id, from_status=None,
                               to_status="DRAFT", actor=actor)
    audit.record(db, actor=actor, action="INVOICE_CREATED", entity_type=ENTITY,
                 entity_id=invoice.id, reason=None,
                 after={"number": invoice.invoice_number, "lines": len(invoice.lines),
                        "total": str(invoice.total_amount)})
    return invoice


def add_hours(db: Session, *, actor: User, invoice_id: uuid.UUID,
              entry_ids: list[uuid.UUID]) -> Invoice:
    invoice = _lock_own(db, actor, invoice_id)
    _assert_editable(invoice)
    if not entry_ids:
        raise ValueError("Select at least one hour entry")
    priced = _selected_priced(db, actor, invoice.period_start, invoice.period_end, entry_ids)
    if any(p.currency != invoice.currency for p in priced):
        raise ValueError(f"These hours are in a different currency from this invoice "
                         f"({invoice.currency}).")
    _append_entry_lines(db, invoice, priced)
    _after_edit(db, actor, invoice, f"added {len(priced)} hour entries")
    return invoice


def remove_line(db: Session, *, actor: User, invoice_id: uuid.UUID,
                line_id: uuid.UUID) -> Invoice:
    invoice = _lock_own(db, actor, invoice_id)
    _assert_editable(invoice)
    line = next((ln for ln in invoice.lines if ln.id == line_id), None)
    if line is None:
        raise NotFound()
    invoice.lines.remove(line)
    db.flush()
    _after_edit(db, actor, invoice, f"removed line {line.line_no}")
    return invoice


def add_adjustment(db: Session, *, actor: User, invoice_id: uuid.UUID, description: str,
                   amount: str) -> Invoice:
    invoice = _lock_own(db, actor, invoice_id)
    _assert_editable(invoice)
    text_value = (description or "").strip()
    if not text_value:
        raise ValueError("Describe the adjustment")
    try:
        value = money(Decimal((amount or "").strip()))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Enter the amount as a number, for example 250.00") from exc
    if value <= 0:
        raise ValueError("The amount must be more than zero")
    next_no = max((ln.line_no for ln in invoice.lines), default=0) + 1
    invoice.lines.append(InvoiceLine(
        line_no=next_no, line_type="ADJUSTMENT", description=text_value[:500],
        quantity=Decimal(1), unit_rate=value, amount=value,
    ))
    db.flush()
    _after_edit(db, actor, invoice, f"added adjustment {text_value[:60]}")
    return invoice


def save_notes(db: Session, *, actor: User, invoice_id: uuid.UUID, notes: str | None) -> Invoice:
    invoice = _lock_own(db, actor, invoice_id)
    _assert_editable(invoice)
    invoice.notes = _clean(notes)
    _after_edit(db, actor, invoice, "notes")
    return invoice


def submit(db: Session, *, actor: User, invoice_id: uuid.UUID) -> Invoice:
    invoice = _lock_own(db, actor, invoice_id)
    if invoice.status not in ("DRAFT", "RETURNED"):
        raise ValueError("Only a draft or returned invoice can be submitted")
    if not invoice.lines:
        raise ValueError("Add at least one line before submitting")
    previous = invoice.status
    template = approvals.select_template(db, entity_type=ENTITY, owner_id=actor.id,
                                         project_ids=approvals.chain_projects(db, entity_type=ENTITY, entity_id=invoice.id))
    instance = approvals.start_round(db, entity_type=ENTITY, entity_id=invoice.id,
                                     owner=actor, template=template)
    invoice.current_instance_id = instance.id
    invoice.status = "SUBMITTED"
    invoice.submitted_at = datetime.now(UTC)
    invoice.decided_at = None
    invoice.decision_comment = None
    invoice.version += 1
    db.flush()
    _revision(db, actor, invoice, "RESUBMITTED" if previous == "RETURNED" else "SUBMITTED")
    workflow.record_transition(db, entity_type=ENTITY, entity_id=invoice.id,
                               from_status=previous, to_status="SUBMITTED", actor=actor,
                               comment=f"Round {instance.round_no} started")
    audit.record(db, actor=actor, action="INVOICE_SUBMITTED", entity_type=ENTITY,
                 entity_id=invoice.id, reason=None, after={"round": instance.round_no})
    return invoice


def withdraw(db: Session, *, actor: User, invoice_id: uuid.UUID) -> Invoice:
    invoice = _lock_own(db, actor, invoice_id)
    if invoice.status != "SUBMITTED" or invoice.current_instance_id is None:
        raise ValueError("Only a submitted invoice can be withdrawn")
    instance = db.get(ApprovalInstance, invoice.current_instance_id)
    approvals.withdraw_round(db, actor=actor, instance=instance, reason="Withdrawn by contractor")
    invoice.status = "DRAFT"
    invoice.current_instance_id = None
    invoice.submitted_at = None
    invoice.version += 1
    db.flush()
    workflow.record_transition(db, entity_type=ENTITY, entity_id=invoice.id,
                               from_status="SUBMITTED", to_status="DRAFT", actor=actor,
                               comment="Withdrawn by contractor")
    return invoice


def cancel(db: Session, *, actor: User, invoice_id: uuid.UUID) -> Invoice:
    invoice = _lock_own(db, actor, invoice_id)
    if invoice.status not in ("DRAFT", "RETURNED"):
        raise ValueError("Only a draft or returned invoice can be cancelled. "
                         "Withdraw it first if it is under review.")
    previous = invoice.status
    invoice.lines.clear()
    db.flush()
    _recalculate(invoice)
    invoice.status = "CANCELLED"
    invoice.cancelled_at = datetime.now(UTC)
    invoice.version += 1
    db.flush()
    workflow.record_transition(db, entity_type=ENTITY, entity_id=invoice.id,
                               from_status=previous, to_status="CANCELLED", actor=actor,
                               comment="Cancelled; hours released")
    audit.record(db, actor=actor, action="INVOICE_CANCELLED", entity_type=ENTITY,
                 entity_id=invoice.id, reason=None, after={"previous": previous})
    return invoice


# ---- approval outcomes ------------------------------------------------------

def decide_task(db: Session, *, actor: User, task_id: uuid.UUID, decision: str,
                comment: str | None) -> approvals.DecisionOutcome:
    outcome = approvals.decide(db, task_id=task_id, actor=actor, decision=decision,
                               comment=comment)
    invoice = db.get(Invoice, outcome.entity_id)
    now = datetime.now(UTC)
    if outcome.result == "APPROVED":
        invoice.status = "APPROVED"
        invoice.approved_at = now
        invoice.decided_at = now
        invoice.decision_comment = None
        workflow.record_transition(db, entity_type=ENTITY, entity_id=invoice.id,
                                   from_status="SUBMITTED", to_status="APPROVED", actor=actor)
    elif outcome.result == "RETURNED":
        invoice.status = "RETURNED"
        invoice.decided_at = now
        invoice.decision_comment = (comment or "").strip()
        workflow.record_transition(db, entity_type=ENTITY, entity_id=invoice.id,
                                   from_status="SUBMITTED", to_status="RETURNED", actor=actor,
                                   comment=f"Returned: {invoice.decision_comment}")
    elif outcome.result == "REJECTED":
        # release the hours first: lines can only change while the invoice is still editable
        invoice.lines.clear()
        db.flush()
        _recalculate(invoice)
        invoice.status = "REJECTED"
        invoice.decided_at = now
        invoice.decision_comment = (comment or "").strip()
        workflow.record_transition(db, entity_type=ENTITY, entity_id=invoice.id,
                                   from_status="SUBMITTED", to_status="REJECTED", actor=actor,
                                   comment=f"Rejected: {invoice.decision_comment}")
    invoice.version += 1
    db.flush()
    return outcome


# ---- reading ----------------------------------------------------------------

def get_invoice_for_viewer(db: Session, viewer: User, invoice_id: uuid.UUID) -> Invoice:
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        raise NotFound()
    if invoice.user_id == viewer.id:
        return invoice
    if _roles(viewer) & PROFILE_VIEWERS_VALUES:
        audit.record(db, actor=viewer, action="INVOICE_VIEWED", entity_type=ENTITY,
                     entity_id=invoice.id, reason=None,
                     after={"owner": str(invoice.user_id)})
        return invoice
    raise Forbidden()



def list_own(db: Session, owner: User, bucket: str | None = None) -> list[Invoice]:
    stmt = select(Invoice).where(Invoice.user_id == owner.id)
    if bucket:
        stmt = stmt.where(Invoice.status.in_(BUCKETS[bucket]))
    return list(db.scalars(stmt.order_by(Invoice.created_at.desc())).all())


def list_for_viewer(db: Session, viewer: User, bucket: str | None = None,
                    contractor_id: uuid.UUID | None = None) -> list[Invoice]:
    if not (_roles(viewer) & PROFILE_VIEWERS_VALUES):
        raise Forbidden()
    stmt = select(Invoice)
    if bucket:
        stmt = stmt.where(Invoice.status.in_(BUCKETS[bucket]))
    if contractor_id:
        stmt = stmt.where(Invoice.user_id == contractor_id)
    return list(db.scalars(stmt.order_by(Invoice.created_at.desc())).all())


def bucket_counts(db: Session, owner_id: uuid.UUID | None = None) -> dict[str, int]:
    counts = {key: 0 for key in BUCKETS}
    stmt = select(Invoice.status, func.count()).group_by(Invoice.status)
    if owner_id:
        stmt = stmt.where(Invoice.user_id == owner_id)
    for status, count in db.execute(stmt).all():
        counts[bucket_for(status)] += count
    return counts


def progress_text(db: Session, invoice: Invoice) -> str:
    """'Step 2 of 3: Finance check, 1 of 2 approved' while under review, otherwise the status."""
    if invoice.status == "RETURNED":
        return "Returned: changes needed"
    if invoice.status != "SUBMITTED" or invoice.current_instance_id is None:
        return invoice.status.replace("_", " ").title()
    instance = db.get(ApprovalInstance, invoice.current_instance_id)
    chain = approvals.chain_view(db, instance)
    total_steps = len(chain)
    for index, step in enumerate(chain, start=1):
        if step["status"] != "ACTIVE":
            continue
        approved = sum(1 for t in step["tasks"] if t["decision"] == "APPROVED")
        needed = len(step["tasks"]) if step["rule"] == "ALL" else 1
        return (f"Step {index} of {total_steps}: {step['name']}, "
                f"{min(approved, needed)} of {needed} approved")
    return "Submitted"


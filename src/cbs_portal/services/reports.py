"""Money and hours reports. Each report is a (headers, rows) pair, shown on screen or exported as CSV."""

import csv
import io
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from cbs_portal.models.banking import BankAccount
from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import User
from cbs_portal.models.invoices import Invoice, InvoiceLine
from cbs_portal.models.money import ContractorPayout, VendorReceipt
from cbs_portal.models.projects import Project
from cbs_portal.models.timesheets import Timesheet, TimesheetEntry
from cbs_portal.models.vendors import Vendor
from cbs_portal.services import audit
from cbs_portal.services.invoices import BUCKET_LABELS, bucket_for
from cbs_portal.services.money import REPORT_READERS, require
from cbs_portal.timeutil import day_range_utc, format_local


@dataclass(frozen=True)
class Report:
    key: str
    title: str
    headers: list[str]
    rows: list[list[str]]


@dataclass(frozen=True)
class ReportFilter:
    """Optional narrowing. Vendor receipts are not linked to a contractor or project, so they
    ignore it."""
    contractor_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None


def _invoice_conditions(flt: ReportFilter) -> list:
    conditions = []
    if flt.contractor_id:
        conditions.append(Invoice.user_id == flt.contractor_id)
    if flt.project_id:
        # An invoice matches when one of its lines is for the project.
        conditions.append(Invoice.id.in_(
            select(InvoiceLine.invoice_id).where(InvoiceLine.project_id == flt.project_id)))
    return conditions


def _entry_conditions(flt: ReportFilter) -> list:
    """Conditions for hours. The timesheet must already be joined."""
    conditions = []
    if flt.contractor_id:
        conditions.append(Timesheet.user_id == flt.contractor_id)
    if flt.project_id:
        conditions.append(TimesheetEntry.project_id == flt.project_id)
    return conditions


def _fmt(value, tz: str) -> str:
    """Times are shown in the zone of the person running the report; dates stay dates."""
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, datetime):
        return format_local(value, tz)
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _invoices(db: Session, start: date, end: date, tz: str, flt: ReportFilter) -> Report:
    from_utc, to_utc = day_range_utc(start, end, tz)
    rows = db.scalars(select(Invoice).where(
        Invoice.created_at >= from_utc, Invoice.created_at < to_utc, *_invoice_conditions(flt)
    ).order_by(Invoice.created_at)).all()
    names = {p.user_id: p.legal_name for p in db.scalars(select(ContractorProfile)).all()}
    return Report(
        key="invoices", title="Invoice status with date-time stamps",
        headers=["Invoice", "Contractor", "Bucket", "Status", "Period start", "Period end",
                 "Currency", "Total", "TDS", "Net pay", "Amount paid", "Created", "Submitted", "Approved",
                 "Paid", "Cancelled"],
        rows=[[i.invoice_number, names.get(i.user_id, ""), BUCKET_LABELS[bucket_for(i.status)],
               i.status, _fmt(i.period_start, tz), _fmt(i.period_end, tz), i.currency,
               _fmt(i.total_amount, tz), _fmt(i.tds_amount, tz), _fmt(i.net_payable, tz),
               _fmt(i.amount_paid, tz), _fmt(i.created_at, tz), _fmt(i.submitted_at, tz),
               _fmt(i.approved_at, tz), _fmt(i.paid_at, tz), _fmt(i.cancelled_at, tz)]
              for i in rows],
    )


def _hours(db: Session, start: date, end: date, tz: str, flt: ReportFilter) -> Report:
    approved = defaultdict(Decimal)
    invoiced = defaultdict(Decimal)
    projects = {p.id: p for p in db.scalars(select(Project)).all()}
    for entry in db.scalars(
        select(TimesheetEntry).join(Timesheet, Timesheet.id == TimesheetEntry.timesheet_id)
        .where(Timesheet.status == "APPROVED", TimesheetEntry.work_date >= start,
               TimesheetEntry.work_date <= end, *_entry_conditions(flt))
    ).all():
        approved[entry.project_id] += Decimal(entry.hours)
    for entry in db.scalars(
        select(TimesheetEntry).join(InvoiceLine, InvoiceLine.timesheet_entry_id == TimesheetEntry.id)
        .join(Timesheet, Timesheet.id == TimesheetEntry.timesheet_id)
        .where(TimesheetEntry.work_date >= start, TimesheetEntry.work_date <= end,
               *_entry_conditions(flt))
    ).all():
        invoiced[entry.project_id] += Decimal(entry.hours)
    rows = []
    for project_id in sorted(approved, key=lambda pid: projects[pid].code):
        a, i = approved[project_id], invoiced[project_id]
        rows.append([projects[project_id].code, projects[project_id].name,
                     f"{a:.2f}", f"{i:.2f}", f"{a - i:.2f}"])
    return Report(
        key="hours", title="Approved hours by project",
        headers=["Project code", "Project", "Approved hours", "On an invoice", "Not yet invoiced"],
        rows=rows,
    )


def _hours_by_task(db: Session, start: date, end: date, tz: str,
                   flt: ReportFilter) -> Report:
    """Hours per project and task: approved, already on an invoice, and not yet invoiced."""
    approved = defaultdict(Decimal)
    invoiced = defaultdict(Decimal)
    projects = {p.id: p for p in db.scalars(select(Project)).all()}
    for entry in db.scalars(
        select(TimesheetEntry).join(Timesheet, Timesheet.id == TimesheetEntry.timesheet_id)
        .where(Timesheet.status == "APPROVED", TimesheetEntry.work_date >= start,
               TimesheetEntry.work_date <= end, *_entry_conditions(flt))
    ).all():
        approved[(entry.project_id, entry.task)] += Decimal(entry.hours)
    for entry in db.scalars(
        select(TimesheetEntry).join(InvoiceLine, InvoiceLine.timesheet_entry_id == TimesheetEntry.id)
        .join(Timesheet, Timesheet.id == TimesheetEntry.timesheet_id)
        .where(TimesheetEntry.work_date >= start, TimesheetEntry.work_date <= end,
               *_entry_conditions(flt))
    ).all():
        invoiced[(entry.project_id, entry.task)] += Decimal(entry.hours)
    rows = []
    for key in sorted(approved, key=lambda k: (projects[k[0]].code, k[1].lower())):
        project_id, task = key
        a, i = approved[key], invoiced[key]
        rows.append([projects[project_id].code, projects[project_id].name, task,
                     f"{a:.2f}", f"{i:.2f}", f"{a - i:.2f}"])
    return Report(
        key="tasks", title="Approved hours by project and task",
        headers=["Project code", "Project", "Task", "Approved hours", "On an invoice",
                 "Not yet invoiced"],
        rows=rows,
    )


def _receivables(db: Session, start: date, end: date, tz: str,
                  flt: ReportFilter) -> Report:
    totals = defaultdict(lambda: [0, Decimal(0)])
    vendors = {v.id: v.name for v in db.scalars(select(Vendor)).all()}
    for receipt in db.scalars(select(VendorReceipt).where(
            VendorReceipt.status != "VOIDED", VendorReceipt.received_on >= start,
            VendorReceipt.received_on <= end)).all():
        key = (vendors.get(receipt.vendor_id, ""), receipt.received_on.strftime("%Y-%m"),
               receipt.currency)
        totals[key][0] += 1
        totals[key][1] += Decimal(receipt.amount)
    rows = [[name, month, currency, str(count), f"{amount:.2f}"]
            for (name, month, currency), (count, amount) in sorted(totals.items())]
    return Report(
        key="receivables", title="Receipts from vendors by month",
        headers=["Vendor", "Month", "Currency", "Receipts", "Amount"], rows=rows,
    )


def _payouts(db: Session, start: date, end: date, tz: str, flt: ReportFilter) -> Report:
    totals = defaultdict(lambda: [0, Decimal(0)])
    accounts = {a.id: a for a in db.scalars(select(BankAccount)).all()}
    from_utc, to_utc = day_range_utc(start, end, tz)
    for payout in db.scalars(select(ContractorPayout)
            .join(Invoice, Invoice.id == ContractorPayout.invoice_id).where(
            ContractorPayout.status == "PAID", ContractorPayout.paid_at >= from_utc,
            ContractorPayout.paid_at < to_utc, *_invoice_conditions(flt))).all():
        account = accounts[payout.paid_from_account_id]
        key = (account.label, account.account_number_last4, payout.currency)
        totals[key][0] += 1
        totals[key][1] += Decimal(payout.amount)
    rows = [[label, f"•••• {last4}", currency, str(count), f"{amount:.2f}"]
            for (label, last4, currency), (count, amount) in sorted(totals.items())]
    return Report(
        key="payouts", title="Payouts by paying account",
        headers=["Paying account", "Account", "Currency", "Payouts", "Amount"], rows=rows,
    )


REPORTS = {
    "invoices": _invoices,
    "hours": _hours,
    "tasks": _hours_by_task,
    "receivables": _receivables,
    "payouts": _payouts,
}


def build(db: Session, actor: User, key: str, start: date, end: date,
          flt: ReportFilter = ReportFilter()) -> Report:
    require(actor, REPORT_READERS)
    if key not in REPORTS:
        raise KeyError(key)
    return REPORTS[key](db, start, end, actor.timezone, flt)


def to_csv(report: Report) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(report.headers)
    writer.writerows(report.rows)
    return buffer.getvalue()


def export(db: Session, actor: User, key: str, start: date, end: date,
           flt: ReportFilter = ReportFilter()) -> str:
    report = build(db, actor, key, start, end, flt)
    audit.record(db, actor=actor, action="REPORT_EXPORTED", entity_type="REPORT",
                 entity_id=None, after={"report": key, "start": start.isoformat(),
                                        "end": end.isoformat(), "rows": len(report.rows),
                                        "contractor": str(flt.contractor_id or ""),
                                        "project": str(flt.project_id or "")})
    return to_csv(report)

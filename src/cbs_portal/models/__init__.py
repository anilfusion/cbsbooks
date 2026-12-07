"""ORM models. Importing this package registers every table on Base.metadata."""

from cbs_portal.models.approvals import (
    ApprovalInstance,
    ApprovalStep,
    ApprovalStepApprover,
    ApprovalTask,
    ApprovalTemplate,
)
from cbs_portal.models.attachments import Attachment
from cbs_portal.models.audit import AuditLog
from cbs_portal.models.banking import BankAccount
from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import Role, User, UserRole
from cbs_portal.models.invoices import Invoice, InvoiceLine, InvoiceRevision
from cbs_portal.models.money import ContractorPayout, VendorReceipt
from cbs_portal.models.projects import Project, ProjectAssignment
from cbs_portal.models.timesheets import Timesheet, TimesheetEntry
from cbs_portal.models.vendors import Vendor
from cbs_portal.models.workflow import WorkflowEvent

__all__ = [
    "ApprovalInstance",
    "ApprovalStep",
    "ApprovalStepApprover",
    "ApprovalTask",
    "ApprovalTemplate",
    "Attachment",
    "AuditLog",
    "BankAccount",
    "ContractorPayout",
    "ContractorProfile",
    "Invoice",
    "InvoiceLine",
    "InvoiceRevision",
    "Project",
    "ProjectAssignment",
    "Role",
    "Timesheet",
    "TimesheetEntry",
    "User",
    "UserRole",
    "Vendor",
    "VendorReceipt",
    "WorkflowEvent",
]

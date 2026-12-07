"""Shared rules for money records: who may do what, amounts, and the masked account snapshot."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from cbs_portal.models.banking import BankAccount
from cbs_portal.models.identity import Role, User
from cbs_portal.security.errors import Forbidden
from cbs_portal.services.bank_accounts import owner_label

# Vendor receipts: internal team members record and reconcile; finance and admin read.
RECEIPT_WRITERS = frozenset({Role.INTERNAL})
RECEIPT_READERS = frozenset({Role.INTERNAL, Role.FINANCE, Role.ADMIN})
# Contractor payouts: finance records, marks paid and voids; internal and admin read.
PAYOUT_WRITERS = frozenset({Role.FINANCE})
PAYOUT_READERS = frozenset({Role.INTERNAL, Role.FINANCE, Role.ADMIN})
# Money reports and CSV exports.
REPORT_READERS = frozenset({Role.INTERNAL, Role.FINANCE, Role.ADMIN})

MIN_REASON = 5
CENT = Decimal("0.01")


def roles_of(user: User) -> set[Role]:
    return {Role(name) for name in user.role_names}


def require(user: User, allowed: frozenset[Role]) -> None:
    if not roles_of(user) & allowed:
        raise Forbidden()


def parse_amount(value: str) -> Decimal:
    try:
        amount = Decimal((value or "").strip()).quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Enter the amount as a number, for example 250.00") from exc
    if amount <= 0:
        raise ValueError("The amount must be more than zero")
    return amount


def clean_reason(value: str | None) -> str:
    reason = (value or "").strip()
    if len(reason) < MIN_REASON:
        raise ValueError(f"Give a reason of at least {MIN_REASON} characters")
    return reason


def next_number(db: Session, sequence: str, prefix: str, year: int) -> str:
    value = db.scalar(text(f"SELECT nextval('{sequence}')"))
    return f"{prefix}-{year}-{value:06d}"


def account_snapshot(db: Session, account: BankAccount) -> dict:
    """Masked details only. Full numbers are never copied into money records."""
    return {
        "account_id": str(account.id),
        "owner": owner_label(db, account),
        "label": account.label,
        "bank_name": account.bank_name,
        "currency": account.currency,
        "last4": account.account_number_last4,
    }


def usable_company_account(db: Session, account_id, currency: str) -> BankAccount:
    account = db.get(BankAccount, account_id) if account_id else None
    if account is None or account.owner_type != "COMPANY" or account.status != "ACTIVE":
        raise ValueError("Choose an active CBS company account")
    if account.currency != currency:
        raise ValueError(f"That account holds {account.currency}, not {currency}")
    return account


def company_account_options(db: Session) -> list[tuple[str, str]]:
    rows = db.scalars(select(BankAccount).where(BankAccount.owner_type == "COMPANY",
                                                BankAccount.status == "ACTIVE")
                      .order_by(BankAccount.label)).all()
    return [(str(a.id), f"{a.label} · {a.bank_name} •••• {a.account_number_last4} ({a.currency})")
            for a in rows]

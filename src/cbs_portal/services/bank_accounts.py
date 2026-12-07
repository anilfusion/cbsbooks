"""Bank accounts: manual entry by internal team members, verification by a different person,
masked display, and audited reveal of the full number.

The app never moves money. These records only say which account was used.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from cbs_portal.crypto.bank_cipher import BankCipher, last4, normalize_account_number
from cbs_portal.models.banking import BankAccount
from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import Role, User
from cbs_portal.models.vendors import Vendor
from cbs_portal.security.errors import Forbidden, NotFound
from cbs_portal.security.permissions import BANK_READERS, BANK_REVEALERS, BANK_WRITERS
from cbs_portal.services import audit

OWNER_TYPES = ("COMPANY", "CONTRACTOR", "VENDOR")
ACCOUNT_TYPES = ("CHECKING", "SAVINGS", "OTHER")
MIN_REVEAL_REASON = 5


@dataclass(frozen=True)
class BankAccountData:
    owner_type: str
    label: str
    bank_name: str
    account_holder_name: str
    account_type: str
    country: str
    currency: str
    account_number: str
    owner_user_id: uuid.UUID | None = None
    owner_vendor_id: uuid.UUID | None = None
    swift_bic: str | None = None
    routing_or_sort: str | None = None
    iban: str | None = None


def _roles(user: User) -> set[Role]:
    return {Role(name) for name in user.role_names}


def _require_cipher(cipher: BankCipher | None) -> BankCipher:
    if cipher is None:
        raise ValueError("Bank data key is not configured. Set CBS_BANK_DATA_KEY in .env")
    return cipher


def _validate_owner(db: Session, data: BankAccountData) -> None:
    if data.owner_type not in OWNER_TYPES:
        raise ValueError("Choose an owner type")
    if data.owner_type == "COMPANY":
        if data.owner_user_id or data.owner_vendor_id:
            raise ValueError("Company accounts have no owner")
    elif data.owner_type == "CONTRACTOR":
        if data.owner_user_id is None:
            raise ValueError("Choose a contractor")
        profile = db.get(ContractorProfile, data.owner_user_id)
        if profile is None:
            raise ValueError("Choose a contractor")
    elif data.owner_type == "VENDOR" and (
        data.owner_vendor_id is None or db.get(Vendor, data.owner_vendor_id) is None
    ):
        raise ValueError("Choose a vendor")


def _masked_summary(account: BankAccount) -> dict:
    return {
        "owner_type": account.owner_type,
        "label": account.label,
        "bank_name": account.bank_name,
        "currency": account.currency,
        "account_number": f"•••• {account.account_number_last4}",
        "verification_status": account.verification_status,
        "status": account.status,
    }


def create_bank_account(
    db: Session, *, cipher: BankCipher | None, actor: User, data: BankAccountData
) -> BankAccount:
    if not _roles(actor) & BANK_WRITERS:
        raise Forbidden()
    cipher = _require_cipher(cipher)
    _validate_owner(db, data)
    if data.account_type not in ACCOUNT_TYPES:
        raise ValueError("Choose an account type")
    if not data.label.strip() or not data.bank_name.strip() or not data.account_holder_name.strip():
        raise ValueError("Label, bank name and account holder are required")
    currency = data.currency.strip().upper()
    country = data.country.strip().upper()
    if len(currency) != 3 or len(country) != 2:
        raise ValueError("Use a 3-letter currency code and a 2-letter country code")

    number = normalize_account_number(data.account_number)
    routing = normalize_account_number(data.routing_or_sort) if data.routing_or_sort else None
    iban = normalize_account_number(data.iban) if data.iban else None

    account = BankAccount(
        owner_type=data.owner_type,
        owner_user_id=data.owner_user_id if data.owner_type == "CONTRACTOR" else None,
        owner_vendor_id=data.owner_vendor_id if data.owner_type == "VENDOR" else None,
        label=data.label.strip(),
        bank_name=data.bank_name.strip(),
        account_holder_name=data.account_holder_name.strip(),
        account_type=data.account_type,
        country=country,
        currency=currency,
        account_number_enc=cipher.encrypt(number),
        account_number_last4=last4(number),
        routing_or_sort_enc=cipher.encrypt(routing) if routing else None,
        iban_enc=cipher.encrypt(iban) if iban else None,
        swift_bic=(data.swift_bic or "").strip().upper() or None,
        encryption_key_id=cipher.key_id,
        verification_status="PENDING_VERIFICATION",
        created_by=actor.id,
        status="ACTIVE",
    )
    db.add(account)
    db.flush()
    audit.record(
        db,
        actor=actor,
        action="BANK_ACCOUNT_CREATED",
        entity_type="BANK_ACCOUNT",
        entity_id=account.id,
        after=_masked_summary(account),
    )
    return account


def get_bank_account(db: Session, account_id: uuid.UUID) -> BankAccount:
    account = db.get(BankAccount, account_id)
    if account is None:
        raise NotFound()
    return account


def verify_bank_account(db: Session, *, actor: User, account: BankAccount) -> None:
    if not _roles(actor) & BANK_WRITERS:
        raise Forbidden()
    if account.created_by == actor.id:
        raise ValueError("The person who entered an account cannot verify it. Ask a colleague.")
    if account.verification_status != "PENDING_VERIFICATION":
        raise ValueError("Only accounts waiting for verification can be verified")
    account.verification_status = "VERIFIED"
    account.verified_by = actor.id
    account.verified_at = datetime.now(UTC)
    account.version += 1
    db.flush()
    audit.record(
        db,
        actor=actor,
        action="BANK_ACCOUNT_VERIFIED",
        entity_type="BANK_ACCOUNT",
        entity_id=account.id,
        after={"verification_status": "VERIFIED"},
    )


def deactivate_bank_account(db: Session, *, actor: User, account: BankAccount) -> None:
    if not _roles(actor) & BANK_WRITERS:
        raise Forbidden()
    if account.status == "INACTIVE":
        raise ValueError("This account is already inactive")
    account.status = "INACTIVE"
    account.version += 1
    db.flush()
    audit.record(
        db,
        actor=actor,
        action="BANK_ACCOUNT_DEACTIVATED",
        entity_type="BANK_ACCOUNT",
        entity_id=account.id,
        before={"status": "ACTIVE"},
        after={"status": "INACTIVE"},
    )


def list_bank_accounts(
    db: Session, viewer: User, *, owner_user_id: uuid.UUID | None = None
) -> list[BankAccount]:
    if not _roles(viewer) & BANK_READERS:
        raise Forbidden()
    stmt = select(BankAccount).order_by(BankAccount.created_at.desc())
    if owner_user_id is not None:
        stmt = stmt.where(BankAccount.owner_user_id == owner_user_id)
    return list(db.scalars(stmt).all())


def owner_label(db: Session, account: BankAccount) -> str:
    if account.owner_type == "COMPANY":
        return "CBS (company)"
    if account.owner_type == "CONTRACTOR":
        profile = db.get(ContractorProfile, account.owner_user_id)
        return f"Contractor: {profile.legal_name}" if profile else "Contractor"
    vendor = db.get(Vendor, account.owner_vendor_id)
    return f"Vendor: {vendor.name}" if vendor else "Vendor"


def reveal_account_number(
    db: Session,
    *,
    cipher: BankCipher | None,
    actor: User,
    account: BankAccount,
    reason: str,
) -> str:
    if not _roles(actor) & BANK_REVEALERS:
        raise Forbidden()
    cipher = _require_cipher(cipher)
    reason = reason.strip()
    if len(reason) < MIN_REVEAL_REASON:
        raise ValueError("Give a reason for revealing the full account number")
    plaintext = cipher.decrypt(account.account_number_enc, account.encryption_key_id)
    # The audit row records the reason and the account, never the number itself.
    audit.record(
        db,
        actor=actor,
        action="BANK_ACCOUNT_REVEALED",
        entity_type="BANK_ACCOUNT",
        entity_id=account.id,
        reason=reason,
    )
    return plaintext

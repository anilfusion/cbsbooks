"""Vendor (client) records. Admins only."""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from cbs_portal.models.identity import User
from cbs_portal.models.vendors import Vendor
from cbs_portal.security.errors import NotFound
from cbs_portal.services import audit

VENDOR_STATUSES = ("ACTIVE", "INACTIVE")


def _summary(vendor: Vendor) -> dict:
    return {"code": vendor.code, "name": vendor.name, "status": vendor.status}


def list_vendors(db: Session) -> list[Vendor]:
    return list(db.scalars(select(Vendor).order_by(Vendor.name)).all())


def get_vendor(db: Session, vendor_id: uuid.UUID) -> Vendor:
    vendor = db.get(Vendor, vendor_id)
    if vendor is None:
        raise NotFound()
    return vendor


def save_vendor(
    db: Session,
    *,
    actor: User,
    vendor: Vendor | None,
    code: str,
    name: str,
    email: str | None,
    phone: str | None,
    tax_reference: str | None,
    status: str,
) -> Vendor:
    code = code.strip().upper()
    name = name.strip()
    if not code or not name:
        raise ValueError("Code and name are required")
    if status not in VENDOR_STATUSES:
        raise ValueError("Choose a valid status")
    duplicate = db.scalar(select(Vendor.id).where(Vendor.code == code))
    if duplicate is not None and (vendor is None or duplicate != vendor.id):
        raise ValueError(f"Vendor code {code} is already in use")

    if vendor is None:
        vendor = Vendor(code=code, name=name, email=email or None, phone=phone or None,
                        tax_reference=tax_reference or None, status=status)
        db.add(vendor)
        db.flush()
        audit.record(db, actor=actor, action="VENDOR_CREATED", entity_type="VENDOR",
                     entity_id=vendor.id, after=_summary(vendor))
        return vendor

    before = _summary(vendor)
    vendor.code, vendor.name, vendor.status = code, name, status
    vendor.email, vendor.phone = email or None, phone or None
    vendor.tax_reference = tax_reference or None
    db.flush()
    audit.record(db, actor=actor, action="VENDOR_UPDATED", entity_type="VENDOR",
                 entity_id=vendor.id, before=before, after=_summary(vendor))
    return vendor

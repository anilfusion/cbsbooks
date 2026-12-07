"""Named role groups used by the services. Route-level checks use require_any_role."""

from cbs_portal.models.identity import Role

# May look at any contractor's profile and timesheets.
PROFILE_VIEWERS = frozenset({Role.INTERNAL, Role.FINANCE, Role.APPROVER, Role.ADMIN})
# May see bank accounts (masked). Approvers do not.
BANK_READERS = frozenset({Role.INTERNAL, Role.FINANCE, Role.ADMIN})
# May enter, verify and deactivate bank accounts.
BANK_WRITERS = frozenset({Role.INTERNAL, Role.ADMIN})
# May reveal a full account number (with a reason).
BANK_REVEALERS = frozenset({Role.FINANCE, Role.ADMIN})

ROLE_VALUES = frozenset(r.value for r in Role)

"""RBAC matrix: every endpoint is listed here with the roles allowed to use it.

The first test fails if an endpoint is added or removed without updating MATRIX, so a new route
cannot ship without a decision about who may use it. The other tests then call every endpoint as
each role: roles outside the list must get 403 (GET) or 403 on a valid form (POST), and signed-out
visitors must be sent to /login. Roles inside the list are not checked here for success: each
feature's own tests cover what they can do. Routes marked "any" are open to every signed-in role
and leave the object-level rule (for example, owner only) to the service layer, which the
attachment tests cover.
"""

import re
import uuid

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from cbs_portal.models.identity import Role
from tests.integration.conftest import log_in, make_user

ROLES = tuple(r.value for r in Role)
EMAIL = {role: f"{role.lower()}@rbac.test" for role in ROLES}
CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')

ADMIN = frozenset({"ADMIN"})
INTERNAL = frozenset({"INTERNAL"})
FINANCE = frozenset({"FINANCE"})
APPROVER = frozenset({"APPROVER"})
CONTRACTOR = frozenset({"CONTRACTOR"})
STAFF = ADMIN | INTERNAL | FINANCE | APPROVER          # profiles, timesheets, invoices (read)
BANK_READ = ADMIN | INTERNAL | FINANCE                  # bank accounts list, receipts, payouts
REVEAL = ADMIN | FINANCE                                # reveal a full account number
BANK_WRITE = ADMIN | INTERNAL                           # enter, verify, deactivate accounts


def role(*allowed: frozenset) -> tuple[str, frozenset]:
    return ("role", frozenset().union(*allowed))


PUBLIC = ("public", frozenset())
ANY_SIGNED_IN = ("any", frozenset(ROLES))

# (method, path as declared in the app) -> rule
MATRIX: dict[tuple[str, str], tuple[str, frozenset]] = {
    ("GET", "/health"): PUBLIC,
    ("GET", "/login"): PUBLIC,
    ("POST", "/login"): PUBLIC,
    ("POST", "/logout"): PUBLIC,
    ("GET", "/"): ANY_SIGNED_IN,
    ("GET", "/internal/"): role(STAFF),
    ("GET", "/admin/"): role(ADMIN),
    ("GET", "/contractor/"): role(CONTRACTOR),

    # Admin: users, vendors, projects, chains, timesheet management, audit
    ("GET", "/admin/users"): role(ADMIN),
    ("GET", "/admin/users/new"): role(ADMIN),
    ("POST", "/admin/users/new"): role(ADMIN),
    ("GET", "/admin/users/{user_id}"): role(ADMIN),
    ("POST", "/admin/users/{user_id}"): role(ADMIN),
    ("GET", "/admin/vendors"): role(ADMIN),
    ("GET", "/admin/vendors/new"): role(ADMIN),
    ("POST", "/admin/vendors/new"): role(ADMIN),
    ("GET", "/admin/vendors/{vendor_id}"): role(ADMIN),
    ("POST", "/admin/vendors/{vendor_id}"): role(ADMIN),
    ("GET", "/admin/projects"): role(ADMIN),
    ("GET", "/admin/projects/new"): role(ADMIN),
    ("POST", "/admin/projects/new"): role(ADMIN),
    ("GET", "/admin/projects/{project_id}"): role(ADMIN),
    ("POST", "/admin/projects/{project_id}"): role(ADMIN),
    ("POST", "/admin/projects/{project_id}/assignments"): role(ADMIN),
    ("POST", "/admin/assignments/{assignment_id}/end"): role(ADMIN),
    ("GET", "/admin/approval-templates"): role(ADMIN),
    ("GET", "/admin/approval-templates/new"): role(ADMIN),
    ("POST", "/admin/approval-templates/new"): role(ADMIN),
    ("GET", "/admin/approval-templates/{template_id}"): role(ADMIN),
    ("POST", "/admin/approval-templates/{template_id}/steps"): role(ADMIN),
    ("POST", "/admin/approval-steps/{step_id}/remove"): role(ADMIN),
    ("GET", "/admin/timesheets"): role(ADMIN),
    ("GET", "/admin/timesheets/{timesheet_id}"): role(ADMIN),
    ("POST", "/admin/timesheets/{timesheet_id}/entries"): role(ADMIN),
    ("POST", "/admin/entries/{entry_id}/delete"): role(ADMIN),
    ("POST", "/admin/timesheets/{timesheet_id}/reopen"): role(ADMIN),
    ("POST", "/admin/approval-templates/{template_id}/delete"): role(ADMIN),
    ("GET", "/admin/audit"): role(ADMIN),

    # Approvals
    ("GET", "/internal/approvals"): role(APPROVER),
    ("POST", "/internal/approvals/{task_id}/decide"): role(APPROVER),

    # Staff read-only views of timesheets, contractors and invoices
    ("GET", "/internal/timesheets"): role(STAFF),
    ("GET", "/internal/timesheets/{timesheet_id}"): role(STAFF),
    ("GET", "/internal/contractors"): role(STAFF),
    ("GET", "/internal/contractors/{user_id}"): role(STAFF),
    ("GET", "/internal/invoices"): role(STAFF),
    ("GET", "/internal/invoices/{invoice_id}"): role(STAFF),

    # Bank accounts (masked; reveal is audited and limited)
    ("GET", "/internal/bank-accounts"): role(BANK_READ),
    ("GET", "/internal/bank-accounts/new"): role(BANK_WRITE),
    ("POST", "/internal/bank-accounts/new"): role(BANK_WRITE),
    ("POST", "/internal/bank-accounts/{account_id}/verify"): role(BANK_WRITE),
    ("POST", "/internal/bank-accounts/{account_id}/deactivate"): role(BANK_WRITE),
    ("GET", "/internal/bank-accounts/{account_id}/reveal"): role(REVEAL),
    ("POST", "/internal/bank-accounts/{account_id}/reveal"): role(REVEAL),

    # Contractor portal: own profile, timesheets and invoices
    ("GET", "/contractor/profile"): role(CONTRACTOR),
    ("GET", "/contractor/timesheets"): role(CONTRACTOR),
    ("GET", "/contractor/timesheets/{week}"): role(CONTRACTOR),
    ("POST", "/contractor/timesheets/{week}/entries"): role(CONTRACTOR),
    ("POST", "/contractor/entries/{entry_id}/update"): role(CONTRACTOR),
    ("POST", "/contractor/entries/{entry_id}/delete"): role(CONTRACTOR),
    ("POST", "/contractor/timesheets/{week}/submit"): role(CONTRACTOR),
    ("POST", "/contractor/timesheets/{week}/withdraw"): role(CONTRACTOR),
    ("GET", "/contractor/invoices"): role(CONTRACTOR),
    ("GET", "/contractor/invoices/new"): role(CONTRACTOR),
    ("POST", "/contractor/invoices"): role(CONTRACTOR),
    ("GET", "/contractor/invoices/{invoice_id}"): role(CONTRACTOR),
    ("POST", "/contractor/invoices/{invoice_id}/hours"): role(CONTRACTOR),
    ("POST", "/contractor/invoices/{invoice_id}/lines/{line_id}/remove"): role(CONTRACTOR),
    ("POST", "/contractor/invoices/{invoice_id}/adjustments"): role(CONTRACTOR),
    ("POST", "/contractor/invoices/{invoice_id}/notes"): role(CONTRACTOR),
    ("POST", "/contractor/invoices/{invoice_id}/submit"): role(CONTRACTOR),
    ("POST", "/contractor/invoices/{invoice_id}/withdraw"): role(CONTRACTOR),
    ("POST", "/contractor/invoices/{invoice_id}/cancel"): role(CONTRACTOR),
    ("POST", "/contractor/invoices/{invoice_id}/attachments"): role(CONTRACTOR),

    # Vendor receipts
    ("GET", "/internal/receipts"): role(BANK_READ),
    ("GET", "/internal/receipts/new"): role(INTERNAL),
    ("POST", "/internal/receipts/new"): role(INTERNAL),
    ("GET", "/internal/receipts/{receipt_id}"): role(BANK_READ),
    ("POST", "/internal/receipts/{receipt_id}/reconcile"): role(INTERNAL),
    ("POST", "/internal/receipts/{receipt_id}/void"): role(INTERNAL),
    ("POST", "/internal/receipts/{receipt_id}/attachments"): role(INTERNAL),

    # Contractor payouts
    ("GET", "/internal/payouts"): role(BANK_READ),
    ("GET", "/internal/payouts/new"): role(FINANCE),
    ("POST", "/internal/payouts/new"): role(FINANCE),
    ("GET", "/internal/payouts/{payout_id}"): role(BANK_READ),
    ("POST", "/internal/payouts/{payout_id}/paid"): role(FINANCE),
    ("POST", "/internal/payouts/{payout_id}/void"): role(FINANCE),
    ("POST", "/internal/payouts/{payout_id}/attachments"): role(FINANCE),

    # Reports
    ("GET", "/internal/reports"): role(BANK_READ),
    ("GET", "/internal/reports/{key}.csv"): role(BANK_READ),

    # Attachments: any signed-in user reaches the route; the service decides per file
    ("GET", "/attachments/{attachment_id}"): ANY_SIGNED_IN,
}

SAMPLE = {"{week}": "2026-12-07", "{key}": "invoices"}


def _sample_path(path: str) -> str:
    out = path
    for placeholder, value in SAMPLE.items():
        out = out.replace(placeholder, value)
    return re.sub(r"\{[a-z_]+\}", lambda _: str(uuid.uuid4()), out)


def _declared_routes(app) -> set[tuple[str, str]]:
    def walk(routes):
        for route in routes:
            if isinstance(route, APIRoute):
                yield route
            inner = getattr(route, "original_router", None)
            if inner is not None:
                yield from walk(inner.routes)

    return {(method, route.path) for route in walk(app.routes)
            for method in route.methods if method != "HEAD"}


def _token(client: TestClient, page: str = "/") -> str:
    return CSRF_RE.search(client.get(page, follow_redirects=True).text).group(1)


@pytest.fixture
def sessions(app):
    """One signed-in browser per role, plus one with nobody signed in."""
    for name in ROLES:
        make_user(app, EMAIL[name], [Role(name)])
    clients = {}
    for name in ROLES:
        client = TestClient(app)
        assert log_in(client, EMAIL[name]).status_code == 303, name
        clients[name] = client
    clients["ANONYMOUS"] = TestClient(app)
    return clients


def test_matrix_lists_every_endpoint_exactly(app):
    declared = _declared_routes(app)
    listed = set(MATRIX)
    assert declared - listed == set(), "endpoints missing from the RBAC matrix"
    assert listed - declared == set(), "matrix rows for endpoints that no longer exist"


def test_get_endpoints_follow_the_matrix(sessions):
    for (method, path), (kind, allowed) in MATRIX.items():
        if method != "GET" or kind == "public":
            continue
        url = _sample_path(path)
        for name in ROLES:
            response = sessions[name].get(url, follow_redirects=False)
            location = response.headers.get("location", "")
            if kind == "any" or name in allowed:
                assert response.status_code != 403, f"{name} wrongly refused: GET {path}"
                assert "/login" not in location, f"{name} signed out on GET {path}"
            else:
                assert response.status_code == 403, f"{name} should be refused: GET {path} " \
                                                    f"({response.status_code})"
        anonymous = sessions["ANONYMOUS"].get(url, follow_redirects=False)
        assert anonymous.status_code == 303 and anonymous.headers["location"] == "/login", \
            f"anonymous was not sent to sign-in: GET {path}"


def test_post_endpoints_refuse_roles_outside_the_matrix(sessions):
    for (method, path), (kind, allowed) in MATRIX.items():
        if method != "POST" or kind == "public":
            continue
        url = _sample_path(path)
        for name in ROLES:
            if name in allowed:
                continue
            response = sessions[name].post(url, data={"csrf_token": _token(sessions[name])},
                                           follow_redirects=False)
            assert response.status_code == 403, \
                f"{name} should be refused: POST {path} ({response.status_code})"


def test_post_endpoints_send_signed_out_visitors_to_sign_in(sessions):
    anonymous = sessions["ANONYMOUS"]
    for (method, path), (kind, _allowed) in MATRIX.items():
        if method != "POST" or kind == "public":
            continue
        response = anonymous.post(_sample_path(path), data={"csrf_token": _token(anonymous, "/login")},
                                  follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login", \
            f"anonymous was not sent to sign-in: POST {path}"


def test_forms_without_a_valid_security_token_are_refused(sessions):
    """A role that is allowed still gets 403 when the security token is missing or wrong."""
    admin = sessions["ADMIN"]
    for path in ("/admin/users/new", "/admin/projects/new"):
        assert admin.post(path, data={"csrf_token": "forged"}, follow_redirects=False
                          ).status_code == 403, path
        assert admin.post(path, data={}, follow_redirects=False).status_code == 403, path
        # With the right token the request gets past the security check (the form itself may
        # then be rejected for its contents, which is not a 403).
        assert admin.post(path, data={"csrf_token": _token(admin, "/admin/users")},
                          follow_redirects=False).status_code != 403, path

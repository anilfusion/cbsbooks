"""Approvers decide an invoice from its own page, as well as from the Approvals inbox."""

import re

from sqlalchemy import select

from cbs_portal.models.identity import Role, User
from cbs_portal.services import invoices
from tests.integration.conftest import csrf_from, log_in, make_user
from tests.integration.test_phase3 import _actor, _with_session, world  # noqa: F401
from tests.integration.test_phase4 import (
    _admin_invoice_template,
    _approved_week,
    _create,
    _invoice,
)

DECIDE_ACTION = re.compile(r'action="/internal/approvals/([0-9a-f-]{36})/decide"')


def _approver_id(app, email):
    with app.state.session_factory() as db:
        return db.scalar(select(User.id).where(User.email == email))


def _submitted_invoice(app, world, approver_id):
    _approved_week(app, world, hours="8")
    _admin_invoice_template(app, world, [("Finance", "ANY", [approver_id])])
    inv_id = _create(app, world)

    def submit(db):
        invoices.submit(db, actor=_actor(db, world["contractor"]), invoice_id=inv_id)
    _with_session(app, submit)
    return inv_id


def _post_decision(client, task_id, inv_id, decision, comment=""):
    token = csrf_from(client, f"/internal/invoices/{inv_id}")
    return client.post(f"/internal/approvals/{task_id}/decide", data={
        "csrf_token": token, "decision": decision, "comment": comment,
        "next": f"/internal/invoices/{inv_id}",
    }, follow_redirects=False)


def test_approver_sees_the_decision_panel_and_approves_from_the_invoice(app, client, world):
    make_user(app, "appr@t.test", [Role.APPROVER])
    inv_id = _submitted_invoice(app, world, _approver_id(app, "appr@t.test"))
    assert log_in(client, "appr@t.test").status_code == 303

    page = client.get(f"/internal/invoices/{inv_id}")
    assert page.status_code == 200
    assert "Your decision" in page.text
    task_id = DECIDE_ACTION.search(page.text).group(1)

    response = _post_decision(client, task_id, inv_id, "APPROVED")
    assert response.status_code == 303
    assert response.headers["location"] == f"/internal/invoices/{inv_id}?done=1"
    assert _invoice(app, inv_id).status == "APPROVED"


def test_return_without_a_comment_comes_back_to_the_invoice_with_the_error(app, client, world):
    make_user(app, "appr2@t.test", [Role.APPROVER])
    inv_id = _submitted_invoice(app, world, _approver_id(app, "appr2@t.test"))
    assert log_in(client, "appr2@t.test").status_code == 303
    task_id = DECIDE_ACTION.search(client.get(f"/internal/invoices/{inv_id}").text).group(1)

    response = _post_decision(client, task_id, inv_id, "RETURNED", comment="")
    assert response.status_code == 303
    assert response.headers["location"].startswith(f"/internal/invoices/{inv_id}?decision_error=")
    shown = client.get(response.headers["location"])
    assert "comment" in shown.text.lower()
    assert _invoice(app, inv_id).status == "SUBMITTED"


def test_other_people_do_not_see_the_decision_panel(app, client, world):
    make_user(app, "owner@t.test", [Role.APPROVER])
    make_user(app, "outsider@t.test", [Role.INTERNAL])
    inv_id = _submitted_invoice(app, world, _approver_id(app, "owner@t.test"))
    assert log_in(client, "outsider@t.test").status_code == 303
    assert "Your decision" not in client.get(f"/internal/invoices/{inv_id}").text


def test_decision_redirect_refuses_other_pages(app, client, world):
    make_user(app, "appr3@t.test", [Role.APPROVER])
    inv_id = _submitted_invoice(app, world, _approver_id(app, "appr3@t.test"))
    assert log_in(client, "appr3@t.test").status_code == 303
    task_id = DECIDE_ACTION.search(client.get(f"/internal/invoices/{inv_id}").text).group(1)
    token = csrf_from(client, f"/internal/invoices/{inv_id}")
    response = client.post(f"/internal/approvals/{task_id}/decide", data={
        "csrf_token": token, "decision": "APPROVED", "next": "https://evil.example/",
    }, follow_redirects=False)
    assert response.headers["location"] == "/internal/approvals?done=1"

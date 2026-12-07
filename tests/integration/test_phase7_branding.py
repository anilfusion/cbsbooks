"""The header title follows the login: contractor-only accounts see the contractor portal name."""

from cbs_portal.models.identity import Role
from tests.integration.conftest import log_in, make_user


def test_contractor_login_sees_the_contractor_portal_title(app, client):
    make_user(app, "contractor@t.test", [Role.CONTRACTOR])
    assert log_in(client, "contractor@t.test").status_code == 303
    page = client.get("/contractor/timesheets")
    assert page.status_code == 200
    assert "CBS Contractor Portal" in page.text


def test_staff_login_keeps_the_cbs_portal_title(app, client):
    make_user(app, "staff@t.test", [Role.INTERNAL])
    assert log_in(client, "staff@t.test").status_code == 303
    page = client.get("/internal/invoices")
    assert page.status_code == 200
    assert "CBS Portal</span>" in page.text
    assert "Contractor Portal" not in page.text

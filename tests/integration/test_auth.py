import pytest

from cbs_portal.models.identity import Role
from tests.integration.conftest import TEST_PASSWORD, csrf_from, log_in, make_user


@pytest.mark.parametrize(
    ("role", "email", "landing"),
    [
        (Role.ADMIN, "admin@t.test", "/admin/"),
        (Role.INTERNAL, "internal@t.test", "/internal/"),
        (Role.FINANCE, "finance@t.test", "/internal/"),
        (Role.APPROVER, "approver@t.test", "/internal/"),
        (Role.CONTRACTOR, "contractor@t.test", "/contractor/"),
    ],
)
def test_each_role_lands_on_its_area(app, client, role, email, landing):
    make_user(app, email, [role])
    response = log_in(client, email)
    assert response.status_code == 303
    assert response.headers["location"] == landing
    assert client.get(landing).status_code == 200


def test_wrong_password_is_rejected(app, client):
    make_user(app, "contractor@t.test", [Role.CONTRACTOR])
    response = log_in(client, "contractor@t.test", password="wrong-password")
    assert response.status_code == 401
    assert "Email or password is incorrect" in response.text
    assert client.get("/contractor/", follow_redirects=False).status_code == 303


def test_unknown_email_is_rejected_with_same_message(app, client):
    response = log_in(client, "nobody@t.test")
    assert response.status_code == 401
    assert "Email or password is incorrect" in response.text


def test_inactive_user_cannot_log_in(app, client):
    make_user(app, "gone@t.test", [Role.CONTRACTOR], active=False)
    response = log_in(client, "gone@t.test")
    assert response.status_code == 401


def test_login_without_csrf_token_is_forbidden(app, client):
    make_user(app, "contractor@t.test", [Role.CONTRACTOR])
    response = client.post(
        "/login", data={"email": "contractor@t.test", "password": TEST_PASSWORD}
    )
    assert response.status_code == 403


def test_contractor_cannot_open_admin_area(app, client):
    make_user(app, "contractor@t.test", [Role.CONTRACTOR])
    log_in(client, "contractor@t.test")
    assert client.get("/admin/").status_code == 403


def test_internal_user_cannot_open_admin_area(app, client):
    make_user(app, "internal@t.test", [Role.INTERNAL])
    log_in(client, "internal@t.test")
    assert client.get("/admin/").status_code == 403


def test_contractor_cannot_open_internal_area(app, client):
    make_user(app, "contractor@t.test", [Role.CONTRACTOR])
    log_in(client, "contractor@t.test")
    assert client.get("/internal/").status_code == 403


def test_admin_can_open_internal_area(app, client):
    make_user(app, "admin@t.test", [Role.ADMIN])
    log_in(client, "admin@t.test")
    assert client.get("/internal/").status_code == 200


def test_anonymous_user_is_sent_to_login(client):
    response = client.get("/admin/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_logout_ends_the_session(app, client):
    make_user(app, "contractor@t.test", [Role.CONTRACTOR])
    log_in(client, "contractor@t.test")
    token = csrf_from(client, "/contractor/")
    response = client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
    assert response.status_code == 303
    assert client.get("/contractor/", follow_redirects=False).status_code == 303


def test_logout_without_csrf_token_is_forbidden(app, client):
    make_user(app, "contractor@t.test", [Role.CONTRACTOR])
    log_in(client, "contractor@t.test")
    assert client.post("/logout", data={}).status_code == 403
    assert client.get("/contractor/").status_code == 200

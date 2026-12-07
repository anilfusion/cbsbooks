"""Per-user time zones: set by an admin, used to show and enter dates and times."""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from cbs_portal import timeutil
from cbs_portal.models.identity import Role, User
from cbs_portal.services.users import create_user, update_user
from tests.integration.conftest import TEST_PASSWORD, csrf_from, log_in, make_user


def _set_zone(app, email: str, zone: str) -> None:
    with app.state.session_factory() as db:
        db.scalar(select(User).where(User.email == email)).timezone = zone
        db.commit()


def _zone_of(app, email: str) -> str:
    with app.state.session_factory() as db:
        return db.scalar(select(User.timezone).where(User.email == email))


def test_admin_creates_user_with_a_zone(app):
    with app.state.session_factory() as db:
        create_user(db, email="kolkata@t.test", full_name="Kolkata", password=TEST_PASSWORD,
                    roles=[Role.INTERNAL], timezone="Asia/Kolkata")
        db.commit()
    assert _zone_of(app, "kolkata@t.test") == "Asia/Kolkata"


def test_unknown_zone_is_rejected(app):
    with app.state.session_factory() as db, pytest.raises(ValueError, match="time zone"):
        create_user(db, email="bad@t.test", full_name="Bad", password=TEST_PASSWORD,
                    roles=[Role.INTERNAL], timezone="Mars/Olympus")


def test_zone_is_required_on_the_admin_user_form(app, client):
    make_user(app, "admin@t.test", [Role.ADMIN])
    log_in(client, "admin@t.test")
    token = csrf_from(client, "/admin/users/new")
    response = client.post("/admin/users/new", data={
        "csrf_token": token, "email": "nozone@t.test", "full_name": "No Zone",
        "password": TEST_PASSWORD, "roles": ["INTERNAL"],
    })
    assert response.status_code == 400
    assert "time zone" in response.text


def test_new_user_form_defaults_to_the_admins_zone(app, client):
    make_user(app, "admin@t.test", [Role.ADMIN])
    _set_zone(app, "admin@t.test", "Asia/Kolkata")
    log_in(client, "admin@t.test")
    page = client.get("/admin/users/new")
    assert page.status_code == 200
    assert 'value="Asia/Kolkata" selected' in page.text


def test_admin_changes_a_users_zone_on_edit(app, client):
    make_user(app, "admin@t.test", [Role.ADMIN])
    make_user(app, "staff@t.test", [Role.INTERNAL])
    with app.state.session_factory() as db:
        staff = db.scalar(select(User).where(User.email == "staff@t.test"))
        staff_id = staff.id
    log_in(client, "admin@t.test")
    token = csrf_from(client, f"/admin/users/{staff_id}")
    response = client.post(f"/admin/users/{staff_id}", data={
        "csrf_token": token, "full_name": "staff@t.test", "is_active": "on",
        "roles": ["INTERNAL"], "timezone": "Europe/London",
    }, follow_redirects=False)
    assert response.status_code == 303
    assert _zone_of(app, "staff@t.test") == "Europe/London"


def test_update_without_a_zone_keeps_the_current_one(app):
    make_user(app, "keep@t.test", [Role.INTERNAL])
    _set_zone(app, "keep@t.test", "Asia/Kolkata")
    with app.state.session_factory() as db:
        admin = create_user(db, email="admin2@t.test", full_name="A", password=TEST_PASSWORD,
                            roles=[Role.ADMIN], timezone="UTC")
        user = db.scalar(select(User).where(User.email == "keep@t.test"))
        update_user(db, actor=admin, user=user, full_name="Keep", roles=[Role.INTERNAL],
                    is_active=True, new_password=None)
        db.commit()
    assert _zone_of(app, "keep@t.test") == "Asia/Kolkata"


def test_stored_utc_times_show_in_the_viewers_zone(app):
    template = app.state.templates.env.from_string("{{ t | localtime }}")
    moment = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    assert template.render(user_tz="Asia/Kolkata", t=moment) == "2026-12-06 17:30"
    assert template.render(user_tz="America/Chicago", t=moment) == "2026-12-06 06:00"
    assert template.render(t=moment) == "2026-12-06 12:00"  # no zone: UTC
    assert template.render(user_tz="Asia/Kolkata", t=None) == ""


def test_typed_times_are_read_in_the_typists_zone():
    typed = timeutil.from_local_input("2026-12-06T18:30", "Asia/Kolkata")
    assert typed == datetime(2026, 12, 6, 13, 0, tzinfo=UTC)


def test_a_calendar_day_is_the_zones_day_in_utc():
    start, end = timeutil.day_range_utc(date(2026, 12, 6), date(2026, 12, 6), "Asia/Kolkata")
    assert start == datetime(2026, 12, 5, 18, 30, tzinfo=UTC)
    assert end == datetime(2026, 12, 6, 18, 30, tzinfo=UTC)

"""Phase 3: timesheets, approval chains, approver inbox, admin timesheet management."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from cbs_portal.models.approvals import ApprovalInstance, ApprovalTask
from cbs_portal.models.identity import Role, User, UserRole
from cbs_portal.models.projects import Project, ProjectAssignment
from cbs_portal.models.timesheets import Timesheet
from cbs_portal.models.workflow import WorkflowEvent
from cbs_portal.services import approvals, timesheets
from cbs_portal.services.contractors import ContractorData, upsert_profile
from cbs_portal.services.users import create_user
from tests.integration.conftest import TEST_PASSWORD, csrf_from, log_in, make_user

MONDAY = date(2026, 12, 7)  # a Monday


# ---- helpers ----------------------------------------------------------------

def _user(db, email, roles, name=None):
    user = create_user(db, email=email, full_name=name or email, password=TEST_PASSWORD,
                       roles=roles)
    db.commit()
    return user


@pytest.fixture
def world(app):
    """Admin, a contractor with a profile and a project assignment, three approvers, a project."""
    with app.state.session_factory() as db:
        admin = _user(db, "admin@t.test", [Role.ADMIN])
        contractor = _user(db, "jane@t.test", [Role.CONTRACTOR], "Jane Contractor")
        upsert_profile(db, actor=contractor, user=contractor, data=ContractorData(
            legal_name="Jane Contractor", engagement_type="CONTRACT", default_currency="USD",
            start_date=date(2026, 1, 1), default_hourly_rate=Decimal("85.00")))
        a1 = _user(db, "a1@t.test", [Role.APPROVER], "Approver One")
        a2 = _user(db, "a2@t.test", [Role.APPROVER], "Approver Two")
        a3 = _user(db, "a3@t.test", [Role.APPROVER], "Approver Three")
        project = Project(code="PRJ-1", name="Project 1", status="ACTIVE", billable=True)
        db.add(project)
        db.flush()
        db.add(ProjectAssignment(project_id=project.id, user_id=contractor.id,
                                 hourly_rate=Decimal("85.00"), currency="USD",
                                 start_date=date(2026, 12, 1), end_date=date(2026, 12, 31),
                                 is_active=True))
        db.commit()
        ids = {"admin": admin.id, "contractor": contractor.id, "a1": a1.id,
               "a2": a2.id, "a3": a3.id, "project": project.id}
    return ids


def _load(app, model, pk):
    with app.state.session_factory() as db:
        return db.get(model, pk)


def _with_session(app, fn):
    """Run fn(db) in a fresh session, commit, and return its result."""
    with app.state.session_factory() as db:
        result = fn(db)
        db.commit()
        return result


def _actor(db, user_id):
    return db.get(User, user_id)


def _template(db, admin_id, steps, *, name="Standard", default=True):
    """steps: list of (name, rule, [approver ids])."""
    admin = db.get(User, admin_id)
    template = approvals.create_template(
        db, actor=admin, name=name, entity_type="TIMESHEET", is_default=default,
        contractor_user_id=None, project_id=None)
    for step_name, rule, approver_ids in steps:
        approvals.add_step(db, actor=admin, template=template, name=step_name, rule=rule,
                           approver_ids=approver_ids)
    db.flush()
    return template


def _submitted_week(app, w, *, hours="8"):
    """Contractor enters one line and submits the week. Returns the timesheet id."""
    def go(db):
        contractor = _actor(db, w["contractor"])
        ts = timesheets.get_or_create_timesheet(db, contractor, MONDAY)
        timesheets.add_entry(db, actor=contractor, timesheet=ts, work_date=MONDAY,
                             project_id=w["project"], hours=hours, task="Build", description=None,
                             billable=True)
        timesheets.submit(db, actor=contractor, timesheet=ts)
        return ts.id
    return _with_session(app, go)


def _decide(app, approver_id, timesheet_id, decision, comment=None):
    def go(db):
        task = db.scalar(
            select(ApprovalTask)
            .join(ApprovalInstance, ApprovalInstance.id == ApprovalTask.instance_id)
            .where(ApprovalInstance.entity_id == timesheet_id,
                   ApprovalTask.approver_id == approver_id,
                   ApprovalTask.decision == "PENDING")
        )
        assert task is not None, "no pending task for this approver"
        return timesheets.decide_task(db, actor=_actor(db, approver_id), task_id=task.id,
                                      decision=decision, comment=comment)
    return _with_session(app, go)


def _status(app, timesheet_id):
    return _load(app, Timesheet, timesheet_id).status


# ---- approval engine --------------------------------------------------------

def test_any_step_completes_with_one_approver_and_skips_the_rest(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"], world["a2"]])]))
    ts = _submitted_week(app, world)
    assert _status(app, ts) == "SUBMITTED"

    outcome = _decide(app, world["a1"], ts, "APPROVED")
    assert outcome.result == "APPROVED"
    assert _status(app, ts) == "APPROVED"
    with app.state.session_factory() as db:
        decisions = {t.approver_id: t.decision for t in db.scalars(select(ApprovalTask))}
    assert decisions[world["a2"]] == "SKIPPED"


def test_all_step_needs_every_approver(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Both", "ALL", [world["a1"], world["a2"]])]))
    ts = _submitted_week(app, world)

    assert _decide(app, world["a1"], ts, "APPROVED").result == "PENDING"
    assert _status(app, ts) == "SUBMITTED"
    assert _decide(app, world["a2"], ts, "APPROVED").result == "APPROVED"
    assert _status(app, ts) == "APPROVED"


def test_multi_step_chain_advances_in_order(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]]),
        ("Finance", "ALL", [world["a2"], world["a3"]]),
    ]))
    ts = _submitted_week(app, world)

    # step 1 is open: a3 holds a pending task on step 2, which must wait its turn
    with pytest.raises(ValueError, match="Earlier steps"):
        _decide(app, world["a3"], ts, "APPROVED")
    assert _decide(app, world["a1"], ts, "APPROVED").result == "ADVANCED"
    assert _status(app, ts) == "SUBMITTED"
    # step 2 (ALL) is now open for both a2 and a3, and needs both
    assert _decide(app, world["a3"], ts, "APPROVED").result == "PENDING"
    assert _decide(app, world["a2"], ts, "APPROVED").result == "APPROVED"
    assert _status(app, ts) == "APPROVED"


def test_return_and_reject_need_a_comment(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]])]))
    ts = _submitted_week(app, world)

    with pytest.raises(ValueError):
        _decide(app, world["a1"], ts, "RETURNED", comment="  ")
    assert _status(app, ts) == "SUBMITTED"

    _decide(app, world["a1"], ts, "RETURNED", comment="Please split Tuesday's hours")
    assert _status(app, ts) == "REJECTED"
    assert _load(app, Timesheet, ts).decision_comment == "Please split Tuesday's hours"


def test_returned_timesheet_is_editable_and_can_be_resubmitted(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]])]))
    ts = _submitted_week(app, world)
    _decide(app, world["a1"], ts, "RETURNED", comment="Fix hours")

    def fix_and_resubmit(db):
        contractor = _actor(db, world["contractor"])
        timesheet = db.get(Timesheet, ts)
        timesheets.add_entry(db, actor=contractor, timesheet=timesheet, work_date=MONDAY,
                             project_id=world["project"], hours="2", task="Build", description=None,
                             billable=True)
        timesheets.submit(db, actor=contractor, timesheet=timesheet)
    _with_session(app, fix_and_resubmit)
    assert _status(app, ts) == "SUBMITTED"
    with app.state.session_factory() as db:
        rounds = db.scalars(select(approvals.ApprovalInstance.round_no).where(
            approvals.ApprovalInstance.entity_id == ts)).all()
    assert sorted(rounds) == [1, 2]


def test_empty_approver_pool_is_refused_at_submit(app, world):
    """The owner is never a valid approver of their own timesheet, so a step whose only
    approver is the owner leaves nothing to route to and submit must refuse."""
    with app.state.session_factory() as db:
        admin = _actor(db, world["admin"])
        template = approvals.create_template(
            db, actor=admin, name="Self", entity_type="TIMESHEET", is_default=True,
            contractor_user_id=None, project_id=None)
        contractor = _actor(db, world["contractor"])
        contractor.roles.append(UserRole(user_id=contractor.id, role=Role.APPROVER.value))
        db.flush()
        approvals.add_step(db, actor=admin, template=template, name="Self", rule="ANY",
                           approver_ids=[world["contractor"]])
        db.commit()
    with app.state.session_factory() as db:
        contractor = _actor(db, world["contractor"])
        ts = timesheets.get_or_create_timesheet(db, contractor, MONDAY)
        timesheets.add_entry(db, actor=contractor, timesheet=ts, work_date=MONDAY,
                             project_id=world["project"], hours="4", task="Build", description=None,
                             billable=True)
        with pytest.raises(ValueError, match="Self"):
            timesheets.submit(db, actor=contractor, timesheet=ts)


def test_only_one_default_chain_per_entity_type(app, world):
    with app.state.session_factory() as db:
        admin = _actor(db, world["admin"])
        approvals.create_template(db, actor=admin, name="One", entity_type="TIMESHEET",
                                  is_default=True, contractor_user_id=None, project_id=None)
        db.commit()
    with app.state.session_factory() as db:
        admin = _actor(db, world["admin"])
        with pytest.raises(ValueError):
            approvals.create_template(db, actor=admin, name="Two", entity_type="TIMESHEET",
                                      is_default=True, contractor_user_id=None, project_id=None)


def test_contractor_override_beats_default(app, world):
    def setup(db):
        admin = _actor(db, world["admin"])
        default = approvals.create_template(db, actor=admin, name="Default",
                                            entity_type="TIMESHEET", is_default=True,
                                            contractor_user_id=None, project_id=None)
        override = approvals.create_template(db, actor=admin, name="Jane",
                                             entity_type="TIMESHEET", is_default=False,
                                             contractor_user_id=world["contractor"],
                                             project_id=None)
        return default.id, override.id
    default_id, override_id = _with_session(app, setup)
    with app.state.session_factory() as db:
        chosen = approvals.select_template(db, entity_type="TIMESHEET",
                                           owner_id=world["contractor"])
        assert chosen.id == override_id
        other = approvals.select_template(db, entity_type="TIMESHEET",
                                          owner_id=world["a1"])
        assert other.id == default_id


# ---- timesheet rules --------------------------------------------------------

def _entry(app, w, *, work_date=MONDAY, hours="8", project=None):
    def go(db):
        contractor = _actor(db, w["contractor"])
        ts = timesheets.get_or_create_timesheet(db, contractor, MONDAY)
        return timesheets.add_entry(db, actor=contractor, timesheet=ts, work_date=work_date,
                                    project_id=project or w["project"], hours=hours,
                                    task="Build", description=None, billable=True)
    return go


def test_entry_needs_an_assignment_covering_the_date(app, world):
    with app.state.session_factory() as db:
        other = Project(code="PRJ-2", name="Not assigned", status="ACTIVE", billable=True)
        db.add(other)
        db.commit()
        other_id = other.id
    with pytest.raises(ValueError):
        _with_session(app, _entry(app, world, project=other_id))


def test_daily_total_cannot_exceed_24_hours(app, world):
    _with_session(app, _entry(app, world, hours="20"))
    with pytest.raises(ValueError):
        _with_session(app, _entry(app, world, hours="5"))


def test_hours_must_be_positive_and_at_most_24(app, world):
    with pytest.raises(ValueError):
        _with_session(app, _entry(app, world, hours="0"))
    with pytest.raises(ValueError):
        _with_session(app, _entry(app, world, hours="25"))


def test_entries_must_fall_inside_the_week(app, world):
    sunday = date(2026, 12, 13)
    _with_session(app, _entry(app, world, work_date=sunday, hours="1"))
    with pytest.raises(ValueError):
        _with_session(app, _entry(app, world, work_date=date(2026, 12, 14), hours="1"))


def test_submit_requires_an_entry(app, world):
    def go(db):
        contractor = _actor(db, world["contractor"])
        ts = timesheets.get_or_create_timesheet(db, contractor, MONDAY)
        timesheets.submit(db, actor=contractor, timesheet=ts)
    with pytest.raises(ValueError, match="at least one entry"):
        _with_session(app, go)


def test_submitted_timesheet_is_locked_until_withdrawn(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]])]))
    ts = _submitted_week(app, world)
    with pytest.raises(ValueError, match="locked"):
        _with_session(app, _entry(app, world, hours="1"))

    def withdraw(db):
        timesheets.withdraw(db, actor=_actor(db, world["contractor"]),
                            timesheet=db.get(Timesheet, ts))
    _with_session(app, withdraw)
    assert _status(app, ts) == "DRAFT"
    with app.state.session_factory() as db:
        assert approvals.open_round_for(db, "TIMESHEET", ts) is None


def test_only_the_owner_can_submit(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]])]))
    _with_session(app, _entry(app, world, hours="3"))

    def admin_submits(db):
        ts = timesheets.get_timesheet_for_week(db, world["contractor"], MONDAY)
        timesheets.submit(db, actor=_actor(db, world["admin"]), timesheet=ts)
    from cbs_portal.security.errors import Forbidden
    with pytest.raises(Forbidden):
        _with_session(app, admin_submits)


def test_admin_reopen_needs_a_reason_and_is_recorded(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]])]))
    ts = _submitted_week(app, world)
    def reopen(reason):
        def go(db):
            timesheets.admin_reopen(db, actor=_actor(db, world["admin"]),
                                    timesheet=db.get(Timesheet, ts), reason=reason)
        return go
    with pytest.raises(ValueError):
        _with_session(app, reopen("no"))
    _with_session(app, reopen("Wrong project on Monday"))
    assert _status(app, ts) == "DRAFT"
    with app.state.session_factory() as db:
        events = db.scalars(select(WorkflowEvent).where(WorkflowEvent.entity_id == ts)).all()
        assert any(e.to_status == "DRAFT" and "Wrong project" in (e.comment or "") for e in events)


def test_approved_hours_are_the_only_invoiceable_hours(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]])]))
    ts = _submitted_week(app, world, hours="6")

    def invoiceable(db):
        return timesheets.approved_entries(db, user_id=world["contractor"],
                                           start=MONDAY, end=date(2026, 12, 31))
    with app.state.session_factory() as db:
        assert invoiceable(db) == []
    _decide(app, world["a1"], ts, "APPROVED")
    with app.state.session_factory() as db:
        hours = [e.hours for e in invoiceable(db)]
    assert hours == [Decimal("6.00")]


def test_workflow_history_records_each_status_change(app, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]])]))
    ts = _submitted_week(app, world)
    _decide(app, world["a1"], ts, "APPROVED")
    with app.state.session_factory() as db:
        steps = [(e.from_status, e.to_status) for e in db.scalars(
            select(WorkflowEvent).where(WorkflowEvent.entity_id == ts)
            .order_by(WorkflowEvent.id)).all()]
    assert steps == [(None, "DRAFT"), ("DRAFT", "SUBMITTED"), ("SUBMITTED", "APPROVED")]


# ---- HTTP: screens and visibility -------------------------------------------

def _login(app, client, email, roles=None):
    if roles is not None:
        make_user(app, email, roles)
    assert log_in(client, email).status_code == 303


def _post(client, page, action, data):
    token = csrf_from(client, page)
    return client.post(action, data={**data, "csrf_token": token}, follow_redirects=False)


def test_contractor_can_enter_submit_and_approver_can_approve_over_http(app, client, world):
    from fastapi.testclient import TestClient

    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]])]))

    _login(app, client, "jane@t.test")
    week_url = f"/contractor/timesheets/{MONDAY.isoformat()}"
    add = _post(client, week_url, f"{week_url}/entries", {
        "work_date": MONDAY.isoformat(), "project_id": str(world["project"]),
        "hours": "7.5", "task": "Build", "description": "Build", "billable": "on"})
    assert add.status_code == 303
    submit = _post(client, week_url, f"{week_url}/submit", {})
    assert submit.status_code == 303
    ts = _ts_id(app, world)
    assert _status(app, ts) == "SUBMITTED"

    approver_client = TestClient(app)
    _login(app, approver_client, "a1@t.test")
    inbox = approver_client.get("/internal/approvals")
    assert inbox.status_code == 200
    assert "Jane Contractor" in inbox.text
    with app.state.session_factory() as db:
        task_id = db.scalar(select(ApprovalTask.id).where(
            ApprovalTask.approver_id == world["a1"], ApprovalTask.decision == "PENDING"))
    resp = _post(approver_client, "/internal/approvals",
                 f"/internal/approvals/{task_id}/decide",
                 {"decision": "APPROVED", "comment": ""})
    assert resp.status_code == 303
    assert _status(app, ts) == "APPROVED"


def _ts_id(app, world):
    with app.state.session_factory() as db:
        return db.scalar(select(Timesheet.id).where(Timesheet.user_id == world["contractor"]))


def test_contractor_cannot_reach_internal_or_admin_timesheet_screens(app, client, world):
    _login(app, client, "jane@t.test")
    assert client.get("/internal/timesheets").status_code == 403
    assert client.get("/internal/approvals").status_code == 403
    assert client.get("/admin/timesheets").status_code == 403
    assert client.get("/admin/approval-templates").status_code == 403


def test_internal_viewer_sees_timesheet_and_access_is_audited(app, client, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]])]))
    ts = _submitted_week(app, world)
    _login(app, client, "ops@t.test", [Role.INTERNAL])
    page = client.get(f"/internal/timesheets/{ts}")
    assert page.status_code == 200
    assert "Jane Contractor" in page.text
    from cbs_portal.models.audit import AuditLog
    with app.state.session_factory() as db:
        actions = set(db.scalars(select(AuditLog.action)).all())
    assert "TIMESHEET_VIEWED" in actions


def test_approver_without_approver_role_cannot_decide(app, client, world):
    _with_session(app, lambda db: _template(db, world["admin"], [
        ("Lead", "ANY", [world["a1"]])]))
    ts = _submitted_week(app, world)
    _login(app, client, "ops@t.test", [Role.INTERNAL])
    with app.state.session_factory() as db:
        task_id = db.scalar(select(ApprovalTask.id))
    assert task_id is not None
    resp = _post(client, "/internal/timesheets", f"/internal/approvals/{task_id}/decide",
                 {"decision": "APPROVED", "comment": ""})
    assert resp.status_code == 403
    assert _status(app, ts) == "SUBMITTED"


def test_admin_chain_screens_render(app, client, world):
    _login(app, client, "admin@t.test")
    assert client.get("/admin/approval-templates").status_code == 200
    assert client.get("/admin/approval-templates/new").status_code == 200
    assert client.get("/admin/timesheets").status_code == 200


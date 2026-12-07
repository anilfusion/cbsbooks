"""Reports can be narrowed to one contractor and/or one project."""

import uuid
from datetime import date

from cbs_portal.services import reports
from cbs_portal.services.reports import ReportFilter
from tests.integration.test_phase3 import _actor, _with_session, world  # noqa: F401
from tests.integration.test_phase5 import _invoice_approved

START, END = date(2020, 1, 1), date(2030, 12, 31)


def _build(app, world, key, flt=ReportFilter()):  # noqa: F811
    def go(db):
        return reports.build(db, _actor(db, world["admin"]), key, START, END, flt)
    return _with_session(app, go)


def test_unfiltered_reports_show_the_approved_invoice_and_hours(app, world):  # noqa: F811
    _invoice_approved(app, world)
    assert len(_build(app, world, "invoices").rows) == 1
    assert len(_build(app, world, "hours").rows) == 1
    assert len(_build(app, world, "tasks").rows) >= 1


def test_contractor_filter_keeps_only_that_contractors_rows(app, world):  # noqa: F811
    _invoice_approved(app, world)
    mine = ReportFilter(contractor_id=world["contractor"])
    other = ReportFilter(contractor_id=uuid.uuid4())
    assert len(_build(app, world, "invoices", mine).rows) == 1
    assert _build(app, world, "invoices", other).rows == []
    assert len(_build(app, world, "hours", mine).rows) == 1
    assert _build(app, world, "hours", other).rows == []
    assert _build(app, world, "tasks", other).rows == []


def test_project_filter_keeps_only_that_projects_rows(app, world):  # noqa: F811
    _invoice_approved(app, world)
    assert len(_build(app, world, "invoices",
                      ReportFilter(project_id=world["project"])).rows) == 1
    assert _build(app, world, "invoices", ReportFilter(project_id=uuid.uuid4())).rows == []
    assert len(_build(app, world, "hours", ReportFilter(project_id=world["project"])).rows) == 1
    assert _build(app, world, "hours", ReportFilter(project_id=uuid.uuid4())).rows == []


def test_vendor_receipts_ignore_the_filter(app, world):  # noqa: F811
    unfiltered = _build(app, world, "receivables")
    filtered = _build(app, world, "receivables", ReportFilter(contractor_id=uuid.uuid4()))
    assert unfiltered.rows == filtered.rows

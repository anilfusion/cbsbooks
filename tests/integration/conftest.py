"""Integration fixtures: a separate PostgreSQL test database, reset before each test."""

import os
import re

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

import cbs_portal.models  # noqa: F401
from cbs_portal.config import Settings, get_settings
from cbs_portal.crypto.bank_cipher import generate_key_b64
from cbs_portal.db import Base, make_engine
from cbs_portal.main import create_app
from cbs_portal.services.users import create_user

TEST_DB_NAME = "cbs_portal_test"
TEST_SESSION_SECRET = "test-only-session-secret-0123456789abcdef"
TEST_PASSWORD = "Test-Password-123!"
CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


@pytest.fixture(scope="session")
def test_db_url() -> str:
    explicit = os.environ.get("CBS_TEST_DATABASE_URL")
    if explicit:
        return explicit
    base = make_url(get_settings().database_url)
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": TEST_DB_NAME}
        ).scalar()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{TEST_DB_NAME}"'))
    admin.dispose()
    return base.set(database=TEST_DB_NAME).render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def engine(test_db_url: str):
    eng = make_engine(test_db_url)
    with eng.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS citext"))
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    # Mirror the database objects the migrations add beyond the ORM models.
    with eng.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gist"))
        conn.execute(text("CREATE SEQUENCE IF NOT EXISTS contractor_code_seq START 1"))
        conn.execute(text(
            "ALTER TABLE project_assignments ADD CONSTRAINT ex_project_assignments_no_overlap "
            "EXCLUDE USING gist (project_id WITH =, user_id WITH =, "
            "daterange(start_date, end_date, '[]') WITH &&) WHERE (is_active)"
        ))
        # Phase 4: invoice number sequence and the lock trigger on invoice lines
        conn.execute(text("CREATE SEQUENCE IF NOT EXISTS invoice_number_seq START 1"))
        conn.execute(text("CREATE SEQUENCE IF NOT EXISTS receipt_number_seq START 1"))
        conn.execute(text("CREATE SEQUENCE IF NOT EXISTS payment_number_seq START 1"))
        conn.execute(text(
            """
            CREATE OR REPLACE FUNCTION invoice_lines_guard() RETURNS trigger AS $$
            DECLARE
                inv_id uuid;
                inv_status text;
            BEGIN
                IF TG_OP = 'DELETE' THEN inv_id := OLD.invoice_id; ELSE inv_id := NEW.invoice_id; END IF;
                SELECT status INTO inv_status FROM invoices WHERE id = inv_id;
                IF inv_status IS NULL OR inv_status NOT IN ('DRAFT', 'SUBMITTED', 'RETURNED') THEN
                    RAISE EXCEPTION 'invoice lines are locked (invoice status: %)', inv_status
                        USING ERRCODE = 'check_violation';
                END IF;
                IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            """
        ))
        conn.execute(text(
            "CREATE TRIGGER trg_invoice_lines_guard BEFORE INSERT OR UPDATE OR DELETE "
            "ON invoice_lines FOR EACH ROW EXECUTE FUNCTION invoice_lines_guard()"
        ))
        # Phase 6: the audit trail is append-only
        conn.execute(text(
            """
            CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'audit_log is append-only' USING ERRCODE = 'insufficient_privilege';
            END;
            $$ LANGUAGE plpgsql
            """
        ))
        conn.execute(text(
            "CREATE TRIGGER trg_audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log "
            "FOR EACH ROW EXECUTE FUNCTION audit_log_append_only()"
        ))
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def clean_tables(engine):
    with engine.begin() as conn:
        conn.execute(text(
            "TRUNCATE attachments, audit_log, bank_accounts, project_assignments, projects, vendors, "
            "contractor_profiles, user_roles, users RESTART IDENTITY CASCADE"
        ))
    yield


@pytest.fixture
def app(test_db_url: str, tmp_path):
    return create_app(
        Settings(
            database_url=test_db_url,
            session_secret=TEST_SESSION_SECRET,
            env="test",
            bank_data_key=SecretStr(generate_key_b64()),
            storage_dir=str(tmp_path / "storage"),
        )
    )


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def make_user(app, email: str, roles, *, active: bool = True) -> None:
    with app.state.session_factory() as db:
        user = create_user(
            db, email=email, full_name=email, password=TEST_PASSWORD, roles=roles
        )
        user.is_active = active
        db.commit()


def log_in(client: TestClient, email: str, password: str = TEST_PASSWORD):
    page = client.get("/login")
    token = CSRF_RE.search(page.text).group(1)
    return client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": token},
        follow_redirects=False,
    )


def csrf_from(client: TestClient, path: str) -> str:
    return CSRF_RE.search(client.get(path).text).group(1)

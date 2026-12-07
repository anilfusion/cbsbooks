# CBS Portal

Internal and contractor portals for timesheets, invoices and payment records. See the solution plan in the parent folder.

## Run locally

```bash
cp .env.example .env                       # then set CBS_BANK_DATA_KEY (see the comment in the file)
docker compose up -d db                    # PostgreSQL 16
uv sync                                    # install dependencies
uv run alembic upgrade head                # create tables
uv run python scripts/seed.py              # demo users, one per role
uv run uvicorn cbs_portal.main:app --reload
```

Open http://localhost:8000 and sign in with one of the demo accounts listed in `scripts/seed.py`.

## Run in a container

The whole portal (app plus database) runs from the image built by `Dockerfile`. It needs the same `.env` as above, because compose reads `CBS_BANK_DATA_KEY` from it.

```bash
docker compose up -d --build               # builds the app, starts db and app
docker compose run --rm app python scripts/seed.py   # optional: demo users
```

The app container applies migrations on start, then serves on http://localhost:8000. Attachments are kept in the `cbs_storage` volume.

## Attachments and the audit trail

- Invoices, vendor receipts and contractor payouts accept PDF, PNG and JPG files up to 10 MB (`CBS_ATTACHMENT_MAX_BYTES`). The type is read from the file's bytes, and a SHA-256 is stored and checked on download.
- Files are stored under `CBS_STORAGE_DIR` (default `var/storage`). Keep that folder out of git.
- Admins read the audit trail at `/admin/audit`. The table is append-only: a database trigger rejects any UPDATE or DELETE.

## Tests

The RBAC matrix in `tests/integration/test_rbac_matrix.py` lists every endpoint with the roles allowed to use it. A new route fails the test until it is added there.


```bash
uv run pytest                              # unit and integration tests (needs the db container)
uv run ruff check src tests scripts
```

Integration tests use a separate database, `cbs_portal_test`, which is created automatically.

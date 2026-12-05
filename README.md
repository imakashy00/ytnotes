# YTNotes - AI-Powered YouTube Note Generator

Create study notes from YouTube videos, PDFs, or a blank page, with a Quill editor and source-grounded AI assistance.

## Notes workspace setup

See [NOTES_WORKSPACE.md](NOTES_WORKSPACE.md) for the implemented workspace, environment configuration, safe database upgrade, background jobs, asset lifecycle, and verification results. Track implementation and outstanding live-service checks in [plan.md](plan.md).

**Migration warning:** Do not run the old initial Alembic chain blindly: it contains destructive legacy operations. Start with `uv run python -m app.core.notes_schema --check` and follow the reviewed reconciliation instructions. Existing sessions must sign in again after the JWT secret-handling security fix.

The Docker/legacy sections below describe the prior scaffold; prefer the notes workspace guide for the current local setup.

## Overview

- FastAPI backend
- PostgreSQL database
- Redis for caching and rate-limiting
- Uvicorn for running the app in Docker

## Prerequisites

- Docker & Docker Compose
- Python 3.13 (for local dev virtualenv tasks)

## Quickstart (Docker)

1. Copy environment example and customize values:

```bash
cp .env.example .env
# Edit .env to set secrets and credentials
```

2. Start services:

```bash
docker-compose up -d --build
```

3. Run database migrations (inside the web container):

```bash
docker-compose exec web uv run alembic upgrade head
```

4. Open the app at `http://localhost:8000`.

## Local Development (optional)

1. Create and activate a virtual environment:

```bash
python -m venv .venv
source .venv/bin/activate
```

2. Install dependencies (using `uv`):

```bash
uv sync
```

3. Set `DATABASE_URL` in `.env` to a local Postgres or use Docker DB above.

4. Run locally:

```bash
uv run uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

## Important Environment Variables

- `DATABASE_URL` - e.g. `postgresql://user:pass@db:5432/dbname` (used by the app)
- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` - used by the Postgres container to initialise the DB
- `REDIS_URL` - Redis connection string
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` - Google OAuth
- `OPENAI_API_KEY` - OpenAI API key
- `JWT_SECRET`, `SECRET` - application secrets
- `PADDLE_API_KEY`, `PADDLE_WEBHOOK_SECRET` - Paddle payment keys

Add more variables in `.env` as necessary (see `.env` file for full list).

### Google Sheets OAuth callback

In Google Cloud Console, add the exact Google Sheets callback URI to the OAuth
client's **Authorized redirect URIs**. For a local server this is
`http://localhost:8000/auth/google_sheets/callback`; for production it is
`https://<your-domain>/auth/google_sheets/callback`. The scheme, domain, path,
and port must match exactly.

Enable both **Google Sheets API** and **Google Drive API** for the same Google
Cloud project. Formdata uses the Drive API only to locate an already-created
Formdata spreadsheet before retrying, preventing duplicate sheets.

## Viewing Logs

- Follow container logs:

```bash
docker-compose logs -f web
```

- The app also writes to `logs/app.log` in the project root. To tail it:

```bash
tail -f logs/app.log
```

## Database Access

- List tables using `psql` inside the DB container:

```bash
docker-compose exec db psql -U $POSTGRES_USER -d $POSTGRES_DB -c "\dt"
```

## Common Troubleshooting

- `Couldn't connect to localhost:8000`:
  - Ensure `docker-compose ps` shows `web` running and ports mapped (`0.0.0.0:8000->8000/tcp`).
  - Inspect logs: `docker-compose logs -f web` and `tail -f logs/app.log`.

- `DATABASE_URL` missing in settings:
  - Ensure `DATABASE_URL` exists in `.env`. The app reads the env file using Pydantic settings.

- Port conflicts (6379 or 5432):
  - Stop local services using those ports or change ports in `docker-compose.yml`.

## Useful Commands

```bash
# Start services in background
docker-compose up -d

# Stop and remove containers
docker-compose down

# Remove volumes (clears DB) and restart
docker-compose down -v
docker-compose up -d

# Run migrations inside container
docker-compose exec web uv run alembic upgrade head

# Run tests
pytest
```

## Notes

- This repository runs the app with Uvicorn inside Docker for simplicity. For production use, consider adding a reverse proxy and process manager.

---

If you'd like, I can commit this README update and also add a `Makefile` with shortcuts for the commands above.

my_project/
├── app/
│ ├── api/ # Presentation Layer: FastAPI routers
│ ├── core/ # Config, security, global dependencies
│ ├── database/ # DB engine, session setup, migrations
│ ├── domain/ # Business Layer: Services, domain exceptions
│ ├── repositories/ # Data Access Layer: CRUD & queries
│ ├── models/ # SQLAlchemy schemas (DB representation)
│ ├── schemas/ # Pydantic schemas (Data validation)
│ └── templates/ # HTML fragments/layouts (HTMX)
├── tests/ # Pytest suites (unit, integration, e2e)
└── main.py # Application entry point

### Little more professional

my_project/
├── app/
│ ├── api/ # 1. Presentation Layer (Routers)
│ ├── core/ # 2. Cross-cutting concerns (Exceptions, Config)
│ ├── database/ # 3. DB session management
│ ├── domain/ # 4. Business Logic (Services)
│ ├── models/ # 5. Database Tables (SQLAlchemy)
│ ├── repositories/ # 6. Data Access Layer (SQL Queries)
│ └── schemas/ # 7. Data Validation (Pydantic)
├── templates/ # HTML templates (HTMX partials)
└── main.py # App entry point

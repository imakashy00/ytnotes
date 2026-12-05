"""Offline reconciliation tests. No production engine connections or app startup."""

import importlib.util
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.core import notes_schema as schema
from app.models.user import (
    Note,
    NoteAsset,
    NoteJob,
    Project,
    Subscription,
    User,
    YoutubeTranscript,
    YoutubeTranscriptChunk,
)

OWNER = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
OTHER = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
PROJECT = uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
NOTE = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
MODELS = (
    User,
    Subscription,
    Project,
    Note,
    NoteAsset,
    NoteJob,
    YoutubeTranscript,
    YoutubeTranscriptChunk,
)


@pytest.fixture
def database(monkeypatch):
    # Exclude PostgreSQL-only JSONB defaults and UNLOGGED auth/rate-limit
    # tables, rather than changing production types to accommodate SQLite.
    metadata = sa.MetaData()
    for model in MODELS:
        model.__table__.to_metadata(metadata)
    monkeypatch.setattr(schema, "Base", SimpleNamespace(metadata=metadata))
    engine = sa.create_engine("sqlite://")

    @sa.event.listens_for(engine, "connect")
    def foreign_keys(dbapi, _):
        dbapi.execute("PRAGMA foreign_keys=ON")

    yield engine
    engine.dispose()


def legacy(
    connection,
    *,
    owner_column=False,
    project_nullable=True,
    project_action="SET NULL",
    folder=False,
):
    for model in (User, Subscription, Project):
        model.__table__.create(connection)
    metadata = sa.MetaData()
    User.__table__.to_metadata(metadata)
    Project.__table__.to_metadata(metadata)
    columns = [
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("source", sa.Text()),
        sa.Column(
            "project_id",
            sa.UUID(),
            sa.ForeignKey("projects.id", ondelete=project_action),
            nullable=project_nullable,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]
    if owner_column:
        columns.append(
            sa.Column(
                "user_id", sa.UUID(), sa.ForeignKey("users.id", ondelete="CASCADE")
            )
        )
        columns.append(sa.Column("transcript", sa.Text()))
    if folder:
        columns.append(sa.Column("folder_id", sa.UUID()))
    notes = sa.Table("notes", metadata, *columns)
    notes.create(connection)
    connection.execute(
        User.__table__.insert(),
        [
            {
                "id": OWNER,
                "name": "Owner",
                "email": "one@example.test",
                "google_sub": "one",
            },
            {
                "id": OTHER,
                "name": "Other",
                "email": "two@example.test",
                "google_sub": "two",
            },
        ],
    )
    connection.execute(
        Project.__table__.insert().values(
            id=PROJECT, user_id=OWNER, name="Original project"
        )
    )
    connection.execute(
        Subscription.__table__.insert().values(
            id=uuid.uuid4(),
            user_id=OWNER,
            status="active",
            submissions_used=42,
            storage_bytes_used=1234,
            subscription_id="preserve-billing",
        )
    )
    row = dict(
        id=NOTE,
        name="Original name",
        type="youtube",
        content='{"ops":[{"insert":"My original edits\\n"}]}',
        source="https://example.test/original-source",
        project_id=PROJECT,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    if owner_column:
        row.update(user_id=OWNER, transcript="Original transcript")
    connection.execute(notes.insert().values(**row))
    connection.execute(
        sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    )
    connection.execute(
        sa.text("INSERT INTO alembic_version VALUES ('unrelated_historic_revision')")
    )
    # Unmapped source data must also be left alone.
    connection.execute(
        sa.text("CREATE TABLE submissions (id INTEGER PRIMARY KEY, content TEXT)")
    )
    connection.execute(
        sa.text("INSERT INTO submissions VALUES (1, 'preserve legacy source')")
    )
    return notes


def snapshot(connection):
    return {
        "users": connection.execute(sa.text("SELECT * FROM users ORDER BY id")).all(),
        "projects": connection.execute(
            sa.text("SELECT * FROM projects ORDER BY id")
        ).all(),
        "subscriptions": connection.execute(
            sa.text("SELECT * FROM subscriptions")
        ).all(),
        "submissions": connection.execute(sa.text("SELECT * FROM submissions")).all(),
        "revisions": connection.execute(sa.text("SELECT * FROM alembic_version")).all(),
    }


def test_clean_database_and_readiness(database):
    with database.begin() as connection:
        report = schema.schema_report(connection)
        assert report["tables"] == []
        assert report["revisions"] == []
        assert report["can_upgrade"] and not report["compatible"]
        with pytest.raises(schema.NotesSchemaError, match="not ready"):
            schema.assert_notes_schema(connection)
        ready = schema.upgrade_notes_schema(connection)
        assert ready["compatible"]
        assert set(ready["tables"]) == {model.__tablename__ for model in MODELS}
        assert "alembic_version" not in ready["tables"]
        assert schema.assert_notes_schema(connection) == ready
        assert schema.upgrade_notes_schema(connection) == ready


@pytest.mark.parametrize("owner_column", [False, True])
def test_existing_preserved_backfilled_and_idempotent(database, owner_column):
    with database.begin() as connection:
        legacy(connection, owner_column=owner_column)
        before = snapshot(connection)
        original = connection.execute(sa.text("SELECT * FROM notes")).mappings().one()
        statements = []
        sa.event.listen(
            connection,
            "before_cursor_execute",
            lambda conn, cursor, statement, params, ctx, many: statements.append(
                statement
            ),
        )
        ready = schema.upgrade_notes_schema(connection)
        assert ready["compatible"]
        assert ready["revisions"] == ["unrelated_historic_revision"]
        assert snapshot(connection) == before
        note = connection.execute(sa.text("SELECT * FROM notes")).mappings().one()
        for name, value in original.items():
            assert note[name] == value
        assert note["user_id"] == OWNER.hex
        assert json.loads(note["source_meta"]) == {}
        assert json.loads(note["source_passages"]) == []
        assert note["revision"] == 0
        assert note["source_status"] == "ready"
        assert note["generation_status"] == "idle"
        statements.clear()
        assert schema.upgrade_notes_schema(connection)["compatible"]
        assert not any(
            s.lstrip()
            .upper()
            .startswith(("ALTER", "CREATE", "UPDATE", "DROP", "DELETE"))
            for s in statements
        )
        # Actual FK behavior, not only reflected declarations.
        connection.execute(Project.__table__.delete().where(Project.id == PROJECT))
        remaining = connection.execute(
            sa.text("SELECT user_id, project_id FROM notes")
        ).one()
        assert remaining == (OWNER.hex, None)
        with pytest.raises(sa.exc.IntegrityError):
            connection.execute(sa.text("UPDATE notes SET user_id = NULL"))


@pytest.mark.parametrize("problem", ["conflict", "unowned", "orphan", "unknown_owner"])
def test_ownership_refusal_before_any_ddl_and_rollback(database, problem):
    with database.begin() as connection:
        # Construct genuinely orphaned legacy rows for conservative preflight.
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
        legacy(connection, owner_column=True)
        if problem == "conflict":
            connection.execute(
                sa.text("UPDATE notes SET user_id = :owner"), {"owner": OTHER.hex}
            )
        elif problem == "unowned":
            connection.execute(
                sa.text("UPDATE notes SET user_id = NULL, project_id = NULL")
            )
        elif problem == "orphan":
            connection.execute(
                sa.text("UPDATE notes SET project_id = :missing"),
                {"missing": OTHER.hex},
            )
        else:
            connection.execute(
                sa.text("UPDATE notes SET project_id = NULL, user_id = :missing"),
                {"missing": PROJECT.hex},
            )
        before = snapshot(connection)
        original = connection.execute(sa.text("SELECT * FROM notes")).all()
        tables = sa.inspect(connection).get_table_names()
        columns = schema._columns(connection, "notes")
    statements = []
    with pytest.raises(schema.NotesSchemaError, match="Ambiguous, orphaned or unowned"):
        with database.begin() as connection:
            sa.event.listen(
                connection,
                "before_cursor_execute",
                lambda conn, cursor, statement, params, ctx, many: statements.append(
                    statement
                ),
            )
            schema.upgrade_notes_schema(connection)
    assert not any(
        s.lstrip().upper().startswith(("ALTER", "CREATE", "UPDATE", "DROP", "DELETE"))
        for s in statements
    )
    with database.connect() as connection:
        assert snapshot(connection) == before
        assert connection.execute(sa.text("SELECT * FROM notes")).all() == original
        assert sa.inspect(connection).get_table_names() == tables
        assert schema._columns(connection, "notes").keys() == columns.keys()


def test_null_owner_is_backfilled_only_from_project(database):
    with database.begin() as connection:
        legacy(connection, owner_column=True)
        connection.execute(sa.text("UPDATE notes SET user_id = NULL"))
        assert schema.upgrade_notes_schema(connection)["compatible"]
        assert connection.scalar(sa.text("SELECT user_id FROM notes")) == OWNER.hex


def test_folder_layout_explicitly_refused_without_writes(database):
    with database.begin() as connection:
        legacy(connection, owner_column=True, folder=True)
        before = snapshot(connection)
        with pytest.raises(schema.NotesSchemaError, match="copy folders to projects"):
            schema.upgrade_notes_schema(connection)
        assert snapshot(connection) == before
        assert "folder_id" in schema._columns(connection, "notes")
        assert "source_passages" not in schema._columns(connection, "notes")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"project_nullable": False},
        {"project_action": "CASCADE"},
    ],
)
def test_sqlite_constraint_rebuild_is_not_silently_destructive(database, kwargs):
    with database.begin() as connection:
        legacy(connection, **kwargs)
        with pytest.raises(
            schema.NotesSchemaError, match="separately reviewed table rebuild"
        ):
            schema.upgrade_notes_schema(connection)
        assert "user_id" not in schema._columns(connection, "notes")


def test_check_is_read_only_and_inspection_is_fresh(database):
    with database.begin() as connection:
        legacy(connection)
        statements = []
        sa.event.listen(
            connection,
            "before_cursor_execute",
            lambda conn, cursor, statement, params, ctx, many: statements.append(
                statement
            ),
        )
        report = schema.schema_report(connection)
        assert report["can_upgrade"] and not report["compatible"]
        assert all(
            s.lstrip().upper().startswith(("SELECT", "PRAGMA")) for s in statements
        )
        assert "My original edits" not in json.dumps(report)
        assert "preserve-billing" not in json.dumps(report)
        connection.execute(sa.text("CREATE TABLE new_external_table (id INTEGER)"))
        assert "new_external_table" in schema.schema_report(connection)["tables"]


def test_cli_requires_backup_and_never_connects_to_real_database(
    database, monkeypatch, capsys, tmp_path
):
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core import db

    # A temporary async SQLite database, never the application database.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cli.sqlite'}")
    monkeypatch.setattr(db, "engine", engine)

    async def populate():
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda c: sa.Table(
                    "existing_data", sa.MetaData(), sa.Column("id", sa.Integer)
                ).create(c)
            )

    import asyncio

    asyncio.run(populate())
    assert schema.main([]) == 1
    assert "existing_data" in json.loads(capsys.readouterr().out)["tables"]
    assert schema.main(["--apply"]) == 2
    assert "--backup-confirmed" in json.loads(capsys.readouterr().out)["error"]
    assert schema.main(["--apply", "--backup-confirmed"]) == 0
    assert json.loads(capsys.readouterr().out)["compatible"]


def test_postgresql_metadata_includes_native_types_without_connecting():
    # Compile the FULL production metadata, not the SQLite fixture subset.
    from app.core.db import Base

    ddl = "\n".join(
        str(CreateTable(t).compile(dialect=postgresql.dialect()))
        for t in Base.metadata.sorted_tables
    )
    assert "JSONB" in ddl
    assert "UNLOGGED" in ddl
    assert "note_type" in ddl
    assert "ON DELETE SET NULL" in ddl


def test_revision_delegates_and_downgrade_refuses(monkeypatch):
    path = Path(__file__).parents[1] / "alembic/versions/20261205_notes_workspace.py"
    spec = importlib.util.spec_from_file_location("notes_workspace_revision", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "696277d7dc1a"
    connection = object()
    calls = []
    monkeypatch.setattr(module.op, "get_bind", lambda: connection)
    monkeypatch.setattr(module, "upgrade_notes_schema", calls.append)
    module.upgrade()
    assert calls == [connection]
    with pytest.raises(schema.NotesSchemaError, match="downgrade refused"):
        module.downgrade()


def test_postgresql_alter_sql_is_additive_and_uses_reviewed_constraints(monkeypatch):
    import io

    from alembic.migration import MigrationContext

    output = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    monkeypatch.setattr(
        schema.MigrationContext, "configure", lambda connection: context
    )
    # Fresh reflection after adding columns includes the newly nullable owner.
    columns = {
        column.name: {"type": column.type, "nullable": column.nullable}
        for column in Note.__table__.columns
    }
    columns["name"] = {"type": sa.String(150), "nullable": False}
    columns["project_id"]["nullable"] = False
    columns["user_id"]["nullable"] = True
    original = {k: v for k, v in columns.items() if k not in schema.ADDITIONS}
    reflections = iter((original, columns))
    monkeypatch.setattr(schema, "_columns", lambda connection, name: next(reflections))
    old_fk = {
        "name": "old_project_fk",
        "constrained_columns": ["project_id"],
        "referred_table": "projects",
        "referred_columns": ["id"],
        "referred_schema": None,
        "options": {"ondelete": "CASCADE"},
    }
    monkeypatch.setattr(
        schema.sa,
        "inspect",
        lambda connection: SimpleNamespace(get_foreign_keys=lambda name: [old_fk]),
    )
    updates = []
    connection = SimpleNamespace(dialect=postgresql.dialect(), execute=updates.append)
    schema._upgrade_existing_notes(connection)
    ddl = output.getvalue()
    assert "ADD COLUMN user_id UUID" in ddl
    assert "ALTER COLUMN user_id SET NOT NULL" in ddl
    assert "ALTER COLUMN project_id DROP NOT NULL" in ddl
    assert "ALTER COLUMN name TYPE VARCHAR(255)" in ddl
    assert "DROP CONSTRAINT old_project_fk" in ddl
    assert "REFERENCES projects (id) ON DELETE SET NULL" in ddl
    assert "REFERENCES users (id) ON DELETE CASCADE" in ddl
    assert "DEFAULT '{}' NOT NULL" in ddl
    assert "DEFAULT '[]' NOT NULL" in ddl
    assert "DROP TABLE" not in ddl and "DROP COLUMN" not in ddl
    assert len(updates) == 1 and "WHERE user_id IS NULL" in str(updates[0])


def test_existing_generation_and_source_payloads_are_not_overwritten(database):
    with database.begin() as connection:
        schema.upgrade_notes_schema(connection)
        connection.execute(
            User.__table__.insert().values(
                id=OWNER, name="Owner", email="owner@example.test", google_sub="owner"
            )
        )
        connection.execute(
            Note.__table__.insert().values(
                id=NOTE,
                user_id=OWNER,
                name="Personal notes",
                type="manual",
                content="user content",
                transcript="user transcript",
                source_meta={"custom": "keep"},
                source_passages=[{"text": "keep"}],
                revision=19,
                source_status="failed",
                source_error="keep error",
                generation_status="completed",
                generation_result="keep generation",
                generation_error="keep warning",
            )
        )
        before = connection.execute(sa.text("SELECT * FROM notes")).one()
        assert schema.upgrade_notes_schema(connection)["compatible"]
        assert connection.execute(sa.text("SELECT * FROM notes")).one() == before


def test_cli_does_not_print_driver_secrets(monkeypatch, capsys):
    async def failure(*args):
        raise RuntimeError("postgresql://secret:password@private-host user content")

    monkeypatch.setattr(schema, "_run_cli", failure)
    assert schema.main([]) == 2
    output = capsys.readouterr().out
    assert "password" not in output and "private-host" not in output
    assert "failed" in json.loads(output)["error"]

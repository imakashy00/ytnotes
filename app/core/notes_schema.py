"""Reviewed, additive notes schema reconciliation, independent of Alembic history.

Run ``python -m app.core.notes_schema`` (or --check) for a read-only JSON report.
Use --apply --backup-confirmed only after reviewing that report and taking a backup.
An empty database needs no acknowledgment. No URL, exception details, row contents,
SQL parameters, or credentials are printed by the CLI.

Standalone reconciliation DOES NOT repair the historic migration chain and never
writes alembic_version. Audit the entire database/history before manually deciding
whether any Alembic stamp is appropriate; schema readiness is NOT a baseline stamp.
Do not run the destructive 696277d7dc1a revision to reach this schema.

Sync API (also usable through AsyncConnection.run_sync):
* schema_report(connection) -> JSON-safe dict: dialect, tables, revisions,
  compatible (ready now), can_upgrade (no known blockers), issues (pending schema
  changes), blockers (unsafe/unsupported layouts or ownership), and history_warning.
  It performs only catalog/data reads, always using fresh inspectors. Compatibility
  covers mapped columns/types and the notes ownership/project constraints, not a
  certification of arbitrary historic constraints, indexes, or Alembic history.
* assert_notes_schema(connection) returns that report or raises NotesSchemaError;
  suitable for a startup readiness check, never an automatic migration.
* upgrade_notes_schema(connection) preflights before any DDL, then reconciles and
  returns a fresh report. The caller owns the transaction (use engine.begin()).
  PostgreSQL is the primary dialect. SQLite cannot alter existing constraints
  without dropping/rebuilding tables, so those layouts are explicitly refused.
  SQLite's unenforced VARCHAR lengths are considered compatible. When adding an
  ownership column to populated SQLite notes, triggers enforce NOT NULL without
  a table rebuild; the inline foreign key still enforces referential integrity.

Existing columns/data are never replaced. Missing non-notes columns in existing
mapped tables require manual review. Missing tables are created from the complete
model metadata (including PostgreSQL JSONB/ENUM/UNLOGGED tables), after preflight.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine import Connection
from sqlalchemy.engine.interfaces import ReflectedForeignKeyConstraint

# Importing the models registers all tables, but does not connect to the database.
from app.core.db import Base
from app.models import user as _models  # noqa: F401

HISTORY_WARNING = (
    "Standalone reconciliation does not repair historic migrations or stamp Alembic. "
    "Do not run the destructive initial chain. Audit and verify before any manual stamp."
)
LEGACY_FOLDER_MARKER = (
    "Archived by YTNotes workspace bridge; use project_id for current assignments."
)
FOLDER_INSTRUCTION = (
    "Legacy notes.folder_id requires manual reconciliation: copy folders to projects "
    "preserving ids and user_id; verify every note/folder/project owner agrees, then "
    "populate project_id and archive/relax the legacy assignment constraint in a "
    "separately reviewed migration. This helper will not guess or remove folder_id."
)
# Only these additions to an existing notes table have reviewed backfill semantics.
ADDITIONS = {
    "user_id",
    "transcript",
    "source_meta",
    "source_passages",
    "revision",
    "source_status",
    "source_error",
    "generation_status",
    "generation_error",
    "generation_result",
}
DEFAULTS = {
    "source_meta": "'{}'",
    "source_passages": "'[]'",
    "revision": "0",
    "source_status": "'ready'",
    "generation_status": "'idle'",
}
SQLITE_OWNER_TRIGGERS = ("notes_owner_required_insert", "notes_owner_required_update")


class NotesSchemaError(RuntimeError):
    """Safe-to-display summary; never includes row values or driver exceptions."""


def _columns(connection: Connection, table: str) -> dict[str, Any]:
    return {c["name"]: c for c in sa.inspect(connection).get_columns(table)}


def _exists(connection: Connection, query: str) -> bool:
    return connection.execute(sa.text(query)).first() is not None


def _note_foreign_keys(connection: Connection) -> list[ReflectedForeignKeyConstraint]:
    foreign_keys = sa.inspect(connection).get_foreign_keys("notes")
    if connection.dialect.name == "sqlite":
        # SQLAlchemy's SQLite DDL parser can omit ON DELETE for inline
        # REFERENCES appended by ALTER TABLE. PRAGMA is authoritative.
        rows = (
            connection.exec_driver_sql("PRAGMA foreign_key_list(notes)")
            .mappings()
            .all()
        )
        for fk in foreign_keys:
            matches = [
                row
                for row in rows
                if row["table"] == fk["referred_table"]
                and row["from"] in fk["constrained_columns"]
            ]
            if matches:
                fk["options"] = {
                    **fk.get("options", {}),
                    "ondelete": matches[0]["on_delete"],
                }
    return foreign_keys


def _sqlite_owner_required(connection: Connection) -> bool:
    names = set(
        connection.execute(
            sa.text(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='notes'"
            )
        ).scalars()
    )
    return set(SQLITE_OWNER_TRIGGERS) <= names


def _type_compatible(
    actual: sa.types.TypeEngine, expected: sa.types.TypeEngine, dialect: str
) -> bool:
    # SQLite reflects the native-looking UUID spelling as NUMERIC affinity.
    if dialect == "sqlite" and isinstance(expected, sa.Uuid):
        return isinstance(actual, (sa.Numeric, sa.Uuid)) or (
            isinstance(actual, sa.String) and actual.length == 32
        )
    # PostgreSQL's reflected native ENUM has NamedType affinity, while the
    # portable model Enum has String affinity. Compare its labels/name first.
    if isinstance(expected, sa.Enum):
        return (
            isinstance(actual, sa.String)
            if dialect == "sqlite"
            else (
                isinstance(actual, sa.Enum)
                and actual.enums == expected.enums
                and actual.name == expected.name
            )
        )
    if actual._type_affinity is not expected._type_affinity:
        return False
    if (
        dialect == "postgresql"
        and isinstance(expected, sa.Text)
        and not isinstance(actual, sa.Text)
    ):
        return False

    if isinstance(expected, sa.String) and not isinstance(expected, sa.Text):
        length = getattr(actual, "length", None)
        return (
            dialect == "sqlite"
            or length is None
            or (expected.length is not None and length >= expected.length)
        )
    return True


def schema_report(connection: Connection) -> dict[str, Any]:
    """Inspect current schema and ownership using reads only; see module contract."""
    dialect = connection.dialect.name
    tables = sorted(sa.inspect(connection).get_table_names())
    revisions = []
    if "alembic_version" in tables and "version_num" in _columns(
        connection, "alembic_version"
    ):
        revisions = sorted(
            connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalars()
        )
    issues: list[str] = []
    blockers: list[str] = []
    if dialect not in {"postgresql", "sqlite"}:
        blockers.append("Only PostgreSQL and SQLite are supported.")
    for table in Base.metadata.sorted_tables:
        if table.name not in tables:
            issues.append(f"Missing table: {table.name}")
            continue
        columns = _columns(connection, table.name)
        primary_key = sa.inspect(connection).get_pk_constraint(table.name)[
            "constrained_columns"
        ]
        if set(primary_key) != {column.name for column in table.primary_key}:
            blockers.append(
                f"Unexpected primary key: {table.name}; manual review required."
            )
        for column in table.columns:
            if column.name not in columns:
                message = f"Missing column: {table.name}.{column.name}"
                issues.append(message)
                if table.name != "notes" or column.name not in ADDITIONS:
                    blockers.append(message + "; manual review required.")
                continue
            actual = columns[column.name]
            if (
                not column.nullable
                and actual["nullable"]
                and not column.primary_key
                and not (table.name == "notes" and column.name == "user_id")
            ):
                message = f"Unexpected nullable column: {table.name}.{column.name}"
                issues.append(message)
                blockers.append(message + "; manual review required.")
            if not _type_compatible(actual["type"], column.type, dialect):
                message = f"Incompatible type: {table.name}.{column.name}"
                issues.append(message)
                # A VARCHAR notes.name can safely be widened, never narrowed.
                if not (
                    table.name == "notes"
                    and column.name == "name"
                    and isinstance(actual["type"], sa.String)
                    and not isinstance(actual["type"], sa.Enum)
                ):
                    blockers.append(message + "; manual review required.")
    if "notes" in tables:
        cols = _columns(connection, "notes")
        if (
            "folder_id" in cols
            and cols["folder_id"].get("comment") != LEGACY_FOLDER_MARKER
        ):
            blockers.append(FOLDER_INSTRUCTION)
        if (
            "user_id" in cols
            and cols["user_id"]["nullable"]
            and (dialect != "sqlite" or not _sqlite_owner_required(connection))
        ):
            issues.append("notes.user_id must reject NULL ownership.")
        if "project_id" in cols and not cols["project_id"]["nullable"]:
            issues.append("notes.project_id must be nullable.")
            if dialect == "sqlite":
                blockers.append(
                    "SQLite project_id nullability needs a separately reviewed table rebuild."
                )
        fks = _note_foreign_keys(connection)
        for name, target, action in (
            ("user_id", "users", "CASCADE"),
            ("project_id", "projects", "SET NULL"),
        ):
            matching = [fk for fk in fks if name in fk["constrained_columns"]]
            correct = len(matching) == 1 and _correct_fk(
                matching[0], name, target, action
            )
            if not correct:
                issues.append(f"notes.{name} needs {target}.id ON DELETE {action}.")
                if dialect == "sqlite" and name in cols:
                    blockers.append(
                        f"SQLite notes.{name} foreign key needs a separately reviewed table rebuild."
                    )
                if any(
                    fk["constrained_columns"] != [name]
                    or fk["referred_table"] != target
                    or fk["referred_columns"] != ["id"]
                    or fk.get("referred_schema") is not None
                    or (dialect == "postgresql" and not fk.get("name"))
                    for fk in matching
                ):
                    blockers.append(
                        f"Unexpected notes.{name} foreign key; manual review required."
                    )
        for index in Base.metadata.tables["notes"].indexes:
            names = {i["name"] for i in sa.inspect(connection).get_indexes("notes")}
            if index.name not in names:
                issues.append(f"Missing index: {index.name}")
        # No writes occur unless ownership can be proved for every existing note.
        required = {"users": {"id"}, "projects": {"id", "user_id"}}
        ownership_ready = "project_id" in cols and all(
            table in tables and fields <= _columns(connection, table).keys()
            for table, fields in required.items()
        )
        has_notes = _exists(connection, "SELECT 1 FROM notes LIMIT 1")
        if has_notes and not ownership_ready:
            blockers.append(
                "Cannot prove note ownership: users/projects ownership schema is missing."
            )
        elif has_notes:
            owner = "n.user_id" if "user_id" in cols else "NULL"
            if _exists(
                connection,
                f"""
                SELECT 1 FROM notes n
                LEFT JOIN projects p ON p.id = n.project_id
                LEFT JOIN users u ON u.id = COALESCE({owner}, p.user_id)
                WHERE u.id IS NULL
                   OR (n.project_id IS NOT NULL AND p.id IS NULL)
                   OR (n.project_id IS NOT NULL AND p.user_id IS NULL)
                   OR ({owner} IS NOT NULL AND p.user_id IS NOT NULL
                       AND {owner} <> p.user_id)
                LIMIT 1
            """,
            ):
                blockers.append(
                    "Ambiguous, orphaned or unowned notes; repair ownership manually before applying."
                )
            if "user_id" in cols and _exists(
                connection, "SELECT 1 FROM notes WHERE user_id IS NULL LIMIT 1"
            ):
                issues.append("Backfill notes.user_id from verified project owners.")
    return {
        "dialect": dialect,
        "tables": tables,
        "revisions": revisions,
        "compatible": not issues and not blockers,
        "can_upgrade": not blockers,
        "issues": issues,
        "blockers": blockers,
        "history_warning": HISTORY_WARNING,
    }


def _correct_fk(fk: Mapping[str, Any], column: str, target: str, action: str) -> bool:
    return (
        fk["constrained_columns"] == [column]
        and fk["referred_table"] == target
        and fk["referred_columns"] == ["id"]
        and fk.get("referred_schema") is None
        and (fk.get("options", {}).get("ondelete") or "").upper() == action
    )


def assert_notes_schema(connection: Connection) -> dict[str, Any]:
    """Read-only startup gate; raises with actionable, credential-free details."""
    report = schema_report(connection)
    if not report["compatible"]:
        raise NotesSchemaError(
            "Notes schema is not ready. Run python -m app.core.notes_schema --check. "
            + "; ".join(report["blockers"] + report["issues"])
        )
    return report


def upgrade_notes_schema(connection: Connection) -> dict[str, Any]:
    """Reconcile inside the caller's transaction; never run/stamp other revisions."""
    if connection.dialect.name == "postgresql":
        # Keep the ownership proof valid until commit, including missing-table DDL
        # from another reconciler. This advisory lock is transaction-scoped.
        connection.execute(sa.text("SELECT pg_advisory_xact_lock(20261205, 1)"))
        existing = set(sa.inspect(connection).get_table_names())
        for name in ("users", "projects", "notes"):
            if name in existing:
                connection.execute(
                    sa.text(f'LOCK TABLE "{name}" IN SHARE ROW EXCLUSIVE MODE')
                )
    report = schema_report(connection)
    if report["blockers"]:
        raise NotesSchemaError("; ".join(report["blockers"]))
    if report["compatible"]:
        return report
    # Never use a partial hand-written schema: PostgreSQL types and all mapped
    # tables, including subscriptions/auth, must be created from the real metadata.
    Base.metadata.create_all(connection, checkfirst=True)
    if "notes" in report["tables"]:
        _upgrade_existing_notes(connection)
    for index in Base.metadata.tables["notes"].indexes:
        index.create(connection, checkfirst=True)
    return assert_notes_schema(connection)


def _upgrade_existing_notes(connection: Connection) -> None:
    ops = Operations(MigrationContext.configure(connection))
    columns = _columns(connection, "notes")
    for name in ADDITIONS:
        if name in columns:
            continue
        model_column = Base.metadata.tables["notes"].c[name]
        default = sa.text(DEFAULTS[name]) if name in DEFAULTS else None
        if name == "user_id" and connection.dialect.name == "sqlite":
            # Alembic emits a separate ADD CONSTRAINT for ForeignKey columns,
            # which SQLite cannot execute. Its inline REFERENCES form is safe.
            connection.execute(
                sa.text(
                    "ALTER TABLE notes ADD COLUMN user_id UUID REFERENCES users(id) ON DELETE CASCADE"
                )
            )
            continue
        ops.add_column(
            "notes",
            sa.Column(
                name,
                model_column.type,
                nullable=True if name == "user_id" else model_column.nullable,
                server_default=default,
            ),
        )
    # Preflight proved that every NULL owner can be derived from its project.
    connection.execute(
        sa.text("""
        UPDATE notes SET user_id = (
            SELECT projects.user_id FROM projects WHERE projects.id = notes.project_id
        ) WHERE user_id IS NULL
    """)
    )
    columns = _columns(connection, "notes")
    if connection.dialect.name == "sqlite":
        if columns["user_id"]["nullable"]:
            for name, event in zip(SQLITE_OWNER_TRIGGERS, ("INSERT", "UPDATE")):
                connection.execute(
                    sa.text(f"""
                    CREATE TRIGGER IF NOT EXISTS {name} BEFORE {event} ON notes
                    WHEN NEW.user_id IS NULL BEGIN
                        SELECT RAISE(ABORT, 'notes.user_id is required');
                    END
                """)
                )
        return
    if columns["user_id"]["nullable"]:
        ops.alter_column(
            "notes", "user_id", nullable=False, existing_type=columns["user_id"]["type"]
        )
    if not columns["project_id"]["nullable"]:
        ops.alter_column(
            "notes",
            "project_id",
            nullable=True,
            existing_type=columns["project_id"]["type"],
        )
    name_type = columns["name"]["type"]
    if getattr(name_type, "length", None) is not None and name_type.length < 255:
        ops.alter_column("notes", "name", type_=sa.String(255), existing_type=name_type)
    for name, target, action in (
        ("user_id", "users", "CASCADE"),
        ("project_id", "projects", "SET NULL"),
    ):
        fks = [
            fk
            for fk in sa.inspect(connection).get_foreign_keys("notes")
            if fk["constrained_columns"] == [name]
        ]
        if len(fks) == 1 and _correct_fk(fks[0], name, target, action):
            continue
        for fk in fks:
            constraint_name = fk["name"]
            if not constraint_name:
                raise NotesSchemaError(
                    "Unnamed PostgreSQL notes constraint requires manual review."
                )
            ops.drop_constraint(constraint_name, "notes", type_="foreignkey")
        ops.create_foreign_key(
            f"fk_notes_{name}_workspace",
            "notes",
            target,
            [name],
            ["id"],
            ondelete=action,
        )


async def _run_cli(
    apply: bool, backup_confirmed: bool, migrate_legacy_folders: bool = False
) -> int:
    # Use the application's configured async engine without rendering its URL.
    from app.core.db import engine

    try:
        async with engine.connect() as connection:
            async with connection.begin():
                if connection.dialect.name == "postgresql":
                    if not apply:
                        await connection.execute(sa.text("SET TRANSACTION READ ONLY"))
                    await connection.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
                    await connection.execute(
                        sa.text("SET LOCAL statement_timeout = '30s'")
                    )
                report = await connection.run_sync(schema_report)
                if apply:
                    if report["tables"] and not backup_confirmed:
                        raise NotesSchemaError(
                            "Existing database: --apply requires --backup-confirmed after taking a backup."
                        )
                    if migrate_legacy_folders:
                        from app.core.legacy_notes_schema import (
                            upgrade_legacy_folder_schema,
                        )

                        report = await connection.run_sync(upgrade_legacy_folder_schema)
                    else:
                        report = await connection.run_sync(upgrade_notes_schema)
                print(json.dumps(report, indent=2))
                return 0 if report["compatible"] else 1
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Read-only report (default)")
    mode.add_argument(
        "--apply", action="store_true", help="Apply reviewed additive reconciliation"
    )
    parser.add_argument("--backup-confirmed", action="store_true")
    parser.add_argument(
        "--migrate-legacy-folders",
        action="store_true",
        help="Explicitly bridge the old flat folders schema without dropping legacy tables/columns",
    )
    args = parser.parse_args(argv)
    if args.migrate_legacy_folders and not args.apply:
        parser.error("--migrate-legacy-folders requires --apply and a reviewed backup")
    try:
        return asyncio.run(
            _run_cli(args.apply, args.backup_confirmed, args.migrate_legacy_folders)
        )
    except NotesSchemaError as exc:
        print(json.dumps({"error": str(exc), "history_warning": HISTORY_WARNING}))
    except Exception:  # noqa: BLE001 - this CLI boundary must redact driver/configuration errors
        # Driver/SQLAlchemy exceptions may embed credentials, SQL or user data.
        print(
            json.dumps(
                {
                    "error": "Schema inspection/reconciliation failed; transaction rolled back. "
                    "Check database connectivity and review schema with a trusted administrator."
                }
            )
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

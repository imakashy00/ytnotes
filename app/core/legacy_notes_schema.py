"""Opt-in, data-preserving bridge from the former flat folders schema.

Called only by notes_schema --apply --backup-confirmed --migrate-legacy-folders.
The caller owns a transaction. No tables or columns are dropped, no IDs/note
content are changed, and no Alembic history is stamped. Legacy folder assignments
are archived, not kept in sync with the new projects-based folder UI.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine import Connection

from app.core.notes_schema import (
    FOLDER_INSTRUCTION,
    LEGACY_FOLDER_MARKER,
    NotesSchemaError,
    schema_report,
    upgrade_notes_schema,
)
from app.models.user import Note


def upgrade_legacy_folder_schema(connection: Connection) -> dict:
    if connection.dialect.name != "postgresql":
        raise NotesSchemaError(
            "The opt-in legacy folder bridge supports PostgreSQL only."
        )
    connection.execute(sa.text("SELECT pg_advisory_xact_lock(20261205, 1)"))
    tables = set(sa.inspect(connection).get_table_names())
    if not {"users", "projects", "folders", "notes"} <= tables:
        raise NotesSchemaError(
            "Legacy bridge requires existing users, projects, folders, and notes tables; review this layout manually."
        )
    for table in ("users", "projects", "folders", "notes"):
        connection.execute(sa.text(f'LOCK TABLE "{table}" IN SHARE ROW EXCLUSIVE MODE'))
    inspector = sa.inspect(connection)
    notes = {c["name"]: c for c in inspector.get_columns("notes")}
    folders = {c["name"]: c for c in inspector.get_columns("folders")}
    if (
        "folder_id" not in notes
        or notes["folder_id"].get("comment") == LEGACY_FOLDER_MARKER
    ):
        return upgrade_notes_schema(connection)
    if (
        not {"id", "name", "user_id", "type"} <= notes.keys()
        or not {"id", "name", "user_id"} <= folders.keys()
    ):
        raise NotesSchemaError(
            "Legacy folder ownership columns are missing; manual review required."
        )
    if not notes["folder_id"]["nullable"]:
        raise NotesSchemaError(
            "Legacy folder_id must be optional before it can be archived; manual review required."
        )
    allowed_blockers = {
        FOLDER_INSTRUCTION,
        "Missing column: notes.project_id; manual review required.",
        "Incompatible type: notes.type; manual review required.",
        "Cannot prove note ownership: users/projects ownership schema is missing.",
    }
    report = schema_report(connection)
    other_blockers = [b for b in report["blockers"] if b not in allowed_blockers]
    if other_blockers:
        raise NotesSchemaError("; ".join(other_blockers))
    for parent in ("parent_id", "parent_folder_id"):
        if (
            parent in folders
            and connection.execute(
                sa.text(f"SELECT 1 FROM folders WHERE {parent} IS NOT NULL LIMIT 1")
            ).first()
        ):
            raise NotesSchemaError(
                "Nested legacy folders require a separately reviewed flattening strategy; no data was changed."
            )
    proofs = [
        (
            "SELECT 1 FROM folders f LEFT JOIN users u ON u.id=f.user_id WHERE u.id IS NULL OR f.name IS NULL OR length(f.name)>100 LIMIT 1",
            "A legacy folder has invalid ownership/name or a name exceeding 100 characters; review it without truncation.",
        ),
        (
            "SELECT 1 FROM folders f JOIN projects p ON p.id=f.id WHERE p.user_id<>f.user_id OR p.name<>f.name LIMIT 1",
            "A project/folder ID collision has different ownership or a different name; manual review required.",
        ),
        (
            "SELECT 1 FROM notes n LEFT JOIN users u ON u.id=n.user_id LEFT JOIN folders f ON f.id=n.folder_id WHERE u.id IS NULL OR (n.folder_id IS NOT NULL AND (f.id IS NULL OR f.user_id<>n.user_id)) LIMIT 1",
            "Legacy notes have orphaned or mismatched ownership; no assignments can be guessed.",
        ),
        (
            "SELECT 1 FROM notes WHERE type IS NULL OR type::text NOT IN ('youtube','pdf','manual') LIMIT 1",
            "Legacy note types are not the supported lowercase labels; review them explicitly.",
        ),
    ]
    if "project_id" in notes:
        proofs.extend(
            [
                (
                    "SELECT 1 FROM notes n LEFT JOIN projects p ON p.id=n.project_id WHERE n.project_id IS NOT NULL AND (p.id IS NULL OR p.user_id<>n.user_id) LIMIT 1",
                    "An existing note project assignment has invalid ownership.",
                ),
                (
                    "SELECT 1 FROM notes WHERE project_id IS NOT NULL AND folder_id IS NOT NULL AND project_id<>folder_id LIMIT 1",
                    "A note has conflicting legacy and new folder assignments; manual review required.",
                ),
            ]
        )
    for query, message in proofs:
        if connection.execute(sa.text(query)).first():
            raise NotesSchemaError(message)
    expected_enum = Note.__table__.c.type.type
    if not isinstance(expected_enum, sa.Enum):
        raise NotesSchemaError(
            "The configured note type model is not the reviewed enum."
        )
    labels = list(
        connection.execute(
            sa.text(
                "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid=e.enumtypid JOIN pg_namespace ns ON ns.oid=t.typnamespace WHERE t.typname='note_type' AND ns.nspname=current_schema() ORDER BY e.enumsortorder"
            )
        ).scalars()
    )
    if labels and labels != expected_enum.enums:
        raise NotesSchemaError(
            "Existing note_type enum labels differ from the model; manual review required."
        )
    actual_type = notes["type"]["type"]
    if not isinstance(actual_type, sa.String):
        raise NotesSchemaError(
            "Legacy note type is not a supported string/enum column."
        )
    # All ownership/type proofs occur before any DDL or copied rows.
    ops = Operations(MigrationContext.configure(connection))
    if "project_id" not in notes:
        ops.add_column("notes", sa.Column("project_id", sa.Uuid(), nullable=True))
    created = (
        "COALESCE(f.created_at, CURRENT_TIMESTAMP)"
        if "created_at" in folders
        else "CURRENT_TIMESTAMP"
    )
    updated = (
        "COALESCE(f.updated_at, CURRENT_TIMESTAMP)"
        if "updated_at" in folders
        else created
    )
    connection.execute(
        sa.text(f"""
        INSERT INTO projects (id, user_id, name, created_at, updated_at)
        SELECT f.id, f.user_id, f.name, {created}, {updated}
        FROM folders f WHERE NOT EXISTS (SELECT 1 FROM projects p WHERE p.id=f.id)
    """)
    )
    connection.execute(
        sa.text(
            "UPDATE notes SET project_id=folder_id WHERE project_id IS NULL AND folder_id IS NOT NULL"
        )
    )
    expected_enum.create(connection, checkfirst=True)
    if not isinstance(actual_type, sa.Enum) or actual_type.name != expected_enum.name:
        # Removing a default is not necessary for the known legacy layout; an
        # unfamiliar default needs review instead of an implicit destructive edit.
        if notes["type"].get("default") is not None:
            raise NotesSchemaError(
                "Legacy notes.type has a default; review its enum conversion explicitly."
            )
        ops.alter_column(
            "notes",
            "type",
            type_=expected_enum,
            existing_type=actual_type,
            postgresql_using="type::text::note_type",
        )
    connection.execute(
        sa.text("COMMENT ON COLUMN notes.folder_id IS '" + LEGACY_FOLDER_MARKER + "'")
    )
    return upgrade_notes_schema(connection)

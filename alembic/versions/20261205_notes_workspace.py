"""Reviewed additive notes workspace reconciliation.

Revision ID: 20261205_notes_workspace
Revises: 696277d7dc1a

WARNING: This revision does not make the destructive historic initial revision
safe. For an existing database with unverified history, use the read-only
``python -m app.core.notes_schema --check`` and the standalone reviewed apply
path instead. Standalone reconciliation never stamps Alembic; audit the entire
schema/history before deciding manually whether a stamp is appropriate.
"""

from alembic import op
from app.core.notes_schema import NotesSchemaError, upgrade_notes_schema

revision = "20261205_notes_workspace"
down_revision = "696277d7dc1a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    upgrade_notes_schema(op.get_bind())


def downgrade() -> None:
    raise NotesSchemaError(
        "Notes workspace downgrade refused: removing ownership, source or generation "
        "data would be destructive. Restore a verified backup or write a separately "
        "reviewed, data-preserving migration."
    )

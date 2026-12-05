"""Owner-scoped notes queries. Transaction boundaries belong to the caller."""

from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import Note, Project
from app.services.notes_storage import EMPTY_DELTA


def extraction_payload(note: Note, language: str) -> dict:
    payload: dict = {"language": language}
    intent = (note.source_meta or {}).get("creation_generation")
    if isinstance(intent, dict) and intent.get("mode") in {"summary", "notes"}:
        payload["creation_generation"] = dict(intent)
    return payload


class NoteRepository:
    def __init__(self, db: AsyncSession, user_id: UUID):
        self.db = db
        self.user_id = user_id

    async def get(self, note_id: UUID, *, lock: bool = False) -> Note | None:
        query = select(Note).where(Note.id == note_id, Note.user_id == self.user_id)
        if lock:
            query = query.with_for_update()
        return await self.db.scalar(query.execution_options(populate_existing=True))

    async def apply_to_creation_blank(
        self, note_id: UUID, content: dict, revision: int
    ) -> int | None:
        # Both predicates are part of the write: a saved edit (even back to blank)
        # permanently disqualifies creation auto-apply. Unsaved drafts are client-owned.
        if type(revision) is not int or revision != 0:
            return None
        return await self.db.scalar(
            update(Note)
            .where(
                Note.id == note_id,
                Note.user_id == self.user_id,
                Note.revision == revision,
                Note.content == json.dumps(EMPTY_DELTA),
            )
            .values(
                content=json.dumps(content, ensure_ascii=False), revision=revision + 1
            )
            .returning(Note.revision)
            .execution_options(synchronize_session=False)
        )

    async def list(self) -> list[Note]:
        return list(
            (
                await self.db.scalars(
                    select(Note)
                    .where(Note.user_id == self.user_id)
                    .order_by(Note.updated_at.desc(), Note.id)
                )
            ).all()
        )

    async def folder(self, project_id: UUID, *, lock: bool = False) -> Project | None:
        query = select(Project).where(
            Project.id == project_id, Project.user_id == self.user_id
        )
        if lock:
            query = query.with_for_update()
        return await self.db.scalar(query)

    async def folders(self) -> list[Project]:
        return list(
            (
                await self.db.scalars(
                    select(Project)
                    .where(Project.user_id == self.user_id)
                    .order_by(Project.name, Project.id)
                )
            ).all()
        )

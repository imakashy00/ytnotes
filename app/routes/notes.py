from __future__ import annotations

import asyncio
import json
import re
import secrets
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.routing import APIRoute
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.templates import temp
from app.models.user import Note, NoteAsset, NoteJob, NoteType, Project, User
from app.repositories.note import NoteRepository, extraction_payload
from app.services import notes_storage as storage
from app.services.account import get_subscription_state
from app.services.dependencies import current_user


class NotesAPIRoute(APIRoute):
    """Notes failures are JSON even when a browser/HTMX sends Accept: text/html."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def json_errors(request: Request):
            try:
                return await handler(request)
            except HTTPException as exc:
                return JSONResponse(
                    {"detail": exc.detail},
                    status_code=exc.status_code,
                    headers=exc.headers,
                )
            except RequestValidationError as exc:
                errors = [
                    {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]}
                    for e in exc.errors()
                ]
                return JSONResponse({"detail": errors}, status_code=422)
            except Exception as exc:
                logger.error("Notes request failed: {}", type(exc).__name__)
                return JSONResponse(
                    {"detail": "Request failed. Please retry."}, status_code=500
                )

        return json_errors


notes_router = APIRouter(prefix="/notes", tags=["notes"], route_class=NotesAPIRoute)
DB = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(current_user)]
EMPTY_DELTA = storage.EMPTY_DELTA


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoteContent(Payload):
    content: dict
    revision: int = Field(ge=0, strict=True)


class NoteTitle(Payload):
    name: str = Field(min_length=1, max_length=255)


class FolderTitle(Payload):
    name: str = Field(min_length=1, max_length=100)


class NoteFolder(Payload):
    project_id: uuid.UUID


class GenerateOptions(Payload):
    output_language: str = Field(default="English", min_length=1, max_length=80)
    detail: Literal["concise", "standard", "detailed"] = "standard"
    generation_mode: Literal["summary", "notes"] = "notes"


class ApplyOptions(Payload):
    revision: int = Field(ge=0, strict=True)
    mode: Literal["append", "replace"]


class RetrySourceOptions(Payload):
    language: str | None = Field(default=None, min_length=2, max_length=35)


class ChatOptions(Payload):
    question: str = Field(min_length=1, max_length=4000)
    history: list[dict] = Field(default_factory=list, max_length=20)


def require_user(user: User | None) -> User:
    if user is None:
        raise HTTPException(401, "Sign in to access notes.")
    return user


def require_ai(user: User) -> None:
    if not user.has_access:
        raise HTTPException(
            403,
            "An active trial or subscription is required for AI generation and chat.",
        )


def clean_name(name: str, limit: int = 255) -> str:
    value = name.strip()
    if not value or len(value) > limit:
        raise HTTPException(400, f"Name must contain 1–{limit} characters.")
    return value


def _video_id(url: str) -> str:
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
        video_id = ""
        if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
            raise ValueError
        if host in {"youtu.be", "www.youtu.be"}:
            video_id = parsed.path.strip("/").split("/")[0]
        elif host in {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "youtube-nocookie.com",
            "www.youtube-nocookie.com",
        }:
            if parsed.path == "/watch":
                video_id = parse_qs(parsed.query).get("v", [""])[0]
            elif parsed.path.startswith(("/embed/", "/shorts/", "/live/")):
                video_id = parsed.path.split("/")[2]
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            raise ValueError
        return video_id
    except (ValueError, IndexError) as exc:
        raise HTTPException(400, "Enter a valid YouTube video URL.") from exc


def parsed_json(value: str | None, default: Any = None) -> Any:
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def note_dto(note: Note) -> dict:
    source_url = (
        f"/notes/{note.id}/source" if note.type == NoteType.PDF else note.source
    )
    return {
        "id": str(note.id),
        "name": note.name,
        "type": note.type.value,
        "content": parsed_json(note.content, EMPTY_DELTA),
        "revision": note.revision,
        "project_id": str(note.project_id) if note.project_id else None,
        "source_status": note.source_status,
        "source_error": note.source_error,
        "generation_mode": (note.source_meta or {})
        .get("creation_generation", {})
        .get("mode", "none"),
        "generation_status": note.generation_status,
        "generation_error": note.generation_error,
        "generation_result": parsed_json(note.generation_result),
        "source_meta": note.source_meta or {},
        "transcript": parsed_json(note.transcript, []),
        "source_url": source_url,
        "source_preview_url": source_url,
    }


async def _workspace_context(
    request: Request, db: AsyncSession, user: User, note: Note | None = None
) -> dict:
    repo = NoteRepository(db, user.id)
    folders = await repo.folders()
    notes = await repo.list()
    token = getattr(request.state, "csrf_token", None)
    if not token and "session" in request.scope:
        token = request.session.setdefault("csrf_token", secrets.token_urlsafe(32))
    data = {
        "user": {
            "name": user.name,
            "email": user.email,
            "picture": user.picture,
            "has_access": bool(user.has_access),
        },
        "folders": [{"id": str(f.id), "name": f.name} for f in folders],
        "notes": [
            {
                "id": str(n.id),
                "name": n.name,
                "type": n.type.value,
                "project_id": str(n.project_id) if n.project_id else None,
            }
            for n in notes
        ],
        "note": note_dto(note) if note else None,
        "csrf_token": token or "",
    }
    return {
        "request": request,
        "user": user,
        "page": "dashboard",
        "workspace_data": data,
        "current_plan": get_subscription_state(user.subscription, datetime.now(UTC))[
            "current_plan"
        ],
        "csrf_token": token or "",
    }


async def owned_note(
    db: AsyncSession, user: User, note_id: uuid.UUID, *, lock=False
) -> Note:
    require_user(user)
    note = await NoteRepository(db, user.id).get(note_id, lock=lock)
    if note is None:
        raise HTTPException(404, "Note not found.")
    return note


async def owned_folder(
    db: AsyncSession, user: User, folder_id: uuid.UUID, *, lock=False
) -> Project:
    require_user(user)
    folder = await NoteRepository(db, user.id).folder(folder_id, lock=lock)
    if folder is None:
        raise HTTPException(404, "Folder not found.")
    return folder


def queue_source(db: AsyncSession, note: Note, language="en") -> NoteJob:
    job = NoteJob(
        user_id=note.user_id,
        note_id=note.id,
        kind="extract",
        payload=extraction_payload(note, language),
        progress={"message": "Waiting to extract source"},
    )
    note.source_status, note.source_error = "queued", None
    note.source_meta = {**(note.source_meta or {}), "language": language}
    db.add(job)
    return job


@notes_router.post("")
async def create_note(
    request: Request,
    user: CurrentUser,
    db: DB,
    name: Annotated[str, Form()],
    source_type: Annotated[str, Form()],
    project_id: Annotated[str | None, Form()] = None,
    youtube_url: Annotated[str | None, Form()] = None,
    pdf_file: Annotated[UploadFile | None, File()] = None,
    language: Annotated[str, Form()] = "en",
    generation_mode: Annotated[Literal["none", "summary", "notes"], Form()] = "none",
):
    require_user(user)
    title = clean_name(name)
    if not project_id or not project_id.strip():
        raise HTTPException(400, "Choose a folder for this note.")
    try:
        note_type = NoteType(source_type)
        folder_id = uuid.UUID(project_id)
    except ValueError as exc:
        raise HTTPException(400, "Choose a valid note type and folder.") from exc
    await owned_folder(db, user, folder_id, lock=True)
    # Source type defines the fixed YouTube/manual behavior; only PDF is optional.
    if note_type == NoteType.YOUTUBE:
        generation_mode = "notes"
    elif note_type == NoteType.MANUAL:
        generation_mode = "none"
    if generation_mode != "none":
        require_ai(user)

    if not language.strip() or len(language) > 35:
        raise HTTPException(400, "Choose a valid source language.")
    source, data = None, None
    meta: dict = {}
    if note_type == NoteType.YOUTUBE:
        video_id = _video_id(youtube_url or "")
        source = f"https://www.youtube.com/watch?v={video_id}"
        meta = {"video_id": video_id, "language": language}
    elif note_type == NoteType.PDF:
        if pdf_file is None:
            raise HTTPException(400, "Upload a PDF file.")
        data = await pdf_file.read(storage.PDF_MAX_BYTES + 1)
        storage.validate_pdf(data)
        meta = {
            "filename": storage._safe_filename(pdf_file.filename),
            "language": language,
        }
    # Also retain intent before PDF upload: maintenance can recover a crash before
    # an extraction job is created. Retries must never reset this initial revision.
    meta["creation_generation"] = {"mode": generation_mode, "revision": 0}
    note = Note(
        id=uuid.uuid4(),
        user_id=user.id,
        project_id=folder_id,
        name=title,
        type=note_type,
        source=source,
        content=json.dumps(EMPTY_DELTA),
        source_meta=meta,
        source_status="ready" if note_type == NoteType.MANUAL else "queued",
    )
    db.add(note)
    if note_type == NoteType.YOUTUBE:
        queue_source(db, note, language)
    await db.commit()
    if data is not None:
        try:
            asset = await storage.put_asset(
                db,
                note_id=note.id,
                user_id=user.id,
                data=data,
                filename=meta["filename"],
                content_type="application/pdf",
                kind="source",
            )
        except HTTPException:
            live = await NoteRepository(db, user.id).get(note.id, lock=True)
            if live:
                live.source_status = "failed"
                live.source_error = "PDF upload did not complete. Please upload the PDF again in a new note."
                await db.commit()
            raise
        note = await owned_note(db, user, note.id, lock=True)
        note.source_meta = {
            **meta,
            **(note.source_meta or {}),
            "asset_id": str(asset.id),
        }
        existing_job = await db.scalar(
            select(NoteJob.id)
            .where(
                NoteJob.note_id == note.id,
                NoteJob.kind == "extract",
                NoteJob.status.in_(["queued", "running"]),
            )
            .limit(1)
        )
        if note.source_status == "queued" and existing_job is None:
            queue_source(db, note, language)
        await db.commit()
    target = f"/notes/{note.id}"
    if request.headers.get("HX-Request", "").lower() == "true":
        return Response(status_code=200, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


# Static folder paths must precede the UUID note path.
@notes_router.post("/folders", status_code=201)
async def create_folder(
    request: Request, user: CurrentUser, db: DB, name: Annotated[str, Form()]
):
    require_user(user)
    if "parent_id" in await request.form():
        raise HTTPException(400, "Folders cannot contain folders.")
    folder = Project(id=uuid.uuid4(), user_id=user.id, name=clean_name(name, 100))
    db.add(folder)
    await db.commit()
    return {"id": str(folder.id), "name": folder.name}


@notes_router.patch("/folders/{folder_id}")
async def rename_folder(
    folder_id: uuid.UUID, payload: FolderTitle, user: CurrentUser, db: DB
):
    folder = await owned_folder(db, user, folder_id, lock=True)
    folder.name = clean_name(payload.name, 100)
    await db.commit()
    return {"id": str(folder.id), "name": folder.name}


@notes_router.delete("/folders/{folder_id}")
async def delete_folder(folder_id: uuid.UUID, user: CurrentUser, db: DB):
    await owned_folder(db, user, folder_id, lock=True)
    if (
        await db.scalar(select(Note.id).where(Note.project_id == folder_id).limit(1))
        is not None
    ):
        raise HTTPException(
            409, "Move or delete the notes in this folder before deleting it."
        )
    await db.execute(
        delete(Project).where(Project.id == folder_id, Project.user_id == user.id)
    )
    await db.commit()
    return {"deleted": True}


@notes_router.get("/{note_id}")
async def open_note(note_id: uuid.UUID, request: Request, user: CurrentUser, db: DB):
    note = await owned_note(db, user, note_id)
    return temp.TemplateResponse(
        request,
        "notes_workspace.html",
        await _workspace_context(request, db, user, note),
    )


async def save_document(
    db: AsyncSession, note: Note, content: dict, revision: int
) -> int:
    content, referenced = storage.validate_delta(content, note.id)
    # CAS, not merely an in-memory revision comparison (also works on SQLite).
    result = await db.scalar(
        update(Note)
        .where(
            Note.id == note.id, Note.user_id == note.user_id, Note.revision == revision
        )
        .values(
            content=json.dumps(content, ensure_ascii=False), revision=Note.revision + 1
        )
        .returning(Note.revision)
        .execution_options(synchronize_session=False)
    )
    if result is None:
        raise HTTPException(409, "This note changed elsewhere. Reload before saving.")
    assets = list(
        (
            await db.scalars(
                select(NoteAsset)
                .where(
                    NoteAsset.note_id == note.id,
                    NoteAsset.user_id == note.user_id,
                    NoteAsset.kind == "image",
                )
                .order_by(NoteAsset.id)
                .with_for_update()
            )
        ).all()
    )
    usable = {a.id for a in assets if a.status in {"active", "pending"}}
    if not referenced.issubset(usable):
        await db.rollback()
        raise HTTPException(
            400, "An image does not belong to this note or is no longer available."
        )
    for asset in assets:
        if asset.id in referenced:
            asset.status, asset.cleanup_after = "active", None
        elif asset.status == "active":
            storage.queue_cleanup(db, asset)
    await db.commit()
    return result


@notes_router.put("/{note_id}")
async def save_note(
    note_id: uuid.UUID, payload: NoteContent, user: CurrentUser, db: DB
):
    note = await owned_note(db, user, note_id, lock=True)
    return {
        "revision": await save_document(db, note, payload.content, payload.revision)
    }


@notes_router.patch("/{note_id}/title")
async def rename_note(
    note_id: uuid.UUID, payload: NoteTitle, user: CurrentUser, db: DB
):
    note = await owned_note(db, user, note_id, lock=True)
    note.name = clean_name(payload.name)
    await db.commit()
    return {"name": note.name}


@notes_router.patch("/{note_id}/folder")
async def move_note(note_id: uuid.UUID, payload: NoteFolder, user: CurrentUser, db: DB):
    note = await owned_note(db, user, note_id, lock=True)
    await owned_folder(db, user, payload.project_id, lock=True)
    note.project_id = payload.project_id
    await db.commit()
    return {"project_id": str(note.project_id)}


@notes_router.delete("/{note_id}")
async def delete_note(note_id: uuid.UUID, user: CurrentUser, db: DB):
    await owned_note(db, user, note_id, lock=True)
    # Cascading SET NULL touches cleanup jobs too. Lock jobs before assets,
    # matching the cleanup worker and avoiding a job/asset lock inversion.
    await db.execute(
        select(NoteJob.id)
        .where(NoteJob.note_id == note_id)
        .order_by(NoteJob.id)
        .with_for_update()
    )
    assets = (
        await db.scalars(
            select(NoteAsset)
            .where(NoteAsset.note_id == note_id, NoteAsset.user_id == user.id)
            .order_by(NoteAsset.id)
            .with_for_update()
        )
    ).all()
    for asset in assets:
        if asset.status != "deleted":
            storage.queue_cleanup(db, asset, storage.now())
        asset.note_id = None
    await db.execute(
        update(NoteJob)
        .where(
            NoteJob.note_id == note_id,
            NoteJob.kind != "cleanup",
            NoteJob.status.in_(["queued", "running"]),
        )
        .values(status="canceled", lease_token=None, lease_until=None)
    )
    await db.execute(delete(Note).where(Note.id == note_id, Note.user_id == user.id))
    await db.commit()
    return {"deleted": True}


@notes_router.post("/{note_id}/images", status_code=201)
async def upload_image(
    note_id: uuid.UUID, user: CurrentUser, db: DB, file: Annotated[UploadFile, File()]
):
    await owned_note(db, user, note_id)
    owner_id = user.id
    await db.commit()
    data = await file.read(storage.IMAGE_MAX_BYTES + 1)
    data, mime, ext = await asyncio.to_thread(storage.validate_image, data)
    asset = await storage.put_asset(
        db,
        note_id=note_id,
        user_id=owner_id,
        data=data,
        filename="image" + ext,
        content_type=mime,
        kind="image",
    )
    return {"id": str(asset.id), "url": storage.asset_url(note_id, asset.id)}


async def serve_asset(
    db: AsyncSession, user: User, note_id: uuid.UUID, asset_id: uuid.UUID | None = None
):
    note = await owned_note(db, user, note_id)
    query = select(NoteAsset).where(
        NoteAsset.note_id == note.id,
        NoteAsset.user_id == user.id,
        NoteAsset.status.in_(["active", "pending"]),
    )
    if asset_id is not None:
        query = query.where(NoteAsset.id == asset_id)
    else:
        query = query.where(NoteAsset.kind == "source")
    asset = await db.scalar(query)
    if asset is None:
        raise HTTPException(404, "Asset not found.")
    key, mime, filename = asset.object_key, asset.content_type, asset.filename
    await db.commit()
    try:
        data = await storage.read_asset(key)
    except Exception as exc:
        raise HTTPException(
            503, "Source storage is unavailable. Please retry."
        ) from exc
    return StreamingResponse(
        iter([data]),
        media_type=mime,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Length": str(len(data)),
        },
    )


@notes_router.get("/{note_id}/assets/{asset_id}")
async def get_asset(note_id: uuid.UUID, asset_id: uuid.UUID, user: CurrentUser, db: DB):
    return await serve_asset(db, user, note_id, asset_id)


@notes_router.get("/{note_id}/source")
async def get_source(note_id: uuid.UUID, user: CurrentUser, db: DB):
    return await serve_asset(db, user, note_id)


@notes_router.post("/{note_id}/generate", status_code=202)
async def generate(
    note_id: uuid.UUID, payload: GenerateOptions, user: CurrentUser, db: DB
):
    note = await owned_note(db, user, note_id, lock=True)
    require_ai(user)
    if (
        note.type == NoteType.MANUAL
        or note.source_status != "ready"
        or not note.source_passages
    ):
        raise HTTPException(
            409, "A successfully extracted source is required before generation."
        )
    claimed = await db.scalar(
        update(Note)
        .where(
            Note.id == note.id,
            Note.user_id == user.id,
            Note.generation_status.notin_(["queued", "generating"]),
        )
        .values(generation_status="queued", generation_error=None)
        .returning(Note.id)
        .execution_options(synchronize_session=False)
    )
    if claimed is None:
        raise HTTPException(409, "Generation is already in progress.")
    # Missing mode already means notes to the worker, including persisted legacy
    # jobs. Keep that payload shape for existing callers; persist summary explicitly.
    options = payload.model_dump(exclude={"generation_mode"})
    if payload.generation_mode == "summary":
        options["generation_mode"] = "summary"
    options["output_language"] = payload.output_language.strip()
    if not options["output_language"]:
        raise HTTPException(400, "Choose an output language.")
    job = NoteJob(
        id=uuid.uuid4(),
        user_id=user.id,
        note_id=note.id,
        kind="generate",
        payload=options,
        progress={"message": "Queued for generation"},
    )
    db.add(job)
    await db.commit()
    return {"job_id": str(job.id), "generation_status": "queued"}


@notes_router.get("/{note_id}/status")
async def status(note_id: uuid.UUID, user: CurrentUser, db: DB):
    note = await owned_note(db, user, note_id)
    jobs = (
        await db.scalars(
            select(NoteJob)
            .where(
                NoteJob.note_id == note_id,
                NoteJob.user_id == user.id,
                NoteJob.kind != "cleanup",
            )
            .order_by(NoteJob.created_at.desc(), NoteJob.id.desc())
            .limit(10)
        )
    ).all()
    active = next((job for job in jobs if job.status in {"queued", "running"}), None)
    job = active or (jobs[0] if jobs else None)
    return {
        **note_dto(note),
        "progress": job.progress if job else {},
        "job_id": str(job.id) if job else None,
    }


@notes_router.post("/{note_id}/generation/apply")
async def apply_generation(
    note_id: uuid.UUID, payload: ApplyOptions, user: CurrentUser, db: DB
):
    note = await owned_note(db, user, note_id, lock=True)
    if note.generation_status != "ready":
        raise HTTPException(409, "No completed generation is available.")
    result = parsed_json(note.generation_result)
    if not result or not isinstance(result.get("delta"), dict):
        raise HTTPException(409, "No completed generation is available.")
    content = result["delta"]
    if payload.mode == "append":
        current = parsed_json(note.content, EMPTY_DELTA)
        content = {"ops": [*current["ops"], *content["ops"]]}
    content, _ = storage.validate_delta(content, note.id)
    revision = await save_document(db, note, content, payload.revision)
    return {"revision": revision, "content": content}


@notes_router.post("/{note_id}/cancel")
async def cancel(note_id: uuid.UUID, user: CurrentUser, db: DB):
    note = await owned_note(db, user, note_id, lock=True)
    await db.execute(
        update(NoteJob)
        .where(
            NoteJob.note_id == note.id,
            NoteJob.user_id == user.id,
            NoteJob.kind != "cleanup",
            NoteJob.status.in_(["queued", "running"]),
        )
        .values(
            status="canceled",
            lease_token=None,
            lease_until=None,
            progress={"message": "Canceled"},
        )
    )
    if note.generation_status in {"queued", "generating"}:
        note.generation_status, note.generation_error = "canceled", None
    if note.source_status in {"queued", "extracting"}:
        note.source_status, note.source_error = (
            "failed",
            "Source extraction was canceled. You can retry it.",
        )
    await db.commit()
    return {"canceled": True}


@notes_router.post("/{note_id}/retry-source", status_code=202)
async def retry_source(
    note_id: uuid.UUID,
    user: CurrentUser,
    db: DB,
    payload: RetrySourceOptions | None = None,
):
    note = await owned_note(db, user, note_id, lock=True)
    if note.type == NoteType.MANUAL or note.source_status != "failed":
        raise HTTPException(409, "Only failed source extraction can be retried.")
    if note.type == NoteType.PDF and not (note.source_meta or {}).get("asset_id"):
        raise HTTPException(
            409, "The original PDF is unavailable. Please upload it as a new note."
        )
    language = (payload.language if payload else None) or (note.source_meta or {}).get(
        "language", "en"
    )
    if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", language):
        raise HTTPException(
            400, "Choose a valid caption language code, such as en or pt-BR."
        )
    job = queue_source(db, note, language)
    await db.flush()
    await db.commit()
    return {"job_id": str(job.id), "source_status": "queued"}


@notes_router.post("/{note_id}/chat")
async def chat(note_id: uuid.UUID, payload: ChatOptions, user: CurrentUser, db: DB):
    note = await owned_note(db, user, note_id)
    require_ai(user)
    if not payload.question.strip():
        raise HTTPException(400, "Enter a question.")
    passages = note.source_passages or []
    if note.type == NoteType.MANUAL:
        delta = parsed_json(note.content, EMPTY_DELTA)
        text = "".join(
            op["insert"]
            for op in delta.get("ops", [])
            if isinstance(op.get("insert"), str)
        ).strip()
        passages = (
            [
                {
                    "id": "manual-1",
                    "text": text,
                    "page_number": None,
                    "start_seconds": None,
                    "end_seconds": None,
                }
            ]
            if text
            else []
        )
    elif note.source_status != "ready":
        raise HTTPException(409, "Wait for source extraction before chatting.")
    if not passages:
        raise HTTPException(409, "This note has no source text yet.")
    history = []
    for turn in payload.history:
        if (
            set(turn) - {"role", "content"}
            or turn.get("role") not in {"user", "assistant"}
            or not isinstance(turn.get("content"), str)
            or len(turn["content"]) > 8000
        ):
            raise HTTPException(400, "Invalid chat history.")
        history.append(turn)
    await db.commit()
    from app.services.notes_generation import GenerationError, answer_source_question

    try:
        async with asyncio.timeout(180):
            result = await answer_source_question(
                passages, payload.question.strip(), history=history
            )
        return {"answer": result["answer"], "citations": result["citations"]}
    except GenerationError as exc:
        raise HTTPException(503, str(exc)) from exc
    except Exception as exc:
        logger.warning("Notes chat failed: {}", type(exc).__name__)
        raise HTTPException(
            503,
            "The assistant is unavailable. Your notes and source are safe; please retry.",
        ) from exc

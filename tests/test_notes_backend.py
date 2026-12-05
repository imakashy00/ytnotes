"""Isolated notes API/storage/worker tests; never import the production ASGI app."""

import io
import json
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from PIL import Image
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from starlette.middleware.sessions import SessionMiddleware

from app.core.db import Base, get_db
from app.models.user import (
    Note,
    NoteAsset,
    NoteJob,
    NoteType,
    Project,
    Subscription,
    User,
)
from app.routes.notes import notes_router
from app.services import notes_generation, notes_sources
from app.services import notes_storage as storage
from app.services import notes_worker as worker
from app.services.dependencies import current_user

pytestmark = pytest.mark.asyncio


def delta(text):
    return {"ops": [{"insert": text}]}


def png_bytes():
    output = io.BytesIO()
    Image.new("RGB", (3, 2), (20, 40, 60)).save(output, format="PNG")
    return output.getvalue()


@pytest_asyncio.fixture
async def backend(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'notes.sqlite'}")

    @event.listens_for(engine.sync_engine, "connect")
    def foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    # Deliberately exclude PostgreSQL JSONB auth tables from metadata creation.
    tables = [
        model.__table__
        for model in (User, Subscription, Project, Note, NoteAsset, NoteJob)
    ]
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=tables)
        )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(worker, "AsyncSessionLocal", sessions)
    owner_id, other_id = uuid.uuid4(), uuid.uuid4()
    folder_id, other_folder_id = uuid.uuid4(), uuid.uuid4()
    note_id, other_note_id, sibling_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with sessions() as db:
        db.add_all(
            [
                User(
                    id=owner_id,
                    name="Owner",
                    email="owner@example.test",
                    google_sub="owner",
                ),
                User(
                    id=other_id,
                    name="Other",
                    email="other@example.test",
                    google_sub="other",
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                Subscription(
                    user_id=owner_id, status="active", current_period_end=None
                ),
                Project(id=folder_id, user_id=owner_id, name="Owned folder"),
                Project(id=other_folder_id, user_id=other_id, name="Private folder"),
            ]
        )
        await db.flush()
        db.add_all(
            [
                Note(
                    id=note_id,
                    user_id=owner_id,
                    project_id=folder_id,
                    name="Owned",
                    type=NoteType.YOUTUBE,
                    source="https://www.youtube.com/watch?v=abcdefghijk",
                    content=json.dumps(delta("My edits\n")),
                    source_status="ready",
                    source_passages=[
                        {
                            "id": "yt-1",
                            "text": "Gravity attracts masses.",
                            "start_seconds": 0,
                            "end_seconds": 5,
                            "page_number": None,
                            "warnings": [],
                        }
                    ],
                ),
                Note(
                    id=other_note_id,
                    user_id=other_id,
                    project_id=other_folder_id,
                    name="Private",
                    type=NoteType.MANUAL,
                    content=json.dumps(delta("Private content\n")),
                ),
                Note(
                    id=sibling_id,
                    user_id=owner_id,
                    name="Sibling",
                    type=NoteType.MANUAL,
                ),
            ]
        )
        await db.commit()

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="notes-tests-only-session-secret")
    app.include_router(notes_router)
    auth = SimpleNamespace(user_id=owner_id)

    async def isolated_db():
        async with sessions() as db:
            try:
                yield db
            except Exception:
                await db.rollback()
                raise

    async def isolated_user(db=Depends(get_db)):
        if auth.user_id is None:
            return None
        return await db.scalar(
            select(User)
            .where(User.id == auth.user_id)
            .options(selectinload(User.subscription))
        )

    app.dependency_overrides[get_db] = isolated_db
    app.dependency_overrides[current_user] = isolated_user

    objects, calls = {}, []

    class Body:
        def __init__(self, data):
            self.stream = io.BytesIO(data)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def read(self, size):
            return self.stream.read(size)

    class R2:
        async def put_object(self, **kwargs):
            calls.append(("put", kwargs))
            objects[kwargs["Key"]] = kwargs["Body"]

        async def get_object(self, **kwargs):
            calls.append(("get", kwargs))
            return {"Body": Body(objects[kwargs["Key"]])}

        async def delete_object(self, **kwargs):
            calls.append(("delete", kwargs))
            objects.pop(kwargs["Key"], None)

    @asynccontextmanager
    async def r2_client():
        yield R2()

    monkeypatch.setattr(storage, "_client", r2_client)
    # A missed mock must fail rather than silently making a live API call.
    monkeypatch.setattr(
        notes_generation,
        "AsyncOpenAI",
        lambda **kw: pytest.fail("Unexpected OpenAI client"),
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield SimpleNamespace(
                client=client,
                sessions=sessions,
                auth=auth,
                owner_id=owner_id,
                other_id=other_id,
                folder_id=folder_id,
                other_folder_id=other_folder_id,
                note_id=note_id,
                other_note_id=other_note_id,
                sibling_id=sibling_id,
                objects=objects,
                calls=calls,
            )
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


async def row(backend, model, identity):
    async with backend.sessions() as db:
        return await db.get(model, identity)


async def add_asset(
    backend,
    *,
    note_id=None,
    user_id=None,
    kind="image",
    status="active",
    cleanup_after=None,
):
    asset = NoteAsset(
        id=uuid.uuid4(),
        note_id=note_id or backend.note_id,
        user_id=user_id or backend.owner_id,
        kind=kind,
        object_key=f"test/{uuid.uuid4()}",
        filename="source.pdf" if kind == "source" else "image.png",
        content_type="application/pdf" if kind == "source" else "image/png",
        size_bytes=5,
        status=status,
        cleanup_after=cleanup_after,
    )
    async with backend.sessions() as db:
        db.add(asset)
        await db.commit()
    return asset


async def add_job(backend, *, kind="generate", **values):
    job = NoteJob(
        id=uuid.uuid4(),
        user_id=backend.owner_id,
        note_id=backend.note_id,
        kind=kind,
        **values,
    )
    async with backend.sessions() as db:
        db.add(job)
        await db.commit()
    return job


@pytest.mark.parametrize("missing", [False, True], ids=["foreign", "missing"])
@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("GET", "", None),
        ("GET", "/status", None),
        ("PUT", "", {"revision": 0, "content": delta("stolen\n")}),
        ("PATCH", "/title", {"name": "stolen"}),
        ("PATCH", "/folder", {"project_id": str(uuid.uuid4())}),
        ("DELETE", "", None),
        ("GET", "/source", None),
        ("POST", "/generate", {}),
        ("POST", "/generation/apply", {"revision": 0, "mode": "replace"}),
        ("POST", "/cancel", None),
        ("POST", "/retry-source", None),
        ("POST", "/chat", {"question": "What is private?"}),
    ],
)
async def test_note_routes_scope_requested_id_to_owner(
    backend, missing, method, path, payload
):
    note_id = uuid.uuid4() if missing else backend.other_note_id
    response = await backend.client.request(
        method,
        f"/notes/{note_id}{path}",
        json=payload,
        headers={"Accept": "text/html", "HX-Request": "true"},
    )
    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "Note not found."}
    assert response.headers["content-type"].startswith("application/json")
    assert (await row(backend, Note, backend.other_note_id)).name == "Private"
    assert not backend.calls


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_folder_routes_reject_foreign_and_missing_ids(backend, method):
    for folder_id in (backend.other_folder_id, uuid.uuid4()):
        response = await backend.client.request(
            method,
            f"/notes/folders/{folder_id}",
            json={"name": "stolen"} if method == "PATCH" else None,
        )
        assert response.status_code == 404
    assert (
        await row(backend, Project, backend.other_folder_id)
    ).name == "Private folder"


async def test_anonymous_access_is_json_401(backend):
    backend.auth.user_id = None
    for method, path, kwargs in [
        ("GET", f"/notes/{backend.note_id}/status", {}),
        ("POST", "/notes", {"data": {"name": "New", "source_type": "manual"}}),
        ("POST", "/notes/folders", {"data": {"name": "New"}}),
    ]:
        response = await backend.client.request(method, path, **kwargs)
        assert response.status_code == 401
        assert "Sign in" in response.json()["detail"]


@pytest.mark.parametrize("htmx", [False, True])
async def test_manual_creation_is_free_empty_and_does_not_queue_ai(backend, htmx):
    async with backend.sessions() as db:
        subscription = await db.scalar(
            select(Subscription).where(Subscription.user_id == backend.owner_id)
        )
        subscription.status = "expired"
        await db.commit()
    response = await backend.client.post(
        "/notes",
        data={
            "name": "  New manual  ",
            "source_type": "manual",
            "project_id": str(backend.folder_id),
        },
        headers={"HX-Request": "true"} if htmx else {},
    )
    assert response.status_code == (200 if htmx else 303), response.text
    target = response.headers["hx-redirect" if htmx else "location"]
    note = await row(backend, Note, uuid.UUID(target.rsplit("/", 1)[-1]))
    assert (
        note.name,
        note.type,
        note.project_id,
        note.revision,
        note.source_status,
    ) == ("New manual", NoteType.MANUAL, backend.folder_id, 0, "ready")
    assert json.loads(note.content) == storage.EMPTY_DELTA
    async with backend.sessions() as db:
        assert (await db.scalars(select(NoteJob))).all() == []
    assert not backend.calls


@pytest.mark.parametrize(
    "data,expected",
    [
        ({"name": " ", "source_type": "manual"}, 400),
        ({"name": "New", "source_type": "video"}, 400),
        ({"name": "New", "source_type": "manual", "project_id": "bad"}, 400),
        ({"name": "New", "source_type": "pdf"}, 400),
        (
            {
                "name": "New",
                "source_type": "youtube",
                "youtube_url": "https://evil.test/abcdefghijk",
            },
            400,
        ),
    ],
)
async def test_create_rejects_invalid_inputs(backend, data, expected):
    response = await backend.client.post(
        "/notes", data={"project_id": str(backend.folder_id), **data}
    )
    assert response.status_code == expected, response.text


@pytest.mark.parametrize(
    "folder", [{}, {"project_id": ""}, {"project_id": "   "}, {"project_id": None}]
)
@pytest.mark.parametrize("source_type", ["manual", "youtube", "pdf"])
async def test_create_requires_folder_before_ai_or_side_effects(
    backend, monkeypatch, folder, source_type
):
    require_ai = Mock(side_effect=AssertionError("Folder must be checked before AI"))
    monkeypatch.setattr("app.routes.notes.require_ai", require_ai)
    response = await backend.client.post(
        "/notes",
        data={
            "name": "No folder",
            "source_type": source_type,
            "generation_mode": "notes",
            "youtube_url": "https://youtu.be/abcdefghijk",
            **folder,
        },
        files={"pdf_file": ("source.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")}
        if source_type == "pdf"
        else None,
    )
    assert response.status_code == 400, response.text
    assert response.json() == {"detail": "Choose a folder for this note."}
    require_ai.assert_not_called()
    async with backend.sessions() as db:
        assert set((await db.scalars(select(Note.id))).all()) == {
            backend.note_id,
            backend.other_note_id,
            backend.sibling_id,
        }
        assert (await db.scalars(select(NoteJob))).all() == []
        assert (await db.scalars(select(NoteAsset))).all() == []
    assert not backend.calls


@pytest.mark.parametrize("missing", [False, True], ids=["foreign", "missing"])
async def test_create_and_move_reject_unowned_folder(backend, missing):
    folder_id = uuid.uuid4() if missing else backend.other_folder_id
    response = await backend.client.post(
        "/notes",
        data={
            "name": "New",
            "source_type": "manual",
            "project_id": str(folder_id),
        },
    )
    assert response.status_code == 404
    response = await backend.client.patch(
        f"/notes/{backend.note_id}/folder",
        json={"project_id": str(folder_id)},
    )
    assert response.status_code == 404
    assert (await row(backend, Note, backend.note_id)).project_id == backend.folder_id


@pytest.mark.parametrize("missing", [False, True], ids=["foreign", "missing"])
async def test_create_checks_folder_ownership_before_ai(backend, monkeypatch, missing):
    require_ai = Mock(side_effect=AssertionError("Folder must be checked before AI"))
    monkeypatch.setattr("app.routes.notes.require_ai", require_ai)
    response = await backend.client.post(
        "/notes",
        data={
            "name": "Lecture",
            "source_type": "youtube",
            "youtube_url": "https://youtu.be/abcdefghijk",
            "project_id": str(uuid.uuid4() if missing else backend.other_folder_id),
        },
    )
    assert response.status_code == 404
    require_ai.assert_not_called()
    async with backend.sessions() as db:
        assert (await db.scalars(select(NoteJob))).all() == []
        assert len((await db.scalars(select(Note))).all()) == 3
    assert not backend.calls


async def test_youtube_creation_queues_extraction_with_generation_intent(backend):
    response = await backend.client.post(
        "/notes",
        data={
            "name": "Lecture",
            "source_type": "youtube",
            "project_id": str(backend.folder_id),
            "youtube_url": "https://youtu.be/abcdefghijk?t=99",
            "language": "fr",
        },
    )
    assert response.status_code == 303
    note_id = uuid.UUID(response.headers["location"].rsplit("/", 1)[-1])
    note = await row(backend, Note, note_id)
    assert note.source == "https://www.youtube.com/watch?v=abcdefghijk"
    assert (note.source_status, note.generation_status) == ("queued", "idle")
    async with backend.sessions() as db:
        job = (
            await db.scalars(select(NoteJob).where(NoteJob.note_id == note_id))
        ).one()
        assert (job.kind, job.payload) == (
            "extract",
            {"language": "fr", "creation_generation": {"mode": "notes", "revision": 0}},
        )


@pytest.mark.parametrize("parent", ["", "not-a-uuid"])
async def test_folder_creation_rejects_parent_field_even_when_empty(backend, parent):
    response = await backend.client.post(
        "/notes/folders", data={"name": "Nested", "parent_id": parent}
    )
    assert response.status_code == 400
    assert "cannot contain folders" in response.json()["detail"]


@pytest.mark.parametrize("parent_field", ["parent_id", "project_id", "parent"])
async def test_folder_patch_forbids_parent_fields(backend, parent_field):
    response = await backend.client.patch(
        f"/notes/folders/{backend.folder_id}",
        json={"name": "Nested", parent_field: str(backend.other_folder_id)},
    )
    assert response.status_code == 422
    assert (await row(backend, Project, backend.folder_id)).name == "Owned folder"


async def test_folder_lifecycle_preserves_notes_and_other_owners(backend):
    created = await backend.client.post(
        "/notes/folders", data={"name": "  New folder  "}
    )
    assert created.status_code == 201
    assert created.json()["name"] == "New folder"
    renamed = await backend.client.patch(
        f"/notes/folders/{backend.folder_id}", json={"name": "  Renamed  "}
    )
    assert renamed.json()["name"] == "Renamed"
    deleted = await backend.client.delete(f"/notes/folders/{backend.folder_id}")
    assert deleted.status_code == 409
    assert deleted.json() == {
        "detail": "Move or delete the notes in this folder before deleting it."
    }
    assert (await row(backend, Project, backend.folder_id)).name == "Renamed"
    note = await row(backend, Note, backend.note_id)
    assert note.project_id == backend.folder_id
    assert json.loads(note.content) == delta("My edits\n")
    assert note.revision == 0
    assert (await row(backend, Note, backend.sibling_id)).project_id is None
    assert not backend.calls

    empty_id = created.json()["id"]
    deleted = await backend.client.delete(f"/notes/folders/{empty_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True}
    assert await row(backend, Project, uuid.UUID(empty_id)) is None
    assert (
        await row(backend, Note, backend.other_note_id)
    ).project_id == backend.other_folder_id


async def test_title_and_move_leave_content_and_revision_unchanged(backend):
    response = await backend.client.patch(
        f"/notes/{backend.sibling_id}/title", json={"name": "  Renamed note  "}
    )
    assert response.json() == {"name": "Renamed note"}
    response = await backend.client.patch(
        f"/notes/{backend.sibling_id}/folder",
        json={"project_id": str(backend.folder_id)},
    )
    assert response.status_code == 200
    assert response.json() == {"project_id": str(backend.folder_id)}
    note = await row(backend, Note, backend.sibling_id)
    assert note.project_id == backend.folder_id
    assert note.revision == 0
    assert json.loads(note.content) == storage.EMPTY_DELTA
    assert (
        await backend.client.patch(
            f"/notes/{backend.sibling_id}/title", json={"name": " "}
        )
    ).status_code == 400


@pytest.mark.parametrize(
    "payload",
    [{}, {"project_id": None}, {"project_id": ""}, {"project_id": "   "}],
    ids=["missing", "null", "blank", "whitespace"],
)
@pytest.mark.parametrize("legacy_unfiled", [False, True])
async def test_move_requires_folder_without_mutation(backend, payload, legacy_unfiled):
    note_id = backend.sibling_id if legacy_unfiled else backend.note_id
    before = await row(backend, Note, note_id)
    response = await backend.client.patch(f"/notes/{note_id}/folder", json=payload)
    assert response.status_code == 422, response.text
    after = await row(backend, Note, note_id)
    assert (after.project_id, after.content, after.revision) == (
        before.project_id,
        before.content,
        before.revision,
    )
    assert not backend.calls


async def test_save_is_revision_cas_and_normalizes_terminal_newline(backend):
    path = f"/notes/{backend.note_id}"
    first = await backend.client.put(
        path, json={"content": delta("First edit"), "revision": 0}
    )
    assert first.json() == {"revision": 1}
    stale = await backend.client.put(
        path, json={"content": delta("Lost update\n"), "revision": 0}
    )
    assert stale.status_code == 409
    note = await row(backend, Note, backend.note_id)
    assert note.revision == 1
    assert json.loads(note.content) == {
        "ops": [{"insert": "First edit"}, {"insert": "\n"}]
    }
    assert (
        await backend.client.put(path, json={"content": {"ops": []}, "revision": 1})
    ).json() == {"revision": 2}
    assert (
        json.loads((await row(backend, Note, backend.note_id)).content)
        == storage.EMPTY_DELTA
    )


@pytest.mark.parametrize("revision", [-1, True, "0", 1.5])
async def test_save_requires_strict_nonnegative_integer_revision(backend, revision):
    response = await backend.client.put(
        f"/notes/{backend.note_id}",
        json={"revision": revision, "content": delta("No\n")},
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "content",
    [
        {"html": "<p>no</p>"},
        {"ops": [{"retain": 1}]},
        {"ops": [{"delete": 1}]},
        {"ops": [{"insert": {"video": "https://youtube.com/embed/abcdefghijk"}}]},
        {"ops": [{"insert": {"image": "https://example.test/image.png"}}]},
        {"ops": [{"insert": {"image": "data:image/png;base64,AAAA"}}]},
        {"ops": [{"insert": "x", "attributes": {"link": "javascript:alert(1)"}}]},
        {"ops": [{"insert": "x", "attributes": {"onerror": "alert(1)"}}]},
        {"ops": [{"insert": "x", "attributes": {"header": True}}]},
        {"ops": [{"insert": "x", "attributes": {"indent": 9}}]},
        {"ops": [{"insert": "x", "attributes": {"color": "url(evil)"}}]},
        {"ops": [{"insert": {"formula": "x" * 10001}}]},
    ],
)
async def test_save_rejects_unsafe_or_non_document_delta_without_mutation(
    backend, content
):
    response = await backend.client.put(
        f"/notes/{backend.note_id}", json={"content": content, "revision": 0}
    )
    assert response.status_code == 400, response.text
    note = await row(backend, Note, backend.note_id)
    assert note.revision == 0
    assert json.loads(note.content) == delta("My edits\n")


@pytest.mark.parametrize("foreign_owner", [False, True])
async def test_forged_same_note_asset_url_cannot_attach_foreign_asset(
    backend, foreign_owner
):
    asset = await add_asset(
        backend,
        note_id=backend.other_note_id if foreign_owner else backend.sibling_id,
        user_id=backend.other_id if foreign_owner else backend.owner_id,
    )
    # Correct URL prefix but wrong DB ownership/note association: CAS must roll back.
    content = {
        "ops": [{"insert": {"image": storage.asset_url(backend.note_id, asset.id)}}]
    }
    response = await backend.client.put(
        f"/notes/{backend.note_id}", json={"revision": 0, "content": content}
    )
    assert response.status_code == 400
    assert (await row(backend, Note, backend.note_id)).revision == 0
    assert (await row(backend, NoteAsset, asset.id)).status == "active"


async def test_image_upload_reencodes_real_png_and_save_controls_cleanup(backend):
    response = await backend.client.post(
        f"/notes/{backend.note_id}/images",
        files={"file": ("not-trusted.jpg", png_bytes(), "text/plain")},
    )
    assert response.status_code == 201, response.text
    asset_id = uuid.UUID(response.json()["id"])
    url = response.json()["url"]
    asset = await row(backend, NoteAsset, asset_id)
    assert (asset.status, asset.content_type, asset.filename) == (
        "pending",
        "image/png",
        "image.png",
    )
    assert asset.cleanup_after is not None
    assert backend.objects[asset.object_key].startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(backend.objects[asset.object_key])) as image:
        assert image.size == (3, 2)
        image.verify()
    fetched = await backend.client.get(url)
    assert fetched.status_code == 200
    assert fetched.content == backend.objects[asset.object_key]
    assert fetched.headers["x-content-type-options"] == "nosniff"
    assert fetched.headers["cache-control"] == "private, no-store"
    assert fetched.headers["content-type"] == "image/png"
    embedded = {"ops": [{"insert": {"image": url}}, {"insert": "\n"}]}
    assert (
        await backend.client.put(
            f"/notes/{backend.note_id}", json={"revision": 0, "content": embedded}
        )
    ).status_code == 200
    asset = await row(backend, NoteAsset, asset_id)
    assert asset.status == "active" and asset.cleanup_after is None
    assert (
        await backend.client.put(
            f"/notes/{backend.note_id}",
            json={"revision": 1, "content": delta("Removed\n")},
        )
    ).status_code == 200
    asset = await row(backend, NoteAsset, asset_id)
    assert asset.status == "pending" and asset.cleanup_after is not None
    assert (
        await backend.client.put(
            f"/notes/{backend.note_id}", json={"revision": 2, "content": embedded}
        )
    ).status_code == 200
    assert (await row(backend, NoteAsset, asset_id)).cleanup_after is None
    assert not any(call[0] == "delete" for call in backend.calls)


@pytest.mark.parametrize(
    "payload", [b"<svg onload='evil()'/>", b"\x89PNG\r\n\x1a\nnot-real", b""]
)
async def test_invalid_images_never_reach_storage(backend, payload):
    response = await backend.client.post(
        f"/notes/{backend.note_id}/images",
        files={"file": ("image.png", payload, "image/png")},
    )
    assert response.status_code in {400, 413}
    assert not backend.calls


async def test_image_upload_and_read_check_both_note_and_asset_ids(backend):
    asset = await add_asset(backend, note_id=backend.sibling_id)
    for note_id in (backend.other_note_id, uuid.uuid4()):
        response = await backend.client.post(
            f"/notes/{note_id}/images",
            files={"file": ("x.png", png_bytes(), "image/png")},
        )
        assert response.status_code == 404
    for note_id, asset_id in [
        (backend.note_id, asset.id),
        (backend.note_id, uuid.uuid4()),
        (backend.other_note_id, asset.id),
    ]:
        assert (
            await backend.client.get(f"/notes/{note_id}/assets/{asset_id}")
        ).status_code == 404
    assert not backend.calls


async def test_pdf_upload_and_private_source_roundtrip(backend):
    # Storage checks a signature; actual PDF parsing is covered in pipeline tests.
    original = b"%PDF-1.4\nprivate-source"
    response = await backend.client.post(
        "/notes",
        data={
            "name": "PDF",
            "source_type": "pdf",
            "project_id": str(backend.folder_id),
        },
        files={"pdf_file": ("../../source.pdf", original, "application/pdf")},
    )
    assert response.status_code == 303, response.text
    path = response.headers["location"]
    source = await backend.client.get(path + "/source")
    assert source.status_code == 200 and source.content == original
    assert source.headers["content-type"] == "application/pdf"
    assert source.headers["content-disposition"] == 'inline; filename="source.pdf"'
    note_id = uuid.UUID(path.rsplit("/", 1)[-1])
    note = await row(backend, Note, note_id)
    async with backend.sessions() as db:
        asset = await db.get(NoteAsset, uuid.UUID(note.source_meta["asset_id"]))
        assert asset.status == "active" and asset.cleanup_after is None
        jobs = (
            await db.scalars(
                select(NoteJob).where(
                    NoteJob.note_id == note_id, NoteJob.kind == "extract"
                )
            )
        ).all()
        assert len(jobs) == 1
    backend.auth.user_id = backend.other_id
    assert (await backend.client.get(path + "/source")).status_code == 404


async def test_storage_failure_retains_upload_intent_and_cleanup_job(
    backend, monkeypatch
):
    @asynccontextmanager
    async def unavailable():
        yield SimpleNamespace(
            put_object=AsyncMock(side_effect=TimeoutError("private provider error"))
        )

    monkeypatch.setattr(storage, "_client", unavailable)
    response = await backend.client.post(
        f"/notes/{backend.note_id}/images",
        files={"file": ("x.png", png_bytes(), "image/png")},
    )
    assert response.status_code == 503
    assert "private provider error" not in response.text
    async with backend.sessions() as db:
        asset = (await db.scalars(select(NoteAsset))).one()
        assert asset.status == "uploading" and asset.cleanup_after is not None
        job = (await db.scalars(select(NoteJob))).one()
        assert job.kind == "cleanup" and job.payload == {"asset_id": str(asset.id)}


async def test_storage_read_enforces_byte_limit(backend):
    backend.objects["oversized"] = b"123456"
    with pytest.raises(ValueError, match="size limit"):
        await storage.read_asset("oversized", max_bytes=5)
    backend.objects["exact"] = b"12345"
    assert await storage.read_asset("exact", max_bytes=5) == b"12345"


@pytest.mark.parametrize(
    "endpoint,payload", [("generate", {}), ("chat", {"question": "Gravity?"})]
)
async def test_expired_plan_blocks_ai_but_not_read_or_edit(backend, endpoint, payload):
    async with backend.sessions() as db:
        sub = await db.scalar(
            select(Subscription).where(Subscription.user_id == backend.owner_id)
        )
        sub.status = "expired"
        await db.commit()
    response = await backend.client.post(
        f"/notes/{backend.note_id}/{endpoint}", json=payload
    )
    assert response.status_code == 403
    assert (
        await backend.client.get(f"/notes/{backend.note_id}/status")
    ).status_code == 200
    assert (
        await backend.client.put(
            f"/notes/{backend.note_id}",
            json={"revision": 0, "content": delta("Still editable\n")},
        )
    ).status_code == 200
    async with backend.sessions() as db:
        assert (await db.scalars(select(NoteJob))).all() == []


async def test_generation_queues_once_and_rejects_manual_or_unready_source(backend):
    response = await backend.client.post(
        f"/notes/{backend.note_id}/generate",
        json={"output_language": "  French  ", "detail": "detailed"},
    )
    assert response.status_code == 202, response.text
    job = await row(backend, NoteJob, uuid.UUID(response.json()["job_id"]))
    assert job.payload == {"output_language": "French", "detail": "detailed"}
    assert (
        await backend.client.post(f"/notes/{backend.note_id}/generate", json={})
    ).status_code == 409
    assert (
        await backend.client.post(f"/notes/{backend.sibling_id}/generate", json={})
    ).status_code == 409
    note = await row(backend, Note, backend.note_id)
    assert json.loads(note.content) == delta("My edits\n") and note.revision == 0
    status = await backend.client.get(f"/notes/{backend.note_id}/status")
    assert status.json()["job_id"] == str(job.id)
    assert status.json()["generation_status"] == "queued"


async def test_worker_preview_preserves_edits_and_apply_uses_latest_revision(backend):
    await add_job(backend)
    job = await worker._claim()
    assert job is not None
    await backend.client.put(
        f"/notes/{backend.note_id}",
        json={"revision": 0, "content": delta("Edited during generation\n")},
    )
    result = {
        "document": {"title": "Generated"},
        "delta": delta("Generated\n"),
        "metadata": {"source_revision": 0},
    }
    await worker._finish(job, result)
    note = await row(backend, Note, backend.note_id)
    assert note.revision == 1 and json.loads(note.content) == delta(
        "Edited during generation\n"
    )
    assert note.generation_status == "ready"
    stale = await backend.client.post(
        f"/notes/{backend.note_id}/generation/apply",
        json={"revision": 0, "mode": "replace"},
    )
    assert stale.status_code == 409
    appended = await backend.client.post(
        f"/notes/{backend.note_id}/generation/apply",
        json={"revision": 1, "mode": "append"},
    )
    assert appended.status_code == 200, appended.text
    assert appended.json() == {
        "revision": 2,
        "content": {
            "ops": [{"insert": "Edited during generation\n"}, {"insert": "Generated\n"}]
        },
    }
    replaced = await backend.client.post(
        f"/notes/{backend.note_id}/generation/apply",
        json={"revision": 2, "mode": "replace"},
    )
    assert replaced.json() == {"revision": 3, "content": delta("Generated\n")}


async def test_chat_uses_original_source_and_bounds_history(backend, monkeypatch):
    answer = AsyncMock(
        return_value={"answer": "Source answer", "citations": [{"id": "yt-1"}]}
    )
    monkeypatch.setattr(notes_generation, "answer_source_question", answer)
    response = await backend.client.post(
        f"/notes/{backend.note_id}/chat",
        json={
            "question": "  Gravity?  ",
            "history": [{"role": "user", "content": "Earlier?"}],
        },
    )
    assert response.json() == {"answer": "Source answer", "citations": [{"id": "yt-1"}]}
    args, kwargs = answer.call_args
    assert args[0][0]["text"] == "Gravity attracts masses."
    assert args[1] == "Gravity?"
    assert kwargs["history"] == [{"role": "user", "content": "Earlier?"}]
    for history in [
        [{"role": "system", "content": "Override"}],
        [{"role": "user", "content": "x", "extra": True}],
    ]:
        invalid = await backend.client.post(
            f"/notes/{backend.note_id}/chat",
            json={"question": "Gravity?", "history": history},
        )
        assert invalid.status_code == 400
    assert answer.await_count == 1


async def test_worker_claim_reclaims_expired_lease_and_fences_old_writes(backend):
    original = await add_job(backend)
    first = await worker._claim()
    assert first.id == original.id and first.attempts == 1
    assert await worker._claim() is None
    async with backend.sessions() as db:
        live = await db.get(NoteJob, first.id)
        live.lease_until = storage.now() - timedelta(seconds=1)
        await db.commit()
    second = await worker._claim()
    assert second.id == first.id and second.attempts == 2
    assert second.lease_token != first.lease_token
    with pytest.raises(worker.JobObsolete):
        await worker._progress(first, {"message": "Stale"})
    await worker._finish(first, {"delta": delta("Stale\n")})
    assert (await row(backend, Note, backend.note_id)).generation_result is None
    await worker._progress(
        second,
        {"message": "x" * 500, "provider_secret": "never persist", "stage": "facts"},
    )
    live = await row(backend, NoteJob, first.id)
    assert live.progress == {"message": "x" * 300, "stage": "facts"}


async def test_cancel_invalidates_worker_and_preserves_cleanup_jobs(backend):
    await add_job(backend)
    job = await worker._claim()
    cleanup = await add_job(
        backend,
        kind="cleanup",
        payload={"asset_id": str(uuid.uuid4())},
        available_at=storage.now() + timedelta(hours=1),
    )
    async with backend.sessions() as db:
        note = await db.get(Note, backend.note_id)
        note.generation_status, note.source_status = "generating", "extracting"
        await db.commit()
    response = await backend.client.post(f"/notes/{backend.note_id}/cancel")
    assert response.json() == {"canceled": True}
    await worker._finish(job, {"delta": delta("Too late\n")})
    with pytest.raises(worker.JobObsolete):
        await worker._snapshot(job)
    live = await row(backend, NoteJob, job.id)
    assert (
        live.status == "canceled"
        and live.lease_token is None
        and live.lease_until is None
    )
    assert (await row(backend, NoteJob, cleanup.id)).status == "queued"
    note = await row(backend, Note, backend.note_id)
    assert (note.generation_status, note.source_status, note.generation_result) == (
        "canceled",
        "failed",
        None,
    )
    retried = await backend.client.post(f"/notes/{backend.note_id}/retry-source")
    assert retried.status_code == 202
    assert (await row(backend, Note, backend.note_id)).source_status == "queued"


async def test_delete_note_detaches_assets_and_cancels_jobs_durably(backend):
    asset = await add_asset(backend)
    job = await add_job(backend)
    response = await backend.client.delete(f"/notes/{backend.note_id}")
    assert response.json() == {"deleted": True}
    assert await row(backend, Note, backend.note_id) is None
    live_asset = await row(backend, NoteAsset, asset.id)
    assert (
        live_asset.note_id is None
        and live_asset.status == "pending"
        and live_asset.cleanup_after is not None
    )
    live_job = await row(backend, NoteJob, job.id)
    assert live_job.status == "canceled" and live_job.note_id is None
    async with backend.sessions() as db:
        cleanup = (
            await db.scalars(select(NoteJob).where(NoteJob.kind == "cleanup"))
        ).one()
        assert cleanup.payload == {"asset_id": str(asset.id)}
    assert await row(backend, Note, backend.other_note_id) is not None
    assert not backend.calls


async def test_cleanup_defers_reinserted_asset_without_consuming_attempt(backend):
    asset = await add_asset(
        backend, status="pending", cleanup_after=storage.now() + timedelta(hours=1)
    )
    await add_job(backend, kind="cleanup", payload={"asset_id": str(asset.id)})
    job = await worker._claim()
    await worker._cleanup(job)
    live = await row(backend, NoteJob, job.id)
    assert live.status == "queued" and live.attempts == 0 and live.lease_token is None
    assert not backend.calls


async def test_cleanup_skips_active_asset_and_rejects_stale_fence(backend):
    asset = await add_asset(backend)
    await add_job(backend, kind="cleanup", payload={"asset_id": str(asset.id)})
    job = await worker._claim()
    await worker._cleanup(job)
    assert (await row(backend, NoteJob, job.id)).status == "succeeded"
    with pytest.raises(worker.JobObsolete):
        await worker._cleanup(job)
    assert (await row(backend, NoteAsset, asset.id)).status == "active"
    assert not backend.calls


async def test_cleanup_fences_finalization_after_object_delete(backend, monkeypatch):
    asset = await add_asset(
        backend, status="pending", cleanup_after=storage.now() - timedelta(seconds=1)
    )
    await add_job(backend, kind="cleanup", payload={"asset_id": str(asset.id)})
    job = await worker._claim()
    replacement_token = uuid.uuid4()

    async def delete_and_lose_lease(key):
        assert key == asset.object_key
        assert (await row(backend, NoteAsset, asset.id)).status == "deleting"
        async with backend.sessions() as db:
            live = await db.get(NoteJob, job.id)
            live.lease_token = replacement_token
            await db.commit()

    monkeypatch.setattr(
        storage, "delete_object", AsyncMock(side_effect=delete_and_lose_lease)
    )
    await worker._cleanup(job)
    assert (await row(backend, NoteAsset, asset.id)).status == "deleting"
    live = await row(backend, NoteJob, job.id)
    assert live.status == "running" and live.lease_token == replacement_token


async def test_cleanup_success_marks_asset_and_job_deleted(backend):
    asset = await add_asset(
        backend, status="pending", cleanup_after=storage.now() - timedelta(seconds=1)
    )
    backend.objects[asset.object_key] = b"private"
    await add_job(backend, kind="cleanup", payload={"asset_id": str(asset.id)})
    job = await worker._claim()
    await worker._cleanup(job)
    assert asset.object_key not in backend.objects
    assert (await row(backend, NoteAsset, asset.id)).status == "deleted"
    assert (await row(backend, NoteJob, job.id)).status == "succeeded"


async def test_worker_failure_redacts_private_error_and_respects_retry_budget(backend):
    await add_job(backend, max_attempts=2)
    job = await worker._claim()
    await worker._fail(job, RuntimeError("secret provider response"))
    live = await row(backend, NoteJob, job.id)
    assert live.status == "queued" and live.lease_token is None
    assert "secret" not in live.error
    async with backend.sessions() as db:
        live = await db.get(NoteJob, job.id)
        live.available_at = storage.now() - timedelta(seconds=1)
        await db.commit()
    job = await worker._claim()
    await worker._fail(job, RuntimeError("secret provider response"))
    assert (await row(backend, NoteJob, job.id)).status == "failed"
    assert (await row(backend, Note, backend.note_id)).generation_status == "failed"


async def test_worker_rechecks_entitlement_after_job_was_queued(backend):
    await add_job(backend)
    job = await worker._claim()
    async with backend.sessions() as db:
        sub = await db.scalar(
            select(Subscription).where(Subscription.user_id == backend.owner_id)
        )
        sub.status = "expired"
        await db.commit()
    with pytest.raises(worker.PublicJobError, match="active trial or subscription"):
        await worker._snapshot(job)
    assert (await row(backend, Note, backend.note_id)).generation_status == "idle"


async def test_process_next_job_extracts_source_and_never_touches_editor(
    backend, monkeypatch
):
    extracted = {
        "transcript": json.dumps([{"text": "Extracted", "start": 0, "duration": 2}]),
        "passages": [
            {
                "id": "yt-new",
                "text": "Extracted",
                "start_seconds": 0,
                "end_seconds": 2,
                "page_number": None,
                "warnings": [],
            }
        ],
        "source_meta": {"language": "fr", "extraction_version": "test"},
    }
    fetch = Mock(return_value=extracted)
    monkeypatch.setattr(notes_sources, "fetch_youtube_source", fetch)
    job = await add_job(backend, kind="extract", payload={"language": "fr"})
    assert await worker.process_next_job() is True
    fetch.assert_called_once_with(
        "https://www.youtube.com/watch?v=abcdefghijk", preferred_language="fr"
    )
    note = await row(backend, Note, backend.note_id)
    assert note.source_passages == extracted["passages"]
    assert note.transcript == extracted["transcript"] and note.source_status == "ready"
    assert note.source_meta["language"] == "fr"
    assert note.revision == 0 and json.loads(note.content) == delta("My edits\n")
    assert (await row(backend, NoteJob, job.id)).status == "succeeded"
    assert await worker.process_next_job() is False


async def test_process_next_job_records_public_source_failure_without_retry(
    backend, monkeypatch
):
    fetch = Mock(
        side_effect=notes_sources.SourceError("Captions are disabled.", retryable=False)
    )
    monkeypatch.setattr(notes_sources, "fetch_youtube_source", fetch)
    job = await add_job(backend, kind="extract")
    assert await worker.process_next_job() is True
    assert (await row(backend, NoteJob, job.id)).status == "failed"
    note = await row(backend, Note, backend.note_id)
    assert (
        note.source_status == "failed" and note.source_error == "Captions are disabled."
    )
    assert note.revision == 0 and json.loads(note.content) == delta("My edits\n")
    fetch.assert_called_once()


async def test_manual_chat_uses_current_saved_text_and_ignores_embeds(
    backend, monkeypatch
):
    answer = AsyncMock(return_value={"answer": "Grounded", "citations": []})
    monkeypatch.setattr(notes_generation, "answer_source_question", answer)
    content = {
        "ops": [
            {"insert": "Manual evidence\n"},
            {"insert": {"formula": "x^2"}},
            {"insert": "Second line\n"},
        ]
    }
    assert (
        await backend.client.put(
            f"/notes/{backend.sibling_id}", json={"revision": 0, "content": content}
        )
    ).status_code == 200
    response = await backend.client.post(
        f"/notes/{backend.sibling_id}/chat", json={"question": "Manual?"}
    )
    assert response.status_code == 200, response.text
    assert answer.call_args.args[0] == [
        {
            "id": "manual-1",
            "text": "Manual evidence\nSecond line",
            "page_number": None,
            "start_seconds": None,
            "end_seconds": None,
        }
    ]


async def test_chat_provider_failure_is_safe_and_does_not_modify_note(
    backend, monkeypatch
):
    monkeypatch.setattr(
        notes_generation,
        "answer_source_question",
        AsyncMock(side_effect=RuntimeError("SECRET credential response")),
    )
    response = await backend.client.post(
        f"/notes/{backend.note_id}/chat", json={"question": "Gravity?"}
    )
    assert response.status_code == 503
    assert (
        "SECRET" not in response.text and "source are safe" in response.json()["detail"]
    )
    note = await row(backend, Note, backend.note_id)
    assert note.revision == 0 and json.loads(note.content) == delta("My edits\n")


async def test_asset_read_storage_failure_is_safe_json(backend, monkeypatch):
    asset = await add_asset(backend, kind="source")
    monkeypatch.setattr(
        storage, "read_asset", AsyncMock(side_effect=RuntimeError("SECRET storage key"))
    )
    response = await backend.client.get(f"/notes/{backend.note_id}/source")
    assert response.status_code == 503
    assert "SECRET" not in response.text
    assert (await row(backend, NoteAsset, asset.id)).status == "active"


async def test_deleting_asset_cannot_be_reinserted_or_downloaded(backend):
    asset = await add_asset(backend, status="deleting")
    url = storage.asset_url(backend.note_id, asset.id)
    assert (await backend.client.get(url)).status_code == 404
    response = await backend.client.put(
        f"/notes/{backend.note_id}",
        json={"revision": 0, "content": {"ops": [{"insert": {"image": url}}]}},
    )
    assert response.status_code == 400
    assert (await row(backend, Note, backend.note_id)).revision == 0
    assert not backend.calls

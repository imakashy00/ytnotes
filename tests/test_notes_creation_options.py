"""Creation chaining tests: isolated SQLite, mocked storage/providers, no live calls."""

import inspect
import json
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import test_notes_backend as backend_helpers
import test_notes_pipeline as pipeline
from sqlalchemy import select
from test_notes_backend import row
from test_notes_pipeline import FakeOpenAI, hierarchical_responder, passage

from app.models.user import Note, NoteJob, Subscription
from app.schemas.study_notes import SummaryDocument
from app.services import notes_generation as generation
from app.services import notes_storage as storage
from app.services import notes_worker as worker

backend = backend_helpers.backend


@pytest.fixture
def summary_config(monkeypatch):
    return inspect.unwrap(pipeline.isolated_config_and_network)(monkeypatch)


@pytest.fixture
def tokens(summary_config):
    return inspect.unwrap(pipeline.tokens)()


def summary():
    return {
        "kind": "summary",
        "title": "Gravity summary",
        "overview": {"text": "Gravity attracts masses.", "references": ["pdf-1"]},
        "takeaways": [{"text": "Masses attract.", "references": ["pdf-1"]}],
        "warnings": [],
    }


async def create(backend, source_type="youtube", mode=None):
    data = {
        "name": "New source",
        "source_type": source_type,
        "project_id": str(backend.folder_id),
    }
    if mode is not None:
        data["generation_mode"] = mode
    files = None
    if source_type == "youtube":
        data["youtube_url"] = "https://youtu.be/abcdefghijk"
    elif source_type == "pdf":
        files = {"pdf_file": ("source.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")}
    response = await backend.client.post("/notes", data=data, files=files)
    assert response.status_code == 303, response.text
    return uuid.UUID(response.headers["location"].rsplit("/", 1)[-1])


async def jobs(backend, note_id, kind):
    async with backend.sessions() as db:
        return list(
            (
                await db.scalars(
                    select(NoteJob).where(
                        NoteJob.note_id == note_id, NoteJob.kind == kind
                    )
                )
            ).all()
        )


def extracted():
    return {"transcript": "[]", "passages": [passage()], "source_meta": {}}


async def claim() -> NoteJob:
    job = await worker._claim()
    assert job is not None
    return job


async def finish_extraction(backend, note_id):
    job = await claim()
    assert job.kind == "extract" and job.note_id == note_id
    await worker._snapshot(job)
    await worker._finish(job, extracted())
    return job


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_type,mode,expected",
    [
        ("youtube", None, "notes"),
        ("youtube", "none", "notes"),
        ("pdf", None, "none"),
        ("pdf", "none", "none"),
        ("pdf", "summary", "summary"),
        ("pdf", "notes", "notes"),
        ("manual", "notes", "none"),
    ],
)
async def test_creation_options_persist_and_chain(backend, source_type, mode, expected):
    note_id = await create(backend, source_type, mode)
    note = await row(backend, Note, note_id)
    assert json.loads(note.content) == storage.EMPTY_DELTA and note.revision == 0
    assert note.source_meta["creation_generation"] == {"mode": expected, "revision": 0}
    if source_type == "manual":
        assert not await jobs(backend, note_id, "extract")
        assert not await jobs(backend, note_id, "generate")
        return
    extraction = (await jobs(backend, note_id, "extract"))[0]
    if expected != "none":
        assert extraction.payload["creation_generation"] == {
            "mode": expected,
            "revision": 0,
        }
    claimed = await finish_extraction(backend, note_id)
    # Repeated completion after a lease/ack loss cannot enqueue another successor.
    await worker._finish(claimed, extracted())
    successors = await jobs(backend, note_id, "generate")
    assert len(successors) == (expected != "none")
    if successors:
        assert successors[0].payload["generation_mode"] == expected
        assert successors[0].payload["auto_apply_revision"] == 0
        assert successors[0].id == uuid.uuid5(note_id, "creation-generation")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_type,mode,status",
    [
        ("youtube", "notes", 403),
        ("pdf", "summary", 403),
        ("pdf", "notes", 403),
        ("pdf", "none", 303),
        ("manual", "none", 303),
    ],
)
async def test_creation_entitlements(backend, source_type, mode, status):
    async with backend.sessions() as db:
        subscription = await db.scalar(
            select(Subscription).where(Subscription.user_id == backend.owner_id)
        )
        subscription.status = "expired"
        await db.commit()
    response = await backend.client.post(
        "/notes",
        data={
            "name": "Source",
            "source_type": source_type,
            "project_id": str(backend.folder_id),
            "generation_mode": mode,
            "youtube_url": "https://youtu.be/abcdefghijk",
        },
        files={"pdf_file": ("source.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")}
        if source_type == "pdf"
        else None,
    )
    assert response.status_code == status, response.text


@pytest.mark.asyncio
async def test_invalid_mode_and_cross_owner_folder_rejected(backend):
    response = await backend.client.post(
        "/notes",
        data={
            "name": "Bad",
            "source_type": "manual",
            "generation_mode": "invalid",
            "project_id": str(backend.folder_id),
        },
    )
    assert response.status_code == 422
    response = await backend.client.post(
        "/notes",
        data={
            "name": "Bad",
            "source_type": "manual",
            "project_id": str(backend.other_folder_id),
        },
    )
    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edit", ["untouched", "saved", "saved_blank", "nonblank_revision_zero"]
)
async def test_auto_apply_only_original_blank_and_preview_always_retained(
    backend, edit
):
    note_id = await create(backend)
    await finish_extraction(backend, note_id)
    job = await claim()
    await worker._snapshot(job)
    if edit in {"saved", "saved_blank"}:
        response = await backend.client.put(
            f"/notes/{note_id}",
            json={
                "content": {"ops": [{"insert": "My draft\n"}]},
                "revision": 0,
            },
        )
        assert response.status_code == 200
        if edit == "saved_blank":
            assert (
                await backend.client.put(
                    f"/notes/{note_id}",
                    json={
                        "content": storage.EMPTY_DELTA,
                        "revision": 1,
                    },
                )
            ).status_code == 200
    elif edit == "nonblank_revision_zero":
        async with backend.sessions() as db:
            note = await db.get(Note, note_id)
            note.content = json.dumps({"ops": [{"insert": "Imported\n"}]})
            await db.commit()
    before = await row(backend, Note, note_id)
    result = {
        "document": {},
        "delta": {"ops": [{"insert": "Generated\n"}]},
        "metadata": {},
    }
    await worker._finish(job, result)
    await worker._finish(job, result)
    note = await row(backend, Note, note_id)
    preview = json.loads(note.generation_result)
    assert note.generation_status == "ready"
    assert preview["metadata"]["auto_applied"] == (edit == "untouched")
    assert preview["metadata"]["job_id"] == str(job.id)
    if edit == "untouched":
        assert note.revision == 1 and json.loads(note.content) == result["delta"]
        assert preview["metadata"]["applied_revision"] == 1
        assert (
            await backend.client.put(
                f"/notes/{note_id}",
                json={
                    "content": storage.EMPTY_DELTA,
                    "revision": 0,
                },
            )
        ).status_code == 409
    else:
        assert (note.content, note.revision) == (before.content, before.revision)
        assert preview["metadata"]["applied_revision"] is None
        applied = await backend.client.post(
            f"/notes/{note_id}/generation/apply",
            json={
                "revision": note.revision,
                "mode": "replace",
            },
        )
        assert applied.status_code == 200
        assert applied.json()["content"] == result["delta"]
    status = (await backend.client.get(f"/notes/{note_id}/status")).json()
    assert status["generation_mode"] == "notes"
    assert status["content"] == result["delta"]


@pytest.mark.asyncio
async def test_pdf_recovery_and_source_retry_preserve_intent(backend):
    note_id = await create(backend, "pdf", "summary")
    # Simulate the post-upload/pre-enqueue crash window, with intent only on note.
    async with backend.sessions() as db:
        extraction = (
            await db.scalars(
                select(NoteJob).where(
                    NoteJob.note_id == note_id, NoteJob.kind == "extract"
                )
            )
        ).one()
        await db.delete(extraction)
        await db.commit()
    await worker._maintenance()
    job = await claim()
    assert job.payload["creation_generation"]["mode"] == "summary"
    await worker._fail(job, worker.PublicJobError("Extraction failed"))
    response = await backend.client.post(f"/notes/{note_id}/retry-source")
    assert response.status_code == 202
    claimed = await finish_extraction(backend, note_id)
    assert claimed.payload["creation_generation"]["revision"] == 0
    assert len(await jobs(backend, note_id, "generate")) == 1


@pytest.mark.asyncio
async def test_generation_retry_keeps_original_revision_and_mode(backend, monkeypatch):
    note_id = await create(backend, "pdf", "summary")
    await finish_extraction(backend, note_id)
    job = await claim()
    snapshot = await worker._snapshot(job)
    generate = AsyncMock(
        return_value={
            "document": {},
            "delta": {"ops": [{"insert": "Summary\n"}]},
            "metadata": {},
        }
    )
    monkeypatch.setattr(generation, "generate_study_notes", generate)
    await worker._generate(job, snapshot)
    assert generate.call_args.kwargs["generation_mode"] == "summary"
    await worker._fail(job, worker.PublicJobError("Try again", retryable=True))
    async with backend.sessions() as db:
        live = await db.get(NoteJob, job.id)
        live.available_at = storage.now() - timedelta(seconds=1)
        await db.commit()
    retry = await claim()
    assert retry.id == job.id and retry.attempts == 2
    assert retry.payload["auto_apply_revision"] == 0
    assert retry.payload["generation_mode"] == "summary"


@pytest.mark.asyncio
async def test_expired_extraction_lease_cannot_chain_late_or_duplicate(backend):
    note_id = await create(backend)
    stale = await claim()
    await worker._snapshot(stale)
    async with backend.sessions() as db:
        live = await db.get(NoteJob, stale.id)
        live.lease_until = storage.now() - timedelta(seconds=1)
        await db.commit()
    recovered = await claim()
    assert recovered.id == stale.id and recovered.lease_token != stale.lease_token
    await worker._finish(stale, extracted())
    assert not await jobs(backend, note_id, "generate")
    await worker._snapshot(recovered)
    await worker._finish(recovered, extracted())
    await worker._finish(recovered, extracted())
    assert len(await jobs(backend, note_id, "generate")) == 1


@pytest.mark.asyncio
async def test_cancel_extraction_prevents_chain_until_explicit_retry(backend):
    note_id = await create(backend)
    stale = await claim()
    await worker._snapshot(stale)
    assert (await backend.client.post(f"/notes/{note_id}/cancel")).status_code == 200
    await worker._finish(stale, extracted())
    assert not await jobs(backend, note_id, "generate")
    assert (
        await backend.client.post(f"/notes/{note_id}/retry-source")
    ).status_code == 202
    await finish_extraction(backend, note_id)
    assert len(await jobs(backend, note_id, "generate")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "notes", "summary"])
async def test_explicit_generation_on_blank_stays_preview_only(
    backend, monkeypatch, mode
):
    note_id = await create(backend, "pdf", "none")
    await finish_extraction(backend, note_id)
    options = {} if mode is None else {"generation_mode": mode}
    response = await backend.client.post(f"/notes/{note_id}/generate", json=options)
    assert response.status_code == 202
    job = await claim()
    expected_mode = mode or "notes"
    assert job.payload.get("generation_mode", "notes") == expected_mode
    assert "auto_apply_revision" not in job.payload
    snapshot = await worker._snapshot(job)
    generate = AsyncMock(
        return_value={
            "document": summary() if mode == "summary" else {},
            "delta": {"ops": [{"insert": "Preview\n"}]},
            "metadata": {"generation_mode": expected_mode},
        }
    )
    monkeypatch.setattr(generation, "generate_study_notes", generate)
    result = await worker._generate(job, snapshot)
    assert generate.call_args.kwargs.get("generation_mode", "notes") == expected_mode
    await worker._finish(job, result)
    note = await row(backend, Note, note_id)
    assert note.revision == 0 and json.loads(note.content) == storage.EMPTY_DELTA
    assert "auto_applied" not in json.loads(note.generation_result)["metadata"]
    status = (await backend.client.get(f"/notes/{note_id}/status")).json()
    assert status["generation_result"]["metadata"]["generation_mode"] == expected_mode
    applied = await backend.client.post(
        f"/notes/{note_id}/generation/apply",
        json={
            "revision": 0,
            "mode": "replace",
        },
    )
    assert applied.status_code == 200 and applied.json()["content"] == result["delta"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"generation_mode": "none"},
        {"generation_mode": "invalid"},
        {"generation_mode": "summary", "auto_apply_revision": 0},
    ],
)
async def test_explicit_generation_rejects_invalid_mode_or_auto_apply(backend, options):
    note_id = await create(backend, "pdf", "none")
    await finish_extraction(backend, note_id)
    response = await backend.client.post(f"/notes/{note_id}/generate", json=options)
    assert response.status_code == 422
    assert not await jobs(backend, note_id, "generate")


@pytest.mark.asyncio
async def test_handoff_reserves_generation_before_explicit_request(backend):
    note_id = await create(backend, "pdf", "notes")
    job = await claim()
    await worker._snapshot(job)
    options = {"generation_mode": "summary"}
    # Before completion, the source is not eligible for explicit generation.
    assert (
        await backend.client.post(
            f"/notes/{note_id}/generate",
            json=options,
        )
    ).status_code == 409
    await worker._finish(job, extracted())
    # Source readiness and the queued generation become visible together.
    response = await backend.client.post(f"/notes/{note_id}/generate", json=options)
    assert response.status_code == 409
    assert "already in progress" in response.json()["detail"]
    assert len(await jobs(backend, note_id, "generate")) == 1


@pytest.mark.asyncio
async def test_worker_rechecks_access_after_extraction(backend):
    note_id = await create(backend)
    await finish_extraction(backend, note_id)
    async with backend.sessions() as db:
        subscription = await db.scalar(
            select(Subscription).where(Subscription.user_id == backend.owner_id)
        )
        subscription.status = "expired"
        await db.commit()
    job = await claim()
    with pytest.raises(worker.PublicJobError, match="subscription"):
        await worker._snapshot(job)


@pytest.mark.asyncio
async def test_direct_summary_has_bounded_schema_and_no_study_sections(tokens):
    client = FakeOpenAI(lambda request: summary())
    result = await generation.generate_study_notes(
        [passage()], generation_mode="summary", client=client
    )
    assert result["document"] == summary() | {
        "warnings": result["document"]["warnings"]
    }
    assert result["metadata"]["generation_mode"] == "summary"
    assert result["metadata"]["schema_version"] == "source-summary-v1"
    assert len(client.requests) == 1
    rendered = json.dumps(result["delta"])
    assert "Active recall" not in rendered and "Gravity summary" in rendered
    assert "sections" not in result["document"]
    storage.validate_delta(result["delta"], uuid.uuid4())
    invalid = summary()
    invalid["takeaways"] *= 6
    with pytest.raises(ValueError):
        SummaryDocument.model_validate(invalid)
    invalid = summary()
    invalid["overview"]["text"] = "x" * 1201
    with pytest.raises(ValueError):
        SummaryDocument.model_validate(invalid)


@pytest.mark.asyncio
async def test_long_summary_processes_all_chunks_before_bounded_recap(
    tokens, summary_config
):
    summary_config.NOTES_DIRECT_TOKENS = 1

    def respond(request):
        schema = request["response_format"].get("json_schema", {}).get("name")
        if schema == "SummaryDocument":
            assert "sections" in json.loads(request["messages"][1]["content"])
            return summary()
        return hierarchical_responder(request)

    result = await generation.generate_study_notes(
        [passage(text="Gravity attracts masses. " * 150)],
        generation_mode="summary",
        client=FakeOpenAI(respond),
    )
    assert result["metadata"]["coverage"]["all_chunks_processed"]
    assert result["metadata"]["coverage"]["chunks_processed"] > 1
    assert result["document"]["kind"] == "summary"
    assert "sections" not in result["document"]


@pytest.mark.asyncio
async def test_summary_rejects_unknown_references_and_preserves_budgets(
    tokens, summary_config
):
    bad = summary()
    bad["overview"]["references"] = ["invented"]
    with pytest.raises(generation.GenerationError, match="unknown source references"):
        await generation.generate_study_notes(
            [passage()],
            generation_mode="summary",
            client=FakeOpenAI(lambda request: bad),
        )
    summary_config.NOTES_MAX_AI_CALLS = 1
    with pytest.raises(generation.GenerationError, match="usage budget"):
        await generation.generate_study_notes(
            [passage()],
            generation_mode="summary",
            client=FakeOpenAI(lambda request: bad),
        )

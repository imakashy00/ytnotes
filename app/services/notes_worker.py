"""Durable, fenced DB jobs; one bounded job per worker loop at a time.

All provider/R2 calls happen after the read transaction has closed. Each claim
gets a unique fencing token and a renewable lease. A recovered/canceled/deleted
job cannot write a late result, even if its old network request completes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta

from loguru import logger
from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import selectinload

from app.core.db import AsyncSessionLocal
from app.models.user import Note, NoteAsset, NoteJob, NoteType, User, YoutubeTranscript
from app.repositories.note import NoteRepository, extraction_payload
from app.services import notes_storage as storage

LEASE_SECONDS = 120
HEARTBEAT_SECONDS = 30
POLL_SECONDS = 1
SOURCE_TIMEOUT_SECONDS = 240
GENERATION_TIMEOUT_SECONDS = 1200


class JobObsolete(Exception):
    """The note, entitlement, or lease no longer permits this operation."""


class PublicJobError(Exception):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def eligible(now):
    return or_(
        and_(NoteJob.status == "queued", NoteJob.available_at <= now),
        and_(
            NoteJob.status == "running",
            or_(NoteJob.lease_until <= now, NoteJob.lease_until.is_(None)),
        ),
    )


async def _maintenance() -> None:
    """Repair crash windows and retain cleanup intent after database cascades."""
    async with AsyncSessionLocal() as db:
        orphaned = (
            await db.scalars(
                select(NoteAsset)
                .where(
                    NoteAsset.note_id.is_(None),
                    NoteAsset.status.notin_(["deleted", "deleting"]),
                    NoteAsset.cleanup_after.is_(None),
                )
                .limit(100)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for asset in orphaned:
            storage.queue_cleanup(db, asset)

        # The PDF is uploaded before extraction is queued. Recover a process
        # death between these commits, without running extraction before upload.
        missing = (
            await db.scalars(
                select(Note)
                .where(
                    Note.source_status == "queued",
                    ~exists().where(
                        NoteJob.note_id == Note.id,
                        NoteJob.kind == "extract",
                        NoteJob.status.in_(["queued", "running"]),
                    ),
                )
                .limit(100)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for note in missing:
            if note.type == NoteType.PDF:
                asset = await db.scalar(
                    select(NoteAsset).where(
                        NoteAsset.note_id == note.id,
                        NoteAsset.kind == "source",
                        NoteAsset.status == "active",
                    )
                )
                if asset is None:
                    created = note.created_at
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=storage.UTC)
                    if storage.now() - created > storage.CLEANUP_GRACE:
                        note.source_status = "failed"
                        note.source_error = "The PDF upload was interrupted. Please upload it as a new note."
                    continue
                note.source_meta = {
                    **(note.source_meta or {}),
                    "asset_id": str(asset.id),
                }
            db.add(
                NoteJob(
                    user_id=note.user_id,
                    note_id=note.id,
                    kind="extract",
                    payload=extraction_payload(
                        note, (note.source_meta or {}).get("language", "en")
                    ),
                )
            )
        await db.commit()


async def _claim() -> NoteJob | None:
    # A conditional UPDATE, not just SELECT FOR UPDATE, makes claims atomic on
    # PostgreSQL and SQLite and prevents two processes claiming the same row.
    for _ in range(5):
        async with AsyncSessionLocal() as db:
            now = storage.now()
            job_id = await db.scalar(
                select(NoteJob.id)
                .where(eligible(now))
                .order_by(NoteJob.available_at, NoteJob.created_at, NoteJob.id)
                .limit(1)
            )
            if job_id is None:
                return None
            token = uuid.uuid4()
            job = (
                await db.scalars(
                    update(NoteJob)
                    .where(NoteJob.id == job_id, eligible(now))
                    .values(
                        status="running",
                        lease_token=token,
                        lease_until=now + timedelta(seconds=LEASE_SECONDS),
                        attempts=NoteJob.attempts + 1,
                    )
                    .returning(NoteJob)
                    .execution_options(synchronize_session=False)
                )
            ).one_or_none()
            await db.commit()
            if job is not None:
                return job
    return None


def fence(job: NoteJob):
    return and_(
        NoteJob.id == job.id,
        NoteJob.status == "running",
        NoteJob.lease_token == job.lease_token,
    )


async def _heartbeat(job: NoteJob, work: asyncio.Task) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            async with AsyncSessionLocal() as db:
                renewed = await db.scalar(
                    update(NoteJob)
                    .where(fence(job))
                    .values(
                        lease_until=storage.now() + timedelta(seconds=LEASE_SECONDS)
                    )
                    .returning(NoteJob.id)
                )
                await db.commit()
            if renewed is None:
                work.cancel()
                return
        except Exception as exc:
            logger.warning("Notes lease renewal failed: {}", type(exc).__name__)
            # Do not continue chargeable work when ownership of the lease is
            # uncertain. Another worker may recover it after expiry.
            work.cancel()
            return


async def _progress(job: NoteJob, *args, **kwargs) -> None:
    value = args[0] if args else kwargs
    if isinstance(value, str):
        value = {"message": value}
    if not isinstance(value, dict):
        value = {"message": "Processing source"}
    # Keep progress JSON small and never store provider/document bodies here.
    progress = {
        key: val
        for key, val in value.items()
        if key
        in {
            "message",
            "stage",
            "current",
            "total",
            "percent",
            "completed",
            "chunks",
            "sections",
        }
        and isinstance(val, (str, int, float, bool, type(None)))
    }
    progress = {k: v[:300] if isinstance(v, str) else v for k, v in progress.items()}
    values = {"progress": progress}
    async with AsyncSessionLocal() as db:
        if "checkpoint" in value:
            checkpoint = value["checkpoint"]
            if not isinstance(checkpoint, dict):
                raise ValueError("Invalid private generation checkpoint")
            encoded = json.dumps(checkpoint, ensure_ascii=False, allow_nan=False)
            if len(encoded.encode()) > 16_000_000:
                raise ValueError("Generation checkpoint exceeds its storage budget")
            # Merge under the lease fence and row lock, never from a stale
            # detached job payload. Evidence is private payload, not progress.
            live = await db.scalar(select(NoteJob).where(fence(job)).with_for_update())
            if live is None:
                raise JobObsolete()
            values["payload"] = {
                **(live.payload or {}),
                "checkpoint": json.loads(encoded),
            }
        changed = await db.scalar(
            update(NoteJob).where(fence(job)).values(**values).returning(NoteJob.id)
        )
        if changed is None:
            raise JobObsolete()
        await db.commit()
    if "payload" in values:
        job.payload = values["payload"]


async def _snapshot(job: NoteJob) -> dict:
    async with AsyncSessionLocal() as db:
        # Lock order matches the routes: note -> job -> assets.
        note = await db.scalar(
            select(Note)
            .where(Note.id == job.note_id, Note.user_id == job.user_id)
            .with_for_update()
        )
        if note is None:
            raise JobObsolete()
        live = await db.scalar(select(NoteJob).where(fence(job)).with_for_update())
        if live is None:
            raise JobObsolete()
        # Claims return the current row, and snapshots refresh it again under
        # the fence so restart/retry cannot use an old in-memory checkpoint.
        job.payload = json.loads(json.dumps(live.payload or {}))
        if job.kind == "generate":
            user = await db.scalar(
                select(User)
                .where(User.id == job.user_id)
                .options(selectinload(User.subscription))
            )
            if user is None or not user.has_access:
                raise PublicJobError(
                    "An active trial or subscription is required for AI generation."
                )
            if note.source_status != "ready" or not note.source_passages:
                raise PublicJobError(
                    "Extract the source successfully before generating notes."
                )
            note.generation_status, note.generation_error = "generating", None
        else:
            note.source_status, note.source_error = "extracting", None
        snapshot = {
            "type": note.type,
            "source": note.source,
            "source_meta": note.source_meta or {},
            "passages": note.source_passages or [],
            "revision": note.revision,
            "payload": json.loads(json.dumps(job.payload)),
        }
        if job.kind == "extract" and note.type == NoteType.PDF:
            asset = await db.scalar(
                select(NoteAsset).where(
                    NoteAsset.note_id == note.id,
                    NoteAsset.user_id == note.user_id,
                    NoteAsset.kind == "source",
                    NoteAsset.status == "active",
                )
            )
            if asset is None:
                raise PublicJobError(
                    "The original PDF is unavailable. Please upload it as a new note."
                )
            snapshot["object_key"] = asset.object_key
            snapshot["filename"] = asset.filename
        await db.commit()
        return snapshot


def _cached_youtube_result(
    text: str, video_id: str, language: str, version: str
) -> dict | None:
    """Old plain transcripts and other languages/versions are cache misses."""
    from app.schemas.study_notes import Passage

    try:
        if len(text.encode()) > 16_000_000:
            return None
        envelope = json.loads(text)
        if (
            not isinstance(envelope, dict)
            or envelope.get("cache_version") != 1
            or envelope.get("video_id") != video_id
            or envelope.get("requested_language") != language
            or envelope.get("extraction_version") != version
        ):
            return None
        fetched_at = datetime.fromisoformat(envelope["fetched_at"])
        if fetched_at.tzinfo is None or not timedelta(
            0
        ) <= storage.now() - fetched_at < timedelta(hours=24):
            return None
        result = envelope["result"]
        meta = result["source_meta"]
        if (
            meta.get("video_id") != video_id
            or meta.get("language") != language
            or meta.get("extraction_version") != version
        ):
            return None
        if (
            not isinstance(result.get("text"), str)
            or not isinstance(result.get("transcript"), str)
            or not isinstance(json.loads(result["transcript"]), list)
        ):
            return None
        passages = result["passages"]
        if not isinstance(passages, list) or not 1 <= len(passages) <= 100_000:
            return None
        ids = set()
        for item in passages:
            passage = Passage.model_validate(item)
            if (
                passage.id in ids
                or passage.start_seconds is None
                or passage.page_number is not None
            ):
                return None
            ids.add(passage.id)
        return result
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


async def _read_youtube_cache(
    video_id: str, language: str, version: str
) -> dict | None:
    try:
        async with AsyncSessionLocal() as db:
            text = await db.scalar(
                select(YoutubeTranscript.text).where(
                    YoutubeTranscript.video_id == video_id
                )
            )
        return (
            _cached_youtube_result(text, video_id, language, version) if text else None
        )
    except SQLAlchemyError as exc:
        logger.warning("YouTube source cache read skipped: {}", type(exc).__name__)
        return None


async def _write_youtube_cache(
    video_id: str, language: str, version: str, result: dict
) -> None:
    envelope = json.dumps(
        {
            "cache_version": 1,
            "video_id": video_id,
            "requested_language": language,
            "extraction_version": version,
            "fetched_at": datetime.now(UTC).isoformat(),
            "result": result,
        },
        ensure_ascii=False,
        allow_nan=False,
    )
    if _cached_youtube_result(envelope, video_id, language, version) is None:
        return
    try:
        async with AsyncSessionLocal() as db:
            row = await db.scalar(
                select(YoutubeTranscript)
                .where(YoutubeTranscript.video_id == video_id)
                .with_for_update()
            )
            if row is None:
                try:
                    # The video ID is globally unique. A savepoint contains a
                    # concurrent insert without poisoning this transaction.
                    async with db.begin_nested():
                        row = YoutubeTranscript(video_id=video_id, text=envelope)
                        db.add(row)
                        await db.flush()
                except IntegrityError:
                    row = await db.scalar(
                        select(YoutubeTranscript)
                        .where(YoutubeTranscript.video_id == video_id)
                        .with_for_update()
                    )
            if row is not None:
                row.text = envelope
            await db.commit()
    except SQLAlchemyError as exc:
        # A best-effort cache failure must not discard successful extraction.
        logger.warning("YouTube source cache write skipped: {}", type(exc).__name__)


async def _extract(job: NoteJob, snapshot: dict) -> dict:
    from app.services.notes_sources import (
        EXTRACTION_VERSION,
        SourceError,
        extract_pdf_source,
        fetch_youtube_source,
        youtube_video_id,
    )

    cache_miss = False
    video_id = language = None
    await _progress(
        job,
        "Fetching captions"
        if snapshot["type"] == NoteType.YOUTUBE
        else "Extracting PDF pages",
    )
    try:
        async with asyncio.timeout(SOURCE_TIMEOUT_SECONDS):
            if snapshot["type"] == NoteType.YOUTUBE:
                video_id = youtube_video_id(snapshot["source"])
                language = job.payload.get("language", "en")
                result = await _read_youtube_cache(
                    video_id, language, EXTRACTION_VERSION
                )
                if result is None:
                    cache_miss = True
                    result = await asyncio.to_thread(
                        fetch_youtube_source,
                        snapshot["source"],
                        preferred_language=language,
                    )
            elif snapshot["type"] == NoteType.PDF:
                data = await storage.read_asset(snapshot["object_key"])
                result = await asyncio.to_thread(
                    extract_pdf_source, data, snapshot["filename"]
                )
            else:
                raise PublicJobError("Manual notes do not require extraction.")
    except SourceError as exc:
        # SourceError messages are explicitly public by the service contract.
        raise PublicJobError(
            str(exc), retryable=bool(getattr(exc, "retryable", False))
        ) from exc
    transcript = result.get("transcript")
    if not isinstance(transcript, str) or not isinstance(
        json.loads(transcript), (list, dict)
    ):
        raise ValueError("Invalid source transcript contract")
    if not isinstance(result.get("passages"), list) or not result["passages"]:
        raise PublicJobError(
            "No readable source text was found. Scanned PDFs require OCR before upload."
        )
    if cache_miss and video_id is not None and language is not None:
        await _write_youtube_cache(video_id, language, EXTRACTION_VERSION, result)
    return result


async def _generate(job: NoteJob, snapshot: dict) -> dict:
    from app.services.notes_generation import GenerationError, generate_study_notes

    async def on_progress(*args, **kwargs):
        await _progress(job, *args, **kwargs)

    resume_options = {}
    if job.payload.get("generation_mode") == "summary":
        resume_options["generation_mode"] = "summary"
    if job.payload.get("checkpoint"):
        resume_options["resume_state"] = job.payload["checkpoint"]
    try:
        async with asyncio.timeout(GENERATION_TIMEOUT_SECONDS):
            result = await generate_study_notes(
                snapshot["passages"],
                output_language=job.payload.get("output_language", "English"),
                detail=job.payload.get("detail", "standard"),
                on_progress=on_progress,
                **resume_options,
            )
    except GenerationError as exc:
        raise PublicJobError(str(exc), retryable=exc.retryable) from exc
    if not isinstance(result, dict) or not all(
        isinstance(result.get(k), dict) for k in ("document", "delta", "metadata")
    ):
        raise ValueError("Invalid generation result contract")
    if job.note_id is None:
        raise JobObsolete()
    delta, images = storage.validate_delta(result["delta"], job.note_id)
    if images:
        raise ValueError("Generated notes cannot introduce image assets")
    return {
        **result,
        "delta": delta,
        "metadata": {**result["metadata"], "source_revision": snapshot["revision"]},
    }


async def _finish(job: NoteJob, result: dict) -> None:
    async with AsyncSessionLocal() as db:
        note = await db.scalar(
            select(Note)
            .where(Note.id == job.note_id, Note.user_id == job.user_id)
            .with_for_update()
        )
        live = await db.scalar(select(NoteJob).where(fence(job)).with_for_update())
        if live is None:
            return
        if note is None:
            live.status = "canceled"
        elif job.kind == "extract":
            note.transcript = result["transcript"]
            note.source_meta = {
                **(note.source_meta or {}),
                **result.get("source_meta", {}),
            }
            note.source_passages = result["passages"]
            note.source_status, note.source_error = "ready", None
            # Completion and the successor insert commit together. A deterministic
            # ID prevents a source retry from creating a second creation generation.
            intent = (live.payload or {}).get("creation_generation", {})
            if intent.get("mode") in {"summary", "notes"}:
                successor_id = uuid.uuid5(note.id, "creation-generation")
                successor = await db.get(NoteJob, successor_id)
                if successor is None:
                    db.add(
                        NoteJob(
                            id=successor_id,
                            user_id=note.user_id,
                            note_id=note.id,
                            kind="generate",
                            payload={
                                "generation_mode": intent["mode"],
                                "output_language": "English",
                                "detail": "concise"
                                if intent["mode"] == "summary"
                                else "standard",
                                "auto_apply_revision": intent.get("revision"),
                            },
                            progress={"message": "Queued for generation"},
                        )
                    )
                    note.generation_status, note.generation_error = "queued", None
            live.status = "succeeded"
        else:
            # Explicit generation stays preview-only. Creation generation may fill
            # only the original saved blank; CAS also fences concurrent editor saves.
            result = {
                **result,
                "metadata": {**result.get("metadata", {}), "job_id": str(job.id)},
            }
            if "auto_apply_revision" in (live.payload or {}):
                delta, images = storage.validate_delta(result["delta"], note.id)
                if images:
                    raise ValueError("Generated notes cannot introduce image assets")
                base_revision = live.payload["auto_apply_revision"]
                applied_revision = await NoteRepository(
                    db, note.user_id
                ).apply_to_creation_blank(note.id, delta, base_revision)
                result["metadata"].update(
                    auto_apply_revision=base_revision,
                    auto_applied=applied_revision is not None,
                    applied_revision=applied_revision,
                )
            note.generation_result = json.dumps(
                result, ensure_ascii=False, allow_nan=False
            )
            note.generation_status, note.generation_error = "ready", None
            live.status = "succeeded"
        live.progress = {
            "message": "Source ready" if job.kind == "extract" else "Notes ready",
            "percent": 100,
        }
        live.error, live.lease_until, live.lease_token = None, None, None
        await db.commit()


async def _cleanup(job: NoteJob) -> None:
    asset_id = uuid.UUID(job.payload["asset_id"])
    async with AsyncSessionLocal() as db:
        valid = await db.scalar(select(NoteJob.id).where(fence(job)).with_for_update())
        if valid is None:
            raise JobObsolete()
        asset = await db.scalar(
            select(NoteAsset)
            .where(NoteAsset.id == asset_id, NoteAsset.user_id == job.user_id)
            .with_for_update()
        )
        if (
            asset is None
            or asset.status == "deleted"
            or (asset.cleanup_after is None and asset.note_id is not None)
        ):
            await db.execute(
                update(NoteJob)
                .where(fence(job))
                .values(status="succeeded", lease_token=None, lease_until=None)
            )
            await db.commit()
            return
        deadline = asset.cleanup_after
        if deadline and deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=storage.UTC)
        if deadline and deadline > storage.now():
            # Undo/reinsert can move a deadline forward. This isn't an attempt
            # at deletion, so it must not consume the bounded retry budget.
            await db.execute(
                update(NoteJob)
                .where(fence(job))
                .values(
                    status="queued",
                    available_at=deadline,
                    attempts=NoteJob.attempts - 1,
                    lease_token=None,
                    lease_until=None,
                )
            )
            await db.commit()
            return
        asset.status = "deleting"
        key = asset.object_key
        await db.commit()
    # A save cannot reference an asset once it is marked deleting. R2 DELETE is
    # idempotent, so a crash after it succeeds is safe to retry after lease expiry.
    await storage.delete_object(key)
    async with AsyncSessionLocal() as db:
        valid = await db.scalar(select(NoteJob.id).where(fence(job)).with_for_update())
        if valid is None:
            return
        await db.execute(
            update(NoteAsset)
            .where(NoteAsset.id == asset_id)
            .values(status="deleted", cleanup_after=None)
        )
        await db.execute(
            update(NoteJob)
            .where(fence(job))
            .values(
                status="succeeded",
                lease_token=None,
                lease_until=None,
                progress={"message": "Private object removed"},
                error=None,
            )
        )
        await db.commit()


async def _fail(job: NoteJob, exc: Exception) -> None:
    public = isinstance(exc, PublicJobError)
    if public:
        message = str(exc)[:1000]
    elif isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        message = "Processing timed out. You can retry; your editor content is safe."
    elif job.kind == "cleanup":
        message = (
            "Private object cleanup failed. Deletion intent is retained for retry."
        )
    else:
        operation = "Generation" if job.kind == "generate" else "Source processing"
        message = f"{operation} is temporarily unavailable. Please retry; your editor content is safe."
    retry = (
        not public or getattr(exc, "retryable", False)
    ) and job.attempts < job.max_attempts
    async with AsyncSessionLocal() as db:
        note = None
        if job.kind != "cleanup":
            note = await db.scalar(
                select(Note)
                .where(Note.id == job.note_id, Note.user_id == job.user_id)
                .with_for_update()
            )
        live = await db.scalar(select(NoteJob).where(fence(job)).with_for_update())
        if live is None:
            return
        if job.kind != "cleanup" and note is None:
            live.status = "canceled"
        else:
            live.status = "queued" if retry else "failed"
            live.available_at = storage.now() + timedelta(
                seconds=min(300, 5 * 2 ** min(job.attempts, 6))
            )
            live.error = message
            live.progress = {"message": "Retrying automatically" if retry else message}
            if note is not None and job.kind == "extract":
                note.source_status, note.source_error = (
                    ("queued" if retry else "failed"),
                    message,
                )
            elif note is not None:
                note.generation_status, note.generation_error = (
                    ("queued" if retry else "failed"),
                    message,
                )
        live.lease_token, live.lease_until = None, None
        await db.commit()
    logger.warning(
        "Notes {} job {} attempt {} failed: {}",
        job.kind,
        job.id,
        job.attempts,
        type(exc).__name__,
    )


async def _run(job: NoteJob) -> None:
    if job.attempts > job.max_attempts:
        await _fail(
            job,
            PublicJobError(
                "Processing stopped after repeated interrupted attempts. Please retry."
            ),
        )
        return
    try:
        if job.kind == "cleanup":
            await _cleanup(job)
        elif job.kind in {"extract", "generate"}:
            snapshot = await _snapshot(job)
            result = await (
                _extract(job, snapshot)
                if job.kind == "extract"
                else _generate(job, snapshot)
            )
            await _finish(job, result)
        else:
            raise PublicJobError("Unsupported notes job.")
    except JobObsolete:
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(NoteJob)
                .where(fence(job))
                .values(status="canceled", lease_token=None, lease_until=None)
            )
            await db.commit()
    except Exception as exc:
        await _fail(job, exc)


async def process_next_job() -> bool:
    """Run at most one job using independent sessions; useful for tests/CLI."""
    await _maintenance()
    job = await _claim()
    if job is None:
        return False
    work = asyncio.create_task(_run(job))
    heartbeat = asyncio.create_task(_heartbeat(job, work))
    try:
        await work
    except asyncio.CancelledError:
        # Shutdown or lease loss: leave the durable running row to expire. A
        # replacement worker will recover it, fenced from any late writes.
        work.cancel()
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
        # A canceled job/lease must not stop the entire worker loop.
        return True
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat
    return True


async def notes_worker_loop(stop_event: asyncio.Event) -> None:
    stopped = asyncio.create_task(stop_event.wait())
    work = None
    try:
        while not stop_event.is_set():
            work = asyncio.create_task(process_next_job())
            try:
                done, _ = await asyncio.wait(
                    {work, stopped}, return_when=asyncio.FIRST_COMPLETED
                )
                if stopped in done:
                    return
                worked = await work
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Notes worker iteration failed: {}", type(exc).__name__)
                worked = False
            if not worked:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=POLL_SECONDS)
                except TimeoutError:
                    pass
    finally:
        stopped.cancel()
        if work is not None:
            work.cancel()
        await asyncio.gather(
            stopped, *([work] if work is not None else []), return_exceptions=True
        )

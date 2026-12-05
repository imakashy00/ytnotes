"""Private note objects, safe Quill documents, and durable cleanup intent.

Unreferenced images survive for one hour (including undo/reinsert). Upload intent
is committed before R2 is contacted, so a crash cannot lose the object key.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import uuid
import warnings
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import NoteAsset, NoteJob
from app.services.file_upload import R2_BUCKET, _client, _safe_filename

PDF_MAX_BYTES = 10 * 1024 * 1024
IMAGE_MAX_BYTES = 10 * 1024 * 1024
IMAGE_MAX_PIXELS = 25_000_000
CLEANUP_GRACE = timedelta(hours=1)
EMPTY_DELTA = {"ops": [{"insert": "\n"}]}


def now() -> datetime:
    return datetime.now(UTC)


def asset_url(note_id: uuid.UUID, asset_id: uuid.UUID) -> str:
    return f"/notes/{note_id}/assets/{asset_id}"


def validate_pdf(data: bytes) -> None:
    if len(data) > PDF_MAX_BYTES:
        raise HTTPException(413, "PDF must be 10 MB or smaller.")
    if not data.startswith(b"%PDF-"):
        raise HTTPException(400, "Upload a valid PDF file.")


def validate_image(data: bytes) -> tuple[bytes, str, str]:
    """Decode and re-encode supported raster formats; strip metadata/polyglots."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    if not data or len(data) > IMAGE_MAX_BYTES:
        raise HTTPException(413, "Image must be between 1 byte and 10 MB.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as probe:
                if probe.format not in {"JPEG", "PNG", "WEBP", "GIF"}:
                    raise HTTPException(
                        400, "Use a JPEG, PNG, WebP, or GIF image (not SVG)."
                    )
                if probe.width * probe.height > IMAGE_MAX_PIXELS:
                    raise HTTPException(413, "Image exceeds 25 megapixels.")
                probe.verify()
            with Image.open(io.BytesIO(data)) as image:
                image.seek(0)
                image = ImageOps.exif_transpose(image)
                image.load()
                output = io.BytesIO()
                # Flatten animation and use a single safe output encoding.
                image.convert("RGBA").save(output, format="PNG")
                encoded = output.getvalue()
                if len(encoded) > IMAGE_MAX_BYTES:
                    raise HTTPException(
                        413, "Decoded image is too large; resize it first."
                    )
                return encoded, "image/png", ".png"
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise HTTPException(400, "Image could not be safely decoded.") from exc


def _safe_link(value: object) -> bool:
    if (
        not isinstance(value, str)
        or len(value) > 4096
        or re.search(r"[\x00-\x20\x7f]", value)
    ):
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme.lower() in {"https", "http", "mailto"} or (
        value.startswith("/notes/") and not parsed.netloc
    )


def validate_delta(content: dict, note_id: uuid.UUID) -> tuple[dict, set[uuid.UUID]]:
    if set(content) != {"ops"} or not isinstance(content.get("ops"), list):
        raise HTTPException(400, "Content must be a Quill Delta document.")
    try:
        size = len(json.dumps(content, ensure_ascii=False, allow_nan=False).encode())
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "Invalid note content.") from exc
    if size > 2_000_000 or len(content["ops"]) > 50_000:
        raise HTTPException(413, "Note content is too large.")
    ids: set[uuid.UUID] = set()
    pattern = re.compile(rf"^/notes/{note_id}/assets/([0-9a-fA-F-]{{36}})$")
    boolean = {"bold", "italic", "underline", "strike", "blockquote"}
    choices = {
        "align": {"left", "center", "right", "justify"},
        "direction": {"rtl"},
        "script": {"sub", "super"},
        "list": {"ordered", "bullet", "checked", "unchecked"},
        "font": {"serif", "monospace", "sans-serif"},
        "size": {"small", "large", "huge"},
    }
    for op in content["ops"]:
        if (
            not isinstance(op, dict)
            or "insert" not in op
            or set(op) - {"insert", "attributes"}
        ):
            raise HTTPException(400, "Only document insert operations are allowed.")
        insert = op["insert"]
        if isinstance(insert, dict):
            if set(insert) == {"image"} and isinstance(insert["image"], str):
                match = pattern.fullmatch(insert["image"])
                try:
                    if match is None:
                        raise ValueError
                    ids.add(uuid.UUID(match[1]))
                except ValueError as exc:
                    raise HTTPException(
                        400, "Images must be uploaded to this note first."
                    ) from exc
            elif (
                set(insert) == {"formula"}
                and isinstance(insert["formula"], str)
                and len(insert["formula"]) <= 10_000
            ):
                pass
            else:
                raise HTTPException(
                    400, "Unsupported embed; video embeds are not allowed."
                )
        elif not isinstance(insert, str):
            raise HTTPException(400, "Invalid document insert.")
        attrs = op.get("attributes", {})
        if not isinstance(attrs, dict):
            raise HTTPException(400, "Invalid formatting attributes.")
        for key, value in attrs.items():
            valid = False
            if key in boolean or key == "code":
                valid = isinstance(value, bool)
            elif key in choices:
                valid = isinstance(value, str) and value in choices[key]
            elif key in {"header", "indent"}:
                valid = type(value) is int and (
                    1 <= value <= 6 if key == "header" else 0 <= value <= 8
                )
            elif key == "link":
                valid = _safe_link(value)
            elif key in {"color", "background"}:
                valid = isinstance(value, str) and bool(
                    re.fullmatch(
                        r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?|[a-zA-Z]{1,20}|rgba?\([0-9., %]+\)",
                        value,
                    )
                )
            elif key == "code-block":
                valid = isinstance(value, bool) or (
                    isinstance(value, str)
                    and bool(re.fullmatch(r"[\w+-]{1,50}", value))
                )
            if not valid:
                raise HTTPException(400, f"Unsupported or invalid formatting: {key}.")
    if not content["ops"]:
        return {"ops": [{"insert": "\n"}]}, ids
    last = content["ops"][-1]["insert"]
    if not isinstance(last, str) or not last.endswith("\n"):
        content = {"ops": [*content["ops"], {"insert": "\n"}]}
    return content, ids


def queue_cleanup(
    db: AsyncSession, asset: NoteAsset, when: datetime | None = None
) -> None:
    deadline = when or now() + CLEANUP_GRACE
    if asset.status == "uploading":
        # DELETE must not beat an in-flight PUT and leave a late orphan.
        deadline = max(deadline, now() + CLEANUP_GRACE)
    asset.cleanup_after = deadline
    if asset.status not in {"uploading", "deleting"}:
        asset.status = "pending"
    db.add(
        NoteJob(
            user_id=asset.user_id,
            note_id=asset.note_id,
            kind="cleanup",
            payload={"asset_id": str(asset.id)},
            available_at=deadline,
        )
    )


async def put_asset(
    db: AsyncSession,
    *,
    note_id: uuid.UUID,
    user_id: uuid.UUID,
    data: bytes,
    filename: str,
    content_type: str,
    kind: str,
) -> NoteAsset:
    asset_id = uuid.uuid4()
    asset = NoteAsset(
        id=asset_id,
        user_id=user_id,
        note_id=note_id,
        kind=kind,
        object_key=f"notes/{user_id}/{note_id}/{asset_id}",
        filename=_safe_filename(filename),
        content_type=content_type,
        size_bytes=len(data),
        status="uploading",
    )
    db.add(asset)
    queue_cleanup(db, asset)
    await db.commit()
    # No DB connection/transaction remains checked out during network I/O.
    try:
        async with asyncio.timeout(90):
            async with _client() as client:
                await client.put_object(
                    Bucket=R2_BUCKET,
                    Key=asset.object_key,
                    Body=data,
                    ContentType=content_type,
                    ContentDisposition=f'inline; filename="{asset.filename}"',
                )
    except Exception as exc:
        # A timed-out PUT may nevertheless have succeeded; the cleanup job owns it.
        raise HTTPException(
            503, "Private storage is unavailable. Please retry the upload."
        ) from exc
    await db.refresh(asset, with_for_update=True)
    if asset.note_id is None or asset.status == "deleting":
        await db.commit()
        raise HTTPException(409, "This note was removed during upload.")
    asset.status = "active" if kind == "source" else "pending"
    if kind == "source":
        asset.cleanup_after = None
    await db.commit()
    return asset


async def read_asset(object_key: str, max_bytes: int = PDF_MAX_BYTES) -> bytes:
    async with asyncio.timeout(90):
        async with _client() as client:
            result = await client.get_object(Bucket=R2_BUCKET, Key=object_key)
            chunks, size = [], 0
            async with result["Body"] as body:
                while size <= max_bytes:
                    chunk = await body.read(min(64 * 1024, max_bytes + 1 - size))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
            if size > max_bytes:
                raise ValueError("Stored object exceeds its size limit")
            return b"".join(chunks)


async def delete_object(object_key: str) -> None:
    async with asyncio.timeout(90):
        async with _client() as client:
            await client.delete_object(Bucket=R2_BUCKET, Key=object_key)

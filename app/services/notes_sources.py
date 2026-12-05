"""Synchronous source adapters. Call off the event loop (as notes_worker does).

PDF parsing runs in a disposable child: a thread timeout alone cannot stop a
malformed PDF consuming CPU. No OCR, audio transcription, or translation occurs.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import multiprocessing
import re
import time
from urllib.parse import parse_qs, urlsplit

import requests
from pypdf import PdfReader
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api import _errors as youtube_errors

from app.core.settings import settings

EXTRACTION_VERSION = "source-v1"
MAX_TEXT_CHARS = 2_000_000
MAX_SEGMENTS = 100_000
PDF_TIMEOUT_SECONDS = 60


class SourceError(Exception):
    """Public, actionable extraction error; never includes provider response bodies."""

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def youtube_video_id(url: str) -> str:
    """Validate without fetching user URLs; accept only explicit YouTube hosts."""
    try:
        if (
            not isinstance(url, str)
            or len(url) > 4096
            or re.search(r"[\x00-\x20\x7f]", url.strip())
        ):
            raise ValueError
        parsed = urlsplit(url.strip())
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.username
            or parsed.password
            or parsed.port not in {None, 80, 443}
        ):
            raise ValueError
        host, parts = (parsed.hostname or "").lower(), parsed.path.strip("/").split("/")
        video_id = ""
        if host in {"youtu.be", "www.youtu.be"} and len(parts) == 1:
            video_id = parts[0]
        elif host in {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "youtube-nocookie.com",
            "www.youtube-nocookie.com",
        }:
            if parsed.path == "/watch":
                values = parse_qs(parsed.query).get("v", [])
                if len(values) == 1:
                    video_id = values[0]
            elif len(parts) == 2 and parts[0] in {"embed", "shorts", "live"}:
                video_id = parts[1]
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            raise ValueError
        return video_id
    except (ValueError, TypeError, IndexError) as exc:
        raise SourceError(
            "Enter a valid YouTube video URL (watch, shorts, live, embed, or youtu.be)."
        ) from exc


def normalize_youtube_url(url: str) -> str:
    """Reusable canonical URL validator; discards tracking/query instructions."""
    return f"https://www.youtube.com/watch?v={youtube_video_id(url)}"


class _TimeoutSession(requests.Session):
    def send(self, request, **kwargs):
        kwargs["timeout"] = (5, 20)
        return super().send(request, **kwargs)


def _youtube_error(exc: Exception) -> SourceError:
    if isinstance(exc, (youtube_errors.IpBlocked, youtube_errors.RequestBlocked)):
        return SourceError(
            "YouTube blocked this server/IP. Retrying immediately will not help; configure an approved proxy/provider or upload a text PDF instead."
        )
    if isinstance(exc, youtube_errors.TranscriptsDisabled):
        return SourceError(
            "Captions are disabled for this video. Choose a captioned video or upload a text PDF; audio transcription is not enabled."
        )
    if isinstance(
        exc,
        (
            youtube_errors.VideoUnavailable,
            youtube_errors.VideoUnplayable,
            youtube_errors.AgeRestricted,
        ),
    ):
        return SourceError(
            "This video is unavailable, private, age-restricted, or unplayable from the server. Use an accessible captioned video."
        )
    if isinstance(exc, youtube_errors.NoTranscriptFound):
        return SourceError(
            "No captions match the requested language. Choose one of the video's available caption languages."
        )
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return SourceError(
            "YouTube could not be reached in time. Please retry later.", retryable=True
        )
    if isinstance(exc, (youtube_errors.YouTubeRequestFailed, requests.HTTPError)):
        response = getattr(getattr(exc, "http_error", exc), "response", None)
        status = getattr(response, "status_code", None)
        if status in {403, 429}:
            return SourceError(
                "YouTube blocked or rate-limited this server. Wait before retrying; persistent blocks require a deployment/provider change.",
                retryable=status == 429,
            )
        return SourceError(
            "YouTube caption service is temporarily unavailable. Please retry later.",
            retryable=status is None or status >= 500,
        )
    if isinstance(
        exc,
        (youtube_errors.PoTokenRequired, youtube_errors.FailedToCreateConsentCookie),
    ):
        return SourceError(
            "YouTube requires additional server authorization. Use another source or configure an approved transcript provider."
        )
    return SourceError(
        "YouTube returned unreadable caption data. Try another video or retry later.",
        retryable=True,
    )


def fetch_youtube_source(url: str, preferred_language: str = "en") -> dict:
    video_id = youtube_video_id(url)
    if not isinstance(preferred_language, str) or not re.fullmatch(
        r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", preferred_language
    ):
        raise SourceError("Select a valid caption language code, such as en or pt-BR.")
    for attempt in range(2):
        try:
            with _TimeoutSession() as session:
                tracks = YouTubeTranscriptApi(http_client=session).list(video_id)
                available = [
                    {
                        "code": t.language_code,
                        "name": t.language,
                        "generated": t.is_generated,
                    }
                    for t in tracks
                ]
                try:
                    track = tracks.find_manually_created_transcript(
                        [preferred_language]
                    )
                except youtube_errors.NoTranscriptFound:
                    try:
                        track = tracks.find_generated_transcript([preferred_language])
                    except youtube_errors.NoTranscriptFound as exc:
                        languages = (
                            ", ".join(sorted({t["code"] for t in available})) or "none"
                        )
                        raise SourceError(
                            f"No {preferred_language} captions are available. Available languages: {languages}. Select a listed language; automatic translation is not enabled."
                        ) from exc
                fetched = track.fetch()
                segments, passages, size = [], [], 0
                warnings = [
                    "Captions may contain transcription errors; audio and visual content were not analyzed."
                ]
                if track.is_generated:
                    warnings.append(
                        "These captions were automatically generated and may misrepresent technical names, formulas, or punctuation."
                    )
                for index, segment in enumerate(fetched):
                    if index >= MAX_SEGMENTS:
                        raise SourceError(
                            "This transcript exceeds the segment limit. Choose a shorter source; nothing was silently clipped."
                        )
                    text, start, duration = (
                        segment.text,
                        float(segment.start),
                        float(segment.duration),
                    )
                    if not isinstance(text, str) or not all(
                        math.isfinite(v) and v >= 0 for v in (start, duration)
                    ):
                        raise SourceError(
                            "YouTube returned invalid caption text or timestamps. Try another source."
                        )
                    size += len(text)
                    if size > MAX_TEXT_CHARS:
                        raise SourceError(
                            "This transcript exceeds the text limit. Choose a shorter source; nothing was silently clipped."
                        )
                    end = start + duration
                    if not math.isfinite(end):
                        raise SourceError(
                            "YouTube returned an invalid caption end time."
                        )
                    identifier = f"yt-{index + 1}"
                    segments.append(
                        {
                            "id": identifier,
                            "text": text,
                            "start": start,
                            "duration": duration,
                            "end": end,
                        }
                    )
                    if text.strip():
                        passages.append(
                            {
                                "id": identifier,
                                "text": text,
                                "start_seconds": start,
                                "end_seconds": end,
                                "page_number": None,
                                "warnings": warnings if not passages else [],
                            }
                        )
                if not passages:
                    raise SourceError(
                        "The selected caption track contains no readable text. Choose another source."
                    )
                text = "\n".join(p["text"] for p in passages)
                return {
                    "source_meta": {
                        "type": "youtube",
                        "video_id": video_id,
                        "url": normalize_youtube_url(url),
                        "language": track.language_code,
                        "is_generated": track.is_generated,
                        "available_languages": available,
                        "warnings": warnings,
                        "extraction_version": EXTRACTION_VERSION,
                        "source_hash": hashlib.sha256(text.encode()).hexdigest(),
                    },
                    "transcript": json.dumps(
                        segments, ensure_ascii=False, allow_nan=False
                    ),
                    "text": text,
                    "passages": passages,
                }
        except SourceError:
            raise
        except Exception as exc:
            error = _youtube_error(exc)
            if error.retryable and attempt == 0:
                time.sleep(0.5)
                continue
            raise error from exc
    raise SourceError("Caption retrieval failed.", retryable=True)


def _pdf_extract(data: bytes, filename: str, max_pages: int) -> dict:
    # These limits run only inside the disposable PDF process.
    import resource
    import sys

    from pypdf import overwrite_configuration

    resource.setrlimit(resource.RLIMIT_CPU, (45, 46))
    # macOS does not reliably implement RLIMIT_AS; stream/text caps still apply.
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
    overwrite_configuration(
        maximum_declared_stream_length=8 * 1024 * 1024,
        array_based_stream_maximum_output_length=8 * 1024 * 1024,
        zlib_maximum_output_length=8 * 1024 * 1024,
        lzw_maximum_output_length=8 * 1024 * 1024,
        run_length_maximum_output_length=8 * 1024 * 1024,
        stream_decoding_work_maximum_length=32 * 1024 * 1024,
        stream_parsing_work_maximum_count=500_000,
        page_tree_maximum_entries=max(1000, max_pages * 4),
        page_tree_maximum_page_entries=max(1000, max_pages * 4),
        xform_maximum_invocations_per_extraction=1000,
        disable_legacy_handling=True,
    )
    reader = PdfReader(io.BytesIO(data), strict=True)
    if reader.is_encrypted:
        raise SourceError(
            "This PDF is encrypted. Upload an unencrypted text-based PDF."
        )
    page_count = len(reader.pages)
    if not 1 <= page_count <= max_pages:
        raise SourceError(
            f"PDF must contain 1–{max_pages} pages. Split the document and upload a smaller range; no pages were clipped."
        )
    pages, passages, size = [], [], 0
    warnings = [
        "Text-only extraction: diagrams, images, image-only tables, and visual equation layout were not interpreted. PDF reading order may be imperfect."
    ]
    for number, page in enumerate(reader.pages, 1):
        original = page.extract_text() or ""
        size += len(original)
        if len(original) > 200_000 or size > MAX_TEXT_CHARS:
            raise SourceError(
                "PDF extracted text exceeds the per-page or document limit. Split the PDF into smaller ranges; no text was silently clipped."
            )
        page_warnings = []
        if len(original.strip()) < 40:
            page_warnings.append(
                f"Page {number} has little or no extractable text; it may be scanned or image-only. OCR is not enabled."
            )
        if "\ufffd" in original or "\x00" in original:
            page_warnings.append(
                f"Page {number} contains undecodable characters; consult the original PDF for exact notation."
            )
        warnings.extend(page_warnings)
        # Preserve line breaks, indentation, equations and repeated statements.
        normalized = (
            original.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "\ufffd")
        )
        pages.append(
            {"page_number": number, "text": original, "warnings": page_warnings}
        )
        if normalized.strip():
            passages.append(
                {
                    "id": f"pdf-{number}",
                    "text": normalized,
                    "original_text": original,
                    "page_number": number,
                    "start_seconds": None,
                    "end_seconds": None,
                    "warnings": page_warnings,
                }
            )
    if not passages:
        raise SourceError(
            "No readable PDF text was found. This may be a scanned PDF; run OCR first and upload the searchable PDF."
        )
    # The worker forwards passages, not source_meta, to generation. Carry warnings
    # for empty pages too so partially extracted documents cannot appear complete.
    passages[0]["warnings"] = list(dict.fromkeys(warnings))
    return {
        "source_meta": {
            "type": "pdf",
            "filename": filename,
            "page_count": page_count,
            "extracted_pages": len(passages),
            "warnings": warnings,
            "extraction_version": EXTRACTION_VERSION,
            "source_hash": hashlib.sha256(data).hexdigest(),
        },
        "transcript": json.dumps(pages, ensure_ascii=False),
        "text": "\n\n".join(f"[Page {p['page_number']}]\n{p['text']}" for p in pages),
        "passages": passages,
    }


def _pdf_child(connection, data: bytes, filename: str, max_pages: int):
    try:
        connection.send((True, _pdf_extract(data, filename, max_pages)))
    except SourceError as exc:
        connection.send((False, str(exc)))
    except Exception:
        connection.send(
            (
                False,
                "PDF is malformed, too complex, or cannot be safely extracted. Re-export it as a simpler searchable PDF and retry.",
            )
        )
    finally:
        connection.close()


def extract_pdf_source(data: bytes, filename: str) -> dict:
    if not isinstance(data, bytes) or not data.startswith(b"%PDF-"):
        raise SourceError(
            "Upload a valid PDF (the actual PDF header is required, not just a .pdf extension)."
        )
    if len(data) > int(getattr(settings, "MAX_UPLOAD_BYTES", 10 * 1024 * 1024)):
        raise SourceError(
            "PDF exceeds the upload size limit. Split or compress it before uploading."
        )
    if not isinstance(filename, str):
        raise SourceError("Provide a PDF filename.")
    filename = filename.replace("\\", "/").rsplit("/", 1)[-1][:255]
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    process = context.Process(
        target=_pdf_child,
        args=(
            child,
            data,
            filename,
            int(getattr(settings, "NOTES_MAX_PDF_PAGES", 300)),
        ),
        daemon=True,
    )
    try:
        process.start()
        child.close()
        if not parent.poll(PDF_TIMEOUT_SECONDS):
            raise SourceError(
                "PDF extraction exceeded its time/resource limit. Split or simplify the PDF before retrying."
            )
        try:
            success, result = parent.recv()
        except EOFError as exc:
            raise SourceError(
                "PDF extraction exceeded its resource limit or stopped unexpectedly. Split or simplify the PDF."
            ) from exc
        if not success:
            raise SourceError(result)
        return result
    finally:
        parent.close()
        child.close()
        if process.pid is not None:
            process.join(timeout=0.2)
            if process.is_alive():
                process.terminate()
                process.join(timeout=1)
            if process.is_alive():
                process.kill()
                process.join(timeout=1)
            process.close()

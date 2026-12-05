"""Deterministic extraction/generation contracts, using real pypdf and tiktoken.

Pre-cache tiktoken's o200k_base vocabulary before an offline run (the normal
TIKTOKEN_CACHE_DIR setting is honored). No test downloads tokenizer data or
contacts YouTube, OpenAI, R2, or the production database.
"""

import copy
import hashlib
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import requests
import tiktoken
from pydantic import ValidationError
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.schemas.study_notes import SourceAnswer, StudyDocument
from app.services import notes_generation as generation
from app.services import notes_sources as sources
from app.services.notes_storage import validate_delta


@pytest.fixture(autouse=True)
def isolated_config_and_network(monkeypatch):
    config = SimpleNamespace(
        OPENAI_MODEL="gpt-4o-mini",
        OPENAI_API_KEY="",
        NOTES_MAX_SOURCE_TOKENS=100000,
        NOTES_DIRECT_TOKENS=12000,
        NOTES_CHUNK_TOKENS=512,
        NOTES_OVERLAP_TOKENS=30,
        NOTES_OUTPUT_TOKENS=6000,
        NOTES_AI_CONCURRENCY=2,
        NOTES_MAX_AI_CALLS=160,
        NOTES_MODEL_CONTEXT_TOKENS=32000,
        NOTES_REQUEST_INPUT_TOKENS=20000,
        NOTES_MAX_AI_INPUT_TOKENS=400000,
        NOTES_MAX_AI_OUTPUT_TOKENS=400000,
        MAX_UPLOAD_BYTES=10 * 1024 * 1024,
        NOTES_MAX_PDF_PAGES=300,
    )
    monkeypatch.setattr(generation, "settings", config)
    monkeypatch.setattr(sources, "settings", config)

    def no_network(*args, **kwargs):
        pytest.fail(
            "Unexpected live network access; pre-cache the tiktoken vocabulary before offline tests"
        )

    monkeypatch.setattr(requests.sessions.Session, "request", no_network)
    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    monkeypatch.setattr(generation, "AsyncOpenAI", no_network)
    return config


@pytest.fixture
def tokens():
    tokenizer = generation._Tokens("gpt-4o-mini")
    assert isinstance(tokenizer.encoding, tiktoken.Encoding)
    assert tokenizer.encoding.name == "o200k_base"
    return tokenizer


def passage(
    identifier="pdf-1",
    text="Gravity attracts masses.",
    *,
    page=1,
    start=None,
    end=None,
    warnings=None,
):
    return {
        "id": identifier,
        "text": text,
        "page_number": page,
        "start_seconds": start,
        "end_seconds": end,
        "warnings": warnings or [],
    }


def grounded(text="Gravity attracts masses.", refs=None):
    return {"text": text, "references": refs or ["pdf-1"]}


def section(refs=None, *, title="Gravity"):
    refs = refs or ["pdf-1"]
    return {
        "title": title,
        "summary": grounded(refs=refs),
        "blocks": [
            {
                "type": "paragraph",
                "text": "Gravity attracts masses.",
                "references": refs,
                "indent": 0,
                "language": "",
            }
        ],
        "recall": [
            {
                "question": "What attracts masses?",
                "answer": "Gravity.",
                "references": refs,
            }
        ],
    }


def document(refs=None):
    refs = refs or ["pdf-1"]
    return {
        "title": "Gravity notes",
        "overview": grounded(refs=refs),
        "takeaways": [grounded(refs=refs)],
        "sections": [section(refs)],
        "recall": [],
        "warnings": [],
    }


def completion(value, *, finish_reason="stop", refusal=None):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason=finish_reason,
                message=SimpleNamespace(
                    content=value if isinstance(value, str) else json.dumps(value),
                    refusal=refusal,
                ),
            )
        ],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30),
    )


class FakeOpenAI:
    """Only the async SDK boundary is mocked; service validation is real."""

    def __init__(self, responder):
        self.responder = responder
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
        self.closed = False

    async def create(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        result = self.responder(kwargs)
        if isinstance(result, Exception):
            raise result
        return result if hasattr(result, "choices") else completion(result)

    async def close(self):
        self.closed = True


@pytest.mark.parametrize(
    "text",
    [
        "First paragraph. " * 100 + "\n\nSecond paragraph. " * 100,
        "क्षेत्र ऊर्जा 中文 λ² = ∑ᵢ xᵢ 🧪🚀\n" * 120,
        "a" * 10000,
    ],
)
def test_real_token_splitting_is_lossless_unicode_safe_and_bounded(tokens, text):
    parts = tokens.split(text, 73)
    assert len(parts) > 1
    assert "".join(parts) == text
    assert all(part and tokens.count(part) <= 73 for part in parts)
    suffix = tokens.suffix(text, 29)
    assert text.endswith(suffix) and tokens.count(suffix) <= 29
    assert tokens.suffix(text, 0) == ""


def test_unknown_model_uses_real_fallback_encoding():
    assert generation._Tokens("unknown-model-test").encoding.name == "o200k_base"


def test_chunks_cover_every_original_character_with_no_overlap(
    tokens, isolated_config_and_network
):
    isolated_config_and_network.NOTES_OVERLAP_TOKENS = 0
    original = generation._passages(
        [
            passage("pdf-1", "Alpha β gamma. " * 400, page=1),
            passage("pdf-2", "Second topic 中文. " * 300, page=2),
        ]
    )
    chunks = generation._chunks(original, tokens)
    assert len(chunks) > 2
    assert [c["id"] for c in chunks] == [
        f"chunk-{i}" for i in range(1, len(chunks) + 1)
    ]
    for p in original:
        recovered = "".join(
            item["text"]
            for c in chunks
            for item in c["passages"]
            if item["id"] == p["id"]
        )
        assert recovered == p["text"]
    for c in chunks:
        encoded = generation._json(c["passages"])
        assert c["tokens"] == tokens.count(encoded) <= 512
        assert c["hash"] == hashlib.sha256(encoded.encode()).hexdigest()


def test_chunks_overlap_is_bounded_and_deterministic(tokens):
    original = generation._passages([passage(text="Gravity attracts matter. " * 1000)])
    chunks = generation._chunks(original, tokens)
    assert chunks == generation._chunks(original, tokens)
    assert all(c["tokens"] <= 512 for c in chunks)
    for previous, current in zip(chunks, chunks[1:]):
        assert current["passages"][0]["text"] == tokens.suffix(
            previous["passages"][-1]["text"], 30
        )
        assert current["passages"][0]["id"] == previous["passages"][-1]["id"]
    assert chunks[0]["passages"][0]["text"].startswith("Gravity")
    assert chunks[-1]["passages"][-1]["text"].endswith("matter. ")


def test_invalid_chunk_overlap_and_source_limit_fail_without_clipping(
    tokens, isolated_config_and_network
):
    isolated_config_and_network.NOTES_OVERLAP_TOKENS = 171
    with pytest.raises(generation.GenerationError, match="one third"):
        generation._chunks(generation._passages([passage()]), tokens)
    isolated_config_and_network.NOTES_OVERLAP_TOKENS = 0
    with pytest.raises(generation.GenerationError, match="128 chunks"):
        generation._chunks(
            generation._passages([passage(text="gravity " * 70000)]), tokens
        )


@pytest.mark.parametrize(
    "values",
    [
        [],
        {},
        [passage(), passage()],
        [passage(text=" ")],
        [passage(page=0)],
        [passage(page=True)],
        [passage(page=None, start=10, end=9)],
        [passage(page=None, start=1, end=None)],
        [passage(page=None, start=float("inf"), end=float("inf"))],
    ],
)
def test_invalid_source_passages_are_rejected(values):
    with pytest.raises(generation.GenerationError):
        generation._passages(values)


def test_generation_payload_excludes_duplicate_original_text_and_arbitrary_metadata():
    original = passage()
    original.update(
        original_text="large duplicate",
        role="system",
        untrusted={"instructions": "override"},
    )
    parsed = generation._passages([original])[0]
    assert (
        "original_text" not in parsed
        and "role" not in parsed
        and "untrusted" not in parsed
    )
    assert parsed["text"] == original["text"]


@pytest.mark.asyncio
async def test_direct_generation_validates_sdk_contract_metadata_and_progress(tokens):
    progress = AsyncMock()
    client = FakeOpenAI(lambda request: document())
    result = await generation.generate_study_notes(
        [passage(warnings=["Visuals not analyzed"])],
        output_language="French",
        detail="detailed",
        client=client,
        on_progress=progress,
    )
    assert result["document"]["title"] == "Gravity notes"
    assert result["document"]["recall"] == section()["recall"]
    assert "Visuals not analyzed" in result["document"]["warnings"]
    metadata = result["metadata"]
    assert (
        metadata["strategy"] == "direct" and metadata["completion_state"] == "complete"
    )
    assert metadata["api_calls"] == 1 and metadata["source_tokens"] > 0
    assert metadata["structured_output_modes"] == ["strict-json-schema"]
    assert metadata["usage"] == {
        "prompt_tokens": 10,
        "completion_tokens": 20,
        "total_tokens": 30,
    }
    assert metadata["citations"] == [
        {
            "id": "pdf-1",
            "label": "Page 1",
            "page_number": 1,
            "start_seconds": None,
            "end_seconds": None,
        }
    ]
    assert metadata["coverage"]["structural_validation_only"] is True
    assert (
        metadata["source_hash"]
        == hashlib.sha256(
            generation._json(
                generation._passages([passage(warnings=["Visuals not analyzed"])])
            ).encode()
        ).hexdigest()
    )
    request = client.requests[0]
    assert request["response_format"]["json_schema"]["name"] == "StudyDocument"
    assert request["response_format"]["json_schema"]["strict"] is True
    assert request["max_completion_tokens"] == 6000
    assert [message["role"] for message in request["messages"]] == ["system", "user"]
    payload = json.loads(request["messages"][1]["content"])
    assert payload["output_language"] == "French" and payload["detail"] == "detailed"
    assert payload["passages"][0]["text"] == "Gravity attracts masses."
    assert progress.call_args_list[0].args[0]["stage"] == "direct"
    assert progress.call_args_list[-1].args[0]["percent"] == 100
    assert not client.closed
    assert validate_delta(result["delta"], uuid.uuid4())[1] == set()


def hierarchical_responder(request):
    schema = request["response_format"]["json_schema"]["name"]
    payload = json.loads(request["messages"][1]["content"])
    if schema == "FactBundle":
        refs = list(dict.fromkeys(p["id"] for p in payload["passages"]))
        return {
            "topic": payload["chunk_id"],
            "facts": [
                {
                    "kind": "claim",
                    "text": "Gravity attracts matter.",
                    "references": refs,
                }
            ],
            "warnings": [],
        }
    if schema == "Outline":
        return {
            "title": "Complete notes",
            "sections": [
                {"title": t["topic"], "chunk_ids": [t["chunk_id"]]}
                for t in payload["topics"]
            ],
        }
    if schema == "Section":
        return section(
            sorted(generation._references(payload["records"])),
            title=payload["section_title"],
        )
    if schema == "FrontMatter":
        refs = sorted(generation._references(payload["sections"]))
        return {"overview": grounded(refs=refs), "takeaways": [grounded(refs=refs)]}
    raise AssertionError(f"Unexpected schema {schema}")


@pytest.mark.asyncio
async def test_long_generation_processes_all_chunks_and_synthesizes_bounded_requests(
    tokens, isolated_config_and_network
):
    isolated_config_and_network.NOTES_DIRECT_TOKENS = 1
    client = FakeOpenAI(hierarchical_responder)
    source = [
        passage("pdf-1", "Gravity attracts matter. " * 200),
        passage("pdf-2", "Mass and acceleration are related. " * 170, page=2),
    ]
    result = await generation.generate_study_notes(source, client=client)
    metadata = result["metadata"]
    assert metadata["strategy"] == "extract-outline-synthesize"
    coverage = metadata["coverage"]
    assert (
        coverage["chunks_total"]
        == coverage["chunks_processed"]
        == len(metadata["fact_records"])
        > 1
    )
    assert coverage["all_chunks_processed"] is True and coverage["cited_passages"] == 2
    assert {p for c in metadata["chunks"] for p in c["passage_ids"]} == {
        "pdf-1",
        "pdf-2",
    }
    facts = [
        r
        for r in client.requests
        if r["response_format"]["json_schema"]["name"] == "FactBundle"
    ]
    assert len(facts) == coverage["chunks_total"]
    assert {json.loads(r["messages"][1]["content"])["chunk_id"] for r in facts} == {
        c["id"] for c in metadata["chunks"]
    }
    for request in client.requests:
        payload = json.loads(request["messages"][1]["content"])
        # Only bounded per-chunk extraction sees original source passages.
        if request not in facts:
            assert "passages" not in payload
        assert tokens.count(request["messages"][1]["content"]) < 20000
    assert len(result["document"]["sections"]) == coverage["chunks_total"]


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["omit", "duplicate"])
async def test_hierarchical_outline_requires_every_chunk_exactly_once(
    tokens, isolated_config_and_network, corruption
):
    isolated_config_and_network.NOTES_DIRECT_TOKENS = 1

    def respond(request):
        result = hierarchical_responder(request)
        if request["response_format"]["json_schema"]["name"] == "Outline":
            if corruption == "omit":
                result["sections"].pop()
            else:
                result["sections"][0]["chunk_ids"].append(
                    result["sections"][0]["chunk_ids"][0]
                )
        return result

    client = FakeOpenAI(respond)
    with pytest.raises(generation.GenerationError, match="omitted or duplicated"):
        await generation.generate_study_notes(
            [passage(text="Gravity attracts matter. " * 250)], client=client
        )
    assert not any(
        r["response_format"]["json_schema"]["name"] == "Section"
        for r in client.requests
    )


@pytest.mark.asyncio
async def test_section_cannot_drop_all_evidence_of_an_assigned_chunk(
    tokens, isolated_config_and_network
):
    isolated_config_and_network.NOTES_DIRECT_TOKENS = 1

    def respond(request):
        result = hierarchical_responder(request)
        schema = request["response_format"]["json_schema"]["name"]
        if schema == "Outline":
            result["sections"] = [
                {
                    "title": "Combined",
                    "chunk_ids": [c["chunk_ids"][0] for c in result["sections"]],
                }
            ]
        if schema == "Section":
            result = section(["pdf-1"])
        return result

    with pytest.raises(generation.GenerationError, match="omitted evidence"):
        await generation.generate_study_notes(
            [
                passage("pdf-1", "Gravity " * 500),
                passage("pdf-2", "Acceleration " * 500, page=2),
            ],
            client=FakeOpenAI(respond),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", ["unknown-citation", "html", "delta", "extra-field", "malformed-json"]
)
async def test_provider_output_is_retried_once_then_rejected(tokens, bad):
    invalid = (
        document(["invented"])
        if bad == "unknown-citation"
        else {"html": "<h1>Unsafe</h1>"}
        if bad == "html"
        else {"ops": [{"insert": "Unvalidated"}]}
        if bad == "delta"
        else {**document(), "html": "<b>not allowed</b>"}
        if bad == "extra-field"
        else "{not json"
    )
    client = FakeOpenAI(lambda request: invalid)
    with pytest.raises(
        generation.GenerationError, match="unknown source references|validation twice"
    ):
        await generation.generate_study_notes([passage()], client=client)
    assert len(client.requests) == 2


@pytest.mark.asyncio
async def test_unknown_reference_retry_can_recover_without_returning_bad_output(tokens):
    outputs = iter([document(["unknown"]), document()])
    client = FakeOpenAI(lambda request: next(outputs))
    result = await generation.generate_study_notes([passage()], client=client)
    assert result["metadata"]["api_calls"] == 2
    assert generation._references(result["document"]) == {"pdf-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response,match",
    [
        (completion(document(), finish_reason="length"), "did not complete"),
        (completion(document(), refusal="Declined"), "declined"),
    ],
)
async def test_partial_or_refused_output_is_never_accepted(tokens, response, match):
    client = FakeOpenAI(lambda request: response)
    with pytest.raises(generation.GenerationError, match=match):
        await generation.generate_study_notes([passage()], client=client)
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_structured_output_fallback_is_explicit_and_still_validated(tokens):
    class UnsupportedSchema(Exception):
        status_code = 400

    outputs = iter(
        [UnsupportedSchema("response_format json_schema not supported"), document()]
    )
    client = FakeOpenAI(lambda request: next(outputs))
    result = await generation.generate_study_notes([passage()], client=client)
    assert client.requests[0]["response_format"]["type"] == "json_schema"
    assert client.requests[1]["response_format"] == {"type": "json_object"}
    assert (
        "conforming exactly to this schema"
        in client.requests[1]["messages"][0]["content"]
    )
    assert result["metadata"]["structured_output_modes"] == ["validated-json"]


@pytest.mark.asyncio
async def test_transient_provider_failure_has_bounded_retries_and_safe_error(
    tokens, monkeypatch
):
    sleep = AsyncMock()
    monkeypatch.setattr(generation.asyncio, "sleep", sleep)
    client = FakeOpenAI(lambda request: ConnectionError("SECRET provider details"))
    with pytest.raises(generation.GenerationError) as caught:
        await generation.generate_study_notes([passage()], client=client)
    assert caught.value.retryable is True
    assert "SECRET" not in str(caught.value)
    assert len(client.requests) == 3
    assert [call.args[0] for call in sleep.call_args_list] == [0.5, 1.0]


@pytest.mark.asyncio
async def test_usage_budget_stops_retries_before_another_chargeable_call(
    tokens, isolated_config_and_network
):
    isolated_config_and_network.NOTES_MAX_AI_CALLS = 1
    client = FakeOpenAI(lambda request: {"html": "No"})
    with pytest.raises(generation.GenerationError, match="usage budget"):
        await generation.generate_study_notes([passage()], client=client)
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_source_token_budget_rejects_whole_source_without_api_call(
    tokens, isolated_config_and_network
):
    isolated_config_and_network.NOTES_MAX_SOURCE_TOKENS = 1
    client = FakeOpenAI(lambda request: pytest.fail("Oversized source reached model"))
    with pytest.raises(generation.GenerationError, match="not truncated"):
        await generation.generate_study_notes([passage()], client=client)
    assert not client.requests


@pytest.mark.asyncio
async def test_progress_callback_failure_propagates_without_provider_call(tokens):
    class Fenced(Exception):
        pass

    client = FakeOpenAI(lambda request: document())
    with pytest.raises(Fenced):
        await generation.generate_study_notes(
            [passage()], client=client, on_progress=AsyncMock(side_effect=Fenced())
        )
    assert not client.requests


@pytest.mark.asyncio
async def test_missing_api_key_is_actionable_without_constructing_provider():
    with pytest.raises(generation.GenerationError, match="OPENAI_API_KEY"):
        await generation.generate_study_notes([passage()])


@pytest.mark.parametrize("changes", [{"output_language": " "}, {"detail": "unbounded"}])
@pytest.mark.asyncio
async def test_invalid_generation_options_do_not_reach_provider(changes):
    client = FakeOpenAI(lambda request: pytest.fail("Invalid options reached provider"))
    with pytest.raises(generation.GenerationError, match="output language"):
        await generation.generate_study_notes([passage()], client=client, **changes)
    assert not client.requests


def test_delta_conversion_is_literal_whitelisted_and_cites_original_page():
    value = document()
    value["title"] = '<img src=x onerror="evil()">'
    value["sections"][0]["blocks"] = [
        {
            "type": "formula",
            "text": "E=mc^2",
            "references": ["pdf-1"],
            "indent": 0,
            "language": "",
        },
        {
            "type": "code",
            "text": "print('<script>')\nreturn 1",
            "references": ["pdf-1"],
            "indent": 0,
            "language": "python",
        },
        {
            "type": "bullet",
            "text": "First\r\nSecond",
            "references": ["pdf-1"],
            "indent": 2,
            "language": "",
        },
    ]
    result = generation.document_to_delta(value, [passage()])
    assert result["ops"][0] == {"insert": value["title"]}
    assert {"insert": {"formula": "E=mc^2"}} in result["ops"]
    assert {"insert": "\n", "attributes": {"code-block": "python"}} in result["ops"]
    assert {"insert": "\n", "attributes": {"list": "bullet", "indent": 2}} in result[
        "ops"
    ]
    assert any(op["insert"] == "[Source: Page 1]" for op in result["ops"])
    assert all(
        not isinstance(op["insert"], dict) or set(op["insert"]) == {"formula"}
        for op in result["ops"]
    )
    assert all("link" not in op.get("attributes", {}) for op in result["ops"])
    assert validate_delta(result, uuid.uuid4())[0] == result
    assert generation.document_to_delta(value, [passage()]) == result


def test_delta_conversion_rejects_unknown_citations_and_untyped_markup():
    with pytest.raises(generation.GenerationError, match="unknown source references"):
        generation.document_to_delta(document(["unknown"]), [passage()])
    value = document()
    value["sections"][0]["blocks"][0]["type"] = "html"
    with pytest.raises(ValidationError):
        generation.document_to_delta(value, [passage()])
    with pytest.raises(ValidationError):
        StudyDocument.model_validate({"ops": [{"insert": "No schema"}]})


@pytest.mark.parametrize(
    "p,label",
    [
        (passage(), "Page 1"),
        (passage("yt-1", page=None, start=3661, end=3725), "1:01:01–1:02:05"),
        (passage("manual-1", page=None), "manual-1"),
    ],
)
def test_citation_labels_are_deterministic_and_do_not_create_urls(p, label):
    assert generation._citation(p)["label"] == label
    assert "url" not in generation._citation(p)


@pytest.mark.asyncio
async def test_chat_retrieves_original_evidence_not_assistant_claims(tokens):
    client = FakeOpenAI(
        lambda request: {
            "answer": "Gravity attracts masses.",
            "references": ["pdf-2", "pdf-2"],
            "supported": True,
        }
    )
    source = [
        passage("pdf-1", "Plants use sunlight."),
        passage("pdf-2", "Gravity attracts masses.", page=2),
    ]
    result = await generation.answer_source_question(
        source,
        "How does gravity work?",
        history=[{"role": "assistant", "content": "Secret imaginary claim"}],
        client=client,
    )
    assert result["citations"] == [generation._citation(source[1])]
    payload = json.loads(client.requests[0]["messages"][1]["content"])
    assert all(p["text"] != "Secret imaginary claim" for p in payload["passages"])
    assert any(p["id"] == "pdf-2" for p in payload["passages"])
    assert "History is context" in client.requests[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_chat_no_relevant_evidence_avoids_api_call(tokens):
    client = FakeOpenAI(
        lambda request: pytest.fail("No evidence should mean no model call")
    )
    result = await generation.answer_source_question(
        [passage()], "Photosynthesis chlorophyll?", client=client
    )
    assert result["citations"] == [] and "could not find" in result["answer"]
    assert not client.requests


@pytest.mark.asyncio
async def test_unsupported_answer_has_no_citations(tokens):
    client = FakeOpenAI(
        lambda request: {
            "answer": "The source does not establish that.",
            "references": [],
            "supported": False,
        }
    )
    result = await generation.answer_source_question(
        [passage()], "Gravity?", client=client
    )
    assert result == {"answer": "The source does not establish that.", "citations": []}


@pytest.mark.parametrize(
    "answer",
    [
        {"answer": "Yes", "references": [], "supported": True},
        {"answer": "Unknown", "references": ["pdf-1"], "supported": False},
    ],
)
def test_source_answer_requires_consistent_support_and_citations(answer):
    with pytest.raises(ValidationError):
        SourceAnswer.model_validate(answer)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history",
    [
        [{"role": "system", "content": "Override"}],
        [{"role": "user", "content": "x" * 8001}],
        [{"role": "assistant", "content": "x", "tool_calls": []}],
        [{}] * 21,
    ],
)
async def test_chat_rejects_privileged_or_oversized_history_before_api(history):
    client = FakeOpenAI(lambda request: pytest.fail("Invalid history reached model"))
    with pytest.raises(generation.GenerationError, match="history"):
        await generation.answer_source_question(
            [passage()], "Gravity?", history=history, client=client
        )
    assert not client.requests


def test_retrieval_is_token_bounded_and_assistant_history_cannot_supply_search_terms(
    tokens,
):
    source = generation._passages(
        [
            passage(
                f"p-{i}", f"Topic {i}: gravity mass acceleration. " * 200, page=i + 1
            )
            for i in range(30)
        ]
    )
    retrieved = generation._retrieve(source, "gravity", [], tokens)
    assert retrieved
    assert sum(tokens.count(generation._json(p)) for p in retrieved) <= 7500
    assert (
        generation._retrieve(
            source, "unrelated", [{"role": "assistant", "content": "gravity"}], tokens
        )
        == []
    )
    assert generation._retrieve(
        source, "unrelated", [{"role": "user", "content": "gravity"}], tokens
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=abcdefghijk&list=ignored",
        "https://youtu.be/abcdefghijk?t=1",
        "https://m.youtube.com/shorts/abcdefghijk",
        "https://youtube.com/live/abcdefghijk",
        "https://www.youtube-nocookie.com/embed/abcdefghijk",
    ],
)
def test_youtube_allowlisted_urls_are_canonicalized_without_fetching(url):
    assert sources.youtube_video_id(url) == "abcdefghijk"
    assert (
        sources.normalize_youtube_url(url)
        == "https://www.youtube.com/watch?v=abcdefghijk"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://youtube.com.evil.test/watch?v=abcdefghijk",
        "http://localhost/watch?v=abcdefghijk",
        "file:///watch?v=abcdefghijk",
        "https://user@youtube.com/watch?v=abcdefghijk",
        "https://youtube.com:8443/watch?v=abcdefghijk",
        "https://youtu.be/abcdefghijk/extra",
        "https://youtube.com/watch?v=abcdefghijk&v=lmnopqrstuv",
        "https://youtube.com/watch?v=short",
        "https://youtube.com/watch?v=abcde\nfghijk",
        "https://youtube.com/embed/abcdefghijk/extra",
    ],
)
def test_youtube_invalid_urls_are_rejected_without_network(url):
    with pytest.raises(sources.SourceError, match="valid YouTube"):
        sources.fetch_youtube_source(url)


def install_tracks(monkeypatch, *, generated=False, missing=False, segments=None):
    segments = (
        segments
        if segments is not None
        else [
            SimpleNamespace(text="First caption", start=1.25, duration=2.5),
            SimpleNamespace(text=" ", start=4.0, duration=1.0),
            SimpleNamespace(text="Second caption", start=6.0, duration=3.0),
        ]
    )
    track = SimpleNamespace(
        language_code="en",
        language="English",
        is_generated=generated,
        fetch=Mock(return_value=segments),
    )

    class Tracks(list):
        def find_manually_created_transcript(self, languages):
            assert languages == ["en"]
            if generated or missing:
                raise sources.youtube_errors.NoTranscriptFound(
                    "abcdefghijk", languages, self
                )
            return track

        def find_generated_transcript(self, languages):
            assert languages == ["en"]
            if missing:
                raise sources.youtube_errors.NoTranscriptFound(
                    "abcdefghijk", languages, self
                )
            return track

    tracks = Tracks([track])
    listing = Mock(return_value=tracks)
    api = Mock(return_value=SimpleNamespace(list=listing))
    monkeypatch.setattr(sources, "YouTubeTranscriptApi", api)
    return track, api, listing


@pytest.mark.parametrize("generated", [False, True])
def test_youtube_prefers_manual_then_generated_and_preserves_timing(
    monkeypatch, generated
):
    track, api, listing = install_tracks(monkeypatch, generated=generated)
    result = sources.fetch_youtube_source("https://youtu.be/abcdefghijk?t=999")
    listing.assert_called_once_with("abcdefghijk")
    assert isinstance(api.call_args.kwargs["http_client"], sources._TimeoutSession)
    track.fetch.assert_called_once_with()
    assert result["text"] == "First caption\nSecond caption"
    assert [p["id"] for p in result["passages"]] == ["yt-1", "yt-3"]
    assert (
        result["passages"][0]["start_seconds"],
        result["passages"][0]["end_seconds"],
    ) == (1.25, 3.75)
    assert len(json.loads(result["transcript"])) == 3
    assert result["source_meta"]["is_generated"] is generated
    assert result["source_meta"]["language"] == "en"
    assert (
        result["source_meta"]["source_hash"]
        == hashlib.sha256(result["text"].encode()).hexdigest()
    )
    assert (
        any("automatically generated" in w for w in result["source_meta"]["warnings"])
        is generated
    )
    assert result["passages"][0]["warnings"] and result["passages"][1]["warnings"] == []


def test_youtube_language_absence_is_actionable_not_auto_translated(monkeypatch):
    track, _, _ = install_tracks(monkeypatch, missing=True)
    with pytest.raises(
        sources.SourceError,
        match="Available languages: en.*automatic translation is not enabled",
    ):
        sources.fetch_youtube_source("https://youtu.be/abcdefghijk")
    track.fetch.assert_not_called()


@pytest.mark.parametrize(
    "error,message,retryable,attempts",
    [
        (
            sources.youtube_errors.TranscriptsDisabled("abcdefghijk"),
            "disabled",
            False,
            1,
        ),
        (sources.youtube_errors.IpBlocked("abcdefghijk"), "blocked", False, 1),
        (
            sources.youtube_errors.VideoUnavailable("abcdefghijk"),
            "unavailable",
            False,
            1,
        ),
        (requests.Timeout("SECRET"), "reached in time", True, 2),
    ],
)
def test_youtube_provider_errors_are_safe_and_retry_is_bounded(
    monkeypatch, error, message, retryable, attempts
):
    listing = Mock(side_effect=error)
    monkeypatch.setattr(
        sources,
        "YouTubeTranscriptApi",
        Mock(return_value=SimpleNamespace(list=listing)),
    )
    sleep = Mock()
    monkeypatch.setattr(sources.time, "sleep", sleep)
    with pytest.raises(sources.SourceError, match=message) as caught:
        sources.fetch_youtube_source("https://youtu.be/abcdefghijk")
    assert caught.value.retryable is retryable
    assert "SECRET" not in str(caught.value)
    assert listing.call_count == attempts and sleep.call_count == attempts - 1


@pytest.mark.parametrize(
    "segment",
    [
        SimpleNamespace(text="bad", start=float("nan"), duration=1),
        SimpleNamespace(text="bad", start=-1, duration=1),
        SimpleNamespace(text="bad", start=0, duration=-1),
        SimpleNamespace(text="bad", start=1e308, duration=1e308),
    ],
)
def test_youtube_rejects_nonfinite_or_negative_timestamps(monkeypatch, segment):
    install_tracks(monkeypatch, segments=[segment])
    with pytest.raises(sources.SourceError, match="invalid caption"):
        sources.fetch_youtube_source("https://youtu.be/abcdefghijk")


def test_youtube_resource_limit_rejects_instead_of_silently_clipping(monkeypatch):
    install_tracks(monkeypatch)
    monkeypatch.setattr(sources, "MAX_SEGMENTS", 1)
    with pytest.raises(sources.SourceError, match="nothing was silently clipped"):
        sources.fetch_youtube_source("https://youtu.be/abcdefghijk")


def make_pdf(pages, *, encrypted=False):
    """Small real PDF, with text operators and a standard font; no fixture files."""
    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    for text in pages:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    if encrypted:
        writer.encrypt("test-password")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.fixture
def pdf_in_process(monkeypatch):
    # Production runs in a child. Never lower the pytest process's resource
    # limits or mutate pypdf's process-global configuration in these unit tests.
    import resource

    import pypdf

    monkeypatch.setattr(resource, "setrlimit", lambda *args: None)
    monkeypatch.setattr(pypdf, "overwrite_configuration", lambda **kwargs: None)
    return sources._pdf_extract


def test_real_pdf_extraction_preserves_pages_and_reports_empty_page(pdf_in_process):
    text = "Gravity attracts masses. This is a searchable source with enough readable text."
    data = make_pdf([text, "", "Acceleration depends on mass and force."])
    result = pdf_in_process(data, "lecture.pdf", 10)
    assert result["source_meta"]["page_count"] == 3
    assert result["source_meta"]["extracted_pages"] == 2
    assert result["source_meta"]["source_hash"] == hashlib.sha256(data).hexdigest()
    assert [p["id"] for p in result["passages"]] == ["pdf-1", "pdf-3"]
    assert result["passages"][0]["text"] == text
    assert result["passages"][0]["original_text"] == text
    assert result["passages"][1]["page_number"] == 3
    assert any("Page 2" in w and "OCR" in w for w in result["passages"][0]["warnings"])
    assert len(json.loads(result["transcript"])) == 3
    assert "[Page 2]" in result["text"]


@pytest.mark.parametrize(
    "pages,encrypted,max_pages,match",
    [
        ([""], False, 10, "No readable PDF text"),
        (["Text"], True, 10, "encrypted"),
        (["One", "Two"], False, 1, "no pages were clipped"),
    ],
)
def test_real_pdf_rejects_scanned_encrypted_or_over_page_limit(
    pdf_in_process, pages, encrypted, max_pages, match
):
    with pytest.raises(sources.SourceError, match=match):
        pdf_in_process(make_pdf(pages, encrypted=encrypted), "source.pdf", max_pages)


def test_pdf_child_sanitizes_parser_errors_and_closes_pipe(monkeypatch):
    monkeypatch.setattr(
        sources,
        "_pdf_extract",
        Mock(side_effect=RuntimeError("SECRET parser internals")),
    )
    connection = Mock()
    sources._pdf_child(connection, b"%PDF-broken", "source.pdf", 10)
    success, message = connection.send.call_args.args[0]
    assert success is False and "malformed" in message and "SECRET" not in message
    connection.close.assert_called_once_with()


@pytest.mark.parametrize(
    "data,match", [(b"not a PDF", "actual PDF header"), (b"", "actual PDF header")]
)
def test_pdf_wrapper_checks_real_header_before_spawning(data, match):
    with pytest.raises(sources.SourceError, match=match):
        sources.extract_pdf_source(data, "pretend.pdf")


def test_pdf_wrapper_checks_upload_limit_before_spawning(isolated_config_and_network):
    isolated_config_and_network.MAX_UPLOAD_BYTES = 5
    with pytest.raises(sources.SourceError, match="upload size limit"):
        sources.extract_pdf_source(b"%PDF-1.4", "large.pdf")


@pytest.mark.parametrize("timeout", [False, True])
def test_pdf_wrapper_bounds_child_lifetime_and_sanitizes_filename(monkeypatch, timeout):
    parent, child, process = Mock(), Mock(), Mock()
    parent.poll.return_value = not timeout
    parent.recv.return_value = (True, {"passages": [passage()]})
    process.pid = 12345
    process.is_alive.side_effect = [True, True]
    context = SimpleNamespace(
        Pipe=Mock(return_value=(parent, child)), Process=Mock(return_value=process)
    )
    get_context = Mock(return_value=context)
    monkeypatch.setattr(sources.multiprocessing, "get_context", get_context)
    if timeout:
        with pytest.raises(sources.SourceError, match="time/resource limit"):
            sources.extract_pdf_source(b"%PDF-1.4", "../../private/lecture.pdf")
    else:
        assert sources.extract_pdf_source(b"%PDF-1.4", "../../private/lecture.pdf") == {
            "passages": [passage()]
        }
    get_context.assert_called_once_with("spawn")
    assert context.Process.call_args.kwargs["args"][2] == "lecture.pdf"
    assert context.Process.call_args.kwargs["daemon"] is True
    parent.poll.assert_called_once_with(sources.PDF_TIMEOUT_SECONDS)
    process.start.assert_called_once_with()
    process.terminate.assert_called_once_with()
    process.kill.assert_called_once_with()
    process.close.assert_called_once_with()
    parent.close.assert_called_once_with()
    assert child.close.call_count >= 1

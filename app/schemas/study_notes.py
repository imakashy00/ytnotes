"""Validated, text-only study documents and original-source provenance."""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Structured(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class Passage(BaseModel):
    # Extraction metadata is retained for generation but never becomes instructions.
    model_config = ConfigDict(extra="allow")
    id: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=2_000_000)
    start_seconds: float | None = Field(default=None, ge=0)
    end_seconds: float | None = Field(default=None, ge=0)
    page_number: int | None = Field(default=None, ge=1, strict=True)
    warnings: list[str] = Field(default_factory=list, max_length=400)

    @model_validator(mode="after")
    def valid_range(self):
        for value in (self.start_seconds, self.end_seconds):
            if value is not None and not math.isfinite(value):
                raise ValueError("Non-finite source timestamp")
        if (self.start_seconds is None) != (self.end_seconds is None):
            raise ValueError("Source timestamps require both start and end")
        if (
            self.start_seconds is not None
            and self.end_seconds is not None
            and self.end_seconds < self.start_seconds
        ):
            raise ValueError("Source end precedes start")
        if not self.text.strip():
            raise ValueError("Source passage is empty")
        return self


class GroundedText(Structured):
    text: str = Field(min_length=1, max_length=6000)
    references: list[str] = Field(min_length=1, max_length=100)


class Block(Structured):
    type: Literal[
        "paragraph", "bullet", "ordered", "definition", "code", "formula", "caveat"
    ]
    text: str = Field(min_length=1, max_length=12000)
    references: list[str] = Field(min_length=1, max_length=100)
    indent: int = Field(ge=0, le=8)
    language: str = Field(max_length=50, pattern=r"^[\w+-]*$")

    @model_validator(mode="after")
    def safe_embed(self):
        if self.type == "formula" and len(self.text) > 10000:
            raise ValueError("Formula exceeds the Quill embed limit")
        return self


class Recall(Structured):
    question: str = Field(min_length=1, max_length=1000)
    answer: str = Field(min_length=1, max_length=4000)
    references: list[str] = Field(min_length=1, max_length=100)


class Section(Structured):
    title: str = Field(min_length=1, max_length=250)
    summary: GroundedText
    blocks: list[Block] = Field(min_length=1, max_length=100)
    recall: list[Recall] = Field(max_length=4)


class StudyDocument(Structured):
    title: str = Field(min_length=1, max_length=250)
    overview: GroundedText
    takeaways: list[GroundedText] = Field(min_length=1, max_length=12)
    sections: list[Section] = Field(min_length=1, max_length=32)
    recall: list[Recall] = Field(max_length=128)
    warnings: list[str] = Field(max_length=500)


class SummaryPoint(Structured):
    text: str = Field(min_length=1, max_length=400)
    references: list[str] = Field(min_length=1, max_length=100)


class SummaryOverview(GroundedText):
    text: str = Field(min_length=1, max_length=1200)


class SummaryDocument(Structured):
    """A bounded recap, not a full study document with shortened sections."""

    kind: Literal["summary"]
    title: str = Field(min_length=1, max_length=250)
    overview: SummaryOverview
    takeaways: list[SummaryPoint] = Field(min_length=1, max_length=5)
    warnings: list[str] = Field(max_length=500)


class Fact(Structured):
    kind: Literal["claim", "definition", "step", "formula", "example", "code", "caveat"]
    text: str = Field(min_length=1, max_length=6000)
    references: list[str] = Field(min_length=1, max_length=100)


class FactBundle(Structured):
    topic: str = Field(min_length=1, max_length=250)
    facts: list[Fact] = Field(min_length=1, max_length=100)
    warnings: list[str] = Field(max_length=30)


class SectionPlan(Structured):
    title: str = Field(min_length=1, max_length=250)
    chunk_ids: list[str] = Field(min_length=1, max_length=128)


class Outline(Structured):
    title: str = Field(min_length=1, max_length=250)
    sections: list[SectionPlan] = Field(min_length=1, max_length=24)


class FrontMatter(Structured):
    overview: GroundedText
    takeaways: list[GroundedText] = Field(min_length=1, max_length=12)


class SourceAnswer(Structured):
    answer: str = Field(min_length=1, max_length=16000)
    references: list[str] = Field(max_length=30)
    supported: bool

    @model_validator(mode="after")
    def require_evidence(self):
        if self.supported and not self.references:
            raise ValueError("Supported answers require source evidence")
        if not self.supported and self.references:
            raise ValueError("Unsupported answers must not invent citations")
        return self

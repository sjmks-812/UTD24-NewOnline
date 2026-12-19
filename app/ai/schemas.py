from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class TopicScore(BaseModel):
    model_config = ConfigDict(extra="ignore")

    topic_id: int
    score: int = Field(ge=0, le=100)
    reason: str = Field(min_length=1, max_length=1200)
    label: str | None = None

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("reason cannot be empty")
        return value[:1000]


class QuickReviewPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tldr_zh: str = Field(min_length=1, max_length=800)
    tags: list[str] = Field(default_factory=list)
    method_tags: list[str] = Field(default_factory=list)
    input_quality: str | None = None
    topics: list[TopicScore]

    @field_validator("tldr_zh")
    @classmethod
    def _strip_tldr(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("tldr_zh cannot be empty")
        return value[:500]

    @field_validator("tags")
    @classmethod
    def _clean_tags(cls, value: list[str]) -> list[str]:
        return _clean_str_list(value, limit=3, max_len=40)

    @field_validator("method_tags")
    @classmethod
    def _clean_methods(cls, value: list[str]) -> list[str]:
        return _clean_str_list(value, limit=5, max_len=40)


class DeepReadPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    summary: str = Field(min_length=1, max_length=1200)
    research_question: str = Field(min_length=1, max_length=1200)
    motivation: str = Field(min_length=1, max_length=1200)
    method_model: str = Field(min_length=1, max_length=1600)
    data_or_experiment: str = Field(min_length=1, max_length=1600)
    main_findings: str = Field(min_length=1, max_length=1600)
    contributions: str = Field(min_length=1, max_length=1200)
    related_topics: str = Field(default="摘要未提及", max_length=800)
    unknowns_from_abstract: list[str] = Field(default_factory=list)
    evidence_quotes: list[str] = Field(default_factory=list)

    @field_validator("unknowns_from_abstract")
    @classmethod
    def _clean_unknowns(cls, value: list[str]) -> list[str]:
        return _clean_str_list(value, limit=8, max_len=240)

    @field_validator("evidence_quotes")
    @classmethod
    def _clean_quotes(cls, value: list[str]) -> list[str]:
        return _clean_str_list(value, limit=4, max_len=400)


def _clean_str_list(values: list[str], *, limit: int, max_len: int) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = str(item).strip().strip("#").strip()
        if not text:
            continue
        text = text[:max_len]
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
        if len(result) >= limit:
            break
    return result


def parse_json_content(content: str) -> dict:
    """Parse a JSON object from model output, tolerating fenced/leading text."""
    text = (content or "").strip()
    if not text:
        raise ValueError("empty model content")
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("no JSON object found in model content") from None
        parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("model content is not a JSON object")
    return parsed


def score_label(score: int) -> Literal["high", "medium", "low"]:
    if score >= 80:
        return "high"
    if score >= 60:
        return "medium"
    return "low"

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass

_SPLIT_RE = re.compile(r"[\n\r,，;；]+")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def parse_keywords(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Turn a textarea/CSV-ish input into a deduplicated keyword list."""
    if raw is None:
        return []
    pieces: list[str] = []
    if isinstance(raw, str):
        pieces = _SPLIT_RE.split(raw)
    else:
        for item in raw:
            pieces.extend(_SPLIT_RE.split(str(item)))
    result: list[str] = []
    seen: set[str] = set()
    for piece in pieces:
        keyword = piece.strip().strip('"').strip("'").strip()
        keyword = re.sub(r"\s+", " ", keyword)
        if not keyword:
            continue
        key = keyword.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(keyword)
    return result


def normalize_text(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold()


@dataclass(frozen=True)
class RuleResult:
    passed: bool
    matched_terms: tuple[str, ...] = ()
    excluded_terms: tuple[str, ...] = ()


def evaluate_rules(
    *,
    title: str,
    abstract: str | None,
    include_keywords: list[str] | tuple[str, ...],
    exclude_keywords: list[str] | tuple[str, ...],
) -> RuleResult:
    include = [k for k in (include_keywords or []) if str(k).strip()]
    exclude = [k for k in (exclude_keywords or []) if str(k).strip()]
    if not include:
        return RuleResult(passed=False)
    haystack = normalize_text(f"{title}\n{abstract or ''}")
    excluded_hits = tuple(k for k in exclude if normalize_text(k) in haystack)
    if excluded_hits:
        return RuleResult(passed=False, excluded_terms=excluded_hits)
    matched = tuple(k for k in include if normalize_text(k) in haystack)
    return RuleResult(passed=bool(matched), matched_terms=matched)


def relevance_hash(name: str, description: str) -> str:
    payload = json.dumps(
        {"name": (name or "").strip(), "description": (description or "").strip()},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def rule_hash(include_keywords: list[str], exclude_keywords: list[str]) -> str:
    payload = json.dumps(
        {
            "include": [k.casefold() for k in include_keywords],
            "exclude": [k.casefold() for k in exclude_keywords],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def make_slug(name: str, *, fallback: str) -> str:
    slug = _SLUG_RE.sub("-", (name or "").lower()).strip("-")
    return slug[:60] or fallback

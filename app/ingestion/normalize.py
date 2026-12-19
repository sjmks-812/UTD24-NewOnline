from __future__ import annotations

import hashlib
import html
import json
import re
import unicodedata
from collections.abc import Iterable
from datetime import date

_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ABSTRACT_LABEL_RE = re.compile(r"^abstract\b[\s:.\-–—]*", re.IGNORECASE)
_TITLE_PUNCT_RE = re.compile(r"[^\w\s]+", re.UNICODE)

_NON_RESEARCH_TITLE_RE = re.compile(
    r"^\s*(?:"
    r"corrigendum|erratum|correction|retraction|expression of concern|"
    r"editorial(?=\s*[:.\-–—]|$)|editor'?s note|guest editorial|"
    r"introduction to the special issue|special issue introduction|"
    r"index|masthead|front matter|back matter|table of contents|"
    r"list of reviewers|thanks to reviewers|acknowledg(?:e)?ment of reviewers|"
    r"call for papers|book review|comment on|response to|reply to"
    r")\b",
    re.IGNORECASE,
)

RESEARCH_ITEM_TYPES = frozenset({"journal-article", "proceedings-article", "journal-review"})


def normalize_doi(value: object | None) -> str | None:
    if value is None:
        return None
    text = html.unescape(str(value)).strip()
    text = _DOI_PREFIX_RE.sub("", text).strip()
    text = text.rstrip("。，,;")
    return text.lower() or None


def clean_markup(value: object | None) -> str:
    """Strip JATS/HTML markup and collapse whitespace into plain text."""
    if value is None:
        return ""
    if isinstance(value, list | tuple):
        value = " ".join(str(v) for v in value)
    text = str(value)
    # Some records double-escape tags (e.g. &lt;jats:p&gt;), so unescape first.
    text = html.unescape(text)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = text.replace("\xa0", " ")
    return _WS_RE.sub(" ", text).strip()


def clean_abstract(value: object | None) -> str | None:
    text = clean_markup(value)
    if not text:
        return None
    text = _ABSTRACT_LABEL_RE.sub("", text, count=1).strip()
    return text or None


def normalize_title(value: object | None) -> str:
    text = clean_markup(value)
    text = unicodedata.normalize("NFKC", text).casefold()
    text = _TITLE_PUNCT_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def make_dedupe_key(*, doi: str | None, journal_code: str, title: str) -> str:
    doi_norm = normalize_doi(doi)
    if doi_norm:
        return f"doi:{doi_norm}"
    digest = hashlib.sha256(f"{journal_code}|{normalize_title(title)}".encode()).hexdigest()[:32]
    return f"titlehash:{digest}"


def metadata_hash(title: str, abstract: str | None, author_names: Iterable[str]) -> str:
    payload = json.dumps(
        {"title": (title or "").strip(), "abstract": (abstract or "").strip(), "authors": list(author_names)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def classify_research(item_type: str | None, title: str) -> bool:
    raw_type = (item_type or "").lower().strip()
    if raw_type and raw_type not in RESEARCH_ITEM_TYPES:
        return False
    if _NON_RESEARCH_TITLE_RE.search(title or ""):
        return False
    return True


def parse_date_parts(parts: object | None) -> tuple[date | None, str | None]:
    """Parse Crossref ``date-parts`` like ``[[2026, 12, 17]]``.

    Returns ``(date, precision)`` where precision is ``day`` or ``month``.
    Partial dates without a month are not used for online-first tracking.
    """
    if isinstance(parts, dict):
        parts = parts.get("date-parts")
    if not parts or not isinstance(parts, list):
        return None, None
    inner = parts[0] if isinstance(parts[0], list) else parts
    try:
        nums = [int(n) for n in inner if n is not None and str(n).strip() != ""]
    except (TypeError, ValueError):
        return None, None
    if len(nums) < 2:
        return None, None
    year, month = nums[0], nums[1]
    if len(nums) >= 3 and nums[2] > 0:
        try:
            return date(year, month, nums[2]), "day"
        except ValueError:
            return None, None
    try:
        return date(year, month, 1), "month"
    except ValueError:
        return None, None

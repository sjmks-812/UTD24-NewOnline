from __future__ import annotations

import math
import re
from collections import Counter
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.catalog.models import Journal
from app.papers.models import Paper

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "into", "is", "it",
    "of", "on", "or", "the", "to", "with", "without", "via", "under", "over", "between", "among",
    "toward", "towards", "through", "using", "based", "study", "studies", "evidence", "analysis",
    "research", "paper", "new", "role", "impact", "impacts", "effect", "effects", "does", "do",
    "when", "what", "why", "how", "who", "can", "may", "not", "more", "less", "than", "that",
    "this", "these", "those", "their", "its", "our", "we", "you", "they", "he", "she", "has",
    "have", "had", "was", "were", "will", "would", "could", "should", "about", "after", "before",
    "during", "within", "across", "also", "only", "but", "buts", "all", "any", "some", "one", "two",
    "three", "four", "five", "first", "second", "third", "large", "small", "high", "low", "better",
    "express", "online", "preprint", "forthcoming",
}

_TOKEN_RE = re.compile(r"[a-z][a-z\-]{2,}")


def _load_papers(
    session: Session,
    *,
    today: date,
    days: int | None = None,
    journal_code: str | None = None,
    field: str | None = None,
) -> list[Paper]:
    stmt = (
        select(Paper)
        .join(Journal, Journal.id == Paper.journal_id)
        .where(Paper.is_research.is_(True))
        .options(selectinload(Paper.journal), selectinload(Paper.authors))
        .order_by(Paper.online_date.desc(), Paper.id.desc())
    )
    if days and days > 0:
        stmt = stmt.where(Paper.online_date >= today - timedelta(days=days - 1))
    if journal_code:
        stmt = stmt.where(Journal.code == journal_code)
    if field:
        stmt = stmt.where(Journal.field == field)
    return list(session.scalars(stmt).all())


def _norm_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip()).casefold()


def _keywords(papers: list[Paper], *, limit: int = 40) -> list[dict[str, Any]]:
    unigrams: Counter[str] = Counter()
    bigrams: Counter[str] = Counter()
    for paper in papers:
        tokens = [
            tok.replace("-", " ")
            for tok in _TOKEN_RE.findall((paper.title or "").casefold())
            if tok not in _STOPWORDS and len(tok) >= 4
        ]
        # "replace hyphen" can create a phrase token with a space; skip it for unigram.
        tokens = [t for t in tokens if " " not in t]
        unigrams.update(tokens)
        for a, b in zip(tokens, tokens[1:], strict=False):
            if a != b:
                bigrams[f"{a} {b}"] += 1
    candidates: dict[str, float] = {}
    raw_counts: dict[str, int] = {}
    for term, count in unigrams.items():
        if count >= 2:
            candidates[term] = float(count)
            raw_counts[term] = count
    for term, count in bigrams.items():
        if count >= 2:
            # Prefer meaningful multi-word phrases over generic single tokens.
            candidates[term] = count * 1.45
            raw_counts[term] = count
    ranked = sorted(candidates.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    if not ranked:
        # Tiny corpora: still show some terms rather than an empty cloud.
        ranked = [(term, float(count)) for term, count in unigrams.most_common(limit)]
        raw_counts = {term: int(score) for term, score in ranked}
    max_count = max(raw_counts.values()) if raw_counts else 1
    return [
        {
            "term": term,
            "count": raw_counts.get(term, int(round(score))),
            "score": round(score, 2),
            "size_px": round(12 + 19 * max(0, math.sqrt(raw_counts.get(term, 1) / max_count)), 1),
        }
        for term, score in ranked
    ]


def _network(author_stats: dict[str, dict[str, Any]], pair_counts: Counter[tuple[str, str]], *, max_nodes: int = 18) -> dict[str, Any]:
    ranked = sorted(author_stats.values(), key=lambda a: (-a["count"], a["name"]))[:max_nodes]
    nodes: list[dict[str, Any]] = []
    n = len(ranked)
    for i, author in enumerate(ranked):
        angle = (2 * math.pi * i / n) - math.pi / 2 if n else 0
        x = 50 + 37 * math.cos(angle)
        y = 50 + 37 * math.sin(angle)
        nodes.append(
            {
                "index": i + 1,
                "key": author["key"],
                "name": author["name"],
                "count": author["count"],
                "x": round(x, 2),
                "y": round(y, 2),
                "r": round(2.6 + min(author["count"], 12) * 0.22, 2),
            }
        )
    index_by_key = {node["key"]: node for node in nodes}
    edges = []
    for (a, b), weight in pair_counts.most_common():
        if a in index_by_key and b in index_by_key:
            na, nb = index_by_key[a], index_by_key[b]
            edges.append(
                {
                    "x1": na["x"], "y1": na["y"], "x2": nb["x"], "y2": nb["y"],
                    "weight": weight,
                    "a": na["index"], "b": nb["index"],
                    "opacity": round(min(0.16 + 0.14 * weight, 0.65), 2),
                    "width": round(min(0.25 + 0.2 * weight, 1.2), 2),
                }
            )
    return {"nodes": nodes, "edges": edges}


def build_overview(
    session: Session,
    *,
    today: date,
    days: int | None = None,
    journal_code: str | None = None,
    field: str | None = None,
) -> dict[str, Any]:
    papers = _load_papers(session, today=today, days=days, journal_code=journal_code, field=field)
    total = len(papers)
    journal_counter: Counter[int] = Counter()
    field_counter: Counter[str] = Counter()
    month_counter: Counter[str] = Counter()
    author_stats: dict[str, dict[str, Any]] = {}
    affiliation_counter: Counter[str] = Counter()
    pair_counts: Counter[tuple[str, str]] = Counter()
    authors_with_affiliation: set[str] = set()
    journals_by_id = {p.journal.id: p.journal for p in papers if p.journal is not None}

    for paper in papers:
        if paper.journal is not None:
            journal_counter[paper.journal.id] += 1
            field_counter[paper.journal.field] += 1
        if paper.online_date is not None:
            month_counter[paper.online_date.strftime("%Y-%m")] += 1
        seen_author_keys: set[str] = set()
        affiliations_this_paper: set[str] = set()
        for author in paper.authors:
            name = (author.display_name or "").strip()
            if not name:
                continue
            key = _norm_name(name)
            if key in seen_author_keys:
                continue
            seen_author_keys.add(key)
            stats = author_stats.get(key)
            if stats is None:
                stats = {"key": key, "name": name, "count": 0}
                author_stats[key] = stats
            stats["count"] += 1
            for raw_aff in (author.affiliation_text or "").split(";"):
                aff = raw_aff.strip()
                if not aff:
                    continue
                affiliations_this_paper.add(aff)
                if re.search(r"univers|college|school|institute|academy|polytechnic|中心|大学|学院", aff, re.I):
                    authors_with_affiliation.add(key)
        for aff in affiliations_this_paper:
            affiliation_counter[aff] += 1
        keys = sorted(seen_author_keys)
        for i, a in enumerate(keys):
            for b in keys[i + 1:]:
                pair_counts[(a, b) if a <= b else (b, a)] += 1

    by_journal = [
        {
            "code": j.code, "short_name": j.short_name, "name": j.name, "field": j.field,
            "count": journal_counter[j.id],
            "share": round(journal_counter[j.id] / total * 100, 1) if total else 0,
        }
        for j in sorted(journals_by_id.values(), key=lambda j: (-journal_counter[j.id], j.sort_order))
    ]
    by_field = [
        {"field": name, "count": count, "share": round(count / total * 100, 1) if total else 0}
        for name, count in field_counter.most_common()
    ]
    months: list[dict[str, Any]] = []
    if month_counter:
        keys = sorted(month_counter)
        max_month = max(month_counter.values()) or 1
        y, m = int(keys[0][:4]), int(keys[0][5:7])
        while f"{y:04d}-{m:02d}" <= keys[-1]:
            key = f"{y:04d}-{m:02d}"
            count = month_counter.get(key, 0)
            months.append({"month": key, "count": count, "pct": round(count / max_month * 100, 1)})
            m += 1
            if m > 12:
                m = 1
                y += 1
    authors_ranked = sorted(author_stats.values(), key=lambda a: (-a["count"], a["name"]))
    top_authors = [
        {"name": a["name"], "count": a["count"], "share": round(a["count"] / total * 100, 1) if total else 0}
        for a in authors_ranked[:20]
    ]
    top_affiliations = [
        {"name": name, "count": count, "share": round(count / total * 100, 1) if total else 0}
        for name, count in affiliation_counter.most_common(15)
    ]
    dates = [p.online_date for p in papers if p.online_date is not None]
    network = _network(author_stats, pair_counts)
    keywords = _keywords(papers)
    return {
        "total_papers": total,
        "total_authors": len(author_stats),
        "total_journals": len(by_journal),
        "affiliation_coverage": round(len(authors_with_affiliation) / len(author_stats) * 100, 1) if author_stats else 0,
        "avg_authors": round(sum(len(p.authors) for p in papers) / total, 2) if total else 0,
        "date_min": min(dates).isoformat() if dates else None,
        "date_max": max(dates).isoformat() if dates else None,
        "by_month": months,
        "by_journal": by_journal,
        "by_field": by_field,
        "top_authors": top_authors,
        "top_affiliations": top_affiliations,
        "keywords": keywords,
        "network": network,
        "collaboration_pairs": len(pair_counts),
    }


def available_fields(session: Session) -> list[str]:
    rows = session.scalars(select(Journal.field).distinct().order_by(Journal.field)).all()
    return [str(r) for r in rows if r]

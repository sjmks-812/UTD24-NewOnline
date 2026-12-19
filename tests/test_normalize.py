from __future__ import annotations

from datetime import date

from app.ingestion.normalize import (
    classify_research,
    clean_abstract,
    clean_markup,
    make_dedupe_key,
    metadata_hash,
    normalize_doi,
    normalize_title,
    parse_date_parts,
)


def test_normalize_doi_variants():
    assert normalize_doi("https://doi.org/10.1287/MNSC.2026.1234") == "10.1287/mnsc.2026.1234"
    assert normalize_doi("doi:10.1016/j.jfineco.2026.104404") == "10.1016/j.jfineco.2026.104404"
    assert normalize_doi("  10.1093/RFS/HHAG001  ") == "10.1093/rfs/hhag001"
    assert normalize_doi(None) is None
    assert normalize_doi("") is None


def test_clean_markup_and_abstract_strip_jats():
    raw = "<jats:title>Abstract</jats:title><jats:p>We study <jats:italic>platform</jats:italic> competition &amp; welfare.</jats:p>"
    assert clean_abstract(raw) == "We study platform competition & welfare."
    assert clean_abstract("   ") is None
    assert clean_markup(["A  title", "with tags"]) == "A title with tags"


def test_normalize_title_case_punctuation_and_width():
    assert normalize_title("The Rise of ＡＩ— Evidence from Firms!") == "the rise of ai evidence from firms"
    assert normalize_title("  Dynamic   Resource Allocation  ") == "dynamic resource allocation"


def test_parse_date_parts_accepts_crossref_dict_and_month_precision():
    assert parse_date_parts({"date-parts": [[2026, 12, 17]]}) == (date(2026, 12, 17), "day")
    assert parse_date_parts([[2026, 12, 1]]) == (date(2026, 12, 1), "day")
    assert parse_date_parts({"date-parts": [[2026, 11]]}) == (date(2026, 11, 1), "month")
    assert parse_date_parts({"date-parts": [[2026]]}) == (None, None)
    assert parse_date_parts(None) == (None, None)
    assert parse_date_parts({"date-parts": [[2026, 2, 30]]}) == (None, None)


def test_classify_research_excludes_editorials_and_errata():
    assert classify_research("journal-article", "Dynamic Resource Allocation") is True
    assert classify_research("journal-article", "Corrigendum to “Something”") is False
    assert classify_research("journal-article", "Editorial: New Directions") is False
    assert classify_research("journal-issue", "Some issue") is False
    assert classify_research("journal-article", "Book review: Operations") is False
    assert classify_research("journal-article", "Editorial Boards and Financial Performance") is True


def test_dedupe_key_prefers_normalized_doi_else_title_hash():
    a = make_dedupe_key(doi="https://doi.org/10.1287/MNSC.2026.1", journal_code="mnsc", title="A")
    b = make_dedupe_key(doi="10.1287/mnsc.2026.1", journal_code="mnsc", title="Different title")
    assert a == b == "doi:10.1287/mnsc.2026.1"
    c = make_dedupe_key(doi=None, journal_code="mnsc", title="Some Title!")
    d = make_dedupe_key(doi=None, journal_code="mnsc", title="some   title")
    assert c == d and c.startswith("titlehash:")
    assert make_dedupe_key(doi=None, journal_code="opre", title="Some Title!") != c


def test_metadata_hash_sensitive_to_title_abstract_authors():
    h1 = metadata_hash("Title", "Abstract", ["A", "B"])
    assert h1 == metadata_hash("Title", "Abstract", ["A", "B"])
    assert h1 != metadata_hash("Title!", "Abstract", ["A", "B"])
    assert h1 != metadata_hash("Title", "Abstract changed", ["A", "B"])
    assert h1 != metadata_hash("Title", "Abstract", ["A", "C"])

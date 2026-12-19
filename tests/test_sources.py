from __future__ import annotations

from datetime import date

import httpx
import respx

from app.sources.crossref import CrossrefSource
from app.sources.openalex import OpenAlexEnricher, reconstruct_abstract
from app.sources.rss import ScienceDirectRSS


def _work(doi: str, title: str, *, authors) -> dict:
    return {
        "DOI": doi,
        "title": [title],
        "author": authors,
        "abstract": "<jats:p>We study platform markets.</jats:p>",
        "published-online": {"date-parts": [[2026, 12, 17]]},
        "created": {"date-time": "2026-12-17T15:20:38Z"},
        "type": "journal-article",
        "URL": f"https://doi.org/{doi}",
        "container-title": ["Management Science"],
        "volume": "72",
        "issue": "12",
        "page": "100-120",
    }


def test_crossref_parse_work_fields(settings):
    src = CrossrefSource(settings)
    raw = _work(
        "10.1287/MNSC.2026.0001",
        "Jumping to Conclusions",
        authors=[
            {
                "given": "Alice",
                "family": "Zhang",
                "ORCID": "https://orcid.org/0000-0002-1234-5678",
                "affiliation": [{"name": "Tianjin University"}],
            },
            {"name": "Research Consortium"},
        ],
    )
    rec = src._parse_work(raw, mode="online")
    assert rec is not None
    assert rec.doi == "10.1287/mnsc.2026.0001"
    assert rec.title == "Jumping to Conclusions"
    assert rec.abstract == "We study platform markets."
    assert rec.online_date == date(2026, 12, 17)
    assert rec.online_date_source == "crossref:published-online"
    assert rec.online_date_precision == "day"
    assert rec.url == "https://doi.org/10.1287/mnsc.2026.0001"
    assert [a.display_name for a in rec.authors] == ["Alice Zhang", "Research Consortium"]
    assert rec.authors[0].orcid == "0000-0002-1234-5678"
    assert rec.authors[0].affiliation_text == "Tianjin University"
    assert rec.is_research is True
    assert rec.item_type_raw == "journal-article"

    approx = src._parse_work(raw, mode="created")
    assert approx is not None
    assert approx.online_date == date(2026, 12, 17)
    assert approx.online_date_source == "crossref:created"
    assert approx.online_date_precision == "approx"


@respx.mock
async def test_crossref_fetch_paginates_with_cursor(settings):
    route = respx.get("https://api.crossref.org/journals/0025-1909/works").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "status": "ok",
                    "message": {
                        "items": [
                            _work("10.1287/mnsc.2026.0001", "Paper One", authors=[]),
                        ],
                        "next-cursor": "cursor-page-2",
                        "total-results": 2,
                    },
                },
            ),
            httpx.Response(
                200,
                json={
                    "status": "ok",
                    "message": {
                        "items": [
                            _work("10.1287/mnsc.2026.0002", "Paper Two", authors=[]),
                        ],
                        "total-results": 2,
                    },
                },
            ),
        ]
    )
    src = CrossrefSource(settings)
    records = await src.fetch(
        issn="0025-1909", start_date=date(2026, 12, 1), end_date=date(2026, 12, 19),
        mode="online", rows=1,
    )
    assert [r.doi for r in records] == ["10.1287/mnsc.2026.0001", "10.1287/mnsc.2026.0002"]
    assert route.call_count == 2
    first_params = route.calls[0].request.url.params
    second_params = route.calls[1].request.url.params
    assert first_params["cursor"] == "*"
    assert second_params["cursor"] == "cursor-page-2"
    assert "from-online-pub-date:2026-12-01" in first_params["filter"]
    assert first_params["mailto"] == "test@example.org"
    assert "sort" not in first_params


RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Test Feed</title>
<item>
  <title><![CDATA[Costly dissent and information transmission]]></title>
  <description><![CDATA[<p>Publication date: Available online 17 December 2026</p><p><b>Source:</b> Journal of Accounting and Economics</p><p>Author(s): Davide Cianciaruso, Ilan Guttman</p>]]></description>
  <link>https://www.sciencedirect.com/science/article/pii/S0165410126001151?dgcid=rss_sd_all</link>
</item>
<item>
  <title><![CDATA[Issue-only paper]]></title>
  <description><![CDATA[<p>Publication date: January 2027</p><p><b>Source:</b> Journal of Financial Economics, Volume 188</p>]]></description>
  <link>https://www.sciencedirect.com/science/article/pii/S0304405X26001960?dgcid=rss_sd_all</link>
</item>
</channel></rss>"""


@respx.mock
async def test_sciencedirect_rss_only_takes_available_online(settings):
    url = "https://rss.sciencedirect.com/publication/science/01654101"
    respx.get(url).mock(return_value=httpx.Response(200, text=RSS_XML))
    items = await ScienceDirectRSS(settings).fetch_available_online(url)
    assert len(items) == 1
    item = items[0]
    assert item.title == "Costly dissent and information transmission"
    assert item.online_date == date(2026, 12, 17)
    assert item.url == "https://www.sciencedirect.com/science/article/pii/S0165410126001151"
    assert item.authors == ("Davide Cianciaruso", "Ilan Guttman")


def test_openalex_reconstructs_abstract_from_inverted_index():
    inv = {"We": [0], "study": [1, 4], "platforms.": [2], "online": [3]}
    assert reconstruct_abstract(inv) == "We study platforms. online study"
    assert reconstruct_abstract({}) is None
    assert reconstruct_abstract(None) is None


@respx.mock
async def test_openalex_batches_and_maps_abstracts(settings):
    route = respx.get("https://api.openalex.org/works").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "https://openalex.org/W1",
                        "doi": "https://doi.org/10.1287/mnsc.2026.0001",
                        "abstract_inverted_index": {"We": [0], "study": [1], "markets.": [2]},
                    }
                ]
            },
        )
    )
    result = await OpenAlexEnricher(settings).fetch_abstracts(
        ["10.1287/MNSC.2026.0001", "10.1287/mnsc.2026.0002"]
    )
    assert result["10.1287/mnsc.2026.0001"] == "We study markets."
    assert result["10.1287/mnsc.2026.0002"] is None
    params = route.calls[0].request.url.params
    assert "https://doi.org/10.1287/mnsc.2026.0001" in params["filter"]
    assert params["mailto"] == "test@example.org"

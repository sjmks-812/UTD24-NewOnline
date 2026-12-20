from __future__ import annotations

from datetime import timedelta

from app.catalog.repository import get_journal_by_code
from app.core.timeutil import local_today, utcnow
from app.jobs.models import Job
from app.papers.models import Paper, PaperAuthor


def _insert_paper(runtime, settings, *, code="mnsc", doi="10.1287/mnsc.2099.12345", title="Platform Design with Strategic Sellers") -> int:
    now = utcnow()
    today = local_today(settings.timezone)
    with runtime.session() as session:
        journal = get_journal_by_code(session, code)
        assert journal is not None
        paper = Paper(
            dedupe_key=f"doi:{doi}",
            doi=doi,
            journal_id=journal.id,
            title=title,
            abstract="We study a platform's design choices with strategic sellers and derive optimal mechanisms.",
            abstract_source="crossref",
            has_abstract=True,
            item_type_raw="journal-article",
            is_research=True,
            online_date=today - timedelta(days=1),
            online_date_source="crossref:published-online",
            online_date_precision="day",
            url=f"https://doi.org/{doi}",
            first_seen_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(paper)
        session.flush()
        session.add(PaperAuthor(paper_id=paper.id, position=0, display_name="Alice Zhang"))
        session.add(PaperAuthor(paper_id=paper.id, position=1, display_name="Bob Li"))
        session.commit()
        return paper.id


def test_empty_home_and_status_pages_render(client):
    home = client.get("/")
    assert home.status_code == 200
    assert "全部论文" in home.text and "为你推荐" in home.text
    assert "还没有收录任何论文" in home.text
    status = client.get("/status")
    assert status.status_code == 200
    assert "MIS Quarterly" in status.text
    assert "Journal of Operations Management" in status.text
    assert status.text.count("等待首次抓取") == 24


def test_home_lists_paper_and_filters(client, runtime, settings):
    paper_id = _insert_paper(runtime, settings)
    home = client.get("/")
    assert home.status_code == 200
    assert "Platform Design with Strategic Sellers" in home.text
    assert "Alice Zhang" in home.text
    assert "Management Science" in home.text
    filtered = client.get("/?journal=mnsc&days=7")
    assert filtered.status_code == 200 and "Platform Design with Strategic Sellers" in filtered.text
    other_journal = client.get("/?journal=opre&days=7")
    assert other_journal.status_code == 200 and "Platform Design with Strategic Sellers" not in other_journal.text
    detail = client.get(f"/papers/{paper_id}")
    assert detail.status_code == 200
    assert "Platform Design with Strategic Sellers" in detail.text
    assert "derive optimal mechanisms" in detail.text
    assert "AI 速判" in detail.text
    assert "结构化建模速读" in detail.text
    missing = client.get("/papers/999999")
    assert missing.status_code == 404


def test_json_api_lists_and_returns_detail(client, runtime, settings):
    paper_id = _insert_paper(runtime, settings, doi="10.1287/mnsc.2099.54321", title="API Paper")
    health = client.get("/api/v1/health")
    assert health.status_code == 200 and health.json()["status"] == "ok"
    listing = client.get("/api/v1/papers", params={"journal": "mnsc", "days": 7})
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["id"] == paper_id and item["title"] == "API Paper"
    assert item["journal"]["code"] == "mnsc"
    assert item["authors"] == ["Alice Zhang", "Bob Li"]
    assert item["online_date"] == (local_today(settings.timezone) - timedelta(days=1)).isoformat()
    detail = client.get(f"/api/v1/papers/{paper_id}")
    assert detail.status_code == 200
    assert detail.json()["authors_detail"][0]["display_name"] == "Alice Zhang"
    assert detail.json()["sources"] == []
    assert client.get("/api/v1/papers/999999").status_code == 404
    status = client.get("/api/v1/status")
    assert status.status_code == 200
    assert status.json()["stats"]["total_research"] == 1
    assert len(status.json()["journals"]) == 24


def test_manual_trigger_endpoints_enqueue_jobs(client, runtime, settings):
    response = client.post("/api/v1/backfills")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "queued"
    with runtime.session() as session:
        job = session.get(Job, body["job_id"])
        assert job is not None and job.type == "backfill"
    again = client.post("/api/v1/backfills")
    assert again.status_code == 200
    assert again.json()["job_id"] == body["job_id"] and again.json()["created"] is False

    ingested = client.post("/api/v1/ingestions")
    assert ingested.status_code == 200 and ingested.json()["created"] is True
    assert ingested.json()["job_id"] != body["job_id"]

    page_post = client.post("/actions/backfill", data={"days": "90"}, follow_redirects=False)
    assert page_post.status_code == 303
    assert page_post.headers["location"].startswith("/status?queued=")
    refresh = client.get(page_post.headers["location"])
    assert refresh.status_code == 200
    assert "已进入队列" in refresh.text

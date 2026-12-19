from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from app.core.config import Settings
from app.core.timeutil import utcnow
from app.digest.mailer import SendResult, SMTPMailer
from app.digest.models import Digest
from app.papers.models import Paper
from app.topics.models import Topic, TopicRelevance

logger = logging.getLogger(__name__)

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"


def latest_completed_week(today: date) -> tuple[date, date]:
    """Return (monday_start, next_monday) of the most recent fully completed week."""
    this_monday = today - timedelta(days=today.weekday())
    return this_monday - timedelta(days=7), this_monday


class DigestService:
    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        *,
        mailer: SMTPMailer | Any | None = None,
    ):
        self.settings = settings
        self.session_factory = session_factory
        self.mailer = mailer or SMTPMailer(settings)
        self.jinja = Environment(
            loader=FileSystemLoader(str(TEMPLATE_DIR)),
            autoescape=select_autoescape(["html", "xml"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def build_snapshot(self, week_start: date, week_end: date) -> dict[str, Any]:
        with self.session_factory() as session:
            rows = list(
                session.execute(
                    select(Paper, Topic, TopicRelevance)
                    .join(TopicRelevance, TopicRelevance.paper_id == Paper.id)
                    .join(Topic, Topic.id == TopicRelevance.topic_id)
                    .where(
                        Paper.is_research.is_(True),
                        Paper.online_date >= week_start,
                        Paper.online_date < week_end,
                        Topic.is_active.is_(True),
                        TopicRelevance.score >= Topic.push_threshold,
                    )
                    .options(
                        selectinload(Paper.journal),
                        selectinload(Paper.authors),
                        selectinload(Paper.quick_read),
                    )
                ).all()
            )
            # A paper appears once, under its highest-scoring qualifying topic.
            best: dict[int, tuple[Paper, Topic, TopicRelevance]] = {}
            for paper, topic, rel in rows:
                current = best.get(paper.id)
                if current is None or (rel.score, -topic.id) > (current[2].score, -current[1].id):
                    best[paper.id] = (paper, topic, rel)
            groups: dict[int, dict[str, Any]] = {}
            for paper, topic, rel in best.values():
                group = groups.setdefault(
                    topic.id,
                    {"id": topic.id, "name": topic.name, "threshold": topic.push_threshold, "papers": []},
                )
                authors = [a.display_name for a in paper.authors[:6]]
                if len(paper.authors) > 6:
                    authors.append("et al.")
                group["papers"].append(
                    {
                        "id": paper.id,
                        "title": paper.title,
                        "authors": authors,
                        "journal_short": paper.journal.short_name if paper.journal else "",
                        "journal_name": paper.journal.name if paper.journal else "",
                        "online_date": paper.online_date.isoformat() if paper.online_date else None,
                        "doi": paper.doi,
                        "url": paper.url,
                        "score": rel.score,
                        "reason": rel.reason,
                        "tldr": paper.quick_read.tldr_zh if paper.quick_read else "",
                    }
                )
            topics = sorted(groups.values(), key=lambda g: (-len(g["papers"]), g["id"]))
            for group in topics:
                group["papers"].sort(key=lambda p: (-p["score"], p["online_date"] or ""), reverse=False)
                group["papers"].sort(key=lambda p: p["score"], reverse=True)
            return {
                "week_start": week_start.isoformat(),
                "week_end": week_end.isoformat(),
                "total_papers": len(best),
                "topics": topics,
            }

    def render(self, snapshot: dict[str, Any]) -> tuple[str, str]:
        html = self.jinja.get_template("weekly_digest.html").render(
            s=snapshot,
            app_name=self.settings.app_name,
            base_url=f"http://{self.settings.host}:{self.settings.port}",
        )
        text = self.jinja.get_template("weekly_digest.txt").render(
            s=snapshot,
            app_name=self.settings.app_name,
            base_url=f"http://{self.settings.host}:{self.settings.port}",
        )
        return html, text

    def run_digest(self, week_start: date, week_end: date, *, force: bool = False) -> dict[str, Any]:
        with self.session_factory() as session:
            existing = session.scalar(select(Digest).where(Digest.week_start == week_start))
            if existing is not None and existing.status == "sent" and not force:
                return {"status": "already_sent", "digest_id": existing.id, "papers": existing.snapshot_json.get("total_papers", 0)}
        snapshot = self.build_snapshot(week_start, week_end)
        html, text = self.render(snapshot) if snapshot["total_papers"] else ("", "")
        now = utcnow()
        with self.session_factory() as session:
            digest = session.scalar(select(Digest).where(Digest.week_start == week_start))
            if digest is None:
                digest = Digest(week_start=week_start)
                session.add(digest)
            digest.week_end = week_end
            digest.snapshot_json = snapshot
            digest.generated_at = now
            digest.last_error = None
            if snapshot["total_papers"] == 0:
                digest.status = "skipped_empty"
                digest.html_body = None
                digest.text_body = None
                digest.sent_at = None
                session.commit()
                return {"status": "skipped_empty", "digest_id": digest.id, "papers": 0}
            digest.status = "generated"
            digest.html_body = html
            digest.text_body = text
            digest.sent_at = None
            session.commit()
            digest_id = digest.id
        if not self.settings.digest_enabled:
            return {"status": "generated", "sent": False, "digest_id": digest_id, "papers": snapshot["total_papers"], "reason": "digest_disabled"}
        if not self.mailer.is_configured():
            return {"status": "generated", "sent": False, "digest_id": digest_id, "papers": snapshot["total_papers"], "reason": "email_not_configured"}
        result = self._send(digest_id, snapshot)
        return {"status": "sent" if result.ok else "send_failed", "sent": result.ok, "digest_id": digest_id, "papers": snapshot["total_papers"], "error": result.error}

    def resend(self, digest_id: int, *, to: str | None = None) -> dict[str, Any]:
        with self.session_factory() as session:
            digest = session.get(Digest, digest_id)
            if digest is None:
                return {"ok": False, "error": "digest_not_found"}
            snapshot = dict(digest.snapshot_json or {})
        if not snapshot or not snapshot.get("total_papers"):
            return {"ok": False, "error": "empty_digest"}
        if not self.mailer.is_configured():
            return {"ok": False, "error": "email_not_configured"}
        result = self._send(digest_id, snapshot, to=to)
        return {"ok": result.ok, "error": result.error}

    def _send(self, digest_id: int, snapshot: dict[str, Any], *, to: str | None = None) -> SendResult:
        with self.session_factory() as session:
            digest = session.get(Digest, digest_id)
            if digest is None:
                return SendResult(ok=False, error="digest_not_found")
            html_body = digest.html_body or ""
            text_body = digest.text_body or ""
        subject = f"UTD24 Radar 周报 · {snapshot.get('week_start')} 至 {snapshot.get('week_end')}（{snapshot.get('total_papers', 0)} 篇）"
        result = self.mailer.send(subject=subject, html_body=html_body, text_body=text_body, to=to) if to else self.mailer.send(subject=subject, html_body=html_body, text_body=text_body)
        with self.session_factory() as session:
            digest = session.get(Digest, digest_id)
            if digest is not None:
                if result.ok:
                    digest.status = "sent"
                    digest.sent_at = utcnow()
                    digest.recipient = result.recipient
                    digest.last_error = None
                else:
                    digest.status = "failed"
                    digest.last_error = result.error
                session.commit()
        return result

    def send_test_email(self) -> SendResult:
        return self.mailer.send(
            subject="UTD24 Radar · 邮件配置测试",
            text_body="这是一封来自 UTD24 Radar 的测试邮件。如果你收到它，说明 SMTP 配置可以正常发信。",
            html_body="<p>这是一封来自 <strong>UTD24 Radar</strong> 的测试邮件。如果你收到它，说明 SMTP 配置可以正常发信。</p>",
        )

    @staticmethod
    def latest_digests(session: Session, limit: int = 12) -> list[Digest]:
        return list(session.scalars(select(Digest).order_by(Digest.week_start.desc()).limit(limit)).all())

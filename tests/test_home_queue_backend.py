"""Backend contract tests for the home-page queues.

Covers low-score candidate filtering, global relevance ordering, the batch read
service and the read-only queue counters.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.catalog.repository import get_journal_by_code
from app.core.timeutil import utcnow
from app.library.models import PaperUserState
from app.papers.models import Paper
from app.papers.repository import (
    QueueCounts,
    get_feed_stats,
    get_queue_counts,
    get_saved_stats,
    list_papers,
)
from app.topics.models import TopicPaperMatch, TopicRelevance

TODAY = date(2026, 12, 20)


# --------------------------------------------------------------------------- helpers


def _add_paper(
    runtime,
    *,
    doi: str,
    title: str,
    online_date: date | None,
    code: str = "mnsc",
    is_research: bool = True,
    abstract: str = "",
    first_seen_at: datetime | None = None,
) -> int:
    now = utcnow()
    with runtime.session() as session:
        journal = get_journal_by_code(session, code)
        assert journal is not None
        paper = Paper(
            dedupe_key=f"doi:{doi}",
            doi=doi,
            journal_id=journal.id,
            title=title,
            abstract=abstract,
            abstract_source="crossref",
            has_abstract=bool(abstract),
            item_type_raw="journal-article",
            is_research=is_research,
            online_date=online_date,
            online_date_source="crossref:published-online",
            online_date_precision="day",
            url=f"https://doi.org/{doi}",
            first_seen_at=first_seen_at or now,
            created_at=now,
            updated_at=now,
        )
        session.add(paper)
        session.commit()
        return paper.id


def _add_topic(runtime, *, name: str, keyword: str, threshold: int, is_active: bool = True):
    return runtime.topics.create_topic(
        name=name,
        description=f"{name} test topic",
        include_keywords=keyword,
        exclude_keywords="",
        push_threshold=threshold,
        is_active=is_active,
    )


def _score(runtime, topic_id: int, paper_id: int, score: int) -> None:
    with runtime.session() as session:
        session.add(
            TopicRelevance(
                topic_id=topic_id,
                paper_id=paper_id,
                score=score,
                label="high" if score >= 80 else "low",
                reason="test",
                input_hash="hash",
                model="test-model",
                prompt_version="v1",
                generated_at=utcnow(),
            )
        )
        session.commit()


def _match(runtime, topic_id: int, *paper_ids: int) -> None:
    now = utcnow()
    with runtime.session() as session:
        session.add_all(
            [
                TopicPaperMatch(
                    topic_id=topic_id,
                    paper_id=paper_id,
                    matched_terms_json=["keyword"],
                    rule_version="v1",
                    evaluated_at=now,
                )
                for paper_id in paper_ids
            ]
        )
        session.commit()


def _set_read(runtime, paper_id: int, *, is_read: bool = True) -> None:
    now = utcnow()
    with runtime.session() as session:
        state = session.get(PaperUserState, paper_id)
        if state is None:
            state = PaperUserState(paper_id=paper_id, read_at=now if is_read else None, updated_at=now)
            session.add(state)
        else:
            state.read_at = now if is_read else None
            state.updated_at = now
        session.commit()


def _set_saved(runtime, paper_id: int, *, is_saved: bool = True) -> None:
    now = utcnow()
    with runtime.session() as session:
        state = session.get(PaperUserState, paper_id)
        if state is None:
            state = PaperUserState(paper_id=paper_id, saved_at=now if is_saved else None, updated_at=now)
            session.add(state)
        else:
            state.saved_at = now if is_saved else None
            state.updated_at = now
        session.commit()


def _listed(runtime, **kwargs) -> tuple[list[int], int]:
    with runtime.session() as session:
        items, total = list_papers(session, today=TODAY, **kwargs)
        return [paper.id for paper in items], total


@contextmanager
def _commit_counter():
    commits: list[int] = []

    def _on_commit(session) -> None:  # noqa: ANN001 - SQLAlchemy event signature
        commits.append(1)

    event.listen(Session, "after_commit", _on_commit)
    try:
        yield commits
    finally:
        event.remove(Session, "after_commit", _on_commit)


# ------------------------------------------------------------------ low-score filter


def test_low_score_only_semantics_and_combinations(runtime):
    # --- papers (research unless stated otherwise) -------------------------------------
    p_low = _add_paper(
        runtime, code="mnsc", doi="10.1000/a1", title="Platform Low Only", online_date=date(2026, 12, 19)
    )
    p_mixed_high = _add_paper(
        runtime, code="mnsc", doi="10.1000/a2", title="Platform Queue Mixed High", online_date=date(2026, 12, 18)
    )
    p_multi_low = _add_paper(
        runtime, code="opre", doi="10.1000/a3", title="Platform Queue Mixed Low", online_date=date(2026, 12, 18)
    )
    p_high = _add_paper(
        runtime, code="mnsc", doi="10.1000/a4", title="Platform High Score", online_date=date(2026, 12, 16)
    )
    p_inactive_only = _add_paper(
        runtime, code="mnsc", doi="10.1000/a5", title="Cancer Inactive Only", online_date=date(2026, 12, 15)
    )
    p_inactive_high_active_low = _add_paper(
        runtime,
        code="mnsc",
        doi="10.1000/a6",
        title="Platform Cancer Inactive High",
        online_date=date(2026, 12, 17),
    )
    p_no_score = _add_paper(
        runtime, code="mnsc", doi="10.1000/a7", title="Unscored Operations Paper", online_date=date(2026, 12, 14)
    )
    p_equal_a = _add_paper(
        runtime, code="mnsc", doi="10.1000/a8", title="Platform Exactly Threshold", online_date=date(2026, 12, 13)
    )
    p_equal_b = _add_paper(
        runtime, code="opre", doi="10.1000/a9", title="Queue Exactly Threshold", online_date=date(2026, 12, 12)
    )
    p_low_b_only = _add_paper(
        runtime, code="opre", doi="10.1000/a10", title="Queue Low Only", online_date=date(2026, 12, 11)
    )
    p_non_research = _add_paper(
        runtime,
        code="mnsc",
        doi="10.1000/a11",
        title="Platform Non Research Note",
        online_date=date(2026, 12, 20),
        is_research=False,
    )

    topic_a = _add_topic(runtime, name="Alpha Topic", keyword="zzzalpha", threshold=80)
    topic_b = _add_topic(runtime, name="Beta Topic", keyword="zzzbeta", threshold=60)
    topic_c = _add_topic(runtime, name="Gamma Inactive", keyword="zzzgamma", threshold=50, is_active=False)

    _match(
        runtime,
        topic_a.id,
        p_low,
        p_mixed_high,
        p_multi_low,
        p_high,
        p_inactive_high_active_low,
        p_equal_a,
    )
    _match(runtime, topic_b.id, p_mixed_high, p_multi_low, p_equal_b, p_low_b_only)
    _match(runtime, topic_c.id, p_inactive_only, p_inactive_high_active_low)

    # Scores: A threshold 80, B threshold 60, C threshold 50 but inactive.
    _score(runtime, topic_a.id, p_low, 70)  # low: 70 < 80
    _score(runtime, topic_a.id, p_mixed_high, 70)  # below A ...
    _score(runtime, topic_b.id, p_mixed_high, 65)  # ... but reaches B's lower threshold -> not low
    _score(runtime, topic_a.id, p_multi_low, 70)
    _score(runtime, topic_b.id, p_multi_low, 55)  # below both thresholds -> low
    _score(runtime, topic_a.id, p_high, 90)  # high
    _score(runtime, topic_c.id, p_inactive_only, 99)  # inactive score only -> not a candidate
    _score(runtime, topic_c.id, p_inactive_high_active_low, 99)  # ignored (inactive)
    _score(runtime, topic_a.id, p_inactive_high_active_low, 40)  # active low -> low
    _score(runtime, topic_a.id, p_equal_a, 80)  # exactly at threshold -> qualifies
    _score(runtime, topic_b.id, p_equal_b, 60)  # exactly at threshold -> qualifies
    _score(runtime, topic_b.id, p_low_b_only, 55)  # low on B only
    _score(runtime, topic_a.id, p_non_research, 30)  # low, but non-research

    # --- bare low_score_only: only active-topic relevance below every active threshold ----
    ids, total = _listed(runtime, low_score_only=True)
    assert ids == [p_low, p_multi_low, p_inactive_high_active_low, p_low_b_only]
    assert total == 4
    assert p_no_score not in ids  # no active-topic relevance at all -> not a low candidate

    # include_non_research opts the non-research low paper in (latest first).
    ids, total = _listed(runtime, low_score_only=True, include_non_research=True)
    assert ids == [p_non_research, p_low, p_multi_low, p_inactive_high_active_low, p_low_b_only]
    assert total == 5

    # baseline recommended_only sanity: >= threshold on any active topic.
    ids, total = _listed(runtime, recommended_only=True)
    assert set(ids) == {p_mixed_high, p_high, p_equal_a, p_equal_b}
    assert total == 4

    # recommended_only + low_score_only is explicitly empty, whatever else is applied.
    for extra in (
        {},
        {"include_non_research": True},
        {"unread_only": True},
        {"read_only": True},
        {"saved_only": True},
        {"topic_id": topic_a.id},
        {"q": "Platform", "journal_code": "mnsc", "days": 30},
    ):
        ids, total = _listed(runtime, recommended_only=True, low_score_only=True, **extra)
        assert ids == [] and total == 0, extra

    # --- unread / read / saved combinations -------------------------------------------
    _set_read(runtime, p_low, is_read=True)
    _set_saved(runtime, p_multi_low, is_saved=True)
    _set_saved(runtime, p_high, is_saved=True)

    ids, total = _listed(runtime, low_score_only=True, unread_only=True)
    assert ids == [p_multi_low, p_inactive_high_active_low, p_low_b_only] and total == 3

    ids, total = _listed(runtime, low_score_only=True, read_only=True)
    assert ids == [p_low] and total == 1

    ids, total = _listed(runtime, low_score_only=True, saved_only=True)
    assert ids == [p_multi_low] and total == 1

    # --- topic filter: low_score_only stays a global active-topic judgement ------------
    # p_mixed_high matches topic A (score 70 < 80) but reaches topic B's threshold, so it is
    # not a low-score candidate even when the view is narrowed to topic A.
    ids, total = _listed(runtime, low_score_only=True, topic_id=topic_a.id)
    assert ids == [p_low, p_multi_low, p_inactive_high_active_low] and total == 3
    assert p_mixed_high not in ids

    ids, total = _listed(runtime, low_score_only=True, topic_id=topic_b.id)
    assert ids == [p_multi_low, p_low_b_only] and total == 2

    # An inactive topic can still be selected as a match filter; its own score is ignored.
    ids, total = _listed(runtime, low_score_only=True, topic_id=topic_c.id)
    assert ids == [p_inactive_high_active_low] and total == 1

    # recommended_only keeps its existing topic scoping: only that topic's score counts.
    ids, total = _listed(runtime, recommended_only=True, topic_id=topic_a.id)
    assert ids == [p_high, p_equal_a] and total == 2
    ids, total = _listed(runtime, recommended_only=True, topic_id=topic_b.id)
    assert ids == [p_mixed_high, p_equal_b] and total == 2

    # --- search ------------------------------------------------------------------------
    ids, total = _listed(runtime, low_score_only=True, q="Mixed")
    assert ids == [p_multi_low] and total == 1
    ids, total = _listed(runtime, low_score_only=True, q="Queue")
    assert ids == [p_multi_low, p_low_b_only] and total == 2
    ids, total = _listed(runtime, low_score_only=True, q="Unscored")
    assert ids == [] and total == 0

    # --- journal -----------------------------------------------------------------------
    ids, total = _listed(runtime, low_score_only=True, journal_code="opre")
    assert ids == [p_multi_low, p_low_b_only] and total == 2
    ids, total = _listed(runtime, low_score_only=True, journal_code="mnsc")
    assert ids == [p_low, p_inactive_high_active_low] and total == 2

    # --- days window: online_date >= today - (days - 1) --------------------------------
    ids, total = _listed(runtime, low_score_only=True, days=1)
    assert ids == [] and total == 0  # only today (12-20) would qualify; that paper is non-research
    ids, total = _listed(runtime, low_score_only=True, days=2)
    assert ids == [p_low] and total == 1  # boundary 12-19 included, 12-18 excluded
    ids, total = _listed(runtime, low_score_only=True, days=3)
    assert ids == [p_low, p_multi_low] and total == 2  # boundary 12-18 included, 12-17 excluded
    ids, total = _listed(runtime, low_score_only=True, days=10)
    assert ids == [p_low, p_multi_low, p_inactive_high_active_low, p_low_b_only] and total == 4

    # --- pagination --------------------------------------------------------------------
    ids, total = _listed(runtime, low_score_only=True, page_size=2, page=1)
    assert ids == [p_low, p_multi_low] and total == 4
    ids, total = _listed(runtime, low_score_only=True, page_size=2, page=2)
    assert ids == [p_inactive_high_active_low, p_low_b_only] and total == 4
    ids, total = _listed(runtime, low_score_only=True, page_size=2, page=3)
    assert ids == [] and total == 4
    ids, total = _listed(runtime, low_score_only=True, page_size=2, page=0)
    assert ids == [p_low, p_multi_low] and total == 4  # page is floored to 1

    # --- everything at once ------------------------------------------------------------
    ids, total = _listed(
        runtime,
        low_score_only=True,
        unread_only=True,
        saved_only=True,
        topic_id=topic_b.id,
        q="Mixed",
        journal_code="opre",
        days=3,
    )
    assert ids == [p_multi_low] and total == 1


# ----------------------------------------------------------------- relevance ordering


def test_global_relevance_sort_and_topic_scoped_sort(runtime):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def seen(days: int) -> datetime:
        return base + timedelta(days=days)

    # Insertion order defines ids (and therefore the id-desc tie-breaker).
    g_max_95 = _add_paper(
        runtime, doi="10.1000/b1", title="Global Relevance 95", online_date=date(2026, 12, 1), first_seen_at=seen(0)
    )
    g_max_90 = _add_paper(
        runtime, doi="10.1000/b2", title="Global Relevance 90", online_date=date(2026, 12, 2), first_seen_at=seen(1)
    )
    g_tie_a = _add_paper(
        runtime, doi="10.1000/b3", title="Global Relevance Tie A", online_date=date(2026, 12, 15), first_seen_at=seen(2)
    )
    g_tie_b = _add_paper(
        runtime, doi="10.1000/b4", title="Global Relevance Tie B", online_date=date(2026, 12, 14), first_seen_at=seen(3)
    )
    g_tie_c = _add_paper(
        runtime, doi="10.1000/b5", title="Global Relevance Tie C", online_date=date(2026, 12, 13), first_seen_at=seen(5)
    )
    g_tie_d = _add_paper(
        runtime, doi="10.1000/b6", title="Global Relevance Tie D", online_date=date(2026, 12, 13), first_seen_at=seen(4)
    )
    g_tie_e = _add_paper(
        runtime, doi="10.1000/b7", title="Global Relevance Tie E", online_date=date(2026, 12, 13), first_seen_at=seen(4)
    )
    g_inactive_low = _add_paper(
        runtime,
        doi="10.1000/b8",
        title="Global Relevance Inactive Plus Low",
        online_date=date(2026, 12, 20),
        first_seen_at=seen(6),
    )
    g_inactive_only = _add_paper(
        runtime,
        doi="10.1000/b9",
        title="Global Relevance Inactive Only",
        online_date=date(2026, 12, 19),
        first_seen_at=seen(7),
    )
    g_noscore_late = _add_paper(
        runtime, doi="10.1000/b10", title="Global Relevance Unscored Late", online_date=date(2026, 12, 18), first_seen_at=seen(8)
    )
    g_noscore_early = _add_paper(
        runtime, doi="10.1000/b11", title="Global Relevance Unscored Early", online_date=date(2026, 12, 11), first_seen_at=seen(9)
    )
    g_noscore_null = _add_paper(
        runtime, doi="10.1000/b12", title="Global Relevance Unscored No Date", online_date=None, first_seen_at=seen(10)
    )
    all_ids = [
        g_max_95,
        g_max_90,
        g_tie_a,
        g_tie_b,
        g_tie_c,
        g_tie_d,
        g_tie_e,
        g_inactive_low,
        g_inactive_only,
        g_noscore_late,
        g_noscore_early,
        g_noscore_null,
    ]

    # T1: threshold 80; T2: threshold 90; T3: inactive (its scores must be ignored).
    topic_t1 = _add_topic(runtime, name="Sort Topic One", keyword="zzzsortone", threshold=80)
    topic_t2 = _add_topic(runtime, name="Sort Topic Two", keyword="zzzsorttwo", threshold=90)
    topic_t3 = _add_topic(runtime, name="Sort Topic Inactive", keyword="zzzsortinactive", threshold=50, is_active=False)
    _match(runtime, topic_t1.id, *all_ids)

    _score(runtime, topic_t1.id, g_max_95, 60)
    _score(runtime, topic_t2.id, g_max_95, 95)  # max active = 95
    _score(runtime, topic_t1.id, g_max_90, 90)  # max active = 90
    _score(runtime, topic_t1.id, g_tie_a, 85)
    _score(runtime, topic_t2.id, g_tie_b, 85)  # below T2's 90, but its max active is 85
    _score(runtime, topic_t1.id, g_tie_c, 85)
    _score(runtime, topic_t1.id, g_tie_d, 85)
    _score(runtime, topic_t1.id, g_tie_e, 85)
    _score(runtime, topic_t3.id, g_inactive_low, 99)  # inactive -> ignored
    _score(runtime, topic_t1.id, g_inactive_low, 40)  # max active = 40
    _score(runtime, topic_t3.id, g_inactive_only, 99)  # inactive -> paper has no active score

    global_expected = [
        g_max_95,  # 95
        g_max_90,  # 90
        g_tie_a,  # 85, online 12-15
        g_tie_b,  # 85, online 12-14 (T2 only)
        g_tie_c,  # 85, online 12-13, first_seen later than d/e
        g_tie_e,  # 85, online 12-13, same first_seen as d but higher id
        g_tie_d,  # 85, online 12-13, same first_seen as e but lower id
        g_inactive_low,  # 40 (inactive 99 ignored)
        g_inactive_only,  # unscored: no active score; online 12-19
        g_noscore_late,  # unscored: online 12-18
        g_noscore_early,  # unscored: online 12-11
        g_noscore_null,  # unscored + no online date -> last
    ]
    ids, total = _listed(runtime, sort="relevance")
    assert ids == global_expected and total == 12

    # Global relevance is stable across pages.
    paged: list[int] = []
    for page in (1, 2, 3):
        page_ids, page_total = _listed(runtime, sort="relevance", page_size=5, page=page)
        assert page_total == 12
        paged.extend(page_ids)
    assert paged == global_expected
    ids, total = _listed(runtime, sort="relevance", page_size=5, page=4)
    assert ids == [] and total == 12

    # sort="latest" is unchanged: online_date desc, first_seen_at desc, id desc.
    latest_expected = [
        g_inactive_low,
        g_inactive_only,
        g_noscore_late,
        g_tie_a,
        g_tie_b,
        g_tie_c,
        g_tie_e,
        g_tie_d,
        g_noscore_early,
        g_max_90,
        g_max_95,
        g_noscore_null,
    ]
    ids, total = _listed(runtime, sort="latest")
    assert ids == latest_expected and total == 12

    # With topic_id the existing per-topic ordering is kept: that topic's score desc,
    # then online_date desc, then id desc (no first_seen_at tie-breaker).
    topic_expected = [
        g_max_90,  # T1 90
        g_tie_a,  # T1 85, online 12-15
        g_tie_e,  # T1 85, online 12-13, highest id
        g_tie_d,  # T1 85, online 12-13
        g_tie_c,  # T1 85, online 12-13, lowest id (despite later first_seen)
        g_max_95,  # T1 60
        g_inactive_low,  # T1 40
        g_inactive_only,  # no T1 score, online 12-19
        g_noscore_late,  # no T1 score, online 12-18
        g_tie_b,  # no T1 score, online 12-14
        g_noscore_early,  # no T1 score, online 12-11
        g_noscore_null,  # no T1 score, no online date
    ]
    ids, total = _listed(runtime, sort="relevance", topic_id=topic_t1.id)
    assert ids == topic_expected and total == 12

    # Low-score candidates sorted by global relevance (max active score desc).
    ids, total = _listed(runtime, low_score_only=True, sort="relevance")
    assert ids == [g_tie_b, g_inactive_low] and total == 2
    # The same candidates under sort="latest" are ordered by date instead.
    ids, total = _listed(runtime, low_score_only=True, sort="latest")
    assert ids == [g_inactive_low, g_tie_b] and total == 2

    # Low-score + topic-scoped relevance uses that topic's score (g_tie_b has no T1 score).
    ids, total = _listed(runtime, low_score_only=True, sort="relevance", topic_id=topic_t1.id)
    assert ids == [g_inactive_low, g_tie_b] and total == 2

    # Recommended-only sorted by global relevance: T2 95, T1 90, then T1 85 ties.
    ids, total = _listed(runtime, recommended_only=True, sort="relevance")
    assert ids == [g_max_95, g_max_90, g_tie_a, g_tie_c, g_tie_e, g_tie_d] and total == 6

    # Combining global relevance with unread_only: the read top paper drops out.
    _set_read(runtime, g_max_95, is_read=True)
    ids, total = _listed(runtime, sort="relevance", unread_only=True)
    assert ids == global_expected[1:] and total == 11
    ids, total = _listed(runtime, sort="relevance", read_only=True)
    assert ids == [g_max_95] and total == 1


# --------------------------------------------------------------------- set_read_many


def _state_rows(runtime) -> dict[int, tuple[object, object, object]]:
    with runtime.session() as session:
        rows = session.scalars(select(PaperUserState).order_by(PaperUserState.paper_id)).all()
        return {row.paper_id: (row.read_at, row.saved_at, row.updated_at) for row in rows}


def test_set_read_many_dedupes_missing_and_preserves_saved(runtime):
    p1 = _add_paper(runtime, doi="10.1000/c1", title="Batch Read One", online_date=date(2026, 12, 18))
    p2 = _add_paper(runtime, doi="10.1000/c2", title="Batch Read Saved", online_date=date(2026, 12, 17))
    p3 = _add_paper(runtime, doi="10.1000/c3", title="Batch Read Already Read", online_date=date(2026, 12, 16))
    p4 = _add_paper(runtime, doi="10.1000/c4", title="Batch Read Later", online_date=date(2026, 12, 15))

    saved_at_p2 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    saved_at_p3 = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
    read_at_p3 = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
    with runtime.session() as session:
        session.add_all(
            [
                PaperUserState(paper_id=p2, read_at=None, saved_at=saved_at_p2, updated_at=saved_at_p2),
                PaperUserState(paper_id=p3, read_at=read_at_p3, saved_at=saved_at_p3, updated_at=read_at_p3),
            ]
        )
        session.commit()

    library = runtime.library
    assert library is not None
    before = _state_rows(runtime)
    saved_before_p2 = before[p2][1]
    saved_before_p3 = before[p3][1]
    read_before_p3 = before[p3][0]
    assert saved_before_p2 is not None and saved_before_p3 is not None and read_before_p3 is not None
    assert set(before) == {p2, p3}

    # Empty inputs are a no-op: 0, no error, no transaction/commit.
    with _commit_counter() as commits:
        assert library.set_read_many([]) == 0
        assert library.set_read_many(iter(())) == 0
    assert commits == []
    assert _state_rows(runtime) == before

    # Duplicates collapse; missing ids are ignored; one commit for the whole batch.
    with _commit_counter() as commits:
        updated = library.set_read_many([p1, p1, p2, 999999, 888888])
    assert updated == 2
    assert len(commits) == 1

    rows = _state_rows(runtime)
    assert set(rows) == {p1, p2, p3}
    assert rows[p1][0] is not None and rows[p1][1] is None
    assert rows[p2][0] is not None and rows[p2][1] == saved_before_p2
    # p3 was not part of the call and stays untouched.
    assert rows[p3][0] == read_before_p3 and rows[p3][1] == saved_before_p3
    assert p4 not in rows

    # Missing ids alone: 0 and no commit (not even an empty transaction).
    with _commit_counter() as commits:
        assert library.set_read_many([999999, 888888, 999999]) == 0
    assert commits == []
    assert _state_rows(runtime) == rows

    # Bulk mark unread (generator input, duplicates, missing): saved_at survives.
    with _commit_counter() as commits:
        updated = library.set_read_many((pid for pid in [p1, p2, p3, p3, 999999]), is_read=False)
    assert updated == 3
    assert len(commits) == 1

    rows = _state_rows(runtime)
    assert set(rows) == {p1, p2, p3}
    assert rows[p1][0] is None and rows[p1][1] is None
    assert rows[p2][0] is None and rows[p2][1] == saved_before_p2
    assert rows[p3][0] is None and rows[p3][1] == saved_before_p3

    # Generator input re-marks a saved paper and a previously read paper in one transaction.
    with _commit_counter() as commits:
        updated = library.set_read_many(pid for pid in [p4, p4, p3, 999999, 888888])
    assert updated == 2
    assert len(commits) == 1

    rows = _state_rows(runtime)
    assert set(rows) == {p1, p2, p3, p4}
    assert rows[p4][0] is not None and rows[p4][1] is None
    assert rows[p3][0] is not None and rows[p3][1] == saved_before_p3
    assert rows[p2][0] is None and rows[p2][1] == saved_before_p2
    assert rows[p1][0] is None

    # A paper already in the target state is still written, and therefore counted.
    with _commit_counter() as commits:
        assert library.set_read_many([p3], is_read=True) == 1
    assert len(commits) == 1

    # Favorites bookkeeping is untouched by read-state batches.
    with runtime.session() as session:
        saved_stats = get_saved_stats(session)
    assert saved_stats.total == 2
    assert saved_stats.read == 1 and saved_stats.unread == 1


# -------------------------------------------------------------------- queue counters


def test_get_queue_counts_boundaries_and_matches_list_totals(runtime):
    today = TODAY
    topic_one = _add_topic(runtime, name="Count Topic One", keyword="zzzcountone", threshold=80)
    topic_two = _add_topic(runtime, name="Count Topic Two", keyword="zzzcounttwo", threshold=60)
    topic_off = _add_topic(runtime, name="Count Topic Inactive", keyword="zzzcountoff", threshold=50, is_active=False)

    # online_date values straddle the 30-day window [2026-11-21, 2026-12-20].
    p_boundary = _add_paper(runtime, doi="10.1000/d1", title="Count Boundary Recent", online_date=date(2026, 11, 21))
    p_old = _add_paper(runtime, doi="10.1000/d2", title="Count Old Recommended", online_date=date(2026, 11, 20))
    p_recent_read = _add_paper(runtime, doi="10.1000/d3", title="Count Recent Read", online_date=date(2026, 12, 19))
    p_mixed = _add_paper(runtime, doi="10.1000/d4", title="Count Mixed Topics", online_date=date(2026, 12, 18))
    p_low_old = _add_paper(runtime, doi="10.1000/d5", title="Count Low Old", online_date=date(2026, 10, 1))
    p_low_read = _add_paper(runtime, doi="10.1000/d6", title="Count Low Read", online_date=date(2026, 12, 17))
    p_inactive_only = _add_paper(runtime, doi="10.1000/d7", title="Count Inactive Only", online_date=date(2026, 12, 17))
    p_inactive_low = _add_paper(
        runtime, doi="10.1000/d8", title="Count Inactive High Active Low", online_date=date(2026, 12, 17)
    )
    _add_paper(runtime, doi="10.1000/d9", title="Count No Score", online_date=date(2026, 12, 17))
    p_nonresearch_high = _add_paper(
        runtime, doi="10.1000/d10", title="Count Non Research High", online_date=date(2026, 12, 20), is_research=False
    )
    p_nonresearch_low = _add_paper(
        runtime, doi="10.1000/d11", title="Count Non Research Low", online_date=date(2026, 12, 20), is_research=False
    )
    _add_paper(runtime, doi="10.1000/d12", title="Count Today Plain", online_date=date(2026, 12, 20))
    p_today_high = _add_paper(runtime, doi="10.1000/d13", title="Count Today High", online_date=date(2026, 12, 20))
    p_today_high_read = _add_paper(
        runtime, doi="10.1000/d14", title="Count Today High Read", online_date=date(2026, 12, 20)
    )
    p_null_date = _add_paper(runtime, doi="10.1000/d15", title="Count Recommended No Date", online_date=None)

    _score(runtime, topic_one.id, p_boundary, 80)  # exactly at threshold
    _score(runtime, topic_two.id, p_old, 60)  # exactly at T2's lower threshold
    _score(runtime, topic_one.id, p_recent_read, 95)
    _score(runtime, topic_one.id, p_mixed, 70)  # below T1's 80 ...
    _score(runtime, topic_two.id, p_mixed, 65)  # ... but reaches T2's 60 -> recommended
    _score(runtime, topic_one.id, p_low_old, 70)  # 70 would pass T2, but this is on T1
    _score(runtime, topic_two.id, p_low_old, 55)  # below both -> low, old
    _score(runtime, topic_one.id, p_low_read, 50)  # low but read
    _score(runtime, topic_off.id, p_inactive_only, 99)  # inactive only -> nothing
    _score(runtime, topic_off.id, p_inactive_low, 99)  # inactive -> ignored
    _score(runtime, topic_one.id, p_inactive_low, 40)  # active low -> low
    _score(runtime, topic_one.id, p_nonresearch_high, 95)  # non-research -> excluded everywhere
    _score(runtime, topic_one.id, p_nonresearch_low, 30)  # non-research low -> excluded
    _score(runtime, topic_one.id, p_today_high, 90)
    _score(runtime, topic_one.id, p_today_high_read, 90)
    _score(runtime, topic_one.id, p_null_date, 85)

    _set_read(runtime, p_recent_read, is_read=True)
    _set_read(runtime, p_low_read, is_read=True)
    _set_read(runtime, p_today_high_read, is_read=True)

    with runtime.session() as session:
        counts = get_queue_counts(session, today=today)
        assert isinstance(counts, QueueCounts)
        assert counts == QueueCounts(
            recommended_unread_recent=3,  # p_boundary, p_mixed, p_today_high
            recommended_unread_all=5,  # + p_old, p_null_date
            low_unread=2,  # p_low_old, p_inactive_low
            today_new=3,  # p_today_plain, p_today_high, p_today_high_read
        )
        # The helper must stay a pure COUNT path: no Paper ORM instances loaded.
        assert len(session.identity_map) == 0

        # Each badge agrees with the list total produced by the same predicate.
        def _total(**kwargs) -> int:
            _items, total = list_papers(session, today=today, **kwargs)
            return total

        assert counts.recommended_unread_recent == _total(
            days=30, unread_only=True, recommended_only=True, include_non_research=False
        )
        assert counts.recommended_unread_all == _total(
            unread_only=True, recommended_only=True, include_non_research=False
        )
        assert counts.low_unread == _total(unread_only=True, low_score_only=True, include_non_research=False)
        assert counts.today_new == get_feed_stats(session, today=today).today_new

        # recent_days boundaries: window start is today - (recent_days - 1).
        assert get_queue_counts(session, today=today, recent_days=1) == QueueCounts(
            recommended_unread_recent=1,  # only today's qualifying unread paper
            recommended_unread_all=5,
            low_unread=2,
            today_new=3,
        )
        assert get_queue_counts(session, today=today, recent_days=0).recommended_unread_recent == 1  # floor: today
        assert get_queue_counts(session, today=today, recent_days=2).recommended_unread_recent == 1
        # 31 days moves the start to 11-20, so p_old joins the recent queue.
        assert get_queue_counts(session, today=today, recent_days=31) == QueueCounts(
            recommended_unread_recent=4,
            recommended_unread_all=5,
            low_unread=2,
            today_new=3,
        )
        # Unread-only queues: marking a recommended recent paper read drops it from both.
        _set_read(runtime, p_today_high, is_read=True)
        after_read = get_queue_counts(session, today=today)
        assert after_read.recommended_unread_recent == 2
        assert after_read.recommended_unread_all == 4
        assert after_read.low_unread == 2
        assert after_read.today_new == 3  # today_new ignores read state, same as get_feed_stats


def test_get_queue_counts_empty_database(runtime):
    with runtime.session() as session:
        assert get_queue_counts(session, today=TODAY) == QueueCounts(
            recommended_unread_recent=0,
            recommended_unread_all=0,
            low_unread=0,
            today_new=0,
        )

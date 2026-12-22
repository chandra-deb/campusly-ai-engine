"""Tests for deterministic validate_answer and cams-h5-aligned build_message_metadata."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from campusly_ai.agents import copy as assistant_copy
from campusly_ai.agents.context import EscalationView, KnowledgeView, QuestionContext
from campusly_ai.agents.decisions import AnswerDecision, Outcome, SourceRef, SuggestionItem
from campusly_ai.agents.validation import build_message_metadata, validate_answer
from campusly_ai.core.models import PublicActivity
from campusly_ai.messaging.models import ChatMessage, validate_metadata

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)


def _ctx(
    *,
    covered: list[PublicActivity] | None = None,
    knowledge: list[KnowledgeView] | None = None,
    org_knowledge: list[KnowledgeView] | None = None,
    open_questions: list[EscalationView] | None = None,
    open_conflicts: list[EscalationView] | None = None,
) -> QuestionContext:
    q = ChatMessage(id=uuid4(), seq=1, sender="human:u1", created_at=T0, text="Question?")
    return QuestionContext(
        org_id="org-cess",
        group_id="grp-1",
        asker_sub="u1",
        asker_name="Aisha",
        question=[q],
        recent=[q],
        covered=covered
        if covered is not None
        else [PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")],
        unpublished_ids=[],
        knowledge=knowledge or [],
        org_knowledge=org_knowledge or [],
        open_questions=open_questions or [],
        open_conflicts=open_conflicts or [],
    )


def test_answer_without_sources_downgrades_to_passed_on() -> None:
    decision = AnswerDecision(outcome=Outcome.ANSWER, topic="laptop", reply_text="Maybe yes")
    validated = validate_answer(decision, _ctx(), looked_up={})
    assert validated.outcome == Outcome.PASSED_ON
    assert validated.reply_text == assistant_copy.PASSED_ON


def test_foreign_knowledge_rejected_and_same_org_shared_without_message_id() -> None:
    local_k = KnowledgeView(
        id=1,
        group_id="grp-1",
        group_name=None,
        activity_id=101,
        topic="laptop",
        statement="Bring a charger too",
        status="answer",
        source_message_id=uuid4(),
        author_name="Chandra",
        stated_at=T0,
    )
    sibling_k = KnowledgeView(
        id=2,
        group_id="grp-2",
        group_name="Code Sprint 2026",
        activity_id=101,
        topic="java",
        statement="Java is fine",
        status="answer",
        source_message_id=uuid4(),
        author_name="Chandra",
        stated_at=T0,
    )
    ctx = _ctx(knowledge=[local_k], org_knowledge=[sibling_k])

    # Unknown/foreign org knowledge id 999 -> PASSED_ON
    bad = validate_answer(
        AnswerDecision(
            outcome=Outcome.ANSWER,
            topic="secret",
            reply_text="Leaked",
            sources=[SourceRef(kind="knowledge", ref=999)],
        ),
        ctx,
        looked_up={},
    )
    assert bad.outcome == Outcome.PASSED_ON

    # Same-org sibling knowledge is valid AND metadata omits sibling's messageId!
    good = validate_answer(
        AnswerDecision(
            outcome=Outcome.ANSWER,
            topic="java",
            activity_id=101,
            reply_text="Java is fine.",
            sources=[SourceRef(kind="knowledge", ref=2)],
        ),
        ctx,
        looked_up={},
    )
    assert good.outcome == Outcome.ANSWER
    meta = build_message_metadata(good, ctx, looked_up={})
    validate_metadata(meta)
    assert meta["outcome"] == "answer"
    assert meta["headline"] == "Answer"
    assert meta["body"] == "Java is fine."
    assert len(meta["sources"]) == 1
    assert "messageId" not in meta["sources"][0]
    assert "Chandra" in meta["sources"][0]["label"]

    # Local group knowledge DOES include messageId jump link
    local_dec = validate_answer(
        AnswerDecision(
            outcome=Outcome.ANSWER,
            topic="laptop",
            reply_text="Bring a charger.",
            sources=[SourceRef(kind="knowledge", ref=1)],
        ),
        ctx,
        looked_up={},
    )
    local_meta = build_message_metadata(local_dec, ctx, looked_up={})
    assert local_meta["sources"][0]["messageId"] == str(local_k.source_message_id)


def test_conflicted_knowledge_forces_confirming() -> None:
    k = KnowledgeView(
        id=5,
        group_id="grp-1",
        group_name=None,
        activity_id=101,
        topic="deadline",
        statement="Thursday",
        status="answer",
        source_message_id=uuid4(),
        author_name="Chandra",
        stated_at=T0,
    )
    conf = EscalationView(
        id=9,
        kind="conflict",
        topic="deadline",
        message_id=uuid4(),
        message_seq=3,
        activity_id=101,
        knowledge_item_ids=[5],
    )
    ctx = _ctx(knowledge=[k], open_conflicts=[conf])
    res = validate_answer(
        AnswerDecision(
            outcome=Outcome.ANSWER,
            topic="deadline",
            reply_text="Thursday",
            sources=[SourceRef(kind="knowledge", ref=5)],
        ),
        ctx,
        looked_up={},
    )
    assert res.outcome == Outcome.CONFIRMING
    assert res.reply_text == assistant_copy.CONFIRMING


def test_other_org_activity_rules_and_fixed_outcomes() -> None:
    debate = PublicActivity(id=201, org_id="org-debate", title="Debate Cup", status="PUBLISHED")
    ctx = _ctx()

    # Answer about other org -> PUBLIC_ONLY + suffix
    ans = validate_answer(
        AnswerDecision(
            outcome=Outcome.ANSWER,
            topic="registration",
            activity_id=201,
            reply_text="Closes Dec 25.",
            sources=[SourceRef(kind="activity", ref=201)],
        ),
        ctx,
        looked_up={201: debate},
    )
    assert ans.outcome == Outcome.PUBLIC_ONLY
    assert assistant_copy.PUBLIC_ONLY_SUFFIX in (ans.reply_text or "")

    # Passed on about other org -> PUBLIC_UNKNOWN (never escalates to our leaders!)
    unk = validate_answer(
        AnswerDecision(outcome=Outcome.PASSED_ON, topic="dress", activity_id=201),
        ctx,
        looked_up={201: debate},
    )
    assert unk.outcome == Outcome.PUBLIC_ONLY
    assert "Debate Cup" in (unk.reply_text or "")

    # Personal status & decline always get fixed copy and zero sources
    ps = validate_answer(
        AnswerDecision(
            outcome=Outcome.PERSONAL_STATUS,
            topic="status",
            reply_text="You are registered!",
            sources=[SourceRef(kind="activity", ref=101)],
        ),
        ctx,
        looked_up={},
    )
    assert ps.reply_text == assistant_copy.PERSONAL_STATUS
    assert ps.sources == []

    # Choose-activity requires >= 2 covered activities
    choose_one = validate_answer(
        AnswerDecision(
            outcome=Outcome.CHOOSE_ACTIVITY,
            topic="venue",
            reply_text="Which one?",
            suggestions=[SuggestionItem(label="Code Sprint", message="Venue for Code Sprint?")],
        ),
        ctx,
        looked_up={},
    )
    assert choose_one.outcome == Outcome.PASSED_ON

    ctx_two = _ctx(
        covered=[
            PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED"),
            PublicActivity(id=102, org_id="org-cess", title="Finals", status="PUBLISHED"),
        ]
    )
    choose_two = validate_answer(
        AnswerDecision(
            outcome=Outcome.CHOOSE_ACTIVITY,
            topic="venue",
            reply_text="Which activity are you asking about?",
            suggestions=[SuggestionItem(label="Code Sprint", message="Venue for Code Sprint?")],
        ),
        ctx_two,
        looked_up={},
    )
    assert choose_two.outcome == Outcome.CHOOSE_ACTIVITY
    meta = build_message_metadata(choose_two, ctx_two, looked_up={})
    assert meta["outcome"] == "choose-activity"
    assert meta["suggestions"] == [{"label": "Code Sprint", "message": "Venue for Code Sprint?"}]


def test_manual_local_knowledge_citation_omits_message_id() -> None:
    manual_k = KnowledgeView(
        id=42,
        group_id="grp-1",
        group_name=None,
        activity_id=101,
        topic="snacks",
        statement="Lunch and snacks are included.",
        status="answer",
        source_message_id=None,
        author_name="Chandra",
        stated_at=T0,
    )
    ctx = _ctx(knowledge=[manual_k])
    dec = validate_answer(
        AnswerDecision(
            outcome=Outcome.ANSWER,
            topic="snacks",
            activity_id=101,
            reply_text="Lunch and snacks are included.",
            sources=[SourceRef(kind="knowledge", ref=42)],
        ),
        ctx,
        looked_up={},
    )
    assert dec.outcome == Outcome.ANSWER
    meta = build_message_metadata(dec, ctx, looked_up={})
    validate_metadata(meta)
    assert len(meta["sources"]) == 1
    assert meta["sources"][0] == {"label": "Chandra · 22 Dec"}
    assert "messageId" not in meta["sources"][0]

"""Deterministic answer validation and cams-h5-aligned Messaging metadata serialization."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from campusly_ai.agents import copy as assistant_copy
from campusly_ai.agents.context import KnowledgeView, QuestionContext
from campusly_ai.agents.decisions import AnswerDecision, Outcome, SourceRef
from campusly_ai.core.models import PublicActivity
from campusly_ai.messaging.models import validate_metadata

MAX_REPLY_CHARS = 600


def truncate_text(text: str, limit: int = MAX_REPLY_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def format_short_date(item: KnowledgeView) -> str:
    return f"{item.stated_at.day} {item.stated_at.strftime('%b')}"


_truncate = truncate_text
_format_short_date = format_short_date


def validate_answer(
    decision: AnswerDecision,
    ctx: QuestionContext,
    *,
    looked_up: Mapping[int, PublicActivity],
) -> AnswerDecision:
    """Validate and normalize a model's AnswerDecision strictly against trusted context.

    Never invents facts; downgrades ungrounded or invalid citations to PASSED_ON
    (or PUBLIC_ONLY with PUBLIC_UNKNOWN for another org's published activity).
    """
    if decision.outcome == Outcome.SILENT:
        return AnswerDecision(outcome=Outcome.SILENT, topic=decision.topic)

    if decision.outcome == Outcome.PERSONAL_STATUS:
        return AnswerDecision(
            outcome=Outcome.PERSONAL_STATUS,
            topic=decision.topic,
            reply_text=assistant_copy.PERSONAL_STATUS,
            sources=[],
        )

    if decision.outcome == Outcome.DECLINE:
        return AnswerDecision(
            outcome=Outcome.DECLINE,
            topic=decision.topic,
            reply_text=assistant_copy.DECLINE,
            sources=[],
        )

    covered_by_id = {a.id: a for a in ctx.covered}
    all_activities: dict[int, PublicActivity] = {**covered_by_id, **looked_up}
    valid_knowledge: dict[int, KnowledgeView] = {
        k.id: k for k in [*ctx.knowledge, *ctx.org_knowledge]
    }
    conflicted_item_ids: set[int] = set()
    open_conflict_topics: set[str] = set()
    for conf in ctx.open_conflicts:
        conflicted_item_ids.update(conf.knowledge_item_ids)
        open_conflict_topics.add(conf.topic.strip().lower())
    open_question_ids = {q.id for q in ctx.open_questions}

    target_activity = (
        all_activities.get(decision.activity_id) if decision.activity_id is not None else None
    )
    is_other_org_activity = target_activity is not None and target_activity.org_id != ctx.org_id

    def _fallback_passed_on() -> AnswerDecision:
        if is_other_org_activity and target_activity is not None:
            return AnswerDecision(
                outcome=Outcome.PUBLIC_ONLY,
                topic=decision.topic,
                activity_id=target_activity.id,
                reply_text=assistant_copy.PUBLIC_UNKNOWN.format(title=target_activity.title),
                sources=[SourceRef(kind="activity", ref=target_activity.id)],
            )
        return AnswerDecision(
            outcome=Outcome.PASSED_ON,
            topic=decision.topic,
            activity_id=decision.activity_id if decision.activity_id in covered_by_id else None,
            reply_text=assistant_copy.PASSED_ON,
            sources=[],
        )

    if decision.outcome == Outcome.PASSED_ON:
        return _fallback_passed_on()

    if decision.outcome == Outcome.ALREADY_ESCALATED:
        if decision.escalation_id is None or decision.escalation_id not in open_question_ids:
            return _fallback_passed_on()
        return AnswerDecision(
            outcome=Outcome.ALREADY_ESCALATED,
            topic=decision.topic,
            activity_id=decision.activity_id if decision.activity_id in all_activities else None,
            reply_text=assistant_copy.ALREADY_ESCALATED,
            escalation_id=decision.escalation_id,
            sources=[],
        )

    if decision.outcome == Outcome.CONFIRMING:
        cited_k_ids = {s.ref for s in decision.sources if s.kind == "knowledge"}
        topic_match = decision.topic.strip().lower() in open_conflict_topics
        if not ctx.open_conflicts or (not (cited_k_ids & conflicted_item_ids) and not topic_match):
            return _fallback_passed_on()
        return AnswerDecision(
            outcome=Outcome.CONFIRMING,
            topic=decision.topic,
            activity_id=decision.activity_id if decision.activity_id in all_activities else None,
            reply_text=assistant_copy.CONFIRMING,
            sources=[],
        )

    if decision.outcome == Outcome.UNDECIDED:
        pending_sources = [
            s
            for s in decision.sources
            if s.kind == "knowledge"
            and s.ref in valid_knowledge
            and valid_knowledge[s.ref].status == "pending"
        ]
        if not pending_sources:
            return _fallback_passed_on()
        return AnswerDecision(
            outcome=Outcome.UNDECIDED,
            topic=decision.topic,
            activity_id=decision.activity_id if decision.activity_id in all_activities else None,
            reply_text=assistant_copy.NOT_DECIDED,
            sources=pending_sources,
        )

    if decision.outcome == Outcome.CHOOSE_ACTIVITY:
        if len(ctx.covered) < 2 or not decision.reply_text or not decision.reply_text.strip():
            return _fallback_passed_on()
        return AnswerDecision(
            outcome=Outcome.CHOOSE_ACTIVITY,
            topic=decision.topic,
            reply_text=_truncate(decision.reply_text),
            sources=[],
            suggestions=decision.suggestions[:4],
        )

    # ANSWER or PUBLIC_ONLY
    if not decision.reply_text or not decision.reply_text.strip() or not decision.sources:
        return _fallback_passed_on()

    validated_sources: list[SourceRef] = []
    cites_other_org_activity = is_other_org_activity
    for src in decision.sources:
        if src.kind == "activity":
            act = all_activities.get(src.ref)
            if act is None:
                return _fallback_passed_on()
            if act.org_id != ctx.org_id:
                cites_other_org_activity = True
            validated_sources.append(src)
        elif src.kind == "knowledge":
            item = valid_knowledge.get(src.ref)
            if item is None:
                return _fallback_passed_on()
            if item.id in conflicted_item_ids:
                return AnswerDecision(
                    outcome=Outcome.CONFIRMING,
                    topic=decision.topic,
                    activity_id=(
                        decision.activity_id if decision.activity_id in all_activities else None
                    ),
                    reply_text=assistant_copy.CONFIRMING,
                    sources=[],
                )
            validated_sources.append(src)

    if cites_other_org_activity:
        # Other-org answers may only cite public activity sources, never our org's knowledge.
        activity_only = [s for s in validated_sources if s.kind == "activity"]
        if not activity_only:
            return _fallback_passed_on()
        text = decision.reply_text.strip()
        if assistant_copy.PUBLIC_ONLY_SUFFIX not in text:
            text = f"{text} {assistant_copy.PUBLIC_ONLY_SUFFIX}"
        return AnswerDecision(
            outcome=Outcome.PUBLIC_ONLY,
            topic=decision.topic,
            activity_id=decision.activity_id if decision.activity_id in all_activities else None,
            reply_text=_truncate(text),
            sources=activity_only,
        )

    final_outcome = (
        Outcome.PUBLIC_ONLY if decision.outcome == Outcome.PUBLIC_ONLY else Outcome.ANSWER
    )
    text = decision.reply_text.strip()
    if final_outcome == Outcome.PUBLIC_ONLY and assistant_copy.PUBLIC_ONLY_SUFFIX not in text:
        text = f"{text} {assistant_copy.PUBLIC_ONLY_SUFFIX}"

    return AnswerDecision(
        outcome=final_outcome,
        topic=decision.topic,
        activity_id=decision.activity_id if decision.activity_id in all_activities else None,
        reply_text=_truncate(text),
        sources=validated_sources,
        suggestions=decision.suggestions[:4],
    )


def build_message_metadata(
    decision: AnswerDecision,
    ctx: QuestionContext,
    *,
    looked_up: Mapping[int, PublicActivity],
) -> dict[str, Any]:
    """Serialize a validated AnswerDecision into Messaging's bounded metadata JSON for cams-h5."""
    all_activities: dict[int, PublicActivity] = {
        **{a.id: a for a in ctx.covered},
        **looked_up,
    }
    local_knowledge = {k.id: k for k in ctx.knowledge}
    org_knowledge = {k.id: k for k in ctx.org_knowledge}

    sources_wire: list[dict[str, Any]] = []
    seen_labels: set[str] = set()
    for src in decision.sources[:6]:
        if src.kind == "activity":
            act = all_activities.get(src.ref)
            if act is None:
                continue
            label = f"From {act.title}" if len(ctx.covered) != 1 else "From the activity page"
            if label in seen_labels:
                continue
            seen_labels.add(label)
            sources_wire.append({"label": label[:80], "activityId": act.id})
        elif src.kind == "knowledge":
            local_item = local_knowledge.get(src.ref)
            if local_item is not None:
                author = local_item.author_name or assistant_copy.UNKNOWN_NAME
                label = f"{author} · {_format_short_date(local_item)}"
                if label in seen_labels:
                    continue
                seen_labels.add(label)
                # In-room messageId jump link ONLY for chat-sourced knowledge in THIS group!
                source_entry: dict[str, Any] = {"label": label[:80]}
                if local_item.source_message_id is not None:
                    source_entry["messageId"] = str(local_item.source_message_id)
                sources_wire.append(source_entry)
            else:
                org_item = org_knowledge.get(src.ref)
                if org_item is None:
                    continue
                author = org_item.author_name or assistant_copy.UNKNOWN_NAME
                grp_suffix = f" · {org_item.group_name}" if org_item.group_name else ""
                label = f"{author} · {_format_short_date(org_item)}{grp_suffix}"
                if label in seen_labels:
                    continue
                seen_labels.add(label)
                # NEVER attach another group's messageId!
                sources_wire.append({"label": label[:80]})

    suggestions_wire = [
        {"label": s.label[:60], "message": s.message[:200]} for s in decision.suggestions[:4]
    ]

    body = (decision.reply_text or "").strip()
    metadata: dict[str, Any] = {
        "v": 1,
        "outcome": decision.outcome.value,
        "headline": assistant_copy.OUTCOME_HEADLINES.get(decision.outcome, "Assistant"),
        "body": body,
        "sources": sources_wire,
        "suggestions": suggestions_wire,
    }
    if decision.topic:
        metadata["topic"] = decision.topic[:80]
    if decision.activity_id is not None:
        metadata["activityId"] = decision.activity_id

    validate_metadata(metadata)
    return metadata

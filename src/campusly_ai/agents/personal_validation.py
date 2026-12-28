"""Deterministic V2 Personal Assistant validators and Messaging metadata v2 builders."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from campusly_ai.agents.personal_models import (
    PersonalSuggestion,
    ReportMetric,
)
from campusly_ai.core.v2_models import (
    AddOrgGroupLeaderAction,
    AddOrgMemberAction,
    AssignActingPresidentAction,
    AssignSessionVolunteersAction,
    ProposalOrigin,
    RemoveOrgMemberAction,
    RevokeActingPresidentAction,
    ScheduleActionAction,
    StudentSearchItem,
    UpdateOrgMemberPowersAction,
    UpdateOrgMemberTitleAction,
    V2Action,
)
from campusly_ai.messaging.models import MAX_METADATA_BYTES, ChatMessage, validate_metadata

MAX_V2_BODY_CHARS = 800
MAX_V2_HEADLINE_CHARS = 80
MAX_V2_SUMMARY_CHARS = 200
MAX_V2_SUGGESTIONS = 4
MAX_V2_METRICS = 8


def _truncate(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _serialize_suggestions(
    suggestions: Sequence[PersonalSuggestion],
    *,
    max_items: int = MAX_V2_SUGGESTIONS,
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen_labels: set[str] = set()
    for item in suggestions:
        label = _truncate(item.label, 80)
        message = _truncate(item.message, 240)
        if not label or not message or label in seen_labels:
            continue
        seen_labels.add(label)
        out.append({"label": label, "message": message})
        if len(out) >= max_items:
            break
    return out


def _fit_metadata_budget(metadata: dict[str, Any]) -> dict[str, Any]:
    """Ensure metadata obeys Messaging Schema v6 4096-byte / depth-6 / no-float bounds."""

    def _byte_len(obj: dict[str, Any]) -> int:
        return len(
            json.dumps(
                obj,
                separators=(",", ":"),
                ensure_ascii=False,
                sort_keys=True,
                allow_nan=False,
            ).encode("utf-8")
        )

    if _byte_len(metadata) > MAX_METADATA_BYTES:
        # Progressively trim suggestions, metrics, requester name, summary, and body
        # while preserving card pointers.
        if "suggestions" in metadata and metadata["suggestions"]:
            metadata["suggestions"] = metadata["suggestions"][:2]
        if _byte_len(metadata) > MAX_METADATA_BYTES and "suggestions" in metadata:
            metadata["suggestions"] = []
        if _byte_len(metadata) > MAX_METADATA_BYTES and "metrics" in metadata:
            metadata["metrics"] = metadata["metrics"][:4]
        if _byte_len(metadata) > MAX_METADATA_BYTES and isinstance(
            metadata.get("requestedByName"), str
        ):
            metadata["requestedByName"] = _truncate(metadata["requestedByName"], 48)
        if _byte_len(metadata) > MAX_METADATA_BYTES and isinstance(metadata.get("summary"), str):
            metadata["summary"] = _truncate(metadata["summary"], 120)
        if _byte_len(metadata) > MAX_METADATA_BYTES and isinstance(metadata.get("body"), str):
            metadata["body"] = _truncate(metadata["body"], 300)

    validate_metadata(metadata)
    return metadata


def build_v2_proposal_metadata(
    *,
    headline: str,
    body: str,
    proposal_id: str | UUID,
    revision: int,
    proposal_kind: str,
    summary: str,
    suggestions: Sequence[PersonalSuggestion] = (),
    origin: ProposalOrigin = "self",
    requested_by_name: str | None = None,
) -> dict[str, Any]:
    """Build Messaging Schema v6-validated `metadata` v2 (`kind: 'proposal'`)."""
    metadata: dict[str, Any] = {
        "v": 2,
        "kind": "proposal",
        "headline": _truncate(headline or "Review proposal", MAX_V2_HEADLINE_CHARS),
        "body": _truncate(body, MAX_V2_BODY_CHARS),
        "proposalId": str(proposal_id),
        "revision": int(revision),
        "proposalKind": _truncate(proposal_kind, 64),
        "summary": _truncate(summary, MAX_V2_SUMMARY_CHARS),
        "suggestions": _serialize_suggestions(suggestions),
    }
    if origin == "member_request":
        metadata["origin"] = "member_request"
        if requested_by_name and requested_by_name.strip():
            metadata["requestedByName"] = _truncate(requested_by_name, 80)
    return _fit_metadata_budget(metadata)


def build_v2_report_metadata(
    *,
    headline: str,
    body: str,
    report_type: str,
    metrics: Sequence[ReportMetric],
    activity_id: int | None = None,
    suggestions: Sequence[PersonalSuggestion] = (),
) -> dict[str, Any]:
    """Build Messaging Schema v6-validated `metadata` v2 (`kind: 'report'`, zero floats)."""
    metrics_wire = [
        {"label": _truncate(m.label, 60), "value": _truncate(str(m.value), 80)}
        for m in metrics[:MAX_V2_METRICS]
    ]
    metadata: dict[str, Any] = {
        "v": 2,
        "kind": "report",
        "headline": _truncate(headline or "Attendance report", MAX_V2_HEADLINE_CHARS),
        "body": _truncate(body, MAX_V2_BODY_CHARS),
        "reportType": _truncate(report_type or "attendance", 40),
        "metrics": metrics_wire,
        "suggestions": _serialize_suggestions(suggestions),
    }
    if activity_id is not None:
        metadata["activityId"] = int(activity_id)
    return _fit_metadata_budget(metadata)


def build_v2_reply_metadata(
    *,
    headline: str,
    body: str,
    activity_id: int | None = None,
    proposal_id: str | UUID | None = None,
    scheduled_action_id: str | UUID | None = None,
    suggestions: Sequence[PersonalSuggestion] = (),
) -> dict[str, Any]:
    """Build Messaging Schema v6-validated `metadata` v2 (`kind: 'reply'`)."""
    metadata: dict[str, Any] = {
        "v": 2,
        "kind": "reply",
        "headline": _truncate(headline or "Campusly Assistant", MAX_V2_HEADLINE_CHARS),
        "body": _truncate(body, MAX_V2_BODY_CHARS),
        "activityId": int(activity_id) if activity_id is not None else None,
        "proposalId": str(proposal_id) if proposal_id is not None else None,
        "suggestions": _serialize_suggestions(suggestions),
    }
    if scheduled_action_id is not None:
        cleaned_sid = str(scheduled_action_id).strip()
        if cleaned_sid:
            metadata["scheduledActionId"] = cleaned_sid
    return _fit_metadata_budget(metadata)


def check_ambiguous_volunteer_selection(
    actions: Sequence[V2Action],
    *,
    search_results_by_query: Mapping[str, Sequence[StudentSearchItem]],
    user_messages: Sequence[ChatMessage],
    recent_messages: Sequence[ChatMessage],
    existing_proposal_student_ids: frozenset[int] = frozenset(),
) -> tuple[str, list[PersonalSuggestion]] | None:
    """Deterministically block silently guessing a volunteer when `search_students` was ambiguous.

    Returns `(prompt_body, disambiguation_chips)` if an `assign_session_volunteers` action selected
    a student from a multi-match search query without the organizer specifying that student's
    university ID, exact full name, or numeric student_id. Otherwise returns `None`.
    """
    selected_ids: list[int] = []
    has_volunteer_action = False
    for action in actions:
        target = action.action if isinstance(action, ScheduleActionAction) else action
        if isinstance(target, AssignSessionVolunteersAction):
            selected_ids.extend(target.student_ids)
            has_volunteer_action = True
        elif isinstance(
            target,
            (
                AddOrgMemberAction,
                UpdateOrgMemberPowersAction,
                UpdateOrgMemberTitleAction,
                RemoveOrgMemberAction,
                AssignActingPresidentAction,
                RevokeActingPresidentAction,
                AddOrgGroupLeaderAction,
            ),
        ):
            selected_ids.append(target.student_id)
    if not selected_ids:
        return None

    combined_user_text = " ".join(
        (m.text or "")
        for m in [*recent_messages[-6:], *user_messages]
        if m.kind == "human" and m.text
    ).lower()

    for query, candidates in search_results_by_query.items():
        if len(candidates) < 2:
            continue
        candidate_by_id = {c.student_id: c for c in candidates}
        picked_from_group = [
            sid
            for sid in selected_ids
            if sid in candidate_by_id and sid not in existing_proposal_student_ids
        ]
        if not picked_from_group:
            continue

        # If ALL candidates were intentionally selected (e.g. user said "assign both"), allow.
        if set(picked_from_group) >= set(candidate_by_id.keys()):
            continue

        for sid in picked_from_group:
            cand = candidate_by_id[sid]
            uid_match = cand.university_id.lower() in combined_user_text
            cand_name = cand.name.strip().lower()
            full_name_match = cand_name in combined_user_text
            # Ensure no other candidate shares this full name OR has this name as a token/prefix
            # (e.g. "Krishna Roy" vs "Krishna Murthi" when the organizer only wrote
            # "assign Krishna").
            conflicting_name_count = sum(
                1
                for other in candidates
                if other.student_id != cand.student_id
                and (
                    other.name.strip().lower() == cand_name
                    or other.name.strip().lower().startswith(cand_name + " ")
                    or cand_name in other.name.strip().lower().split()
                )
            )
            unambiguous = uid_match or (full_name_match and conflicting_name_count == 0)
            if not unambiguous:
                chips = [
                    PersonalSuggestion(
                        label=f"{c.name} · {c.university_id} · {c.department}",
                        message=f"Use {c.name} ({c.university_id})",
                    )
                    for c in candidates[:MAX_V2_SUGGESTIONS]
                ]
                target_phrase = "assign as volunteer" if has_volunteer_action else "select"
                prompt = (
                    f'I found {len(candidates)} students matching "{query}". '
                    f"Tap the one you want to {target_phrase}:"
                )
                return prompt, chips

    return None

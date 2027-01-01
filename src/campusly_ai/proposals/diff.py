"""Deterministic proposal diff (`changes_from_previous`) and summary presentation builders."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from campusly_ai.core.v2_models import HydratedEntities
from campusly_ai.proposals.time_parse import format_local_dt, format_local_time_hm


def _parse_iso_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _fmt_val(field: str, value: Any, *, tz_name: str) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        if not value:
            return "none"
        return ", ".join(str(v) for v in value[:6])
    if field in (
        "registration_open",
        "registration_close",
        "opens_at",
        "closes_at",
        "expires_at",
        "run_at",
        "expected_resolved_run_at",
    ):
        dt = _parse_iso_dt(value)
        if dt is not None:
            return format_local_dt(dt, tz_name)
    if field in ("start_time", "end_time"):
        dt = _parse_iso_dt(value)
        if dt is not None:
            return format_local_time_hm(dt, tz_name)
    text = str(value).strip()
    return text if len(text) <= 60 else text[:57].rstrip() + "…"


_FIELD_LABELS: dict[str, str] = {
    "title": "Title",
    "activity_type": "Type",
    "type": "Type",
    "description": "Description",
    "category": "Category",
    "entry_mode": "Entry mode",
    "registration_mode": "Registration mode",
    "role_label": "Host role",
    "team_size_min": "Min team size",
    "team_size_max": "Max team size",
    "max_teams": "Max teams",
    "max_waitlisted_teams": "Team waitlist max",
    "team_grace_seconds": "Team grace period (s)",
    "publish_children": "Publish linked roles",
    "related_roles": "Linked roles",
    "post_publish_notice": "Launch announcement",
    "include_created_group": "Include new activity group",
    "max_participants": "Max participants",
    "has_waitlist": "Waitlist",
    "waitlist_max": "Waitlist max",
    "registration_open": "Registration opens",
    "registration_close": "Registration closes",
    "priority_departments": "Priority departments",
    "priority_academic_levels": "Priority levels",
    "required_platform_for_competition": "Competition platform",
    "requires_approval": "Requires approval",
    "reviewer_emails": "Reviewers",
    "create_group": "Create activity group",
    "attendance_mode": "Attendance mode",
    "is_live": "Live window",
    "duration_minutes": "Duration (min)",
    "opens_at": "Opens at",
    "closes_at": "Closes at",
    "additional_minutes": "Additional minutes",
    "conversation_ids": "Target groups",
    "group_ids": "Target groups",
    "text": "Notice text",
    "save_as_knowledge": "Save as knowledge",
    "save_to_knowledge": "Save to knowledge",
    "knowledge_topic": "Knowledge topic",
    "knowledge_statement": "Knowledge statement",
    "knowledge_activity_id": "Linked activity",
    "reply_text": "Reply text",
    "post_reply_to_group": "Post reply in group",
    "resolution_action": "Resolution",
    "winning_item_id": "Winning item",
    "post_clarification_to_group": "Post clarification",
    "clarification_text": "Clarification text",
    "topic": "Topic",
    "statement": "Statement",
    "status": "Status",
    "activity_id": "Activity",
    "display_title": "Display title",
    "preset_id": "Preset",
    "powers": "Powers",
    "mode": "Mode",
    "expires_at": "Expires at",
    "reason": "Reason",
    "trigger": "Schedule",
    "run_at": "Run time",
    "expected_resolved_run_at": "Scheduled time",
    "offset_minutes": "Offset (min)",
    "delay_minutes": "Delay (min)",
    "depends_on_ref": "Runs after",
    "stale_policy": "Stale policy",
    "include_parent_created_group": "Include new activity group",
    "updated_notice_title": "Notice title",
    "updated_notice_text": "Notice text",
    "scheduled_action_id": "Scheduled action",
}

_ANCHOR_LABELS: dict[str, str] = {
    "activity_start": "activity start",
    "activity_end": "activity end",
    "session_start": "session start",
    "session_end": "session end",
    "registration_open": "registration open",
    "registration_close": "registration close",
}


def _format_offset_label(offset_minutes: int) -> str:
    if offset_minutes == 0:
        return "At"
    direction = "before" if offset_minutes < 0 else "after"
    mins = abs(offset_minutes)
    if mins % 1440 == 0:
        days = mins // 1440
        return f"{days}d {direction}"
    if mins % 60 == 0:
        hours = mins // 60
        return f"{hours}h {direction}"
    return f"{mins}m {direction}"


def format_trigger_local(
    trigger: Mapping[str, Any] | None,
    *,
    tz_name: str,
    act_by_id: Mapping[int, str] | None = None,
    step_title_by_ref: Mapping[str, str] | None = None,
) -> str:
    """Format a Slice 1 ScheduleTrigger dict into concise campus local time text."""
    if not isinstance(trigger, Mapping):
        return "Scheduled"
    ttype = str(trigger.get("type") or "")
    if ttype == "at_time":
        dt = _parse_iso_dt(trigger.get("run_at"))
        return format_local_dt(dt, tz_name) if dt is not None else "Scheduled time"
    if ttype == "relative_to_event":
        anchor = str(trigger.get("anchor") or "activity_start")
        anchor_lbl = _ANCHOR_LABELS.get(anchor, anchor.replace("_", " "))
        raw_offset = trigger.get("offset_minutes")
        offset_mins = int(raw_offset) if isinstance(raw_offset, int) else 0
        offset_str = _format_offset_label(offset_mins)
        aid = trigger.get("activity_id")
        act_name = act_by_id.get(aid) if (act_by_id is not None and isinstance(aid, int)) else None
        if act_name and anchor.startswith("activity_"):
            anchor_phrase = f"{act_name} {'start' if anchor == 'activity_start' else 'end'}"
        elif act_name:
            anchor_phrase = f"{act_name} {anchor_lbl}"
        else:
            anchor_phrase = anchor_lbl
        rule_part = f"At {anchor_phrase}" if offset_mins == 0 else f"{offset_str} {anchor_phrase}"
        resolved_dt = _parse_iso_dt(trigger.get("expected_resolved_run_at"))
        if resolved_dt is not None:
            return f"{rule_part} · {format_local_dt(resolved_dt, tz_name)}"
        return rule_part
    if ttype == "after_schedule":
        dep_ref = str(trigger.get("depends_on_ref") or "previous step")
        parent_lbl = (step_title_by_ref or {}).get(dep_ref, dep_ref)
        raw_delay = trigger.get("delay_minutes")
        delay = int(raw_delay) if isinstance(raw_delay, int) else 0
        if delay <= 0:
            return f"After {parent_lbl}"
        return f"+{delay}m after {parent_lbl}"
    return "Scheduled"


def _diff_sessions(
    prev_sessions: Sequence[dict[str, Any]],
    new_sessions: Sequence[dict[str, Any]],
    *,
    tz_name: str,
) -> list[str]:
    changes: list[str] = []
    common = min(len(prev_sessions), len(new_sessions))
    for idx in range(common):
        p = prev_sessions[idx]
        n = new_sessions[idx]
        num = idx + 1
        if p.get("session_date") != n.get("session_date"):
            changes.append(f"Session {num} date: {p.get('session_date')} → {n.get('session_date')}")
        if p.get("start_time") != n.get("start_time"):
            changes.append(
                f"Session {num} start time: "
                f"{_fmt_val('start_time', p.get('start_time'), tz_name=tz_name)} → "
                f"{_fmt_val('start_time', n.get('start_time'), tz_name=tz_name)}"
            )
        if p.get("end_time") != n.get("end_time"):
            changes.append(
                f"Session {num} end time: "
                f"{_fmt_val('end_time', p.get('end_time'), tz_name=tz_name)} → "
                f"{_fmt_val('end_time', n.get('end_time'), tz_name=tz_name)}"
            )
        if p.get("location") != n.get("location"):
            changes.append(
                f"Session {num} location: {p.get('location') or 'none'} → "
                f"{n.get('location') or 'none'}"
            )
    if len(new_sessions) > len(prev_sessions):
        for idx in range(common, len(new_sessions)):
            s = new_sessions[idx]
            st = _fmt_val("start_time", s.get("start_time"), tz_name=tz_name)
            et = _fmt_val("end_time", s.get("end_time"), tz_name=tz_name)
            loc = f" · {s['location']}" if s.get("location") else ""
            changes.append(f"Added session {idx + 1}: {s.get('session_date')} {st}–{et}{loc}")
    elif len(prev_sessions) > len(new_sessions):
        removed = len(prev_sessions) - len(new_sessions)
        changes.append(f"Removed {removed} session(s)")
    return changes


def _diff_questions(
    prev_schema: dict[str, Any] | None,
    new_schema: dict[str, Any] | None,
) -> list[str]:
    prev_qs = list((prev_schema or {}).get("questions") or [])
    new_qs = list((new_schema or {}).get("questions") or [])
    prev_by_id = {str(q.get("id")): q for q in prev_qs if isinstance(q, dict)}
    new_by_id = {str(q.get("id")): q for q in new_qs if isinstance(q, dict)}

    changes: list[str] = []
    for qid, q in new_by_id.items():
        if qid not in prev_by_id:
            changes.append(f"Added question: {str(q.get('label', qid))[:60]}")
        elif prev_by_id[qid] != q:
            changes.append(f"Updated question: {str(q.get('label', qid))[:60]}")
    for qid, q in prev_by_id.items():
        if qid not in new_by_id:
            changes.append(f"Removed question: {str(q.get('label', qid))[:60]}")
    return changes


def _diff_related_roles(
    prev_roles: Sequence[dict[str, Any]],
    new_roles: Sequence[dict[str, Any]],
) -> list[str]:
    changes: list[str] = []
    prev_by_label = {str(r.get("role_label") or "").lower(): r for r in prev_roles}
    new_by_label = {str(r.get("role_label") or "").lower(): r for r in new_roles}
    for low, nr in new_by_label.items():
        label = str(nr.get("role_label") or "Role")
        if low not in prev_by_label:
            changes.append(f"Added role: {label}")
            continue
        pr = prev_by_label[low]
        if pr != nr:
            role_fields = (
                "entry_mode",
                "registration_mode",
                "max_participants",
                "has_waitlist",
                "waitlist_max",
                "team_size_min",
                "team_size_max",
                "max_teams",
                "max_waitlisted_teams",
                "eligible_session_numbers",
            )
            diff_parts = [_FIELD_LABELS.get(f, f) for f in role_fields if pr.get(f) != nr.get(f)]
            if diff_parts:
                changes.append(f"Updated role {label}: {', '.join(diff_parts[:3])}")
            else:
                changes.append(f"Updated role: {label}")
    for low, pr in prev_by_label.items():
        if low not in new_by_label:
            changes.append(f"Removed role: {pr.get('role_label') or 'Role'}")
    return changes


def _diff_launch_notice(
    prev_notice: dict[str, Any] | None,
    new_notice: dict[str, Any] | None,
) -> list[str]:
    if prev_notice == new_notice:
        return []
    if prev_notice is None and new_notice is not None:
        cids = list(new_notice.get("conversation_ids") or [])
        plural = "s" if len(cids) != 1 else ""
        return [f"Added launch announcement ({len(cids)} group{plural})"]
    if prev_notice is not None and new_notice is None:
        return ["Removed launch announcement"]
    if prev_notice is None or new_notice is None:
        return []
    changes: list[str] = []
    prev_cids = list(prev_notice.get("conversation_ids") or [])
    new_cids = list(new_notice.get("conversation_ids") or [])
    if prev_cids != new_cids:
        if len(prev_cids) != len(new_cids):
            changes.append(f"Launch announcement groups: {len(prev_cids)} → {len(new_cids)}")
        else:
            changes.append("Updated launch announcement target groups")
    if prev_notice.get("title") != new_notice.get("title"):
        changes.append("Updated launch announcement title")
    if prev_notice.get("text") != new_notice.get("text"):
        changes.append("Updated launch announcement text")
    if prev_notice.get("save_as_knowledge") != new_notice.get("save_as_knowledge"):
        changes.append(
            f"Launch announcement save as knowledge: "
            f"{'yes' if prev_notice.get('save_as_knowledge') else 'no'} → "
            f"{'yes' if new_notice.get('save_as_knowledge') else 'no'}"
        )
    if prev_notice.get("knowledge_topic") != new_notice.get("knowledge_topic"):
        changes.append("Updated launch announcement knowledge topic")
    if prev_notice.get("knowledge_statement") != new_notice.get("knowledge_statement"):
        changes.append("Updated launch announcement knowledge statement")
    if prev_notice.get("include_created_group") != new_notice.get("include_created_group"):
        changes.append(
            f"Include new activity group: "
            f"{'yes' if prev_notice.get('include_created_group') else 'no'} → "
            f"{'yes' if new_notice.get('include_created_group') else 'no'}"
        )
    return changes


def compute_changes_from_previous(
    prev_actions: Sequence[dict[str, Any]],
    new_actions: Sequence[dict[str, Any]],
    *,
    tz_name: str,
) -> list[str]:
    """Compute concise, deterministic diff lines between two proposal action lists."""
    changes: list[str] = []

    if (
        len(prev_actions) == 1
        and len(new_actions) == 1
        and prev_actions[0].get("type") == new_actions[0].get("type")
    ):
        prev_a = prev_actions[0]
        new_a = new_actions[0]
        atype = prev_a.get("type")

        if atype == "create_activity_bundle":
            scalar_fields = (
                "title",
                "activity_type",
                "category",
                "description",
                "entry_mode",
                "registration_mode",
                "role_label",
                "max_participants",
                "has_waitlist",
                "waitlist_max",
                "team_size_min",
                "team_size_max",
                "max_teams",
                "max_waitlisted_teams",
                "team_grace_seconds",
                "registration_open",
                "registration_close",
                "priority_departments",
                "priority_academic_levels",
                "required_platform_for_competition",
                "requires_approval",
                "reviewer_emails",
                "create_group",
                "publish_children",
            )
            for field in scalar_fields:
                if prev_a.get(field) != new_a.get(field):
                    label = _FIELD_LABELS.get(field, field)
                    changes.append(
                        f"{label}: {_fmt_val(field, prev_a.get(field), tz_name=tz_name)} → "
                        f"{_fmt_val(field, new_a.get(field), tz_name=tz_name)}"
                    )
            changes.extend(
                _diff_questions(
                    prev_a.get("questionnaire_schema"),
                    new_a.get("questionnaire_schema"),
                )
            )
            changes.extend(
                _diff_sessions(
                    prev_a.get("sessions") or [],
                    new_a.get("sessions") or [],
                    tz_name=tz_name,
                )
            )
            changes.extend(
                _diff_related_roles(
                    prev_a.get("related_roles") or [],
                    new_a.get("related_roles") or [],
                )
            )
            changes.extend(
                _diff_launch_notice(
                    prev_a.get("post_publish_notice"),
                    new_a.get("post_publish_notice"),
                )
            )
            return changes[:12]

        if atype == "publish_activity":
            for field in ("create_group", "publish_children"):
                if prev_a.get(field) != new_a.get(field):
                    label = _FIELD_LABELS.get(field, field)
                    changes.append(
                        f"{label}: {_fmt_val(field, prev_a.get(field), tz_name=tz_name)} → "
                        f"{_fmt_val(field, new_a.get(field), tz_name=tz_name)}"
                    )
            changes.extend(
                _diff_launch_notice(
                    prev_a.get("post_publish_notice"),
                    new_a.get("post_publish_notice"),
                )
            )
            return changes[:12]

        if atype == "update_activity":
            prev_patch = prev_a.get("patch") or {}
            new_patch = new_a.get("patch") or {}
            all_keys = list(dict.fromkeys([*prev_patch.keys(), *new_patch.keys()]))
            for key in all_keys:
                if prev_patch.get(key) != new_patch.get(key):
                    if key == "questionnaire_schema":
                        changes.extend(_diff_questions(prev_patch.get(key), new_patch.get(key)))
                    else:
                        label = _FIELD_LABELS.get(key, key)
                        changes.append(
                            f"{label}: {_fmt_val(key, prev_patch.get(key), tz_name=tz_name)} → "
                            f"{_fmt_val(key, new_patch.get(key), tz_name=tz_name)}"
                        )
            return changes[:12]

        if atype == "schedule_action":
            if prev_a.get("title") != new_a.get("title"):
                changes.append(
                    f"Title: {_fmt_val('title', prev_a.get('title'), tz_name=tz_name)} → "
                    f"{_fmt_val('title', new_a.get('title'), tz_name=tz_name)}"
                )
            if prev_a.get("trigger") != new_a.get("trigger"):
                changes.append(
                    f"Schedule: {format_trigger_local(prev_a.get('trigger'), tz_name=tz_name)} → "
                    f"{format_trigger_local(new_a.get('trigger'), tz_name=tz_name)}"
                )
            if prev_a.get("stale_policy") != new_a.get("stale_policy"):
                changes.append(
                    f"Stale policy: {prev_a.get('stale_policy')} → {new_a.get('stale_policy')}"
                )
            prev_inner = prev_a.get("action")
            new_inner = new_a.get("action")
            if isinstance(prev_inner, dict) and isinstance(new_inner, dict):
                changes.extend(
                    compute_changes_from_previous([prev_inner], [new_inner], tz_name=tz_name)
                )
            return changes[:12]

        if atype in ("reschedule_scheduled_action", "resume_scheduled_action"):
            if prev_a.get("scheduled_action_id") != new_a.get("scheduled_action_id"):
                changes.append(
                    f"Scheduled action: {prev_a.get('scheduled_action_id')} → "
                    f"{new_a.get('scheduled_action_id')}"
                )
            if prev_a.get("trigger") != new_a.get("trigger"):
                old_t = (
                    format_trigger_local(prev_a.get("trigger"), tz_name=tz_name)
                    if prev_a.get("trigger")
                    else "unchanged"
                )
                new_t = (
                    format_trigger_local(new_a.get("trigger"), tz_name=tz_name)
                    if new_a.get("trigger")
                    else "unchanged"
                )
                changes.append(f"Schedule: {old_t} → {new_t}")
            for field in ("delay_minutes", "updated_notice_title", "updated_notice_text"):
                if prev_a.get(field) != new_a.get(field):
                    label = _FIELD_LABELS.get(field, field)
                    changes.append(
                        f"{label}: {_fmt_val(field, prev_a.get(field), tz_name=tz_name)} → "
                        f"{_fmt_val(field, new_a.get(field), tz_name=tz_name)}"
                    )
            return changes[:12]

        if atype == "cancel_scheduled_action":
            if prev_a.get("scheduled_action_id") != new_a.get("scheduled_action_id"):
                changes.append(
                    f"Scheduled action: {prev_a.get('scheduled_action_id')} → "
                    f"{new_a.get('scheduled_action_id')}"
                )
            return changes[:12]

        if atype == "submit_president_request":
            if prev_a.get("reason") != new_a.get("reason"):
                changes.append(
                    f"Reason: {_fmt_val('reason', prev_a.get('reason'), tz_name=tz_name)} → "
                    f"{_fmt_val('reason', new_a.get('reason'), tz_name=tz_name)}"
                )
            prev_req = prev_a.get("requested_action")
            new_req = new_a.get("requested_action")
            if (
                isinstance(prev_req, dict)
                and isinstance(new_req, dict)
                and prev_req.get("type") == "schedule_action"
                and new_req.get("type") == "schedule_action"
            ):
                if prev_req.get("title") != new_req.get("title"):
                    changes.append(
                        f"Title: {_fmt_val('title', prev_req.get('title'), tz_name=tz_name)} → "
                        f"{_fmt_val('title', new_req.get('title'), tz_name=tz_name)}"
                    )
                if prev_req.get("trigger") != new_req.get("trigger"):
                    changes.append(
                        "Schedule: "
                        f"{format_trigger_local(prev_req.get('trigger'), tz_name=tz_name)} → "
                        f"{format_trigger_local(new_req.get('trigger'), tz_name=tz_name)}"
                    )
                prev_ra = prev_req.get("action")
                new_ra = new_req.get("action")
                if isinstance(prev_ra, dict) and isinstance(new_ra, dict):
                    changes.extend(
                        compute_changes_from_previous([prev_ra], [new_ra], tz_name=tz_name)
                    )
                return changes[:12]

    # Multi-action or changed action list diff
    prev_by_type = {f"{i}:{a.get('type')}": a for i, a in enumerate(prev_actions)}
    new_by_type = {f"{i}:{a.get('type')}": a for i, a in enumerate(new_actions)}
    for key, new_a in new_by_type.items():
        if key not in prev_by_type:
            changes.append(f"Added action: {new_a.get('type')}")
            continue
        prev_a = prev_by_type[key]
        if prev_a == new_a:
            continue
        if new_a.get("type") == "assign_session_volunteers":
            prev_ids = list(prev_a.get("student_ids") or [])
            new_ids = list(new_a.get("student_ids") or [])
            if prev_ids != new_ids:
                changes.append(f"Volunteer count: {len(prev_ids)} → {len(new_ids)}")
            continue
        if new_a.get("type") == "schedule_action":
            step_label = str(new_a.get("title") or new_a.get("step_ref") or "Step")
            if prev_a.get("trigger") != new_a.get("trigger"):
                changes.append(
                    f"{step_label} schedule: "
                    f"{format_trigger_local(prev_a.get('trigger'), tz_name=tz_name)} → "
                    f"{format_trigger_local(new_a.get('trigger'), tz_name=tz_name)}"
                )
            elif prev_a.get("title") != new_a.get("title"):
                changes.append(f"Step title: {prev_a.get('title')} → {new_a.get('title')}")
            elif prev_a.get("action") != new_a.get("action"):
                changes.append(f"Updated scheduled step: {step_label}")
            continue
        for f, val in new_a.items():
            if f in (
                "type",
                "expected_version",
                "expected_facts_version",
                "expected_edit_rev",
            ):
                continue
            if prev_a.get(f) != val:
                label = _FIELD_LABELS.get(f, f)
                if f == "trigger":
                    old_v = (
                        format_trigger_local(prev_a.get(f), tz_name=tz_name)
                        if prev_a.get(f)
                        else "none"
                    )
                    new_v = format_trigger_local(val, tz_name=tz_name) if val else "none"
                    changes.append(f"{label}: {old_v} → {new_v}")
                else:
                    changes.append(
                        f"{label}: {_fmt_val(f, prev_a.get(f), tz_name=tz_name)} → "
                        f"{_fmt_val(f, val, tz_name=tz_name)}"
                    )
    for key, prev_a in prev_by_type.items():
        if key not in new_by_type:
            changes.append(f"Removed action: {prev_a.get('type')}")

    return changes[:12]


def build_proposal_presentation(
    actions: Sequence[dict[str, Any]],
    *,
    hydrated: HydratedEntities,
    tz_name: str,
) -> tuple[str, str, str]:
    """Return canonical `(kind, title, summary)` rendered in campus local time."""
    if not actions:
        return "action", "Review proposal", "Review requested changes"

    act_by_id = {a.id: a.title for a in hydrated.activities}
    student_by_id = {s.student_id: s.name for s in hydrated.students}
    group_by_id: dict[str, str] = {}
    for g in hydrated.groups:
        group_by_id[g.group_id] = g.name
        group_by_id[g.conversation_id] = g.name
    esc_by_id = {e.id: e.topic for e in hydrated.escalations}
    kb_by_id = {k.id: k.topic for k in hydrated.knowledge_items}
    preset_by_id = {p.id: p.label for p in hydrated.presets}
    sched_by_id = {s.id: s for s in hydrated.scheduled_actions}

    first = actions[0]
    first_type = str(first.get("type") or "action")
    kind = first_type if len(actions) == 1 else "action_bundle"

    if first_type == "create_activity_bundle":
        act_title = str(first.get("title") or "New Activity")
        title = f"Create {act_title}"
        parts: list[str] = []
        sessions = list(first.get("sessions") or [])
        if sessions:
            s0 = sessions[0]
            st = _parse_iso_dt(s0.get("start_time"))
            et = _parse_iso_dt(s0.get("end_time"))
            s_prefix = f"{len(sessions)} session" + ("s" if len(sessions) != 1 else "")
            if st is not None and et is not None:
                local_span = f"{format_local_dt(st, tz_name)}–{format_local_time_hm(et, tz_name)}"
                parts.append(f"{s_prefix} · {local_span}")
            else:
                parts.append(s_prefix)
            if s0.get("location"):
                parts.append(str(s0["location"]))
        else:
            parts.append("No sessions yet")

        if first.get("entry_mode") == "WALK_IN":
            parts.append("Walk-in")
        elif first.get("registration_mode") == "TEAM":
            tmin = first.get("team_size_min")
            tmax = first.get("team_size_max")
            size_label = f"{tmin}" if tmin == tmax else f"{tmin}–{tmax}"
            if first.get("max_teams"):
                team_str = f"{first['max_teams']} teams ({size_label}/team)"
            else:
                team_str = f"Teams ({size_label}/team)"
            if first.get("has_waitlist"):
                team_str += " + waitlist"
            parts.append(team_str)
        elif first.get("max_participants"):
            seat_str = f"{first['max_participants']} seats"
            if first.get("has_waitlist"):
                seat_str += " + waitlist"
            parts.append(seat_str)

        related_roles = list(first.get("related_roles") or [])
        if related_roles:
            labels = [str(r.get("role_label") or "Role") for r in related_roles[:2]]
            more_r = f" +{len(related_roles) - 2}" if len(related_roles) > 2 else ""
            parts.append(f"+ {', '.join(labels)}{more_r}")

        launch_notice = first.get("post_publish_notice")
        if isinstance(launch_notice, dict):
            n_cids = list(launch_notice.get("conversation_ids") or [])
            plural = "s" if len(n_cids) != 1 else ""
            parts.append(f"Announce to {len(n_cids)} group{plural}")

        summary = " · ".join(parts)[:180]
        return kind, title[:120], summary

    if len(actions) == 1:
        aid = first.get("activity_id")
        act_name = act_by_id.get(aid, f"Activity #{aid}") if isinstance(aid, int) else "Activity"
        if first_type == "update_activity":
            patch = first.get("patch") or {}
            keys = ", ".join(_FIELD_LABELS.get(str(k), str(k)) for k in list(patch.keys())[:4])
            return kind, f"Update {act_name}"[:120], f"Update {keys or 'settings'}"[:180]
        if first_type == "publish_activity":
            p_parts = ["Publish draft"]
            if first.get("publish_children"):
                p_parts.append("linked roles")
            if first.get("create_group", True):
                p_parts.append("activity group")
            launch_notice = first.get("post_publish_notice")
            if isinstance(launch_notice, dict):
                n_cids = list(launch_notice.get("conversation_ids") or [])
                plural = "s" if len(n_cids) != 1 else ""
                p_parts.append(f"announce to {len(n_cids)} group{plural}")
            return kind, f"Publish {act_name}"[:120], " + ".join(p_parts)[:180]
        if first_type == "add_session":
            s = first.get("session") or {}
            st = _parse_iso_dt(s.get("start_time"))
            et = _parse_iso_dt(s.get("end_time"))
            span = (
                f"{format_local_dt(st, tz_name)}–{format_local_time_hm(et, tz_name)}"
                if st and et
                else str(s.get("session_date", ""))
            )
            return kind, f"Add session to {act_name}"[:120], span[:180]
        if first_type == "update_session":
            return kind, f"Update session for {act_name}"[:120], "Update session schedule/location"
        if first_type == "delete_session":
            return kind, f"Delete session from {act_name}"[:120], "Remove scheduled session"
        if first_type == "create_attendance_window":
            mode = "Volunteer QR" if first.get("attendance_mode") == "VOLUNTEER" else "Static QR"
            if first.get("is_live"):
                span = f"Live · {first.get('duration_minutes')}m"
            else:
                op = _parse_iso_dt(first.get("opens_at"))
                cl = _parse_iso_dt(first.get("closes_at"))
                span = (
                    f"{format_local_dt(op, tz_name)}–{format_local_time_hm(cl, tz_name)}"
                    if op and cl
                    else "Scheduled"
                )
            return kind, f"Create attendance window ({act_name})"[:120], f"{mode} · {span}"[:180]
        if first_type == "extend_attendance_window":
            mins = first.get("additional_minutes")
            return kind, f"Extend attendance window ({act_name})"[:120], f"Extend by {mins} min"
        if first_type == "activate_attendance_window":
            return kind, f"Activate attendance window ({act_name})"[:120], "Activate window now"
        if first_type == "deactivate_attendance_window":
            return kind, f"Deactivate attendance window ({act_name})"[:120], "Close window now"
        if first_type == "assign_session_volunteers":
            sids = list(first.get("student_ids") or [])
            names = [student_by_id.get(sid, f"#{sid}") for sid in sids[:4]]
            more = f" +{len(sids) - 4}" if len(sids) > 4 else ""
            return (
                kind,
                f"Assign volunteers ({act_name})"[:120],
                f"Volunteers: {', '.join(names)}{more}"[:180],
            )
        if first_type == "remove_session_volunteer":
            sid = first.get("student_id")
            sname = student_by_id.get(sid, f"#{sid}") if isinstance(sid, int) else "volunteer"
            return kind, f"Remove volunteer ({act_name})"[:120], f"Remove {sname}"[:180]
        if first_type == "post_group_notice":
            cids = list(first.get("conversation_ids") or [])
            gnames = [group_by_id.get(str(c), "Group") for c in cids[:3]]
            more = f" +{len(cids) - 3}" if len(cids) > 3 else ""
            notice_title = first.get("title")
            t_str = f"Post notice: {notice_title}" if notice_title else "Post group notice"
            kb_note = " · Save to knowledge" if first.get("save_as_knowledge") else ""
            plural = "s" if len(cids) != 1 else ""
            notice_summary = f"{len(cids)} group{plural}: {', '.join(gnames)}{more}{kb_note}"
            return kind, t_str[:120], notice_summary[:180]
        if first_type == "answer_group_escalation":
            gid = str(first.get("group_id") or "")
            eid = first.get("escalation_id")
            gname = group_by_id.get(gid, "Group")
            topic = esc_by_id.get(eid, f"Question #{eid}") if isinstance(eid, int) else "Question"
            parts_a = [gname]
            if first.get("post_reply_to_group", True):
                parts_a.append("Post reply")
            if first.get("save_to_knowledge", True):
                parts_a.append("Save knowledge")
            return kind, f"Answer question: {topic}"[:120], " · ".join(parts_a)[:180]
        if first_type == "resolve_group_conflict":
            gid = str(first.get("group_id") or "")
            cid_i = first.get("conflict_id")
            gname = group_by_id.get(gid, "Group")
            topic = (
                esc_by_id.get(cid_i, f"Conflict #{cid_i}") if isinstance(cid_i, int) else "Conflict"
            )
            mode_lbl = (
                "Confirm official info"
                if first.get("resolution_action") == "confirm_core"
                else f"Keep item #{first.get('winning_item_id')}"
            )
            return kind, f"Resolve conflict: {topic}"[:120], f"{gname} · {mode_lbl}"[:180]
        if first_type == "dismiss_group_escalation":
            gid = str(first.get("group_id") or "")
            eid = first.get("escalation_id")
            gname = group_by_id.get(gid, "Group")
            topic = (
                esc_by_id.get(eid, f"Escalation #{eid}") if isinstance(eid, int) else "Escalation"
            )
            return kind, f"Dismiss escalation: {topic}"[:120], f"Dismiss in {gname}"[:180]
        if first_type == "add_group_knowledge":
            gids = list(first.get("group_ids") or [])
            gnames = [group_by_id.get(str(g), "Group") for g in gids[:3]]
            more = f" +{len(gids) - 3}" if len(gids) > 3 else ""
            topic = str(first.get("topic") or "Fact")
            return (
                kind,
                f"Add knowledge: {topic}"[:120],
                f"{len(gids)} group{'s' if len(gids) != 1 else ''}: {', '.join(gnames)}{more}"[
                    :180
                ],
            )
        if first_type == "update_group_knowledge":
            gid = str(first.get("group_id") or "")
            iid = first.get("item_id")
            gname = group_by_id.get(gid, "Group")
            topic = str(
                first.get("topic")
                or (kb_by_id.get(iid) if isinstance(iid, int) else None)
                or f"Item #{iid}"
            )
            return kind, f"Update knowledge: {topic}"[:120], f"Update in {gname}"[:180]
        if first_type == "remove_group_knowledge":
            gid = str(first.get("group_id") or "")
            iid = first.get("item_id")
            gname = group_by_id.get(gid, "Group")
            topic = kb_by_id.get(iid, f"Item #{iid}") if isinstance(iid, int) else "Knowledge item"
            return kind, f"Remove knowledge: {topic}"[:120], f"Remove from {gname}"[:180]
        if first_type == "add_org_member":
            sid = first.get("student_id")
            sname = student_by_id.get(sid, f"Student #{sid}") if isinstance(sid, int) else "Student"
            preset = first.get("preset_id")
            powers = first.get("powers") or []
            if preset:
                pdesc = f"Preset: {preset_by_id.get(str(preset), str(preset))}"
            elif powers:
                pdesc = f"{len(powers)} power{'s' if len(powers) != 1 else ''}"
            else:
                pdesc = "Member (no powers)"
            return kind, f"Add {sname} to team"[:120], pdesc[:180]
        if first_type == "update_org_member_powers":
            sid = first.get("student_id")
            sname = student_by_id.get(sid, f"Student #{sid}") if isinstance(sid, int) else "Member"
            pmode = str(first.get("mode") or "replace")
            preset = first.get("preset_id")
            powers = first.get("powers") or []
            verb = {"add": "Grant powers to", "revoke": "Revoke powers from"}.get(
                pmode, "Update powers for"
            )
            if preset:
                pdesc = f"{pmode}: {preset_by_id.get(str(preset), str(preset))}"
            else:
                pdesc = f"{pmode}: {', '.join(str(p) for p in powers[:3]) or 'clear all'}"
            return kind, f"{verb} {sname}"[:120], pdesc[:180]
        if first_type == "update_org_member_title":
            sid = first.get("student_id")
            sname = student_by_id.get(sid, f"Student #{sid}") if isinstance(sid, int) else "Member"
            dtitle = first.get("display_title")
            return (
                kind,
                f"Update title for {sname}"[:120],
                f"Title: {dtitle}" if dtitle else "Clear display title",
            )
        if first_type == "remove_org_member":
            sid = first.get("student_id")
            sname = student_by_id.get(sid, f"Student #{sid}") if isinstance(sid, int) else "Member"
            return (
                kind,
                f"Remove {sname} from team"[:120],
                "Revokes membership and all delegated powers",
            )
        if first_type == "assign_acting_president":
            sid = first.get("student_id")
            sname = student_by_id.get(sid, f"Student #{sid}") if isinstance(sid, int) else "Student"
            return (
                kind,
                f"Appoint {sname} as Acting President"[:120],
                "Grants all current and future operational organization powers",
            )
        if first_type == "revoke_acting_president":
            sid = first.get("student_id")
            sname = student_by_id.get(sid, f"Student #{sid}") if isinstance(sid, int) else "Member"
            return (
                kind,
                f"Revoke Acting President ({sname})"[:120],
                "Removes temporary acting president access",
            )
        if first_type == "add_org_group_leader":
            sid = first.get("student_id")
            sname = student_by_id.get(sid, f"Student #{sid}") if isinstance(sid, int) else "Member"
            cids = list(first.get("conversation_ids") or [])
            gnames = [group_by_id.get(str(c), "Group") for c in cids[:3]]
            more = f" +{len(cids) - 3}" if len(cids) > 3 else ""
            return (
                kind,
                f"Make {sname} group leader"[:120],
                f"{len(cids)} group{'s' if len(cids) != 1 else ''}: {', '.join(gnames)}{more}"[
                    :180
                ],
            )
        if first_type == "submit_president_request":
            inner = first.get("requested_action") or {}
            itype = str(inner.get("type") or "")
            if itype == "publish_activity":
                iaid = inner.get("activity_id")
                iname = (
                    act_by_id.get(iaid, f"Activity #{iaid}")
                    if isinstance(iaid, int)
                    else "activity"
                )
                return (
                    kind,
                    f"Request to publish {iname}"[:120],
                    f"Ask President to publish {iname}"[:180],
                )
            if itype == "grant_org_member_powers":
                preset = inner.get("preset_id")
                powers = inner.get("powers") or []
                pdesc = (
                    preset_by_id.get(str(preset), str(preset))
                    if preset
                    else ", ".join(str(p) for p in powers[:3])
                )
                return (
                    kind,
                    "Request organization permissions"[:120],
                    f"Ask President for {pdesc}"[:180],
                )
            if itype == "add_org_group_leader":
                cids = list(inner.get("conversation_ids") or [])
                gnames = [group_by_id.get(str(c), "Group") for c in cids[:3]]
                return (
                    kind,
                    "Request group leader access"[:120],
                    f"Ask President to add you as leader in {', '.join(gnames)}"[:180],
                )
            if itype == "post_group_notice":
                cids = list(inner.get("conversation_ids") or [])
                return (
                    kind,
                    "Request President to post notice"[:120],
                    f"Ask President to broadcast notice to {len(cids)} group"
                    + ("s" if len(cids) != 1 else ""),
                )
            if itype == "schedule_action":
                sched_title = str(inner.get("title") or "scheduled action")
                trig_label = format_trigger_local(
                    inner.get("trigger"),
                    tz_name=tz_name,
                    act_by_id=act_by_id,
                )
                return (
                    kind,
                    f"Request schedule: {sched_title}"[:120],
                    f"Ask President to schedule · {trig_label}"[:180],
                )
            return kind, "Send request to President", str(first.get("reason") or "")[:180]
        if first_type == "schedule_action":
            sched_title = str(first.get("title") or "Scheduled action")
            trig_label = format_trigger_local(
                first.get("trigger"),
                tz_name=tz_name,
                act_by_id=act_by_id,
            )
            inner_a = first.get("action")
            inner_hint = ""
            if isinstance(inner_a, dict):
                _, inner_title, _ = build_proposal_presentation(
                    [inner_a], hydrated=hydrated, tz_name=tz_name
                )
                if inner_title and inner_title.lower() != sched_title.lower():
                    inner_hint = f" · {inner_title}"
            return kind, f"Schedule: {sched_title}"[:120], f"{trig_label}{inner_hint}"[:180]
        if first_type == "reschedule_scheduled_action":
            sid = str(first.get("scheduled_action_id") or "")
            sa = sched_by_id.get(sid)
            sa_title = sa.title if sa is not None else "scheduled action"
            old_lbl = (
                sa.run_at_local_label
                if sa is not None and sa.run_at_local_label
                else (
                    format_local_dt(sa.run_at, tz_name)
                    if sa is not None and sa.run_at is not None
                    else None
                )
            )
            if first.get("trigger") is not None:
                new_lbl = format_trigger_local(
                    first.get("trigger"), tz_name=tz_name, act_by_id=act_by_id
                )
                summary = f"{old_lbl} → {new_lbl}" if old_lbl else f"New time: {new_lbl}"
            elif first.get("delay_minutes") is not None:
                summary = f"Update chain delay to +{first['delay_minutes']}m"
            elif first.get("updated_notice_text") is not None:
                summary = "Update scheduled notice text"
            else:
                summary = "Update scheduled notice title"
            return kind, f"Reschedule: {sa_title}"[:120], summary[:180]
        if first_type == "cancel_scheduled_action":
            sid = str(first.get("scheduled_action_id") or "")
            sa = sched_by_id.get(sid)
            sa_title = sa.title if sa is not None else "scheduled action"
            when_lbl = (
                sa.run_at_local_label
                if sa is not None and sa.run_at_local_label
                else (
                    format_local_dt(sa.run_at, tz_name)
                    if sa is not None and sa.run_at is not None
                    else "Scheduled"
                )
            )
            return kind, f"Cancel schedule: {sa_title}"[:120], f"Cancel ({when_lbl})"[:180]
        if first_type == "resume_scheduled_action":
            sid = str(first.get("scheduled_action_id") or "")
            sa = sched_by_id.get(sid)
            sa_title = sa.title if sa is not None else "scheduled action"
            if first.get("trigger") is not None:
                when_lbl = format_trigger_local(
                    first.get("trigger"), tz_name=tz_name, act_by_id=act_by_id
                )
            elif sa is not None and sa.run_at_local_label:
                when_lbl = sa.run_at_local_label
            elif sa is not None and sa.run_at is not None:
                when_lbl = format_local_dt(sa.run_at, tz_name)
            else:
                when_lbl = "Refreshed schedule"
            return kind, f"Resume schedule: {sa_title}"[:120], f"Resume · {when_lbl}"[:180]

    # Multi-action bundle
    types = [str(a.get("type")) for a in actions]
    if all(t == "schedule_action" for t in types):
        step_title_by_ref = {
            str(a["step_ref"]): str(a.get("title") or a["step_ref"])
            for a in actions
            if a.get("step_ref")
        }
        first_trig = format_trigger_local(
            first.get("trigger"),
            tz_name=tz_name,
            act_by_id=act_by_id,
            step_title_by_ref=step_title_by_ref,
        )
        chained_count = sum(
            1
            for a in actions
            if isinstance(a.get("trigger"), dict) and a["trigger"].get("type") == "after_schedule"
        )
        first_title = str(first.get("title") or "Step 1")
        if chained_count:
            summary = (
                f"{first_trig} · {first_title} → +{chained_count} chained "
                f"step{'s' if chained_count != 1 else ''}"
            )
        else:
            summary = f"{first_trig} · {first_title} (+{len(actions) - 1} more)"
        return kind, f"Schedule {len(actions)} actions"[:120], summary[:180]

    if all(
        t in ("reschedule_scheduled_action", "cancel_scheduled_action", "resume_scheduled_action")
        for t in types
    ):
        parts_m: list[str] = []
        n_resched = sum(1 for t in types if t == "reschedule_scheduled_action")
        n_resume = sum(1 for t in types if t == "resume_scheduled_action")
        n_cancel = sum(1 for t in types if t == "cancel_scheduled_action")
        if n_resched:
            parts_m.append(f"Reschedule {n_resched}")
        if n_resume:
            parts_m.append(f"Resume {n_resume}")
        if n_cancel:
            parts_m.append(f"Cancel {n_cancel}")
        return kind, f"Update {len(actions)} scheduled actions"[:120], " · ".join(parts_m)[:180]

    aid = first.get("activity_id")
    act_name = act_by_id.get(aid, f"Activity #{aid}") if isinstance(aid, int) else None
    if "create_attendance_window" in types and "assign_session_volunteers" in types and act_name:
        title = f"Attendance window & volunteers ({act_name})"[:120]
    elif act_name:
        title = f"{len(actions)} updates for {act_name}"[:120]
    else:
        title = f"{len(actions)} organization updates"[:120]
    summary_parts: list[str] = []
    for a in actions[:4]:
        at = a.get("type")
        if at == "create_attendance_window":
            mode = "Volunteer QR" if a.get("attendance_mode") == "VOLUNTEER" else "Static QR"
            summary_parts.append(f"{mode} window")
        elif at == "assign_session_volunteers":
            cnt = len(a.get("student_ids") or [])
            summary_parts.append(f"{cnt} volunteer" + ("s" if cnt != 1 else ""))
        else:
            summary_parts.append(str(at).replace("_", " "))
    return kind, title, " + ".join(summary_parts)[:180]


_TECHNICAL_EDIT_DIFF_KEYS: frozenset[str] = frozenset(
    {
        "expected_version",
        "expected_facts_version",
        "expected_edit_rev",
        "expected_resolved_run_at",
    }
)


def _is_scalar_list(values: list[Any]) -> bool:
    return all(not isinstance(item, (dict, list)) for item in values)


def _extract_stable_item_keys(items: list[Any]) -> list[str] | None:
    """Return unique stable keys for an object list when all items share one."""
    if not items or not all(isinstance(item, dict) for item in items):
        return None
    for field_name, lower in (
        ("step_ref", False),
        ("scheduled_action_id", False),
        ("role_label", True),
        ("session_date", False),
    ):
        keys: list[str] = []
        valid = True
        for item in items:
            raw = item.get(field_name)
            if not isinstance(raw, str) or not raw.strip():
                valid = False
                break
            k = raw.strip().lower() if lower else raw.strip()
            keys.append(k)
        if valid and len(set(keys)) == len(keys):
            return keys
    return None


def _collect_object_list_diffs(
    base: list[Any],
    curr: list[Any],
    prefix: str,
    out: list[str],
) -> None:
    base_keys = _extract_stable_item_keys(base)
    curr_keys = _extract_stable_item_keys(curr)

    if base_keys is not None and curr_keys is not None:
        if base_keys == curr_keys:
            for idx in range(len(curr)):
                _collect_edited_paths(base[idx], curr[idx], f"{prefix}[{idx}]", out)
            return

        base_by_key = dict(zip(base_keys, base, strict=True))
        curr_key_set = set(curr_keys)
        base_key_set = set(base_keys)

        # Record removal or reorder at list level without falsely diffing mismatched indices.
        removed_any = any(k not in curr_key_set for k in base_keys)
        shared_in_base = [k for k in base_keys if k in curr_key_set]
        shared_in_curr = [k for k in curr_keys if k in base_key_set]
        reordered = shared_in_base != shared_in_curr
        if removed_any or reordered:
            out.append(prefix)

        for idx, (k, item) in enumerate(zip(curr_keys, curr, strict=True)):
            if k not in base_by_key:
                out.append(f"{prefix}[{idx}]")
            else:
                _collect_edited_paths(base_by_key[k], item, f"{prefix}[{idx}]", out)
        return

    if len(base) != len(curr):
        out.append(prefix)
        return

    for idx in range(len(curr)):
        _collect_edited_paths(base[idx], curr[idx], f"{prefix}[{idx}]", out)


def _collect_edited_paths(base: Any, curr: Any, prefix: str, out: list[str]) -> None:
    if base == curr:
        return
    if isinstance(base, dict) and isinstance(curr, dict):
        all_keys = sorted(set(base.keys()) | set(curr.keys()))
        for key in all_keys:
            if key in _TECHNICAL_EDIT_DIFF_KEYS:
                continue
            key_path = f"{prefix}.{key}"
            in_base = key in base
            in_curr = key in curr
            if in_base and in_curr:
                b_val = base[key]
                c_val = curr[key]
                if b_val == c_val:
                    continue
                if isinstance(b_val, (dict, list)) and isinstance(c_val, (dict, list)):
                    _collect_edited_paths(b_val, c_val, key_path, out)
                else:
                    out.append(key_path)
            else:
                # Preserve explicit-null edits (e.g. `update_activity.patch` clearing a field).
                out.append(key_path)
        return

    if isinstance(base, list) and isinstance(curr, list):
        if _is_scalar_list(base) and _is_scalar_list(curr):
            out.append(prefix)
            return
        _collect_object_list_diffs(base, curr, prefix, out)
        return

    out.append(prefix)


def compute_edited_action_paths(
    baseline_actions: Sequence[dict[str, Any]],
    current_actions: Sequence[dict[str, Any]],
) -> list[str]:
    """Compute canonical dot/bracket paths edited relative to `ai_baseline_revision.actions`."""
    paths: list[str] = []
    _collect_object_list_diffs(list(baseline_actions), list(current_actions), "actions", paths)
    deduped: list[str] = []
    seen: set[str] = set()
    for p in paths:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    return deduped

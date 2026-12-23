"""Deterministic proposal diff (`changes_from_previous`) and summary presentation builders."""

from __future__ import annotations

from collections.abc import Sequence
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
    if field in ("registration_open", "registration_close", "opens_at", "closes_at"):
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
}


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
                "max_participants",
                "has_waitlist",
                "waitlist_max",
                "registration_open",
                "registration_close",
                "priority_departments",
                "priority_academic_levels",
                "required_platform_for_competition",
                "requires_approval",
                "reviewer_emails",
                "create_group",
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
        for f, val in new_a.items():
            if f in ("type", "expected_version"):
                continue
            if prev_a.get(f) != val:
                label = _FIELD_LABELS.get(f, f)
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
        elif first.get("max_participants"):
            seat_str = f"{first['max_participants']} seats"
            if first.get("has_waitlist"):
                seat_str += " + waitlist"
            parts.append(seat_str)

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
            grp = " + activity group" if first.get("create_group", True) else ""
            return kind, f"Publish {act_name}"[:120], f"Publish draft{grp}"[:180]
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

    # Multi-action bundle
    types = [str(a.get("type")) for a in actions]
    aid = first.get("activity_id")
    act_name = act_by_id.get(aid, f"Activity #{aid}") if isinstance(aid, int) else "Activity"
    if "create_attendance_window" in types and "assign_session_volunteers" in types:
        title = f"Attendance window & volunteers ({act_name})"[:120]
    else:
        title = f"{len(actions)} updates for {act_name}"[:120]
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

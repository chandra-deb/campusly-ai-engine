"""In-memory Core AI-tools V1 & V2 fake verifying AI -> Core Ed25519 JWTs, scopes, and actor IDs."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from campusly_ai.auth.ai_tokens import AI_TO_CORE_AUDIENCE
from campusly_ai.core.models import GroupContext, PublicActivity
from campusly_ai.core.v2_models import (
    ActivityAttendanceReport,
    HydratedActivity,
    HydratedEntities,
    HydratedScheduledActionOut,
    OrgActivityListItem,
    OrganizerActivityDetail,
    OrganizerContext,
    OrgGroupSummaryOut,
    OrgMemberListOut,
    OrgPowerAuditOut,
    PowerCatalogOut,
    ScheduledActionDetailOut,
    ScheduledActionSummaryOut,
    StudentSearchItem,
    ValidateProposalResult,
)


@dataclass
class _StoredActivity:
    activity: PublicActivity
    published: bool = True
    extra_fields: dict[str, Any] = field(default_factory=dict)


ValidateHandlerFn = Callable[[str, int, list[dict[str, Any]]], ValidateProposalResult]


class FakeCore:
    """In-memory Core AI-tools V1 & V2 service exposed via httpx.MockTransport."""

    def __init__(
        self,
        *,
        ai_public_key: Ed25519PublicKey | None = None,
        ai_issuer: str = "campusly-ai",
        now: datetime | None = None,
    ) -> None:
        self._ai_public_key = ai_public_key
        self._ai_issuer = ai_issuer
        self._now = now or datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)
        self.groups: dict[str, GroupContext] = {}
        self._activities: dict[int, _StoredActivity] = {}
        self.names: dict[str, str] = {}
        self.notifications: list[dict[str, Any]] = []
        self.recorded_scopes: list[tuple[str, frozenset[str]]] = []
        self.recorded_actors: list[tuple[str, str | None]] = []
        self._fail_queue: list[int] = []
        self._agent_token_counter = 0

        # V2 Personal Assistant data stores
        self.organizer_contexts: dict[str, OrganizerContext] = {}
        self.revoked_users: set[str] = set()
        self.org_activities: dict[int, list[OrgActivityListItem]] = {}
        self.activity_details: dict[int, OrganizerActivityDetail] = {}
        self.attendance_reports: dict[int, ActivityAttendanceReport] = {}
        self.students: list[StudentSearchItem] = []
        self.org_groups: dict[int, list[OrgGroupSummaryOut]] = {}
        self.org_members: dict[int, OrgMemberListOut] = {}
        self.org_power_audit: dict[int, OrgPowerAuditOut] = {}
        self.power_catalog: PowerCatalogOut = PowerCatalogOut(powers=[], presets=[])
        self.scheduled_actions: dict[str, ScheduledActionDetailOut] = {}
        self.validate_handler: ValidateHandlerFn | None = None
        self.validate_calls: list[tuple[str, int, list[dict[str, Any]]]] = []
        self.extra_v2_fields: dict[str, dict[str, Any]] = {}

        self.transport = httpx.MockTransport(self._handle)

    @property
    def now(self) -> datetime:
        return self._now

    def advance_time(self, seconds: float) -> datetime:
        self._now = self._now + timedelta(seconds=seconds)
        return self._now

    def fail_next(self, status_code: int) -> None:
        self._fail_queue.append(status_code)

    def add_group(self, ctx: GroupContext) -> None:
        self.groups[ctx.group_id] = ctx
        for leader in ctx.leaders:
            self.names.setdefault(leader.sub, leader.name)

    def add_activity(
        self,
        activity: PublicActivity,
        *,
        published: bool = True,
        extra_fields: dict[str, Any] | None = None,
    ) -> None:
        self._activities[activity.id] = _StoredActivity(
            activity=activity,
            published=published,
            extra_fields=dict(extra_fields or {}),
        )

    def add_organizer(self, ctx: OrganizerContext) -> None:
        self.organizer_contexts[ctx.user_id] = ctx

    def add_scheduled_action(self, detail: ScheduledActionDetailOut) -> None:
        self.scheduled_actions[detail.id] = detail

    def add_organizer_activity(
        self,
        detail: OrganizerActivityDetail,
        *,
        list_item: OrgActivityListItem | None = None,
    ) -> None:
        self.activity_details[detail.id] = detail
        item = list_item or OrgActivityListItem(
            id=detail.id,
            org_id=detail.org_id,
            title=detail.title,
            type=detail.type,
            category=detail.category,
            status=detail.status,
            entry_mode=detail.entry_mode,
            registration_mode=detail.registration_mode,
            start_date=detail.start_date,
            end_date=detail.end_date,
            max_participants=detail.max_participants,
            registered_count=detail.registered_count,
            session_count=len(detail.sessions),
            next_session_at=detail.sessions[0].start_time if detail.sessions else None,
            updated_at=detail.updated_at,
        )
        existing = self.org_activities.setdefault(detail.org_id, [])
        self.org_activities[detail.org_id] = [x for x in existing if x.id != detail.id] + [item]

    def _verify_auth(self, request: httpx.Request, required_scope: str) -> httpx.Response | None:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return httpx.Response(401, json={"error": "unauthorized"})
        token = auth[7:].strip()

        if self._ai_public_key is not None:
            try:
                claims = jwt.decode(
                    token,
                    key=self._ai_public_key,
                    algorithms=["EdDSA"],
                    audience=AI_TO_CORE_AUDIENCE,
                    issuer=self._ai_issuer,
                    options={"verify_exp": False, "verify_iat": False},
                )
            except jwt.PyJWTError:
                return httpx.Response(401, json={"error": "unauthorized"})
            scopes = frozenset(str(claims.get("scope", "")).split())
        else:
            scopes = frozenset(token.split())

        self.recorded_scopes.append((request.url.path, scopes))
        if required_scope not in scopes:
            return httpx.Response(403, json={"error": "forbidden"})
        return None

    def _require_v2_actor(self, request: httpx.Request) -> tuple[str | None, httpx.Response | None]:
        raw = request.headers.get("x-campusly-actor-id")
        actor = raw.strip() if raw and raw.strip() else None
        self.recorded_actors.append((request.url.path, actor))
        if actor is None:
            return None, httpx.Response(
                400, json={"error": "actor_required", "message": "Missing actor header"}
            )
        if actor in self.revoked_users:
            return None, httpx.Response(
                403, json={"error": "permission_denied", "message": "Organizer access revoked"}
            )
        return actor, None

    def _actor_org_powers(self, actor_id: str, org_id: int) -> frozenset[str] | None:
        ctx = self.organizer_contexts.get(actor_id)
        if ctx is None:
            return None
        for org in ctx.organizations:
            if org.org_id == org_id:
                return frozenset(org.powers)
        return frozenset()

    def _actor_all_powers(self, actor_id: str) -> frozenset[str] | None:
        ctx = self.organizer_contexts.get(actor_id)
        if ctx is None:
            return None
        powers: set[str] = set()
        for org in ctx.organizations:
            powers.update(org.powers)
        return frozenset(powers)

    def _default_validate(
        self,
        actor_id: str,
        org_id: int,
        actions: list[dict[str, Any]],
    ) -> ValidateProposalResult:
        org_powers = self._actor_org_powers(actor_id, org_id)
        if len(actions) == 1 and actions[0].get("type") == "create_activity_bundle":
            sessions = actions[0].get("sessions") or []
            blockers: list[str] = []
            if not sessions:
                blockers.append("Add at least one session to publish")
            if org_powers is not None and "activity.publish" not in org_powers:
                blockers.append("Missing activity.publish permission.")
            if blockers:
                return ValidateProposalResult(
                    valid=True,
                    allowed_variants=["draft"],
                    publish_blockers=blockers,
                )
            return ValidateProposalResult(
                valid=True,
                allowed_variants=["publish", "draft"],
            )

        expected_versions: dict[str, str] = {}
        expected_facts_versions: dict[str, str] = {}
        hydrated_acts: list[HydratedActivity] = []
        hydrated_students: list[StudentSearchItem] = []
        hydrated_scheds: list[HydratedScheduledActionOut] = []
        seen_aids: set[int] = set()
        seen_sids: set[int] = set()
        seen_sched_ids: set[str] = set()
        student_by_id = {s.student_id: s for s in self.students}

        for act in actions:
            outer = (
                act.get("requested_action")
                if act.get("type") == "submit_president_request"
                and isinstance(act.get("requested_action"), dict)
                else act
            )
            target = (
                outer.get("action")
                if outer.get("type") == "schedule_action" and isinstance(outer.get("action"), dict)
                else outer
            )
            trigger = outer.get("trigger") if isinstance(outer.get("trigger"), dict) else {}
            aid = (
                target.get("activity_id")
                or target.get("linked_activity_id")
                or trigger.get("activity_id")
            )
            if isinstance(aid, int) and aid not in seen_aids:
                seen_aids.add(aid)
                detail = self.activity_details.get(aid)
                if detail is not None:
                    expected_versions[str(aid)] = detail.version
                    if detail.facts_version:
                        expected_facts_versions[str(aid)] = detail.facts_version
                    hydrated_acts.append(
                        HydratedActivity(
                            id=detail.id,
                            title=detail.title,
                            status=detail.status,
                            facts_version=detail.facts_version,
                        )
                    )
            if target.get("type") == "assign_session_volunteers":
                for sid in target.get("student_ids") or []:
                    if isinstance(sid, int) and sid in student_by_id and sid not in seen_sids:
                        seen_sids.add(sid)
                        hydrated_students.append(student_by_id[sid])
            sched_id = act.get("scheduled_action_id")
            if (
                isinstance(sched_id, str)
                and sched_id in self.scheduled_actions
                and sched_id not in seen_sched_ids
            ):
                seen_sched_ids.add(sched_id)
                sa = self.scheduled_actions[sched_id]
                hydrated_scheds.append(
                    HydratedScheduledActionOut(
                        id=sa.id,
                        title=sa.title,
                        edit_rev=sa.edit_rev,
                        action_type=sa.action_type,
                        status=sa.status,
                        trigger_type=sa.trigger_type,
                        run_at=sa.run_at,
                        run_at_local_label=sa.run_at_local_label,
                        linked_activity_id=sa.linked_activity_id,
                        pause_reason=sa.pause_reason,
                    )
                )

        return ValidateProposalResult(
            valid=True,
            allowed_variants=["execute"],
            expected_versions=expected_versions,
            expected_facts_versions=expected_facts_versions,
            hydrated_entities=HydratedEntities(
                activities=hydrated_acts,
                students=hydrated_students,
                scheduled_actions=hydrated_scheds,
            ),
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self._fail_queue:
            return httpx.Response(self._fail_queue.pop(0), json={"error": "unavailable"})

        path = request.url.path

        # --------------------------------------------------------------
        # V1 endpoints (`/ai-tools/v1/*`)
        # --------------------------------------------------------------

        m = re.fullmatch(r"/ai-tools/v1/groups/([^/]+)", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "groups:read")
            if err is not None:
                return err
            grp = self.groups.get(m.group(1))
            if grp is None:
                return httpx.Response(404, json={"error": "not_found"})
            return httpx.Response(200, json=grp.model_dump(mode="json"))

        m = re.fullmatch(r"/ai-tools/v1/agents/([^/]+)/credential", path)
        if m and request.method == "POST":
            err = self._verify_auth(request, "agents:credential")
            if err is not None:
                return err
            agent_sub = m.group(1)
            if agent_sub.startswith("pa-"):
                uid = agent_sub[3:]
                if uid in self.revoked_users:
                    return httpx.Response(
                        403,
                        json={"error": "permission_denied", "message": "Organizer role revoked"},
                    )
            self._agent_token_counter += 1
            expires = self._now + timedelta(seconds=300)
            return httpx.Response(
                200,
                json={
                    "token": f"agent:{agent_sub}",
                    "expires_at": expires.isoformat(),
                },
            )

        m = re.fullmatch(r"/ai-tools/v1/activities/(\d+)/public", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "activities:read")
            if err is not None:
                return err
            stored = self._activities.get(int(m.group(1)))
            if stored is None or not stored.published:
                return httpx.Response(404, json={"error": "not_found"})
            payload = stored.activity.model_dump(mode="json")
            payload.update(stored.extra_fields)
            return httpx.Response(200, json=payload)

        if path == "/ai-tools/v1/activities/search" and request.method == "GET":
            err = self._verify_auth(request, "activities:read")
            if err is not None:
                return err
            qs = parse_qs(request.url.query.decode("utf-8"))
            q = (qs.get("q", [""])[0]).strip().lower()
            limit = int(qs.get("limit", ["5"])[0])
            matches = [
                {
                    "id": s.activity.id,
                    "org_id": s.activity.org_id,
                    "title": s.activity.title,
                }
                for s in self._activities.values()
                if s.published and (not q or q in s.activity.title.lower())
            ][:limit]
            return httpx.Response(200, json={"activities": matches})

        if path == "/ai-tools/v1/users/names" and request.method == "POST":
            err = self._verify_auth(request, "users:names")
            if err is not None:
                return err
            body = json.loads(request.content.decode("utf-8"))
            subs = body.get("subs", [])
            resolved = {s: self.names[s] for s in subs if s in self.names}
            return httpx.Response(200, json={"names": resolved})

        m = re.fullmatch(r"/ai-tools/v1/groups/([^/]+)/notify-leaders", path)
        if m and request.method == "POST":
            err = self._verify_auth(request, "leaders:notify")
            if err is not None:
                return err
            body = json.loads(request.content.decode("utf-8"))
            idem = body.get("idempotency_key")
            if not any(n.get("idempotency_key") == idem for n in self.notifications):
                self.notifications.append({"group_id": m.group(1), **body})
            return httpx.Response(204)

        # --------------------------------------------------------------
        # V2 Personal Assistant endpoints (`/ai-tools/v2/*`)
        # --------------------------------------------------------------

        m = re.fullmatch(r"/ai-tools/v2/users/([^/]+)/context", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "users:context")
            if err is not None:
                return err
            uid = m.group(1)
            raw_actor = request.headers.get("x-campusly-actor-id")
            actor = raw_actor.strip() if raw_actor and raw_actor.strip() else None
            self.recorded_actors.append((path, actor))
            if actor is None:
                return httpx.Response(
                    400, json={"error": "actor_required", "message": "Missing actor header"}
                )
            if actor != uid:
                return httpx.Response(
                    403, json={"error": "permission_denied", "message": "Actor mismatch"}
                )
            if uid in self.revoked_users or actor in self.revoked_users:
                return httpx.Response(
                    403, json={"error": "permission_denied", "message": "Access revoked"}
                )
            ctx = self.organizer_contexts.get(uid)
            if ctx is None:
                return httpx.Response(404, json={"error": "user_not_found"})
            payload = ctx.model_dump(mode="json")
            payload.update(self.extra_v2_fields.get("user_context", {}))
            return httpx.Response(200, json=payload)

        m = re.fullmatch(r"/ai-tools/v2/orgs/(\d+)/activities", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "activities:manage_read")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            org_id = int(m.group(1))
            org_powers = self._actor_org_powers(actor, org_id)
            if org_powers is not None and "activity.read_internal" not in org_powers:
                return httpx.Response(
                    403,
                    json={
                        "error": "permission_denied",
                        "message": "Missing activity.read_internal",
                    },
                )
            qs = parse_qs(request.url.query.decode("utf-8"))
            q = (qs.get("q", [""])[0]).strip().lower()
            statuses_raw = qs.get("statuses", [""])[0]
            allowed_statuses = (
                {s.strip().upper() for s in statuses_raw.split(",") if s.strip()}
                if statuses_raw
                else None
            )
            limit = int(qs.get("limit", ["20"])[0])
            items = [
                it
                for it in self.org_activities.get(org_id, [])
                if (not q or q in it.title.lower() or (it.category and q in it.category.lower()))
                and (allowed_statuses is None or it.status in allowed_statuses)
            ][:limit]
            payload = {
                "org_id": org_id,
                "activities": [it.model_dump(mode="json") for it in items],
            }
            payload.update(self.extra_v2_fields.get("org_activities", {}))
            return httpx.Response(200, json=payload)

        m = re.fullmatch(r"/ai-tools/v2/activities/(\d+)", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "activities:manage_read")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            detail = self.activity_details.get(int(m.group(1)))
            if detail is None:
                return httpx.Response(404, json={"error": "activity_not_found"})
            org_powers = self._actor_org_powers(actor, detail.org_id)
            if org_powers is not None and "activity.read_internal" not in org_powers:
                return httpx.Response(
                    403,
                    json={
                        "error": "permission_denied",
                        "message": "Missing activity.read_internal",
                    },
                )
            payload = detail.model_dump(mode="json")
            payload.update(self.extra_v2_fields.get("activity_detail", {}))
            return httpx.Response(200, json=payload)

        m = re.fullmatch(r"/ai-tools/v2/activities/(\d+)/attendance-report", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "attendance:read")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            report = self.attendance_reports.get(int(m.group(1)))
            if report is None:
                return httpx.Response(404, json={"error": "not_found"})
            org_powers = self._actor_org_powers(actor, report.org_id)
            if org_powers is not None and "attendance.read_stats" not in org_powers:
                return httpx.Response(
                    403,
                    json={"error": "permission_denied", "message": "Missing attendance.read_stats"},
                )
            payload = report.model_dump(mode="json")
            payload.update(self.extra_v2_fields.get("attendance_report", {}))
            return httpx.Response(200, json=payload)

        m = re.fullmatch(r"/ai-tools/v2/orgs/(\d+)/attendance-report", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "attendance:read")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            org_id = int(m.group(1))
            org_powers = self._actor_org_powers(actor, org_id)
            if org_powers is not None and "attendance.read_stats" not in org_powers:
                return httpx.Response(
                    403,
                    json={"error": "permission_denied", "message": "Missing attendance.read_stats"},
                )
            qs = parse_qs(request.url.query.decode("utf-8"))
            sdate_raw = qs.get("session_date", [None])[0]
            aids_raw = qs.get("activity_ids", [None])[0]
            if not sdate_raw and not aids_raw:
                return httpx.Response(422, json={"error": "filter_required"})
            sdate = date.fromisoformat(sdate_raw) if sdate_raw else None
            aid_filter = {int(x) for x in aids_raw.split(",") if x.strip()} if aids_raw else None
            matched = [
                rep.model_dump(mode="json")
                for rep in self.attendance_reports.values()
                if rep.org_id == org_id
                and (aid_filter is None or rep.activity_id in aid_filter)
                and (sdate is None or any(sess.session_date == sdate for sess in rep.sessions))
            ]
            return httpx.Response(
                200,
                json={
                    "org_id": org_id,
                    "session_date": sdate.isoformat() if sdate else None,
                    "reports": matched,
                },
            )

        if path == "/ai-tools/v2/students/search" and request.method == "GET":
            err = self._verify_auth(request, "students:search")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            all_powers = self._actor_all_powers(actor)
            if all_powers is not None and not (
                all_powers & {"volunteer.manage", "registration.review"}
            ):
                return httpx.Response(
                    403,
                    json={
                        "error": "permission_denied",
                        "message": "Missing volunteer.manage or registration.review",
                    },
                )
            qs = parse_qs(request.url.query.decode("utf-8"))
            q = (qs.get("q", [""])[0]).strip()
            limit = int(qs.get("limit", ["10"])[0])
            ql = q.lower()
            matches = [
                s for s in self.students if ql in s.name.lower() or ql in s.university_id.lower()
            ][:limit]
            return httpx.Response(
                200,
                json={
                    "query": q,
                    "results": [s.model_dump(mode="json") for s in matches],
                    "total": len(matches),
                },
            )

        m = re.fullmatch(r"/ai-tools/v2/orgs/(\d+)/groups", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "groups:manage_read")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            org_id = int(m.group(1))
            org_powers = self._actor_org_powers(actor, org_id)
            if org_powers is not None and "activity.read_internal" not in org_powers:
                return httpx.Response(
                    403,
                    json={
                        "error": "permission_denied",
                        "message": "Missing activity.read_internal",
                    },
                )
            qs = parse_qs(request.url.query.decode("utf-8"))
            limit = int(qs.get("limit", ["25"])[0])
            groups = self.org_groups.get(org_id, [])[:limit]
            return httpx.Response(
                200,
                json={
                    "org_id": org_id,
                    "groups": [g.model_dump(mode="json") for g in groups],
                },
            )

        m = re.fullmatch(r"/ai-tools/v2/orgs/(\d+)/members", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "org_members:read")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            org_id = int(m.group(1))
            out = self.org_members.get(org_id)
            if out is None:
                out = OrgMemberListOut(
                    org_id=org_id,
                    can_manage_members=False,
                    president=None,
                    acting_presidents=[],
                    members=[],
                )
            return httpx.Response(200, json=out.model_dump(mode="json"))

        m = re.fullmatch(r"/ai-tools/v2/orgs/(\d+)/power-audit", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "org_members:read")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            org_id = int(m.group(1))
            out = self.org_power_audit.get(org_id) or OrgPowerAuditOut(org_id=org_id, entries=[])
            return httpx.Response(200, json=out.model_dump(mode="json"))

        if path == "/ai-tools/v2/power-catalog" and request.method == "GET":
            err = self._verify_auth(request, "org_members:read")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            return httpx.Response(200, json=self.power_catalog.model_dump(mode="json"))

        m = re.fullmatch(r"/ai-tools/v2/orgs/(\d+)/scheduled-actions", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "schedules:read")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            org_id = int(m.group(1))
            org_powers = self._actor_org_powers(actor, org_id)
            if org_powers is not None and "activity.read_internal" not in org_powers:
                return httpx.Response(
                    403,
                    json={
                        "error": "permission_denied",
                        "message": "Missing activity.read_internal",
                    },
                )
            qs = parse_qs(request.url.query.decode("utf-8"))
            status_filter = (qs.get("status", [None])[0] or "").strip().lower() or None
            aid_raw = qs.get("activity_id", [None])[0]
            aid_filter = int(aid_raw) if aid_raw is not None and aid_raw.isdigit() else None
            limit = int(qs.get("limit", ["50"])[0])
            matched = [
                sa
                for sa in self.scheduled_actions.values()
                if sa.org_id == org_id
                and (status_filter is None or sa.status == status_filter)
                and (aid_filter is None or sa.linked_activity_id == aid_filter)
            ]
            summaries = [
                ScheduledActionSummaryOut.model_validate(
                    sa.model_dump(exclude={"events"})
                ).model_dump(mode="json")
                for sa in matched[:limit]
            ]
            payload = {"items": summaries, "total": len(matched)}
            payload.update(self.extra_v2_fields.get("scheduled_actions_list", {}))
            return httpx.Response(200, json=payload)

        m = re.fullmatch(r"/ai-tools/v2/orgs/(\d+)/scheduled-actions/([^/]+)", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "schedules:read")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            org_id = int(m.group(1))
            org_powers = self._actor_org_powers(actor, org_id)
            if org_powers is not None and "activity.read_internal" not in org_powers:
                return httpx.Response(
                    403,
                    json={
                        "error": "permission_denied",
                        "message": "Missing activity.read_internal",
                    },
                )
            sa = self.scheduled_actions.get(m.group(2))
            if sa is None or sa.org_id != org_id:
                return httpx.Response(404, json={"error": "scheduled_action_not_found"})
            payload = sa.model_dump(mode="json")
            payload.update(self.extra_v2_fields.get("scheduled_action_detail", {}))
            return httpx.Response(200, json=payload)

        if path == "/ai-tools/v2/proposals/validate" and request.method == "POST":
            err = self._verify_auth(request, "proposals:validate")
            if err is not None:
                return err
            actor, a_err = self._require_v2_actor(request)
            if a_err is not None or actor is None:
                return a_err or httpx.Response(400)
            body = json.loads(request.content.decode("utf-8"))
            org_id = int(body["org_id"])
            actions = list(body["actions"])
            self.validate_calls.append((actor, org_id, actions))
            if self.validate_handler is not None:
                res = self.validate_handler(actor, org_id, actions)
            else:
                org_powers = self._actor_org_powers(actor, org_id)
                if org_powers is not None:
                    action_power_map = {
                        "create_activity_bundle": "activity.create",
                        "update_activity": "activity.edit",
                        "add_session": "activity.edit",
                        "update_session": "activity.edit",
                        "delete_session": "activity.edit",
                        "publish_activity": "activity.publish",
                        "create_attendance_window": "attendance.manage",
                        "extend_attendance_window": "attendance.manage",
                        "activate_attendance_window": "attendance.manage",
                        "deactivate_attendance_window": "attendance.manage",
                        "assign_session_volunteers": "volunteer.manage",
                        "remove_session_volunteer": "volunteer.manage",
                    }
                    for act in actions:
                        req_power = action_power_map.get(str(act.get("type", "")))
                        if req_power and req_power not in org_powers:
                            return httpx.Response(
                                403,
                                json={
                                    "error": "permission_denied",
                                    "message": f"Missing {req_power} permission",
                                },
                            )
                res = self._default_validate(actor, org_id, actions)
            payload = res.model_dump(mode="json")
            payload.update(self.extra_v2_fields.get("validate_proposal", {}))
            return httpx.Response(200, json=payload)

        return httpx.Response(404, json={"error": "not_found"})

"""Pydantic AI implementation of ModelGateway targeting OpenAI-compatible APIs."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ValidationError
from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits

from campusly_ai import __version__
from campusly_ai.agents.context import (
    ActivityRecheckContext,
    DraftReplyContext,
    LeaderStatementContext,
    QuestionContext,
)
from campusly_ai.agents.decisions import (
    ActivityRecheckDecision,
    AnswerDecision,
    DraftReplyDecision,
    KnowledgeDecision,
)
from campusly_ai.agents.gateway import ActivityLookupFn, ModelError
from campusly_ai.agents.personal_models import (
    PersonalAssistantDecision,
    PersonalAssistantTools,
    PersonalDmContext,
    PowerScopedPersonalTools,
    PreSchedulerPersonalAssistantDecision,
)
from campusly_ai.agents.personal_prompts import (
    build_personal_assistant_system_prompt,
    render_personal_dm_prompt,
)
from campusly_ai.agents.prompts import (
    ACTIVITY_RECHECK_SYSTEM_PROMPT,
    ANSWER_SYSTEM_PROMPT,
    DETECT_SYSTEM_PROMPT,
    DRAFT_REPLY_SYSTEM_PROMPT,
    LEADER_SYSTEM_PROMPT,
    render_activity_recheck_prompt,
    render_detect_prompt,
    render_draft_reply_prompt,
    render_leader_prompt,
    render_question_prompt,
)
from campusly_ai.core.client import CoreContractError, CorePermissionDenied, CoreUnavailable
from campusly_ai.settings import Settings


class _DetectDecision(BaseModel):
    is_question: bool


@dataclass
class _AnswerDeps:
    lookup: ActivityLookupFn


@dataclass
class _PersonalDeps:
    tools: PersonalAssistantTools


class PydanticAIGateway:
    """OpenAI-compatible ModelGateway built on Pydantic AI (tested on DeepSeek V4.1 Flash)."""

    def __init__(
        self,
        settings: Settings,
        *,
        model_override: Model | None = None,
        detect_model_override: Model | None = None,
    ) -> None:
        self._settings = settings
        self._use_opencode_session = "opencode.ai/inference/go" in settings.llm_base_url.lower()
        if model_override is not None:
            main_model: Model = model_override
        else:
            provider = OpenAIProvider(
                base_url=settings.llm_base_url,
                api_key=settings.llm_api_key.get_secret_value(),
            )
            main_model = OpenAIChatModel(settings.llm_model, provider=provider)

        if detect_model_override is not None:
            detect_model: Model = detect_model_override
        elif model_override is not None:
            detect_model = model_override
        else:
            detect_provider = OpenAIProvider(
                base_url=settings.llm_base_url,
                api_key=settings.llm_api_key.get_secret_value(),
            )
            detect_model = OpenAIChatModel(
                settings.llm_detect_model or settings.llm_model,
                provider=detect_provider,
            )

        self._detect_agent: Agent[None, _DetectDecision] = Agent(
            model=detect_model,
            output_type=_DetectDecision,
            instructions=DETECT_SYSTEM_PROMPT,
            retries=1,
        )

        self._answer_agent: Agent[_AnswerDeps, AnswerDecision] = Agent(
            model=main_model,
            deps_type=_AnswerDeps,
            output_type=AnswerDecision,
            instructions=ANSWER_SYSTEM_PROMPT,
            retries=2,
        )

        @self._answer_agent.tool
        async def lookup_activity(
            ctx: RunContext[_AnswerDeps],
            name: str,
        ) -> list[dict[str, object]]:
            """Look up published Campusly activities by name (plus same-org activity knowledge)."""
            results = await ctx.deps.lookup(name)
            payload: list[dict[str, object]] = []
            for res in results:
                entry: dict[str, object] = {
                    "activity": res.activity.model_dump(mode="json"),
                }
                if res.same_org_knowledge:
                    entry["same_org_knowledge"] = [
                        {
                            "id": item.id,
                            "activity_id": item.activity_id,
                            "topic": item.topic,
                            "statement": item.statement,
                            "status": item.status,
                            "author_name": item.author_name,
                            "stated_at": item.stated_at.strftime("%d %b %Y"),
                        }
                        for item in res.same_org_knowledge
                    ]
                if res.open_conflicts:
                    entry["open_conflicts"] = [
                        {
                            "id": conf.id,
                            "topic": conf.topic,
                            "activity_id": conf.activity_id,
                            "knowledge_item_ids": conf.knowledge_item_ids,
                        }
                        for conf in res.open_conflicts
                    ]
                payload.append(entry)
            return payload

        self._leader_agent: Agent[None, KnowledgeDecision] = Agent(
            model=main_model,
            output_type=KnowledgeDecision,
            instructions=LEADER_SYSTEM_PROMPT,
            retries=2,
        )

        self._draft_agent: Agent[_AnswerDeps, DraftReplyDecision] = Agent(
            model=main_model,
            deps_type=_AnswerDeps,
            output_type=DraftReplyDecision,
            instructions=DRAFT_REPLY_SYSTEM_PROMPT,
            retries=1,
        )

        @self._draft_agent.tool
        async def draft_lookup_activity(
            ctx: RunContext[_AnswerDeps],
            name: str,
        ) -> list[dict[str, object]]:
            """Look up published Campusly activities by name (plus allowed same-org knowledge)."""
            results = await ctx.deps.lookup(name)
            payload: list[dict[str, object]] = []
            for res in results:
                entry: dict[str, object] = {
                    "activity": res.activity.model_dump(mode="json"),
                }
                if res.same_org_knowledge:
                    entry["same_org_knowledge"] = [
                        {
                            "id": item.id,
                            "activity_id": item.activity_id,
                            "topic": item.topic,
                            "statement": item.statement,
                            "status": item.status,
                            "author_name": item.author_name,
                            "stated_at": item.stated_at.strftime("%d %b %Y"),
                        }
                        for item in res.same_org_knowledge
                    ]
                if res.open_conflicts:
                    entry["open_conflicts"] = [
                        {
                            "id": conf.id,
                            "topic": conf.topic,
                            "activity_id": conf.activity_id,
                            "knowledge_item_ids": conf.knowledge_item_ids,
                        }
                        for conf in res.open_conflicts
                    ]
                payload.append(entry)
            return payload

        self._recheck_agent: Agent[None, ActivityRecheckDecision] = Agent(
            model=main_model,
            output_type=ActivityRecheckDecision,
            instructions=ACTIVITY_RECHECK_SYSTEM_PROMPT,
            retries=2,
        )

        personal_output_type: type[
            PersonalAssistantDecision | PreSchedulerPersonalAssistantDecision
        ] = (
            PersonalAssistantDecision
            if settings.scheduler_slice1_enabled
            else PreSchedulerPersonalAssistantDecision
        )
        self._personal_agent: Agent[
            _PersonalDeps, PersonalAssistantDecision | PreSchedulerPersonalAssistantDecision
        ] = Agent(
            model=main_model,
            deps_type=_PersonalDeps,
            output_type=personal_output_type,
            instructions=build_personal_assistant_system_prompt(
                scheduler_slice1_enabled=settings.scheduler_slice1_enabled
            ),
            retries=2,
        )

        def _parse_iso_date_arg(raw: str | None, field_name: str) -> date | None:
            if raw is None or not raw.strip():
                return None
            try:
                return date.fromisoformat(raw.strip())
            except ValueError as exc:
                raise ModelRetry(
                    f"Invalid {field_name} {raw!r}: expected ISO date YYYY-MM-DD"
                ) from exc

        @self._personal_agent.tool
        async def list_org_activities(
            ctx: RunContext[_PersonalDeps],
            org_id: int,
            q: str | None = None,
            statuses: list[str] | None = None,
            session_date: str | None = None,
            from_date: str | None = None,
            to_date: str | None = None,
            upcoming_only: bool = False,
            limit: int = 20,
        ) -> dict[str, Any]:
            """Search/list the organization's activities across all statuses (incl. DRAFT)."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error("list_org_activities", org_id=org_id)
                if denied is not None:
                    return denied
            try:
                res = await ctx.deps.tools.list_org_activities(
                    org_id,
                    q=q,
                    statuses=statuses,
                    session_date=_parse_iso_date_arg(session_date, "session_date"),
                    from_date=_parse_iso_date_arg(from_date, "from_date"),
                    to_date=_parse_iso_date_arg(to_date, "to_date"),
                    upcoming_only=upcoming_only,
                    limit=limit,
                )
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"list_org_activities error: {exc}") from exc
            return res.model_dump(mode="json")

        @self._personal_agent.tool
        async def get_activity_detail(
            ctx: RunContext[_PersonalDeps],
            activity_id: int,
        ) -> dict[str, Any] | None:
            """Inspect full organizer detail (incl. DRAFT, sessions, and optimistic version)."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error(
                    "get_activity_detail", activity_id=activity_id
                )
                if denied is not None:
                    return denied
            try:
                res = await ctx.deps.tools.get_activity_detail(activity_id)
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"get_activity_detail error: {exc}") from exc
            return res.model_dump(mode="json") if res is not None else None

        @self._personal_agent.tool
        async def get_activity_attendance_report(
            ctx: RunContext[_PersonalDeps],
            activity_id: int,
            session_id: int | None = None,
            session_date: str | None = None,
            include_unscanned_window_id: int | None = None,
        ) -> dict[str, Any] | None:
            """Fetch read-only attendance stats, windows, volunteers, and optional unscanned."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error(
                    "get_activity_attendance_report", activity_id=activity_id
                )
                if denied is not None:
                    return denied
            try:
                res = await ctx.deps.tools.get_activity_attendance_report(
                    activity_id,
                    session_id=session_id,
                    session_date=_parse_iso_date_arg(session_date, "session_date"),
                    include_unscanned_window_id=include_unscanned_window_id,
                )
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"get_activity_attendance_report error: {exc}") from exc
            return res.model_dump(mode="json") if res is not None else None

        @self._personal_agent.tool
        async def get_org_attendance_report(
            ctx: RunContext[_PersonalDeps],
            org_id: int,
            session_date: str | None = None,
            activity_ids: list[int] | None = None,
        ) -> dict[str, Any]:
            """Fetch read-only org attendance reports for a date (e.g. today) or activity IDs."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error(
                    "get_org_attendance_report", org_id=org_id
                )
                if denied is not None:
                    return denied
            try:
                res = await ctx.deps.tools.get_org_attendance_report(
                    org_id,
                    session_date=_parse_iso_date_arg(session_date, "session_date"),
                    activity_ids=activity_ids,
                )
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"get_org_attendance_report error: {exc}") from exc
            return res.model_dump(mode="json")

        @self._personal_agent.tool
        async def search_students(
            ctx: RunContext[_PersonalDeps],
            query: str,
            limit: int = 10,
        ) -> dict[str, Any]:
            """Search university students by name or university ID (volunteer/review power)."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error("search_students")
                if denied is not None:
                    return denied
            try:
                res = await ctx.deps.tools.search_students(query, limit=limit)
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"search_students error: {exc}") from exc
            return res.model_dump(mode="json")

        @self._personal_agent.tool
        async def list_org_groups(
            ctx: RunContext[_PersonalDeps],
            org_id: int,
            limit: int = 25,
        ) -> dict[str, Any]:
            """List active org-bound groups with live membership and posting/assistant flags."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error("list_org_groups", org_id=org_id)
                if denied is not None:
                    return denied
            try:
                res = await ctx.deps.tools.list_org_groups(org_id, limit=limit)
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"list_org_groups error: {exc}") from exc
            return res.model_dump(mode="json")

        @self._personal_agent.tool
        async def list_org_escalations(
            ctx: RunContext[_PersonalDeps],
            org_id: int,
            group_id: str | None = None,
            status: Literal["open", "closed", "all"] = "open",
        ) -> dict[str, Any]:
            """List open student questions & conflicts across authorized org groups."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error("list_org_escalations", org_id=org_id)
                if denied is not None:
                    return denied
            try:
                return await ctx.deps.tools.list_org_escalations(
                    org_id, group_id=group_id, status=status
                )
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"list_org_escalations error: {exc}") from exc

        @self._personal_agent.tool
        async def list_group_knowledge(
            ctx: RunContext[_PersonalDeps],
            org_id: int,
            group_id: str | None = None,
            q: str | None = None,
        ) -> dict[str, Any]:
            """List active group assistant knowledge items across authorized org groups."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error("list_group_knowledge", org_id=org_id)
                if denied is not None:
                    return denied
            try:
                return await ctx.deps.tools.list_group_knowledge(org_id, group_id=group_id, q=q)
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"list_group_knowledge error: {exc}") from exc

        @self._personal_agent.tool
        async def list_org_members(
            ctx: RunContext[_PersonalDeps],
            org_id: int,
        ) -> dict[str, Any]:
            """List the organization's real president, acting presidents, and delegated members."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error("list_org_members", org_id=org_id)
                if denied is not None:
                    return denied
            try:
                res = await ctx.deps.tools.list_org_members(org_id)
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"list_org_members error: {exc}") from exc
            return res.model_dump(mode="json")

        @self._personal_agent.tool
        async def get_org_power_audit(
            ctx: RunContext[_PersonalDeps],
            org_id: int,
            student_id: int | None = None,
            limit: int = 20,
        ) -> dict[str, Any]:
            """Inspect organization power grant and revocation audit history."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error("get_org_power_audit", org_id=org_id)
                if denied is not None:
                    return denied
            try:
                res = await ctx.deps.tools.get_org_power_audit(
                    org_id, student_id=student_id, limit=limit
                )
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"get_org_power_audit error: {exc}") from exc
            return res.model_dump(mode="json")

        @self._personal_agent.tool
        async def get_power_catalog(
            ctx: RunContext[_PersonalDeps],
        ) -> dict[str, Any]:
            """Fetch the live operational power catalog and UX presets."""
            if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                denied = ctx.deps.tools.tool_permission_error("get_power_catalog")
                if denied is not None:
                    return denied
            try:
                res = await ctx.deps.tools.get_power_catalog()
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"get_power_catalog error: {exc}") from exc
            return res.model_dump(mode="json")

        if settings.scheduler_slice1_enabled:

            @self._personal_agent.tool
            async def list_scheduled_actions(
                ctx: RunContext[_PersonalDeps],
                org_id: int,
                status: str | None = None,
                activity_id: int | None = None,
                limit: int = 50,
            ) -> dict[str, Any]:
                """List the caller's scheduled actions for an organization."""
                if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                    denied = ctx.deps.tools.tool_permission_error(
                        "list_scheduled_actions", org_id=org_id
                    )
                    if denied is not None:
                        return denied
                try:
                    res = await ctx.deps.tools.list_scheduled_actions(
                        org_id,
                        status=status,
                        activity_id=activity_id,
                        limit=limit,
                    )
                except (ValueError, ValidationError, CoreContractError) as exc:
                    raise ModelRetry(f"list_scheduled_actions error: {exc}") from exc
                return res.model_dump(mode="json")

            @self._personal_agent.tool
            async def get_scheduled_action(
                ctx: RunContext[_PersonalDeps],
                org_id: int,
                scheduled_action_id: str,
            ) -> dict[str, Any] | None:
                """Fetch live detail, edit_rev, and event history for one scheduled action."""
                if isinstance(ctx.deps.tools, PowerScopedPersonalTools):
                    denied = ctx.deps.tools.tool_permission_error(
                        "get_scheduled_action", org_id=org_id
                    )
                    if denied is not None:
                        return denied
                try:
                    res = await ctx.deps.tools.get_scheduled_action(org_id, scheduled_action_id)
                except (ValueError, ValidationError, CoreContractError) as exc:
                    raise ModelRetry(f"get_scheduled_action error: {exc}") from exc
                return res.model_dump(mode="json") if res is not None else None

        @self._personal_agent.tool
        async def validate_proposal_draft(
            ctx: RunContext[_PersonalDeps],
            org_id: int,
            actions: list[dict[str, Any]],
        ) -> dict[str, Any]:
            """Run strictly read-only Core dry-run validation on a candidate action bundle."""
            try:
                res = await ctx.deps.tools.validate_proposal(org_id, actions)
            except (ValueError, ValidationError, CoreContractError) as exc:
                raise ModelRetry(f"validate_proposal_draft error: {exc}") from exc
            out = res.model_dump(mode="json")
            last_validated = getattr(ctx.deps.tools, "last_validated_actions", None)
            if isinstance(last_validated, list) and last_validated != actions:
                out["canonical_actions"] = last_validated
            return out

        @self._personal_agent.tool
        def resolve_local_time(
            ctx: RunContext[_PersonalDeps],
            phrase: str,
        ) -> dict[str, object]:
            """Parse natural-language campus-timezone date/time phrases into UTC ISO-8601."""
            return ctx.deps.tools.resolve_local_time(phrase)

    def _model_settings(self, session_key: str) -> ModelSettings:
        headers: dict[str, str] = {"User-Agent": f"campusly-ai-engine/{__version__}"}
        if self._use_opencode_session:
            headers["x-opencode-session"] = session_key
        return ModelSettings(extra_headers=headers)

    async def is_activity_question(
        self,
        text: str,
        *,
        titles: Sequence[str],
        topics: Sequence[str],
    ) -> bool:
        prompt = render_detect_prompt(text, titles=titles, topics=topics)
        try:
            async with asyncio.timeout(self._settings.run_wall_clock_seconds):
                result = await self._detect_agent.run(
                    prompt,
                    model_settings=self._model_settings("campusly-detect"),
                    usage_limits=UsageLimits(request_limit=2),
                )
            return result.output.is_question
        except Exception as exc:
            raise ModelError(f"detect model failure: {type(exc).__name__}") from exc

    async def answer(
        self,
        ctx: QuestionContext,
        *,
        lookup: ActivityLookupFn,
    ) -> AnswerDecision:
        prompt = render_question_prompt(ctx)
        try:
            async with asyncio.timeout(self._settings.run_wall_clock_seconds):
                result = await self._answer_agent.run(
                    prompt,
                    deps=_AnswerDeps(lookup=lookup),
                    model_settings=self._model_settings(f"campusly-group-{ctx.group_id}"),
                    usage_limits=UsageLimits(request_limit=4),
                )
            return result.output
        except Exception as exc:
            raise ModelError(f"answer model failure: {type(exc).__name__}") from exc

    async def extract_knowledge(
        self,
        ctx: LeaderStatementContext,
    ) -> KnowledgeDecision:
        prompt = render_leader_prompt(ctx)
        try:
            async with asyncio.timeout(self._settings.run_wall_clock_seconds):
                result = await self._leader_agent.run(
                    prompt,
                    model_settings=self._model_settings(f"campusly-group-{ctx.group_id}"),
                    usage_limits=UsageLimits(request_limit=3),
                )
            return result.output
        except Exception as exc:
            raise ModelError(f"leader model failure: {type(exc).__name__}") from exc

    async def draft_reply(
        self,
        ctx: DraftReplyContext,
        *,
        lookup: ActivityLookupFn,
    ) -> DraftReplyDecision:
        prompt = render_draft_reply_prompt(ctx)
        try:
            async with asyncio.timeout(self._settings.draft_reply_timeout_seconds):
                result = await self._draft_agent.run(
                    prompt,
                    deps=_AnswerDeps(lookup=lookup),
                    # Per-request opaque session id isolates leaders on OpenCode Go.
                    model_settings=self._model_settings(f"campusly-draft-{uuid4().hex[:12]}"),
                    usage_limits=UsageLimits(request_limit=4),
                )
            return result.output
        except Exception as exc:
            raise ModelError(f"draft_reply model failure: {type(exc).__name__}") from exc

    async def recheck_activity_conflicts(
        self,
        ctx: ActivityRecheckContext,
    ) -> ActivityRecheckDecision:
        prompt = render_activity_recheck_prompt(ctx)
        try:
            async with asyncio.timeout(self._settings.run_wall_clock_seconds):
                result = await self._recheck_agent.run(
                    prompt,
                    model_settings=self._model_settings(f"campusly-recheck-{ctx.group_id}"),
                    usage_limits=UsageLimits(request_limit=2),
                )
            return result.output
        except Exception as exc:
            raise ModelError(f"activity_recheck model failure: {type(exc).__name__}") from exc

    async def personal_assistant(
        self,
        ctx: PersonalDmContext,
        *,
        tools: PersonalAssistantTools,
    ) -> PersonalAssistantDecision:
        prompt = render_personal_dm_prompt(ctx)
        session_hash = hashlib.sha256(ctx.owner_user_id.encode("utf-8")).hexdigest()[:16]
        try:
            async with asyncio.timeout(self._settings.run_wall_clock_seconds):
                result = await self._personal_agent.run(
                    prompt,
                    deps=_PersonalDeps(tools=tools),
                    model_settings=self._model_settings(f"campusly-pa-{session_hash}"),
                    usage_limits=UsageLimits(request_limit=8),
                )
            out = result.output
            if isinstance(out, PreSchedulerPersonalAssistantDecision):
                return out.to_decision()
            return out
        except (CorePermissionDenied, CoreUnavailable):
            raise
        except Exception as exc:
            raise ModelError(f"personal_assistant model failure: {type(exc).__name__}") from exc

"""Unit tests for prompt rendering of activity modes and capacities."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from campusly_ai.agents.context import QuestionContext
from campusly_ai.agents.prompts import render_question_prompt
from campusly_ai.core.models import PublicActivity
from campusly_ai.messaging.models import ChatMessage

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)


def _prompt_for(activity: PublicActivity) -> str:
    msg = ChatMessage(id=uuid4(), seq=1, sender="human:u1", created_at=T0, text="How many spots?")
    ctx = QuestionContext(
        org_id="org-12",
        group_id="grp-1",
        asker_sub="u1",
        asker_name="Aisha",
        question=[msg],
        recent=[msg],
        covered=[activity],
        unpublished_ids=[],
        knowledge=[],
        org_knowledge=[],
        open_questions=[],
        open_conflicts=[],
    )
    return render_question_prompt(ctx)


def test_format_activity_distinguishes_individual_team_and_walk_in() -> None:
    indiv = PublicActivity(
        id=1,
        org_id="org-12",
        title="Python Lab",
        status="PUBLISHED",
        max_participants=50,
        remaining_spots=12,
        has_waitlist=True,
        waitlist_length=3,
        registration_mode="individual",
    )
    indiv_prompt = _prompt_for(indiv)
    assert "Capacity: max=50, remaining=12, waitlist=True (len=3)" in indiv_prompt
    assert "Mode:" not in indiv_prompt

    team = PublicActivity(
        id=2,
        org_id="org-12",
        title="Hackathon Cup",
        status="ACTIVE",
        max_participants=10,
        remaining_spots=4,
        has_waitlist=True,
        waitlist_length=2,
        registration_mode="team",
        team_size_min=2,
        team_size_max=4,
    )
    team_prompt = _prompt_for(team)
    assert "Capacity (teams): max=10 teams, remaining=4 teams, waitlist=True (len=2 teams)" in (
        team_prompt
    )
    assert "Mode: team (team size 2..4)" in team_prompt

    walkin = PublicActivity(
        id=3,
        org_id="org-12",
        title="Open Showcase",
        status="PUBLISHED",
        registration_mode="walk_in",
    )
    walkin_prompt = _prompt_for(walkin)
    assert "Mode: walk_in (open entry, no advance registration required)" in walkin_prompt
    assert "team size" not in walkin_prompt


def test_format_activity_renders_local_asia_shanghai_times() -> None:
    from campusly_ai.core.models import ActivitySession

    act = PublicActivity(
        id=9,
        org_id="org-12",
        title="AI & Python Bootcamp",
        status="ACTIVE",
        registration_open=datetime(2026, 12, 20, 1, 0, tzinfo=UTC),
        registration_close=datetime(2026, 12, 21, 15, 59, tzinfo=UTC),
        sessions=[
            ActivitySession(
                starts_at=datetime(2026, 12, 24, 1, 0, tzinfo=UTC),
                ends_at=datetime(2026, 12, 24, 13, 0, tzinfo=UTC),
                venue="Engineering Hall B201",
            )
        ],
    )
    rendered = _prompt_for(act)
    assert (
        "2026-12-24 09:00 Asia/Shanghai to 21:00 Asia/Shanghai @ Engineering Hall B201" in rendered
    )
    assert "open=2026-12-20 09:00 Asia/Shanghai" in rendered
    assert "close=2026-12-21 23:59 Asia/Shanghai" in rendered
    assert "+00:00" not in rendered

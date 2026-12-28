"""Table-driven tests for chatter-first trigger classification."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

import pytest

from campusly_ai.intake.triggers import Trigger, classify
from campusly_ai.messaging.models import ChatMessage

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)
LEADERS = frozenset({"chandra", "lin"})
AGENT = "agent:org-cess"
TITLES = ["Code Sprint 2026", "Code Sprint"]


def _msg(
    sender: str,
    text: str | None,
    *,
    reply_to_seq: int | None = None,
    mentions: list[str] | None = None,
    redacted: bool = False,
) -> ChatMessage:
    if redacted:
        return ChatMessage(
            id=uuid4(),
            seq=5,
            sender=sender,
            created_at=T0,
            redacted_at=T0,
        )
    return ChatMessage(
        id=uuid4(),
        seq=5,
        sender=sender,
        created_at=T0,
        text=text,
        reply_to_seq=reply_to_seq,
        mentions=mentions or [],
    )


@pytest.mark.parametrize(
    ("name", "msg", "mode", "single", "expected", "pause_minutes", "complete"),
    [
        ("student_same", _msg("human:u1", "same"), "auto", True, frozenset(), None, False),
        ("student_plus_one", _msg("human:u1", "+1"), "auto", True, frozenset(), None, False),
        (
            "leader_chatter_ignored",
            _msg("human:chandra", "ok"),
            "auto",
            True,
            frozenset(),
            None,
            False,
        ),
        (
            "leader_reply_ok_extracts",
            _msg("human:chandra", "Yes", reply_to_seq=2),
            "auto",
            True,
            frozenset({Trigger.LEADER_STATEMENT}),
            None,
            False,
        ),
        (
            "single_activity_complete_question",
            _msg("human:u1", "do we need a laptop?"),
            "auto",
            True,
            frozenset({Trigger.QUESTION}),
            None,
            True,
        ),
        (
            "multi_activity_complete_maybe",
            _msg("human:u1", "do we need a laptop?"),
            "auto",
            False,
            frozenset({Trigger.MAYBE_QUESTION}),
            None,
            True,
        ),
        (
            "mentions_leader_question",
            _msg("human:u1", "@Chandra do we need a laptop?", mentions=["human:chandra"]),
            "auto",
            False,
            frozenset({Trigger.QUESTION}),
            None,
            True,
        ),
        (
            "mentions_non_leader_peer_ignored",
            _msg("human:u1", "@Vishnu are you coming?", mentions=["human:vishnu"]),
            "auto",
            True,
            frozenset(),
            None,
            False,
        ),
        (
            "mentions_activity_title",
            _msg("human:u1", "when does Code Sprint start"),
            "auto",
            False,
            frozenset({Trigger.QUESTION}),
            None,
            False,
        ),
        (
            "mention_only_ignores_unmentioned",
            _msg("human:u1", "do we need a laptop?"),
            "mention_only",
            True,
            frozenset(),
            None,
            False,
        ),
        (
            "mention_only_handles_assistant_mention",
            _msg("human:u1", "@assistant what's the venue"),
            "mention_only",
            True,
            frozenset({Trigger.QUESTION}),
            None,
            True,
        ),
        (
            "off_mode_ignores_assistant_mention",
            _msg("human:u1", "@assistant what's the venue"),
            "off",
            True,
            frozenset(),
            None,
            False,
        ),
        (
            "agent_sender_ignored",
            _msg(AGENT, "What is the venue?"),
            "auto",
            True,
            frozenset(),
            None,
            False,
        ),
        (
            "redacted_tombstone_ignored",
            _msg("human:u1", None, redacted=True),
            "auto",
            True,
            frozenset(),
            None,
            False,
        ),
        (
            "leader_announcement",
            _msg("human:chandra", "Certificates will be ready Friday at B201"),
            "auto",
            True,
            frozenset({Trigger.LEADER_STATEMENT}),
            None,
            False,
        ),
        (
            "leader_pause_2_hours",
            _msg("human:chandra", "@assistant pause for 2 hours"),
            "auto",
            True,
            frozenset({Trigger.PAUSE}),
            120,
            False,
        ),
        (
            "student_pause_ignored",
            _msg("human:u1", "@assistant pause"),
            "auto",
            True,
            frozenset(),
            None,
            False,
        ),
        (
            "leader_resume",
            _msg("human:lin", "@assistant resume"),
            "auto",
            True,
            frozenset({Trigger.RESUME}),
            None,
            False,
        ),
        (
            "ambiguous_lunch_maybe",
            _msg("human:u1", "Lunch anyone?"),
            "auto",
            True,
            frozenset({Trigger.MAYBE_QUESTION}),
            None,
            False,
        ),
        (
            "casual_statement_ignored",
            _msg("human:u1", "see you there"),
            "auto",
            True,
            frozenset(),
            None,
            False,
        ),
    ],
)
def test_classify(
    name: str,
    msg: ChatMessage,
    mode: Literal["auto", "mention_only", "off"],
    single: bool,
    expected: frozenset[Trigger],
    pause_minutes: int | None,
    complete: bool,
) -> None:
    res = classify(
        msg,
        agent_sender=AGENT,
        leader_subs=LEADERS,
        activity_titles=TITLES,
        mode=mode,
        has_single_activity=single,
    )
    assert res.triggers == expected, f"case {name}: got {res.triggers}"
    assert res.pause_minutes == pause_minutes
    assert res.complete is complete

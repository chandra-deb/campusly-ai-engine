"""Chatter-first deterministic message trigger classification."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from campusly_ai.messaging.models import ChatMessage


class Trigger(StrEnum):
    """Actions triggered by an incoming group message."""

    QUESTION = "question"
    MAYBE_QUESTION = "maybe_question"
    LEADER_STATEMENT = "leader_statement"
    PAUSE = "pause"
    RESUME = "resume"


@dataclass(frozen=True)
class Classification:
    """Result of classifying one incoming ChatMessage."""

    triggers: frozenset[Trigger]
    pause_minutes: int | None = None
    complete: bool = False


_ASSISTANT_MENTION_RE = re.compile(r"(?:^|[\s(])@assistant(?=$|[\s,.:;!?)\]])", re.IGNORECASE)
_PAUSE_RE = re.compile(
    r"\bpause(?:\s+for\s+(\d+)\s+(minute|minutes|min|mins|hour|hours|hr|hrs))?\b",
    re.IGNORECASE,
)
_RESUME_RE = re.compile(r"\bresume\b", re.IGNORECASE)
_CHATTER_RE = re.compile(
    r"^(?:same|same here|\+1|me too|thanks|thank you|thx|ty|ok|okay|lol|haha|"
    r"nice|cool|great|yes|no|yep|nope|👍|🎉|🙌|❤️|🙏|👏)+[\s!.]*$",
    re.IGNORECASE,
)
_QUESTION_STARTERS = frozenset(
    {
        "what",
        "when",
        "where",
        "who",
        "how",
        "why",
        "do",
        "does",
        "did",
        "is",
        "are",
        "can",
        "could",
        "will",
        "should",
        "which",
        "am",
        "any",
        "have",
        "has",
    }
)


def _strip_leading_mentions(text: str) -> str:
    cleaned = text.strip()
    while cleaned.startswith("@"):
        parts = cleaned.split(None, 1)
        if len(parts) < 2:
            return ""
        cleaned = parts[1].strip()
    return cleaned


def _mentions_assistant(msg: ChatMessage, agent_sender: str) -> bool:
    if agent_sender in msg.mentions:
        return True
    if msg.text is None:
        return False
    return bool(_ASSISTANT_MENTION_RE.search(msg.text))


def _contains_activity_title(text: str, activity_titles: Sequence[str]) -> bool:
    lower = text.lower()
    for title in activity_titles:
        clean = title.strip().lower()
        if len(clean) >= 3 and clean in lower:
            return True
    return False


def _is_question_shaped(text: str) -> bool:
    if "?" in text:
        return True
    body = _strip_leading_mentions(text)
    if not body:
        return False
    first_word = re.split(r"[\s,.:;!?]+", body.lower(), maxsplit=1)[0]
    return first_word in _QUESTION_STARTERS


def _parse_pause_minutes(text: str) -> int:
    match = _PAUSE_RE.search(text)
    if match is None or match.group(1) is None:
        return 60
    amount = max(1, int(match.group(1)))
    unit = (match.group(2) or "minute").lower()
    if unit.startswith("h"):
        return min(amount * 60, 24 * 60)
    return min(amount, 24 * 60)


def should_skip_knowledge_extraction(msg: ChatMessage) -> bool:
    """Return True for V3-M2 org notices, escalation replies, and conflict clarifications."""
    meta = msg.metadata
    if not isinstance(meta, dict):
        return False
    return meta.get("kind") == "org_notice" or meta.get("skipKnowledgeExtraction") is True


def classify(
    msg: ChatMessage,
    *,
    agent_sender: str,
    leader_subs: frozenset[str],
    activity_titles: Sequence[str],
    mode: Literal["auto", "mention_only", "off"] = "auto",
    has_single_activity: bool = False,
) -> Classification:
    """Classify one group message using chatter-first, mode-gated rules."""
    # 0. Redacted tombstones, agent messages, and V3-M2 org_notice/skip messages never trigger.
    if msg.is_redacted or msg.text is None:
        return Classification(triggers=frozenset())
    if msg.kind == "agent":
        return Classification(triggers=frozenset())
    if should_skip_knowledge_extraction(msg):
        return Classification(triggers=frozenset())

    text = msg.text.strip()
    if not text:
        return Classification(triggers=frozenset())

    is_leader = msg.kind == "human" and msg.sub in leader_subs
    mentions_ai = _mentions_assistant(msg, agent_sender)

    # 2-3. Pause / resume commands (leaders only; non-leaders ignored)
    if mentions_ai:
        if _PAUSE_RE.search(text):
            if is_leader:
                return Classification(
                    triggers=frozenset({Trigger.PAUSE}),
                    pause_minutes=_parse_pause_minutes(text),
                )
            return Classification(triggers=frozenset())
        if _RESUME_RE.search(text):
            if is_leader:
                return Classification(triggers=frozenset({Trigger.RESUME}))
            return Classification(triggers=frozenset())

    # 4. Mode `off` suppresses all question and leader-statement processing.
    if mode == "off":
        return Classification(triggers=frozenset())

    # 5. Chatter filter (before leader extraction), except leader direct replies.
    if _CHATTER_RE.fullmatch(text):
        if is_leader and msg.reply_to_seq is not None:
            return Classification(triggers=frozenset({Trigger.LEADER_STATEMENT}))
        return Classification(triggers=frozenset())

    # 6. Explicitly mentions @assistant
    if mentions_ai:
        triggers = {Trigger.QUESTION}
        if is_leader:
            triggers.add(Trigger.LEADER_STATEMENT)
        return Classification(triggers=frozenset(triggers), complete=True)

    # 7. Leader messages (not mentioning @assistant) go to leader statement extraction
    if is_leader:
        return Classification(triggers=frozenset({Trigger.LEADER_STATEMENT}))

    # 8. In mention_only mode, unmentioned student messages are ignored.
    if mode == "mention_only":
        return Classification(triggers=frozenset())

    # 9. Ignore messages directed at non-leader human peers (e.g. "@Vishnu are you coming?")
    mentioned_human_subs = {m.split(":", 1)[1] for m in msg.mentions if m.startswith("human:")}
    mentions_leader = bool(mentioned_human_subs & leader_subs)
    mentions_non_leader_peer = bool(mentioned_human_subs - leader_subs)
    if mentions_non_leader_peer and not mentions_leader:
        return Classification(triggers=frozenset())

    # 10. Question shape + smart completeness
    if not _is_question_shaped(text):
        return Classification(triggers=frozenset())

    complete = text.endswith("?") and len(text.split()) >= 4
    if (
        mentions_leader
        or _contains_activity_title(text, activity_titles)
        or (has_single_activity and complete)
    ):
        return Classification(triggers=frozenset({Trigger.QUESTION}), complete=complete)

    return Classification(triggers=frozenset({Trigger.MAYBE_QUESTION}), complete=complete)

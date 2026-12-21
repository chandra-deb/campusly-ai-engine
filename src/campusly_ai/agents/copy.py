"""Fixed assistant reply copy and cams-h5 outcome headlines."""

from __future__ import annotations

from campusly_ai.agents.decisions import Outcome

NOT_DECIDED = "Not decided yet — the organizers will post it here."
PASSED_ON = "I've passed this to the organizers."
ALREADY_ESCALATED = "The organizers have this question and will answer here."
CONFIRMING = "The organizers are confirming this."
PERSONAL_STATUS = (
    "Tap the activity bar at the top to check your own registration and check-in status."
)
DECLINE = "I can't share that here — please ask an organizer."
PUBLIC_ONLY_SUFFIX = "For anything else, ask its organizers."
PUBLIC_UNKNOWN = "I don't have that for {title}. For anything else, ask its organizers."
UNKNOWN_NAME = "an organizer"

OUTCOME_HEADLINES: dict[Outcome, str] = {
    Outcome.ANSWER: "Answer",
    Outcome.UNDECIDED: "Not decided",
    Outcome.PASSED_ON: "Passed on",
    Outcome.ALREADY_ESCALATED: "With organizers",
    Outcome.CONFIRMING: "Confirming",
    Outcome.PUBLIC_ONLY: "Public details",
    Outcome.CHOOSE_ACTIVITY: "Which activity?",
    Outcome.PERSONAL_STATUS: "Your status",
    Outcome.DECLINE: "Private",
}

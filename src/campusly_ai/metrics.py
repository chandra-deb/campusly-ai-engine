"""Low-cardinality in-memory Prometheus metrics (zero PII, zero user/conversation labels)."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class MetricsRegistry:
    """In-process monotonic counters exposed on GET /metrics."""

    counters: dict[str, int] = field(
        default_factory=lambda: {
            "campusly_ai_runs_completed_total": 0,
            "campusly_ai_runs_failed_total": 0,
            "campusly_ai_draft_replies_total": 0,
            "campusly_ai_activity_rechecks_enqueued_total": 0,
            "campusly_ai_f8_cursor_expired_total": 0,
            "campusly_ai_retention_processed_events_deleted_total": 0,
            "campusly_ai_retention_terminal_runs_deleted_total": 0,
            "campusly_ai_retention_proposals_deleted_total": 0,
            "campusly_ai_personal_dm_runs_completed_total": 0,
            "campusly_ai_personal_dm_runs_failed_total": 0,
            "campusly_ai_proposals_created_total": 0,
            "campusly_ai_proposals_revised_total": 0,
            "campusly_ai_proposals_patched_total": 0,
            "campusly_ai_proposals_executed_total": 0,
            "campusly_ai_proposals_cancelled_total": 0,
            "campusly_ai_proposals_failed_total": 0,
            "campusly_ai_proposals_expired_total": 0,
        }
    )

    def inc(self, name: str, value: int = 1) -> None:
        if value <= 0:
            return
        self.counters[name] = self.counters.get(name, 0) + value

    def render_prometheus(self) -> str:
        lines: list[str] = []
        for name in sorted(self.counters):
            lines.append(f"# TYPE {name} counter")
            lines.append(f"{name} {self.counters[name]}")
        return "\n".join(lines) + "\n"


METRICS = MetricsRegistry()

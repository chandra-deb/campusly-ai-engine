"""Batched retention sweeps for `processed_events`, terminal `runs`, and closed proposals."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetentionSummary:
    """Counts of expired rows deleted or reclaimed in one retention sweep pass."""

    processed_events_deleted: int
    terminal_runs_deleted: int
    proposals_deleted: int = 0
    proposals_expired: int = 0
    proposals_executing_reclaimed: int = 0


async def sweep_retention(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    processed_events_retention_days: int,
    terminal_runs_retention_days: int,
    proposals_retention_days: int = 30,
    executing_timeout_seconds: int = 300,
    batch_size: int = 500,
    max_batches: int = 20,
) -> RetentionSummary:
    """Delete expired `processed_events`, terminal `runs`, and closed `proposals` in short batches.

    Retention days MUST strictly exceed Messaging's 7-day F8 event retention window so
    replayed events never re-trigger within the active retention horizon.
    """
    if (
        processed_events_retention_days < 8
        or terminal_runs_retention_days < 8
        or proposals_retention_days < 8
    ):
        raise ValueError("retention days must be >= 8 (exceeding Messaging's 7-day F8 retention)")
    if batch_size < 1 or max_batches < 1 or executing_timeout_seconds < 1:
        raise ValueError("batch_size, max_batches, and executing_timeout_seconds must be >= 1")

    pe_cutoff = now - timedelta(days=processed_events_retention_days)
    runs_cutoff = now - timedelta(days=terminal_runs_retention_days)
    proposals_cutoff = now - timedelta(days=proposals_retention_days)
    executing_cutoff = now - timedelta(seconds=executing_timeout_seconds)

    pe_deleted = 0
    for _ in range(max_batches):
        async with session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    text(
                        """
                        WITH doomed AS (
                            SELECT ctid
                            FROM processed_events
                            WHERE processed_at < :cutoff
                            ORDER BY processed_at ASC
                            LIMIT :batch_size
                            FOR UPDATE SKIP LOCKED
                        )
                        DELETE FROM processed_events
                        WHERE ctid IN (SELECT ctid FROM doomed)
                        RETURNING 1
                        """
                    ),
                    {"cutoff": pe_cutoff, "batch_size": batch_size},
                )
                count = len(result.all())
        pe_deleted += count
        if count < batch_size:
            break

    runs_deleted = 0
    for _ in range(max_batches):
        async with session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    text(
                        """
                        WITH doomed AS (
                            SELECT id
                            FROM runs
                            WHERE status IN ('done', 'failed')
                              AND updated_at < :cutoff
                            ORDER BY updated_at ASC, id ASC
                            LIMIT :batch_size
                            FOR UPDATE SKIP LOCKED
                        )
                        DELETE FROM runs
                        WHERE id IN (SELECT id FROM doomed)
                        RETURNING 1
                        """
                    ),
                    {"cutoff": runs_cutoff, "batch_size": batch_size},
                )
                count = len(result.all())
        runs_deleted += count
        if count < batch_size:
            break

    # Reclaim proposals orphaned in `executing` past the execution timeout (e.g. Core crash
    # between `begin-decision` and writing a receipt) so `uq_proposals_active_owner` cannot
    # permanently block an organizer. Core's C10 receipt table remains authoritative if Core did
    # commit and reconciles later via `finalize-decision`.
    proposals_expired = 0
    proposals_executing_reclaimed = 0
    for _ in range(max_batches):
        async with session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    text(
                        """
                        WITH stuck AS (
                            SELECT id, current_revision, expires_at
                            FROM proposals
                            WHERE status = 'executing'
                              AND updated_at <= :executing_cutoff
                            ORDER BY updated_at ASC
                            LIMIT :batch_size
                            FOR UPDATE SKIP LOCKED
                        ),
                        upd_proposals AS (
                            UPDATE proposals p
                            SET status = CASE
                                    WHEN s.expires_at <= :now THEN 'expired'
                                    ELSE 'pending_approval'
                                END,
                                locked_variant = NULL,
                                updated_at = :now
                            FROM stuck s
                            WHERE p.id = s.id
                            RETURNING p.id, p.current_revision, p.status
                        )
                        UPDATE proposal_revisions pr
                        SET status = up.status
                        FROM upd_proposals up
                        WHERE pr.proposal_id = up.id
                          AND pr.revision = up.current_revision
                          AND pr.status = 'executing'
                        RETURNING up.status
                        """
                    ),
                    {"executing_cutoff": executing_cutoff, "now": now, "batch_size": batch_size},
                )
                rows = result.all()
                count = len(rows)
        proposals_executing_reclaimed += count
        proposals_expired += sum(1 for row in rows if row[0] == "expired")
        if count < batch_size:
            break

    # Mark any stale pending_approval proposals past expires_at as expired.
    for _ in range(max_batches):
        async with session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    text(
                        """
                        WITH stale AS (
                            SELECT id, current_revision
                            FROM proposals
                            WHERE status = 'pending_approval'
                              AND expires_at <= :now
                            ORDER BY expires_at ASC
                            LIMIT :batch_size
                            FOR UPDATE SKIP LOCKED
                        ),
                        upd_proposals AS (
                            UPDATE proposals p
                            SET status = 'expired',
                                updated_at = :now
                            FROM stale s
                            WHERE p.id = s.id
                            RETURNING p.id, p.current_revision
                        )
                        UPDATE proposal_revisions pr
                        SET status = 'expired'
                        FROM upd_proposals up
                        WHERE pr.proposal_id = up.id
                          AND pr.revision = up.current_revision
                          AND pr.status = 'pending_approval'
                        RETURNING pr.proposal_id
                        """
                    ),
                    {"now": now, "batch_size": batch_size},
                )
                count = len(result.all())
        proposals_expired += count
        if count < batch_size:
            break

    # Delete terminal/expired proposals past retention (cascades proposal_revisions).
    proposals_deleted = 0
    for _ in range(max_batches):
        async with session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    text(
                        """
                        WITH doomed AS (
                            SELECT id
                            FROM proposals
                            WHERE status IN (
                                'superseded', 'executed', 'cancelled', 'failed', 'expired'
                            )
                              AND updated_at < :cutoff
                            ORDER BY updated_at ASC, id ASC
                            LIMIT :batch_size
                            FOR UPDATE SKIP LOCKED
                        )
                        DELETE FROM proposals
                        WHERE id IN (SELECT id FROM doomed)
                        RETURNING 1
                        """
                    ),
                    {"cutoff": proposals_cutoff, "batch_size": batch_size},
                )
                count = len(result.all())
        proposals_deleted += count
        if count < batch_size:
            break

    if (
        pe_deleted
        or runs_deleted
        or proposals_deleted
        or proposals_expired
        or proposals_executing_reclaimed
    ):
        logger.info(
            "retention_sweep_completed processed_events_deleted=%d "
            "terminal_runs_deleted=%d proposals_executing_reclaimed=%d "
            "proposals_expired=%d proposals_deleted=%d",
            pe_deleted,
            runs_deleted,
            proposals_executing_reclaimed,
            proposals_expired,
            proposals_deleted,
        )
    return RetentionSummary(
        processed_events_deleted=pe_deleted,
        terminal_runs_deleted=runs_deleted,
        proposals_deleted=proposals_deleted,
        proposals_expired=proposals_expired,
        proposals_executing_reclaimed=proposals_executing_reclaimed,
    )

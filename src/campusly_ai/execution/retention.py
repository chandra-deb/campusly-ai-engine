"""Batched retention sweeps for `processed_events` and terminal `runs` rows."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetentionSummary:
    """Counts of expired rows deleted in one retention sweep pass."""

    processed_events_deleted: int
    terminal_runs_deleted: int


async def sweep_retention(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    processed_events_retention_days: int,
    terminal_runs_retention_days: int,
    batch_size: int = 500,
    max_batches: int = 20,
) -> RetentionSummary:
    """Delete expired `processed_events` and terminal `runs` in short `SKIP LOCKED` batches.

    Retention days MUST strictly exceed Messaging's 7-day F8 event retention window so
    replayed events never re-trigger within the active retention horizon.
    """
    if processed_events_retention_days < 8 or terminal_runs_retention_days < 8:
        raise ValueError("retention days must be >= 8 (exceeding Messaging's 7-day F8 retention)")
    if batch_size < 1 or max_batches < 1:
        raise ValueError("batch_size and max_batches must be >= 1")

    pe_cutoff = now - timedelta(days=processed_events_retention_days)
    runs_cutoff = now - timedelta(days=terminal_runs_retention_days)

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

    if pe_deleted or runs_deleted:
        logger.info(
            "retention_sweep_completed processed_events_deleted=%d terminal_runs_deleted=%d",
            pe_deleted,
            runs_deleted,
        )
    return RetentionSummary(
        processed_events_deleted=pe_deleted,
        terminal_runs_deleted=runs_deleted,
    )

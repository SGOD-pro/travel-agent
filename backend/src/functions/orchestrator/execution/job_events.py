"""Job events recording, cursor based timeline streaming, and concurrency locking conforming to spec 0001, spec 0007, and DATABASE.md."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from functions.orchestrator.execution.models import ExecutionModel, JobEventModel

TERMINAL_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "EXECUTION_SUCCEEDED",
        "EXECUTION_PARTIAL",
        "EXECUTION_FAILED",
        "JOB_CANCELLED",
        "EXECUTION_SUPERSEDED",
    }
)


class ExecutionOwnerMismatchError(PermissionError):
    """Raised when a caller attempts to access timeline events for another owner's execution."""


class ExecutionNotFoundError(Exception):
    """Raised when the specified execution identifier cannot be found."""


async def record_job_event(
    session: AsyncSession,
    *,
    execution_id: uuid.UUID,
    event_type: str,
    safe_payload: dict[str, Any] | None = None,
) -> JobEventModel:
    """Transactionally records a timeline event with monotonic sequence allocation.

    Uses a PostgreSQL transaction scoped advisory lock on the execution identifier
    to serialize sequence assignment per execution without deadlock hazard across
    worker fencing or reconciliation.
    """
    # 1. Acquire transaction scoped advisory lock for this execution
    lock_expr = sa.text("SELECT pg_advisory_xact_lock(hashtext('job_events:' || :exec_id))")
    await session.execute(lock_expr, {"exec_id": str(execution_id)})

    # 2. Allocate strictly monotonic sequence
    seq_stmt = select(sa.func.coalesce(sa.func.max(JobEventModel.sequence), 0) + 1).where(
        JobEventModel.execution_id == execution_id
    )
    next_seq = (await session.execute(seq_stmt)).scalar() or 1

    event = JobEventModel(
        id=uuid.uuid4(),
        execution_id=execution_id,
        sequence=next_seq,
        event_type=event_type,
        safe_payload=safe_payload or {},
        timestamp=datetime.now(UTC),
    )
    session.add(event)
    await session.flush()
    return event


async def get_job_events(
    session: AsyncSession,
    *,
    execution_id: uuid.UUID,
    owner_id: uuid.UUID | None = None,
    cursor: int | None = None,
    limit: int = 50,
) -> tuple[list[JobEventModel], int | None]:
    """Retrieves paginated timeline events for an execution using sequence cursor.

    Args:
        session: Active database session.
        execution_id: Execution identifier.
        owner_id: Optional owner identifier to enforce tenant isolation.
        cursor: Sequence number after which to fetch (sequence > cursor).
        limit: Max events to return (bounded between 1 and 100).

    Returns:
        tuple of (events_list, next_cursor)
    """
    if owner_id is not None:
        exec_stmt = select(ExecutionModel.owner_id).where(ExecutionModel.id == execution_id)
        real_owner = (await session.execute(exec_stmt)).scalar_one_or_none()
        if real_owner is None:
            raise ExecutionNotFoundError(f"Execution {execution_id} not found")
        if real_owner != owner_id:
            raise ExecutionOwnerMismatchError(
                f"Caller {owner_id} is not authorized to read events for execution {execution_id}"
            )

    clamped_limit = max(1, min(limit, 100))
    stmt = select(JobEventModel).where(JobEventModel.execution_id == execution_id)
    if cursor is not None:
        stmt = stmt.where(JobEventModel.sequence > cursor)
    stmt = stmt.order_by(JobEventModel.sequence.asc()).limit(clamped_limit + 1)

    rows = list((await session.execute(stmt)).scalars().all())
    next_cursor: int | None
    if len(rows) > clamped_limit:
        events = rows[:clamped_limit]
        next_cursor = events[-1].sequence
    elif rows:
        events = rows
        next_cursor = events[-1].sequence
    else:
        events = []
        next_cursor = cursor

    return events, next_cursor


class JobEventCursorReader:
    """Cursor based timeline event reader with owner validation, replay, and terminal draining."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        execution_id: uuid.UUID,
        owner_id: uuid.UUID,
        start_cursor: int = 0,
    ) -> None:
        self.session_factory = session_factory
        self.execution_id = execution_id
        self.owner_id = owner_id
        self.start_cursor = start_cursor
        self.acknowledged_cursor: int = start_cursor
        self.delivered_cursor: int = start_cursor
        self.seen_event_ids: set[tuple[uuid.UUID, int]] = set()

    def acknowledge(self, sequence: int) -> None:
        """Records client acknowledgment of processed event sequence."""
        if sequence > self.acknowledged_cursor:
            self.acknowledged_cursor = sequence

    async def fetch_next_batch(
        self,
        *,
        limit: int = 50,
    ) -> tuple[list[JobEventModel], bool]:
        """Fetches the next batch of unread events, deduplicating and detecting terminal state."""
        async with self.session_factory() as session:
            raw_events, next_seq = await get_job_events(
                session,
                execution_id=self.execution_id,
                owner_id=self.owner_id,
                cursor=self.delivered_cursor,
                limit=limit,
            )

            # Deduplicate by (execution_id, sequence)
            new_events: list[JobEventModel] = []
            for evt in raw_events:
                event_key = (evt.execution_id, evt.sequence)
                if event_key not in self.seen_event_ids:
                    self.seen_event_ids.add(event_key)
                    new_events.append(evt)
                    if evt.sequence > self.delivered_cursor:
                        self.delivered_cursor = evt.sequence

            # Check execution terminal status
            exec_stmt = select(ExecutionModel.status).where(ExecutionModel.id == self.execution_id)
            current_status = (await session.execute(exec_stmt)).scalar_one_or_none()
            is_terminal = current_status in (
                "SUCCEEDED",
                "PARTIAL",
                "FAILED",
                "CANCELLED",
                "SUPERSEDED",
            )

            # If no unread events and job is already terminal, signal completion
            if not new_events and is_terminal:
                return [], True

            return new_events, is_terminal

    async def stream(
        self,
        *,
        poll_interval_seconds: float = 0.3,
        heartbeat_interval_seconds: float = 2.0,
        timeout_seconds: float = 180.0,
        on_heartbeat: Callable[[float], None] | None = None,
    ) -> AsyncIterator[JobEventModel]:
        """Streams timeline events, draining past milestones through terminal completion."""
        deadline = time.monotonic() + timeout_seconds
        last_event_time = time.monotonic()
        last_heartbeat_time = time.monotonic()

        while time.monotonic() < deadline:
            events, is_terminal = await self.fetch_next_batch(limit=50)

            if events:
                for evt in events:
                    last_event_time = time.monotonic()
                    last_heartbeat_time = last_event_time
                    yield evt
                    if evt.event_type in TERMINAL_EVENT_TYPES:
                        return
            else:
                if is_terminal:
                    # Clean termination: no unread events and execution is terminal
                    return

                now = time.monotonic()
                if (
                    heartbeat_interval_seconds is not None
                    and on_heartbeat is not None
                    and (now - last_heartbeat_time >= heartbeat_interval_seconds)
                ):
                    elapsed_waiting = now - last_event_time
                    on_heartbeat(elapsed_waiting)
                    last_heartbeat_time = now

            await asyncio.sleep(poll_interval_seconds)


async def stream_job_events(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    execution_id: uuid.UUID,
    owner_id: uuid.UUID,
    start_cursor: int = 0,
    poll_interval_seconds: float = 0.3,
    heartbeat_interval_seconds: float = 2.0,
    timeout_seconds: float = 180.0,
    on_heartbeat: Callable[[float], None] | None = None,
) -> AsyncIterator[JobEventModel]:
    """Convenience generator for streaming timeline events with a cursor reader."""
    reader = JobEventCursorReader(
        session_factory,
        execution_id=execution_id,
        owner_id=owner_id,
        start_cursor=start_cursor,
    )
    async for event in reader.stream(
        poll_interval_seconds=poll_interval_seconds,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
        timeout_seconds=timeout_seconds,
        on_heartbeat=on_heartbeat,
    ):
        reader.acknowledge(event.sequence)
        yield event


__all__ = [
    "ExecutionNotFoundError",
    "ExecutionOwnerMismatchError",
    "JobEventCursorReader",
    "JobEventModel",
    "TERMINAL_EVENT_TYPES",
    "get_job_events",
    "record_job_event",
    "stream_job_events",
]

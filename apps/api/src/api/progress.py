import logging
from typing import Any

from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from api.orm import JobProgress
from api.store import CloseoutResult
from llmstxt_core.progress import ProgressSnapshot

logger = logging.getLogger(__name__)

# Flush a row on every phase change, the terminal write, and each time the
# counters advance by this many pages (fetched plus described). The crawl
# callback fires far more often than that, and the throttle keeps the write
# rate off the crawl's back.
PROGRESS_FLUSH_EVERY = 5
JOB_RETENTION_HOURS = 72   # matches the remove_old_jobs window


class ProgressWriter:
    def __init__(self, engine: AsyncEngine, job_id: int, site_id: int, page_cap: int) -> None:
        self._engine = engine
        self._job_id = job_id
        self._site_id = site_id
        self._page_cap = page_cap
        self._phase = "queued"
        self._discovered = 0
        self._fetched = 0
        self._described = 0
        self._detail: dict[str, Any] = {}
        self._written_progress = 0   # fetched plus described at the last flush

    def _row(self) -> dict[str, Any]:
        # The full mutable row for this attempt. Every write sends all of it, so
        # an interleaved writer on the same job id (the bounded sweep overlap
        # window) can only replace the row wholesale, never leave a torn mix of
        # one attempt's counters and another's phase. started_at is not here:
        # begin owns it and resets it per attempt.
        return dict(
            site_id=self._site_id, page_cap=self._page_cap, phase=self._phase,
            discovered=self._discovered, fetched=self._fetched, described=self._described,
            detail=self._detail, updated_at=func.now(),
        )

    async def _upsert(self, *, reset_started: bool) -> None:
        # One short independent transaction sending the full row, so an
        # interleaved writer on the same job id can only replace it wholesale.
        # reset_started puts started_at in the conflict update set, which begin
        # wants on a reclaim, while the writes that follow during the attempt must
        # leave it alone. The timestamp is the database clock so the reader
        # compares freshness against the same clock.
        row = self._row()
        set_ = {**row, "started_at": func.now()} if reset_started else row
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                stmt = insert(JobProgress).values(job_id=self._job_id, started_at=func.now(), **row)
                stmt = stmt.on_conflict_do_update(index_elements=["job_id"], set_=set_)
                await session.execute(stmt)

    async def _write(self) -> None:
        # One flush during a running attempt. A write failure never propagates:
        # progress is telemetry, and a failed telemetry write must not fail the
        # job that produced it. The whole body sits under the guard so nothing
        # this method touches can reach the caller.
        try:
            await self._upsert(reset_started=False)
        except Exception:
            logger.warning("progress write failed for job %s", self._job_id, exc_info=True)

    async def begin(self) -> None:
        # Reset the whole row so a reclaimed job id describes only the newest
        # attempt (a retry could carry a different page_cap), started_at included,
        # the one field the writes that follow during the attempt leave alone.
        # Phase queued marks the brief window between claiming and the first
        # crawl callback. The reset stays under the guard alongside the write.
        try:
            self._phase = "queued"
            self._discovered = self._fetched = self._described = 0
            self._detail = {}
            self._written_progress = 0
            await self._upsert(reset_started=True)
        except Exception:
            logger.warning("progress begin failed for job %s", self._job_id, exc_info=True)

    async def on_progress(self, snapshot: ProgressSnapshot) -> None:
        # Progress counts fetched and described together, so the describing pass
        # still ticks the row while fetched sits at its final value. The counter
        # arithmetic stays under the guard so no read of the snapshot can reach
        # the caller.
        try:
            phase_changed = snapshot.phase != self._phase
            self._phase = snapshot.phase
            self._discovered = snapshot.discovered
            self._fetched = snapshot.fetched
            self._described = snapshot.described
            progress = snapshot.fetched + snapshot.described
            if phase_changed or progress - self._written_progress >= PROGRESS_FLUSH_EVERY:
                self._written_progress = progress
                await self._write()
        except Exception:
            logger.warning("progress update failed for job %s", self._job_id, exc_info=True)

    async def mark(self, phase: str) -> None:
        # A phase transition the worker drives directly (assembling, finishing).
        # It carries the latest counters, so a final crawl tail below the
        # throttle still lands.
        # A flush is a flush, so the baseline advances too and the next
        # on_progress throttles from here, not from the older flush.
        try:
            self._phase = phase
            self._written_progress = self._fetched + self._described
            await self._write()
        except Exception:
            logger.warning("progress mark failed for job %s", self._job_id, exc_info=True)

    async def terminal(self, result: CloseoutResult) -> None:
        try:
            if result.status == "superseded":
                # The winning run owns the site's story, so this row is history the
                # derivation would only have to ignore. Delete it.
                async with AsyncSession(self._engine) as session:
                    async with session.begin():
                        await session.execute(
                            delete(JobProgress).where(JobProgress.job_id == self._job_id)
                        )
                return
            if result.check_outcome == "failed":
                self._phase, self._detail = "failed", {"reason": result.reason}
            elif result.reason is not None:
                # A committed changed or unchanged run carrying a reason is a degraded
                # publish. Any degraded reason lands here, so the mapping needs no
                # list and covers whatever future enhancements add.
                self._phase, self._detail = "degraded", {"degraded_reason": result.reason}
            else:
                self._phase, self._detail = "succeeded", {}
            # The terminal write carries the current counters, so keep the
            # baseline honest even though no throttled write follows it.
            self._written_progress = self._fetched + self._described
            await self._write()
        except Exception:
            logger.warning("progress terminal failed for job %s", self._job_id, exc_info=True)

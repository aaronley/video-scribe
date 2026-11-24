"""Sliding-window batch planner with disk-cache reuse, anchors, and budget guard."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from video_scribe.config import RecognitionConfig
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.recognition.prompts import build_anchor_context
from video_scribe.schemas.document_ir import BatchRecognitionResult
from video_scribe.schemas.video import KeyframeRecord, MotionMode
from video_scribe.state.store import JobStore


class BudgetExceededError(RuntimeError):
    """Raised when cumulative VLM spend exceeds ``RecognitionConfig.max_cost_usd``."""


def run_coroutine_sync(coroutine):
    """Run a coroutine from sync code, even if called inside an active event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, coroutine).result()


@dataclass(frozen=True, slots=True)
class BatchPlan:
    batch_id: str
    batch_index: int
    keyframes: tuple[KeyframeRecord, ...]


def plan_batches(
    keyframes: Sequence[KeyframeRecord],
    *,
    batch_size: int,
) -> list[BatchPlan]:
    """Split ordered keyframes into deterministic sliding-window batches."""
    if batch_size < 1:
        raise ValueError("batch_size must be strictly positive")
    ordered = sorted(keyframes, key=lambda record: record.seq_index)
    plans: list[BatchPlan] = []
    for offset in range(0, len(ordered), batch_size):
        index = offset // batch_size
        plans.append(
            BatchPlan(
                batch_id=f"batch_{index:04d}",
                batch_index=index,
                keyframes=tuple(ordered[offset : offset + batch_size]),
            )
        )
    return plans


class BatchRecognizer:
    """Split keyframes into sliding-window batches and run the VLM backend."""

    def __init__(
        self,
        backend: RecognizerBackend,
        store: JobStore,
        config: RecognitionConfig,
        *,
        detected_mode: MotionMode = MotionMode.AUTO,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        self.backend = backend
        self.store = store
        self.config = config
        self.detected_mode = detected_mode
        self._progress = progress or (lambda _message: None)

    def batch_size(self) -> int:
        if self.detected_mode == MotionMode.PAGE_FLIP:
            return self.config.batch_size_page
        # AUTO falls back to the smaller scroll window to minimize boundary overlap.
        return self.config.batch_size_scroll

    def plan(self, keyframes: Sequence[KeyframeRecord]) -> list[BatchPlan]:
        return plan_batches(keyframes, batch_size=self.batch_size())

    def _cached(self, plan: BatchPlan) -> BatchRecognitionResult | None:
        cached = self.store.load_batch(plan.batch_id)
        if cached is None:
            return None
        expected_frames = [record.frame_id for record in plan.keyframes]
        if cached.frame_ids != expected_frames:
            return None
        return cached

    @staticmethod
    def _guard_budget(spent_usd: float, limit_usd: float) -> None:
        if limit_usd > 0.0 and spent_usd >= limit_usd:
            raise BudgetExceededError(
                f"VLM budget exhausted: spent ${spent_usd:.4f} of max_cost_usd ${limit_usd:.4f}"
            )

    def _already_spent(self) -> float:
        return round(sum(batch.cost_usd for batch in self.store.load_batches()), 6)

    async def _close_backend(self) -> None:
        """Best-effort async teardown so pooled sockets never outlive ``asyncio.run``."""
        close = getattr(self.backend, "aclose", None)
        if close is None:
            return
        try:
            await close()
        except Exception as exc:  # pragma: no cover - teardown must never mask results
            self._progress(f"Backend close failed ({exc.__class__.__name__}): {exc}")

    async def run_async(self, keyframes: Sequence[KeyframeRecord]) -> list[BatchRecognitionResult]:
        plans = self.plan(keyframes)
        if not plans:
            return []

        superseded = self.store.delete_batches_from_index(len(plans))
        if superseded:
            self._progress(
                f"Batch plan changed: dropped {superseded} superseded cached batch(es)"
            )

        spent = self._already_spent()
        self._guard_budget(spent, self.config.max_cost_usd)
        results: dict[int, BatchRecognitionResult] = {}

        if self.config.use_sequential_anchor or self.config.concurrency == 1:
            previous: BatchRecognitionResult | None = None
            for plan in plans:
                cached = self._cached(plan)
                if cached is not None:
                    result = cached
                    self._progress(f"{plan.batch_id}: cached ({len(result.blocks)} blocks)")
                else:
                    anchor = build_anchor_context(previous) if previous is not None else None
                    result = await self.backend.recognize_batch(
                        plan.batch_id,
                        plan.batch_index,
                        plan.keyframes,
                        anchor,
                    )
                    spent = round(spent + result.cost_usd, 6)
                    self.store.save_batch(result)
                    self._progress(
                        f"{plan.batch_id}: recognized {len(plan.keyframes)} frames "
                        f"({len(result.blocks)} blocks)"
                    )
                    self._guard_budget(spent, self.config.max_cost_usd)
                results[plan.batch_index] = result
                previous = result
            return [results[index] for index in sorted(results)]

        pending: list[BatchPlan] = []
        for plan in plans:
            cached = self._cached(plan)
            if cached is not None:
                results[plan.batch_index] = cached
                self._progress(f"{plan.batch_id}: cached ({len(cached.blocks)} blocks)")
            else:
                pending.append(plan)

        semaphore = asyncio.Semaphore(self.config.concurrency)
        budget_lock = asyncio.Lock()
        spent_total = spent
        failures: list[Exception] = []

        async def _worker(plan: BatchPlan) -> None:
            nonlocal spent_total
            async with semaphore:
                try:
                    async with budget_lock:
                        self._guard_budget(spent_total, self.config.max_cost_usd)
                    result = await self.backend.recognize_batch(
                        plan.batch_id,
                        plan.batch_index,
                        plan.keyframes,
                        None,
                    )
                    async with budget_lock:
                        spent_total = round(spent_total + result.cost_usd, 6)
                        self.store.save_batch(result)
                        results[plan.batch_index] = result
                    self._progress(
                        f"{plan.batch_id}: recognized {len(plan.keyframes)} frames "
                        f"({len(result.blocks)} blocks)"
                    )
                except Exception as exc:
                    failures.append(exc)

        if pending:
            await asyncio.gather(*(_worker(plan) for plan in pending))
        if failures:
            first = failures[0]
            raise first
        self._guard_budget(spent_total, self.config.max_cost_usd)
        return [results[index] for index in sorted(results)]

    def run(self, keyframes: Sequence[KeyframeRecord]) -> list[BatchRecognitionResult]:
        """Synchronous wrapper used by the pipeline and CLI.

        ``run_coroutine_sync`` may create (and therefore tear down) its own event
        loop, so the backend is closed inside that loop before it exits.
        """

        async def _run_and_close() -> list[BatchRecognitionResult]:
            try:
                return await self.run_async(keyframes)
            finally:
                await self._close_backend()

        return run_coroutine_sync(_run_and_close())

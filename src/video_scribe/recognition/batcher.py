"""Sliding-window batch planner with disk-cache reuse, anchors, and budget guard."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from dataclasses import dataclass

from video_scribe.cancellation import CancelToken, JobCancelledError, raise_if_cancelled
from video_scribe.config import RecognitionConfig
from video_scribe.privacy.models import PrivacyContext, PrivacyPolicyError
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.recognition.prompts import SYSTEM_PROMPT, build_anchor_context
from video_scribe.schemas.document_ir import BatchRecognitionResult
from video_scribe.schemas.video import KeyframeRecord, MotionMode
from video_scribe.state.store import JobStore

CACHE_FINGERPRINT_VERSION = "v1"
PRIVACY_CACHE_FINGERPRINT_VERSION = "v2"


def _effective_photo_enhance(
    config: RecognitionConfig,
    photo_enhance: str | None,
) -> str:
    value = config.photo_enhance if photo_enhance is None else photo_enhance
    return str(value).strip().lower()


def compute_recognition_cache_fingerprint(
    config: RecognitionConfig,
    *,
    prompt_text: str | None = None,
    photo_enhance: str | None = None,
    privacy_context: PrivacyContext | None = None,
) -> str:
    """Hash every input that changes batch semantics, excluding secrets/endpoints.

    With ``privacy_context.enabled`` the digest is versioned as ``v2`` and binds
    the policy fingerprint, mode, authorization, and artifact hashes. A privacy
    context with a blank policy fingerprint fails closed instead of silently
    falling back to the legacy v1 digest.
    """
    prompt = SYSTEM_PROMPT if prompt_text is None else prompt_text
    payload = {
        "provider": str(config.provider).strip().lower(),
        "model": config.model.strip(),
        "photo_enhance": _effective_photo_enhance(config, photo_enhance),
        "prompt_hash": hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16],
        "image_detail": str(config.image_detail).strip().lower(),
        "max_image_long_edge": int(config.max_image_long_edge),
        "temperature": round(float(config.temperature), 4),
        "anchor_mode": bool(config.use_sequential_anchor or config.concurrency == 1),
    }
    version = CACHE_FINGERPRINT_VERSION
    if privacy_context is not None and privacy_context.enabled:
        if not privacy_context.policy_fingerprint.strip():
            raise PrivacyPolicyError(
                "privacy-enabled recognition requires a non-empty policy fingerprint"
            )
        payload["privacy"] = privacy_context.to_fingerprint_dict()
        version = PRIVACY_CACHE_FINGERPRINT_VERSION
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return f"{version}:{digest}"


def cache_fingerprint_matches(
    cached: str | None,
    expected: str,
    *,
    allow_legacy_unfingerprinted: bool = True,
) -> bool:
    """Compare fingerprints, treating ``None``/blank as reusable legacy cache."""
    if cached is None or not str(cached).strip():
        return allow_legacy_unfingerprinted
    return cached == expected


class BudgetExceededError(RuntimeError):
    """Raised when estimated or settled VLM spend exceeds ``RecognitionConfig.max_cost_usd``.

    Note: ``max_cost_usd`` uses pre-dispatch reservation against estimated or
    empirically observed per-batch cost to prevent concurrent burst overshoots,
    but remains a client-side soft cap relative to final upstream provider
    billing unless provider-side hard spend limits are also configured.
    """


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
        cancel_token: CancelToken | None = None,
        cache_fingerprint: str | None = None,
        privacy_context: PrivacyContext | None = None,
        privacy_enabled: bool = False,
    ) -> None:
        self.backend = backend
        self.store = store
        self.config = config
        self.detected_mode = detected_mode
        self._progress = progress or (lambda _message: None)
        self.cancel_token = cancel_token
        self._backend_closed = False
        if privacy_enabled and privacy_context is None:
            raise PrivacyPolicyError(
                "privacy_enabled=True requires a PrivacyContext; refusing to "
                "fall back to an unbound recognition cache fingerprint"
            )
        self.privacy_context = privacy_context
        privacy_on = bool(
            privacy_enabled or (privacy_context is not None and privacy_context.enabled)
        )
        self.privacy_enabled = privacy_on
        if privacy_on:
            if privacy_context is None or not privacy_context.enabled:
                raise PrivacyPolicyError(
                    "privacy enabled requires an enabled PrivacyContext; refusing "
                    "to reuse a non-privacy recognition cache fingerprint"
                )
            if not privacy_context.policy_fingerprint.strip():
                raise PrivacyPolicyError(
                    "privacy enabled requires a non-empty policy_fingerprint"
                )
            expected = compute_recognition_cache_fingerprint(
                config, privacy_context=privacy_context
            )
            if not expected.startswith(f"{PRIVACY_CACHE_FINGERPRINT_VERSION}:"):
                raise PrivacyPolicyError(
                    "privacy recognition cache fingerprint must use the v2 namespace"
                )
            if (
                cache_fingerprint is not None
                and cache_fingerprint.strip()
                and cache_fingerprint.strip() != expected
            ):
                raise PrivacyPolicyError(
                    "explicit cache_fingerprint cannot override the privacy-bound v2 "
                    "fingerprint; refusing a forged or legacy fingerprint"
                )
            self.cache_fingerprint = expected
        else:
            self.cache_fingerprint = (
                cache_fingerprint.strip()
                if cache_fingerprint is not None and cache_fingerprint.strip()
                else compute_recognition_cache_fingerprint(
                    config, privacy_context=privacy_context
                )
            )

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
        if not cache_fingerprint_matches(
            cached.cache_fingerprint,
            self.cache_fingerprint,
            allow_legacy_unfingerprinted=not self.privacy_enabled,
        ):
            self._progress(
                f"{plan.batch_id}: recognition settings changed; re-running this batch"
            )
            return None
        return cached

    @staticmethod
    def _cache_label(result: BatchRecognitionResult) -> str:
        if not (result.cache_fingerprint or "").strip():
            return f"cached (legacy, {len(result.blocks)} blocks)"
        return f"cached ({len(result.blocks)} blocks)"

    @staticmethod
    def _guard_budget(spent_usd: float, limit_usd: float) -> None:
        if limit_usd > 0.0 and spent_usd >= limit_usd:
            raise BudgetExceededError(
                f"VLM budget exhausted: spent ${spent_usd:.4f} of max_cost_usd ${limit_usd:.4f}"
            )

    async def _close_backend(self) -> None:
        """Best-effort async teardown so pooled sockets never outlive ``asyncio.run``."""
        if self._backend_closed:
            return
        self._backend_closed = True
        close = getattr(self.backend, "aclose", None)
        if close is None:
            return
        try:
            await close()
        except Exception as exc:  # pragma: no cover - teardown must never mask results
            self._progress(f"Backend close failed ({exc.__class__.__name__}): {exc}")

    async def _await_sequential_batch(
        self,
        plan: BatchPlan,
        anchor: str | None,
        cancel_ev: asyncio.Event | None,
    ) -> BatchRecognitionResult:
        """Run one anchor-sequential batch while still honouring cancellation."""
        batch_task = asyncio.create_task(
            self.backend.recognize_batch(
                plan.batch_id,
                plan.batch_index,
                plan.keyframes,
                anchor,
            )
        )
        token = self.cancel_token
        if token is None or cancel_ev is None:
            return await batch_task
        cancel_task = asyncio.create_task(cancel_ev.wait())
        try:
            done, _pending = await asyncio.wait(
                {batch_task, cancel_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if batch_task in done:
                return batch_task.result()
            grace = (
                token.shutdown_grace_sec if token.shutdown_requested else token.grace_sec
            )
            done, _pending = await asyncio.wait({batch_task}, timeout=grace)
            if batch_task in done and not batch_task.cancelled():
                return batch_task.result()
            batch_task.cancel()
            await asyncio.gather(batch_task, return_exceptions=True)
            await self._close_backend()
            token.raise_if_cancelled()
            raise token._error()
        finally:
            if not cancel_task.done():
                cancel_task.cancel()
            with suppress(asyncio.CancelledError):
                await cancel_task

    async def run_async(self, keyframes: Sequence[KeyframeRecord]) -> list[BatchRecognitionResult]:
        plans = self.plan(keyframes)
        if not plans:
            return []

        superseded = self.store.delete_batches_from_index(len(plans))
        if superseded:
            self._progress(
                f"Batch plan changed: dropped {superseded} superseded cached batch(es)"
            )

        if self.cancel_token is not None and self.cancel_token.is_cancelled:
            await self._close_backend()
            self.cancel_token.raise_if_cancelled()
        raise_if_cancelled(self.cancel_token)
        results: dict[int, BatchRecognitionResult] = {}

        if self.config.use_sequential_anchor or self.config.concurrency == 1:
            previous: BatchRecognitionResult | None = None
            spent = 0.0
            with (
                self.cancel_token.async_waiter()
                if self.cancel_token is not None
                else nullcontext()
            ) as cancel_ev:
                for plan in plans:
                    if cancel_ev is not None and cancel_ev.is_set():
                        await self._close_backend()
                        self.cancel_token.raise_if_cancelled()
                    cached = self._cached(plan)
                    if cached is not None:
                        result = cached
                        spent = round(spent + result.cost_usd, 6)
                        self._progress(f"{plan.batch_id}: {self._cache_label(result)}")
                    else:
                        self._guard_budget(spent, self.config.max_cost_usd)
                        anchor = (
                            build_anchor_context(previous)
                            if previous is not None
                            else None
                        )
                        result = await self._await_sequential_batch(
                            plan, anchor, cancel_ev
                        )
                        result = result.model_copy(
                            update={"cache_fingerprint": self.cache_fingerprint}
                        )
                        spent = round(spent + result.cost_usd, 6)
                        self.store.save_batch(result)
                        self._progress(
                            f"{plan.batch_id}: recognized {len(plan.keyframes)} frames "
                            f"({len(result.blocks)} blocks)"
                        )
                        if (
                            self.cancel_token is not None
                            and self.cancel_token.is_cancelled
                        ):
                            await self._close_backend()
                            self.cancel_token.raise_if_cancelled()
                        self._guard_budget(spent, self.config.max_cost_usd)
                    results[plan.batch_index] = result
                    previous = result
            if self.cancel_token is not None and self.cancel_token.is_cancelled:
                await self._close_backend()
                self.cancel_token.raise_if_cancelled()
            raise_if_cancelled(self.cancel_token)
            return [results[index] for index in sorted(results)]

        await self._run_concurrent(plans, results)
        return [results[index] for index in sorted(results)]

    async def _run_concurrent(
        self,
        plans: list[BatchPlan],
        results: dict[int, BatchRecognitionResult],
    ) -> None:
        pending: list[BatchPlan] = []
        spent = 0.0
        for plan in plans:
            cached = self._cached(plan)
            if cached is not None:
                results[plan.batch_index] = cached
                spent = round(spent + cached.cost_usd, 6)
                self._progress(f"{plan.batch_id}: {self._cache_label(cached)}")
            else:
                pending.append(plan)

        if not pending:
            return

        semaphore = asyncio.Semaphore(self.config.concurrency)
        budget_cond = asyncio.Condition()
        spent_total = spent
        reserved_total = 0.0
        max_observed_cost = max((r.cost_usd for r in results.values()), default=0.0)
        price_probe_done = bool(results)
        price_probe_active = False
        budget_exhausted: BudgetExceededError | None = None
        failures: list[Exception] = []
        in_flight: set[asyncio.Task[None]] = set()
        limit_usd = float(self.config.max_cost_usd)
        estimator = getattr(self.backend, "estimate_batch_cost_usd", None)

        def _estimate_reserve(plan: BatchPlan) -> float | None:
            if callable(estimator):
                try:
                    raw = estimator(plan.keyframes)
                    if raw is not None:
                        return max(0.0, float(raw))
                except Exception:
                    return None
            return None

        async def _worker(plan: BatchPlan) -> None:
            nonlocal spent_total, reserved_total, max_observed_cost
            nonlocal price_probe_done, price_probe_active, budget_exhausted
            async with semaphore:
                task = asyncio.current_task()
                if task is not None:
                    in_flight.add(task)
                reserved = 0.0
                owns_probe = False
                try:
                    raise_if_cancelled(self.cancel_token)
                    explicit_est = _estimate_reserve(plan) if limit_usd > 0.0 else None
                    async with budget_cond:
                        while (
                            limit_usd > 0.0
                            and explicit_est is None
                            and not price_probe_done
                            and price_probe_active
                            and budget_exhausted is None
                        ):
                            raise_if_cancelled(self.cancel_token)
                            await budget_cond.wait()
                        raise_if_cancelled(self.cancel_token)
                        if budget_exhausted is not None:
                            raise budget_exhausted
                        if limit_usd > 0.0:
                            projected_base = round(spent_total + reserved_total, 6)
                            self._guard_budget(projected_base, limit_usd)
                            if explicit_est is not None:
                                reserved = explicit_est
                            elif price_probe_done:
                                reserved = max_observed_cost
                            else:
                                owns_probe = True
                                price_probe_active = True
                            if reserved > 0.0:
                                projected = round(projected_base + reserved, 6)
                                if projected > limit_usd:
                                    err = BudgetExceededError(
                                        f"VLM budget pre-reservation exhausted: "
                                        f"spent+reserved ${projected_base:.4f} + est "
                                        f"${reserved:.4f} > max_cost_usd ${limit_usd:.4f}"
                                    )
                                    budget_exhausted = err
                                    reserved = 0.0
                                    budget_cond.notify_all()
                                    raise err
                            reserved_total = round(reserved_total + reserved, 6)
                    result = await self.backend.recognize_batch(
                        plan.batch_id,
                        plan.batch_index,
                        plan.keyframes,
                        None,
                    )
                    result = result.model_copy(
                        update={"cache_fingerprint": self.cache_fingerprint}
                    )
                    async with budget_cond:
                        reserved_total = max(0.0, round(reserved_total - reserved, 6))
                        reserved = 0.0
                        spent_total = round(spent_total + result.cost_usd, 6)
                        if result.cost_usd > max_observed_cost:
                            max_observed_cost = result.cost_usd
                        if owns_probe:
                            owns_probe = False
                            price_probe_active = False
                            price_probe_done = True
                        self.store.save_batch(result)
                        results[plan.batch_index] = result
                        if (
                            limit_usd > 0.0
                            and spent_total >= limit_usd
                            and budget_exhausted is None
                        ):
                            budget_exhausted = BudgetExceededError(
                                f"VLM budget exhausted: spent ${spent_total:.4f} of "
                                f"max_cost_usd ${limit_usd:.4f}"
                            )
                        budget_cond.notify_all()
                    self._progress(
                        f"{plan.batch_id}: recognized {len(plan.keyframes)} frames "
                        f"({len(result.blocks)} blocks)"
                    )
                except JobCancelledError as exc:
                    failures.append(exc)
                    raise
                except Exception as exc:
                    failures.append(exc)
                finally:
                    if reserved > 0.0 or owns_probe:
                        async with budget_cond:
                            if reserved > 0.0:
                                reserved_total = max(
                                    0.0, round(reserved_total - reserved, 6)
                                )
                            if owns_probe:
                                price_probe_active = False
                            budget_cond.notify_all()
                    if task is not None:
                        in_flight.discard(task)

        tasks = [asyncio.create_task(_worker(plan)) for plan in pending]
        cancelled = False
        if self.cancel_token is None:
            await asyncio.gather(*tasks, return_exceptions=True)
        else:
            with self.cancel_token.async_waiter() as cancel_ev:
                cancel_wait = asyncio.create_task(cancel_ev.wait())
                try:
                    all_done = asyncio.gather(*tasks, return_exceptions=True)
                    done, _pending = await asyncio.wait(
                        {cancel_wait, all_done},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if cancel_wait in done and cancel_ev.is_set():
                        await self._stop_in_flight(tasks, in_flight)
                        cancelled = True
                    else:
                        await all_done
                finally:
                    cancel_wait.cancel()
                    with suppress(asyncio.CancelledError):
                        await cancel_wait

        if cancelled:
            await self._close_backend()
            self.cancel_token.raise_if_cancelled()
        cancel_exc = next(
            (exc for exc in failures if isinstance(exc, JobCancelledError)), None
        )
        if cancel_exc is not None:
            await self._close_backend()
            raise cancel_exc
        if failures:
            first = failures[0]
            raise first
        self._guard_budget(spent_total, self.config.max_cost_usd)

    async def _stop_in_flight(
        self,
        tasks: Sequence[asyncio.Task[None]],
        in_flight: set[asyncio.Task[None]],
    ) -> None:
        """Cancel queued work, then give already-dispatched batches a short grace."""
        for task in tasks:
            if not task.done() and task not in in_flight:
                task.cancel()
        if in_flight:
            token = self.cancel_token
            grace = (
                token.shutdown_grace_sec
                if token is not None and token.shutdown_requested
                else (token.grace_sec if token is not None else 5.0)
            )
            _done, still_running = await asyncio.wait(set(in_flight), timeout=grace)
            for task in still_running:
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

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

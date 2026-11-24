"""VLM recognition backends, prompts, and sliding-window batching."""

from video_scribe.recognition.base import MockRecognizer, RecognizerBackend
from video_scribe.recognition.batcher import (
    BatchPlan,
    BatchRecognizer,
    BudgetExceededError,
    plan_batches,
    run_coroutine_sync,
)
from video_scribe.recognition.openai_vlm import (
    OpenAIVLMRecognizer,
    SyncOpenAIBoundaryArbiter,
    VLMResponseError,
    parse_blocks_payload,
)
from video_scribe.recognition.prompts import (
    SYSTEM_PROMPT,
    build_anchor_context,
    build_user_prompt,
)

__all__ = [
    "SYSTEM_PROMPT",
    "BatchPlan",
    "BatchRecognizer",
    "BudgetExceededError",
    "MockRecognizer",
    "OpenAIVLMRecognizer",
    "RecognizerBackend",
    "SyncOpenAIBoundaryArbiter",
    "VLMResponseError",
    "build_anchor_context",
    "build_user_prompt",
    "parse_blocks_payload",
    "plan_batches",
    "run_coroutine_sync",
]

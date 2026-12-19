import logging
import time

from utils.stage_context import raise_if_cancelled

logger = logging.getLogger(__name__)

# Errors that come from the bundled Claude CLI subprocess crashing — same
# inputs hit the same crash, so retrying just burns time and tokens.
_NON_TRANSIENT_MARKERS = (
    "CLINotFoundError",
)

# Process errors (CLI exit code != 0) can be transient (TCC blip, API 503),
# but we don't want to burn 3 fast retries on them.
_PROCESS_ERROR_MARKERS = (
    "Command failed with exit code",
)


def _is_non_transient(e: Exception) -> bool:
    # Circuit open is non-retryable by type — avoid a circular import by
    # checking the class name rather than importing from llm_client.
    # LlmTruncatedError is also non-retryable: retrying just burns the
    # already-exhausted budget again. The caller (research agent etc.)
    # surfaces the truncation with a helpful message.
    if type(e).__name__ in ("LlmCircuitOpen", "LlmTruncatedError", "LlmUsageLimitError",
                            "StageCancelledError"):
        return True
    msg = str(e)
    return any(m in msg for m in _NON_TRANSIENT_MARKERS)


def _is_rate_limit(e: Exception) -> bool:
    return type(e).__name__ == "LlmRateLimitError"


def _is_process_error(e: Exception) -> bool:
    msg = str(e)
    return any(m in msg for m in _PROCESS_ERROR_MARKERS)


def retry(func, retries=3, delay=1):
    for i in range(retries):
        raise_if_cancelled()
        try:
            return func()
        except Exception as e:
            if _is_non_transient(e):
                logger.warning(f"Non-transient error, not retrying: {e}")
                raise
            if _is_process_error(e):
                # Process errors get 2 retries with a 15s backoff to let
                # transient TCC / API errors clear before giving up.
                process_retries = 2
                for j in range(process_retries):
                    logger.warning(f"Process error attempt {j + 1}/{process_retries}: {e}. Retrying in 15s...")
                    time.sleep(15)
                    try:
                        return func()
                    except Exception as e2:
                        if _is_non_transient(e2):
                            raise
                        e = e2
                raise e
            if i == retries - 1:
                raise
            # Exponential backoff for API rate limits; fixed delay for other transient errors.
            wait = delay * (2 ** i) if _is_rate_limit(e) else delay
            logger.warning(f"Attempt {i + 1}/{retries} failed: {e}. Retrying in {wait}s...")
            time.sleep(wait)

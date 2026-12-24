from __future__ import annotations
import asyncio
import concurrent.futures
import contextvars
import json
import logging
import threading
import time
from typing import Any

from openai import OpenAI

from utils.stage_context import StageCancelledError, is_cancelled, raise_if_cancelled

# ---------------------------------------------------------------------------
# Per-task cost accumulator
#
# A mutable bucket held in a ContextVar. reset_task_cost() installs a fresh
# bucket in the caller's context; every thread hop that runs under
# contextvars.copy_context() (stage budget threads, SDK tool threads) shares
# the *same* bucket object, so spend recorded inside a stage is visible to the
# executor's cost-ceiling check. (A thread-local lost all of it: each stage ran
# in a fresh thread, so the ceiling always saw $0.)
# ---------------------------------------------------------------------------

class _CostBucket:
    __slots__ = ("input_tokens", "output_tokens", "cache_read_tokens",
                 "cache_write_tokens", "cost_usd", "by_stage", "budget_usd", "lock")

    def __init__(self, budget_usd: float | None = None):
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_write_tokens = 0
        self.cost_usd = 0.0
        self.by_stage: dict[str, dict] = {}   # agent name -> token/cost totals
        self.budget_usd = budget_usd          # what this run may spend; None = no limit
        self.lock = threading.Lock()


_task_cost: contextvars.ContextVar["_CostBucket | None"] = contextvars.ContextVar(
    "task_cost", default=None
)


def reset_task_cost(budget_usd: float | None = None) -> None:
    """Start a fresh bucket. *budget_usd* is what this run may still spend."""
    _task_cost.set(_CostBucket(budget_usd))


# A call made when the budget is (nearly) gone still gets this much: the
# escalation that asks a human for more budget is itself an LLM call.
_MIN_CALL_BUDGET_USD = 0.25


def _call_budget(tier_budget: float) -> float:
    """Per-call cap: the tier's cap, or what is left of the task's if lower.

    The task ceiling is only checked between stages, so without this one long
    tool loop could overshoot it by the whole per-call cap.
    """
    bucket = _task_cost.get()
    if bucket is None or bucket.budget_usd is None:
        return tier_budget
    with bucket.lock:
        left = bucket.budget_usd - bucket.cost_usd
    return min(tier_budget, max(left, _MIN_CALL_BUDGET_USD))


def _accum_tokens(input_tok: int, output_tok: int, cost: float | None = None,
                  cache_read: int = 0, cache_write: int = 0) -> None:
    bucket = _task_cost.get()
    if bucket is None:
        bucket = _CostBucket()
        _task_cost.set(bucket)
    with bucket.lock:
        bucket.input_tokens += input_tok or 0
        bucket.output_tokens += output_tok or 0
        bucket.cache_read_tokens += cache_read or 0
        bucket.cache_write_tokens += cache_write or 0
        if cost:
            bucket.cost_usd += cost
        stage = bucket.by_stage.setdefault(current_agent.get() or "other", {
            "calls": 0, "input_tokens": 0, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0,
        })
        stage["calls"] += 1
        stage["input_tokens"] += input_tok or 0
        stage["output_tokens"] += output_tok or 0
        stage["cache_read_tokens"] += cache_read or 0
        stage["cache_write_tokens"] += cache_write or 0
        stage["cost_usd"] += cost or 0.0


def get_stage_usage() -> dict[str, dict]:
    """Token and cost totals per agent since reset_task_cost()."""
    bucket = _task_cost.get()
    if bucket is None:
        return {}
    with bucket.lock:
        return {name: dict(totals) for name, totals in bucket.by_stage.items()}


def _estimated_cost(seen: dict[str, tuple[str, dict]]) -> float:
    from utils.llm_pricing import estimate_cost
    return sum(estimate_cost(model, usage) or 0.0 for model, usage in seen.values())


def _budget_option(model: str, budget: float) -> dict:
    """The CLI's own budget option, only for models we have no price for.

    With it the CLI tells the model how much money is left, and a small number
    seems to make the model hold back or return an empty answer. For known
    prices _collect_final_text enforces the budget without the model knowing.
    """
    from utils.llm_pricing import estimate_cost
    return {"max_budget_usd": budget} if estimate_cost(model, {}) is None else {}


def _account_unreported(seen: dict[str, tuple[str, dict]]) -> None:
    """Count a call that ended without a ResultMessage (killed or crashed).

    *seen* maps message id -> (model, usage) for the messages that did arrive.
    Tokens of a message still being generated when the call was killed are
    unknown, so this is a lower bound; before, such calls counted as free.
    """
    if not seen:
        return
    from utils.llm_pricing import estimate_cost
    total = {"in": 0, "out": 0, "read": 0, "write": 0}
    cost = 0.0
    for model, usage in seen.values():
        total["in"] += usage.get("input_tokens") or 0
        total["out"] += usage.get("output_tokens") or 0
        total["read"] += usage.get("cache_read_input_tokens") or 0
        total["write"] += usage.get("cache_creation_input_tokens") or 0
        price = estimate_cost(model, usage)
        if price is None:
            logger.warning(f"{_agent_prefix()}no price known for model {model!r}; "
                           f"its unreported spend is not counted")
        cost += price or 0.0
    _accum_tokens(total["in"], total["out"], cost,
                  cache_read=total["read"], cache_write=total["write"])
    logger.warning(f"{_agent_prefix()}sdk:no_result estimated cost=${cost:.4f} "
                   f"from {len(seen)} message(s)")


def get_task_cost() -> dict:
    bucket = _task_cost.get()
    if bucket is None:
        return {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
                "cache_write_tokens": 0, "cost_usd": 0.0}
    with bucket.lock:
        return {
            "input_tokens": bucket.input_tokens,
            "output_tokens": bucket.output_tokens,
            "cache_read_tokens": bucket.cache_read_tokens,
            "cache_write_tokens": bucket.cache_write_tokens,
            "cost_usd": bucket.cost_usd,
        }

# Persistent executor for SDK tool calls.  asyncio.to_thread() delegates to
# the event loop's default executor, which asyncio.run() shuts down on exit.
# When _run_sync() runs asyncio.run() inside a worker thread, the cleanup of
# one event loop can mark concurrent.futures.thread._shutdown=True, killing
# every subsequent tool submission.  A module-level executor is never torn down
# during normal execution, avoiding the race entirely.
_TOOL_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=32, thread_name_prefix="sdk_tool"
)
from config import (
    OPENAI_API_KEY,
    SMART_MODEL,
    USE_CLAUDE_CODE,
    # Per-tier limits
    CLAUDE_CODE_SMART_MAX_TURNS,
    CLAUDE_CODE_FAST_MAX_TURNS,
    CLAUDE_CODE_SMART_MAX_BUDGET_USD,
    CLAUDE_CODE_FAST_MAX_BUDGET_USD,
    CLAUDE_CODE_SMART_EFFORT,
    CLAUDE_CODE_FAST_EFFORT,
    # Timeout config
    CLAUDE_CODE_HARD_TIMEOUT_SEC,
    CLAUDE_CODE_IDLE_TIMEOUT_SEC,
    CLAUDE_CODE_FIRST_MESSAGE_TIMEOUT_SEC,
    # Autonomy governor — OpenAI-path tool-turn caps
    MAX_TOOL_TURNS_SMART,
    MAX_TOOL_TURNS_FAST,
)
from utils.model_router import AGENT_TIERS

logger = logging.getLogger(__name__)

# Set by the pipeline executor before each agent stage runs so log lines
# from this module can identify which agent is talking when multiple
# pipelines run concurrently.
current_agent: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_agent", default=""
)

# Set by the pipeline executor for stages whose agent is allowed to use
# local Claude Code MCP servers / Skills. Value shape:
#   {"task_id": str, "mcp_servers": list[str], "skills": list[str], "db": DbManager}
# Default empty dict means "no local tools — sandbox behaviour unchanged".
current_task_local_tools: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "current_task_local_tools", default={}
)


def _agent_prefix() -> str:
    name = current_agent.get()
    return f"[{name}] " if name else ""


# Explicit per-request timeout so a single hung HTTP call can't stall a stage
# indefinitely (the tool loop makes many calls; each is individually bounded).
client = OpenAI(api_key=OPENAI_API_KEY, timeout=300.0, max_retries=2)


# ---------------------------------------------------------------------------
# Custom exception hierarchy
# ---------------------------------------------------------------------------

class LlmError(Exception):
    """Base class for LLM backend errors."""


class LlmTimeoutError(LlmError):
    """Hard wall-clock deadline expired before the stream finished."""


class LlmIdleTimeoutError(LlmError):
    """No SDK message arrived for longer than the idle-timeout window."""


class LlmFirstMessageTimeoutError(LlmError):
    """The SDK did not produce its first message before the warmup window expired."""


class LlmEmptyResponseError(LlmError):
    """The SDK stream ended without producing any assistant text."""


class LlmCircuitOpen(LlmError):
    """Circuit breaker is open — too many recent timeouts for this model."""


class LlmRateLimitError(LlmError):
    """Anthropic API rate limit hit — transient, safe to retry with backoff."""


class LlmUsageLimitError(LlmError):
    """The account's usage limit was reached. Not retryable until the reset;
    utils.usage_pause has already paused all agent work."""


class LlmAuthError(LlmError):
    """The Claude CLI is not logged in, or its login expired. A retry can't help."""


class LlmTruncatedError(LlmError):
    """The SDK terminated the stream before the model finished naturally:
    max_turns, max_budget, max_tokens, or error_during_execution. Salvaged
    text here is mid-investigation narration, NOT a final answer."""

    def __init__(self, reason: str, salvaged: str, num_turns: int):
        self.reason = reason
        self.salvaged = salvaged
        self.num_turns = num_turns
        super().__init__(
            f"LLM stream truncated ({reason}) after {num_turns} turns; "
            f"salvaged {len(salvaged)} chars"
        )


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------

class LlmCircuitBreaker:
    """Per-(provider, model) sliding-window circuit breaker.

    Opens after THRESHOLD timeouts within WINDOW_SEC seconds.
    Half-opens after RECOVER_SEC, allowing one probe call through.
    Thread-safe (GIL is sufficient for dict/list ops on CPython;
    a threading.Lock is used for the state transitions).
    """

    THRESHOLD = 3        # timeouts to trigger open
    WINDOW_SEC = 300     # 5-minute sliding window
    RECOVER_SEC = 60     # wait before half-open probe

    def __init__(self):
        import threading
        self._lock = threading.Lock()
        # key → {"timestamps": [float, ...], "open_at": float|None}
        self._state: dict[str, dict] = {}

    def _key(self, provider: str, model: str, role: str = "") -> str:
        return f"{role}:{provider}:{model}" if role else f"{provider}:{model}"

    def _get(self, key: str) -> dict:
        if key not in self._state:
            self._state[key] = {"timestamps": [], "open_at": None}
        return self._state[key]

    def record_timeout(self, provider: str, model: str, role: str = "") -> None:
        key = self._key(provider, model, role)
        now = time.monotonic()
        with self._lock:
            s = self._get(key)
            s["timestamps"].append(now)
            # Evict timestamps outside the window
            cutoff = now - self.WINDOW_SEC
            s["timestamps"] = [t for t in s["timestamps"] if t >= cutoff]
            if len(s["timestamps"]) >= self.THRESHOLD:
                s["open_at"] = now
                logger.warning(
                    f"Circuit breaker OPEN for {key} after "
                    f"{len(s['timestamps'])} timeouts in {self.WINDOW_SEC}s"
                )

    def check(self, provider: str, model: str, role: str = "") -> None:
        """Raise LlmCircuitOpen if the circuit is open and not yet half-open."""
        key = self._key(provider, model, role)
        now = time.monotonic()
        with self._lock:
            s = self._get(key)
            open_at = s.get("open_at")
            if open_at is None:
                return
            # Evict timestamps that have aged out of the window. If after
            # eviction the count falls below threshold, auto-close the circuit.
            cutoff = now - self.WINDOW_SEC
            s["timestamps"] = [t for t in s["timestamps"] if t >= cutoff]
            if len(s["timestamps"]) < self.THRESHOLD:
                s["open_at"] = None
                return
            if now - open_at >= self.RECOVER_SEC:
                # Half-open: clear open state, allow one probe through
                s["open_at"] = None
                s["timestamps"] = []
                logger.info(f"Circuit breaker HALF-OPEN probe allowed for {key}")
                return
        raise LlmCircuitOpen(
            f"Circuit breaker open for {key}; too many recent timeouts. "
            f"Will retry after {self.RECOVER_SEC}s."
        )

    def reset(self, provider: str, model: str, role: str = "") -> None:
        """Clear state for a key (used after a successful call)."""
        key = self._key(provider, model, role)
        with self._lock:
            self._state.pop(key, None)


# Module-level singleton shared by all calls in this process.
_circuit_breaker = LlmCircuitBreaker()

# Limit concurrent single-turn SDK subprocesses to prevent auth contention.
# run_with_tools calls are excluded — they are long-lived and need concurrency.
_SDK_CALL_SEMAPHORE = threading.Semaphore(3)


# ---------------------------------------------------------------------------
# Tier detection
# ---------------------------------------------------------------------------

def _tier_opts(tier: str) -> dict:
    """Return the per-tier option values as a plain dict."""
    if tier == "fast":
        return {
            "max_turns": CLAUDE_CODE_FAST_MAX_TURNS,
            "max_budget_usd": CLAUDE_CODE_FAST_MAX_BUDGET_USD,
            "effort": CLAUDE_CODE_FAST_EFFORT,
        }
    return {
        "max_turns": CLAUDE_CODE_SMART_MAX_TURNS,
        "max_budget_usd": CLAUDE_CODE_SMART_MAX_BUDGET_USD,
        "effort": CLAUDE_CODE_SMART_EFFORT,
    }


# ---------------------------------------------------------------------------
# Helpers shared by both backends
# ---------------------------------------------------------------------------

def _log_sdk_stderr(line: str) -> None:
    line = (line or "").rstrip()
    if line:
        logger.warning(f"[claude-cli stderr] {line}")


def _split_system_and_turns(messages: list) -> tuple[str, str]:
    """Split OpenAI-style messages into a system prompt and a flattened user/assistant prompt."""
    system_parts = []
    turn_parts = []
    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content") or ""
        if role == "system":
            system_parts.append(content)
        elif role == "user":
            turn_parts.append(f"<human>\n{content}\n</human>")
        elif role == "assistant":
            turn_parts.append(f"<assistant>\n{content}\n</assistant>")
        elif role == "tool":
            turn_parts.append(f"<tool_result>\n{content}\n</tool_result>")
    return "\n\n".join(system_parts), "\n\n".join(turn_parts)


def _run_sync(coro):
    """Run an async coroutine from sync code, even if a loop is already running.

    When we offload to a worker thread (because a loop is already running in
    this one), we copy the current context so ContextVars like ``current_agent``
    propagate into the worker — otherwise log prefixes would silently drop.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, coro).result()


# ---------------------------------------------------------------------------
# Claude Agent SDK backend — stream consumer
# ---------------------------------------------------------------------------

# How often a running call checks whether its stage was cancelled.
_CANCEL_POLL_SEC = 1.0


async def _expire_when_cancelled(deadline: asyncio.Timeout) -> None:
    """Expire *deadline* as soon as the stage making this call is cancelled."""
    while not is_cancelled():
        await asyncio.sleep(_CANCEL_POLL_SEC)
    deadline.reschedule(asyncio.get_running_loop().time())


async def _collect_final_text(stream, hard_timeout: int, idle_timeout: int,
                              first_message_timeout: int,
                              budget_usd: float | None = None) -> str:
    """Drain the SDK message stream and return the final assistant text.

    Applies three nested timeouts:
    - *hard_timeout*: absolute wall-clock cap for the entire call.
    - *first_message_timeout*: how long we'll wait for the SDK's first message.
      Time-to-first-token can be long on large prompts (model still ingesting)
      and shouldn't be conflated with a stalled subprocess.
    - *idle_timeout*: takes over once the stream is flowing — rescheduled on
      every subsequent message; aborts if the subprocess goes silent.

    *budget_usd* stops a tool loop once its estimated spend passes it, by raising
    ``LlmTruncatedError("max_budget")``. A message without a tool call is a final
    answer that is already paid for, so it is never thrown away.

    On timeout, raises ``LlmTimeoutError`` or ``LlmIdleTimeoutError``.
    On non-timeout SDK errors: salvages already-captured assistant text if
    available (e.g. budget-exceeded after a complete turn), otherwise
    re-raises.  Empty stream at end of iteration raises ``LlmEmptyResponseError``.
    """
    from claude_agent_sdk import AssistantMessage, TextBlock, ResultMessage
    try:
        from claude_agent_sdk import ToolUseBlock
    except ImportError:
        ToolUseBlock = None

    prefix = _agent_prefix()
    t0 = time.monotonic()
    final_text = ""
    last_assistant_text = ""
    first_message_seen = False
    # The CLI reports failures such as an expired login as ordinary text with
    # only a flag set. Without this, that text was used as the model's answer
    # (it once became a git commit message).
    sdk_error = ""
    # Usage per message id, for calls that die before reporting their cost.
    seen_usage: dict[str, tuple[str, dict]] = {}
    logger.info(
        f"{prefix}sdk:stream_started hard_timeout={hard_timeout}s "
        f"first_message_timeout={first_message_timeout}s idle_timeout={idle_timeout}s"
    )

    loop = asyncio.get_running_loop()
    cancel_watch = None

    try:
        async with asyncio.timeout(hard_timeout) as hard_handle:
            cancel_watch = asyncio.create_task(_expire_when_cancelled(hard_handle))
            # Inner deadline starts as the warmup window (time-to-first-message),
            # then is rescheduled to the tighter idle window once the stream is
            # flowing. Same handle, two phases.
            async with asyncio.timeout(first_message_timeout) as idle_handle:
                async for message in stream:
                    if not first_message_seen:
                        first_message_seen = True
                    idle_handle.reschedule(loop.time() + idle_timeout)
                    elapsed = time.monotonic() - t0

                    if isinstance(message, AssistantMessage):
                        sdk_error = getattr(message, "error", None) or ""
                        msg_usage = getattr(message, "usage", None)
                        if isinstance(msg_usage, dict):
                            # One message arrives as several events with the
                            # same id; the last one has the fullest count.
                            msg_id = getattr(message, "message_id", None) or str(len(seen_usage))
                            seen_usage[msg_id] = (getattr(message, "model", "") or "", msg_usage)
                        for block in message.content:
                            if isinstance(block, TextBlock):
                                last_assistant_text = block.text
                                snippet = block.text.strip().replace("\n", " ")
                                logger.info(
                                    f"{prefix}sdk:assistant_text len={len(block.text)} "
                                    f"elapsed={elapsed:.1f}s snippet={snippet[:200]!r}"
                                )
                            elif ToolUseBlock is not None and isinstance(block, ToolUseBlock):
                                logger.info(
                                    f"{prefix}sdk:tool_use name={block.name} elapsed={elapsed:.1f}s"
                                )
                                spent = _estimated_cost(seen_usage)
                                if budget_usd is not None and spent > budget_usd:
                                    logger.warning(f"{prefix}sdk:truncated reason=max_budget "
                                                   f"spent=${spent:.2f} budget=${budget_usd:.2f}")
                                    raise LlmTruncatedError(
                                        reason="max_budget", salvaged=last_assistant_text,
                                        num_turns=len(seen_usage))
                    elif isinstance(message, ResultMessage):
                        final_text = message.result or last_assistant_text
                        if getattr(message, "is_error", False) is True:
                            sdk_error = sdk_error or "error"
                        usage = getattr(message, "usage", None) or {}
                        cost = getattr(message, "total_cost_usd", None)
                        cache_read = usage.get("cache_read_input_tokens", 0)
                        cache_create = usage.get("cache_creation_input_tokens", 0)
                        input_tok = usage.get("input_tokens", 0)
                        output_tok = usage.get("output_tokens", 0)
                        _accum_tokens(input_tok, output_tok, cost,
                                      cache_read=cache_read, cache_write=cache_create)
                        seen_usage.clear()      # reported; nothing left to estimate
                        logger.info(
                            f"{prefix}sdk:result cost=${cost} "
                            f"input={input_tok} output={output_tok} "
                            f"cache_read={cache_read} cache_create={cache_create} "
                            f"elapsed={elapsed:.1f}s"
                        )

                        # Detect truncation. ResultMessage.subtype is one of
                        # {"success", "error", "error_max_turns",
                        # "error_during_execution"}. stop_reason may be
                        # "max_tokens" or "max_budget" even when subtype is
                        # "success". In any of these cases the last assistant
                        # text is mid-thought narration, not a final answer —
                        # we MUST raise instead of returning salvaged text
                        # that would otherwise be silently treated as the
                        # model's verdict (e.g. ResearchAgent then wrote a
                        # 122-byte empty research.md).
                        subtype = getattr(message, "subtype", "") or ""
                        stop_reason = getattr(message, "stop_reason", None)
                        truncation_reason: str | None = None
                        if subtype == "error_max_turns":
                            truncation_reason = "max_turns"
                        elif subtype == "error_max_budget_usd":
                            truncation_reason = "max_budget"
                        elif subtype == "error_during_execution":
                            truncation_reason = "error_during_execution"
                        elif stop_reason in ("max_tokens", "max_budget"):
                            truncation_reason = stop_reason
                        elif getattr(message, "is_error", False) and subtype != "success":
                            truncation_reason = subtype or "unknown_error"

                        if truncation_reason:
                            num_turns = getattr(message, "num_turns", 0)
                            logger.warning(
                                f"{prefix}sdk:truncated reason={truncation_reason} "
                                f"turns={num_turns} salvaged={len(final_text)} chars"
                            )
                            raise LlmTruncatedError(
                                reason=truncation_reason,
                                salvaged=final_text or last_assistant_text,
                                num_turns=num_turns,
                            )

    except TimeoutError as exc:
        # Determine which deadline fired.
        elapsed = time.monotonic() - t0
        salvaged = final_text or last_assistant_text
        if is_cancelled():
            logger.info(f"{prefix}sdk:cancelled elapsed={elapsed:.1f}s (stage timed out)")
            raise StageCancelledError("LLM call stopped: its stage was cancelled") from exc
        if hard_handle.expired():
            raise LlmTimeoutError(
                f"hard timeout {hard_timeout}s expired after {elapsed:.1f}s; "
                f"salvaged={len(salvaged)} chars"
            ) from exc
        if not first_message_seen:
            raise LlmFirstMessageTimeoutError(
                f"no SDK message in first {first_message_timeout}s "
                f"(elapsed={elapsed:.1f}s total); salvaged={len(salvaged)} chars"
            ) from exc
        raise LlmIdleTimeoutError(
            f"no SDK message for {idle_timeout}s (elapsed={elapsed:.1f}s total); "
            f"salvaged={len(salvaged)} chars"
        ) from exc

    except LlmTruncatedError:
        # Truncation is NOT a post-hoc CLI exit code — it means the model
        # was cut off mid-investigation (max_turns, max_budget, max_tokens).
        # The "salvaged" text in this case is narration like "Let me read
        # the next file…", not a real answer. Re-raise so callers see
        # the truncation instead of silently treating narration as the
        # final response.
        raise

    except Exception as exc:
        # The bundled Claude CLI sometimes exits non-zero *after* the model has
        # already produced a complete final assistant message — most commonly
        # when --max-budget-usd is exceeded on the very turn that produced the
        # answer.  We've already paid for that turn; throwing the captured text
        # away just to honor a post-hoc exit code costs the user money and
        # produces a hard task failure for what was really a successful run.
        salvaged = final_text or last_assistant_text
        if salvaged:
            logger.warning(
                f"{prefix}SDK raised {type(exc).__name__} after final assistant "
                f"text was captured ({len(salvaged)} chars); salvaging the "
                f"completed response. Underlying error: {exc}"
            )
        else:
            raise

    finally:
        _account_unreported(seen_usage)
        if cancel_watch is not None:
            cancel_watch.cancel()
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            try:
                # Bound teardown: a wedged CLI subprocess can make aclose() block
                # forever, which would defeat the hard-timeout and hang the call.
                await asyncio.wait_for(aclose(), timeout=10)
            except Exception:
                pass

    result = final_text or last_assistant_text
    if not result:
        raise LlmEmptyResponseError(
            "SDK stream ended without producing any assistant text"
        )
    return check_result_text(result, sdk_error)


def check_result_text(result: str, sdk_error: str = "") -> str:
    """Turn backend errors that arrive as ordinary assistant text into exceptions.

    Network failures and API rate limits (transient), and the account usage
    limit, which also pauses all agent work until the reset (utils.usage_pause).

    *sdk_error* is the error code the SDK attached to the message, if any. The
    usage limit is checked before it: the SDK can tag that message as a plain
    rate limit, which would be retried instead of waited out.
    """
    if "ZlibError" in result or ("API Error:" in result and "fetch" in result):
        raise LlmError(f"SDK network error: {result[:200]}")
    if result.startswith("API Error:") or "Server is temporarily limiting requests" in result:
        raise LlmRateLimitError(f"Anthropic API rate limit: {result[:200]}")
    from utils import usage_pause
    if usage_pause.looks_like_usage_limit(result):
        usage_pause.trip(result)
        raise LlmUsageLimitError(f"LLM usage limit reached: {result[:200]}")
    if sdk_error:
        if sdk_error == "rate_limit":
            raise LlmRateLimitError(f"Anthropic API rate limit: {result[:200]}")
        if sdk_error == "authentication_failed" or "authenticate" in result.lower() \
                or "/login" in result:
            raise LlmAuthError(
                f"Claude is not logged in. Run `claude` in a terminal, type /login, "
                f"then restart the app. ({result[:200]})"
            )
        raise LlmError(f"Claude SDK error ({sdk_error}): {result[:200]}")
    return result


# ---------------------------------------------------------------------------
# Claude Agent SDK backend — call + run_with_tools
# ---------------------------------------------------------------------------

# Load only the MCP servers we pass. Otherwise the CLI also loads the user's
# claude.ai connectors: the permission callback blocks calls to them, but the model
# still sees the tools, tries one, and pays to write its whole answer twice.
_STRICT_MCP = {"strict-mcp-config": None}


async def _sdk_call(prompt: str, system_prompt: str, model: str, idle_timeout: int | None = None,
                    agent: str | None = None, hard_timeout: int | None = None) -> str:
    from claude_agent_sdk import query, ClaudeAgentOptions

    role = current_agent.get() or ""
    _circuit_breaker.check("claude", model, role)

    tier = AGENT_TIERS.get(agent, "smart") if agent else "smart"
    opts = _tier_opts(tier)
    logger.info(f"{_agent_prefix()}sdk:call tier={tier} model={model} "
                f"max_turns={opts['max_turns']} budget=${opts['max_budget_usd']} "
                f"effort={opts['effort']}")

    # Second line of defence behind _STRICT_MCP: deny everything, so no
    # cloud-connector MCP (Slack, Atlassian, etc.) can be invoked.
    # ``allowed_servers=set()`` denies every ``mcp__<server>__*`` call; ``skills_enabled=False`` denies the Skill tool.
    can_use_tool_cb = _build_permission_callback(
        task_id="", agent=current_agent.get() or "agent",
        allowed_servers=set(), db=None, skills_enabled=False,
    )

    budget = _call_budget(opts["max_budget_usd"])
    options = ClaudeAgentOptions(
        model=model,
        system_prompt=system_prompt or None,
        setting_sources=[],          # skip CLAUDE.md / project settings
        tools=[],                    # disable Claude Code built-ins (Bash/Read/Edit/etc.)
        permission_mode="default",   # required for can_use_tool to fire
        can_use_tool=can_use_tool_cb,
        extra_args=dict(_STRICT_MCP),
        effort=opts["effort"],
        # One request, nothing to reuse: writing the prompt to the cache would
        # only add 25% to the price of the input.
        env={"DISABLE_PROMPT_CACHING": "1"},
        **_budget_option(model, budget),
        stderr=_log_sdk_stderr,
    )

    async def _streaming_prompt():
        yield {"type": "user", "message": {"role": "user", "content": prompt}}

    try:
        result = await _collect_final_text(
            query(prompt=_streaming_prompt(), options=options),
            hard_timeout=hard_timeout or CLAUDE_CODE_HARD_TIMEOUT_SEC,
            idle_timeout=idle_timeout if idle_timeout is not None else CLAUDE_CODE_IDLE_TIMEOUT_SEC,
            first_message_timeout=CLAUDE_CODE_FIRST_MESSAGE_TIMEOUT_SEC,
            budget_usd=budget,
        )
    except (LlmTimeoutError, LlmIdleTimeoutError, LlmFirstMessageTimeoutError) as exc:
        _circuit_breaker.record_timeout("claude", model, role)
        raise
    _circuit_breaker.reset("claude", model, role)
    return result


def _openai_tools_to_input_schema(parameters: dict) -> dict:
    """Pass JSONSchema through; the SDK accepts it directly for tool inputs."""
    return parameters or {"type": "object", "properties": {}}


def _build_mcp_server(openai_tools: list, tool_runner):
    from claude_agent_sdk import tool, create_sdk_mcp_server

    sdk_tools = []
    for t in openai_tools:
        fn = t.get("function", {})
        name = fn["name"]
        desc = fn.get("description", "")
        schema = _openai_tools_to_input_schema(fn.get("parameters", {}))

        def _make_wrapper(_name: str):
            @tool(_name, desc, schema)
            async def _wrapper(args: dict[str, Any]) -> dict[str, Any]:
                logger.info(f"{_agent_prefix()}Tool call (sdk): {_name}({args})")
                import asyncio as _asyncio
                _loop = _asyncio.get_running_loop()
                # run_in_executor does NOT propagate ContextVars. Copy the
                # context so the tool sees the current task/stage (needed by
                # the command policy, stage cancellation and ask_user).
                _ctx = contextvars.copy_context()
                result = await _loop.run_in_executor(
                    _TOOL_EXECUTOR, _ctx.run, tool_runner.execute, _name, args,
                )
                return {"content": [{"type": "text", "text": json.dumps(result)}]}
            return _wrapper

        sdk_tools.append(_make_wrapper(name))

    return create_sdk_mcp_server(name="agent_tools", version="1.0.0", tools=sdk_tools)


def _build_permission_callback(task_id: str, agent: str,
                               allowed_servers: set[str], db,
                               skills_enabled: bool = False):
    """Return an async ``can_use_tool`` callback that gates MCP tool use.

    Installed on every SDK invocation regardless of whether the task requested
    local MCP servers. ``_STRICT_MCP`` keeps the ``claude`` CLI from loading the
    user's Claude.ai cloud connectors (Slack, Atlassian, Linear, etc.); this
    default-deny callback makes sure none could be called with no human in the
    loop if one were loaded anyway.

    Decision rules:
    - ``mcp__agent_tools__*``: always allow — those are our own in-process tools.
    - Non-``mcp__`` tools (e.g. the Skill tool): allow only when ``skills_enabled``
      is true (i.e. the task explicitly requested local skills).
    - ``mcp__<server>__*``: allow only when ``server`` is in ``allowed_servers``
      AND human approval is granted via :mod:`utils.local_tools_approval`. The
      approval gate asks once per ``(task_id, server)`` and caches the answer.
    """
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
    from utils import local_tools_approval

    async def can_use_tool(tool_name, _input, _ctx):
        # Our own agent tools are pre-authorized.
        if tool_name.startswith("mcp__agent_tools__"):
            return PermissionResultAllow()
        # Non-mcp tools (Skill, etc.) — only permitted when the task explicitly
        # asked for local skills. Otherwise deny so leaked built-ins can't fire.
        if not tool_name.startswith("mcp__"):
            if skills_enabled:
                return PermissionResultAllow()
            return PermissionResultDeny(
                message=(
                    f"Tool '{tool_name}' is not available to this agent. "
                    "Only the in-process agent_tools MCP is enabled for this task."
                ),
            )
        # Format: mcp__<server>__<tool>
        try:
            _, server, _ = tool_name.split("__", 2)
        except ValueError:
            return PermissionResultDeny(
                message=f"Unrecognised MCP tool name: {tool_name}",
            )
        if server not in allowed_servers:
            return PermissionResultDeny(
                message=(
                    f"MCP server '{server}' was not requested for this task. "
                    f"Allowed for this task: {sorted(allowed_servers) or 'none'}. "
                    "Claude.ai cloud-connector MCPs are NOT available to "
                    "background agents — they require explicit per-task opt-in "
                    "via metadata.local_mcp_servers."
                ),
            )
        # Server is allowlisted but we need DB plumbing to record the decision.
        if not task_id or db is None:
            return PermissionResultDeny(
                message=(
                    f"MCP '{server}' is in the allowlist but approval-gate "
                    "plumbing is unavailable; refusing to bypass human review."
                ),
            )
        # Bridge async SDK callback → sync approval gate (blocks a worker thread).
        approved = await asyncio.to_thread(
            local_tools_approval.request, task_id, agent, server, db,
        )
        if approved:
            return PermissionResultAllow()
        return PermissionResultDeny(
            message=(
                f"Human denied MCP '{server}' for this task. Do not retry this "
                f"server; finish the task using the information you already have."
            ),
        )

    return can_use_tool


async def _sdk_run_with_tools(
    prompt: str, system_prompt: str, openai_tools: list, tool_runner, model: str,
    opts_override: dict | None = None,
    idle_timeout: int | None = None,
    agent: str | None = None,
) -> str:
    from claude_agent_sdk import query, ClaudeAgentOptions
    from utils.tool_runner import TOOL_REGISTRY

    # Inject ask_user into every run_with_tools call so all agents can ask
    # clarifying questions without each agent explicitly including it.
    _ask_user_def = TOOL_REGISTRY.get("ask_user")
    if _ask_user_def:
        openai_tools = [t for t in openai_tools
                        if t.get("function", {}).get("name") != "ask_user"]
        openai_tools = list(openai_tools) + [_ask_user_def]

    role = current_agent.get() or ""
    _circuit_breaker.check("claude", model, role)

    tier = AGENT_TIERS.get(agent, "smart") if agent else "smart"
    opts = {**_tier_opts(tier), **(opts_override or {})}
    logger.info(f"{_agent_prefix()}sdk:run_with_tools tier={tier} model={model} "
                f"max_turns={opts['max_turns']} budget=${opts['max_budget_usd']} "
                f"effort={opts['effort']}")

    server = _build_mcp_server(openai_tools, tool_runner)
    allowed = [f"mcp__agent_tools__{t['function']['name']}" for t in openai_tools]
    mcp_servers: dict = {"agent_tools": server}
    setting_sources: list = []
    skills_arg = None

    # Per-task local-tool injection, gated by the pipeline executor.
    local = current_task_local_tools.get() or {}
    local_mcps: list[str] = list(local.get("mcp_servers") or [])
    local_skills: list[str] = list(local.get("skills") or [])
    valid_local_mcps: list[str] = []
    if local_mcps or local_skills:
        from utils.local_tools import discover_mcps as _discover_mcps
        registry = _discover_mcps()
        # Inject HTTP MCP configs for the requested servers (silently skip unknown).
        for name in local_mcps:
            cfg = registry.get(name)
            if not cfg:
                logger.warning(
                    f"{_agent_prefix()}local MCP '{name}' requested but not in registry; skipping"
                )
                continue
            mcp_servers[name] = cfg
            allowed.append(f"mcp__{name}")        # whole-server allowance
            valid_local_mcps.append(name)
        # Skills require setting_sources=["user"] so SKILL.md files are discovered.
        # The SDK auto-adds the Skill tool and the "user" config loader when
        # `skills` is non-None.
        if local_skills:
            skills_arg = local_skills
            setting_sources = ["user"]
        logger.info(
            f"{_agent_prefix()}sdk:local_tools mcps={valid_local_mcps} skills={local_skills} "
            f"task_id={local.get('task_id', '')!r}"
        )

    # Always install the permission callback, even when no local MCPs were
    # requested: only servers the task asked for may be called.
    task_id = local.get("task_id", "")
    agent = current_agent.get() or "agent"
    db = local.get("db")
    can_use_tool_cb = _build_permission_callback(
        task_id=task_id, agent=agent,
        allowed_servers=set(valid_local_mcps), db=db,
        skills_enabled=bool(skills_arg),
    )
    permission_mode = "default"

    budget = _call_budget(opts["max_budget_usd"])
    options = ClaudeAgentOptions(
        model=model,
        system_prompt=system_prompt or None,
        setting_sources=setting_sources,
        tools=[],                    # disable Claude Code built-ins so only our MCP tools exist
        permission_mode=permission_mode,
        mcp_servers=mcp_servers,
        allowed_tools=allowed,
        extra_args=dict(_STRICT_MCP),
        skills=skills_arg,
        can_use_tool=can_use_tool_cb,
        max_turns=opts["max_turns"],
        effort=opts["effort"],
        **_budget_option(model, budget),
        stderr=_log_sdk_stderr,
    )

    # ``can_use_tool`` requires streaming-mode prompt (AsyncIterable of dicts).
    async def _streaming_prompt():
        yield {"type": "user", "message": {"role": "user", "content": prompt}}
    prompt_arg = _streaming_prompt()

    try:
        result = await _collect_final_text(
            query(prompt=prompt_arg, options=options),
            hard_timeout=CLAUDE_CODE_HARD_TIMEOUT_SEC,
            idle_timeout=idle_timeout if idle_timeout is not None else CLAUDE_CODE_IDLE_TIMEOUT_SEC,
            first_message_timeout=CLAUDE_CODE_FIRST_MESSAGE_TIMEOUT_SEC,
            budget_usd=budget,
        )
    except (LlmTimeoutError, LlmIdleTimeoutError, LlmFirstMessageTimeoutError) as exc:
        _circuit_breaker.record_timeout("claude", model, role)
        raise
    _circuit_breaker.reset("claude", model, role)
    return result


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def call_llm(messages: list, model: str = SMART_MODEL, idle_timeout: int | None = None,
             agent: str | None = None, hard_timeout: int | None = None) -> str:
    """Simple single-turn LLM call (no tool use). Respects USE_CLAUDE_CODE flag.

    The caller-supplied ``model`` is honored on both backends; under the SDK
    backend, pass a Claude-format model name (resolved via ``model_for``).

    ``agent`` is the calling agent's registered name (e.g. ``"synthesis"``).
    When provided, tier defaults (budget, turns, effort) are looked up from
    ``AGENT_TIERS`` directly rather than being inferred from the model string.

    ``hard_timeout`` (seconds) caps this call below the default limit.
    """
    raise_if_cancelled()
    if USE_CLAUDE_CODE:
        system_prompt, prompt = _split_system_and_turns(messages)
        with _SDK_CALL_SEMAPHORE:
            raise_if_cancelled()    # may have waited a long time for a slot
            return _run_sync(_sdk_call(prompt, system_prompt, model,
                                       idle_timeout=idle_timeout, agent=agent,
                                       hard_timeout=hard_timeout))
    response = client.chat.completions.create(
        model=model, messages=messages,
        **({"timeout": hard_timeout} if hard_timeout else {}),
    )
    if response.usage:
        _accum_tokens(response.usage.prompt_tokens, response.usage.completion_tokens)
    return response.choices[0].message.content


def run_with_tools(
    messages: list,
    tools: list,
    tool_runner,
    model: str = SMART_MODEL,
    opts_override: dict | None = None,
    idle_timeout: int | None = None,
    agent: str | None = None,
) -> str:
    """
    Run a chat.completions loop with tool calling.

    Routes to the Claude Agent SDK when USE_CLAUDE_CODE=true,
    otherwise uses the OpenAI API. Returns the final response as a string.
    The caller-supplied ``model`` is honored on both backends.

    ``agent`` is the calling agent's registered name (e.g. ``"evidence_collector"``).
    When provided, tier defaults (budget, turns, tool caps, effort) are looked
    up from ``AGENT_TIERS`` directly rather than being inferred from the model
    string. Always pass this — model-string inference is unreliable when smart
    and fast tiers share a model.

    ``opts_override`` merges on top of the tier defaults. Use it for agents
    that legitimately exceed their tier defaults (e.g. coding/qa at 120 calls).
    """
    raise_if_cancelled()
    if USE_CLAUDE_CODE:
        system_prompt, prompt = _split_system_and_turns(messages)
        return _run_sync(
            _sdk_run_with_tools(
                prompt, system_prompt, tools, tool_runner, model,
                opts_override=opts_override,
                idle_timeout=idle_timeout,
                agent=agent,
            )
        )

    # --- OpenAI path ---
    # Autonomy governor (A1): bound the tool-calling loop. The SDK path enforces
    # its own max_turns; this loop used to be `while True`, so a model that kept
    # calling tools could run indefinitely. We cap the number of tool-call rounds
    # by tier; on cap-hit we drop `tools` and ask for a final answer from the
    # context already gathered.
    max_turns = MAX_TOOL_TURNS_SMART
    tier = AGENT_TIERS.get(agent, "smart") if agent else "smart"
    if tier == "fast":
        max_turns = MAX_TOOL_TURNS_FAST
    if opts_override and opts_override.get("max_turns"):
        max_turns = int(opts_override["max_turns"])

    tool_turns = 0
    while True:
        raise_if_cancelled()
        force_final = tool_turns >= max_turns
        if force_final:
            logger.warning(
                f"{_agent_prefix()}tool-turn cap ({max_turns}) reached — "
                f"forcing final answer without tools"
            )
            messages.append({
                "role": "user",
                "content": (
                    "You have reached the maximum number of tool calls for this "
                    "step. Do not request any more tools. Provide your final "
                    "answer now using the information you have already gathered."
                ),
            })

        response = client.chat.completions.create(
            model=model,
            messages=messages,
            **({} if force_final else {"tools": tools}),
        )
        if response.usage:
            _accum_tokens(response.usage.prompt_tokens, response.usage.completion_tokens)
        choice = response.choices[0]

        if not force_final and choice.finish_reason == "tool_calls":
            tool_turns += 1
            messages.append(choice.message)
            for tc in choice.message.tool_calls:
                args = json.loads(tc.function.arguments)
                logger.info(f"{_agent_prefix()}Tool call: {tc.function.name}({args})")
                result = tool_runner.execute(tc.function.name, args)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result),
                })
        else:
            return choice.message.content

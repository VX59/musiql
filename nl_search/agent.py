"""NL search agent: LLM client, LangChain agent loop, and the job runner.

``run_job`` owns the whole lifecycle of one job inside the worker process (see
docs/nl-search.md sections 4, 5 and 7): it runs the tool-calling agent under a time
limit, validates the proposed track ids, emits exactly one terminal ``result`` or
``error`` event and writes the NLSearchLog row. On cancellation it only writes a
``cancelled`` log row (best effort) and re-raises; the worker emits ``cancelled``.
"""

import asyncio
import time
from datetime import datetime
from functools import lru_cache
from time import perf_counter

import httpx
import openai
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelRequest
from langchain.agents.structured_output import StructuredOutputError, ToolStrategy
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.errors import GraphRecursionError
from loguru import logger

from nl_search import log, validator
from nl_search.context import JobContext
from nl_search.formatting import count_rows, extract_ids
from nl_search.prompt import (
    FINAL_TOOL_NAME,
    PROMPT_VERSION,
    build_system_prompt,
    build_user_message,
)
from nl_search.tools import ToolTraceMiddleware, build_tools
from nl_search.validator import NLSearchResult
from settings import get_settings

# Structured-output repair attempts per job (bad final-tool args or a plain-text answer).
STRUCTURED_RETRIES = 1
# Bound on the cancelled-row write so cancellation/shutdown is never held up.
CANCEL_LOG_TIMEOUT_S = 2.0

# History trimming (docs section 5): llama.cpp runs with an 8k context. The system
# prompt plus tool definitions cost ~1.9k tokens; trim when messages pass this budget.
FIXED_PROMPT_TOKENS = 1900
TRIM_AT_TOKENS = 6000
KEEP_FULL_TOOL_RESULTS = 2
CHARS_PER_TOKEN = 4

RETRY_FINAL_MESSAGE = (
    f"You did not call the {FINAL_TOOL_NAME} tool. Call {FINAL_TOOL_NAME} now with "
    "ids (track ids like t1 from the tool results, in play order, or an empty "
    "list) and "
    "reason (one or two sentences)."
)

ERROR_MESSAGES = {
    "llm_unavailable": "The search assistant is unavailable right now.",
    "timeout": "The search took too long.",
    "step_limit": "The search needed too many steps.",
    "invalid_output": "The search assistant returned an invalid answer.",
    "internal": "Something went wrong while searching.",
}


class StructuredOutputFailed(Exception):
    """The model did not produce a valid NLSearchResult after the allowed retry."""


def _llm_base_url(url: str) -> str:
    """ChatOpenAI appends /chat/completions itself; accept a full endpoint URL too."""
    url = url.rstrip("/")
    suffix = "/chat/completions"
    return url.removesuffix(suffix)


@lru_cache(maxsize=1)
def get_llm() -> ChatOpenAI:
    """The worker's single chat model factory. Thinking is disabled on every call."""
    settings = get_settings()
    return ChatOpenAI(
        base_url=_llm_base_url(settings.llm_api_url),
        api_key="none",
        model=settings.llm_model,
        timeout=settings.nl_search_timeout_s,
        temperature=0.7,
        top_p=0.8,
        max_retries=0,
        # Caps runaway generations (Qwen3 can loop); a final answer needs ~200.
        max_tokens=512,
        extra_body={
            "chat_template_kwargs": {"enable_thinking": False},
            "top_k": 20,
        },
    )


def recursion_limit(max_steps: int) -> int:
    """Graph supersteps for ``max_steps`` tool rounds (model + tools each), the final
    model call, and one structured-output repair call."""
    return 2 * max(max_steps, 1) + 2


def _tool_summary(msg: ToolMessage) -> str:
    text = msg.content if isinstance(msg.content, str) else str(msg.content)
    ids = extract_ids(text)
    return f"{msg.name} -> {count_rows(text)} rows (trimmed): {', '.join(ids)}"


def trim_history(messages: list) -> list:
    """Replace older tool results with one-line summaries when the context gets large.

    The last ``KEEP_FULL_TOOL_RESULTS`` tool results stay intact. ``ctx.refs``
    still holds every issued id, so trimming never causes a ``not_seen`` rejection.
    """
    chars = sum(len(str(m.content)) for m in messages)
    if FIXED_PROMPT_TOKENS + chars // CHARS_PER_TOKEN < TRIM_AT_TOKENS:
        return messages
    tool_idx = [i for i, m in enumerate(messages) if isinstance(m, ToolMessage)]
    old = set(tool_idx[:-KEEP_FULL_TOOL_RESULTS])
    if not old:
        return messages
    return [
        m.model_copy(update={"content": _tool_summary(m)}) if i in old else m
        for i, m in enumerate(messages)
    ]


class JobMiddleware(AgentMiddleware):
    """Per-job model-call wrapper: trims history, counts LLM calls, time and tokens,
    and holds the structured-output retry budget."""

    def __init__(self) -> None:
        super().__init__()
        self.llm_calls = 0
        self.llm_ms = 0.0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.usage_reported = False
        self.retries_left = STRUCTURED_RETRIES
        self.llm_entry_added = False

    async def awrap_model_call(self, request: ModelRequest, handler):
        trimmed = trim_history(request.messages)
        if trimmed is not request.messages:
            request = request.override(messages=trimmed)
        self.llm_calls += 1
        started = perf_counter()
        try:
            response = await handler(request)
        finally:
            self.llm_ms += (perf_counter() - started) * 1000
        for msg in getattr(response, "result", None) or []:
            usage = (
                getattr(msg, "usage_metadata", None)
                if isinstance(msg, AIMessage)
                else None
            )
            if usage:
                self.usage_reported = True
                self.prompt_tokens += usage.get("input_tokens", 0) or 0
                self.completion_tokens += usage.get("output_tokens", 0) or 0
        return response

    def on_structured_error(self, exc: Exception) -> str:
        """ToolStrategy.handle_errors: retry once with feedback, then give up."""
        if self.retries_left <= 0:
            raise StructuredOutputFailed(str(exc)) from exc
        self.retries_left -= 1
        logger.info(f"nl_search: invalid structured output, retrying ({exc})")
        return (
            f"Invalid {FINAL_TOOL_NAME} call: {exc}\n"
            f"Call {FINAL_TOOL_NAME} again with ids (a list of track ids like t1) "
            "and reason (a short string)."
        )

    def trace_entry(self) -> dict:
        entry = {
            "step": "llm",
            "llm_calls": self.llm_calls,
            "llm_ms": int(self.llm_ms),
        }
        if self.usage_reported:
            entry["prompt_tokens"] = self.prompt_tokens
            entry["completion_tokens"] = self.completion_tokens
        return entry


def _append_llm_entry(ctx: JobContext, mw: JobMiddleware) -> None:
    if not mw.llm_entry_added:
        mw.llm_entry_added = True
        ctx.trace.append(mw.trace_entry())


async def _run_agent(ctx: JobContext, mw: JobMiddleware) -> NLSearchResult:
    settings = get_settings()
    agent = create_agent(
        get_llm(),
        tools=build_tools(ctx),
        system_prompt=build_system_prompt(),
        response_format=ToolStrategy(
            NLSearchResult,
            handle_errors=mw.on_structured_error,
            tool_message_content="Answer recorded.",
        ),
        middleware=[mw, ToolTraceMiddleware(ctx)],
        name="nl_search",
    )
    config = {"recursion_limit": recursion_limit(settings.nl_search_max_steps)}

    out = await agent.ainvoke(
        {
            "messages": [
                {
                    "role": "user",
                    "content": build_user_message(
                        ctx.query,
                        datetime.now().astimezone(),
                        ctx.trigger,
                        ctx.scope,
                    ),
                }
            ]
        },
        config=config,
    )
    result = out.get("structured_response")

    # The model answered in plain text instead of calling the final-answer tool.
    if result is None and mw.retries_left > 0:
        mw.retries_left -= 1
        logger.info(f"nl_search job {ctx.job_id}: no structured answer, retrying")
        out = await agent.ainvoke(
            {"messages": [*out["messages"], HumanMessage(RETRY_FINAL_MESSAGE)]},
            config=config,
        )
        result = out.get("structured_response")

    if result is None:
        raise StructuredOutputFailed(
            f"agent finished without calling {FINAL_TOOL_NAME}"
        )
    if not isinstance(result, NLSearchResult):
        result = NLSearchResult.model_validate(result)
    return result


def classify_error(exc: BaseException) -> str:
    """Map an exception from the agent run to a docs section 4 error code."""
    if isinstance(exc, (StructuredOutputFailed, StructuredOutputError)):
        return "invalid_output"
    if isinstance(
        exc, (asyncio.TimeoutError, openai.APITimeoutError, httpx.TimeoutException)
    ):
        return "timeout"
    if isinstance(exc, GraphRecursionError):
        return "step_limit"
    if isinstance(
        exc, (openai.APIConnectionError, httpx.TransportError, ConnectionError)
    ):
        return "llm_unavailable"
    if isinstance(exc, openai.APIStatusError) and exc.status_code >= 500:
        return "llm_unavailable"
    return "internal"


def _elapsed_ms(ctx: JobContext) -> int:
    return int((time.monotonic() - ctx.started_at) * 1000)


async def _write_log_after_emit(ctx: JobContext, **kwargs) -> None:
    """Write the log row once the terminal event is out. A cancel arriving now must not
    produce a second terminal event, so it is absorbed while the write finishes."""
    try:
        await asyncio.shield(log.write_search_log(ctx, **kwargs))
    except asyncio.CancelledError:
        logger.info(f"nl_search job {ctx.job_id}: cancelled while writing log")


async def _write_cancelled_log(ctx: JobContext, mw: JobMiddleware) -> None:
    settings = get_settings()
    try:
        await asyncio.wait_for(
            asyncio.shield(
                log.write_search_log(
                    ctx,
                    status="cancelled",
                    llm_calls=mw.llm_calls,
                    elapsed_ms=_elapsed_ms(ctx),
                    model=settings.llm_model,
                    prompt_version=PROMPT_VERSION,
                )
            ),
            timeout=CANCEL_LOG_TIMEOUT_S,
        )
    except (asyncio.CancelledError, asyncio.TimeoutError):
        logger.warning(f"nl_search job {ctx.job_id}: cancelled log write not confirmed")
    except Exception:  # noqa: BLE001 - best effort
        logger.exception(f"nl_search job {ctx.job_id}: cancelled log write failed")


async def run_job(ctx: JobContext) -> None:
    settings = get_settings()
    mw = JobMiddleware()
    try:
        result = await asyncio.wait_for(
            _run_agent(ctx, mw), timeout=settings.nl_search_timeout_s
        )
        _append_llm_entry(ctx, mw)
        tracks, rejected = await validator.validate_and_hydrate(ctx, result.ids)
    except asyncio.CancelledError:
        await _write_cancelled_log(ctx, mw)
        raise
    except Exception as exc:  # noqa: BLE001 - every failure becomes one error event
        code = classify_error(exc)
        if code == "internal":
            logger.exception(f"nl_search job {ctx.job_id} failed")
        else:
            logger.warning(f"nl_search job {ctx.job_id} failed: {code} ({exc!r})")
        _append_llm_entry(ctx, mw)
        elapsed_ms = _elapsed_ms(ctx)
        ctx.emit(
            "error",
            {
                "job_id": ctx.job_id,
                "code": code,
                "message": ERROR_MESSAGES[code],
                "trace": ctx.trace,
            },
        )
        await _write_log_after_emit(
            ctx,
            status="error",
            error_code=code,
            llm_calls=mw.llm_calls,
            elapsed_ms=elapsed_ms,
            model=settings.llm_model,
            prompt_version=PROMPT_VERSION,
        )
        return

    elapsed_ms = _elapsed_ms(ctx)
    ctx.emit(
        "result",
        {
            "job_id": ctx.job_id,
            "query": ctx.query,
            "reason": result.reason,
            "tracks": tracks,
            "rejected": rejected,
            "elapsed_ms": elapsed_ms,
            "trace": ctx.trace,
        },
    )
    logger.info(
        f"nl_search job {ctx.job_id} done: {len(tracks)} tracks, "
        f"{mw.llm_calls} llm calls, {elapsed_ms} ms"
    )
    await _write_log_after_emit(
        ctx,
        status="result",
        reason=result.reason,
        result_uris=[t["uri"] for t in tracks],
        rejected=rejected,
        llm_calls=mw.llm_calls,
        elapsed_ms=elapsed_ms,
        model=settings.llm_model,
        prompt_version=PROMPT_VERSION,
    )

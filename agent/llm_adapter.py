"""统一 LLM 适配器与上下文窗口裁剪模块

针对 OpenAI / DeepSeek / LiteLLM 代理（含 MiniMax 3.1-flash 等下游模型）提供：
1. 零依赖中英混合 Token 估算与安全的上下文窗口裁剪（防截断破坏 tool_calls 配对）；
2. 模型能力自动探测与降级（如 stream_options / response_format 不支持时自动重试并缓存）；
3. 瞬时网络/限流指数退避重试 + 与 BudgetTracker 联动的剩余时间超时控制及 Usage 采集。
"""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass
import time
from typing import Any, AsyncIterator

from loguru import logger
from openai import APIConnectionError, APITimeoutError, AsyncOpenAI, BadRequestError, RateLimitError

from agent.budget import BudgetTracker, get_current_budget_tracker
from agent.tracing import SpanType, get_current_span_id, start_span


def estimate_text_tokens(text: str | None) -> int:
    """零依赖中英/代码混合启发式 Token 估算（微秒级，用于发前窗口防爆与兜底记账）。"""
    if not text:
        return 0
    ascii_chars = 0
    non_ascii_chars = 0
    for ch in text:
        if ord(ch) < 128:
            ascii_chars += 1
        else:
            non_ascii_chars += 1
    # ASCII（含 SQL/JSON 标点）按 ~0.32 token/char，中文等非 ASCII 按 ~1.3 token/char 留足安全余量
    return max(1, math.ceil(ascii_chars * 0.32 + non_ascii_chars * 1.3))


def estimate_message_tokens(msg: dict[str, Any]) -> int:
    """估算单条 OpenAI 消息的 Token 数（含结构开销与 tool_calls）。"""
    tokens = 4
    content = msg.get("content")
    if isinstance(content, str):
        tokens += estimate_text_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                tokens += estimate_text_tokens(part["text"])
            else:
                tokens += estimate_text_tokens(str(part))

    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if isinstance(tc, dict):
                fn = tc.get("function") or {}
                tokens += 6 + estimate_text_tokens(str(fn.get("name", "")))
                tokens += estimate_text_tokens(str(fn.get("arguments", "")))
    return tokens


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_message_tokens(m) for m in messages) + 3


def trim_messages_to_budget(
    messages: list[dict[str, Any]],
    max_context_tokens: int,
) -> list[dict[str, Any]]:
    """
    当消息估算总 Token 超过 max_context_tokens 时，保留 system 与最新对话轮次，
    从中间较早历史开始裁剪，同时保证不留下孤立的 role='tool' 消息破坏 tool_calls 配对。
    """
    if max_context_tokens <= 0 or not messages:
        return list(messages)
    if estimate_messages_tokens(messages) <= max_context_tokens:
        return list(messages)

    head: list[dict[str, Any]] = []
    body = list(messages)
    if body and body[0].get("role") == "system":
        head = [body[0]]
        body = body[1:]

    head_tokens = estimate_messages_tokens(head) if head else 0
    # 至少保留最后一条消息（通常是当前用户问题或最新 tool 结果）
    while len(body) > 1 and (head_tokens + estimate_messages_tokens(body)) > max_context_tokens:
        body.pop(0)
        # 若队首变成孤立 tool 响应，连同清理直到遇到非 tool 边界，避免 400 tool_call_id 不匹配
        while len(body) > 1 and body[0].get("role") == "tool":
            body.pop(0)

    return head + body


@dataclass
class ModelCapabilities:
    """模型兼容能力描述（支持运行时根据代理报错自动降级更新）。"""

    supports_stream_options: bool = True
    supports_response_format: bool = True
    coerce_empty_tool_content: bool = False


_MODEL_CAPABILITY_CACHE: dict[str, ModelCapabilities] = {}


def get_model_capabilities(model: str) -> ModelCapabilities:
    key = (model or "").strip().lower()
    if key not in _MODEL_CAPABILITY_CACHE:
        caps = ModelCapabilities()
        # MiniMax 经部分 LiteLLM 版本代理转发时，可能对 content=None 的 tool_calls 消息较敏感
        if "minimax" in key:
            caps.coerce_empty_tool_content = True
        _MODEL_CAPABILITY_CACHE[key] = caps
    return _MODEL_CAPABILITY_CACHE[key]


def _is_unsupported_param_error(err: Exception, param_name: str) -> bool:
    msg = str(err).lower()
    return param_name.lower() in msg and any(
        kw in msg
        for kw in ("unsupported", "unknown", "unrecognized", "extra", "invalid", "not allowed", "not support")
    )


class TrackedAsyncStream:
    """包装 OpenAI AsyncStream，安全处理空 choices 尾帧并在结束时向 BudgetTracker 回写 Usage。"""

    def __init__(
        self,
        raw_stream: Any,
        model: str,
        prompt_tokens_est: int,
        tracker: BudgetTracker | None,
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        parent_span_id: str | None = None,
        request_started_at: float | None = None,
    ) -> None:
        self._raw_stream = raw_stream
        self._model = model
        self._prompt_tokens_est = prompt_tokens_est
        self._tracker = tracker
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._parent_span_id = parent_span_id
        self._request_started_at = request_started_at or time.perf_counter()
        self._usage_recorded = False
        self._observed_prompt_tokens: int | None = None
        self._observed_completion_tokens: int | None = None
        self._observed_cached_tokens: int | None = None
        self._finish_reason: str | None = None
        self._ttft_ms: float | None = None
        self._completion_text_chars: int = 0

    @property
    def finish_reason(self) -> str | None:
        """返回流结束时的 finish_reason（如 stop / length / tool_calls）。"""
        return self._finish_reason

    def _resolved_usage_counts(self) -> tuple[int, int]:
        p_tok = (
            self._observed_prompt_tokens
            if self._observed_prompt_tokens is not None
            else self._prompt_tokens_est
        )
        c_tok = (
            self._observed_completion_tokens
            if self._observed_completion_tokens is not None
            else max(1, math.ceil(self._completion_text_chars * 0.5))
            if self._completion_text_chars > 0
            else 0
        )
        return p_tok, c_tok

    def _finalize_usage(self) -> None:
        if self._usage_recorded or self._tracker is None:
            return
        self._usage_recorded = True
        p_tok, c_tok = self._resolved_usage_counts()
        self._tracker.record_llm_usage(
            model=self._model,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
        )

    async def __aiter__(self) -> AsyncIterator[Any]:
        step = self._tracker.iterations if self._tracker is not None and self._tracker.iterations > 0 else None
        with start_span(
            SpanType.LLM,
            "llm_stream",
            step=step,
            parent_span_id=self._parent_span_id,
            attributes={
                "gen_ai.system": "openai_compatible",
                "gen_ai.request.model": self._model,
                "gen_ai.request.temperature": self._temperature,
                "gen_ai.request.max_tokens": self._max_tokens,
            },
        ) as llm_span:
            try:
                async for chunk in self._raw_stream:
                    usage = getattr(chunk, "usage", None)
                    if usage is not None:
                        self._observed_prompt_tokens = getattr(usage, "prompt_tokens", None)
                        self._observed_completion_tokens = getattr(usage, "completion_tokens", None)
                        details = getattr(usage, "prompt_tokens_details", None)
                        if details is not None:
                            self._observed_cached_tokens = getattr(details, "cached_tokens", None)

                    choices = getattr(chunk, "choices", None)
                    if choices:
                        fr = getattr(choices[0], "finish_reason", None)
                        if fr:
                            self._finish_reason = str(fr)
                        delta = getattr(choices[0], "delta", None)
                        if delta is not None:
                            content = getattr(delta, "content", None)
                            tool_calls = getattr(delta, "tool_calls", None)
                            if self._ttft_ms is None and (content or tool_calls):
                                self._ttft_ms = round((time.perf_counter() - self._request_started_at) * 1000, 2)
                            if isinstance(content, str):
                                self._completion_text_chars += len(content)
                            if tool_calls:
                                for tc in tool_calls:
                                    fn = getattr(tc, "function", None)
                                    if fn is not None:
                                        self._completion_text_chars += len(getattr(fn, "arguments", "") or "")
                        yield chunk
            finally:
                p_tok, c_tok = self._resolved_usage_counts()
                llm_span.set_attributes(
                    {
                        "gen_ai.usage.input_tokens": p_tok,
                        "gen_ai.usage.output_tokens": c_tok,
                        "gen_ai.usage.cached_tokens": self._observed_cached_tokens,
                        "gen_ai.server.ttft_ms": self._ttft_ms,
                        "gen_ai.response.finish_reasons": [self._finish_reason] if self._finish_reason else [],
                    }
                )
                self._finalize_usage()


class LLMAdapter:
    """统一 LLM 调用适配器（兼容 OpenAI / DeepSeek / LiteLLM + MiniMax 3.1-flash）。"""

    def __init__(self, client: AsyncOpenAI, max_retries: int = 2) -> None:
        self.client = client
        self.max_retries = max(0, max_retries)

    @staticmethod
    def _sanitize_messages_for_model(
        messages: list[dict[str, Any]],
        caps: ModelCapabilities,
    ) -> list[dict[str, Any]]:
        if not caps.coerce_empty_tool_content:
            return messages
        sanitized: list[dict[str, Any]] = []
        for m in messages:
            if m.get("role") == "assistant" and m.get("tool_calls") and m.get("content") is None:
                copy_m = dict(m)
                copy_m["content"] = ""
                sanitized.append(copy_m)
            else:
                sanitized.append(m)
        return sanitized

    def _prepare_request(
        self,
        model: str,
        messages: list[dict[str, Any]],
        default_timeout: float,
        tracker: BudgetTracker | None,
    ) -> tuple[list[dict[str, Any]], float, int, ModelCapabilities]:
        if tracker is not None:
            tracker.check_before_llm()
            effective_timeout = tracker.remaining_wall_time(default_timeout=default_timeout)
            max_ctx = tracker.policy.max_context_tokens
        else:
            effective_timeout = default_timeout
            max_ctx = 0

        trimmed = trim_messages_to_budget(messages, max_ctx)
        caps = get_model_capabilities(model)
        sanitized = self._sanitize_messages_for_model(trimmed, caps)
        prompt_est = estimate_messages_tokens(sanitized)
        return sanitized, effective_timeout, prompt_est, caps

    async def create_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.0,
        max_tokens: int | None = 1024,
        timeout: float = 30.0,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        tracker: BudgetTracker | None = None,
    ) -> Any:
        """发起非流式 LLM 请求，自动执行预算检查、窗口裁剪、兼容降级与 Usage 记录。"""
        active_tracker = tracker or get_current_budget_tracker()
        prepared_msgs, effective_timeout, prompt_est, caps = self._prepare_request(
            model=model,
            messages=messages,
            default_timeout=timeout,
            tracker=active_tracker,
        )

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": prepared_msgs,
            "temperature": temperature,
            "stream": False,
        }
        if max_tokens is not None and max_tokens > 0:
            kwargs["max_tokens"] = max_tokens
        if response_format is not None and caps.supports_response_format:
            kwargs["response_format"] = response_format
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort

        for attempt in range(self.max_retries + 1):
            try:
                with start_span(
                    SpanType.LLM,
                    "llm_completion",
                    attributes={
                        "gen_ai.system": "openai_compatible",
                        "gen_ai.request.model": model,
                        "gen_ai.request.temperature": temperature,
                        "gen_ai.request.max_tokens": max_tokens,
                    },
                ) as llm_span:
                    resp = await asyncio.wait_for(
                        self.client.chat.completions.create(**kwargs),
                        timeout=effective_timeout,
                    )
                    usage = getattr(resp, "usage", None)
                    p_tok = getattr(usage, "prompt_tokens", None) if usage else None
                    c_tok = getattr(usage, "completion_tokens", None) if usage else None
                    raw_txt = (
                        resp.choices[0].message.content
                        if getattr(resp, "choices", None) and resp.choices[0].message
                        else ""
                    )
                    if c_tok is None:
                        c_tok = estimate_text_tokens(raw_txt)
                    final_p_tok = p_tok if p_tok is not None else prompt_est
                    finish_reason = (
                        getattr(resp.choices[0], "finish_reason", None)
                        if getattr(resp, "choices", None)
                        else None
                    )
                    llm_span.set_attributes(
                        {
                            "gen_ai.usage.input_tokens": final_p_tok,
                            "gen_ai.usage.output_tokens": c_tok,
                            "gen_ai.response.finish_reasons": [str(finish_reason)] if finish_reason else [],
                            "llm.output_preview": raw_txt or "",
                        }
                    )
                    if active_tracker is not None:
                        active_tracker.record_llm_usage(
                            model=model,
                            prompt_tokens=final_p_tok,
                            completion_tokens=c_tok,
                        )
                    return resp
            except BadRequestError as e:
                if "response_format" in kwargs and _is_unsupported_param_error(e, "response_format"):
                    logger.warning(f"模型 {model} 不支持 response_format，已自动降级重试")
                    caps.supports_response_format = False
                    kwargs.pop("response_format", None)
                    continue
                raise
            except (APITimeoutError, APIConnectionError, RateLimitError) as e:
                if attempt >= self.max_retries:
                    raise
                delay = 0.5 * (2 ** attempt)
                logger.warning(f"LLM 请求瞬时异常 ({type(e).__name__})，{delay}s 后第 {attempt + 1} 次重试...")
                await asyncio.sleep(delay)

    async def create_stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        timeout: float = 30.0,
        tracker: BudgetTracker | None = None,
    ) -> TrackedAsyncStream:
        """发起流式 LLM 请求，兼容 LiteLLM/MiniMax stream_options 降级与空 choices 尾帧。"""
        active_tracker = tracker or get_current_budget_tracker()
        prepared_msgs, effective_timeout, prompt_est, caps = self._prepare_request(
            model=model,
            messages=messages,
            default_timeout=timeout,
            tracker=active_tracker,
        )

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": prepared_msgs,
            "temperature": temperature,
            "timeout": effective_timeout,
            "stream": True,
        }
        if max_tokens is not None and max_tokens > 0:
            kwargs["max_tokens"] = max_tokens
        if tools:
            kwargs["tools"] = tools
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice
        if caps.supports_stream_options:
            kwargs["stream_options"] = {"include_usage": True}

        parent_sid = get_current_span_id() or None
        req_started = time.perf_counter()
        for attempt in range(self.max_retries + 1):
            try:
                raw_stream = await self.client.chat.completions.create(**kwargs)
                return TrackedAsyncStream(
                    raw_stream=raw_stream,
                    model=model,
                    prompt_tokens_est=prompt_est,
                    tracker=active_tracker,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    parent_span_id=parent_sid,
                    request_started_at=req_started,
                )
            except BadRequestError as e:
                if "stream_options" in kwargs and _is_unsupported_param_error(e, "stream_options"):
                    logger.warning(f"模型/网关 {model} 不支持 stream_options，已自动降级重试")
                    caps.supports_stream_options = False
                    kwargs.pop("stream_options", None)
                    continue
                raise
            except (APITimeoutError, APIConnectionError, RateLimitError) as e:
                if attempt >= self.max_retries:
                    raise
                delay = 0.5 * (2 ** attempt)
                logger.warning(f"LLM 流式请求瞬时异常 ({type(e).__name__})，{delay}s 后第 {attempt + 1} 次重试...")
                await asyncio.sleep(delay)

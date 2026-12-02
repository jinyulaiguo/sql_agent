"""6 维统一预算控制与全链路 Trace 上下文模块

覆盖维度：
1. Iteration（最大推理轮次）
2. Concurrency（工具并发限流）
3. Token（单次上下文窗口 + 跨轮累计总 Token）
4. Tool（总工具调用次数上限）
5. Time（端到端 Wall-Clock 总耗时上限）
6. Cost（基于模型单价的累计费用上限）
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Iterator

from pydantic import BaseModel, Field

from config.settings import Settings
from exceptions import BudgetExceededError


@dataclass(frozen=True)
class ModelPricing:
    """每百万 Token 的模型单价（USD）。"""

    input_per_1m: float
    output_per_1m: float


# 默认主流模型单价表（USD / 1M tokens）；未命中的模型仅统计 Token，不估算费用
DEFAULT_MODEL_PRICING: dict[str, ModelPricing] = {
    "deepseek-chat": ModelPricing(input_per_1m=0.27, output_per_1m=1.10),
    "deepseek-reasoner": ModelPricing(input_per_1m=0.55, output_per_1m=2.19),
    "gpt-4o": ModelPricing(input_per_1m=2.50, output_per_1m=10.00),
    "gpt-4o-mini": ModelPricing(input_per_1m=0.15, output_per_1m=0.60),
    "gpt-4.1": ModelPricing(input_per_1m=2.00, output_per_1m=8.00),
    "gpt-4.1-mini": ModelPricing(input_per_1m=0.40, output_per_1m=1.60),
}


def resolve_model_pricing(
    model_name: str,
    custom_pricing: dict[str, ModelPricing] | None = None,
) -> ModelPricing | None:
    """按模型名（大小写不敏感，支持前缀匹配）查找单价。"""
    key = (model_name or "").strip().lower()
    if not key:
        return None
    table = {k.lower(): v for k, v in DEFAULT_MODEL_PRICING.items()}
    if custom_pricing:
        table.update({k.lower(): v for k, v in custom_pricing.items()})
    if key in table:
        return table[key]
    for name, price in sorted(table.items(), key=lambda kv: len(kv[0]), reverse=True):
        if key.startswith(name):
            return price
    return None


class BudgetPolicy(BaseModel):
    """6 维统一预算策略配置（<= 0 表示该维度不设硬上限）。"""

    max_iterations: int = Field(default=8, ge=1)
    tool_concurrency_limit: int = Field(default=5, ge=1)
    max_context_tokens: int = Field(default=16000, ge=0)
    max_total_tokens: int = Field(default=32000, ge=0)
    max_tool_calls: int = Field(default=12, ge=0)
    max_wall_time_seconds: float = Field(default=60.0, ge=0.0)
    max_cost_usd: float = Field(default=0.2, ge=0.0)

    @classmethod
    def from_settings(cls, settings: Settings) -> "BudgetPolicy":
        return cls(
            max_iterations=max(1, settings.budget_max_iterations),
            tool_concurrency_limit=max(1, settings.budget_tool_concurrency_limit),
            max_context_tokens=max(0, settings.budget_max_context_tokens),
            max_total_tokens=max(0, settings.budget_max_total_tokens),
            max_tool_calls=max(0, settings.budget_max_tool_calls),
            max_wall_time_seconds=max(0.0, settings.budget_max_wall_time_seconds),
            max_cost_usd=max(0.0, settings.budget_max_cost_usd),
        )


def new_trace_id() -> str:
    """生成 12 位短链路追踪 ID。"""
    return uuid.uuid4().hex[:12]


class BudgetTracker:
    """单次请求级 6 维预算追踪器与熔断器（线程安全）。"""

    def __init__(
        self,
        policy: BudgetPolicy | None = None,
        trace_id: str | None = None,
        custom_pricing: dict[str, ModelPricing] | None = None,
        clock: Any = None,
    ) -> None:
        self.policy = policy or BudgetPolicy()
        self.trace_id = (trace_id or "").strip() or new_trace_id()
        self._custom_pricing = custom_pricing
        self._clock = clock or time.monotonic
        self.started_at: float = float(self._clock())
        self._lock = threading.Lock()

        self.iterations: int = 0
        self.llm_calls: int = 0
        self.total_tool_calls: int = 0
        self.prompt_tokens: int = 0
        self.completion_tokens: int = 0
        self.estimated_cost_usd: float = 0.0
        self.exceeded_dimension: str | None = None
        self.exceeded_reason: str | None = None

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def elapsed_seconds(self) -> float:
        return max(0.0, float(self._clock()) - self.started_at)

    def _trip(self, dimension: str, message: str) -> None:
        self.exceeded_dimension = dimension
        self.exceeded_reason = message
        raise BudgetExceededError(dimension=dimension, message=message, trace_id=self.trace_id)

    def check_wall_time(self) -> None:
        """校验端到端 Wall-Clock 总耗时是否超出预算。"""
        limit = self.policy.max_wall_time_seconds
        if limit > 0:
            elapsed = self.elapsed_seconds()
            if elapsed >= limit:
                self._trip(
                    "time",
                    f"请求处理总耗时已达 {elapsed:.1f}s，超过单次预算上限 {limit:.1f}s。",
                )

    def remaining_wall_time(self, default_timeout: float = 30.0) -> float:
        """返回距离总耗时预算的剩余可用秒数，已超限则触发熔断。"""
        limit = self.policy.max_wall_time_seconds
        if limit <= 0:
            return default_timeout
        elapsed = self.elapsed_seconds()
        remaining = limit - elapsed
        if remaining <= 0:
            self._trip(
                "time",
                f"请求处理总耗时已达 {elapsed:.1f}s，超过单次预算上限 {limit:.1f}s。",
            )
        return min(default_timeout, max(0.1, remaining))

    def check_before_llm(self) -> None:
        """在发起 LLM 请求前校验 Time / Token / Cost 预算。"""
        with self._lock:
            self.check_wall_time()
            if self.policy.max_total_tokens > 0 and self.total_tokens >= self.policy.max_total_tokens:
                self._trip(
                    "token",
                    f"累计 Token 消耗已达 {self.total_tokens}，超过单次预算上限 {self.policy.max_total_tokens}。",
                )
            if self.policy.max_cost_usd > 0 and self.estimated_cost_usd >= self.policy.max_cost_usd:
                self._trip(
                    "cost",
                    f"累计估算费用已达 ${self.estimated_cost_usd:.4f}，超过单次预算上限 ${self.policy.max_cost_usd:.4f}。",
                )

    def check_before_tool(self, requested_calls: int = 1) -> None:
        """在执行工具调用前校验 Time / Tool 预算。"""
        with self._lock:
            self.check_wall_time()
            if self.policy.max_tool_calls > 0:
                projected = self.total_tool_calls + max(1, requested_calls)
                if projected > self.policy.max_tool_calls:
                    self._trip(
                        "tool",
                        f"工具调用次数将达到 {projected} 次，超过单次预算上限 {self.policy.max_tool_calls} 次。",
                    )

    def record_iteration(self) -> int:
        with self._lock:
            self.iterations += 1
            if self.iterations > self.policy.max_iterations:
                self._trip(
                    "iteration",
                    f"推理轮次已达 {self.iterations}，超过预算上限 {self.policy.max_iterations}。",
                )
            return self.iterations

    def record_tool_call(self, count: int = 1) -> int:
        with self._lock:
            self.total_tool_calls += max(0, count)
            return self.total_tool_calls

    def record_llm_usage(
        self,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> None:
        """累计单次 LLM 调用的 Token 与估算费用，并在超限后立即熔断。"""
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        pricing = resolve_model_pricing(model, self._custom_pricing)
        call_cost = 0.0
        if pricing is not None:
            call_cost = (
                p_tok * pricing.input_per_1m + c_tok * pricing.output_per_1m
            ) / 1_000_000.0

        with self._lock:
            self.llm_calls += 1
            self.prompt_tokens += p_tok
            self.completion_tokens += c_tok
            self.estimated_cost_usd += call_cost

            if self.policy.max_total_tokens > 0 and self.total_tokens > self.policy.max_total_tokens:
                self._trip(
                    "token",
                    f"累计 Token 消耗已达 {self.total_tokens}，超过单次预算上限 {self.policy.max_total_tokens}。",
                )
            if self.policy.max_cost_usd > 0 and self.estimated_cost_usd > self.policy.max_cost_usd:
                self._trip(
                    "cost",
                    f"累计估算费用已达 ${self.estimated_cost_usd:.4f}，超过单次预算上限 ${self.policy.max_cost_usd:.4f}。",
                )

    def to_summary_dict(self) -> dict[str, Any]:
        """导出结构化追踪摘要（用于 TRACE_SUMMARY 日志与可选 SSE 元数据）。"""
        with self._lock:
            return {
                "trace_id": self.trace_id,
                "elapsed_ms": round(self.elapsed_seconds() * 1000, 1),
                "iterations": self.iterations,
                "llm_calls": self.llm_calls,
                "tool_calls": self.total_tool_calls,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "total_tokens": self.total_tokens,
                "estimated_cost_usd": round(self.estimated_cost_usd, 6),
                "exceeded_dimension": self.exceeded_dimension,
            }


_budget_tracker_var: ContextVar[BudgetTracker | None] = ContextVar(
    "current_budget_tracker", default=None
)


def set_current_budget_tracker(tracker: BudgetTracker | None) -> Token:
    return _budget_tracker_var.set(tracker)


def reset_current_budget_tracker(token: Token) -> None:
    _budget_tracker_var.reset(token)


def get_current_budget_tracker() -> BudgetTracker | None:
    return _budget_tracker_var.get()


def get_current_trace_id() -> str:
    tracker = _budget_tracker_var.get()
    return tracker.trace_id if tracker is not None else ""


@contextmanager
def bind_budget_tracker(tracker: BudgetTracker | None) -> Iterator[BudgetTracker | None]:
    """在作用域内绑定 BudgetTracker，退出时自动恢复原上下文。"""
    token = set_current_budget_tracker(tracker)
    try:
        yield tracker
    finally:
        reset_current_budget_tracker(token)

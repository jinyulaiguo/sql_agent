"""TODO-07 Phase 1：6 维统一预算策略与 Trace 上下文单元测试"""

from __future__ import annotations

import anyio
import pytest

from agent.budget import (
    BudgetPolicy,
    BudgetTracker,
    ModelPricing,
    bind_budget_tracker,
    get_current_budget_tracker,
    get_current_trace_id,
    resolve_model_pricing,
)
from config.settings import Settings
from exceptions import BudgetExceededError


def test_budget_policy_from_settings_defaults():
    """验证 BudgetPolicy 从 Settings 正确读取 6 维默认阈值。"""
    settings = Settings(mysql_password="dummy")
    policy = BudgetPolicy.from_settings(settings)
    assert policy.max_iterations == 8
    assert policy.tool_concurrency_limit == 5
    assert policy.max_context_tokens == 16000
    assert policy.max_total_tokens == 32000
    assert policy.max_tool_calls == 12
    assert policy.max_wall_time_seconds == 60.0
    assert policy.max_cost_usd == 0.2


def test_budget_tracker_token_and_cost_limits():
    """验证 Token 与 Cost 维度累计、未知模型降级与超限熔断。"""
    # 1. Token 熔断
    tracker = BudgetTracker(
        policy=BudgetPolicy(max_total_tokens=100, max_cost_usd=10.0),
        trace_id="trace_tok",
    )
    tracker.record_llm_usage("deepseek-chat", prompt_tokens=60, completion_tokens=30)
    assert tracker.total_tokens == 90
    with pytest.raises(BudgetExceededError) as exc_info:
        tracker.record_llm_usage("deepseek-chat", prompt_tokens=15, completion_tokens=5)
    assert exc_info.value.dimension == "token"
    assert exc_info.value.trace_id == "trace_tok"
    assert tracker.exceeded_dimension == "token"

    # 2. Cost 熔断（自定义单价便于精确断言）
    cost_tracker = BudgetTracker(
        policy=BudgetPolicy(max_total_tokens=0, max_cost_usd=0.05),
        custom_pricing={"test-model": ModelPricing(input_per_1m=10.0, output_per_1m=20.0)},
    )
    cost_tracker.record_llm_usage("test-model", prompt_tokens=1000, completion_tokens=1000)
    # 1000*10/1e6 + 1000*20/1e6 = 0.03
    assert cost_tracker.estimated_cost_usd == pytest.approx(0.03)
    with pytest.raises(BudgetExceededError) as cost_exc:
        cost_tracker.record_llm_usage("test-model", prompt_tokens=1000, completion_tokens=1000)
    assert cost_exc.value.dimension == "cost"

    # 3. 未知模型仅累计 Token，不误触发 Cost 熔断
    unknown_tracker = BudgetTracker(policy=BudgetPolicy(max_total_tokens=0, max_cost_usd=0.001))
    unknown_tracker.record_llm_usage("custom-local-llm", prompt_tokens=5000, completion_tokens=2000)
    assert unknown_tracker.total_tokens == 7000
    assert unknown_tracker.estimated_cost_usd == 0.0
    assert resolve_model_pricing("DeepSeek-Chat-v3") is not None


def test_budget_tracker_tool_iteration_and_wall_time_limits():
    """验证 Tool、Iteration、Time 三个维度预算检查与 remaining_wall_time 计算。"""
    now = [100.0]
    tracker = BudgetTracker(
        policy=BudgetPolicy(max_iterations=2, max_tool_calls=3, max_wall_time_seconds=10.0),
        trace_id="trace_ops",
        clock=lambda: now[0],
    )

    # Iteration
    assert tracker.record_iteration() == 1
    assert tracker.record_iteration() == 2
    with pytest.raises(BudgetExceededError) as iter_exc:
        tracker.record_iteration()
    assert iter_exc.value.dimension == "iteration"

    # Tool
    tracker.check_before_tool(requested_calls=2)
    tracker.record_tool_call(2)
    with pytest.raises(BudgetExceededError) as tool_exc:
        tracker.check_before_tool(requested_calls=2)
    assert tool_exc.value.dimension == "tool"

    # Time
    now[0] = 104.0
    assert tracker.remaining_wall_time(default_timeout=30.0) == pytest.approx(6.0)
    now[0] = 110.5
    with pytest.raises(BudgetExceededError) as time_exc:
        tracker.check_before_llm()
    assert time_exc.value.dimension == "time"

    summary = tracker.to_summary_dict()
    assert summary["trace_id"] == "trace_ops"
    assert summary["tool_calls"] == 2
    assert summary["exceeded_dimension"] == "time"


def test_budget_tracker_contextvar_propagation_across_threads():
    """验证 BudgetTracker 与 trace_id 在 anyio.to_thread 中安全透传与恢复。"""

    async def _run():
        def _read_worker():
            t = get_current_budget_tracker()
            return t is not None, get_current_trace_id()

        tracker = BudgetTracker(trace_id="trace_abc123")
        with bind_budget_tracker(tracker):
            ok, tid = await anyio.to_thread.run_sync(_read_worker)
            assert ok is True
            assert tid == "trace_abc123"
        assert get_current_budget_tracker() is None
        assert get_current_trace_id() == ""

    anyio.run(_run)


def test_trim_messages_preserves_system_and_tool_call_pairs():
    """验证上下文窗口裁剪：保留 system，且不留下孤立的 role=tool 破坏配对。"""
    from agent.llm_adapter import estimate_messages_tokens, trim_messages_to_budget

    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "第一轮" * 40},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "get_schema", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "schema_text" * 30},
        {"role": "user", "content": "最新问题"},
    ]
    trimmed = trim_messages_to_budget(msgs, max_context_tokens=120)
    assert trimmed[0]["role"] == "system"
    assert trimmed[-1]["content"] == "最新问题"
    assert all(m.get("role") != "tool" for m in trimmed[1:2])
    assert estimate_messages_tokens(trimmed) <= 120


def test_llm_adapter_minimax_litellm_compat_and_stream_usage():
    """验证 LiteLLM + minimax3.1-flash 兼容：tool content 转换、stream_options 降级与空 choices 尾帧采集。"""
    from types import SimpleNamespace
    import httpx
    from openai import BadRequestError
    from agent.llm_adapter import _MODEL_CAPABILITY_CACHE, LLMAdapter

    _MODEL_CAPABILITY_CACHE.clear()
    captured_kwargs: list[dict] = []

    class _FakeStream:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        def __aiter__(self):
            async def _gen():
                for c in self._chunks:
                    yield c

            return _gen()

    class _FakeCompletions:
        def __init__(self):
            self.calls = 0

        async def create(self, **kwargs):
            captured_kwargs.append(kwargs)
            self.calls += 1
            if self.calls == 1 and "stream_options" in kwargs:
                req = httpx.Request("POST", "http://litellm.local/v1/chat/completions")
                resp = httpx.Response(400, request=req)
                raise BadRequestError(
                    "Unsupported parameter: stream_options",
                    response=resp,
                    body={"error": "Unsupported parameter: stream_options"},
                )
            # 模拟末帧 choices=[] 但带 usage（OpenAI/LiteLLM 标准行为）
            return _FakeStream(
                [
                    SimpleNamespace(
                        choices=[SimpleNamespace(delta=SimpleNamespace(content="你好", tool_calls=None))],
                        usage=None,
                    ),
                    SimpleNamespace(
                        choices=[],
                        usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30),
                    ),
                ]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    adapter = LLMAdapter(fake_client)
    tracker = BudgetTracker(policy=BudgetPolicy(max_total_tokens=1000))

    async def _run():
        stream = await adapter.create_stream(
            model="minimax3.1-flash",
            messages=[
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "1", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "1", "content": "ok"},
            ],
            tracker=tracker,
        )
        texts = []
        async for chunk in stream:
            texts.append(chunk.choices[0].delta.content)

        # 第二次同模型调用应直接跳过 stream_options，不再触发 400
        stream2 = await adapter.create_stream(
            model="minimax3.1-flash",
            messages=[{"role": "user", "content": "hi"}],
            tracker=tracker,
        )
        async for _ in stream2:
            pass
        return texts

    out = anyio.run(_run)
    assert out == ["你好"]
    # 验证 MiniMax 兼容：content=None 已转为 ""
    assert captured_kwargs[0]["messages"][0]["content"] == ""
    assert "stream_options" in captured_kwargs[0]
    assert "stream_options" not in captured_kwargs[1]
    assert "stream_options" not in captured_kwargs[2]
    assert tracker.prompt_tokens == 240
    assert tracker.completion_tokens == 60
    assert tracker.llm_calls == 2


def test_sql_audit_includes_trace_id():
    """验证 SQL_AUDIT 审计日志自动透传当前请求绑定的 trace_id。"""
    from loguru import logger
    from db.executor import _log_sql_audit

    captured: list[str] = []
    sink_id = logger.add(lambda msg: captured.append(str(msg)), level="INFO")
    try:
        with bind_budget_tracker(BudgetTracker(trace_id="trace_sql_99")):
            _log_sql_audit("SELECT 1", status="ok", row_count=1)
    finally:
        logger.remove(sink_id)

    assert any("SQL_AUDIT | trace_id=trace_sql_99" in line for line in captured)


def test_loop2_graceful_abort_on_budget_exceeded():
    """验证 Loop 2 触及 Tool 预算上限时优雅熔断，向前端发送 error 并记录 FAILED outcome。"""
    import json
    from types import SimpleNamespace
    from agent.context_builder import ContextBuilder
    from agent.contracts import ExecutionOutcome, ExecutionStatus, IntentSpec
    from agent.execution_loop import QueryExecutionLoop
    from agent.runtime import AgentRuntime
    from agent.tool_registry import ToolRegistry
    from pydantic import BaseModel

    class _DummyArgs(BaseModel):
        q: str

    reg = ToolRegistry()
    reg.register("dummy_tool", "dummy", _DummyArgs, lambda q: f"ok:{q}")

    class _FakeStream:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        def __aiter__(self):
            async def _gen():
                for c in self._chunks:
                    yield c

            return _gen()

    class _FakeCompletions:
        async def create(self, **kwargs):
            # 一次性请求 2 个 tool_calls，触发 max_tool_calls=1 上限
            return _FakeStream(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=0,
                                            id="c1",
                                            function=SimpleNamespace(name="dummy_tool", arguments='{"q":"a"}'),
                                        ),
                                        SimpleNamespace(
                                            index=1,
                                            id="c2",
                                            function=SimpleNamespace(name="dummy_tool", arguments='{"q":"b"}'),
                                        ),
                                    ],
                                )
                            )
                        ],
                        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
                    )
                ]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    runtime = AgentRuntime(client=fake_client, model="deepseek-chat", tool_registry=reg)
    loop = QueryExecutionLoop(runtime=runtime, context_builder=ContextBuilder(), max_iterations=4)
    outcomes: list[ExecutionOutcome] = []

    async def _run():
        events = []
        tracker = BudgetTracker(
            policy=BudgetPolicy(max_tool_calls=1, max_total_tokens=10000),
            trace_id="trace_loop2_abort",
        )
        with bind_budget_tracker(tracker):
            async for raw in loop.stream_execute(
                intent=IntentSpec(original_question="test", rewritten_query="test"),
                on_outcome=outcomes.append,
            ):
                events.append(json.loads(raw))
        return events

    events = anyio.run(_run)
    err_events = [e for e in events if e.get("event") == "error"]
    assert len(err_events) == 1
    assert "单次预算上限" in err_events[0]["data"]
    assert outcomes and outcomes[0].status == ExecutionStatus.EXECUTION_FAILED



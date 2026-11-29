"""Outer Workflow + 双 Loop（IntentResolutionLoop & QueryExecutionLoop）单元测试"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.base_agent import TextToSQLAgent
from agent.context_builder import ContextBuilder
from agent.contracts import (
    ExecutionErrorType,
    ExecutionOutcome,
    ExecutionStatus,
    ExecutionStep,
    IntentSpec,
    QueryExecutionState,
)
from agent.execution_loop import QueryExecutionLoop
from agent.intent_router import IntentResolutionLoop, IntentRouter
from agent.runtime import AgentRuntime
from agent.tool_registry import ToolRegistry
from security.context import (
    UserContext,
    bind_incoming_pending_intent,
    bind_user_context,
    get_pending_intent_action,
)
from security.permissions import PermissionPolicy


def _make_fake_completion(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def test_loop1_scoped_metrics_isolation():
    """验证 Loop 1 指标字典严格按 RBAC 授权域和授权表过滤，不泄露无权表指标。"""
    loop1 = IntentResolutionLoop(router=IntentRouter(client=None))

    sales_policy_metrics = loop1.load_scoped_metrics(
        domain_summary={"sales_domain": ["Invoice", "Customer"]},
        allowed_tables=frozenset({"Invoice", "Customer"}),
    )
    names = {m["name"] for m in sales_policy_metrics}
    assert "销售额" in names
    assert "销量" not in names  # 依赖 InvoiceLine，未授权则不可见
    assert "曲目数" not in names  # 属于 catalog_domain，未授权则不可见

    hits = loop1.match_relevant_metrics("帮我算一下上个月营收", sales_policy_metrics)
    assert len(hits) == 1
    assert hits[0]["name"] == "销售额"


@pytest.mark.anyio
async def test_outer_workflow_wait_confirm_and_resume():
    """验证 Human-in-the-Loop 挂起（intent_confirm + pending_intent）及下轮编号恢复。"""
    agent = TextToSQLAgent()
    agent.settings.enable_intent_router = True
    agent.intent_router.client = MagicMock()
    agent.intent_router.client.chat.completions.create = AsyncMock(
        return_value=_make_fake_completion(
            json.dumps(
                {
                    "route": "TERMINATE_A3_HARD_CLARIFY",
                    "rewritten_query": "查询去年华东地区销售情况",
                    "rag_query": "华东 销售 Invoice",
                    "clarify_options": ["按销售额统计", "按销售数量统计"],
                    "reason_code": "ambiguous_metric",
                }
            )
        )
    )
    agent.execution_loop.stream_execute = MagicMock()

    policy = PermissionPolicy(
        role="analyst",
        allowed_tables=frozenset({"Invoice", "Customer"}),
        domain_tables={"sales_domain": frozenset({"Invoice", "Customer"})},
    )

    with (
        patch("agent.base_agent.get_current_policy", return_value=policy),
        patch.object(agent, "_retrieve_schemas_safe", AsyncMock(return_value=["Invoice", "Customer"])),
        bind_user_context(UserContext(user_id=1, username="u1", role="analyst")),
        bind_incoming_pending_intent(None),
    ):
        events_turn1 = [json.loads(raw) async for raw in agent.stream_run("查一下去年华东销售")]
        pending_action = get_pending_intent_action()

    assert pending_action is not None and pending_action[0] == "set"
    saved_pending = pending_action[1]
    assert saved_pending is not None
    assert saved_pending["confirmed"] is False
    assert any(ev.get("event") == "intent_confirm" for ev in events_turn1)
    assert any("按销售额统计" in ev.get("data", "") for ev in events_turn1 if ev.get("event") == "content")
    agent.execution_loop.stream_execute.assert_not_called()

    # 第二轮：用户输入 "1"，恢复挂起意图并进入 Loop 2
    captured_intents: list[IntentSpec] = []

    async def _fake_exec(intent: IntentSpec, history=None, on_outcome=None):
        captured_intents.append(intent)
        yield json.dumps({"event": "content", "data": "去年华东销售额为 1000 元。"}, ensure_ascii=False)
        yield json.dumps({"event": "final_messages", "data": []}, ensure_ascii=False)

    agent.execution_loop.stream_execute = MagicMock(side_effect=_fake_exec)

    with (
        patch("agent.base_agent.get_current_policy", return_value=policy),
        patch.object(agent, "_retrieve_schemas_safe", AsyncMock(return_value=["Invoice"])),
        bind_user_context(UserContext(user_id=1, username="u1", role="analyst")),
        bind_incoming_pending_intent(saved_pending),
    ):
        events_turn2 = [json.loads(raw) async for raw in agent.stream_run("1")]
        clear_action = get_pending_intent_action()

    assert clear_action is not None and clear_action[0] == "clear"
    assert len(captured_intents) == 1
    assert captured_intents[0].confirmed is True
    assert captured_intents[0].confirmation_source == "user_confirmed"
    assert "按销售额统计" in captured_intents[0].rewritten_query
    assert any("1000 元" in ev.get("data", "") for ev in events_turn2 if ev.get("event") == "content")


def test_loop2_error_diagnosis_matrix():
    """验证 Loop 2 对 7 类错误的诊断分类与定向恢复动作映射。"""
    state = QueryExecutionState(intent=IntentSpec(original_question="test"))

    d_table = QueryExecutionLoop.diagnose_error("1146: Table 'db.foo' doesn't exist", state)
    assert d_table.error_type == ExecutionErrorType.TABLE_NOT_FOUND
    assert d_table.target_step == ExecutionStep.SCHEMA_RETRIEVE

    d_col = QueryExecutionLoop.diagnose_error("1054: Unknown column 'bad_col' in field list", state)
    assert d_col.error_type == ExecutionErrorType.COLUMN_NOT_FOUND
    assert d_col.target_step == ExecutionStep.SQL_GENERATE

    d_join = QueryExecutionLoop.diagnose_error("Column 'CustomerId' in field list is ambiguous", state)
    assert d_join.error_type == ExecutionErrorType.JOIN_ERROR
    assert d_join.target_step == ExecutionStep.SCHEMA_RETRIEVE

    d_syntax = QueryExecutionLoop.diagnose_error("1064: You have an error in your SQL syntax", state)
    assert d_syntax.error_type == ExecutionErrorType.SQL_SYNTAX_ERROR
    assert d_syntax.target_step == ExecutionStep.SQL_GENERATE

    d_metric = QueryExecutionLoop.diagnose_error("1055: Expression #1 is not in GROUP BY (only_full_group_by)", state)
    assert d_metric.error_type == ExecutionErrorType.METRIC_LOGIC_ERROR
    assert d_metric.target_step == ExecutionStep.QUERY_PLAN

    # 空结果：第一次回 QUERY_PLAN 自检，第二次判定真实无数据 SUCCEEDED
    d_empty_1 = QueryExecutionLoop.diagnose_error("", state, is_empty_result=True)
    assert d_empty_1.error_type == ExecutionErrorType.EMPTY_RESULT
    assert d_empty_1.target_step == ExecutionStep.QUERY_PLAN
    assert d_empty_1.terminal_status is None
    state.empty_result_retried = True
    d_empty_2 = QueryExecutionLoop.diagnose_error("", state, is_empty_result=True)
    assert d_empty_2.terminal_status == ExecutionStatus.SUCCEEDED

    # 超时：第一次回 QUERY_PLAN 优化，第二次 TIMEOUT 终止
    d_to_1 = QueryExecutionLoop.diagnose_error("Query execution was interrupted (max_execution_time)", state)
    assert d_to_1.error_type == ExecutionErrorType.QUERY_TIMEOUT
    assert d_to_1.target_step == ExecutionStep.QUERY_PLAN
    state.timeout_retried = True
    d_to_2 = QueryExecutionLoop.diagnose_error("Query execution was interrupted (max_execution_time)", state)
    assert d_to_2.terminal_status == ExecutionStatus.TIMEOUT


@pytest.mark.anyio
async def test_loop2_same_error_circuit_breaker():
    """验证 Loop 2 连续出现相同 SQL 错误时触发重复错误熔断，防止死循环。"""
    registry = ToolRegistry()

    def _always_missing_table(sql_query: str) -> str:
        raise RuntimeError("1146: Table 'chinook.UnknownTable' doesn't exist")

    from agent.base_agent import ExecuteSQLArgs

    registry.register("execute_sql_tool", "exec", ExecuteSQLArgs, _always_missing_table)

    async def _fake_stream_resp(**kwargs):
        chunk = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_1",
                                function=SimpleNamespace(
                                    name="execute_sql_tool",
                                    arguments='{"sql_query": "SELECT * FROM UnknownTable"}',
                                ),
                            )
                        ],
                    )
                )
            ]
        )

        async def _gen():
            yield chunk

        return _gen()

    fake_client = MagicMock()
    fake_client.chat.completions.create = AsyncMock(side_effect=_fake_stream_resp)
    runtime = AgentRuntime(client=fake_client, model="test-model", tool_registry=registry)
    loop2 = QueryExecutionLoop(
        runtime=runtime,
        context_builder=ContextBuilder(),
        max_iterations=6,
        max_same_error_repeat=2,
    )

    outcomes: list[ExecutionOutcome] = []
    events = [
        json.loads(raw)
        async for raw in loop2.stream_execute(
            intent=IntentSpec(original_question="查未知表", rewritten_query="查未知表", confirmed=True),
            on_outcome=outcomes.append,
        )
    ]

    assert len(outcomes) == 1
    assert outcomes[0].status == ExecutionStatus.SCHEMA_NOT_FOUND
    assert len(outcomes[0].trace_summary) == 2
    assert any(ev.get("event") == "error" for ev in events)


@pytest.mark.anyio
async def test_prompt_engineering_p0_p1_hardening():
    """验证 P0/P1 提示词重构：白名单、CoT 对齐、XML 隔离与分支 B 截断诚实性。"""
    # 1. Prompt 3：无内部表黑名单、无双重思考强制标签，且思路位于 参考SQL 之前
    sys_prompt = ContextBuilder().construct_system_prompt()
    for forbidden_name in ("users", "chat_sessions", "chat_messages", "information_schema"):
        assert forbidden_name not in sys_prompt
    for forbidden_tag in ("<thought>", "<plan>", "<plan_update>"):
        assert forbidden_tag not in sys_prompt
    assert sys_prompt.index("思路:") < sys_prompt.index("参考SQL:")

    # 2. Prompt 4：XML 标签物理隔离，且仅锁权威指标公式而非弱模型猜测要素
    contract_prompt = QueryExecutionLoop.build_contract_prompt(
        IntentSpec(
            original_question="查去年销售额",
            rewritten_query="查询2025年销售额",
            rag_query="销售 Invoice Total",
            metrics=["销售额"],
            business_definitions=[{"name": "销售额", "formula": "SUM(Invoice.Total)", "description": "实付总额"}],
            schema_candidates=["Invoice"],
            assumed_scope="默认统计已完成订单",
        )
    )
    assert "<system_context>" in contract_prompt
    assert "<user_question>\n查询2025年销售额\n</user_question>" in contract_prompt
    assert "冻结意图要素契约" not in contract_prompt
    assert "<business_metrics" in contract_prompt

    # 3. Prompt 2：is_truncated=True 时诚实声明样本并附带上一轮原问题
    agent = TextToSQLAgent()
    captured_prompts: list[str] = []

    async def _fake_b_create(**kwargs):
        captured_prompts.append(kwargs["messages"][0]["content"])
        return _make_fake_completion("基于当前样本的解读。")

    agent.client.chat.completions.create = AsyncMock(side_effect=_fake_b_create)
    from agent.intent_router import IntentDecision, IntentRoute
    from security.context import ActiveResultMeta

    _events = [
        json.loads(raw)
        async for raw in agent._stream_branch_b_reprocess(
            decision=IntentDecision(route=IntentRoute.REPROCESS_B, rewritten_query="解释第一行"),
            active_result=ActiveResultMeta(
                columns=("Name", "Total"),
                row_count=20,
                is_truncated=True,
                preview_markdown="| Name | Total |\n| A | 100 |",
                source_query="查询客户消费金额",
            ),
            history=[],
            raw_user_query="解释第一行",
        )
    ]
    assert len(captured_prompts) == 1
    assert "样本" in captured_prompts[0] and "已被截断" in captured_prompts[0]
    assert "完整查询结果" not in captured_prompts[0]
    assert "查询客户消费金额" in captured_prompts[0]


@pytest.mark.anyio
async def test_loop2_discards_tool_turn_preamble_content():
    """验证模型在 tool_calls 轮次吐出的过渡旁白会被撤回，且不写入消息历史。"""
    registry = ToolRegistry()
    from agent.base_agent import ExecuteSQLArgs

    registry.register("execute_sql_tool", "exec", ExecuteSQLArgs, lambda sql_query: "| cnt |\n| 5 |")

    call_idx = 0

    async def _fake_create(**kwargs):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            chunks = [
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="I'll run the query now.", tool_calls=None))]),
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content=None,
                                tool_calls=[
                                    SimpleNamespace(
                                        index=0,
                                        id="call_1",
                                        function=SimpleNamespace(
                                            name="execute_sql_tool",
                                            arguments='{"sql_query": "SELECT 5 AS cnt"}',
                                        ),
                                    )
                                ],
                            )
                        )
                    ]
                ),
            ]
        else:
            chunks = [
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="共有 5 条记录。", tool_calls=None))]),
            ]

        async def _gen():
            for c in chunks:
                yield c

        return _gen()

    fake_client = MagicMock()
    fake_client.chat.completions.create = AsyncMock(side_effect=_fake_create)
    runtime = AgentRuntime(client=fake_client, model="test-model", tool_registry=registry)
    loop2 = QueryExecutionLoop(runtime=runtime, context_builder=ContextBuilder())

    events = [
        json.loads(raw)
        async for raw in loop2.stream_execute(
            intent=IntentSpec(original_question="统计数量", rewritten_query="统计数量", confirmed=True),
        )
    ]

    assert any(ev.get("event") == "discard_turn_content" for ev in events)
    tool_turn_msg = next(
        ev["data"]
        for ev in events
        if ev.get("event") == "message_append" and ev["data"].get("tool_calls")
    )
    assert tool_turn_msg["content"] is None
    final_msgs = next(ev["data"] for ev in events if ev.get("event") == "final_messages")
    assert final_msgs[-1]["content"] == "共有 5 条记录。"

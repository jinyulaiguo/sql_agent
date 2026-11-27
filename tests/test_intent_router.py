"""意图识别与三分支路由门控单元测试（全离线 Mock）"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.base_agent import TextToSQLAgent
from agent.intent_router import IntentDecision, IntentRoute, IntentRouter
from security.context import ActiveResultMeta, UserContext, bind_user_context
from security.permissions import PermissionPolicy


def _make_fake_completion(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def test_l1_fast_filter_and_business_safety():
    """验证 L1 规则快筛：拦截寒暄和明显写操作，但不误杀合法统计词。"""
    router = IntentRouter(client=None)

    greet = router.classify_l1("你好！")
    assert greet is not None
    assert greet.route == IntentRoute.TERMINATE_A1_CHAT_OOD

    unsafe = router.classify_l1("DROP TABLE Customer;")
    assert unsafe is not None
    assert unsafe.reason_code == "l1_unsafe_write"

    # 业务统计语义不得误杀
    assert router.classify_l1("统计上个月已删除或取消的订单数量") is None
    assert router.classify_l1("前 5 名呢？") is None


@pytest.mark.anyio
async def test_l2_routing_fail_open_and_branch_b_admission():
    """验证 L2 JSON 解析、超时 Fail-Open 兜底以及分支 B 全量/截断准入控制。"""
    fake_client = MagicMock()
    fake_client.chat.completions.create = AsyncMock(
        return_value=_make_fake_completion(
            json.dumps(
                {
                    "route": "REPROCESS_B",
                    "rewritten_query": "把刚才的客户消费结果按金额降序排列",
                    "needs_full_data": True,
                    "required_columns": ["Total"],
                    "reason_code": "reprocess_sort",
                }
            )
        )
    )
    router = IntentRouter(client=fake_client, timeout_seconds=1.0)
    decision, used_fallback = await router.route(
        user_query="按金额排一下",
        history=[{"role": "user", "content": "查客户消费"}, {"role": "assistant", "content": "..."}],
        domain_summary={"sales_domain": ["Customer", "Invoice"]},
        active_result=ActiveResultMeta(columns=("CustomerId", "Total"), row_count=8, is_truncated=False),
    )
    assert not used_fallback
    assert decision.route == IntentRoute.REPROCESS_B

    # 未截断且字段齐全 -> 准入
    ok, reason = router.check_branch_b_admission(
        decision,
        ActiveResultMeta(columns=("CustomerId", "Total"), row_count=8, is_truncated=False),
    )
    assert ok and reason == "ok"

    # 已截断且需要全量 -> 拒绝并触发回退分支 C
    ok_trunc, reason_trunc = router.check_branch_b_admission(
        decision,
        ActiveResultMeta(columns=("CustomerId", "Total"), row_count=20, is_truncated=True),
    )
    assert not ok_trunc and reason_trunc == "result_truncated_needs_full"

    # 缺少字段 -> 拒绝
    ok_col, reason_col = router.check_branch_b_admission(
        decision,
        ActiveResultMeta(columns=("CustomerId", "Name"), row_count=5, is_truncated=False),
    )
    assert not ok_col and "missing_columns" in reason_col

    # 超时 / 坏 JSON -> Fail-Open 放行至 QUERY_C1_CLEAR
    fake_client.chat.completions.create = AsyncMock(return_value=_make_fake_completion("not-json"))
    fallback_decision, is_fb = await router.route("查下今年订单", domain_summary={"sales_domain": ["Invoice"]})
    assert is_fb is True
    assert fallback_decision.route == IntentRoute.QUERY_C1_CLEAR


def test_render_terminal_reply_prevents_existence_leakage():
    """验证分支 A 模板回复绝不泄露无权表，只展示当前用户有权业务域。"""
    router = IntentRouter(client=None)
    reply_a2 = router.render_terminal_reply(
        IntentDecision(route=IntentRoute.TERMINATE_A2_UNSUPPORTED, reason_code="out_of_domain"),
        domain_summary={"catalog_domain": ["Album", "Artist"]},
    )
    assert "catalog_domain" in reply_a2
    assert "Employee" not in reply_a2
    assert "users" not in reply_a2

    reply_a3 = router.render_terminal_reply(
        IntentDecision(
            route=IntentRoute.TERMINATE_A3_HARD_CLARIFY,
            clarify_options=["按不含税金额统计", "按含税总金额统计"],
        ),
        domain_summary={"sales_domain": ["Invoice"]},
    )
    assert "1. 按不含税金额统计" in reply_a3
    assert "2. 按含税总金额统计" in reply_a3


@pytest.mark.anyio
async def test_base_agent_three_branch_orchestration_and_prewarm():
    """验证 TextToSQLAgent 三分支流式编排、B 截断回退 C、C2 口径声明与首轮并行预热。"""
    agent = TextToSQLAgent.__new__(TextToSQLAgent)
    agent.settings = SimpleNamespace(
        enable_intent_router=True,
        effective_intent_model="mock-model",
        intent_timeout_seconds=5.0,
    )
    agent.model = "mock-model"
    agent.client = MagicMock()
    agent.context_builder = MagicMock()
    agent.context_builder.build_messages.side_effect = lambda q, history=None: [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": q},
    ]

    policy = PermissionPolicy(
        role="sales_analyst",
        allowed_tables=frozenset({"Customer", "Invoice"}),
        domain_tables={"sales_domain": frozenset({"Customer", "Invoice"})},
    )

    # 1. 分支 A1（L1 拦截，不触碰 runtime）
    agent.intent_router = IntentRouter(client=None)
    agent.runtime = MagicMock()
    events_a = []
    with patch("agent.base_agent.get_current_policy", return_value=policy):
        async for raw in agent.stream_run("你好"):
            events_a.append(json.loads(raw))
    assert any(e["event"] == "content" and "sales_domain" in e["data"] for e in events_a)
    agent.runtime.stream_run.assert_not_called()

    # 2. 分支 B（未截断 -> 走轻量分析，不触发 runtime）
    agent.intent_router = MagicMock()
    agent.intent_router.classify_l1.return_value = None
    agent.intent_router.route = AsyncMock(
        return_value=(
            IntentDecision(
                route=IntentRoute.REPROCESS_B,
                rewritten_query="解释第一名原因",
                needs_full_data=False,
            ),
            False,
        )
    )
    agent.intent_router.check_branch_b_admission.return_value = (True, "ok")
    agent.client.chat.completions.create = AsyncMock(
        return_value=_make_fake_completion("第一名客户购买频次最高。")
    )
    events_b = []
    with patch("agent.base_agent.get_current_policy", return_value=policy):
        async for raw in agent.stream_run(
            "解释下第一名",
            history=[{"role": "user", "content": "查客户"}, {"role": "assistant", "content": "ok"}],
            active_result=ActiveResultMeta(columns=("Name", "Total"), row_count=3, is_truncated=False, preview_markdown="| Name | Total |\n| A | 100 |"),
        ):
            events_b.append(json.loads(raw))
    assert any(e["event"] == "content" and "第一名客户" in e["data"] for e in events_b)
    agent.runtime.stream_run.assert_not_called()

    # 3. 分支 C2（软歧义 + 首轮并行预热 + 自动追加口径说明）
    agent.intent_router.route = AsyncMock(
        return_value=(
            IntentDecision(
                route=IntentRoute.QUERY_C2_SOFT_AMBIGUOUS,
                rewritten_query="查询最近销售总额",
                assumed_scope="默认按近 30 天已支付订单总额统计",
            ),
            False,
        )
    )

    async def _fake_runtime_stream(messages, state=None):
        yield json.dumps({"event": "content", "data": "最近销售额为 1000 元。"}, ensure_ascii=False)
        yield json.dumps(
            {
                "event": "final_messages",
                "data": messages + [{"role": "assistant", "content": "最近销售额为 1000 元。"}],
            },
            ensure_ascii=False,
        )

    agent.runtime.stream_run = MagicMock(side_effect=_fake_runtime_stream)
    fake_retriever = MagicMock()
    fake_retriever.retrieve_related_schemas.return_value = ["Invoice"]

    events_c2 = []
    with (
        patch("agent.base_agent.get_current_policy", return_value=policy),
        patch("agent.base_agent.get_retriever", return_value=fake_retriever),
    ):
        async for raw in agent.stream_run("看看最近销售情况"):
            events_c2.append(json.loads(raw))

    fake_retriever.retrieve_related_schemas.assert_called_once()
    contents = "".join(e["data"] for e in events_c2 if e["event"] == "content")
    assert "1000 元" in contents
    assert "默认按近 30 天已支付订单总额统计" in contents


@pytest.mark.anyio
async def test_synonym_scoping_and_rag_query_refresh():
    """验证业务同义词仅按用户有权域注入（防泄漏），且 L2 改写的 rag_query 会刷新 RAG 候选表。"""
    router = IntentRouter(client=None)
    scoped_hints = router.build_scoped_synonym_hints({"catalog_domain": ["Album", "Track"]})
    assert "歌曲 音轨" in scoped_hints
    assert "Employee" not in scoped_hints
    assert "Invoice" not in scoped_hints

    agent = TextToSQLAgent.__new__(TextToSQLAgent)
    agent.settings = SimpleNamespace(
        enable_intent_router=True,
        effective_intent_model="mock-model",
        intent_timeout_seconds=5.0,
    )
    agent.model = "mock-model"
    agent.client = MagicMock()
    agent.context_builder = MagicMock()
    captured_queries: list[str] = []
    agent.context_builder.build_messages.side_effect = lambda q, history=None: (
        captured_queries.append(q) or [{"role": "user", "content": q}]
    )

    agent.intent_router = MagicMock()
    agent.intent_router.classify_l1.return_value = None
    agent.intent_router.route = AsyncMock(
        return_value=(
            IntentDecision(
                route=IntentRoute.QUERY_C1_CLEAR,
                rewritten_query="查询去年消费总金额最高的客户",
                rag_query="客户 订单 发票 消费金额 Customer Invoice Total",
            ),
            False,
        )
    )

    async def _fake_runtime_stream(messages, state=None):
        yield json.dumps({"event": "content", "data": "最高客户是 A。"}, ensure_ascii=False)

    agent.runtime = MagicMock()
    agent.runtime.stream_run = MagicMock(side_effect=_fake_runtime_stream)
    fake_retriever = MagicMock()
    fake_retriever.retrieve_related_schemas.side_effect = [
        ["Album"],
        ["Customer", "Invoice"],
    ]

    policy = PermissionPolicy(
        role="sales_analyst",
        allowed_tables=frozenset({"Album", "Customer", "Invoice"}),
        domain_tables={
            "catalog_domain": frozenset({"Album"}),
            "sales_domain": frozenset({"Customer", "Invoice"}),
        },
    )

    with (
        patch("agent.base_agent.get_current_policy", return_value=policy),
        patch("agent.base_agent.get_retriever", return_value=fake_retriever),
    ):
        async for _ in agent.stream_run("去年谁充的钱最多？"):
            pass

    assert fake_retriever.retrieve_related_schemas.call_count == 2
    second_call_query = fake_retriever.retrieve_related_schemas.call_args_list[1].args[0]
    assert second_call_query == "客户 订单 发票 消费金额 Customer Invoice Total"
    assert "Customer, Invoice" in captured_queries[0]
    assert "客户 订单 发票 消费金额 Customer Invoice Total" in captured_queries[0]

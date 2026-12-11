"""Phase 1 智能展示与多数据集直出单元测试"""

import asyncio
from datetime import date, timedelta
from decimal import Decimal
import json
from uuid import UUID
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.base_agent import build_default_tool_registry
from agent.context_builder import ContextBuilder
from agent.contracts import ChartArtifact, ChartPlan, IntentSpec
from agent.execution_loop import QueryExecutionLoop
from agent.intent_router import IntentDecision, IntentResolutionLoop, IntentRoute, IntentRouter
from agent.runtime import AgentRuntime
from agent.tools import emit_chart_tool
from db.executor import execute_query
from schemas.api import ChatRequest
from security.context import (
    ChartCollector,
    DatasetRegistry,
    bind_execution_artifacts,
)


def test_contracts_backward_compatibility():
    req = ChatRequest(message="查询销售额")
    assert req.output_level == "text"
    assert req.action_type == "default"
    assert req.action_payload is None

    spec = IntentSpec(original_question="查询销售额")
    assert spec.output_level == "text"
    assert spec.chart_plan is None
    assert spec.selected_chart_ids == []


def test_loop1_chart_plan_selection_and_text_isolation():
    async def _run():
        router = IntentRouter(client=None)
        loop = IntentResolutionLoop(router=router)

        # text 模式不生成 chart_plan
        res_text = await loop.resolve(
            user_query="统计各国家销售额",
            history=None,
            domain_summary={"sales_domain": ["Invoice"]},
            allowed_tables=frozenset({"Invoice"}),
            active_result=None,
            output_level="text",
        )
        assert res_text.action == "CONFIRMED"
        assert res_text.intent_spec is not None
        assert res_text.intent_spec.chart_plan is None

        # chart 模式自动选型：趋势 -> line，对比 -> bar，换图 -> 指定类型
        res_line = await loop.resolve(
            user_query="按月统计 2012 年营收变化趋势",
            history=None,
            domain_summary={"sales_domain": ["Invoice"]},
            allowed_tables=frozenset({"Invoice"}),
            active_result=None,
            output_level="chart",
        )
        assert res_line.intent_spec is not None
        assert res_line.intent_spec.chart_plan is not None
        assert res_line.intent_spec.chart_plan.chart_type == "line"

        res_switch = await loop.resolve(
            user_query="换成饼图",
            history=None,
            domain_summary={"sales_domain": ["Invoice"]},
            allowed_tables=frozenset({"Invoice"}),
            active_result=None,
            output_level="chart",
            action_type="change_chart",
            action_payload={"chart_type": "pie"},
        )
        assert res_switch.intent_spec is not None
        assert res_switch.intent_spec.chart_plan is not None
        assert res_switch.intent_spec.chart_plan.chart_type == "pie"

    asyncio.run(_run())


def test_executor_dual_channel_preserves_24_rows_for_chart_and_20_for_llm():
    rows_24 = [
        (f"Country_{i}", Decimal(f"{100 + i}.50") if i == 1 else float(100 + i), date(2026, 1, min(i, 28)))
        for i in range(1, 25)
    ]
    mock_result = MagicMock()
    mock_result.fetchmany.return_value = rows_24
    mock_result.keys.return_value = ["BillingCountry", "TotalSales", "OrderDate"]

    mock_result_2 = MagicMock()
    mock_result_2.fetchmany.return_value = [("Country_1", 5), ("Country_2", 8)]
    mock_result_2.keys.return_value = ["BillingCountry", "OrderCount"]

    mock_conn = MagicMock()
    mock_conn.execute.side_effect = [
        MagicMock(),  # SET SESSION max_execution_time (SQL 1)
        mock_result,
        MagicMock(),  # SET SESSION max_execution_time (SQL 2)
        mock_result_2,
    ]
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.__exit__.return_value = None

    with (
        patch("db.executor.validate_sql"),
        patch("db.executor.engine.connect", return_value=mock_conn),
        bind_execution_artifacts() as (registry, collector),
    ):
        llm_text_1 = execute_query(
            "SELECT BillingCountry, SUM(Total) AS TotalSales FROM Invoice GROUP BY BillingCountry"
        )
        # 第二条 SQL 不应覆盖第一条
        llm_text_2 = execute_query(
            "SELECT BillingCountry, COUNT(*) AS OrderCount FROM Invoice GROUP BY BillingCountry"
        )

        # LLM 只看到前 20 行，不包含 Country_24
        assert "Country_1" in llm_text_1
        assert "Country_20" in llm_text_1
        assert "Country_24" not in llm_text_1
        assert "dataset_id=df_1" in llm_text_1
        assert "dataset_id=df_2" in llm_text_2

        ds1 = registry.get("df_1")
        ds2 = registry.get("df_2")
        assert ds1 is not None and ds2 is not None
        assert ds1["row_count"] == 24
        assert len(ds1["rows"]) == 24
        assert ds1["rows"][-1]["BillingCountry"] == "Country_24"

        # 绑定图表工具直出全部 24 行
        emit_msg = emit_chart_tool(
            dataset_id="df_1",
            chart_type="bar",
            title="各国家销售额对比",
            x_field="BillingCountry",
            y_fields=["TotalSales"],
        )
        assert "data_points=24" in emit_msg
        charts = collector.drain_new()
        assert len(charts) == 1
        assert len(charts[0]["data"]) == 24
        # 验证 Decimal / date 已被归一化为 JSON 原生类型
        assert json.dumps(charts[0], ensure_ascii=False)
        assert isinstance(charts[0]["data"][0]["TotalSales"], float)

        # 验证跨库特殊类型（UUID / timedelta / NaN / 嵌套容器）归一化
        from db.executor import to_json_scalar

        uid = UUID("12345678-1234-5678-1234-567812345678")
        assert to_json_scalar(uid) == "12345678-1234-5678-1234-567812345678"
        assert isinstance(to_json_scalar(timedelta(hours=2)), str)
        assert to_json_scalar(float("nan")) is None
        assert to_json_scalar({"id": uid, "amt": Decimal("12.5")}) == {
            "id": "12345678-1234-5678-1234-567812345678",
            "amt": 12.5,
        }


def test_emit_chart_tool_blocks_masked_dimension_and_invalid_fields():
    with bind_execution_artifacts() as (registry, _collector):
        registry.register(
            source="sql",
            sql="SELECT Email, SUM(Total) AS TotalSales FROM Customer GROUP BY Email",
            columns=["Email", "TotalSales"],
            masked_columns=["Email"],
            rows=[{"Email": "a***@example.com", "TotalSales": 120.0}],
            row_count=1,
            is_truncated=False,
        )

        err_masked = emit_chart_tool(
            dataset_id="df_1",
            chart_type="bar",
            title="按邮箱分布",
            x_field="Email",
            y_fields=["TotalSales"],
        )
        assert "敏感脱敏字段" in err_masked

        err_missing = emit_chart_tool(
            dataset_id="df_1",
            chart_type="bar",
            title="不存在的列",
            x_field="NonExist",
            y_fields=["TotalSales"],
        )
        assert "不在数据集" in err_missing


def test_loop2_emits_chart_and_next_actions_events():
    async def _run():
        registry = build_default_tool_registry()
        tool_names = [t["function"]["name"] for t in registry.to_openai_tools()]
        assert "emit_chart_tool" in tool_names

        # 构造 3 轮流式响应：1) execute_sql_tool -> 2) emit_chart_tool -> 3) 文本总结
        def _make_chunk(content=None, tool_calls=None):
            delta = SimpleNamespace(content=content, tool_calls=tool_calls)
            return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])

        def _tc_chunk(idx, tc_id, name, args_json):
            return SimpleNamespace(
                index=idx,
                id=tc_id,
                function=SimpleNamespace(name=name, arguments=args_json),
            )

        async def _stream_1():
            yield _make_chunk(
                tool_calls=[
                    _tc_chunk(
                        0,
                        "call_sql_1",
                        "execute_sql_tool",
                        json.dumps({"sql_query": "SELECT BillingCountry, SUM(Total) AS Total FROM Invoice GROUP BY BillingCountry"}),
                    )
                ]
            )

        async def _stream_2():
            yield _make_chunk(
                tool_calls=[
                    _tc_chunk(
                        0,
                        "call_chart_1",
                        "emit_chart_tool",
                        json.dumps(
                            {
                                "dataset_id": "df_1",
                                "chart_type": "bar",
                                "title": "各国家销售额",
                                "x_field": "BillingCountry",
                                "y_fields": ["Total"],
                            }
                        ),
                    )
                ]
            )

        async def _stream_3():
            yield _make_chunk(content="USA 销售额最高。")

        runtime = AgentRuntime(
            client=MagicMock(),
            model="mock-model",
            tool_registry=registry,
        )
        runtime._create_stream_with_retry = AsyncMock(
            side_effect=[_stream_1(), _stream_2(), _stream_3()]
        )

        # Mock execute_sql_tool 在同一 DatasetRegistry 上下文写入 24 行数据
        rows_24 = [(f"Country_{i}", float(i * 10)) for i in range(1, 25)]
        mock_result = MagicMock()
        mock_result.fetchmany.return_value = rows_24
        mock_result.keys.return_value = ["BillingCountry", "Total"]
        mock_conn = MagicMock()
        mock_conn.execute.side_effect = [MagicMock(), mock_result]
        mock_conn.__enter__.return_value = mock_conn
        mock_conn.__exit__.return_value = None

        loop2 = QueryExecutionLoop(
            runtime=runtime,
            context_builder=ContextBuilder("system"),
        )
        intent = IntentSpec(
            original_question="统计各国家销售额",
            rewritten_query="统计各国家销售额",
            output_level="chart",
            chart_plan=ChartPlan(chart_type="bar", reason="分类对比"),
            confirmed=True,
        )

        events = []
        with (
            patch("db.executor.validate_sql"),
            patch("db.executor.engine.connect", return_value=mock_conn),
        ):
            async for raw in loop2.stream_execute(intent):
                events.append(json.loads(raw))

        chart_events = [e for e in events if e.get("event") == "chart"]
        action_events = [e for e in events if e.get("event") == "next_actions"]
        content_events = [e for e in events if e.get("event") == "content"]

        assert len(chart_events) == 1
        assert chart_events[0]["data"]["chart_type"] == "bar"
        assert len(chart_events[0]["data"]["data"]) == 24
        assert len(action_events) == 1
        assert any(a["id"] == "gen_report" for a in action_events[0]["data"])
        assert "".join(e["data"] for e in content_events) == "USA 销售额最高。"

    asyncio.run(_run())

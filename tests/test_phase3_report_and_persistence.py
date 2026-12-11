"""Phase 3 会话图表资产持久化与 report 精选挂起/恢复测试"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent.base_agent import TextToSQLAgent
from agent.execution_loop import QueryExecutionLoop
from agent.tracing import bind_trace_session_id
from db.message_log_store import MessageLogStore
from services.session_service import get_user_session_detail


def test_message_log_store_persists_charts_exports_and_restores_session_detail(tmp_path):
    store = MessageLogStore(base_dir=tmp_path)
    sid = "sess_p3_persist"
    chart_1 = {
        "chart_id": "ch_001",
        "title": "各国家销售额",
        "chart_type": "bar",
        "dataset_id": "df_1",
        "x_field": "Country",
        "y_fields": ["Total"],
        "data": [{"Country": "USA", "Total": 523.06}],
    }
    exp_1 = {"file_id": "f_abc123", "row_count": 59, "columns": ["Email", "Total"], "is_capped": False}
    actions_1 = [{"id": "gen_report", "label": "生成完整报告", "output_level": "report"}]

    store.append_messages(
        sid,
        [
            {"role": "user", "content": "统计各国家销售额"},
            {
                "role": "assistant",
                "content": "USA 销售额最高。",
                "charts": [chart_1],
                "csv_exports": [exp_1],
                "next_actions": actions_1,
            },
        ],
    )

    extracted = store.get_session_charts(sid)
    assert len(extracted) == 1
    assert extracted[0]["chart_id"] == "ch_001"

    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=sid, title="测试会话"
    )
    with patch("services.session_service.message_log_store", store):
        detail = get_user_session_detail(mock_db, sid, user_id=1)

    assert detail is not None
    assert len(detail["messages"]) == 2
    assistant_msg = detail["messages"][1]
    assert assistant_msg["charts"][0]["chart_id"] == "ch_001"
    assert assistant_msg["csv_exports"][0]["file_id"] == "f_abc123"
    assert assistant_msg["next_actions"][0]["id"] == "gen_report"


def test_report_mode_emits_report_pick_and_resumes_on_confirm(tmp_path):
    store = MessageLogStore(base_dir=tmp_path)
    sid = "sess_report_flow"
    store.append_messages(
        sid,
        [
            {
                "role": "assistant",
                "content": "各国销售额分析完成。",
                "charts": [
                    {
                        "chart_id": "ch_1",
                        "title": "国家销售额柱状图",
                        "chart_type": "bar",
                        "x_field": "Country",
                        "y_fields": ["Total"],
                        "data": [{"Country": "USA", "Total": 523.06}],
                    },
                    {
                        "chart_id": "ch_2",
                        "title": "季度同比趋势图",
                        "chart_type": "line",
                        "x_field": "Quarter",
                        "y_fields": ["yoy_pct"],
                        "data": [{"Quarter": "Q1", "yoy_pct": 50.0}],
                    },
                ],
            }
        ],
    )

    captured_intent = {}

    class _MockExecLoop:
        async def stream_execute(self, intent, history=None, on_outcome=None):
            captured_intent["spec"] = intent
            prompt = QueryExecutionLoop.build_contract_prompt(intent)
            captured_intent["prompt"] = prompt
            yield json.dumps({"event": "content", "data": "# 综合销售报告\n\n已完成整合。"}, ensure_ascii=False)

    agent = TextToSQLAgent.__new__(TextToSQLAgent)
    agent.settings = SimpleNamespace(enable_intent_router=True, llm_model="mock")
    agent.intent_router = SimpleNamespace(classify_l1=lambda q: None)
    agent.intent_loop = None
    agent.execution_loop = _MockExecLoop()

    async def _run():
        # 1) 用户选 report 触发历史图表提取挂起
        events_pick = []
        with (
            patch("agent.base_agent.message_log_store", store),
            bind_trace_session_id(sid),
        ):
            async for raw in agent.stream_run("生成报告", output_level="report"):
                events_pick.append(json.loads(raw))

        pick_events = [e for e in events_pick if e.get("event") == "report_pick"]
        assert len(pick_events) == 1
        assert len(pick_events[0]["data"]["charts"]) == 2
        assert "spec" not in captured_intent

        # 2) 用户勾选 ch_2 提交 report_confirm 恢复整合生成
        events_confirm = []
        with (
            patch("agent.base_agent.message_log_store", store),
            bind_trace_session_id(sid),
        ):
            async for raw in agent.stream_run(
                "整合所选图表生成报告",
                output_level="report",
                action_type="report_confirm",
                action_payload={"chart_ids": ["ch_2"]},
            ):
                events_confirm.append(json.loads(raw))

        assert captured_intent["spec"].selected_chart_ids == ["ch_2"]
        assert "季度同比趋势图" in captured_intent["prompt"]
        assert "国家销售额柱状图" not in captured_intent["prompt"]
        assert any(
            e.get("event") == "content" and "综合销售报告" in e["data"]
            for e in events_confirm
        )

    asyncio.run(_run())

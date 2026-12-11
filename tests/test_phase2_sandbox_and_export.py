"""Phase 2 受限 Python 沙箱与 CSV 导出/鉴权预览测试"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest

from agent.base_agent import build_default_tool_registry
from agent.context_builder import ContextBuilder
from agent.contracts import IntentSpec
from agent.execution_loop import QueryExecutionLoop
from agent.runtime import AgentRuntime
from agent.sandbox import run_sandbox_code
from agent.tools import emit_chart_tool, run_python_analysis_tool
from agent.tracing import bind_trace_session_id
from api_server import app
from db.executor import execute_query
from db.export_store import get_export_csv_path, read_export_csv_page, save_export_csv
from db.models import User
from security.auth import get_current_user
from security.context import bind_execution_artifacts, get_current_export_collector
from services.session_service import SessionOwnershipError


def test_sandbox_blocks_dangerous_code_and_infinite_loop():
    dangerous_snippets = [
        "import os\nresult_df = df_1",
        "from subprocess import Popen\nresult_df = df_1",
        "x = open('/etc/passwd').read()\nresult_df = df_1",
        "x = __import__('sys')\nresult_df = df_1",
        "x = ().__class__.__bases__\nresult_df = df_1",
        "x = eval('1+1')\nresult_df = df_1",
    ]
    for code in dangerous_snippets:
        res = run_sandbox_code(code, {"df_1": [{"a": 1}]})
        assert res.ok is False
        assert res.error_type == "security"

    timeout_res = run_sandbox_code(
        "while True:\n    pass\nresult_df = df_1",
        {"df_1": [{"a": 1}]},
        timeout_seconds=0.5,
    )
    assert timeout_res.ok is False
    assert timeout_res.error_type == "timeout"


def test_sandbox_yoy_calculation_and_chart_binding():
    with bind_execution_artifacts() as (registry, collector):
        registry.register(
            source="sql",
            sql="SELECT Quarter, Sales FROM sales_2011",
            columns=["Quarter", "Sales2011"],
            masked_columns=[],
            rows=[
                {"Quarter": "Q1", "Sales2011": 100.0},
                {"Quarter": "Q2", "Sales2011": 200.0},
            ],
            row_count=2,
            is_truncated=False,
        )
        registry.register(
            source="sql",
            sql="SELECT Quarter, Sales FROM sales_2012",
            columns=["Quarter", "Sales2012"],
            masked_columns=[],
            rows=[
                {"Quarter": "Q1", "Sales2012": 150.0},
                {"Quarter": "Q2", "Sales2012": 250.0},
            ],
            row_count=2,
            is_truncated=False,
        )

        code = (
            "merged = pd.merge(df_1, df_2, on='Quarter')\n"
            "merged['yoy_pct'] = ((merged['Sales2012'] - merged['Sales2011']) / merged['Sales2011'] * 100).round(2)\n"
            "result_df = merged"
        )
        tool_out = run_python_analysis_tool(["df_1", "df_2"], code)
        assert "dataset_id=py_1" in tool_out
        assert "50" in tool_out
        assert "25" in tool_out

        chart_msg = emit_chart_tool(
            dataset_id="py_1",
            chart_type="bar",
            title="2012 vs 2011 季度同比",
            x_field="Quarter",
            y_fields=["yoy_pct"],
        )
        assert "data_points=2" in chart_msg
        charts = collector.drain_new()
        assert len(charts) == 1
        assert charts[0]["data"][0]["yoy_pct"] == 50.0
        assert charts[0]["data"][1]["yoy_pct"] == 25.0


def test_sandbox_inherits_masked_columns_and_returns_column_hints_on_error():
    with bind_execution_artifacts() as (registry, _collector):
        registry.register(
            source="sql",
            sql="SELECT Email, Total FROM Customer",
            columns=["Email", "Total"],
            masked_columns=["Email"],
            rows=[{"Email": "a***@x.com", "Total": 100.0}],
            row_count=1,
            is_truncated=False,
        )

        # 列名写错应返回真实列名提示用于自愈
        err = run_python_analysis_tool(
            ["df_1"], "result_df = df_1[['WrongCol']]"
        )
        assert "错误:" in err
        assert "df_1.columns=['Email', 'Total']" in err

        # 正常计算后继承 Email 脱敏标记，仍禁止用作图表维度
        ok = run_python_analysis_tool(
            ["df_1"], "result_df = df_1.copy()\nresult_df['pct'] = 100.0"
        )
        assert "dataset_id=py_1" in ok
        blocked = emit_chart_tool(
            dataset_id="py_1",
            chart_type="bar",
            title="按邮箱",
            x_field="Email",
            y_fields=["pct"],
        )
        assert "敏感脱敏字段" in blocked


def test_loop2_sandbox_repeated_error_triggers_recovery_hint():
    async def _run():
        registry = build_default_tool_registry()
        assert "run_python_analysis_tool" in [
            t["function"]["name"] for t in registry.to_openai_tools()
        ]

        def _make_chunk(content=None, tool_calls=None):
            delta = SimpleNamespace(content=content, tool_calls=tool_calls)
            return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])

        def _tc_chunk(idx, tc_id, name, args_json):
            return SimpleNamespace(
                index=idx,
                id=tc_id,
                function=SimpleNamespace(name=name, arguments=args_json),
            )

        bad_py_args = json.dumps(
            {"dataset_ids": ["df_1"], "python_code": "result_df = df_1[['Missing']]"}
        )

        async def _s1():
            yield _make_chunk(
                tool_calls=[
                    _tc_chunk(0, "c1", "execute_sql_tool", json.dumps({"sql_query": "SELECT Country, SUM(Total) AS Total FROM Invoice GROUP BY Country"}))
                ]
            )

        async def _s2():
            yield _make_chunk(tool_calls=[_tc_chunk(0, "c2", "run_python_analysis_tool", bad_py_args)])

        async def _s3():
            yield _make_chunk(tool_calls=[_tc_chunk(0, "c3", "run_python_analysis_tool", bad_py_args)])

        async def _s4():
            yield _make_chunk(content="已完成基础分析。")

        runtime = AgentRuntime(client=MagicMock(), model="mock", tool_registry=registry)
        runtime._create_stream_with_retry = AsyncMock(side_effect=[_s1(), _s2(), _s3(), _s4()])

        mock_result = MagicMock()
        mock_result.fetchmany.return_value = [("USA", 100.0), ("Canada", 80.0)]
        mock_result.keys.return_value = ["Country", "Total"]
        mock_conn = MagicMock()
        mock_conn.execute.side_effect = [MagicMock(), mock_result]
        mock_conn.__enter__.return_value = mock_conn
        mock_conn.__exit__.return_value = None

        loop2 = QueryExecutionLoop(runtime=runtime, context_builder=ContextBuilder("sys"))
        intent = IntentSpec(
            original_question="分析各国销售额",
            rewritten_query="分析各国销售额",
            output_level="text",
            confirmed=True,
        )

        events = []
        with patch("db.executor.validate_sql"), patch("db.executor.engine.connect", return_value=mock_conn):
            async for raw in loop2.stream_execute(intent):
                events.append(json.loads(raw))

        tool_msgs = [
            e["data"] for e in events if e.get("event") == "message_append" and e["data"].get("role") == "tool"
        ]
        assert any("[恢复提示]" in m["content"] for m in tool_msgs)
        assert any(e.get("event") == "content" and "已完成基础分析" in e["data"] for e in events)

    asyncio.run(_run())


def test_executor_auto_csv_export_and_auth_endpoints(tmp_path):
    rows_59 = [(i, f"user{i}@example.com", float(i * 10)) for i in range(1, 60)]
    mock_result = MagicMock()
    mock_result.fetchmany.return_value = rows_59
    mock_result.keys.return_value = ["CustomerId", "Email", "Total"]

    mock_conn = MagicMock()
    mock_conn.execute.side_effect = [MagicMock(), mock_result]
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.__exit__.return_value = None

    session_id = "sess_export_test_01"

    with (
        patch("db.executor.validate_sql"),
        patch("db.executor.engine.connect", return_value=mock_conn),
        patch("db.export_store.get_settings", return_value=SimpleNamespace(sessions_dir=str(tmp_path))),
        bind_trace_session_id(session_id),
        bind_execution_artifacts() as (_reg, _col),
    ):
        llm_out = execute_query("SELECT CustomerId, Email, Total FROM Customer")
        assert "csv_export file_id=" in llm_out
        assert "total_rows=59" in llm_out

        exports = get_current_export_collector().drain_new()
        assert len(exports) == 1
        file_id = exports[0]["file_id"]
        assert exports[0]["row_count"] == 59

        # 验证落盘文件已脱敏且可分页读取
        page2 = read_export_csv_page(session_id, file_id, page=2, page_size=20, export_root=tmp_path / "exports")
        assert page2 is not None
        assert page2["total_rows"] == 59
        assert page2["total_pages"] == 3
        assert len(page2["rows"]) == 20
        assert "***" in str(page2["rows"][0]["Email"])

        # FastAPI 接口鉴权测试（归属用户放行，跨用户 403，非法 file_id 400）
        app.dependency_overrides[get_current_user] = lambda: User(id=1, username="u1", password_hash="x", role="admin")
        try:
            client = TestClient(app)

            async def _allow(sid, uid):
                if uid != 1:
                    raise SessionOwnershipError("forbidden")

            with patch("routers.sessions.acheck_session_ownership", side_effect=_allow):
                resp_ok = client.get(f"/api/v1/sessions/{session_id}/exports/{file_id}/preview?page=3&page_size=20")
                assert resp_ok.status_code == 200
                assert len(resp_ok.json()["rows"]) == 19

                resp_dl = client.get(f"/api/v1/sessions/{session_id}/exports/{file_id}/download")
                assert resp_dl.status_code == 200
                assert "text/csv" in resp_dl.headers["content-type"]

                resp_bad_fid = client.get(f"/api/v1/sessions/{session_id}/exports/bad.file/preview")
                assert resp_bad_fid.status_code == 400

            app.dependency_overrides[get_current_user] = lambda: User(id=2, username="u2", password_hash="x", role="admin")
            with patch("routers.sessions.acheck_session_ownership", side_effect=_allow):
                resp_403 = client.get(f"/api/v1/sessions/{session_id}/exports/{file_id}/download")
                assert resp_403.status_code == 403
        finally:
            app.dependency_overrides.clear()

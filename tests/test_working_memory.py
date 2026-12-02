"""TODO-08：Working Memory 工具意图/状态压缩、全量 JSONL 按需回捞与时效 TTL 测试"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agent.tools import read_history_tool_result_tool
from agent.tracing import bind_trace_session_id
from config.settings import Settings
from db.message_log_store import MessageLogStore
from db.session_store import SessionStore, _annotate_expired_working_memory
from security.context import ActiveResultMeta


def test_history_result_ttl_config_override(monkeypatch):
    """验证 history_result_ttl_seconds 默认 1800 秒并支持通过环境变量手动调整。"""
    s_default = Settings(mysql_password="dummy")
    assert s_default.history_result_ttl_seconds == 1800

    monkeypatch.setenv("HISTORY_RESULT_TTL_SECONDS", "300")
    s_custom = Settings(mysql_password="dummy")
    assert s_custom.history_result_ttl_seconds == 300


def test_session_compress_retains_tool_intent_status_without_payload():
    """验证 _compress() 保留 tool_call_id + 状态 + 意图/SQL，同时丢弃冗长数据体。"""
    store = SessionStore.__new__(SessionStore)
    store.max_rounds = 5
    now_iso = datetime.now().isoformat(timespec="seconds")

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "统计各流派销售额"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_sql_ok",
                    "type": "function",
                    "function": {
                        "name": "execute_sql_tool",
                        "arguments": '{"sql_query": "SELECT g.Name, SUM(il.UnitPrice) FROM Genre g JOIN Track t ON g.GenreId=t.GenreId JOIN InvoiceLine il ON t.TrackId=il.TrackId GROUP BY g.Name"}',
                    },
                },
                {
                    "id": "call_sql_blk",
                    "type": "function",
                    "function": {
                        "name": "execute_sql_tool",
                        "arguments": '{"sql_query": "SELECT * FROM Employee"}',
                    },
                },
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_sql_ok",
            "name": "execute_sql_tool",
            "ts": now_iso,
            "content": "| Name | Total |\n| :--- | ---: |\n| Rock | 826.65 |\nLARGE_TABLE_BODY_MARKER",
        },
        {
            "role": "tool",
            "tool_call_id": "call_sql_blk",
            "name": "execute_sql_tool",
            "ts": now_iso,
            "content": "错误: 无权访问数据表: employee",
        },
        {"role": "assistant", "content": "Rock 销售额最高，为 826.65。"},
    ]

    compressed = store._compress(messages)
    assert len(compressed) == 3  # system + user + assistant
    asst_content = compressed[2]["content"]
    assert "<working_memory_tools>" in asst_content
    assert "1. tool_call_id=call_sql_ok" in asst_content
    assert "cols=[Name,Total] rows=1" in asst_content
    assert "status=ok" in asst_content
    assert "execute_sql_tool(sql=SELECT g.Name" in asst_content
    assert "2. tool_call_id=call_sql_blk" in asst_content
    assert "status=blocked" in asst_content
    # 严格保持工具执行顺序
    assert asst_content.index("1. tool_call_id=call_sql_ok") < asst_content.index(
        "2. tool_call_id=call_sql_blk"
    )
    # 绝不将庞大的表格数据体塞入 Working Memory
    assert "LARGE_TABLE_BODY_MARKER" not in asst_content


def test_working_memory_and_active_result_expiry_annotations():
    """验证超过 TTL 后，Working Memory 动态标为 expired 且 ActiveResultMeta 自动失效。"""
    old_ts = (datetime.now() - timedelta(minutes=45)).isoformat(timespec="seconds")
    fresh_ts = (datetime.now() - timedelta(minutes=2)).isoformat(timespec="seconds")

    msgs = [
        {
            "role": "assistant",
            "content": (
                "结果如下。\n\n<working_memory_tools>\n"
                f"- tool_call_id=call_old | ts={old_ts} | status=ok | execute_sql_tool(sql=SELECT 1)\n"
                f"- tool_call_id=call_new | ts={fresh_ts} | status=ok | execute_sql_tool(sql=SELECT 2)\n"
                "</working_memory_tools>"
            ),
        }
    ]
    annotated = _annotate_expired_working_memory(msgs, ttl_seconds=1800)
    txt = annotated[0]["content"]
    assert f"tool_call_id=call_old | ts={old_ts} | status=expired" in txt
    assert f"tool_call_id=call_new | ts={fresh_ts} | status=ok" in txt

    expired_meta = ActiveResultMeta(
        columns=("A",), row_count=1, is_truncated=False, created_at=old_ts
    )
    fresh_meta = ActiveResultMeta(
        columns=("A",), row_count=1, is_truncated=False, created_at=fresh_ts
    )
    assert expired_meta.is_expired(1800) is True
    assert fresh_meta.is_expired(1800) is False
    assert expired_meta.is_expired(0) is False  # <=0 关闭时效限制


def test_read_history_tool_result_fresh_expired_and_isolation(tmp_path, monkeypatch):
    """验证从全量 JSONL 按需回捞：未过期可分页读取，已过期拒绝旧数据并提示重查，跨会话强隔离。"""
    store = MessageLogStore(base_dir=tmp_path)
    monkeypatch.setattr("agent.tools.message_log_store", store)
    monkeypatch.setattr(
        "agent.tools.get_settings",
        lambda: SimpleNamespace(history_result_ttl_seconds=1800),
    )

    fresh_ts = (datetime.now() - timedelta(minutes=5)).isoformat(timespec="seconds")
    old_ts = (datetime.now() - timedelta(minutes=60)).isoformat(timespec="seconds")
    big_payload = "ROW_DATA_" + ("A" * 8500) + "_END_MARKER"

    store.append_messages(
        "sess_a",
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_fresh",
                        "type": "function",
                        "function": {
                            "name": "execute_sql_tool",
                            "arguments": '{"sql_query": "SELECT * FROM Album"}',
                        },
                    },
                    {
                        "id": "call_stale",
                        "type": "function",
                        "function": {
                            "name": "execute_sql_tool",
                            "arguments": '{"sql_query": "SELECT COUNT(*) FROM Invoice"}',
                        },
                    },
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_fresh",
                "name": "execute_sql_tool",
                "ts": fresh_ts,
                "content": big_payload,
            },
            {
                "role": "tool",
                "tool_call_id": "call_stale",
                "name": "execute_sql_tool",
                "ts": old_ts,
                "content": "STALE_SECRET_COUNT=999",
            },
        ],
    )

    with bind_trace_session_id("sess_a"):
        # 1. 未过期支持分页读取全量 JSONL
        page1 = read_history_tool_result_tool("call_fresh", offset=0)
        assert "ROW_DATA_" in page1
        assert "offset=8000" in page1
        page2 = read_history_tool_result_tool("call_fresh", offset=8000)
        assert "_END_MARKER" in page2

        # 2. 已过期拒绝返回旧数据体，提示 LLM 用参考 SQL 重查
        stale_out = read_history_tool_result_tool("call_stale")
        assert "已超过有效时效" in stale_out
        assert "execute_sql_tool" in stale_out
        assert "SELECT COUNT(*) FROM Invoice" in stale_out
        assert "STALE_SECRET_COUNT=999" not in stale_out

    # 3. 跨会话强隔离：sess_b 无法读取 sess_a 的 tool_call_id
    with bind_trace_session_id("sess_b"):
        cross_out = read_history_tool_result_tool("call_fresh")
        assert "未找到 tool_call_id" in cross_out

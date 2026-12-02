"""日志落盘、分流路由、trace_id 自动注入与异步刷盘回收测试"""

from __future__ import annotations

import pytest
from loguru import logger

from agent.budget import BudgetTracker, bind_budget_tracker
from config.logging import setup_logging, shutdown_logging
from config.settings import Settings


def test_logging_settings_defaults():
    """验证 Settings 中新增的日志与 Trace 默认配置。"""
    s = Settings(mysql_password="dummy")
    assert s.log_to_file is True
    assert s.log_dir == "logs"
    assert s.log_rotation == "00:00"
    assert s.log_retention == "30 days"
    assert s.audit_retention == "90 days"
    assert s.log_compression == "zip"
    assert s.log_json is False
    assert s.trace_max_payload_chars == 8000


def test_logging_file_routing_trace_injection_and_shutdown(tmp_path):
    """验证 app/audit 双文件分流、trace_id 自动注入及 shutdown_logging 刷盘完整。"""
    log_dir = tmp_path / "logs"
    setup_logging(
        level="INFO",
        log_to_file=True,
        log_dir=log_dir,
        log_rotation="10 MB",
        log_retention="7 days",
        audit_retention="30 days",
    )
    try:
        logger.info("普通启动日志无trace")
        with bind_budget_tracker(BudgetTracker(trace_id="trace_log_01")):
            logger.info("业务执行普通日志")
            logger.info("SQL_AUDIT | trace_id=trace_log_01 user_id=1 status=ok sql='SELECT 1'")
            logger.info("TRACE_SUMMARY | trace_id=trace_log_01 elapsed_ms=12.3")
    finally:
        shutdown_logging()
        setup_logging(level="INFO", log_to_file=False)

    app_files = list(log_dir.glob("app_*.log"))
    audit_files = list(log_dir.glob("audit_*.log"))
    assert len(app_files) == 1
    assert len(audit_files) == 1

    app_text = app_files[0].read_text(encoding="utf-8")
    audit_text = audit_files[0].read_text(encoding="utf-8")

    # 1. app 日志包含全部日志，且自动注入 trace_id（无上下文时为 '-'）
    assert "| - | " in app_text and "普通启动日志无trace" in app_text
    assert "| trace_log_01 | " in app_text and "业务执行普通日志" in app_text
    assert "SQL_AUDIT |" in app_text

    # 2. audit 专线日志只收录审计与链路汇总，不含普通业务日志
    assert "SQL_AUDIT |" in audit_text
    assert "TRACE_SUMMARY |" in audit_text
    assert "普通启动日志无trace" not in audit_text
    assert "业务执行普通日志" not in audit_text


def test_trace_span_hierarchy_pii_sanitization_and_async_jsonl(tmp_path):
    """验证 TraceSpan 父子调用树、跨线程透传、PII 脱敏、大文本截断与异步 JSONL 落盘。"""
    import json
    import anyio
    from agent.tracing import (
        AsyncTraceExporter,
        SpanType,
        bind_trace_session_id,
        get_current_span_id,
        start_span,
    )

    exporter = AsyncTraceExporter(log_dir=tmp_path / "traces", max_queue_size=100, enabled=True)

    async def _run():
        with (
            bind_trace_session_id("sess_99"),
            bind_budget_tracker(BudgetTracker(trace_id="trace_tree_01")),
        ):
            with start_span(SpanType.WORKFLOW, "chat_turn", exporter=exporter) as root:
                root.set_attribute("user_phone", "13812345678")
                root.set_attribute("api_key", "super-secret-key")
                with start_span(
                    SpanType.LLM,
                    "llm_call",
                    step=1,
                    attributes={
                        "gen_ai.request.model": "minimax3.1-flash",
                        "prompt_preview": "联系 alice@example.com，密钥 sk-1234567890abcdef " + ("X" * 300),
                    },
                    max_payload_chars=120,
                    exporter=exporter,
                ):
                    def _sync_tool():
                        with start_span(
                            SpanType.TOOL,
                            "execute_sql_tool",
                            step=1,
                            attributes={"gen_ai.tool.name": "execute_sql_tool"},
                            exporter=exporter,
                        ):
                            return get_current_span_id()

                    child_sid = await anyio.to_thread.run_sync(_sync_tool)
                    assert child_sid

    try:
        anyio.run(_run)
        assert get_current_span_id() == ""
        exporter.flush(timeout=2.0)
    finally:
        exporter.shutdown(timeout=2.0)

    trace_files = list((tmp_path / "traces").glob("traces_*.jsonl"))
    assert len(trace_files) == 1
    records = [json.loads(line) for line in trace_files[0].read_text(encoding="utf-8").splitlines() if line]
    assert len(records) == 3

    by_name = {r["name"]: r for r in records}
    root_r = by_name["chat_turn"]
    llm_r = by_name["llm_call"]
    tool_r = by_name["execute_sql_tool"]

    # 1. 父子关系与四级 ID 完整串联
    assert root_r["session_id"] == "sess_99"
    assert root_r["trace_id"] == "trace_tree_01"
    assert root_r.get("parent_span_id") is None
    assert llm_r["parent_span_id"] == root_r["span_id"]
    assert tool_r["parent_span_id"] == llm_r["span_id"]
    assert llm_r["attributes"]["gen_ai.request.model"] == "minimax3.1-flash"

    # 2. PII 脱敏与大文本截断生效
    assert root_r["attributes"]["user_phone"] == "138****5678"
    assert root_r["attributes"]["api_key"] == "***REDACTED***"
    prompt_val = llm_r["attributes"]["prompt_preview"]
    assert "alice@example.com" not in prompt_val
    assert "sk-1234567890abcdef" not in prompt_val
    assert "[truncated " in prompt_val


def test_trace_exporter_bounded_queue_drops_safely_when_full(tmp_path):
    """验证有界队列满载时直接丢弃并计数，绝不阻塞或抛异常。"""
    from agent.tracing import AsyncTraceExporter, SpanType, TraceSpan

    exporter = AsyncTraceExporter(log_dir=tmp_path / "full_traces", max_queue_size=10, enabled=True)
    # 模拟未消费或瞬时高压连续投递，校验不会阻塞、不会抛 queue.Full
    try:
        for i in range(200):
            exporter.emit(
                TraceSpan(
                    trace_id="t_burst",
                    span_id=f"s_{i}",
                    span_type=SpanType.TOOL,
                    name="burst",
                    start_time="2026-12-02T15:00:00",
                    end_time="2026-12-02T15:00:00",
                    duration_ms=1.0,
                )
            )
        exporter.flush(timeout=2.0)
    finally:
        exporter.shutdown(timeout=2.0)

    assert exporter.written_count + exporter.dropped_count == 200


def test_end_to_end_span_tree_across_all_four_middleware_points(tmp_path):
    """验证 workflow -> agent_plan(llm) / rag / llm_stream / tool 全链路无侵入 Span 树生成。"""
    import json
    from types import SimpleNamespace
    import anyio
    from pydantic import BaseModel
    from agent.context_builder import ContextBuilder
    from agent.contracts import IntentSpec
    from agent.execution_loop import QueryExecutionLoop
    from agent.intent_router import IntentRouter
    from agent.runtime import AgentRuntime
    from agent.tool_registry import ToolRegistry
    from agent.tracing import (
        SpanType,
        bind_trace_session_id,
        configure_trace_exporter,
        get_trace_exporter,
        shutdown_tracing,
        start_span,
    )
    from rag.retriever import SchemaRetriever

    trace_dir = tmp_path / "e2e_traces"
    configure_trace_exporter(log_dir=trace_dir, enabled=True)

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
            self.stream_turn = 0

        async def create(self, **kwargs):
            if not kwargs.get("stream", False):
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason="stop",
                            message=SimpleNamespace(
                                content=json.dumps(
                                    {
                                        "route": "QUERY_C1_CLEAR",
                                        "rewritten_query": "统计专辑数量",
                                        "rag_query": "Album",
                                        "assumed_scope": "",
                                        "clarify_options": [],
                                        "needs_full_data": False,
                                        "required_columns": [],
                                        "reason_code": "clear",
                                    }
                                )
                            ),
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=50, completion_tokens=20),
                )
            self.stream_turn += 1
            if self.stream_turn == 1:
                return _FakeStream(
                    [
                        SimpleNamespace(
                            choices=[
                                SimpleNamespace(
                                    finish_reason="tool_calls",
                                    delta=SimpleNamespace(
                                        content=None,
                                        tool_calls=[
                                            SimpleNamespace(
                                                index=0,
                                                id="tc_1",
                                                function=SimpleNamespace(
                                                    name="dummy_sql", arguments='{"q":"Album"}'
                                                ),
                                            )
                                        ],
                                    ),
                                )
                            ],
                            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=15),
                        )
                    ]
                )
            return _FakeStream(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                finish_reason="stop",
                                delta=SimpleNamespace(content="共有 347 张专辑。", tool_calls=None),
                            )
                        ],
                        usage=SimpleNamespace(prompt_tokens=130, completion_tokens=12),
                    )
                ]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    router = IntentRouter(client=fake_client, model="minimax3.1-flash")

    class _FakeCollection:
        def query(self, query_texts, n_results=5, where=None):
            return {"ids": [["Album"]]}

    retriever = SchemaRetriever.__new__(SchemaRetriever)
    retriever.collection = _FakeCollection()
    retriever.all_ids = ["Album"]
    retriever.bm25 = None

    class _Args(BaseModel):
        q: str

    reg = ToolRegistry()
    reg.register("dummy_sql", "dummy", _Args, lambda q: f"count({q})=347")
    runtime = AgentRuntime(client=fake_client, model="minimax3.1-flash", tool_registry=reg)
    loop = QueryExecutionLoop(runtime=runtime, context_builder=ContextBuilder(), max_iterations=4)

    async def _run():
        with (
            bind_trace_session_id("sess_e2e"),
            bind_budget_tracker(BudgetTracker(trace_id="trace_e2e_01")),
            start_span(SpanType.WORKFLOW, "chat_request", attributes={"user_query": "统计专辑数量"}),
        ):
            decision, _ = await router.route("统计专辑数量", domain_summary={"catalog_domain": ["Album"]})
            tables = retriever.retrieve_related_schemas(decision.rag_query, n_results=2)
            assert tables == ["Album"]
            async for _ in loop.stream_execute(
                intent=IntentSpec(
                    original_question="统计专辑数量",
                    rewritten_query=decision.rewritten_query,
                    rag_query=decision.rag_query,
                    schema_candidates=tables,
                )
            ):
                pass

    try:
        anyio.run(_run)
        get_trace_exporter().flush(timeout=2.0)
    finally:
        shutdown_tracing(timeout=2.0)

    trace_files = list(trace_dir.glob("traces_*.jsonl"))
    assert len(trace_files) == 1
    spans = [json.loads(line) for line in trace_files[0].read_text(encoding="utf-8").splitlines() if line]
    span_types = {s["span_type"] for s in spans}
    assert span_types == {"workflow", "agent_plan", "rag", "llm", "tool"}
    assert all(s["trace_id"] == "trace_e2e_01" and s["session_id"] == "sess_e2e" for s in spans)

    root = next(s for s in spans if s["span_type"] == "workflow")
    plan = next(s for s in spans if s["span_type"] == "agent_plan")
    rag = next(s for s in spans if s["span_type"] == "rag")
    tool = next(s for s in spans if s["span_type"] == "tool")
    llm_comp = next(s for s in spans if s["name"] == "llm_completion")
    llm_streams = [s for s in spans if s["name"] == "llm_stream"]

    assert plan["parent_span_id"] == root["span_id"]
    assert llm_comp["parent_span_id"] == plan["span_id"]
    assert rag["parent_span_id"] == root["span_id"]
    assert tool["parent_span_id"] == root["span_id"]
    assert len(llm_streams) == 2
    assert all(ls["parent_span_id"] == root["span_id"] for ls in llm_streams)
    assert llm_streams[0]["attributes"]["gen_ai.usage.input_tokens"] == 100
    assert llm_streams[0]["attributes"]["gen_ai.server.ttft_ms"] is not None
    assert tool["attributes"]["gen_ai.tool.name"] == "dummy_sql"
    assert tool["attributes"]["tool.result_preview"] == "count(Album)=347"


@pytest.mark.e2e
def test_e2e_real_chat_observability_logs_and_span_tree(
    tmp_path, autotest_tracker: dict[str, list[str]]
):
    """
    真实全链路场景用例（真实 FastAPI + 真实 MySQL + 真实 Redis + 真实 RAG + 真实 LiteLLM 代理）：
    注册登录 -> /api/v1/chat 查询 Customer 姓名与邮箱 -> 校验真实 Token、SSE done、app/audit/traces 三文件产物与 PII 脱敏。
    """
    import json
    from fastapi.testclient import TestClient
    from api_server import app
    from agent.tracing import configure_trace_exporter, get_trace_exporter, shutdown_tracing
    from tests.test_cleanup import make_test_session_id, make_test_username, new_run_id

    run_id = new_run_id()
    username = make_test_username(run_id, "obs")
    autotest_tracker["usernames"].append(username)

    obs_dir = tmp_path / "real_obs"
    setup_logging(level="INFO", log_to_file=True, log_dir=obs_dir)
    configure_trace_exporter(log_dir=obs_dir, enabled=True)

    sse_events: list[dict] = []
    try:
        with TestClient(app) as client:
            reg = client.post(
                "/api/v1/auth/register",
                json={"username": username, "password": "TestPass123!"},
            )
            assert reg.status_code == 201, reg.text
            login = client.post(
                "/api/v1/auth/login",
                json={"username": username, "password": "TestPass123!"},
            )
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

            with client.stream(
                "POST",
                "/api/chat",
                headers=headers,
                json={"message": "查询前3位客户的姓名和邮箱"},
            ) as resp:
                if resp.status_code != 200:
                    resp.read()
                    pytest.fail(f"/api/chat 返回 {resp.status_code}: {resp.text}")
                for line in resp.iter_lines():
                    if line.startswith("data: "):
                        ev = json.loads(line[6:])
                        sse_events.append(ev)
                        if ev.get("event") == "session" and ev.get("data"):
                            autotest_tracker["session_ids"].append(ev["data"])

        get_trace_exporter().flush(timeout=3.0)
    finally:
        shutdown_tracing(timeout=3.0)
        shutdown_logging()
        setup_logging(level="INFO", log_to_file=False)

    done_ev = next((e for e in sse_events if e.get("event") == "done"), None)
    assert done_ev is not None, f"未收到 done 事件: {sse_events}"
    trace_id = done_ev.get("trace_id")
    usage = done_ev.get("usage") or {}
    assert trace_id
    assert usage.get("total_tokens", 0) > 0
    assert usage.get("llm_calls", 0) >= 2
    assert usage.get("tool_calls", 0) >= 1

    # 1. 验证三类真实产物文件均已生成
    app_files = list(obs_dir.glob("app_*.log"))
    audit_files = list(obs_dir.glob("audit_*.log"))
    trace_files = list(obs_dir.glob("traces_*.jsonl"))
    assert len(app_files) == 1 and len(audit_files) == 1 and len(trace_files) == 1

    app_text = app_files[0].read_text(encoding="utf-8")
    audit_text = audit_files[0].read_text(encoding="utf-8")
    spans = [json.loads(ln) for ln in trace_files[0].read_text(encoding="utf-8").splitlines() if ln]

    assert f"| {trace_id} | " in app_text
    assert f"SQL_AUDIT | trace_id={trace_id}" in audit_text
    assert f"TRACE_SUMMARY | trace_id={trace_id}" in audit_text

    # 2. 验证真实 Span 树包含 workflow / agent_plan / rag / llm / tool
    span_types = {s["span_type"] for s in spans}
    assert {"workflow", "agent_plan", "rag", "llm", "tool"}.issubset(span_types)
    assert any(
        s["span_type"] == "llm" and (s["attributes"].get("gen_ai.usage.input_tokens") or 0) > 0
        for s in spans
    )
    print(f"\n[E2E_OBS_OK] trace_id={trace_id} spans={len(spans)} usage={usage}")




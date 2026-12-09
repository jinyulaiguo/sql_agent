"""Loop 2 Execution Checkpoint 断点续跑全链路单测"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from pydantic import BaseModel

from agent.base_agent import TextToSQLAgent
from agent.checkpoint import (
    bind_incoming_checkpoint,
    get_checkpoint_action,
    is_resume_phrase,
    repair_checkpoint_messages,
)
from agent.contracts import (
    BreakpointType,
    ExecutionCheckpoint,
    ExecutionOutcome,
    ExecutionStatus,
    IntentSpec,
    QueryExecutionState,
)
from agent.execution_loop import QueryExecutionLoop
from agent.runtime import AgentRuntime
from agent.tool_registry import ToolRegistry
from routers import chat as chat_router
from schemas.api import ChatRequest


def test_is_resume_phrase_matching():
    assert is_resume_phrase("继续") is True
    assert is_resume_phrase("继续执行！") is True
    assert is_resume_phrase("接着查") is True
    assert is_resume_phrase("Resume") is True
    assert is_resume_phrase("continue") is True

    assert is_resume_phrase("继续统计去年的销售总额") is False
    assert is_resume_phrase("查一下所有流派") is False
    assert is_resume_phrase("") is False


def test_repair_checkpoint_messages_dangling_tool_calls():
    cp = ExecutionCheckpoint(
        breakpoint_type=BreakpointType.USER_CANCELLED,
        intent_spec=IntentSpec(original_question="统计销量", rewritten_query="统计销量", confirmed=True),
        execution_state=QueryExecutionState(
            intent=IntentSpec(original_question="统计销量", rewritten_query="统计销量", confirmed=True),
            iteration=2,
            fetched_tables=["Invoice"],
        ),
        active_messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "统计销量"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "tc_1", "type": "function", "function": {"name": "get_schema_tool", "arguments": "{}"}},
                    {"id": "tc_2", "type": "function", "function": {"name": "execute_sql_tool", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "tc_1", "name": "get_schema_tool", "content": "Invoice(Total)"},
        ],
    )

    repaired = repair_checkpoint_messages(cp)
    tool_msgs = [m for m in repaired if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["tc_1", "tc_2"]
    assert tool_msgs[0]["content"] == "Invoice(Total)"
    assert "未能执行完成" in tool_msgs[1]["content"]
    assert repaired[-1]["role"] == "user"
    assert "[断点续跑]" in repaired[-1]["content"]


def test_execution_loop_saves_and_resumes_from_checkpoint():
    class _SchemaArg(BaseModel):
        table_names: list[str]

    schema_calls: list[list[str]] = []

    def _fake_get_schema(table_names: list[str]) -> str:
        schema_calls.append(table_names)
        return "Track(TrackId, Name)"

    reg = ToolRegistry()
    reg.register("get_schema_tool", "get schema", _SchemaArg, _fake_get_schema)

    def _tc_chunk(idx: int, tc_id: str, fn_name: str, args: str):
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=idx,
                                id=tc_id,
                                function=SimpleNamespace(name=fn_name, arguments=args),
                            )
                        ],
                    )
                )
            ]
        )

    def _text_chunk(text: str):
        return SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=text, tool_calls=None))]
        )

    async def _run():
        # 第一段运行：第 1 轮调用 get_schema_tool，第 2 轮中途被 cancel
        turn_idx = 0

        async def _stream_run1(*args, **kwargs):
            nonlocal turn_idx
            turn_idx += 1
            if turn_idx == 1:
                async def _gen1():
                    yield _tc_chunk(0, "tc_schema", "get_schema_tool", '{"table_names": ["Track"]}')
                return _gen1()

            async def _gen2():
                yield _text_chunk("准备分析...")
                raise asyncio.CancelledError("user stop")

            return _gen2()

        rt = AgentRuntime(client=MagicMock(), model="test-model", tool_registry=reg)
        rt._create_stream_with_retry = AsyncMock(side_effect=_stream_run1)
        ctx_builder = MagicMock()
        ctx_builder.build_messages.return_value = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "统计歌曲数"},
        ]

        loop = QueryExecutionLoop(runtime=rt, context_builder=ctx_builder, max_iterations=6)
        intent = IntentSpec(original_question="统计歌曲数", rewritten_query="统计歌曲数", confirmed=True)

        saved_cp: ExecutionCheckpoint | None = None
        with bind_incoming_checkpoint(None):
            try:
                async for _ in loop.stream_execute(intent):
                    pass
            except asyncio.CancelledError:
                pass
            act = get_checkpoint_action()
            assert act is not None and act[0] == "set"
            saved_cp = ExecutionCheckpoint.model_validate(act[1])

        assert saved_cp is not None
        assert saved_cp.breakpoint_type == BreakpointType.USER_CANCELLED
        assert saved_cp.execution_state.fetched_tables == ["Track"]
        assert saved_cp.execution_state.iteration == 2
        assert len(schema_calls) == 1

        # 第二段恢复：传入 saved_cp，直接续跑并产出答案（不重跑 get_schema_tool）
        async def _stream_run2(messages, tools):
            # 确认恢复的消息现场里已包含上一轮的 get_schema_tool 结果
            assert any(
                m.get("role") == "tool" and "Track(TrackId, Name)" in str(m.get("content"))
                for m in messages
            )

            async def _gen_resume():
                yield _text_chunk("共有 3503 首歌曲。")

            return _gen_resume()

        rt._create_stream_with_retry = AsyncMock(side_effect=_stream_run2)
        outcomes: list[ExecutionOutcome] = []
        with bind_incoming_checkpoint(saved_cp):
            async for _ in loop.stream_execute(
                saved_cp.intent_spec, on_outcome=outcomes.append, resume_checkpoint=saved_cp
            ):
                pass
            act_after = get_checkpoint_action()
            assert act_after is not None and act_after[0] == "clear"

        assert len(schema_calls) == 1  # 未重复调用 get_schema_tool
        assert outcomes[-1].status == ExecutionStatus.SUCCEEDED

    asyncio.run(_run())


def test_base_agent_skips_loop1_when_checkpoint_bound():
    intent = IntentSpec(original_question="统计歌曲数", rewritten_query="统计歌曲数", confirmed=True)
    cp = ExecutionCheckpoint(
        breakpoint_type=BreakpointType.USER_CANCELLED,
        intent_spec=intent,
        execution_state=QueryExecutionState(intent=intent, iteration=2, fetched_tables=["Track"]),
        active_messages=[{"role": "user", "content": "统计歌曲数"}],
    )

    agent = TextToSQLAgent.__new__(TextToSQLAgent)
    agent.settings = SimpleNamespace(enable_intent_router=True)
    agent.intent_router = MagicMock()
    agent.intent_loop = MagicMock()
    agent.intent_loop.resolve = AsyncMock(side_effect=AssertionError("不应调用 Loop 1"))
    agent.runtime = MagicMock()
    agent.context_builder = MagicMock()

    async def _fake_exec_stream(intent, history=None, on_outcome=None, resume_checkpoint=None):
        assert resume_checkpoint is not None
        assert resume_checkpoint.run_id == cp.run_id
        yield json.dumps({"event": "content", "data": "续跑完成"}, ensure_ascii=False)

    agent.execution_loop = MagicMock()
    agent.execution_loop.stream_execute = _fake_exec_stream

    async def _run():
        events = []
        with bind_incoming_checkpoint(cp):
            async for ev in agent.stream_run("继续执行"):
                events.append(json.loads(ev))
        assert any("断点恢复执行" in str(e.get("data")) for e in events if e.get("event") == "thought")
        assert any(e.get("data") == "续跑完成" for e in events if e.get("event") == "content")

    asyncio.run(_run())


def test_chat_endpoint_resume_and_expired_checkpoint(monkeypatch):
    monkeypatch.setattr(chat_router, "acheck_session_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(chat_router, "aensure_session_metadata", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_router, "aload_session_history_for_user", AsyncMock(return_value=[]))
    monkeypatch.setattr(chat_router.message_log_store, "aappend_message", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_router, "aupdate_session_cache_and_touch", AsyncMock(return_value=None))
    monkeypatch.setattr(
        chat_router.session_store, "aacquire_session_lock", AsyncMock(return_value="tok")
    )
    monkeypatch.setattr(
        chat_router.session_store, "arelease_session_lock", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(chat_router.session_store, "aget_result_meta", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_router.session_store, "aget_pending_intent", AsyncMock(return_value=None))
    clear_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(chat_router.session_store, "aclear_checkpoint", clear_mock)

    expired_cp = ExecutionCheckpoint(
        breakpoint_type=BreakpointType.USER_CANCELLED,
        intent_spec=IntentSpec(original_question="原问题：查专辑数量", rewritten_query="查专辑数量", confirmed=True),
        execution_state=QueryExecutionState(
            intent=IntentSpec(original_question="原问题：查专辑数量", rewritten_query="查专辑数量", confirmed=True),
            iteration=1,
        ),
        created_at=time.time() - 7200,  # 超过默认 1800s TTL
    )
    monkeypatch.setattr(
        chat_router.session_store,
        "aget_checkpoint",
        AsyncMock(return_value=expired_cp.model_dump()),
    )

    seen_queries: list[str] = []

    class _FakeAgent:
        async def stream_run(self, user_query: str, history=None):
            seen_queries.append(user_query)
            yield json.dumps({"event": "content", "data": "重查结果"}, ensure_ascii=False)

    monkeypatch.setattr(chat_router, "get_agent", lambda: _FakeAgent())

    class _FakeHttpRequest:
        async def is_disconnected(self) -> bool:
            return False

    async def _run():
        user = SimpleNamespace(id=1, username="__autotest__cp_user", role="admin")
        resp = await chat_router.chat_endpoint(
            request=ChatRequest(message="继续", session_id="__autotest__cp_sess", resume=True),
            http_request=_FakeHttpRequest(),
            current_user=user,
        )
        events = []
        async for raw in resp.body_iterator:
            txt = raw.decode() if isinstance(raw, bytes) else raw
            for line in txt.splitlines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))

        # 已过期：清理旧 checkpoint，并用原问题重新发起查询
        assert clear_mock.await_count >= 1
        assert seen_queries == ["原问题：查专辑数量"]
        assert any("超过有效时效" in str(e.get("data")) for e in events if e.get("event") == "content")

    asyncio.run(_run())

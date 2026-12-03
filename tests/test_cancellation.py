"""人工终止（User Cancellation）全链路单测"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from pydantic import BaseModel

from agent.cancellation import (
    CancellationHandle,
    CancellationRegistry,
    bind_cancellation_handle,
)
from agent.contracts import ExecutionOutcome, ExecutionStatus, IntentSpec
from agent.execution_loop import QueryExecutionLoop
from agent.tool_registry import ToolRegistry
from routers import chat as chat_router
from schemas.api import ChatRequest


def test_cancellation_handle_kills_active_and_late_connections():
    killed: list[int] = []
    handle = CancellationHandle(kill_fn=lambda cid: killed.append(cid) or True)

    handle.register_connection(101)
    handle.register_connection(202)
    res = handle.cancel()

    assert handle.is_cancelled is True
    assert set(res) == {101, 202}
    assert set(killed) == {101, 202}

    # 竞态场景：已取消后才登记的连接也应立即触发 KILL QUERY
    handle.register_connection(303)
    assert 303 in killed


def test_cancellation_registry_ownership_and_cancel():
    async def _run():
        registry = CancellationRegistry()
        killed: list[int] = []
        handle = CancellationHandle(kill_fn=lambda cid: killed.append(cid) or True)
        handle.register_connection(88)

        async def _worker():
            await asyncio.sleep(10)

        task = asyncio.create_task(_worker())
        registry.register("sess-1", user_id=1, task=task, handle=handle)

        assert registry.cancel_session("sess-missing", user_id=1) == "not_found"
        assert registry.cancel_session("sess-1", user_id=2) == "forbidden"
        assert handle.is_cancelled is False

        assert registry.cancel_session("sess-1", user_id=1) == "cancelled"
        assert handle.is_cancelled is True
        assert killed == [88]

        with pytest.raises(asyncio.CancelledError):
            await task
        registry.unregister("sess-1", task)

    asyncio.run(_run())


def test_tool_registry_kills_query_on_cancel_and_timeout():
    async def _run():
        killed: list[int] = []
        handle = CancellationHandle(kill_fn=lambda cid: killed.append(cid) or True)
        handle.register_connection(501)

        class _Arg(BaseModel):
            sql_query: str = "SELECT 1"

        async def _slow_sql(sql_query: str) -> str:
            await asyncio.sleep(5)
            return "ok"

        reg = ToolRegistry()
        reg.register("execute_sql_tool", "run sql", _Arg, _slow_sql)

        with bind_cancellation_handle(handle):
            msg, _, is_err = await reg.execute(
                "execute_sql_tool", '{"sql_query": "SELECT 1"}', timeout_seconds=0.05
            )
            assert is_err is True
            assert "超时" in msg
            assert killed == [501]

            killed.clear()
            handle.unregister_connection(501)
            handle.register_connection(502)
            task = asyncio.create_task(
                reg.execute("execute_sql_tool", '{"sql_query": "SELECT 1"}', timeout_seconds=5.0)
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert killed == [502]

    asyncio.run(_run())


def test_execution_loop_emits_cancelled_outcome():
    async def _run():
        killed: list[int] = []
        handle = CancellationHandle(kill_fn=lambda cid: killed.append(cid) or True)
        handle.register_connection(707)

        async def _fake_stream(*args, **kwargs):
            async def _gen():
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="部分内容", tool_calls=None))]
                )
                handle.cancel()
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="后续内容", tool_calls=None))]
                )

            return _gen()

        from agent.runtime import AgentRuntime

        real_runtime = AgentRuntime(
            client=MagicMock(),
            model="test-model",
            tool_registry=ToolRegistry(),
        )
        real_runtime._create_stream_with_retry = AsyncMock(side_effect=_fake_stream)

        mock_ctx_builder = MagicMock()
        mock_ctx_builder.build_messages.return_value = [{"role": "user", "content": "test"}]

        loop = QueryExecutionLoop(runtime=real_runtime, context_builder=mock_ctx_builder)
        outcomes: list[ExecutionOutcome] = []
        intent = IntentSpec(original_question="test", rewritten_query="test", confirmed=True)

        with bind_cancellation_handle(handle):
            with pytest.raises(asyncio.CancelledError):
                async for _ in loop.stream_execute(intent, on_outcome=outcomes.append):
                    pass

        assert len(outcomes) == 1
        assert outcomes[0].status == ExecutionStatus.CANCELLED
        assert killed == [707]

    asyncio.run(_run())


def test_chat_endpoint_disconnect_persists_partial_and_releases_lock(monkeypatch):
    appended_messages: list[tuple[str, dict]] = []
    lock_released: list[tuple[str, str]] = []
    cached_updates: list[list[dict]] = []

    monkeypatch.setattr(chat_router, "acheck_session_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(chat_router, "aensure_session_metadata", AsyncMock(return_value=None))
    monkeypatch.setattr(
        chat_router, "aload_session_history_for_user", AsyncMock(return_value=[])
    )

    async def _fake_append(sid: str, msg: dict):
        appended_messages.append((sid, msg))

    async def _fake_read(sid: str):
        return [m for _, m in appended_messages]

    async def _fake_update_cache(session_id: str, user_id: int, first_message: str, messages: list[dict]):
        cached_updates.append(messages)

    monkeypatch.setattr(chat_router.message_log_store, "aappend_message", _fake_append)
    monkeypatch.setattr(chat_router.message_log_store, "aread_messages", _fake_read)
    monkeypatch.setattr(chat_router, "aupdate_session_cache_and_touch", _fake_update_cache)
    monkeypatch.setattr(
        chat_router.session_store,
        "aacquire_session_lock",
        AsyncMock(return_value="lock-tok-1"),
    )

    async def _fake_release(sid: str, tok: str):
        lock_released.append((sid, tok))

    monkeypatch.setattr(chat_router.session_store, "arelease_session_lock", _fake_release)
    monkeypatch.setattr(chat_router.session_store, "aget_result_meta", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_router.session_store, "aget_pending_intent", AsyncMock(return_value=None))

    class _FakeAgent:
        async def stream_run(self, user_query: str, history=None):
            yield json.dumps({"event": "content", "data": "正在分析销售数据"}, ensure_ascii=False)
            await asyncio.sleep(0.35)
            yield json.dumps({"event": "content", "data": "这段不该到达"}, ensure_ascii=False)

    monkeypatch.setattr(chat_router, "get_agent", lambda: _FakeAgent())

    disconnect_calls = 0

    class _FakeHttpRequest:
        async def is_disconnected(self) -> bool:
            nonlocal disconnect_calls
            disconnect_calls += 1
            return disconnect_calls >= 2

    async def _run():
        user = SimpleNamespace(id=99, username="__autotest__cancel_user", role="admin")
        resp = await chat_router.chat_endpoint(
            request=ChatRequest(message="查一下销量", session_id="__autotest__cancel_sess"),
            http_request=_FakeHttpRequest(),
            current_user=user,
        )

        events: list[dict] = []
        async for raw in resp.body_iterator:
            text_chunk = raw.decode() if isinstance(raw, bytes) else raw
            for line in text_chunk.splitlines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))

        assert lock_released == [("__autotest__cancel_sess", "lock-tok-1")]
        assert any(
            m.get("role") == "assistant" and "[已停止生成]" in m.get("content", "")
            for _, m in appended_messages
        )
        assert len(cached_updates) == 1

    asyncio.run(_run())


def test_chat_endpoint_shielded_lock_release_under_repeated_cancel(monkeypatch):
    """模拟客户端 abort 断连时外部 Task 被反复 cancel，仍必须释放分布式会话锁。"""
    lock_released: list[tuple[str, str]] = []

    monkeypatch.setattr(chat_router, "acheck_session_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(chat_router, "aensure_session_metadata", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_router, "aload_session_history_for_user", AsyncMock(return_value=[]))
    monkeypatch.setattr(chat_router.message_log_store, "aappend_message", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_router.message_log_store, "aread_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(chat_router, "aupdate_session_cache_and_touch", AsyncMock(return_value=None))
    monkeypatch.setattr(
        chat_router.session_store,
        "aacquire_session_lock",
        AsyncMock(return_value="lock-tok-shield"),
    )

    async def _slow_release(sid: str, tok: str):
        await asyncio.sleep(0.05)
        lock_released.append((sid, tok))

    monkeypatch.setattr(chat_router.session_store, "arelease_session_lock", _slow_release)
    monkeypatch.setattr(chat_router.session_store, "aget_result_meta", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_router.session_store, "aget_pending_intent", AsyncMock(return_value=None))

    class _FakeAgent:
        async def stream_run(self, user_query: str, history=None):
            yield json.dumps({"event": "content", "data": "正在查数"}, ensure_ascii=False)
            await asyncio.sleep(5)

    monkeypatch.setattr(chat_router, "get_agent", lambda: _FakeAgent())

    class _ConnectedHttpRequest:
        async def is_disconnected(self) -> bool:
            return False

    async def _run():
        user = SimpleNamespace(id=99, username="__autotest__shield_user", role="admin")
        resp = await chat_router.chat_endpoint(
            request=ChatRequest(message="查一下销量", session_id="__autotest__shield_sess"),
            http_request=_ConnectedHttpRequest(),
            current_user=user,
        )

        async def _consume():
            async for _ in resp.body_iterator:
                pass

        task = asyncio.create_task(_consume())
        await asyncio.sleep(0.05)
        # 连续两次外部 cancel（模拟应用层 cancel + Starlette 断连 cancel 并发）
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert lock_released == [("__autotest__shield_sess", "lock-tok-shield")]

    asyncio.run(_run())


def test_cancel_chat_endpoint_ownership_and_idle(monkeypatch):
    async def _fake_ownership(sid: str, uid: int):
        if uid != 1:
            raise chat_router.SessionOwnershipError("forbidden")

    monkeypatch.setattr(chat_router, "acheck_session_ownership", _fake_ownership)

    async def _run():
        user_other = SimpleNamespace(id=2, username="__autotest__other", role="user")
        with pytest.raises(HTTPException) as exc_info:
            await chat_router.cancel_chat_endpoint("sess-x", current_user=user_other)
        assert exc_info.value.status_code == 403

        user_owner = SimpleNamespace(id=1, username="__autotest__owner", role="user")
        res = await chat_router.cancel_chat_endpoint("sess-x", current_user=user_owner)
        assert res == {"status": "idle", "session_id": "sess-x"}

    asyncio.run(_run())

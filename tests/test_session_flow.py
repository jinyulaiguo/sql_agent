"""Layer 1: 有状态用户/会话持久化与自动清理闭环测试"""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from api_server import app
from db.engine import SessionLocal
from db.message_log_store import message_log_store
from db.models import ChatMessage, ChatSession, User
from db.session_store import session_store
from services.session_service import (
    SessionOwnershipError,
    aload_session_history_for_user,
    apersist_session_messages,
    get_cached_history,
    load_session_history_for_user,
    persist_session_messages,
)
from tests.test_cleanup import (
    make_test_session_id,
    make_test_title,
    make_test_username,
    new_run_id,
)


def test_user_and_session_persistence_with_cleanup(autotest_tracker: dict[str, list[str]]) -> None:
    """
    验证注册 -> 登录 -> 会话持久化（Redis + MySQL）-> 查询详情 -> 自动清理全链路闭环。
    """
    run_id = new_run_id()
    username = make_test_username(run_id)
    session_id = make_test_session_id(run_id, 1)
    autotest_tracker["usernames"].append(username)
    autotest_tracker["session_ids"].append(session_id)

    client = TestClient(app)

    # 1. 注册测试账号
    reg_resp = client.post("/api/v1/auth/register", json={"username": username, "password": "TestPass123!"})
    assert reg_resp.status_code == 201, reg_resp.text

    # 2. 登录获取 Token
    login_resp = client.post("/api/v1/auth/login", json={"username": username, "password": "TestPass123!"})
    assert login_resp.status_code == 200, login_resp.text
    token = login_resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 3. 写入带测试标记的会话消息（Redis + MySQL）
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).first()
        assert user is not None
        user_id = user.id
    finally:
        db.close()

    mock_messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "查询所有流派"},
        {"role": "assistant", "content": make_test_title("共有 25 种流派")},
    ]
    persist_session_messages(
        session_id=session_id,
        user_id=user_id,
        first_message=make_test_title("查询所有流派"),
        messages=mock_messages,
    )

    # 4. 验证 Redis 缓存与 API 查询接口
    cached = get_cached_history(session_id)
    assert cached is not None
    assert any(m["role"] == "user" for m in cached)

    sessions_resp = client.get("/api/v1/sessions", headers=headers)
    assert sessions_resp.status_code == 200
    assert any(s["id"] == session_id for s in sessions_resp.json())

    detail_resp = client.get(f"/api/v1/sessions/{session_id}", headers=headers)
    assert detail_resp.status_code == 200
    assert len(detail_resp.json()["messages"]) == 2
    assert message_log_store.exists(session_id)


def test_autotest_tracker_leaves_zero_residue() -> None:
    """验证 autotest_tracker 退出后 MySQL 与 Redis 均无本次测试数据残留。"""
    run_id = new_run_id()
    username = make_test_username(run_id, "clean")
    session_id = make_test_session_id(run_id, "c1")

    from tests.test_cleanup import cleanup_specific_entities

    client = TestClient(app)
    reg_resp = client.post("/api/v1/auth/register", json={"username": username, "password": "TestPass123!"})
    assert reg_resp.status_code == 201

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).first()
        assert user is not None
        user_id = user.id
    finally:
        db.close()

    persist_session_messages(
        session_id=session_id,
        user_id=user_id,
        first_message=make_test_title("清理验证"),
        messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}],
    )

    stats = cleanup_specific_entities(session_ids=[session_id], usernames=[username])
    assert stats["mysql_users"] == 1
    assert stats["mysql_sessions"] == 1
    assert stats["jsonl_files"] == 1
    assert not message_log_store.exists(session_id)
    assert session_store.client.get(f"session:{session_id}") is None


def test_chat_cross_user_session_forbidden_and_mysql_fallback(
    autotest_tracker: dict[str, list[str]],
) -> None:
    """验证跨用户访问他人 session_id 返回 403，且 Redis 失效时可从 MySQL 回填历史。"""
    run_id = new_run_id()
    user_a = make_test_username(run_id, "ua")
    user_b = make_test_username(run_id, "ub")
    session_id = make_test_session_id(run_id, "own")
    autotest_tracker["usernames"].extend([user_a, user_b])
    autotest_tracker["session_ids"].append(session_id)

    client = TestClient(app)
    assert client.post("/api/v1/auth/register", json={"username": user_a, "password": "TestPass123!"}).status_code == 201
    assert client.post("/api/v1/auth/register", json={"username": user_b, "password": "TestPass123!"}).status_code == 201

    token_b = client.post("/api/v1/auth/login", json={"username": user_b, "password": "TestPass123!"}).json()["access_token"]

    db = SessionLocal()
    try:
        ua_id = db.query(User).filter(User.username == user_a).first().id
    finally:
        db.close()

    persist_session_messages(
        session_id=session_id,
        user_id=ua_id,
        first_message=make_test_title("归属测试"),
        messages=[{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}],
    )

    # 1. User B 尝试携带 User A 的 session_id 请求 /api/chat -> 必须 403
    resp = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token_b}"},
        json={"message": "继续追问", "session_id": session_id},
    )
    assert resp.status_code == 403

    # 2. 清空 Redis 缓存后，User A 加载历史应自动从 MySQL 回填
    session_store.client.delete(f"session:{session_id}")
    assert get_cached_history(session_id) is None
    restored = load_session_history_for_user(session_id, ua_id)
    assert restored == [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}]
    assert get_cached_history(session_id) is not None


def test_async_redis_and_session_service_roundtrip(autotest_tracker: dict[str, list[str]]) -> None:
    """验证原生异步 Redis 读写及 aload/apersist 异步会话服务闭环。"""
    run_id = new_run_id()
    username = make_test_username(run_id, "async")
    session_id = make_test_session_id(run_id, "a1")
    autotest_tracker["usernames"].append(username)
    autotest_tracker["session_ids"].append(session_id)

    client = TestClient(app)
    assert client.post("/api/v1/auth/register", json={"username": username, "password": "TestPass123!"}).status_code == 201

    db = SessionLocal()
    try:
        user_id = db.query(User).filter(User.username == username).first().id
    finally:
        db.close()

    async def _run() -> None:
        try:
            await apersist_session_messages(
                session_id=session_id,
                user_id=user_id,
                first_message=make_test_title("异步持久化"),
                messages=[{"role": "user", "content": "async q"}, {"role": "assistant", "content": "async a"}],
            )
            cached = await session_store.aget_history(session_id)
            assert cached == [{"role": "user", "content": "async q"}, {"role": "assistant", "content": "async a"}]

            # 清空 Redis 后验证异步回源 MySQL
            await session_store.adelete_session(session_id)
            assert await session_store.aget_history(session_id) is None
            restored = await aload_session_history_for_user(session_id, user_id)
            assert restored == [{"role": "user", "content": "async q"}, {"role": "assistant", "content": "async a"}]

            with pytest.raises(SessionOwnershipError):
                await aload_session_history_for_user(session_id, user_id + 999999)
        finally:
            await session_store.aclose()

    asyncio.run(_run())


def test_slow_sync_db_does_not_block_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证同步 MySQL 慢查询卸载到 AnyIO 线程池后，不会阻塞同一事件循环内的异步协程。"""
    import services.session_service as session_svc

    def _slow_check(session_id: str, user_id: int) -> bool:
        time.sleep(0.25)
        return False

    monkeypatch.setattr(session_svc, "_check_session_ownership_sync", _slow_check)

    async def _run() -> float:
        try:
            async def _heartbeat() -> float:
                t0 = time.perf_counter()
                await asyncio.sleep(0.01)
                return time.perf_counter() - t0

            slow_task = asyncio.create_task(aload_session_history_for_user("nonexistent-sync-test", 1))
            await asyncio.sleep(0.02)
            hb_elapsed = await _heartbeat()
            res = await slow_task
            assert res is None
            return hb_elapsed
        finally:
            await session_store.aclose()

    heartbeat_latency = asyncio.run(_run())
    assert heartbeat_latency < 0.15, f"事件循环疑似被同步 DB 阻塞，心跳耗时 {heartbeat_latency:.3f}s"


def test_chat_realtime_jsonl_append_survives_mid_stream_error(
    autotest_tracker: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 /api/chat 实时增量追加 JSONL：即使中途流式异常中断，已产生轨迹与输入仍完整落盘。"""
    import json
    import routers.chat as chat_router

    run_id = new_run_id()
    username = make_test_username(run_id, "rt")
    session_id = make_test_session_id(run_id, "rt1")
    autotest_tracker["usernames"].append(username)
    autotest_tracker["session_ids"].append(session_id)

    client = TestClient(app)
    assert client.post("/api/v1/auth/register", json={"username": username, "password": "TestPass123!"}).status_code == 201
    token = client.post("/api/v1/auth/login", json={"username": username, "password": "TestPass123!"}).json()["access_token"]

    async def _failing_stream_run(user_query: str, history=None):
        yield json.dumps(
            {
                "event": "message_append",
                "data": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "list_tables_tool", "arguments": "{}"}}],
                },
            },
            ensure_ascii=False,
        )
        yield json.dumps(
            {
                "event": "message_append",
                "data": {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "name": "list_tables_tool",
                    "content": "['Album', 'Artist']",
                },
            },
            ensure_ascii=False,
        )
        raise RuntimeError("模拟中途 LLM 流断开")

    monkeypatch.setattr(chat_router.get_agent(), "stream_run", _failing_stream_run)

    resp = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token}"},
        json={"message": make_test_title("中途断开测试"), "session_id": session_id},
    )
    assert resp.status_code == 200
    assert "系统内部错误" in resp.text

    # 验证虽然流中途异常退出，用户输入与 tool_calls/tool 轨迹均已实时追加落盘
    logged = message_log_store.read_messages(session_id)
    assert [m["role"] for m in logged] == ["user", "assistant", "tool"]
    assert logged[1]["tool_calls"][0]["id"] == "call_1"
    assert logged[2]["name"] == "list_tables_tool"


def test_redis_distributed_lock_mutex_and_lua_owner_check() -> None:
    """验证 Redis 分布式锁非阻塞互斥及 Lua token 原子释放校验。"""
    run_id = new_run_id()
    session_id = make_test_session_id(run_id, "lk")

    async def _run() -> None:
        try:
            tok1 = await session_store.aacquire_session_lock(session_id, ttl_seconds=10)
            assert tok1 is not None

            # 同会话未释放前再次抢锁必须返回 None
            tok2 = await session_store.aacquire_session_lock(session_id, ttl_seconds=10)
            assert tok2 is None

            # 错误 token 不得误删他人锁
            assert await session_store.arelease_session_lock(session_id, "wrong-token") is False
            assert await session_store.aacquire_session_lock(session_id, ttl_seconds=10) is None

            # 正确 token 释放后可重新获取
            assert await session_store.arelease_session_lock(session_id, tok1) is True
            tok3 = await session_store.aacquire_session_lock(session_id, ttl_seconds=10)
            assert tok3 is not None
            assert await session_store.arelease_session_lock(session_id, tok3) is True
        finally:
            await session_store.aclose()

    asyncio.run(_run())


def test_chat_rejects_concurrent_request_when_session_locked(
    autotest_tracker: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证上一条请求未处理完成时，同 session_id 再次发送 /api/chat 直接返回 409；完成后可继续发送。"""
    import json
    import httpx
    import routers.chat as chat_router

    run_id = new_run_id()
    username = make_test_username(run_id, "lkc")
    session_id = make_test_session_id(run_id, "lkc1")
    autotest_tracker["usernames"].append(username)
    autotest_tracker["session_ids"].append(session_id)

    client = TestClient(app)
    assert client.post("/api/v1/auth/register", json={"username": username, "password": "TestPass123!"}).status_code == 201
    token = client.post("/api/v1/auth/login", json={"username": username, "password": "TestPass123!"}).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    started_event = asyncio.Event()
    release_event = asyncio.Event()

    async def _controlled_stream_run(user_query: str, history=None):
        started_event.set()
        await release_event.wait()
        yield json.dumps({"event": "content", "data": "done"}, ensure_ascii=False)
        yield json.dumps(
            {
                "event": "final_messages",
                "data": [{"role": "user", "content": user_query}, {"role": "assistant", "content": "done"}],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(chat_router.get_agent(), "stream_run", _controlled_stream_run)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                req1_task = asyncio.create_task(
                    ac.post(
                        "/api/chat",
                        headers=headers,
                        json={"message": make_test_title("第一条"), "session_id": session_id},
                    )
                )
                await asyncio.wait_for(started_event.wait(), timeout=2.0)

                # 第一条仍在流式处理中，第二条同 session_id 必须直接被拦截返回 409
                resp2 = await ac.post(
                    "/api/chat",
                    headers=headers,
                    json={"message": make_test_title("连发第二条"), "session_id": session_id},
                )
                assert resp2.status_code == 409
                assert "尚未处理完成" in resp2.json()["detail"]

                # 放行第一条结束并释放锁
                release_event.set()
                resp1 = await req1_task
                assert resp1.status_code == 200

                # 第一条完成后，第三条应正常通过
                resp3 = await ac.post(
                    "/api/chat",
                    headers=headers,
                    json={"message": make_test_title("完成后第三条"), "session_id": session_id},
                )
                assert resp3.status_code == 200
        finally:
            await session_store.aclose()

    asyncio.run(_run())

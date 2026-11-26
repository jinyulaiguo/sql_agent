"""Layer 1: 有状态用户/会话持久化与自动清理闭环测试"""

import pytest
from fastapi.testclient import TestClient

from api_server import app
from db.engine import SessionLocal
from db.models import ChatMessage, ChatSession, User
from db.session_store import session_store
from services.session_service import get_cached_history, persist_session_messages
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
    assert len(detail_resp.json()["messages"]) == 3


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
    assert stats["mysql_messages"] == 2
    assert session_store.client.get(f"session:{session_id}") is None

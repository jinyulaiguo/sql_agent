"""会话服务模块

负责协调 Redis 会话缓存与 MySQL 会话历史的读取与持久化。
"""

import threading
from datetime import datetime

import anyio
from loguru import logger
from sqlalchemy.orm import Session

from db.engine import SessionLocal
from db.models import ChatMessage, ChatSession
from db.session_store import session_store


class SessionOwnershipError(PermissionError):
    """会话归属越权异常。"""


_session_locks_guard = threading.Lock()
_session_locks: dict[str, threading.Lock] = {}


def _get_session_lock(session_id: str) -> threading.Lock:
    with _session_locks_guard:
        if session_id not in _session_locks:
            _session_locks[session_id] = threading.Lock()
        return _session_locks[session_id]


def list_user_sessions(db: Session, user_id: int) -> list[dict]:
    """获取指定用户的会话列表（按更新时间倒序）。"""
    sessions = (
        db.query(ChatSession)
        .filter(ChatSession.user_id == user_id)
        .order_by(ChatSession.updated_at.desc())
        .all()
    )
    return [
        {"id": s.id, "title": s.title or "新会话", "updated_at": s.updated_at}
        for s in sessions
    ]


def get_user_session_detail(db: Session, session_id: str, user_id: int) -> dict | None:
    """获取指定用户的会话详情及完整历史消息；不存在或无权限时返回 None。"""
    session = (
        db.query(ChatSession)
        .filter(ChatSession.id == session_id, ChatSession.user_id == user_id)
        .first()
    )
    if not session:
        return None

    messages = (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.asc())
        .all()
    )
    return {
        "id": session.id,
        "title": session.title,
        "messages": [
            {"role": m.role, "content": m.content, "created_at": m.created_at}
            for m in messages
        ],
    }


def get_cached_history(session_id: str) -> list[dict] | None:
    """从 Redis 读取缓存的会话历史。"""
    return session_store.get_history(session_id)


def _check_session_ownership_sync(session_id: str, user_id: int) -> bool:
    """校验会话归属权；存在且属于他人则抛 SessionOwnershipError，返回会话是否存在。"""
    with SessionLocal() as db:
        session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
        if session and session.user_id != user_id:
            raise SessionOwnershipError(f"用户 [{user_id}] 无权访问会话 [{session_id}]")
        return session is not None


def _load_mysql_history_sync(session_id: str) -> list[dict]:
    """从 MySQL 回源加载指定会话的 user/assistant 历史消息。"""
    with SessionLocal() as db:
        rows = (
            db.query(ChatMessage)
            .filter(
                ChatMessage.session_id == session_id,
                ChatMessage.role.in_(["user", "assistant"]),
            )
            .order_by(ChatMessage.created_at.asc())
            .all()
        )
        return [{"role": r.role, "content": r.content} for r in rows]


def _persist_mysql_messages_sync(
    session_id: str,
    user_id: int,
    first_message: str,
    messages: list[dict],
) -> None:
    """加锁同步持久化会话与消息至 MySQL。"""
    lock = _get_session_lock(session_id)
    with lock:
        with SessionLocal() as db:
            session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
            if not session:
                title = (
                    first_message[:20] + "..."
                    if len(first_message) > 20
                    else first_message
                )
                session = ChatSession(id=session_id, user_id=user_id, title=title)
                db.add(session)
            else:
                session.updated_at = datetime.now()

            db.query(ChatMessage).filter(ChatMessage.session_id == session_id).delete()
            for m in messages:
                db.add(
                    ChatMessage(
                        session_id=session_id,
                        role=m["role"],
                        content=m.get("content") or "",
                    )
                )
            db.commit()
        logger.info("对话历史已同步至 MySQL")


def load_session_history_for_user(session_id: str, user_id: int) -> list[dict] | None:
    """
    校验会话归属权并加载历史消息（Redis 优先，未命中则回退 MySQL）。
    若会话存在但不属于当前用户，抛出 SessionOwnershipError。
    """
    session_exists = _check_session_ownership_sync(session_id, user_id)

    cached = get_cached_history(session_id)
    if cached:
        return cached

    if not session_exists:
        return None

    history = _load_mysql_history_sync(session_id)
    if history:
        session_store.save_history(session_id, history)
    return history or None


async def aload_session_history_for_user(session_id: str, user_id: int) -> list[dict] | None:
    """
    异步校验会话归属权并加载历史消息（Redis 原生异步优先，MySQL 回源卸载至 AnyIO 线程池）。
    若会话存在但不属于当前用户，抛出 SessionOwnershipError。
    """
    session_exists = await anyio.to_thread.run_sync(
        _check_session_ownership_sync, session_id, user_id
    )

    cached = await session_store.aget_history(session_id)
    if cached:
        return cached

    if not session_exists:
        return None

    history = await anyio.to_thread.run_sync(_load_mysql_history_sync, session_id)
    if history:
        await session_store.asave_history(session_id, history)
    return history or None


def persist_session_messages(
    session_id: str,
    user_id: int,
    first_message: str,
    messages: list[dict],
) -> None:
    """将完整会话上下文加锁同步持久化至 Redis 和 MySQL。"""
    try:
        session_store.save_history(session_id, messages)
        logger.info("对话历史已保存到 Redis")
        _persist_mysql_messages_sync(session_id, user_id, first_message, messages)
    except Exception as e:
        logger.error(f"持久化历史记录失败: {e}")


async def apersist_session_messages(
    session_id: str,
    user_id: int,
    first_message: str,
    messages: list[dict],
) -> None:
    """异步持久化会话历史至 Redis，并将 MySQL 加锁写库卸载至 AnyIO 线程池。"""
    try:
        await session_store.asave_history(session_id, messages)
        logger.info("对话历史已异步保存到 Redis")
        await anyio.to_thread.run_sync(
            _persist_mysql_messages_sync, session_id, user_id, first_message, messages
        )
    except Exception as e:
        logger.error(f"异步持久化历史记录失败: {e}")

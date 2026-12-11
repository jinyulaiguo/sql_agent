"""会话服务模块

负责协调 Redis 会话缓存与 MySQL 会话历史的读取与持久化。
"""

import threading
from datetime import datetime
from weakref import WeakValueDictionary

import anyio
from loguru import logger
from sqlalchemy.orm import Session

from db.engine import SessionLocal
from db.message_log_store import message_log_store
from db.models import ChatMessage, ChatSession
from db.session_store import session_store


class SessionOwnershipError(PermissionError):
    """会话归属越权异常。"""


_session_locks_guard = threading.Lock()
_session_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()


def _get_session_lock(session_id: str) -> threading.Lock:
    with _session_locks_guard:
        lock = _session_locks.get(session_id)
        if lock is None:
            lock = threading.Lock()
            _session_locks[session_id] = lock
        return lock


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
    """获取指定用户的会话详情及完整历史消息（优先读取磁盘 JSONL，兼容回源 MySQL 旧表）。"""
    session = (
        db.query(ChatSession)
        .filter(ChatSession.id == session_id, ChatSession.user_id == user_id)
        .first()
    )
    if not session:
        return None

    disk_msgs = message_log_store.read_messages(session_id, roles={"user", "assistant"})
    if disk_msgs:
        return {
            "id": session.id,
            "title": session.title,
            "messages": [
                {
                    "role": m["role"],
                    "content": m.get("content", ""),
                    "created_at": m.get("ts"),
                    **({"charts": m["charts"]} if m.get("charts") else {}),
                    **({"csv_exports": m["csv_exports"]} if m.get("csv_exports") else {}),
                    **({"next_actions": m["next_actions"]} if m.get("next_actions") else {}),
                }
                for m in disk_msgs
                if m.get("content") or m.get("charts") or m.get("csv_exports")
            ],
        }

    # 兼容历史遗留数据：磁盘日志不存在时回退读取 MySQL 旧表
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


async def acheck_session_ownership(session_id: str, user_id: int) -> bool:
    """异步校验会话归属权；存在且属于他人则抛 SessionOwnershipError。"""
    return await anyio.to_thread.run_sync(_check_session_ownership_sync, session_id, user_id)


def _load_disk_or_legacy_history_sync(session_id: str) -> list[dict]:
    """从磁盘 JSONL 加载 user/assistant 历史消息；若文件不存在则兼容回源 MySQL 旧表。"""
    disk_msgs = message_log_store.read_messages(session_id, roles={"user", "assistant"})
    if disk_msgs:
        return [
            {"role": m["role"], "content": m["content"]}
            for m in disk_msgs
            if m.get("content")
        ]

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


def _ensure_session_metadata_sync(
    session_id: str,
    user_id: int,
    first_message: str,
) -> None:
    """在 MySQL 中创建或更新 ChatSession 元数据索引（仅存归属、标题与更新时间）。"""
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
            db.commit()


async def aensure_session_metadata(
    session_id: str,
    user_id: int,
    first_message: str,
) -> None:
    """异步卸载到 AnyIO 线程池确保 MySQL ChatSession 元数据存在。"""
    await anyio.to_thread.run_sync(
        _ensure_session_metadata_sync, session_id, user_id, first_message
    )


async def aupdate_session_cache_and_touch(
    session_id: str,
    user_id: int,
    first_message: str,
    messages: list[dict],
) -> None:
    """流式对话结束后异步刷新 Redis 短期工作记忆并更新 MySQL 会话时间戳。"""
    try:
        await session_store.asave_history(session_id, messages)
        await aensure_session_metadata(session_id, user_id, first_message)
    except Exception as e:
        logger.error(f"刷新会话缓存与时间戳失败 [{session_id}]: {e}")


def load_session_history_for_user(session_id: str, user_id: int) -> list[dict] | None:
    """
    校验会话归属权并加载历史消息（Redis 优先，未命中则回源磁盘 JSONL）。
    若会话存在但不属于当前用户，抛出 SessionOwnershipError。
    """
    session_exists = _check_session_ownership_sync(session_id, user_id)

    cached = get_cached_history(session_id)
    if cached:
        return cached

    if not session_exists:
        return None

    history = _load_disk_or_legacy_history_sync(session_id)
    if history:
        session_store.save_history(session_id, history)
    return history or None


async def aload_session_history_for_user(session_id: str, user_id: int) -> list[dict] | None:
    """
    异步校验会话归属权并加载历史消息（Redis 原生异步优先，未命中回源磁盘 JSONL）。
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

    history = await anyio.to_thread.run_sync(_load_disk_or_legacy_history_sync, session_id)
    if history:
        await session_store.asave_history(session_id, history)
    return history or None


def persist_session_messages(
    session_id: str,
    user_id: int,
    first_message: str,
    messages: list[dict],
) -> None:
    """将完整会话上下文同步持久化至 Redis、MySQL 元数据表与磁盘 JSONL（不写 MySQL chat_messages）。"""
    try:
        session_store.save_history(session_id, messages)
        _ensure_session_metadata_sync(session_id, user_id, first_message)
        message_log_store.append_messages(session_id, messages)
        logger.info("对话历史已同步至 Redis 与磁盘 JSONL")
    except Exception as e:
        logger.error(f"持久化历史记录失败: {e}")


async def apersist_session_messages(
    session_id: str,
    user_id: int,
    first_message: str,
    messages: list[dict],
) -> None:
    """异步持久化会话历史至 Redis、MySQL 元数据表与磁盘 JSONL。"""
    try:
        await session_store.asave_history(session_id, messages)
        await aensure_session_metadata(session_id, user_id, first_message)
        await message_log_store.aappend_messages(session_id, messages)
        logger.info("对话历史已异步保存至 Redis 与磁盘 JSONL")
    except Exception as e:
        logger.error(f"异步持久化历史记录失败: {e}")

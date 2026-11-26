"""会话服务模块

负责协调 Redis 会话缓存与 MySQL 会话历史的读取与持久化。
"""

from datetime import datetime
from loguru import logger
from sqlalchemy.orm import Session

from db.engine import SessionLocal
from db.models import ChatMessage, ChatSession
from db.session_store import session_store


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


def persist_session_messages(
    session_id: str,
    user_id: int,
    first_message: str,
    messages: list[dict],
) -> None:
    """将完整会话上下文同步持久化至 Redis 和 MySQL。"""
    try:
        session_store.save_history(session_id, messages)
        logger.info("对话历史已保存到 Redis")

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
    except Exception as e:
        logger.error(f"持久化历史记录失败: {e}")

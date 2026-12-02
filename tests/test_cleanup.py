"""自动化测试数据隔离标记与双保险清理工具

严格适配 db/models.py 的字段长度限制：
- User.username: String(50) -> 前缀 '__autotest__'
- ChatSession.id: String(36) -> 前缀 'at-'
- ChatSession.title: String(255) -> 前缀 '[AUTOTEST]'
"""

import uuid
from loguru import logger
from sqlalchemy import or_

from db.engine import SessionLocal
from db.message_log_store import message_log_store
from db.models import ChatMessage, ChatSession, RolePermission, User
from db.session_store import session_store

TEST_USER_PREFIX = "__autotest__"
TEST_ROLE_PREFIX = "__autotest_role_"
TEST_SESSION_PREFIX = "at-"
TEST_TITLE_PREFIX = "[AUTOTEST]"


def new_run_id() -> str:
    """生成 8 位短运行 ID，确保拼接后不超出数据库字段长度限制。"""
    return uuid.uuid4().hex[:8]


def make_test_username(run_id: str, suffix: str = "") -> str:
    """构造测试用户名（长度 <= 50）。"""
    raw = f"{TEST_USER_PREFIX}{run_id}"
    if suffix:
        raw = f"{raw}_{suffix}"
    return raw[:50]


def make_test_role_name(run_id: str, suffix: str = "") -> str:
    """构造测试角色名（长度 <= 50，适配 RolePermission.role / User.role）。"""
    raw = f"{TEST_ROLE_PREFIX}{run_id}"
    if suffix:
        raw = f"{raw}_{suffix}"
    return raw[:50]


def make_test_session_id(run_id: str, case_key: str | int = "0") -> str:
    """构造测试会话 ID（长度 <= 36，适配 ChatSession.id String(36)）。"""
    raw = f"{TEST_SESSION_PREFIX}{run_id}-{case_key}"
    return raw[:36]


def make_test_title(label: str) -> str:
    """构造带测试标记的会话标题。"""
    return f"{TEST_TITLE_PREFIX} {label}"[:255]


def cleanup_redis_keys(patterns: list[str] | None = None) -> int:
    """按前缀模式扫描并清理 Redis 中的测试会话缓存。"""
    target_patterns = patterns or [
        f"session:{TEST_SESSION_PREFIX}*",
        f"session:{TEST_USER_PREFIX}*",
    ]
    deleted = 0
    try:
        for pattern in target_patterns:
            keys = list(session_store.client.scan_iter(match=pattern, count=200))
            if keys:
                deleted += int(session_store.client.delete(*keys))
    except Exception as e:
        logger.warning(f"清理 Redis 测试缓存时发生异常: {e}")
    return deleted


def cleanup_specific_entities(
    session_ids: list[str] | None = None,
    usernames: list[str] | None = None,
    role_names: list[str] | None = None,
    role_permission_ids: list[int] | None = None,
) -> dict[str, int]:
    """精准清理单次测试记录的会话、测试用户与临时角色权限（按外键顺序删除）。"""
    sids = [s for s in (session_ids or []) if s]
    unames = [u for u in (usernames or []) if u]
    rnames = [r for r in (role_names or []) if r]
    rids = [rid for rid in (role_permission_ids or []) if rid is not None]
    stats = {
        "mysql_messages": 0,
        "mysql_sessions": 0,
        "mysql_users": 0,
        "mysql_role_permissions": 0,
        "redis_keys": 0,
        "jsonl_files": 0,
    }

    if sids:
        for sid in sids:
            try:
                stats["redis_keys"] += int(session_store.client.delete(f"session:{sid}"))
            except Exception as e:
                logger.warning(f"删除 Redis 会话缓存失败 [{sid}]: {e}")
            try:
                if message_log_store.delete_session_log(sid):
                    stats["jsonl_files"] += 1
            except Exception as e:
                logger.warning(f"删除磁盘会话日志失败 [{sid}]: {e}")

    db = SessionLocal()
    try:
        if unames:
            user_ids = [
                u.id for u in db.query(User.id).filter(User.username.in_(unames)).all()
            ]
            if user_ids:
                user_sids = [
                    s.id
                    for s in db.query(ChatSession.id)
                    .filter(ChatSession.user_id.in_(user_ids))
                    .all()
                ]
                sids = list(set(sids) | set(user_sids))

        if sids:
            stats["mysql_messages"] = (
                db.query(ChatMessage)
                .filter(ChatMessage.session_id.in_(sids))
                .delete(synchronize_session=False)
            )
            stats["mysql_sessions"] = (
                db.query(ChatSession)
                .filter(ChatSession.id.in_(sids))
                .delete(synchronize_session=False)
            )

        if unames:
            stats["mysql_users"] = (
                db.query(User)
                .filter(User.username.in_(unames))
                .delete(synchronize_session=False)
            )

        if rids or rnames:
            perm_filters = []
            if rids:
                perm_filters.append(RolePermission.id.in_(rids))
            if rnames:
                perm_filters.append(RolePermission.role.in_(rnames))
            stats["mysql_role_permissions"] = (
                db.query(RolePermission)
                .filter(or_(*perm_filters))
                .delete(synchronize_session=False)
            )

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"精准清理测试数据失败: {e}")
        raise
    finally:
        db.close()

    if message_log_store.base_dir.exists():
        for path in message_log_store.base_dir.glob(f"{TEST_SESSION_PREFIX}*.jsonl"):
            try:
                path.unlink()
                stats["jsonl_files"] += 1
            except Exception as e:
                logger.warning(f"兜底删除磁盘测试日志失败 [{path}]: {e}")

    return stats


def cleanup_autotest_data() -> dict[str, int]:
    """
    兜底清扫所有带自动化测试标记的数据（MySQL + Redis）。
    用于测试启动前防残留清扫、异常中断恢复或 --cleanup-only 手动执行。
    """
    stats = {
        "mysql_messages": 0,
        "mysql_sessions": 0,
        "mysql_users": 0,
        "mysql_role_permissions": 0,
        "redis_keys": 0,
        "jsonl_files": 0,
    }
    stats["redis_keys"] = cleanup_redis_keys()

    db = SessionLocal()
    try:
        test_user_ids = [
            u.id
            for u in db.query(User.id)
            .filter(User.username.like(f"{TEST_USER_PREFIX}%"))
            .all()
        ]

        session_filters = [
            ChatSession.id.like(f"{TEST_SESSION_PREFIX}%"),
            ChatSession.title.like(f"{TEST_TITLE_PREFIX}%"),
        ]
        if test_user_ids:
            session_filters.append(ChatSession.user_id.in_(test_user_ids))

        test_session_ids = [
            s.id for s in db.query(ChatSession.id).filter(or_(*session_filters)).all()
        ]

        if test_session_ids:
            for sid in test_session_ids:
                if message_log_store.delete_session_log(sid):
                    stats["jsonl_files"] += 1
            stats["mysql_messages"] = (
                db.query(ChatMessage)
                .filter(ChatMessage.session_id.in_(test_session_ids))
                .delete(synchronize_session=False)
            )
            stats["mysql_sessions"] = (
                db.query(ChatSession)
                .filter(ChatSession.id.in_(test_session_ids))
                .delete(synchronize_session=False)
            )

        if test_user_ids:
            stats["mysql_users"] = (
                db.query(User)
                .filter(User.id.in_(test_user_ids))
                .delete(synchronize_session=False)
            )

        stats["mysql_role_permissions"] = (
            db.query(RolePermission)
            .filter(RolePermission.role.like(f"{TEST_ROLE_PREFIX}%"))
            .delete(synchronize_session=False)
        )

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"兜底清理自动化测试数据失败: {e}")
        raise
    finally:
        db.close()

    if message_log_store.base_dir.exists():
        for path in message_log_store.base_dir.glob(f"{TEST_SESSION_PREFIX}*.jsonl"):
            try:
                path.unlink()
                stats["jsonl_files"] += 1
            except Exception as e:
                logger.warning(f"兜底删除磁盘测试日志失败 [{path}]: {e}")

    return stats

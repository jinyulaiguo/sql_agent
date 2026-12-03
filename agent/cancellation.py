"""人工终止（User Cancellation）信号管理与 MySQL KILL QUERY 联动模块

提供：
1. CancellationHandle：单次请求级的取消状态与活跃 MySQL CONNECTION_ID 登记；
2. ContextVar 绑定工具：在异步任务与 anyio.to_thread 工作线程之间安全透传取消上下文；
3. CancellationRegistry：按 session_id 追踪运行中的请求 Task，支持显式 Cancel 接口按用户校验后触发取消；
4. kill_mysql_query：通过独立短连接执行 KILL QUERY，中断正在执行的慢 SQL。
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import threading
from typing import Callable, Iterator, Literal

from loguru import logger
from sqlalchemy import text


def kill_mysql_query(conn_id: int) -> bool:
    """使用独立短连接向 MySQL 发送 KILL QUERY，安全中断慢查询。"""
    try:
        cid = int(conn_id)
    except (TypeError, ValueError):
        return False

    if cid <= 0:
        return False

    try:
        from db.engine import get_engine

        engine = get_engine()
        with engine.connect() as conn:
            conn.execute(text(f"KILL QUERY {cid}"))
        logger.info(f"已发送 MySQL KILL QUERY {cid}")
        return True
    except Exception as e:
        # 常见竞态：SQL 刚好自己跑完释放了，MySQL 返回 Unknown thread id
        logger.warning(f"KILL QUERY {cid} 未执行或连接已结束: {e}")
        return False


class CancellationHandle:
    """单次对话请求的取消句柄（线程安全，可跨协程与线程池访问）。"""

    def __init__(self, kill_fn: Callable[[int], bool] | None = None) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._active_conn_ids: set[int] = set()
        self._killed_conn_ids: set[int] = set()
        self._kill_fn = kill_fn or kill_mysql_query

    @property
    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def register_connection(self, conn_id: int) -> None:
        with self._lock:
            self._active_conn_ids.add(int(conn_id))
            already_cancelled = self._cancelled
        # 若登记瞬间请求已被取消，立即触发 KILL QUERY 防止漏杀
        if already_cancelled:
            self._safe_kill_once(int(conn_id))

    def unregister_connection(self, conn_id: int) -> None:
        with self._lock:
            self._active_conn_ids.discard(int(conn_id))
            self._killed_conn_ids.discard(int(conn_id))

    def kill_active_queries(self) -> list[int]:
        """中断当前登记的所有活跃 MySQL 查询（不改变 cancelled 标记，同连接去重）。"""
        with self._lock:
            conn_ids = [cid for cid in self._active_conn_ids if cid not in self._killed_conn_ids]
        killed: list[int] = []
        for cid in conn_ids:
            if self._safe_kill_once(cid):
                killed.append(cid)
        return killed

    def cancel(self) -> list[int]:
        """标记取消并中断当前所有活跃 MySQL 查询（同连接去重）。"""
        with self._lock:
            self._cancelled = True
            conn_ids = [cid for cid in self._active_conn_ids if cid not in self._killed_conn_ids]
        killed: list[int] = []
        for cid in conn_ids:
            if self._safe_kill_once(cid):
                killed.append(cid)
        return killed

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled:
            raise asyncio.CancelledError("请求已被用户取消")

    def _safe_kill_once(self, conn_id: int) -> bool:
        with self._lock:
            if conn_id in self._killed_conn_ids:
                return False
            self._killed_conn_ids.add(conn_id)
        try:
            return bool(self._kill_fn(conn_id))
        except Exception as e:
            logger.warning(f"执行查询中断回调失败 (conn_id={conn_id}): {e}")
            return False


_cancellation_handle_var: ContextVar[CancellationHandle | None] = ContextVar(
    "cancellation_handle", default=None
)


@contextmanager
def bind_cancellation_handle(handle: CancellationHandle) -> Iterator[CancellationHandle]:
    """在当前异步上下文中绑定 CancellationHandle。"""
    token = _cancellation_handle_var.set(handle)
    try:
        yield handle
    finally:
        _cancellation_handle_var.reset(token)


def get_current_cancellation_handle() -> CancellationHandle | None:
    """获取当前上下文的 CancellationHandle（未绑定时返回 None）。"""
    return _cancellation_handle_var.get()


@dataclass
class _ActiveSessionRun:
    user_id: int
    task: asyncio.Task
    handle: CancellationHandle


class CancellationRegistry:
    """进程内活跃会话任务注册表，支撑显式 Cancel 接口与用户归属校验。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[str, _ActiveSessionRun] = {}

    def register(
        self,
        session_id: str,
        user_id: int,
        task: asyncio.Task,
        handle: CancellationHandle,
    ) -> None:
        with self._lock:
            self._runs[session_id] = _ActiveSessionRun(
                user_id=user_id,
                task=task,
                handle=handle,
            )

    def unregister(self, session_id: str, task: asyncio.Task | None = None) -> None:
        with self._lock:
            entry = self._runs.get(session_id)
            if entry is None:
                return
            if task is None or entry.task is task:
                self._runs.pop(session_id, None)

    def cancel_session(
        self, session_id: str, user_id: int
    ) -> Literal["cancelled", "not_found", "forbidden"]:
        with self._lock:
            entry = self._runs.get(session_id)
            if entry is None:
                return "not_found"
            if entry.user_id != user_id:
                return "forbidden"
        entry.handle.cancel()
        if not entry.task.done():
            entry.task.cancel()
        return "cancelled"


_GLOBAL_REGISTRY = CancellationRegistry()


def get_cancellation_registry() -> CancellationRegistry:
    return _GLOBAL_REGISTRY

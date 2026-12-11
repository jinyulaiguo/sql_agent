"""磁盘 JSONL 会话消息追加存储模块

将每个会话的完整交互消息（user / assistant / tool_calls / tool）
以 Append-Only JSON Lines 格式追加写入本地磁盘文件。
"""

import fcntl
import json
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Iterable
from weakref import WeakValueDictionary

import anyio
from loguru import logger

from config.settings import get_settings

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class MessageLogStore:
    """基于磁盘 JSONL 的会话消息追加存储"""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        resolved = base_dir if base_dir is not None else get_settings().sessions_dir
        self.base_dir = Path(resolved)
        self._locks_guard = threading.Lock()
        self._session_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()

    def _get_lock(self, session_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_id] = lock
            return lock

    def _path_for(self, session_id: str) -> Path:
        if not session_id or not _SAFE_SESSION_ID_RE.match(session_id) or ".." in session_id:
            raise ValueError(f"非法的 session_id: {session_id!r}")
        return self.base_dir / f"{session_id}.jsonl"

    @staticmethod
    def _normalize_record(msg: dict) -> dict:
        record = {
            "role": msg.get("role", ""),
            "content": msg.get("content") if msg.get("content") is not None else "",
            "ts": msg.get("ts") or datetime.now().isoformat(timespec="seconds"),
        }
        if msg.get("tool_calls"):
            record["tool_calls"] = msg["tool_calls"]
        if msg.get("tool_call_id"):
            record["tool_call_id"] = msg["tool_call_id"]
        if msg.get("name"):
            record["name"] = msg["name"]
        if msg.get("charts"):
            record["charts"] = msg["charts"]
        if msg.get("csv_exports"):
            record["csv_exports"] = msg["csv_exports"]
        if msg.get("next_actions"):
            record["next_actions"] = msg["next_actions"]
        return record

    def get_session_charts(self, session_id: str) -> list[dict]:
        """提取指定会话历史中已生成的所有图表资产（按 chart_id 去重保持顺序）。"""
        msgs = self.read_messages(session_id, roles={"assistant"})
        seen: set[str] = set()
        charts: list[dict] = []
        for m in msgs:
            for c in m.get("charts") or []:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("chart_id") or "")
                if cid and cid in seen:
                    continue
                if cid:
                    seen.add(cid)
                charts.append(c)
        return charts

    async def aget_session_charts(self, session_id: str) -> list[dict]:
        """异步提取指定会话历史图表资产。"""
        return await anyio.to_thread.run_sync(self.get_session_charts, session_id)

    def append_messages(self, session_id: str, messages: Iterable[dict]) -> int:
        """同步追加多条消息到指定会话的 .jsonl 文件末尾（跳过 system 提示词）。"""
        rows = [
            self._normalize_record(m)
            for m in messages
            if m.get("role") and m.get("role") != "system"
        ]
        if not rows:
            return 0

        path = self._path_for(session_id)
        lock = self._get_lock(session_id)
        with lock:
            self.base_dir.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                try:
                    for row in rows:
                        f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                    f.flush()
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return len(rows)

    def append_message(self, session_id: str, message: dict) -> int:
        """同步追加单条消息。"""
        return self.append_messages(session_id, [message])

    async def aappend_messages(self, session_id: str, messages: Iterable[dict]) -> int:
        """异步卸载到 AnyIO 线程池追加多条消息。"""
        msg_list = list(messages)
        return await anyio.to_thread.run_sync(self.append_messages, session_id, msg_list)

    async def aappend_message(self, session_id: str, message: dict) -> int:
        """异步卸载到 AnyIO 线程池追加单条消息。"""
        return await anyio.to_thread.run_sync(self.append_message, session_id, message)

    def read_messages(
        self,
        session_id: str,
        roles: set[str] | None = None,
    ) -> list[dict]:
        """按时间顺序读取指定会话的磁盘消息；文件不存在时返回空列表。"""
        path = self._path_for(session_id)
        if not path.exists():
            return []

        results: list[dict] = []
        lock = self._get_lock(session_id)
        with lock:
            with open(path, "r", encoding="utf-8") as f:
                for line_no, raw_line in enumerate(f, start=1):
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError as e:
                        logger.warning(f"跳过损坏的会话日志行 [{session_id}:{line_no}]: {e}")
                        continue
                    if roles is not None and item.get("role") not in roles:
                        continue
                    results.append(item)
        return results

    async def aread_messages(
        self,
        session_id: str,
        roles: set[str] | None = None,
    ) -> list[dict]:
        """异步卸载到 AnyIO 线程池读取磁盘消息。"""
        return await anyio.to_thread.run_sync(self.read_messages, session_id, roles)

    def get_tool_result(
        self,
        session_id: str,
        tool_call_id: str,
        *,
        offset: int = 0,
        max_chars: int = 8000,
        ttl_seconds: int = 1800,
        now: datetime | None = None,
    ) -> dict:
        """
        从全量 JSONL 中按 tool_call_id 精准检索历史工具结果，并校验有效时效。
        已过期时拒绝返回旧数据体，仅保留工具名与原始参数供 LLM 重新决策查询。
        """
        messages = self.read_messages(session_id)
        tool_name = ""
        arguments = ""
        tool_msg: dict | None = None

        for msg in messages:
            if msg.get("role") == "assistant" and isinstance(msg.get("tool_calls"), list):
                for tc in msg["tool_calls"]:
                    if isinstance(tc, dict) and tc.get("id") == tool_call_id:
                        fn = tc.get("function") or {}
                        tool_name = str(fn.get("name") or "")
                        arguments = str(fn.get("arguments") or "")
            elif msg.get("role") == "tool" and msg.get("tool_call_id") == tool_call_id:
                tool_msg = msg
                if not tool_name:
                    tool_name = str(msg.get("name") or "")

        if tool_msg is None:
            return {
                "found": False,
                "expired": False,
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "arguments": arguments,
            }

        ts_str = str(tool_msg.get("ts") or "")
        age_seconds = 0.0
        expired = False
        if ttl_seconds > 0 and ts_str:
            try:
                msg_dt = datetime.fromisoformat(ts_str)
                ref_now = now or datetime.now()
                age_seconds = max(0.0, (ref_now - msg_dt).total_seconds())
                expired = age_seconds > ttl_seconds
            except ValueError:
                expired = False

        if expired:
            return {
                "found": True,
                "expired": True,
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "arguments": arguments,
                "ts": ts_str,
                "age_seconds": round(age_seconds, 1),
            }

        full_content = str(tool_msg.get("content") or "")
        safe_offset = max(0, int(offset))
        safe_max = max(200, int(max_chars))
        sliced = full_content[safe_offset : safe_offset + safe_max]
        next_offset = safe_offset + len(sliced)
        return {
            "found": True,
            "expired": False,
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "arguments": arguments,
            "ts": ts_str,
            "age_seconds": round(age_seconds, 1),
            "content": sliced,
            "total_chars": len(full_content),
            "offset": safe_offset,
            "next_offset": next_offset if next_offset < len(full_content) else None,
        }

    def exists(self, session_id: str) -> bool:
        """判断会话日志文件是否存在。"""
        try:
            return self._path_for(session_id).exists()
        except ValueError:
            return False

    def delete_session_log(self, session_id: str) -> bool:
        """删除指定会话的磁盘日志文件。"""
        try:
            path = self._path_for(session_id)
        except ValueError:
            return False
        lock = self._get_lock(session_id)
        with lock:
            if path.exists():
                path.unlink()
                return True
        return False


# 模块级单例
message_log_store = MessageLogStore()

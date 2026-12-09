"""Redis 会话存储模块

管理多轮对话的会话历史，支持压缩存储和 TTL 自动过期。
"""

import asyncio
from datetime import datetime
import json
import re
import threading
import uuid
from weakref import WeakKeyDictionary, WeakValueDictionary

import redis
import redis.asyncio as aioredis
from config.settings import get_settings
from loguru import logger

_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""

_WM_LINE_TS_RE = re.compile(r"ts=([0-9T:.-]+)\s*\|\s*status=ok\b")


def _classify_tool_status(content: str) -> str:
    """根据工具返回文本判定执行状态：ok / blocked / timeout / error。"""
    text = (content or "").strip()
    if "工具执行超时" in text or "timed out" in text.lower():
        return "timeout"
    if any(kw in text for kw in ("无权", "安全拦截", "禁止访问", "受保护的系统表")):
        return "blocked"
    if text.startswith(("错误:", "工具执行错误:", "数据库错误:")):
        return "error"
    return "ok"


def _format_tool_intent(tool_name: str, raw_arguments: str) -> str:
    """提纯工具调用的执行意图与关键参数（SQL/表名等），不包含结果数据体。"""
    compact_args = " ".join((raw_arguments or "").split())
    try:
        parsed = json.loads(raw_arguments) if raw_arguments else {}
        if isinstance(parsed, dict):
            if "sql_query" in parsed:
                compact_args = "sql=" + " ".join(str(parsed["sql_query"]).split())
            elif "table_names" in parsed:
                compact_args = f"tables={parsed['table_names']}"
            elif "filter_query" in parsed:
                compact_args = f"query={parsed['filter_query']}"
    except Exception:
        pass
    if len(compact_args) > 280:
        compact_args = compact_args[:280] + "..."
    return f"{tool_name}({compact_args})"


def _summarize_tool_result(tool_name: str, content: str, status: str) -> str:
    """从工具返回文本中提纯轻量结构画像（列名/行数/表名），绝不塞入具体数据行。"""
    if status != "ok":
        return ""
    text = (content or "").strip()
    if tool_name == "execute_sql_tool":
        if "未找到结果" in text:
            return "rows=0(空)"
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if len(lines) >= 2 and lines[0].startswith("|") and set(lines[1].replace("|", "").replace("-", "").replace(":", "").strip()) == set():
            cols = [c.strip() for c in lines[0].strip("|").split("|") if c.strip()]
            data_rows = sum(1 for ln in lines[2:] if ln.startswith("|"))
            col_preview = ",".join(cols[:6]) + (",..." if len(cols) > 6 else "")
            return f"cols=[{col_preview}] rows={data_rows}"
        return f"chars={len(text)}"
    if tool_name == "get_schema_tool":
        tbls = re.findall(r"Table:\s*([A-Za-z0-9_`]+)", text)
        if tbls:
            return f"tables=[{','.join(tbls[:6])}]"
    if tool_name == "list_tables_tool":
        return f"hit={text[:120]}" if len(text) > 120 else f"hit={text}"
    return ""


def _annotate_expired_working_memory(
    messages: list[dict],
    ttl_seconds: int,
    now: datetime | None = None,
) -> list[dict]:
    """读取历史时动态核验 Working Memory 工具记录的 ts，超期则标记为 expired。"""
    if ttl_seconds <= 0 or not messages:
        return messages
    ref_now = now or datetime.now()
    updated: list[dict] = []
    for msg in messages:
        content = msg.get("content")
        if (
            msg.get("role") == "assistant"
            and isinstance(content, str)
            and "<working_memory_tools>" in content
        ):
            def _replace_status(m: re.Match) -> str:
                ts_val = m.group(1)
                try:
                    age = (ref_now - datetime.fromisoformat(ts_val)).total_seconds()
                    if age > ttl_seconds:
                        return f"ts={ts_val} | status=expired(历史结果已过期，需重新查询)"
                except ValueError:
                    pass
                return m.group(0)

            new_msg = dict(msg)
            new_msg["content"] = _WM_LINE_TS_RE.sub(_replace_status, content)
            updated.append(new_msg)
        else:
            updated.append(msg)
    return updated


class SessionStore:
    """基于 Redis 的会话历史存储（支持同步与原生异步）"""

    def __init__(self):
        settings = get_settings()
        self.redis_url = settings.redis_url
        self.client = redis.from_url(
            self.redis_url,
            decode_responses=True,
        )
        self._async_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, aioredis.Redis] = (
            WeakKeyDictionary()
        )
        self._fallback_locks_guard = threading.Lock()
        self._fallback_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
        self.ttl = settings.session_ttl
        self.max_rounds = settings.max_history_rounds
        self.history_result_ttl_seconds = settings.history_result_ttl_seconds

    def _get_async_client(self) -> aioredis.Redis:
        """获取绑定到当前运行事件循环的异步 Redis 客户端，避免跨 loop 复用报错。"""
        loop = asyncio.get_running_loop()
        client = self._async_clients.get(loop)
        if client is None:
            client = aioredis.from_url(
                self.redis_url,
                decode_responses=True,
            )
            self._async_clients[loop] = client
        return client

    async def aclose(self) -> None:
        """关闭当前事件循环关联的异步 Redis 客户端连接池。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        client = self._async_clients.pop(loop, None)
        if client is not None:
            await client.aclose()

    def _key(self, session_id: str) -> str:
        return f"session:{session_id}"

    def get_history(self, session_id: str) -> list[dict] | None:
        """
        获取会话历史。

        Args:
            session_id: 会话 ID

        Returns:
            list[dict] | None: 历史 messages 列表，不存在则返回 None
        """
        try:
            data = self.client.get(self._key(session_id))
            if data:
                return _annotate_expired_working_memory(
                    json.loads(data),
                    ttl_seconds=getattr(self, "history_result_ttl_seconds", 1800),
                )
            return None
        except Exception as e:
            logger.error(f"读取会话历史失败 [{session_id}]: {e}")
            return None

    def save_history(self, session_id: str, messages: list[dict]) -> None:
        """
        保存压缩后的会话历史到 Redis（带 TTL）。

        只保留 system + user + assistant 消息，丢弃 tool_call/tool_result，
        并截断为最近 N 轮，防止 Token 膨胀。

        Args:
            session_id: 会话 ID
            messages: Agent 运行后的完整 messages 列表
        """
        try:
            compressed = self._compress(messages)
            self.client.setex(
                self._key(session_id),
                self.ttl,
                json.dumps(compressed, ensure_ascii=False),
            )
            logger.debug(f"会话历史已保存 [{session_id}]，共 {len(compressed)} 条消息")
        except Exception as e:
            logger.error(f"保存会话历史失败 [{session_id}]: {e}")

    def _compress(self, messages: list[dict]) -> list[dict]:
        """
        压缩 messages 为轻量 Working Memory：
        保留 system/user/assistant，同时将每轮工具调用提纯为
        {tool_call_id, 意图/参数, 执行状态, 时间戳} 摘要（不塞原始大表格），
        并截断为最近 N 轮。
        """
        system_msgs: list[dict] = []
        tool_results: dict[str, tuple[str, str]] = {}

        # 第一遍：收集所有 tool 返回结果及时间戳
        for msg in messages:
            if isinstance(msg, dict):
                role = msg.get("role")
                tc_id = msg.get("tool_call_id")
                content = msg.get("content", "") or ""
                ts = msg.get("ts") or ""
            else:
                role = getattr(msg, "role", None)
                tc_id = getattr(msg, "tool_call_id", None)
                content = getattr(msg, "content", "") or ""
                ts = ""
            if role == "tool" and tc_id:
                tool_results[str(tc_id)] = (str(content), str(ts))

        conversation: list[dict] = []
        pending_tool_notes: list[str] = []
        now_ts = datetime.now().isoformat(timespec="seconds")

        for msg in messages:
            if isinstance(msg, dict):
                role = msg.get("role")
                content = msg.get("content", "") or ""
                tool_calls = msg.get("tool_calls")
            else:
                role = getattr(msg, "role", None)
                content = getattr(msg, "content", "") or ""
                tool_calls = getattr(msg, "tool_calls", None)

            if role == "system":
                system_msgs = [{"role": "system", "content": content}]
            elif role == "user" and content:
                pending_tool_notes.clear()
                conversation.append({"role": "user", "content": content})
            elif role == "assistant":
                if tool_calls and isinstance(tool_calls, list):
                    for tc in tool_calls:
                        if isinstance(tc, dict):
                            tc_id = str(tc.get("id") or "")
                            fn = tc.get("function") or {}
                            fn_name = str(fn.get("name") or "")
                            fn_args = str(fn.get("arguments") or "")
                        else:
                            tc_id = str(getattr(tc, "id", "") or "")
                            fn = getattr(tc, "function", None)
                            fn_name = str(getattr(fn, "name", "") or "")
                            fn_args = str(getattr(fn, "arguments", "") or "")
                        if not fn_name or fn_name == "read_history_tool_result_tool":
                            continue
                        res_text, res_ts = tool_results.get(tc_id, ("", ""))
                        status = _classify_tool_status(res_text) if tc_id in tool_results else "unknown"
                        ts_final = res_ts or now_ts
                        intent_desc = _format_tool_intent(fn_name, fn_args)
                        res_meta = _summarize_tool_result(fn_name, res_text, status)
                        seq_no = len(pending_tool_notes) + 1
                        meta_part = f" | {res_meta}" if res_meta else ""
                        pending_tool_notes.append(
                            f"{seq_no}. tool_call_id={tc_id} | ts={ts_final} | status={status}{meta_part} | {intent_desc}"
                        )
                elif content:
                    final_content = content
                    if pending_tool_notes:
                        wm_block = (
                            "\n\n<working_memory_tools>\n"
                            + "\n".join(pending_tool_notes)
                            + "\n</working_memory_tools>"
                        )
                        final_content = f"{content}{wm_block}"
                        pending_tool_notes.clear()
                    conversation.append({"role": "assistant", "content": final_content})

        # 截断：每轮 = 1 user + 1 assistant = 2 条
        max_msgs = self.max_rounds * 2
        if len(conversation) > max_msgs:
            conversation = conversation[-max_msgs:]

        return system_msgs + conversation

    def delete_session(self, session_id: str) -> None:
        """删除指定会话"""
        try:
            self.client.delete(self._key(session_id))
        except Exception as e:
            logger.error(f"删除会话失败 [{session_id}]: {e}")

    async def aget_history(self, session_id: str) -> list[dict] | None:
        """异步获取会话历史。"""
        try:
            data = await self._get_async_client().get(self._key(session_id))
            if data:
                return _annotate_expired_working_memory(
                    json.loads(data),
                    ttl_seconds=getattr(self, "history_result_ttl_seconds", 1800),
                )
            return None
        except Exception as e:
            logger.error(f"异步读取会话历史失败 [{session_id}]: {e}")
            return None

    def _result_meta_key(self, session_id: str) -> str:
        return f"session_result_meta:{session_id}"

    async def aset_result_meta(self, session_id: str, meta: dict) -> None:
        """异步缓存当前会话最近一次 SQL 查询结果的轻量元数据（用于分支 B 准入判断）。"""
        try:
            await self._get_async_client().setex(
                self._result_meta_key(session_id),
                self.ttl,
                json.dumps(meta, ensure_ascii=False),
            )
        except Exception as e:
            logger.error(f"异步保存结果元数据失败 [{session_id}]: {e}")

    async def aget_result_meta(self, session_id: str) -> dict | None:
        """异步读取当前会话最近一次查询结果的轻量元数据。"""
        try:
            data = await self._get_async_client().get(self._result_meta_key(session_id))
            if data:
                return json.loads(data)
            return None
        except Exception as e:
            logger.error(f"异步读取结果元数据失败 [{session_id}]: {e}")
            return None

    def _pending_intent_key(self, session_id: str) -> str:
        return f"session_pending_intent:{session_id}"

    async def aset_pending_intent(self, session_id: str, intent_data: dict) -> None:
        """异步缓存当前会话待用户确认的 IntentSpec 快照（Human-in-the-Loop 挂起态）。"""
        try:
            await self._get_async_client().setex(
                self._pending_intent_key(session_id),
                self.ttl,
                json.dumps(intent_data, ensure_ascii=False),
            )
        except Exception as e:
            logger.error(f"异步保存待确认意图失败 [{session_id}]: {e}")

    async def aget_pending_intent(self, session_id: str) -> dict | None:
        """异步读取当前会话待确认的 IntentSpec 快照。"""
        try:
            data = await self._get_async_client().get(self._pending_intent_key(session_id))
            if data:
                return json.loads(data)
            return None
        except Exception as e:
            logger.error(f"异步读取待确认意图失败 [{session_id}]: {e}")
            return None

    async def aclear_pending_intent(self, session_id: str) -> None:
        """异步清除当前会话的待确认意图快照。"""
        try:
            await self._get_async_client().delete(self._pending_intent_key(session_id))
        except Exception as e:
            logger.error(f"异步清除待确认意图失败 [{session_id}]: {e}")

    def _checkpoint_key(self, session_id: str) -> str:
        return f"session_checkpoint:{session_id}"

    async def aset_checkpoint(self, session_id: str, checkpoint_data: dict) -> None:
        """异步缓存当前会话 Loop 2 断点快照（TTL 与历史时效配置对齐）。"""
        ttl = get_settings().history_result_ttl_seconds
        effective_ttl = ttl if ttl > 0 else self.ttl
        try:
            await self._get_async_client().setex(
                self._checkpoint_key(session_id),
                effective_ttl,
                json.dumps(checkpoint_data, ensure_ascii=False),
            )
        except Exception as e:
            logger.error(f"异步保存断点快照失败 [{session_id}]: {e}")

    async def aget_checkpoint(self, session_id: str) -> dict | None:
        """异步读取当前会话 Loop 2 断点快照。"""
        try:
            data = await self._get_async_client().get(self._checkpoint_key(session_id))
            if data:
                return json.loads(data)
            return None
        except Exception as e:
            logger.error(f"异步读取断点快照失败 [{session_id}]: {e}")
            return None

    async def aclear_checkpoint(self, session_id: str) -> None:
        """异步清除当前会话的断点快照。"""
        try:
            await self._get_async_client().delete(self._checkpoint_key(session_id))
        except Exception as e:
            logger.error(f"异步清除断点快照失败 [{session_id}]: {e}")

    async def asave_history(self, session_id: str, messages: list[dict]) -> None:
        """异步保存压缩后的会话历史到 Redis（带 TTL）。"""
        try:
            compressed = self._compress(messages)
            await self._get_async_client().setex(
                self._key(session_id),
                self.ttl,
                json.dumps(compressed, ensure_ascii=False),
            )
            logger.debug(f"会话历史已异步保存 [{session_id}]，共 {len(compressed)} 条消息")
        except Exception as e:
            logger.error(f"异步保存会话历史失败 [{session_id}]: {e}")

    async def adelete_session(self, session_id: str) -> None:
        """异步删除指定会话。"""
        try:
            await self._get_async_client().delete(self._key(session_id))
        except Exception as e:
            logger.error(f"异步删除会话失败 [{session_id}]: {e}")

    def _lock_key(self, session_id: str) -> str:
        return f"session_lock:{session_id}"

    def _get_fallback_lock(self, session_id: str) -> threading.Lock:
        with self._fallback_locks_guard:
            lock = self._fallback_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._fallback_locks[session_id] = lock
            return lock

    async def aacquire_session_lock(
        self,
        session_id: str,
        ttl_seconds: int = 60,
    ) -> str | None:
        """
        非阻塞尝试获取会话级 Redis 分布式锁（SET NX EX）。
        成功返回锁 token，已被占用返回 None；Redis 不可用时降级到本地非阻塞锁。
        """
        token = uuid.uuid4().hex
        try:
            acquired = await self._get_async_client().set(
                self._lock_key(session_id),
                token,
                nx=True,
                ex=ttl_seconds,
            )
            return token if acquired else None
        except Exception as e:
            logger.warning(f"Redis 分布式锁获取异常，降级本地非阻塞锁 [{session_id}]: {e}")
            lock = self._get_fallback_lock(session_id)
            if lock.acquire(blocking=False):
                return f"local:{id(lock)}"
            return None

    async def arelease_session_lock(self, session_id: str, token: str) -> bool:
        """通过 Lua 脚本原子校验 token 后释放 Redis 分布式锁。"""
        if not token:
            return False
        if token.startswith("local:"):
            lock = self._fallback_locks.get(session_id)
            if lock is not None and lock.locked():
                try:
                    lock.release()
                    return True
                except RuntimeError:
                    return False
            return False
        try:
            released = await self._get_async_client().eval(
                _RELEASE_LOCK_LUA,
                1,
                self._lock_key(session_id),
                token,
            )
            return bool(released)
        except Exception as e:
            logger.warning(f"释放 Redis 分布式锁失败 [{session_id}]: {e}")
            return False


# 模块级单例
session_store = SessionStore()

"""Redis 会话存储模块

管理多轮对话的会话历史，支持压缩存储和 TTL 自动过期。
"""

import asyncio
import json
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
                return json.loads(data)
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
        压缩 messages：只保留 system/user/assistant，截断为最近 N 轮。

        Args:
            messages: 完整的 messages 列表（含 tool_call 等）

        Returns:
            list[dict]: 压缩后的 messages
        """
        system_msgs = []
        conversation = []

        for msg in messages:
            # msg 可能是 dict 或 OpenAI 的 Message 对象
            if isinstance(msg, dict):
                role = msg.get("role")
                content = msg.get("content", "")
            else:
                role = getattr(msg, "role", None)
                content = getattr(msg, "content", "") or ""

            if role == "system":
                system_msgs = [{"role": "system", "content": content}]
            elif role in ("user", "assistant") and content:
                conversation.append({"role": role, "content": content})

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
                return json.loads(data)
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

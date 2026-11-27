"""Text-to-SQL Agent 门面模块

组装 ContextBuilder、ToolRegistry 与 AgentRuntime，
对外提供统一的流式与同步交互接口。
"""

import asyncio
import json
from functools import lru_cache
from typing import AsyncGenerator, Optional

import anyio
from loguru import logger
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from agent.context_builder import ContextBuilder
from agent.intent_router import IntentDecision, IntentRoute, IntentRouter
from agent.runtime import AgentRuntime
from agent.state import AgentState
from agent.tool_registry import ToolRegistry
from agent.tools import execute_sql_tool, get_schema_tool, list_tables_tool
from config.settings import get_settings
from rag.retriever import get_retriever
from security.context import (
    ActiveResultMeta,
    get_incoming_active_result,
    record_active_result,
)
from security.permissions import get_current_policy


class ListTablesArgs(BaseModel):
    filter_query: Optional[str] = Field(
        default=None,
        description="Optional search term. Leave BLANK to list ALL tables in the database.",
    )
    top_k: int = Field(
        default=5,
        description="Max results for semantic search. Defaults to 5. NOT for sorting by data volume.",
    )


class GetSchemaArgs(BaseModel):
    table_names: list[str] = Field(
        ...,
        description="List of table names to inspect.",
    )


class ExecuteSQLArgs(BaseModel):
    sql_query: str = Field(
        ...,
        description="The SELECT SQL query to execute.",
    )


def build_default_tool_registry() -> ToolRegistry:
    """构建 Text-to-SQL 默认工具注册表。"""
    registry = ToolRegistry()
    registry.register(
        name="list_tables_tool",
        description=(
            "List database table names for semantic discovery. "
            "WARNING: DO NOT use this tool for questions involving 'record count', 'data volume', or 'top/bottom' tables. "
            "For quantitative queries, you MUST write SQL to query information_schema or use COUNT(*)."
        ),
        args_schema=ListTablesArgs,
        func=list_tables_tool,
    )
    registry.register(
        name="get_schema_tool",
        description="Get detailed schema (DDL + comments) for specific tables.",
        args_schema=GetSchemaArgs,
        func=get_schema_tool,
    )
    registry.register(
        name="execute_sql_tool",
        description="Execute a SELECT SQL query.",
        args_schema=ExecuteSQLArgs,
        func=execute_sql_tool,
    )
    return registry


class TextToSQLAgent:
    """Text-to-SQL ReAct Agent 门面类"""

    def __init__(self) -> None:
        self.settings = get_settings()
        self.client = AsyncOpenAI(
            api_key=self.settings.effective_llm_api_key,
            base_url=self.settings.effective_llm_base_url,
        )
        self.model = self.settings.model_name
        self.context_builder = ContextBuilder()
        self.tool_registry = build_default_tool_registry()
        self.intent_router = IntentRouter(
            client=self.client,
            model=self.settings.effective_intent_model,
            timeout_seconds=self.settings.intent_timeout_seconds,
        )
        self.runtime = AgentRuntime(
            client=self.client,
            model=self.model,
            tool_registry=self.tool_registry,
        )

    @property
    def few_shot_examples(self) -> list[dict]:
        """兼容外部读取 Few-Shot 示例列表。"""
        return self.context_builder.few_shot_examples

    def _construct_system_prompt(self) -> str:
        """兼容外部调用的系统提示词构建方法。"""
        return self.context_builder.construct_system_prompt()

    async def _stream_branch_b_reprocess(
        self,
        decision: IntentDecision,
        active_result: ActiveResultMeta,
        history: Optional[list[dict]],
        raw_user_query: str,
    ) -> AsyncGenerator[str, None]:
        """分支 B：基于上一轮全量未截断结果做纯文本再加工（不重查数据库）。"""
        yield json.dumps(
            {"event": "thought", "data": "基于上一轮查询结果进行分析..."},
            ensure_ascii=False,
        )
        prompt = (
            "你是一个专业的数据分析师。请仅根据下面提供的【上一轮完整查询结果】，"
            "回答用户的追问（如解读、原因分析、排序或总结），禁止编造表中不存在的数据。\n\n"
            f"【上一轮查询结果 (共 {active_result.row_count} 行)】\n"
            f"{active_result.preview_markdown}\n\n"
            f"【用户追问】\n{decision.rewritten_query or raw_user_query}"
        )
        try:
            resp = await asyncio.wait_for(
                self.client.chat.completions.create(
                    model=self.model,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0,
                    max_tokens=1500,
                    stream=False,
                ),
                timeout=30.0,
            )
            answer = (resp.choices[0].message.content or "").strip() if resp.choices else ""
            if not answer:
                answer = "已完成结果分析，暂无更多补充说明。"
        except Exception as e:
            logger.error(f"分支 B 再加工失败: {e}")
            answer = "分析上一轮结果时出现异常，请稍后重试或重新发起数据查询。"

        yield json.dumps({"event": "content", "data": answer}, ensure_ascii=False)
        yield json.dumps(
            {"event": "message_append", "data": {"role": "assistant", "content": answer}},
            ensure_ascii=False,
        )
        final_msgs = list(history or []) + [
            {"role": "user", "content": raw_user_query},
            {"role": "assistant", "content": answer},
        ]
        yield json.dumps({"event": "final_messages", "data": final_msgs}, ensure_ascii=False)

    async def stream_run(
        self,
        user_query: str,
        history: Optional[list[dict]] = None,
        active_result: Optional[ActiveResultMeta] = None,
    ) -> AsyncGenerator[str, None]:
        """Agent 流式主入口：意图门控三分支分流 + ReAct 驱动执行。"""
        logger.info(f"用户查询 (Stream): {user_query}")
        record_active_result(None)
        if active_result is None:
            active_result = get_incoming_active_result()

        effective_query = user_query
        rag_query = ""
        prewarm_tables: list[str] = []
        assumed_scope = ""

        if self.settings.enable_intent_router:
            yield json.dumps({"event": "thought", "data": "正在理解问题..."}, ensure_ascii=False)
            policy = get_current_policy()
            domain_summary = (
                policy.get_domain_summary()
                if policy is not None
                else {"business": []}
            )
            allowed_tables = policy.allowed_tables if policy is not None else None

            is_first_turn = not history
            should_prewarm = (
                is_first_turn and self.intent_router.classify_l1(user_query) is None
            )

            if should_prewarm:
                async def _prewarm() -> list[str]:
                    try:
                        return await anyio.to_thread.run_sync(
                            lambda: get_retriever().retrieve_related_schemas(
                                user_query, n_results=5, allowed_tables=allowed_tables
                            )
                        )
                    except Exception as e:
                        logger.debug(f"首轮并行预热检索跳过: {e}")
                        return []

                (decision, _used_fallback), prewarm_tables = await asyncio.gather(
                    self.intent_router.route(
                        user_query=user_query,
                        history=history,
                        domain_summary=domain_summary,
                        active_result=active_result,
                    ),
                    _prewarm(),
                )
            else:
                decision, _used_fallback = await self.intent_router.route(
                    user_query=user_query,
                    history=history,
                    domain_summary=domain_summary,
                    active_result=active_result,
                )

            # 分支 A：轻量终结态（A1 闲聊/OOD、A2 跨业务域不支持、A3 硬歧义反问）
            if decision.route in (
                IntentRoute.TERMINATE_A1_CHAT_OOD,
                IntentRoute.TERMINATE_A2_UNSUPPORTED,
                IntentRoute.TERMINATE_A3_HARD_CLARIFY,
            ):
                reply = self.intent_router.render_terminal_reply(decision, domain_summary)
                yield json.dumps({"event": "content", "data": reply}, ensure_ascii=False)
                yield json.dumps(
                    {
                        "event": "message_append",
                        "data": {"role": "assistant", "content": reply},
                    },
                    ensure_ascii=False,
                )
                final_msgs = list(history or []) + [
                    {"role": "user", "content": user_query},
                    {"role": "assistant", "content": reply},
                ]
                yield json.dumps({"event": "final_messages", "data": final_msgs}, ensure_ascii=False)
                return

            # 分支 B：基于上轮结果再加工（未通过全量/字段准入则自动回退分支 C）
            if decision.route == IntentRoute.REPROCESS_B:
                admitted, reason = self.intent_router.check_branch_b_admission(
                    decision, active_result
                )
                if admitted and active_result is not None:
                    async for ev in self._stream_branch_b_reprocess(
                        decision=decision,
                        active_result=active_result,
                        history=history,
                        raw_user_query=user_query,
                    ):
                        yield ev
                    return
                logger.info(f"分支 B 准入未通过 ({reason})，自动回退分支 C 重新查数")

            # 分支 C：ReAct 安全查数
            effective_query = decision.rewritten_query or user_query
            rag_query = (decision.rag_query or "").strip()
            if decision.route == IntentRoute.QUERY_C2_SOFT_AMBIGUOUS and decision.assumed_scope:
                assumed_scope = decision.assumed_scope

            # 若 L2 将口语改写为规范检索词且与原句不同（或此前未预热），用 rag_query 精准刷新候选表
            if rag_query and (rag_query != user_query.strip() or not prewarm_tables):
                try:
                    refreshed = await anyio.to_thread.run_sync(
                        lambda: get_retriever().retrieve_related_schemas(
                            rag_query, n_results=5, allowed_tables=allowed_tables
                        )
                    )
                    if refreshed:
                        prewarm_tables = refreshed
                except Exception as e:
                    logger.debug(f"使用 rag_query 刷新候选表跳过: {e}")

        runtime_query = effective_query
        if prewarm_tables:
            runtime_query += f"\n[系统提示：候选相关表参考: {', '.join(prewarm_tables)}]"
        if rag_query:
            runtime_query += f"\n[系统提示：如需再次调用 list_tables_tool，建议优先使用标准检索词: {rag_query}]"
        if assumed_scope:
            runtime_query += f"\n[系统提示：按默认业务口径处理: {assumed_scope}]"

        messages = self.context_builder.build_messages(runtime_query, history=history)
        state = AgentState(messages=messages)
        async for raw_event in self.runtime.stream_run(messages, state=state):
            if assumed_scope:
                try:
                    ev = json.loads(raw_event)
                    if ev.get("event") == "final_messages" and isinstance(ev.get("data"), list):
                        scope_note = f"\n\n> **口径说明**：{assumed_scope}"
                        yield json.dumps({"event": "content", "data": scope_note}, ensure_ascii=False)
                        data_list = ev["data"]
                        for m in reversed(data_list):
                            if isinstance(m, dict) and m.get("role") == "assistant" and m.get("content"):
                                m["content"] = f"{m['content']}{scope_note}"
                                break
                        yield json.dumps(ev, ensure_ascii=False)
                        continue
                except Exception:
                    pass
            yield raw_event

    def run(
        self,
        user_query: str,
        history: Optional[list[dict]] = None,
    ) -> tuple[str, list[dict]]:
        """同步执行接口，供 CLI（main.py）或同步脚本调用。"""

        async def _collect() -> tuple[str, list[dict]]:
            chunks: list[str] = []
            final_messages: list[dict] = []
            async for raw in self.stream_run(user_query, history=history):
                event = json.loads(raw)
                if event.get("event") == "content":
                    chunks.append(event.get("data", ""))
                elif event.get("event") == "final_messages":
                    final_messages = event.get("data", [])
                elif event.get("event") == "error":
                    chunks.append(event.get("data", ""))
            return "".join(chunks), final_messages

        return asyncio.run(_collect())


@lru_cache()
def get_agent() -> TextToSQLAgent:
    """惰性获取 TextToSQLAgent 单例，避免 import 阶段初始化客户端与加载提示词。"""
    return TextToSQLAgent()


def __getattr__(name: str):
    if name == "agent":
        return get_agent()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

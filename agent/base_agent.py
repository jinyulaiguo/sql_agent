"""Text-to-SQL Agent 门面模块

组装 ContextBuilder、ToolRegistry 与 AgentRuntime，
对外提供统一的流式与同步交互接口。
"""

import asyncio
import json
from functools import lru_cache
from typing import AsyncGenerator, Optional

from loguru import logger
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from agent.context_builder import ContextBuilder
from agent.runtime import AgentRuntime
from agent.state import AgentState
from agent.tool_registry import ToolRegistry
from agent.tools import execute_sql_tool, get_schema_tool, list_tables_tool
from config.settings import get_settings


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

    async def stream_run(
        self,
        user_query: str,
        history: Optional[list[dict]] = None,
    ) -> AsyncGenerator[str, None]:
        """Agent 流式主入口：组装上下文后交由 AgentRuntime 驱动执行。"""
        logger.info(f"用户查询 (Stream): {user_query}")
        messages = self.context_builder.build_messages(user_query, history=history)
        state = AgentState(messages=messages)
        async for event in self.runtime.stream_run(messages, state=state):
            yield event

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

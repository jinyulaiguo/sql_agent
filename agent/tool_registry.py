"""Agent 工具注册中心与执行校验器

统一管理工具定义、Pydantic 参数模型、OpenAI JSON Schema 导出以及入参校验执行。
"""

import asyncio
import functools
import inspect
import json
from dataclasses import dataclass
from typing import Any, Callable

import anyio
from loguru import logger
from pydantic import BaseModel, ValidationError

from agent.cancellation import get_current_cancellation_handle
from agent.tracing import SpanType, start_span


@dataclass
class RegisteredTool:
    """已注册的工具元信息"""

    name: str
    description: str
    func: Callable[..., Any]
    args_schema: type[BaseModel]

    def to_openai_schema(self) -> dict[str, Any]:
        """转换为 OpenAI Function Calling 所需的工具定义格式。"""
        schema = self.args_schema.model_json_schema()
        schema.pop("title", None)
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": schema,
            },
        }


class ToolRegistry:
    """集中管理工具注册、Schema 导出与安全参数校验执行。"""

    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(
        self,
        name: str,
        description: str,
        args_schema: type[BaseModel],
        func: Callable[..., Any],
    ) -> None:
        """注册一个工具及其 Pydantic 参数模型。"""
        self._tools[name] = RegisteredTool(
            name=name,
            description=description,
            func=func,
            args_schema=args_schema,
        )

    def get(self, name: str) -> RegisteredTool | None:
        """按名称获取已注册工具。"""
        return self._tools.get(name)

    def to_openai_tools(self) -> list[dict[str, Any]]:
        """导出所有已注册工具的 OpenAI Schema 列表。"""
        return [tool.to_openai_schema() for tool in self._tools.values()]

    async def execute(
        self,
        name: str,
        raw_arguments: str,
        timeout_seconds: float | None = 15.0,
    ) -> tuple[str, dict[str, Any], bool]:
        """
        解析 JSON 参数、通过 Pydantic 校验并带超时保护地执行工具。

        Returns:
            tuple[str, dict, bool]: (执行结果字符串, 解析后的参数字典, 是否发生错误)
        """
        with start_span(
            SpanType.TOOL,
            f"tool:{name}",
            attributes={
                "gen_ai.tool.name": name,
                "tool.arguments": raw_arguments,
            },
        ) as tool_span:
            tool = self._tools.get(name)
            if not tool:
                err_msg = f"错误: 未知工具 '{name}'。"
                logger.error(f"❌ 未知工具: {name}")
                tool_span.mark_error(err_msg)
                return err_msg, {}, True

            try:
                parsed_args = json.loads(raw_arguments) if raw_arguments else {}
                if not isinstance(parsed_args, dict):
                    raise ValueError("工具参数必须是 JSON 对象")
            except (json.JSONDecodeError, ValueError) as e:
                err_msg = f"错误: 工具 {name} 的参数 JSON 解析失败 ({e})，请输出合法的 JSON 对象后重试。"
                logger.warning(err_msg)
                tool_span.mark_error(err_msg)
                return err_msg, {}, True

            try:
                validated = tool.args_schema.model_validate(parsed_args)
            except ValidationError as e:
                err_msg = f"错误: 工具 {name} 参数校验失败: {e}。请检查参数名称和类型后重试。"
                logger.warning(err_msg)
                tool_span.mark_error(err_msg)
                return err_msg, parsed_args, True

            kwargs = validated.model_dump()
            try:
                if inspect.iscoroutinefunction(tool.func):
                    coro = tool.func(**kwargs)
                else:
                    coro = anyio.to_thread.run_sync(functools.partial(tool.func, **kwargs))

                if timeout_seconds is not None and timeout_seconds > 0:
                    result = await asyncio.wait_for(coro, timeout=timeout_seconds)
                else:
                    result = await coro
                result_str = str(result)
                tool_span.set_attribute("tool.result_preview", result_str)
                if result_str.startswith("错误:"):
                    tool_span.mark_error(result_str, status="blocked")
                return result_str, kwargs, False
            except asyncio.CancelledError:
                cancel_handle = get_current_cancellation_handle()
                if cancel_handle is not None:
                    cancel_handle.kill_active_queries()
                tool_span.mark_error("工具执行被取消", status="cancelled")
                logger.warning(f"🛑 工具 {name} 因请求取消而中止")
                raise
            except TimeoutError:
                cancel_handle = get_current_cancellation_handle()
                if cancel_handle is not None and name == "execute_sql_tool":
                    cancel_handle.kill_active_queries()
                err_msg = f"工具执行超时（>{timeout_seconds}s），请简化查询或拆分子步骤后重试。"
                logger.error(f"⏱️ 工具 {name} 执行超时 (>{timeout_seconds}s)")
                tool_span.mark_error(err_msg, status="timeout")
                return err_msg, kwargs, True
            except Exception as e:
                err_msg = f"工具执行错误: {e}"
                logger.error(f"❌ 工具 {name} 执行失败: {e}")
                tool_span.mark_error(err_msg)
                return err_msg, kwargs, True

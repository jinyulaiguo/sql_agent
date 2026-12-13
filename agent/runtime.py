"""通用 Agent ReAct 异步流式执行引擎

负责驱动 LLM 推理、流式响应与 Tool Call 分片聚合、工具调用及运行期状态更新，
与具体业务 Prompt、工具实现解耦。
"""

import asyncio
import json
from typing import AsyncGenerator

from loguru import logger
from openai import AsyncOpenAI

from agent.budget import get_current_budget_tracker
from agent.cancellation import get_current_cancellation_handle
from agent.llm_adapter import LLMAdapter
from agent.state import AgentState
from agent.tool_registry import ToolRegistry


class AgentRuntime:
    """异步流式 ReAct 执行引擎"""

    def __init__(
        self,
        client: AsyncOpenAI,
        model: str,
        tool_registry: ToolRegistry,
        max_turns: int = 15,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        timeout: float = 30.0,
        tool_concurrency_limit: int = 5,
        tool_timeout_seconds: float = 15.0,
        max_tool_output_chars: int = 8000,
        llm_adapter: LLMAdapter | None = None,
    ) -> None:
        self.client = client
        self.model = model
        self.tool_registry = tool_registry
        self.max_turns = max_turns
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.tool_concurrency_limit = max(1, tool_concurrency_limit)
        self.tool_timeout_seconds = tool_timeout_seconds
        self.max_tool_output_chars = max(200, max_tool_output_chars)
        self.llm_adapter = llm_adapter

    def _get_adapter(self) -> LLMAdapter:
        if self.llm_adapter is not None:
            return self.llm_adapter
        return LLMAdapter(self.client)

    def _prepare_llm_messages(self, messages: list[dict]) -> list[dict]:
        """组装发往 LLM 的消息副本：仅在请求模型时截断超长 tool 输出，保留原状态与磁盘完整记录。"""
        prepared: list[dict] = []
        for msg in messages:
            if (
                msg.get("role") == "tool"
                and isinstance(msg.get("content"), str)
                and len(msg["content"]) > self.max_tool_output_chars
            ):
                truncated_msg = dict(msg)
                truncated_msg["content"] = (
                    msg["content"][: self.max_tool_output_chars]
                    + f"\n\n... [工具结果过长，已截断为前 {self.max_tool_output_chars} 字符（完整记录已保留）；请缩小查询范围或指定具体列名]"
                )
                prepared.append(truncated_msg)
            else:
                prepared.append(msg)
        return prepared

    async def _execute_tool_calls_batch(
        self,
        tool_calls: list[dict],
    ) -> list[tuple[dict, str, dict, bool]]:
        """使用 Semaphore 限流并发执行单轮多个 tool_calls，并保持原始返回顺序。"""
        tracker = get_current_budget_tracker()
        if tracker is not None:
            tracker.check_before_tool(len(tool_calls))

        semaphore = asyncio.Semaphore(self.tool_concurrency_limit)

        async def _run_one(tool_call: dict) -> tuple[dict, str, dict, bool]:
            function_name = tool_call["function"]["name"]
            arguments_str = tool_call["function"]["arguments"]
            async with semaphore:
                result, parsed_args, is_error = await self.tool_registry.execute(
                    function_name,
                    arguments_str,
                    timeout_seconds=self.tool_timeout_seconds,
                )
            return tool_call, result, parsed_args, is_error

        results = list(await asyncio.gather(*(_run_one(tc) for tc in tool_calls)))
        if tracker is not None:
            tracker.record_tool_call(len(tool_calls))
        return results

    async def _create_stream_with_retry(self, messages: list[dict], tools_schema: list[dict]):
        """通过统一 LLMAdapter 发起带超时、预算控制及兼容降级的流式请求。"""
        return await self._get_adapter().create_stream(
            model=self.model,
            messages=self._prepare_llm_messages(messages),
            tools=tools_schema,
            tool_choice="auto",
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            timeout=self.timeout,
        )

    async def stream_run(
        self,
        messages: list[dict],
        state: AgentState | None = None,
    ) -> AsyncGenerator[str, None]:
        """
        执行异步流式 ReAct 主循环。

        Yields:
            str: JSON 编码的事件字符串（content / tool / error / final_messages）
        """
        run_state = state or AgentState(messages=list(messages))
        if not run_state.messages:
            run_state.messages = list(messages)

        tools_schema = self.tool_registry.to_openai_tools()

        for turn in range(self.max_turns):
            cancel_handle = get_current_cancellation_handle()
            if cancel_handle is not None:
                cancel_handle.raise_if_cancelled()

            run_state.step_count = turn + 1
            logger.info(f"--- [Turn {run_state.step_count}] ---")
            logger.debug(
                f"LLM Input Messages: {json.dumps(run_state.messages, ensure_ascii=False, indent=2)}"
            )

            try:
                response = await self._create_stream_with_retry(run_state.messages, tools_schema)

                current_content = ""
                tool_calls_dict: dict[int, dict] = {}
                has_started_generating = False

                async for chunk in response:
                    if cancel_handle is not None:
                        cancel_handle.raise_if_cancelled()
                    if not has_started_generating:
                        logger.info("LLM 开始生成响应...")
                        has_started_generating = True

                    delta = chunk.choices[0].delta

                    if delta.content is not None:
                        current_content += delta.content
                        if delta.content:
                            yield json.dumps(
                                {"event": "content", "data": delta.content},
                                ensure_ascii=False,
                            )

                    if delta.tool_calls:
                        self._accumulate_tool_call_chunks(tool_calls_dict, delta.tool_calls)

                assistant_message: dict = {"role": "assistant"}
                if current_content:
                    assistant_message["content"] = current_content
                    preview = (
                        f"{current_content[:100]}..."
                        if len(current_content) > 100
                        else current_content
                    )
                    logger.info(f"LLM 文本输出: {preview}")

                if tool_calls_dict:
                    if current_content:
                        yield json.dumps({"event": "discard_turn_content"}, ensure_ascii=False)
                    tool_calls = list(tool_calls_dict.values())
                    assistant_message["tool_calls"] = tool_calls
                    assistant_message["content"] = None
                    run_state.messages.append(assistant_message)
                    yield json.dumps(
                        {"event": "message_append", "data": assistant_message},
                        ensure_ascii=False,
                    )

                    for tool_call in tool_calls:
                        function_name = tool_call["function"]["name"]
                        arguments_str = tool_call["function"]["arguments"]
                        logger.info(f"🔧 准备执行工具: {function_name} | 原始参数: {arguments_str}")
                        yield json.dumps(
                            {"event": "tool", "data": f"执行动作: {function_name}"},
                            ensure_ascii=False,
                        )

                    batch_results = await self._execute_tool_calls_batch(tool_calls)
                    for tool_call, result, parsed_args, is_error in batch_results:
                        function_name = tool_call["function"]["name"]
                        run_state.record_tool_call(function_name, parsed_args, is_error=is_error)
                        if function_name == "get_schema_tool" and not is_error:
                            run_state.fetched_tables.update(parsed_args.get("table_names", []))

                        preview_res = f"{result[:200]}..." if len(result) > 200 else result
                        logger.info(f"✅ 工具 {function_name} 执行结果: {preview_res}")

                        tool_msg = {
                            "role": "tool",
                            "tool_call_id": tool_call["id"],
                            "name": function_name,
                            "content": result,
                        }
                        run_state.messages.append(tool_msg)
                        yield json.dumps(
                            {"event": "message_append", "data": tool_msg},
                            ensure_ascii=False,
                        )

                    if run_state.consecutive_errors >= 3:
                        logger.warning("连续工具执行错误达到 3 次，触发熔断停止推理。")
                        yield json.dumps(
                            {
                                "event": "error",
                                "data": "连续多次查询失败，请尝试换一种表述或联系管理员检查数据表。",
                            },
                            ensure_ascii=False,
                        )
                        return

                    if len(run_state.tool_call_history) >= 3:
                        last_three = run_state.tool_call_history[-3:]
                        if last_three[0] == last_three[1] == last_three[2]:
                            logger.warning(f"检测到重复工具死循环 {last_three[0]}，触发熔断。")
                            yield json.dumps(
                                {
                                    "event": "error",
                                    "data": "检测到重复查询循环，已自动中止，请细化您的问题后重试。",
                                },
                                ensure_ascii=False,
                            )
                            return
                    continue

                run_state.messages.append(assistant_message)
                yield json.dumps(
                    {"event": "message_append", "data": assistant_message},
                    ensure_ascii=False,
                )
                logger.info("✨ Agent 完成推理过程。")
                yield json.dumps(
                    {"event": "final_messages", "data": run_state.messages},
                    ensure_ascii=False,
                )
                return

            except asyncio.CancelledError:
                logger.warning("Agent 流式任务被客户端取消。")
                if cancel_handle is not None:
                    cancel_handle.kill_active_queries()
                raise
            except Exception as e:
                logger.error(f"Agent 流式执行异常: {e}")
                yield json.dumps(
                    {
                        "event": "error",
                        "data": "抱歉，处理您的问题时发生了内部错误，请稍后重试。",
                    },
                    ensure_ascii=False,
                )
                return

        yield json.dumps(
            {"event": "error", "data": "达到最大推理轮数，未能生成最终回答。"},
            ensure_ascii=False,
        )

    @staticmethod
    def _accumulate_tool_call_chunks(tool_calls_dict: dict[int, dict], tool_call_chunks: list) -> None:
        """聚合流式返回的 tool_calls 分片，兼容后续 chunk 补传 id/name 的模型。"""
        for tc_chunk in tool_call_chunks:
            idx = tc_chunk.index
            if idx not in tool_calls_dict:
                tool_calls_dict[idx] = {
                    "id": tc_chunk.id or "",
                    "type": "function",
                    "function": {
                        "name": (tc_chunk.function.name if tc_chunk.function else "") or "",
                        "arguments": "",
                    },
                }
            else:
                if tc_chunk.id and not tool_calls_dict[idx]["id"]:
                    tool_calls_dict[idx]["id"] = tc_chunk.id
                if tc_chunk.function and tc_chunk.function.name and not tool_calls_dict[idx]["function"]["name"]:
                    tool_calls_dict[idx]["function"]["name"] = tc_chunk.function.name

            if tc_chunk.function and tc_chunk.function.arguments:
                tool_calls_dict[idx]["function"]["arguments"] += tc_chunk.function.arguments

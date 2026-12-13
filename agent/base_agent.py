"""Text-to-SQL Agent 门面与 Outer Workflow 状态机编排模块

外层采用显式 State Machine（WorkflowNode）+ Routing + Parallelization 骨架：
- Loop 1（IntentResolutionLoop）：结合 RBAC 过滤后的 Schema RAG 与指标字典消除歧义，产出冻结 IntentSpec；
- Human-in-the-Loop（WAIT_USER_CONFIRM）：必要时持久化 pending_intent 挂起并等待用户选择；
- Loop 2（QueryExecutionLoop）：消费只读 IntentSpec，执行有界状态循环与 7 类错误定向诊断恢复。
"""

import asyncio
from dataclasses import dataclass, field
from functools import lru_cache
import inspect
import json
from typing import Any, AsyncGenerator, Optional
import uuid

import anyio
from loguru import logger
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from agent.budget import (
    BudgetPolicy,
    BudgetTracker,
    bind_budget_tracker,
    get_current_budget_tracker,
)
from agent.cancellation import get_current_cancellation_handle
from agent.checkpoint import get_incoming_checkpoint
from agent.context_builder import ContextBuilder
from agent.contracts import ChartPlan, ExecutionOutcome, IntentSpec, WorkflowNode
from agent.execution_loop import QueryExecutionLoop
from agent.llm_adapter import LLMAdapter
from agent.tracing import SpanType, get_current_span_id, get_current_trace_session_id, start_span
from db.message_log_store import message_log_store
from exceptions import BudgetExceededError
from agent.intent_router import (
    IntentDecision,
    IntentResolutionLoop,
    IntentResolutionResult,
    IntentRoute,
    IntentRouter,
)
from agent.runtime import AgentRuntime
from agent.tool_registry import ToolRegistry
from agent.tools import (
    emit_chart_tool,
    execute_sql_tool,
    get_schema_tool,
    list_tables_tool,
    read_history_tool_result_tool,
    run_python_analysis_tool,
)
from config.settings import get_settings
from rag.retriever import get_retriever
from security.context import (
    ActiveResultMeta,
    clear_pending_intent,
    get_incoming_active_result,
    get_incoming_pending_intent,
    get_recorded_active_result,
    record_active_result,
    record_pending_intent,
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


class ReadHistoryToolResultArgs(BaseModel):
    tool_call_id: str = Field(
        ...,
        description="The tool_call_id recorded in <working_memory_tools>.",
    )
    offset: int = Field(
        default=0,
        description="Optional character offset for paginated reading.",
    )


class EmitChartArgs(BaseModel):
    dataset_id: str = Field(
        ...,
        description="Dataset ID returned by execute_sql_tool (e.g. 'df_1').",
    )
    chart_type: str = Field(
        ...,
        description="Chart type: 'bar', 'line', 'pie', or 'scatter'.",
    )
    title: str = Field(
        ...,
        description="Concise Chinese title for the chart.",
    )
    x_field: str = Field(
        ...,
        description="Column name in the dataset for X-axis or category dimension.",
    )
    y_fields: list[str] = Field(
        ...,
        description="One or more numeric column names in the dataset for Y-axis.",
    )
    series_field: Optional[str] = Field(
        default=None,
        description="Optional column name for multi-series grouping.",
    )


class RunPythonAnalysisArgs(BaseModel):
    dataset_ids: list[str] = Field(
        ...,
        description="List of existing dataset IDs (e.g. ['df_1', 'df_2']) to pass into the sandbox.",
    )
    python_code: str = Field(
        ...,
        description="Restricted pandas/numpy calculation code that assigns the final DataFrame to `result_df`.",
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
    registry.register(
        name="read_history_tool_result_tool",
        description="Read full historical tool output from session logs by tool_call_id when status=ok and not expired.",
        args_schema=ReadHistoryToolResultArgs,
        func=read_history_tool_result_tool,
    )
    registry.register(
        name="emit_chart_tool",
        description=(
            "Bind an already-fetched dataset_id to a visualization chart for frontend rendering. "
            "Use this ONLY after execute_sql_tool or run_python_analysis_tool succeeds in chart mode."
        ),
        args_schema=EmitChartArgs,
        func=emit_chart_tool,
    )
    registry.register(
        name="run_python_analysis_tool",
        description=(
            "Run restricted pandas/numpy calculations (e.g., YoY/MoM growth, percentage share, multi-dataset merge) "
            "on existing datasets (df_1, df_2...) in an isolated sandbox and store the result as a new dataset_id (py_1...)."
        ),
        args_schema=RunPythonAnalysisArgs,
        func=run_python_analysis_tool,
    )
    return registry


@dataclass
class WorkflowContext:
    """Outer Workflow 状态机运行上下文"""

    user_query: str
    history: Optional[list[dict]] = None
    active_result: Optional[ActiveResultMeta] = None
    pending_intent: Optional[IntentSpec] = None
    node: WorkflowNode = WorkflowNode.INIT_AND_FAST_GATE
    domain_summary: dict[str, list[str]] = field(default_factory=lambda: {"business": []})
    allowed_tables: Optional[frozenset[str]] = None
    prewarm_tables: list[str] = field(default_factory=list)
    resolution: Optional[IntentResolutionResult] = None
    intent_spec: Optional[IntentSpec] = None
    execution_outcome: Optional[ExecutionOutcome] = None
    terminal_decision: Optional[IntentDecision] = None


class TextToSQLAgent:
    """Text-to-SQL Outer Workflow 状态机门面类"""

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
        self.intent_loop = IntentResolutionLoop(router=self.intent_router)
        settings = get_settings()
        self.runtime = AgentRuntime(
            client=self.client,
            model=self.model,
            tool_registry=self.tool_registry,
            max_tokens=settings.llm_max_tokens if settings.llm_max_tokens > 0 else None,
        )
        self.execution_loop = QueryExecutionLoop(
            runtime=self.runtime,
            context_builder=self.context_builder,
        )

    @property
    def few_shot_examples(self) -> list[dict]:
        """兼容外部读取 Few-Shot 示例列表。"""
        return self.context_builder.few_shot_examples

    def _construct_system_prompt(self) -> str:
        """兼容外部调用的系统提示词构建方法。"""
        return self.context_builder.construct_system_prompt()

    async def _retrieve_schemas_safe(
        self,
        query: str,
        allowed_tables: Optional[frozenset[str]],
    ) -> list[str]:
        try:
            return await anyio.to_thread.run_sync(
                lambda: get_retriever().retrieve_related_schemas(
                    query, n_results=5, allowed_tables=allowed_tables
                )
            )
        except Exception as e:
            logger.debug(f"Schema RAG 检索跳过: {e}")
            return []

    async def _stream_branch_b_reprocess(
        self,
        decision: IntentDecision,
        active_result: ActiveResultMeta,
        history: Optional[list[dict]],
        raw_user_query: str,
    ) -> AsyncGenerator[str, None]:
        """分支 B：基于上一轮查询结果做纯文本再加工（严格诚实声明是否截断）。"""
        yield json.dumps(
            {"event": "thought", "data": "基于上一轮查询结果进行分析..."},
            ensure_ascii=False,
        )
        if active_result.is_truncated:
            data_header = (
                f"【上一轮查询结果样本（注意：仅展示前 {active_result.row_count} 行，完整结果已被截断）】"
            )
            truncation_rule = (
                "由于结果已被截断，严禁基于此样本做全局总计、全局平均值或全量排名断言；"
                "仅可针对当前可见样本做解释或趋势观察，并在回答中明确提示用户“当前仅基于部分样本分析”。"
            )
        else:
            data_header = f"【上一轮完整查询结果（共 {active_result.row_count} 行，未截断）】"
            truncation_rule = "请仅根据上述完整结果回答追问，禁止编造表中不存在的数据。"

        source_block = (
            f"【上一轮原始问题】\n{active_result.source_query}\n\n"
            if active_result.source_query
            else ""
        )
        prompt = (
            f"你是一个专业的数据分析师。{truncation_rule}\n\n"
            f"{source_block}"
            f"{data_header}\n"
            f"{active_result.preview_markdown}\n\n"
            f"【用户追问】\n{decision.rewritten_query or raw_user_query}"
        )
        try:
            adapter = getattr(self, "llm_adapter", None) or LLMAdapter(self.client)
            resp = await adapter.create_completion(
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0,
                max_tokens=1500,
                timeout=30.0,
            )
            answer = (resp.choices[0].message.content or "").strip() if resp.choices else ""
            if not answer:
                answer = "已完成结果分析，暂无更多补充说明。"
        except BudgetExceededError as e:
            logger.warning(f"分支 B 再加工触及预算上限 [{e.dimension}]: {e}")
            answer = f"本次查询已达到单次预算上限（{e}），建议缩小问题范围后重试。"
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
        output_level: str = "text",
        action_type: str = "default",
        action_payload: Optional[dict[str, Any]] = None,
    ) -> AsyncGenerator[str, None]:
        """Outer Workflow 状态机流式主入口：控制 Loop 1、挂起确认与 Loop 2 调度。"""
        if get_current_budget_tracker() is None:
            fallback_tracker = BudgetTracker(policy=BudgetPolicy.from_settings(get_settings()))
            with bind_budget_tracker(fallback_tracker):
                async for ev in self._run_workflow_stream(
                    user_query=user_query,
                    history=history,
                    active_result=active_result,
                    output_level=output_level,
                    action_type=action_type,
                    action_payload=action_payload,
                ):
                    yield ev
            return

        async for ev in self._run_workflow_stream(
            user_query=user_query,
            history=history,
            active_result=active_result,
            output_level=output_level,
            action_type=action_type,
            action_payload=action_payload,
        ):
            yield ev

    async def _run_workflow_stream(
        self,
        user_query: str,
        history: Optional[list[dict]] = None,
        active_result: Optional[ActiveResultMeta] = None,
        output_level: str = "text",
        action_type: str = "default",
        action_payload: Optional[dict[str, Any]] = None,
    ) -> AsyncGenerator[str, None]:
        if get_current_span_id():
            async for ev in self._run_workflow_stream_inner(
                user_query=user_query,
                history=history,
                active_result=active_result,
                output_level=output_level,
                action_type=action_type,
                action_payload=action_payload,
            ):
                yield ev
            return

        with start_span(
            SpanType.WORKFLOW,
            "agent_stream_run",
            attributes={"user_query": user_query, "output_level": output_level},
        ):
            async for ev in self._run_workflow_stream_inner(
                user_query=user_query,
                history=history,
                active_result=active_result,
                output_level=output_level,
                action_type=action_type,
                action_payload=action_payload,
            ):
                yield ev

    async def _run_workflow_stream_inner(
        self,
        user_query: str,
        history: Optional[list[dict]] = None,
        active_result: Optional[ActiveResultMeta] = None,
        output_level: str = "text",
        action_type: str = "default",
        action_payload: Optional[dict[str, Any]] = None,
    ) -> AsyncGenerator[str, None]:
        """Outer Workflow 内部执行体，统一捕获 BudgetExceededError。"""
        record_active_result(None)
        if active_result is None:
            active_result = get_incoming_active_result()

        pending_spec: Optional[IntentSpec] = None
        raw_pending = get_incoming_pending_intent()
        if raw_pending:
            try:
                pending_spec = IntentSpec.model_validate(raw_pending)
            except Exception:
                pending_spec = None

        policy = get_current_policy()
        domain_summary = (
            policy.get_domain_summary() if policy is not None else {"business": []}
        )
        allowed_tables = policy.allowed_tables if policy is not None else None

        intent_loop = getattr(self, "intent_loop", None) or IntentResolutionLoop(
            router=self.intent_router
        )
        execution_loop = getattr(self, "execution_loop", None) or QueryExecutionLoop(
            runtime=self.runtime,
            context_builder=self.context_builder,
        )

        incoming_checkpoint = get_incoming_checkpoint()

        ctx = WorkflowContext(
            user_query=user_query,
            history=history,
            active_result=active_result,
            pending_intent=pending_spec,
            domain_summary=domain_summary,
            allowed_tables=allowed_tables,
        )

        while ctx.node != WorkflowNode.END:
            cancel_handle = get_current_cancellation_handle()
            if cancel_handle is not None:
                cancel_handle.raise_if_cancelled()

            if ctx.node == WorkflowNode.INIT_AND_FAST_GATE:
                if incoming_checkpoint is not None:
                    ctx.intent_spec = incoming_checkpoint.intent_spec
                    yield json.dumps(
                        {
                            "event": "thought",
                            "data": f"正在从第 {incoming_checkpoint.execution_state.iteration} 步断点恢复执行...",
                        },
                        ensure_ascii=False,
                    )
                    ctx.node = WorkflowNode.EXECUTION_LOOP
                    continue

                if not self.settings.enable_intent_router:
                    from agent.intent_router import infer_chart_plan

                    norm_level = output_level if output_level in ("text", "chart", "report") else "text"
                    ctx.intent_spec = IntentSpec(
                        original_question=ctx.user_query,
                        rewritten_query=ctx.user_query,
                        rag_query=ctx.user_query,
                        output_level=norm_level,  # type: ignore[arg-type]
                        chart_plan=(
                            infer_chart_plan(ctx.user_query, action_type, action_payload)
                            if norm_level == "chart"
                            else None
                        ),
                        action_type=action_type,
                        action_payload=action_payload,
                        confirmed=True,
                        confirmation_source="auto_clear",
                    )
                    ctx.node = WorkflowNode.EXECUTION_LOOP
                    continue

                if ctx.pending_intent is None:
                    l1 = self.intent_router.classify_l1(ctx.user_query)
                    if l1 is not None:
                        ctx.terminal_decision = l1
                        ctx.node = WorkflowNode.TERMINAL_OUT
                        continue

                if output_level == "report":
                    sid = get_current_trace_session_id()
                    history_charts = (
                        await message_log_store.aget_session_charts(sid) if sid else []
                    )
                    if action_type == "report_confirm":
                        picked_ids = list(
                            (action_payload or {}).get("chart_ids") or []
                        )
                        picked_set = set(str(cid) for cid in picked_ids)
                        selected_summaries = []
                        for ch in history_charts:
                            cid = str(ch.get("chart_id") or "")
                            if not picked_set or cid in picked_set:
                                selected_summaries.append(
                                    {
                                        "chart_id": cid,
                                        "title": ch.get("title"),
                                        "chart_type": ch.get("chart_type"),
                                        "x_field": ch.get("x_field"),
                                        "y_fields": ch.get("y_fields"),
                                        "row_count": len(ch.get("data") or []),
                                        "sample_rows": (ch.get("data") or [])[:20],
                                    }
                                )
                        merged_payload = dict(action_payload or {})
                        merged_payload["selected_charts_summary"] = selected_summaries
                        ctx.intent_spec = IntentSpec(
                            original_question=ctx.user_query,
                            rewritten_query=ctx.user_query or "整合已选图表生成完整分析报告",
                            rag_query=ctx.user_query,
                            task_mode="report",
                            output_level="report",
                            selected_chart_ids=picked_ids,
                            action_type="report_confirm",
                            action_payload=merged_payload,
                            confirmed=True,
                            confirmation_source="user_confirmed",
                            reason_code="report_charts_confirmed",
                        )
                        ctx.node = WorkflowNode.EXECUTION_LOOP
                        continue
                    elif history_charts:
                        summary_list = [
                            {
                                "chart_id": str(ch.get("chart_id") or ""),
                                "title": str(ch.get("title") or "未命名图表"),
                                "chart_type": str(ch.get("chart_type") or "bar"),
                                "x_field": str(ch.get("x_field") or ""),
                                "y_fields": list(ch.get("y_fields") or []),
                                "data_points": len(ch.get("data") or []),
                            }
                            for ch in history_charts
                        ]
                        yield json.dumps(
                            {
                                "event": "report_pick",
                                "data": {
                                    "question": ctx.user_query,
                                    "charts": summary_list,
                                },
                            },
                            ensure_ascii=False,
                        )
                        reply = (
                            f"已为你提取本会话历史生成的 **{len(summary_list)}** 张图表，"
                            "请在下方勾选要纳入报告的内容并点击确认生成。"
                        )
                        yield json.dumps({"event": "content", "data": reply}, ensure_ascii=False)
                        yield json.dumps(
                            {
                                "event": "message_append",
                                "data": {"role": "assistant", "content": reply},
                            },
                            ensure_ascii=False,
                        )
                        final_msgs = list(ctx.history or []) + [
                            {"role": "user", "content": ctx.user_query},
                            {"role": "assistant", "content": reply},
                        ]
                        yield json.dumps(
                            {"event": "final_messages", "data": final_msgs},
                            ensure_ascii=False,
                        )
                        ctx.node = WorkflowNode.END
                        continue

                if (
                    output_level == "chart"
                    and action_type == "add_chart"
                    and ctx.active_result is not None
                    and ctx.active_result.rows
                ):
                    from agent.intent_router import infer_chart_plan

                    cached_payload = dict(action_payload or {})
                    cached_payload["cached_dataset"] = {
                        "columns": list(ctx.active_result.columns),
                        "rows": list(ctx.active_result.rows),
                        "source_query": ctx.active_result.source_query,
                    }
                    ctx.intent_spec = IntentSpec(
                        original_question=ctx.active_result.source_query or ctx.user_query,
                        rewritten_query=ctx.active_result.source_query or ctx.user_query,
                        rag_query="",
                        output_level="chart",
                        chart_plan=infer_chart_plan(
                            ctx.active_result.source_query or ctx.user_query,
                            action_type="add_chart",
                            action_payload=action_payload,
                        ),
                        action_type="add_chart",
                        action_payload=cached_payload,
                        confirmed=True,
                        confirmation_source="user_confirmed",
                        reason_code="add_chart_reuse_active_result",
                    )
                    ctx.node = WorkflowNode.EXECUTION_LOOP
                    continue

                ctx.node = WorkflowNode.PREWARM_AND_ROUTE
                continue

            if ctx.node == WorkflowNode.PREWARM_AND_ROUTE:
                yield json.dumps({"event": "thought", "data": "正在理解问题..."}, ensure_ascii=False)
                should_prewarm = not ctx.history and ctx.pending_intent is None
                resolve_kwargs: dict[str, Any] = {
                    "user_query": ctx.user_query,
                    "history": ctx.history,
                    "domain_summary": ctx.domain_summary,
                    "allowed_tables": ctx.allowed_tables,
                    "active_result": ctx.active_result,
                    "pending_intent": ctx.pending_intent,
                }
                try:
                    resolve_sig = inspect.signature(intent_loop.resolve)
                    if "output_level" in resolve_sig.parameters:
                        resolve_kwargs["output_level"] = output_level
                    if "action_type" in resolve_sig.parameters:
                        resolve_kwargs["action_type"] = action_type
                    if "action_payload" in resolve_sig.parameters:
                        resolve_kwargs["action_payload"] = action_payload
                except (TypeError, ValueError):
                    pass

                try:
                    if should_prewarm:
                        ctx.resolution, ctx.prewarm_tables = await asyncio.gather(
                            intent_loop.resolve(**resolve_kwargs),
                            self._retrieve_schemas_safe(ctx.user_query, ctx.allowed_tables),
                        )
                    else:
                        ctx.resolution = await intent_loop.resolve(**resolve_kwargs)
                except BudgetExceededError as e:
                    logger.warning(f"Loop 1 意图路由触及预算上限 [{e.dimension}]: {e}")
                    yield json.dumps(
                        {
                            "event": "error",
                            "data": f"本次查询已达到单次预算上限（{e}），请缩小问题范围后重试。",
                        },
                        ensure_ascii=False,
                    )
                    return
                ctx.node = WorkflowNode.INTENT_LOOP
                continue

            if ctx.node == WorkflowNode.INTENT_LOOP:
                res = ctx.resolution
                assert res is not None
                if ctx.pending_intent is not None:
                    clear_pending_intent()

                if res.action == "TERMINAL":
                    ctx.terminal_decision = res.decision
                    ctx.node = WorkflowNode.TERMINAL_OUT
                elif res.action == "REPROCESS":
                    ctx.node = WorkflowNode.REPROCESS_OUT
                elif res.action == "CHANGE_CHART":
                    ctx.node = WorkflowNode.CHANGE_CHART_OUT
                elif res.action == "NEED_CONFIRM" and res.intent_spec is not None:
                    if not res.intent_spec.schema_candidates:
                        rag_q = res.intent_spec.rag_query or ctx.user_query
                        candidates = ctx.prewarm_tables or await self._retrieve_schemas_safe(
                            rag_q, ctx.allowed_tables
                        )
                        res.intent_spec = res.intent_spec.model_copy(
                            update={"schema_candidates": candidates}
                        )
                    ctx.intent_spec = res.intent_spec
                    ctx.node = WorkflowNode.WAIT_USER_CONFIRM
                else:
                    assert res.intent_spec is not None
                    rag_q = (res.intent_spec.rag_query or "").strip()
                    candidates = list(ctx.prewarm_tables)
                    if rag_q and (rag_q != ctx.user_query.strip() or not candidates):
                        refreshed = await self._retrieve_schemas_safe(rag_q, ctx.allowed_tables)
                        if refreshed:
                            candidates = refreshed
                    ctx.intent_spec = res.intent_spec.model_copy(
                        update={"schema_candidates": candidates}
                    )
                    ctx.node = WorkflowNode.EXECUTION_LOOP
                continue

            if ctx.node == WorkflowNode.WAIT_USER_CONFIRM:
                spec = ctx.intent_spec
                assert spec is not None
                record_pending_intent(spec.model_dump())
                confirm_payload = {
                    "question": spec.rewritten_query or spec.original_question,
                    "options": spec.clarify_options,
                    "schema_candidates": spec.schema_candidates,
                    "business_definitions": spec.business_definitions,
                }
                yield json.dumps(
                    {"event": "intent_confirm", "data": confirm_payload},
                    ensure_ascii=False,
                )
                reply = self.intent_router.render_terminal_reply(
                    IntentDecision(
                        route=IntentRoute.TERMINATE_A3_HARD_CLARIFY,
                        clarify_options=spec.clarify_options,
                    ),
                    ctx.domain_summary,
                )
                yield json.dumps({"event": "content", "data": reply}, ensure_ascii=False)
                yield json.dumps(
                    {
                        "event": "message_append",
                        "data": {"role": "assistant", "content": reply},
                    },
                    ensure_ascii=False,
                )
                final_msgs = list(ctx.history or []) + [
                    {"role": "user", "content": ctx.user_query},
                    {"role": "assistant", "content": reply},
                ]
                yield json.dumps({"event": "final_messages", "data": final_msgs}, ensure_ascii=False)
                ctx.node = WorkflowNode.END
                continue

            if ctx.node == WorkflowNode.TERMINAL_OUT:
                decision = ctx.terminal_decision or IntentDecision(
                    route=IntentRoute.TERMINATE_A1_CHAT_OOD
                )
                reply = self.intent_router.render_terminal_reply(decision, ctx.domain_summary)
                yield json.dumps({"event": "content", "data": reply}, ensure_ascii=False)
                yield json.dumps(
                    {
                        "event": "message_append",
                        "data": {"role": "assistant", "content": reply},
                    },
                    ensure_ascii=False,
                )
                final_msgs = list(ctx.history or []) + [
                    {"role": "user", "content": ctx.user_query},
                    {"role": "assistant", "content": reply},
                ]
                yield json.dumps({"event": "final_messages", "data": final_msgs}, ensure_ascii=False)
                ctx.node = WorkflowNode.END
                continue

            if ctx.node == WorkflowNode.REPROCESS_OUT:
                assert ctx.resolution is not None and ctx.active_result is not None
                async for ev in self._stream_branch_b_reprocess(
                    decision=ctx.resolution.decision,
                    active_result=ctx.active_result,
                    history=ctx.history,
                    raw_user_query=ctx.user_query,
                ):
                    yield ev
                ctx.node = WorkflowNode.END
                continue

            if ctx.node == WorkflowNode.CHANGE_CHART_OUT:
                assert ctx.resolution is not None
                from agent.intent_router import infer_chart_plan

                target_type = (
                    ctx.resolution.decision.target_chart_type
                    or infer_chart_plan(ctx.user_query).chart_type
                )
                sid = get_current_trace_session_id()
                history_charts = (
                    await message_log_store.aget_session_charts(sid) if sid else []
                )

                if history_charts:
                    last_chart = dict(history_charts[-1])
                    new_chart = {
                        **last_chart,
                        "chart_id": uuid.uuid4().hex[:10],
                        "chart_type": target_type,
                    }
                    yield json.dumps(
                        {"event": "chart", "data": new_chart},
                        ensure_ascii=False,
                        default=str,
                    )
                    label_map = {
                        "line": "折线图",
                        "bar": "柱状图",
                        "pie": "饼图",
                        "scatter": "散点图",
                    }
                    reply = (
                        f"已为你将图表切换为**{label_map.get(target_type, target_type)}**展示"
                        "（复用当前数据集，无需重新查库）。"
                    )
                    next_actions = QueryExecutionLoop._build_next_actions(
                        IntentSpec(original_question=ctx.user_query, output_level="chart"),
                        [new_chart],
                    )
                    yield json.dumps(
                        {"event": "next_actions", "data": next_actions},
                        ensure_ascii=False,
                    )
                    yield json.dumps({"event": "content", "data": reply}, ensure_ascii=False)
                    yield json.dumps(
                        {
                            "event": "message_append",
                            "data": {"role": "assistant", "content": reply},
                        },
                        ensure_ascii=False,
                    )
                    final_msgs = list(ctx.history or []) + [
                        {"role": "user", "content": ctx.user_query},
                        {"role": "assistant", "content": reply},
                    ]
                    yield json.dumps(
                        {"event": "final_messages", "data": final_msgs},
                        ensure_ascii=False,
                    )
                    ctx.node = WorkflowNode.END
                    continue

                if ctx.active_result is not None and ctx.active_result.rows:
                    ctx.intent_spec = IntentSpec(
                        original_question=ctx.active_result.source_query or ctx.user_query,
                        rewritten_query=ctx.active_result.source_query or ctx.user_query,
                        rag_query="",
                        output_level="chart",
                        chart_plan=ChartPlan(
                            chart_type=target_type,
                            reason=f"自然语言指定转为 {target_type} 展示",
                        ),
                        action_type="add_chart",
                        action_payload={
                            "cached_dataset": {
                                "columns": list(ctx.active_result.columns),
                                "rows": list(ctx.active_result.rows),
                                "source_query": ctx.active_result.source_query,
                            }
                        },
                        confirmed=True,
                        confirmation_source="user_confirmed",
                        reason_code="nl_change_chart_reuse_active_result",
                    )
                else:
                    ctx.intent_spec = IntentSpec(
                        original_question=ctx.user_query,
                        rewritten_query=ctx.resolution.decision.rewritten_query or ctx.user_query,
                        rag_query=ctx.resolution.decision.rag_query or ctx.user_query,
                        output_level="chart",
                        chart_plan=ChartPlan(chart_type=target_type),
                        confirmed=True,
                        confirmation_source="auto_clear",
                        reason_code="nl_change_chart_fallback_query",
                    )
                ctx.node = WorkflowNode.EXECUTION_LOOP
                continue

            if ctx.node == WorkflowNode.EXECUTION_LOOP:
                assert ctx.intent_spec is not None
                assumed_scope = ctx.intent_spec.assumed_scope

                def _capture_outcome(outcome: ExecutionOutcome) -> None:
                    ctx.execution_outcome = outcome

                resume_cp = incoming_checkpoint
                incoming_checkpoint = None
                exec_kwargs: dict[str, Any] = {
                    "intent": ctx.intent_spec,
                    "history": ctx.history,
                    "on_outcome": _capture_outcome,
                }
                if resume_cp is not None:
                    exec_kwargs["resume_checkpoint"] = resume_cp

                async for raw_event in execution_loop.stream_execute(**exec_kwargs):
                    if assumed_scope:
                        try:
                            ev = json.loads(raw_event)
                            if ev.get("event") == "final_messages" and isinstance(
                                ev.get("data"), list
                            ):
                                scope_note = f"\n\n> **口径说明**：{assumed_scope}"
                                yield json.dumps(
                                    {"event": "content", "data": scope_note},
                                    ensure_ascii=False,
                                )
                                data_list = ev["data"]
                                for m in reversed(data_list):
                                    if (
                                        isinstance(m, dict)
                                        and m.get("role") == "assistant"
                                        and m.get("content")
                                    ):
                                        m["content"] = f"{m['content']}{scope_note}"
                                        break
                                yield json.dumps(ev, ensure_ascii=False)
                                continue
                        except Exception:
                            pass
                    yield raw_event
                latest_meta = get_recorded_active_result()
                if latest_meta is not None and not latest_meta.source_query:
                    record_active_result(
                        ActiveResultMeta(
                            columns=latest_meta.columns,
                            row_count=latest_meta.row_count,
                            is_truncated=latest_meta.is_truncated,
                            preview_markdown=latest_meta.preview_markdown,
                            source_query=ctx.intent_spec.rewritten_query or ctx.user_query,
                            rows=latest_meta.rows,
                        )
                    )
                ctx.node = WorkflowNode.END
                continue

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

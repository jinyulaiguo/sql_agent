"""Loop 2：查询执行与定向错误诊断循环（Query Execution Loop）

消费 Loop 1 产出的只读 IntentSpec，在受控预算内完成：
SCHEMA_RETRIEVE -> QUERY_PLAN -> SQL_GENERATE -> SQL_VALIDATE -> SQL_EXECUTE -> RESULT_VALIDATE
并在失败时通过 ERROR_DIAGNOSE 进行 7 类错误分类与定向恢复，严防盲目重试与死循环。
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
import re
from typing import AsyncGenerator, Callable
import uuid

from loguru import logger
from pydantic import BaseModel

from agent.budget import get_current_budget_tracker, get_current_trace_id
from agent.cancellation import get_current_cancellation_handle
from agent.checkpoint import (
    record_checkpoint_clear,
    record_checkpoint_save,
    repair_checkpoint_messages,
)
from agent.context_builder import ContextBuilder
from agent.contracts import (
    BreakpointType,
    ExecutionCheckpoint,
    ExecutionErrorType,
    ExecutionOutcome,
    ExecutionStatus,
    ExecutionStep,
    IntentSpec,
    QueryExecutionState,
    WorkflowNode,
)
from agent.runtime import AgentRuntime
from agent.state import AgentState
from exceptions import BudgetExceededError
from security.context import (
    bind_execution_artifacts,
    get_current_chart_collector,
    get_current_dataset_registry,
    get_current_export_collector,
    get_recorded_active_result,
)

_ERR_TABLE_NOT_FOUND_RE = re.compile(
    r"(1146|doesn't exist|no such table|table\s+['`\w.]+\s+not found|未知表|表不存在)",
    re.IGNORECASE,
)
_ERR_COLUMN_NOT_FOUND_RE = re.compile(
    r"(1054|unknown column|no such column|字段不存在|列不存在)",
    re.IGNORECASE,
)
_ERR_JOIN_RE = re.compile(
    r"(not unique table/alias|ambiguous|foreign key|join\s+error|关联关系|column .* in field list is ambiguous)",
    re.IGNORECASE,
)
_ERR_SYNTAX_RE = re.compile(
    r"(1064|you have an error in your sql syntax|parseerror|sqlglot|语法错误|syntax error)",
    re.IGNORECASE,
)
_ERR_METRIC_LOGIC_RE = re.compile(
    r"(1055|only_full_group_by|invalid use of group|division by zero|group by)",
    re.IGNORECASE,
)
_ERR_TIMEOUT_RE = re.compile(
    r"(timeout|timed out|max_execution_time|2013|3024|查询超时)",
    re.IGNORECASE,
)
_ERR_PERMISSION_RE = re.compile(
    r"(安全拦截|未授权|权限|permission denied|forbidden|禁止访问)",
    re.IGNORECASE,
)


class ErrorDiagnosisResult(BaseModel):
    """单次执行错误诊断结论与定向恢复动作"""

    error_type: ExecutionErrorType
    diagnosis: str
    target_step: ExecutionStep
    recovery_hint: str
    terminal_status: ExecutionStatus | None = None


class QueryExecutionLoop:
    """Loop 2：有界查询执行与定向错误诊断循环"""

    def __init__(
        self,
        runtime: AgentRuntime,
        context_builder: ContextBuilder,
        max_iterations: int = 8,
        max_same_error_repeat: int = 2,
    ) -> None:
        self.runtime = runtime
        self.context_builder = context_builder
        self.max_iterations = max(2, max_iterations)
        self.max_same_error_repeat = max(1, max_same_error_repeat)

    @staticmethod
    def build_contract_prompt(intent: IntentSpec) -> str:
        """将权威口径与参考上下文通过 XML 标签物理隔离，避免与不可信用户输入混淆。"""
        context_parts: list[str] = []
        if intent.schema_candidates:
            context_parts.append(
                f"  <candidate_tables>{', '.join(intent.schema_candidates)}</candidate_tables>"
            )
        if intent.rag_query:
            context_parts.append(
                f"  <rag_query hint=\"如需再次调用 list_tables_tool 可优先使用\">{intent.rag_query}</rag_query>"
            )
        if intent.business_definitions:
            defs_text = "; ".join(
                f"{d.get('name')}={d.get('formula')} ({d.get('description', '')})"
                for d in intent.business_definitions
            )
            context_parts.append(
                f"  <business_metrics rule=\"权威计算口径，必须严格遵守\">{defs_text}</business_metrics>"
            )
        if intent.assumed_scope:
            context_parts.append(
                f"  <assumed_scope rule=\"按此默认业务口径统计，并在最终回答中显式告知用户\">{intent.assumed_scope}</assumed_scope>"
            )
        if intent.output_level == "chart":
            cached_ds = (
                (intent.action_payload or {}).get("cached_dataset")
                if isinstance(intent.action_payload, dict)
                else None
            )
            plan_desc = ""
            if intent.chart_plan is not None:
                plan_desc = (
                    f"推荐图表类型={intent.chart_plan.chart_type}，原因={intent.chart_plan.reason}"
                    + (f"，建议X轴={intent.chart_plan.suggested_x}" if intent.chart_plan.suggested_x else "")
                    + (f"，建议Y轴={intent.chart_plan.suggested_y}" if intent.chart_plan.suggested_y else "")
                )
            if cached_ds:
                context_parts.append(
                    "  <output_mode level=\"chart\">\n"
                    f"    {plan_desc}\n"
                    f"    <reused_dataset id=\"df_1\" columns=\"{cached_ds.get('columns')}\" rows=\"{len(cached_ds.get('rows') or [])}\" />\n"
                    "    执行规则：1) 上轮结果已自动加载为 df_1，**严禁重新调用 list_tables_tool / get_schema_tool / execute_sql_tool 查库**；"
                    "2) 直接调用 emit_chart_tool 绑定 dataset_id='df_1' 与字段映射生成前端图表；"
                    "3) 完成后输出简短文字说明即可。\n"
                    "  </output_mode>"
                )
            else:
                context_parts.append(
                    "  <output_mode level=\"chart\">\n"
                    f"    {plan_desc}\n"
                    "    执行规则：1) 先调用 execute_sql_tool 查出符合绘图要求的聚合数据（记录返回的 dataset_id）；"
                    "2) 必须调用 emit_chart_tool 绑定 dataset_id 与字段映射生成前端图表，严禁手写图表 JSON 或编造数据；"
                    "3) 最后输出简短文字分析结论（汇总数值融入文字，前端已自动渲染图表与明细）。"
                    "4) 若多查询中某个辅助查询失败，请基于主查询数据集正常调用 emit_chart_tool 出图，并在文字中如实说明缺失部分。\n"
                    "  </output_mode>"
                )
        elif intent.output_level == "report":
            selected_summaries = (
                (intent.action_payload or {}).get("selected_charts_summary")
                if isinstance(intent.action_payload, dict)
                else None
            )
            if selected_summaries:
                summary_json = json.dumps(selected_summaries, ensure_ascii=False)
                context_parts.append(
                    "  <output_mode level=\"report\">\n"
                    f"    <selected_history_charts>{summary_json}</selected_history_charts>\n"
                    "    执行规则：1) **严禁对已勾选图表的数据重新调用 execute_sql_tool、list_tables_tool 或 get_schema_tool**；"
                    "2) 直接基于上述 <selected_history_charts> 中的真实数据整合撰写结构化 Markdown 分析报告（含总览、分维度拆解、结论与建议）；"
                    "3) 严禁编造或篡改任何数值。\n"
                    "  </output_mode>"
                )
            else:
                context_parts.append(
                    "  <output_mode level=\"report\">\n"
                    "    执行规则：当前会话暂无历史图表，请先使用 execute_sql_tool 查询必要的多维数据（必要时配合 run_python_analysis_tool 与 emit_chart_tool），"
                    "最终输出结构化 Markdown 深度分析报告（含核心结论、分维度拆解与建议）。\n"
                    "  </output_mode>"
                )
        elif intent.output_level == "text":
            context_parts.append(
                "  <output_mode level=\"text\">当前为纯文字展示模式，禁止调用 emit_chart_tool，也不要声称已生成可视化图表；请直接给出文字结论与必要明细表。</output_mode>"
            )
        context_parts.append(
            "  <execution_rules>"
            "1) 若当前授权表确实缺乏支撑目标指标的字段或查询无结果，请直接如实告知能力缺口或无匹配数据，严禁编造数值、口算或替换为无关指标。"
            "2) 涉及同比、环比、占比、多查询结果合并等复杂二次计算时，请先用 execute_sql_tool 查出基础数据集（df_1, df_2...），再调用 run_python_analysis_tool 在沙箱中精确计算（严禁心算）。"
            "</execution_rules>"
        )

        question = intent.rewritten_query or intent.original_question
        return (
            "<system_context>\n"
            + "\n".join(context_parts)
            + "\n</system_context>\n"
            f"<user_question>\n{question}\n</user_question>"
        )

    @staticmethod
    def diagnose_error(
        error_text: str,
        state: QueryExecutionState,
        is_empty_result: bool = False,
    ) -> ErrorDiagnosisResult:
        """根据报错文本或空结果状态进行错误分类与定向恢复动作决策。"""
        if is_empty_result:
            if not state.empty_result_retried:
                return ErrorDiagnosisResult(
                    error_type=ExecutionErrorType.EMPTY_RESULT,
                    diagnosis="查询结果为空（可能是过滤条件过严，也可能是真实无数据）",
                    target_step=ExecutionStep.QUERY_PLAN,
                    recovery_hint=(
                        "【诊断：结果为空】请仅做 1 次快速自检：核对 WHERE 过滤条件的枚举值、"
                        "时间范围或大小写是否过严；若确认条件无误，请直接如实回答无匹配数据，切勿编造。"
                    ),
                )
            return ErrorDiagnosisResult(
                error_type=ExecutionErrorType.EMPTY_RESULT,
                diagnosis="二次复查仍无数据，判定为真实无匹配记录",
                target_step=ExecutionStep.RESULT_VALIDATE,
                recovery_hint="",
                terminal_status=ExecutionStatus.SUCCEEDED,
            )

        text = error_text or ""

        if _ERR_PERMISSION_RE.search(text):
            return ErrorDiagnosisResult(
                error_type=ExecutionErrorType.PERMISSION_ERROR,
                diagnosis="权限或安全策略拦截",
                target_step=ExecutionStep.SCHEMA_RETRIEVE,
                recovery_hint="【诊断：安全策略拦截】当前表或语句不在授权/只读白名单内，请仅使用授权表与只读 SELECT 查询。",
                terminal_status=ExecutionStatus.PERMISSION_DENIED,
            )

        if _ERR_TIMEOUT_RE.search(text):
            if not state.timeout_retried:
                return ErrorDiagnosisResult(
                    error_type=ExecutionErrorType.QUERY_TIMEOUT,
                    diagnosis="查询超时（执行性能问题）",
                    target_step=ExecutionStep.QUERY_PLAN,
                    recovery_hint=(
                        "【诊断：查询超时】请优化查询计划：缩小时间范围、减少不必要的 JOIN 或增加 LIMIT 限制后重试一次。"
                    ),
                )
            return ErrorDiagnosisResult(
                error_type=ExecutionErrorType.QUERY_TIMEOUT,
                diagnosis="优化后仍超时，终止执行",
                target_step=ExecutionStep.ERROR_DIAGNOSE,
                recovery_hint="",
                terminal_status=ExecutionStatus.TIMEOUT,
            )

        if _ERR_TABLE_NOT_FOUND_RE.search(text):
            return ErrorDiagnosisResult(
                error_type=ExecutionErrorType.TABLE_NOT_FOUND,
                diagnosis="表不存在（Schema 检索不准确）",
                target_step=ExecutionStep.SCHEMA_RETRIEVE,
                recovery_hint=(
                    "【诊断：表不存在】请立即调用 list_tables_tool 用更宽泛的业务关键词重新检索授权表，"
                    "并通过 get_schema_tool 确认真实表名后再生成 SQL。"
                ),
            )

        if _ERR_COLUMN_NOT_FOUND_RE.search(text):
            return ErrorDiagnosisResult(
                error_type=ExecutionErrorType.COLUMN_NOT_FOUND,
                diagnosis="字段不存在（字段映射错误）",
                target_step=ExecutionStep.SQL_GENERATE,
                recovery_hint=(
                    "【诊断：字段不存在】请核对已获取的表结构（或重新调用 get_schema_tool 确认真实列名），"
                    "禁止猜测字段名，修正后重新生成 SQL。"
                ),
            )

        if _ERR_JOIN_RE.search(text):
            return ErrorDiagnosisResult(
                error_type=ExecutionErrorType.JOIN_ERROR,
                diagnosis="JOIN 错误（关联关系不准确或列名歧义）",
                target_step=ExecutionStep.SCHEMA_RETRIEVE,
                recovery_hint=(
                    "【诊断：JOIN/关联错误】请检查表间主外键关联关系，为所有同名列加上明确表别名后再查询。"
                ),
            )

        if _ERR_METRIC_LOGIC_RE.search(text):
            return ErrorDiagnosisResult(
                error_type=ExecutionErrorType.METRIC_LOGIC_ERROR,
                diagnosis="指标计算或分组聚合逻辑错误（业务语义/SQL 聚合规则冲突）",
                target_step=ExecutionStep.QUERY_PLAN,
                recovery_hint=(
                    "【诊断：指标/聚合逻辑错误】请严格对齐业务指标定义与 GROUP BY 规范（确保 SELECT 中非聚合列均在 GROUP BY 中），重新规划后生成 SQL。"
                ),
            )

        if _ERR_SYNTAX_RE.search(text):
            return ErrorDiagnosisResult(
                error_type=ExecutionErrorType.SQL_SYNTAX_ERROR,
                diagnosis="SQL 语法错误",
                target_step=ExecutionStep.SQL_GENERATE,
                recovery_hint="【诊断：SQL 语法错误】请根据上述具体报错位置修正 MySQL 语法后重试。",
            )

        return ErrorDiagnosisResult(
            error_type=ExecutionErrorType.UNKNOWN_ERROR,
            diagnosis="未归类的执行异常",
            target_step=ExecutionStep.SQL_GENERATE,
            recovery_hint="【诊断：执行异常】请结合错误信息检查表名、字段与条件后重试。",
        )

    @staticmethod
    def _build_next_actions(intent: IntentSpec, charts: list[dict]) -> list[dict]:
        """根据当前输出形态与已生成图表，产出 STEP 07 建议交互动作。"""
        actions: list[dict] = []
        if charts:
            current_type = str(charts[-1].get("chart_type") or "bar")
            alt_types = [("line", "切换为折线图"), ("bar", "切换为柱状图"), ("pie", "切换为饼图")]
            for c_type, label in alt_types:
                if c_type != current_type:
                    actions.append(
                        {
                            "id": f"switch_{c_type}",
                            "label": label,
                            "action_type": "change_chart",
                            "output_level": "chart",
                            "action_payload": {"chart_type": c_type},
                            "prompt": f"把刚才的结果换用{label.replace('切换为', '')}展示",
                        }
                    )
                    if len(actions) >= 2:
                        break
        elif intent.output_level == "text":
            actions.append(
                {
                    "id": "to_chart",
                    "label": "转为图表展示",
                    "action_type": "add_chart",
                    "output_level": "chart",
                    "action_payload": {},
                    "prompt": "把刚才的查询结果用合适的图表展示出来",
                }
            )
        actions.append(
            {
                "id": "gen_report",
                "label": "生成完整报告",
                "action_type": "default",
                "output_level": "report",
                "action_payload": {},
                "prompt": "基于当前分析生成完整报告",
            }
        )
        return actions

    @staticmethod
    def _is_empty_sql_result(result_text: str) -> bool:
        """判断 SQL 工具返回是否为空结果集。"""
        active_meta = get_recorded_active_result()
        if active_meta is not None and active_meta.row_count == 0:
            return True
        lowered = (result_text or "").lower()
        return "共 0 条" in lowered or "0 rows" in lowered or "查询结果为空" in lowered

    async def stream_execute(
        self,
        intent: IntentSpec,
        history: list[dict] | None = None,
        on_outcome: Callable[[ExecutionOutcome], None] | None = None,
        resume_checkpoint: ExecutionCheckpoint | None = None,
    ) -> AsyncGenerator[str, None]:
        """执行 Loop 2（阶段一：单查询有界状态循环 + 定向诊断恢复 + 断点续跑）。"""
        with ExitStack() as stack:
            if (
                get_current_dataset_registry() is None
                or get_current_chart_collector() is None
                or get_current_export_collector() is None
            ):
                stack.enter_context(bind_execution_artifacts())
            async for ev in self._stream_execute_inner(
                intent=intent,
                history=history,
                on_outcome=on_outcome,
                resume_checkpoint=resume_checkpoint,
            ):
                yield ev

    async def _stream_execute_inner(
        self,
        intent: IntentSpec,
        history: list[dict] | None = None,
        on_outcome: Callable[[ExecutionOutcome], None] | None = None,
        resume_checkpoint: ExecutionCheckpoint | None = None,
    ) -> AsyncGenerator[str, None]:
        if resume_checkpoint is not None:
            messages = repair_checkpoint_messages(resume_checkpoint)
            state = resume_checkpoint.execution_state.model_copy(deep=True)
            start_turn = state.iteration
            if start_turn >= state.max_iterations - 2:
                state.max_iterations = start_turn + 4
            run_id = resume_checkpoint.run_id
            logger.info(
                f"LOOP2_RESUME | run_id={run_id} from_iter={start_turn} max_iter={state.max_iterations} "
                f"fetched_tables={state.fetched_tables}"
            )
        else:
            runtime_query = self.build_contract_prompt(intent)
            messages = self.context_builder.build_messages(runtime_query, history=history)
            state = QueryExecutionState(
                intent=intent,
                max_iterations=self.max_iterations,
                max_same_error_repeat=self.max_same_error_repeat,
            )
            start_turn = 0
            run_id = uuid.uuid4().hex[:12]

        tools_schema = self.runtime.tool_registry.to_openai_tools()

        def _emit_outcome(outcome: ExecutionOutcome) -> None:
            if on_outcome is not None:
                on_outcome(outcome)

        def _save_checkpoint(bp_type: BreakpointType) -> None:
            record_checkpoint_save(
                ExecutionCheckpoint(
                    run_id=run_id,
                    breakpoint_type=bp_type,
                    workflow_node=WorkflowNode.EXECUTION_LOOP,
                    intent_spec=state.intent,
                    execution_state=state.model_copy(deep=True),
                    active_messages=list(messages),
                )
            )

        # 兼容测试中直接 Mock runtime.stream_run 的场景
        if type(self.runtime).stream_run is not self.runtime.stream_run.__func__ if hasattr(self.runtime.stream_run, "__func__") else True:
            agent_state = AgentState(messages=messages)
            async for raw_event in self.runtime.stream_run(messages, state=agent_state):
                yield raw_event
            _emit_outcome(ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, messages=messages))
            return

        collector = get_current_chart_collector()
        export_collector = get_current_export_collector()
        ds_registry = get_current_dataset_registry()
        assert collector is not None

        # 若为 add_chart 复用上轮缓存数据集，预注入为 df_1（免重查 SQL）
        if (
            ds_registry is not None
            and not ds_registry.all()
            and isinstance(intent.action_payload, dict)
            and isinstance(intent.action_payload.get("cached_dataset"), dict)
        ):
            cached = intent.action_payload["cached_dataset"]
            if cached.get("rows"):
                ds_registry.register(
                    source="sql",
                    sql=str(cached.get("source_query") or ""),
                    columns=list(cached.get("columns") or []),
                    masked_columns=[],
                    rows=list(cached.get("rows") or []),
                    row_count=len(cached.get("rows") or []),
                    is_truncated=False,
                    dataset_id="df_1",
                )

        for turn in range(start_turn, state.max_iterations):
            cancel_handle = get_current_cancellation_handle()
            if cancel_handle is not None:
                cancel_handle.raise_if_cancelled()

            state.iteration = turn + 1
            logger.info(
                f"LOOP2 | trace_id={get_current_trace_id() or '-'} iter={state.iteration}/{state.max_iterations} step={state.current_step.value}"
            )

            try:
                tracker = get_current_budget_tracker()
                if tracker is not None:
                    tracker.record_iteration()
                response = await self.runtime._create_stream_with_retry(messages, tools_schema)
                current_content = ""
                tool_calls_dict: dict[int, dict] = {}
                last_finish_reason: str | None = None

                async for chunk in response:
                    if cancel_handle is not None:
                        cancel_handle.raise_if_cancelled()
                    choice0 = chunk.choices[0]
                    chunk_fr = getattr(choice0, "finish_reason", None)
                    if chunk_fr:
                        last_finish_reason = str(chunk_fr)
                    delta = choice0.delta
                    if delta.content is not None:
                        current_content += delta.content
                        if delta.content:
                            yield json.dumps({"event": "content", "data": delta.content}, ensure_ascii=False)
                    if delta.tool_calls:
                        self.runtime._accumulate_tool_call_chunks(tool_calls_dict, delta.tool_calls)

                effective_finish_reason = getattr(response, "finish_reason", None) or last_finish_reason
                if not tool_calls_dict and effective_finish_reason == "length":
                    logger.warning(
                        f"LOOP2 | trace_id={get_current_trace_id() or '-'} iter={state.iteration} "
                        "输出因达到模型最大输出上限而被截断 (finish_reason=length)"
                    )
                    trunc_notice = "\n\n> ⚠️ **提示**：当前回复内容较长，已达到模型单次最大输出长度限制，部分内容可能未完整显示。"
                    current_content += trunc_notice
                    yield json.dumps({"event": "content", "data": trunc_notice}, ensure_ascii=False)

                assistant_message: dict = {"role": "assistant"}
                if current_content:
                    assistant_message["content"] = current_content

                if tool_calls_dict:
                    if current_content:
                        yield json.dumps({"event": "discard_turn_content"}, ensure_ascii=False)
                    tool_calls = list(tool_calls_dict.values())
                    assistant_message["tool_calls"] = tool_calls
                    assistant_message["content"] = None
                    messages.append(assistant_message)
                    yield json.dumps({"event": "message_append", "data": assistant_message}, ensure_ascii=False)
                    # Checkpoint 点 A：工具执行前保存现场（防慢 SQL 卡死或被强杀丢失）
                    _save_checkpoint(BreakpointType.EXECUTION_ERROR)

                    for tc in tool_calls:
                        fn_name = tc["function"]["name"]
                        if fn_name in ("list_tables_tool", "get_schema_tool"):
                            state.current_step = ExecutionStep.SCHEMA_RETRIEVE
                        elif fn_name == "execute_sql_tool":
                            state.current_step = ExecutionStep.SQL_EXECUTE
                        yield json.dumps({"event": "tool", "data": f"执行动作: {fn_name}"}, ensure_ascii=False)

                    batch_results = await self.runtime._execute_tool_calls_batch(tool_calls)
                    should_abort_status: ExecutionStatus | None = None
                    abort_message = ""

                    for tc, result, parsed_args, is_error in batch_results:
                        fn_name = tc["function"]["name"]
                        if fn_name == "get_schema_tool" and not is_error:
                            for t in parsed_args.get("table_names", []):
                                if t not in state.fetched_tables:
                                    state.fetched_tables.append(t)
                        elif fn_name == "execute_sql_tool":
                            state.generated_sql = str(parsed_args.get("sql_query") or "")

                        tool_content = result
                        is_empty = fn_name == "execute_sql_tool" and not is_error and self._is_empty_sql_result(result)
                        if (is_error and fn_name == "execute_sql_tool") or is_empty:
                            state.current_step = ExecutionStep.ERROR_DIAGNOSE
                            diag = self.diagnose_error(result, state, is_empty_result=is_empty)
                            if diag.error_type == ExecutionErrorType.EMPTY_RESULT and not is_empty:
                                pass
                            elif diag.error_type == ExecutionErrorType.EMPTY_RESULT:
                                state.empty_result_retried = True
                            elif diag.error_type == ExecutionErrorType.QUERY_TIMEOUT:
                                state.timeout_retried = True

                            sig = f"{diag.error_type.value}:{diag.diagnosis}"
                            if sig == state.last_error_signature:
                                state.same_error_count += 1
                            else:
                                state.last_error_signature = sig
                                state.same_error_count = 1

                            state.retry_history.append(
                                {
                                    "iteration": state.iteration,
                                    "error_type": diag.error_type.value,
                                    "target_step": diag.target_step.value,
                                    "diagnosis": diag.diagnosis,
                                }
                            )

                            if diag.terminal_status is not None and diag.terminal_status != ExecutionStatus.SUCCEEDED:
                                should_abort_status = diag.terminal_status
                                abort_message = f"查询未能完成（{diag.diagnosis}），请调整问题或联系管理员。"
                            elif not is_empty and state.same_error_count >= state.max_same_error_repeat:
                                should_abort_status = (
                                    ExecutionStatus.SCHEMA_NOT_FOUND
                                    if diag.error_type == ExecutionErrorType.TABLE_NOT_FOUND
                                    else ExecutionStatus.EXECUTION_FAILED
                                )
                                abort_message = f"连续出现相同错误（{diag.diagnosis}），已停止重试以避免无效执行。"
                            elif diag.recovery_hint:
                                tool_content = f"{result}\n\n{diag.recovery_hint}"
                                state.current_step = diag.target_step
                        elif fn_name == "execute_sql_tool" and not is_error:
                            state.current_step = ExecutionStep.RESULT_VALIDATE
                            state.execution_result = result
                            active_meta = get_recorded_active_result()
                            state.row_count = active_meta.row_count if active_meta else 0
                            state.last_error_signature = ""
                            state.same_error_count = 0
                        elif fn_name == "run_python_analysis_tool":
                            if is_error or str(result).startswith("错误:"):
                                sig = f"SANDBOX:{result[:120]}"
                                if sig == state.last_error_signature:
                                    state.same_error_count += 1
                                else:
                                    state.last_error_signature = sig
                                    state.same_error_count = 1
                                if state.same_error_count >= state.max_same_error_repeat:
                                    tool_content = (
                                        f"{result}\n\n"
                                        "[恢复提示] 沙箱连续出现相同错误，请停止继续重试沙箱计算；"
                                        "若已有基础数据集（df_1 等），请直接基于基础数据集出图或总结，并如实说明未完成衍生计算。"
                                    )
                            else:
                                state.last_error_signature = ""
                                state.same_error_count = 0

                        tool_msg = {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "name": fn_name,
                            "content": tool_content,
                        }
                        messages.append(tool_msg)
                        yield json.dumps({"event": "message_append", "data": tool_msg}, ensure_ascii=False)

                    for chart_payload in collector.drain_new():
                        yield json.dumps({"event": "chart", "data": chart_payload}, ensure_ascii=False, default=str)

                    if should_abort_status is not None:
                        if should_abort_status == ExecutionStatus.TIMEOUT:
                            _save_checkpoint(BreakpointType.TIMEOUT)
                        else:
                            record_checkpoint_clear()
                        _emit_outcome(
                            ExecutionOutcome(
                                status=should_abort_status,
                                final_sql=state.generated_sql,
                                error_detail=abort_message,
                                trace_summary=state.retry_history,
                                messages=messages,
                            )
                        )
                        yield json.dumps({"event": "error", "data": abort_message}, ensure_ascii=False)
                        return
                    # Checkpoint 点 B：批工具执行完成且状态已更新，刷新现场快照
                    _save_checkpoint(BreakpointType.EXECUTION_ERROR)
                    continue

                # 无更多 tool_calls -> 产出最终答复并清理检查点
                record_checkpoint_clear()
                if export_collector is not None:
                    for exp_payload in export_collector.drain_new():
                        yield json.dumps({"event": "csv_export", "data": exp_payload}, ensure_ascii=False, default=str)
                all_charts = collector.all()
                if all_charts or intent.output_level in ("chart", "text"):
                    next_actions = self._build_next_actions(intent, all_charts)
                    if next_actions:
                        yield json.dumps({"event": "next_actions", "data": next_actions}, ensure_ascii=False)
                messages.append(assistant_message)
                yield json.dumps({"event": "message_append", "data": assistant_message}, ensure_ascii=False)
                _emit_outcome(
                    ExecutionOutcome(
                        status=ExecutionStatus.SUCCEEDED,
                        final_sql=state.generated_sql,
                        result_markdown=state.execution_result,
                        row_count=state.row_count,
                        trace_summary=state.retry_history,
                        messages=messages,
                    )
                )
                yield json.dumps({"event": "final_messages", "data": messages}, ensure_ascii=False)
                return

            except asyncio.CancelledError:
                logger.warning("Loop 2 流式任务被客户端取消。")
                if cancel_handle is not None:
                    cancel_handle.kill_active_queries()
                _save_checkpoint(BreakpointType.USER_CANCELLED)
                _emit_outcome(
                    ExecutionOutcome(
                        status=ExecutionStatus.CANCELLED,
                        final_sql=state.generated_sql,
                        error_detail="请求已被用户取消",
                        trace_summary=state.retry_history,
                        messages=messages,
                    )
                )
                raise
            except BudgetExceededError as e:
                logger.warning(
                    f"Loop 2 触及预算上限 [trace_id={e.trace_id or get_current_trace_id()} dimension={e.dimension}]: {e}"
                )
                err_msg = f"本次查询已达到单次预算上限（{e}），请缩小问题范围后重试。"
                _save_checkpoint(BreakpointType.BUDGET_EXCEEDED)
                _emit_outcome(
                    ExecutionOutcome(
                        status=ExecutionStatus.EXECUTION_FAILED,
                        final_sql=state.generated_sql,
                        error_detail=str(e),
                        trace_summary=state.retry_history,
                        messages=messages,
                    )
                )
                yield json.dumps({"event": "error", "data": err_msg}, ensure_ascii=False)
                return
            except Exception as e:
                logger.error(f"Loop 2 执行异常: {e}")
                err_msg = "抱歉，处理您的问题时发生了内部错误，请稍后重试。"
                _save_checkpoint(BreakpointType.EXECUTION_ERROR)
                _emit_outcome(
                    ExecutionOutcome(
                        status=ExecutionStatus.EXECUTION_FAILED,
                        final_sql=state.generated_sql,
                        error_detail=str(e),
                        trace_summary=state.retry_history,
                        messages=messages,
                    )
                )
                yield json.dumps({"event": "error", "data": err_msg}, ensure_ascii=False)
                return

        timeout_msg = "达到最大查询推理轮数，未能生成最终回答。"
        _save_checkpoint(BreakpointType.EXECUTION_ERROR)
        _emit_outcome(
            ExecutionOutcome(
                status=ExecutionStatus.EXECUTION_FAILED,
                final_sql=state.generated_sql,
                error_detail=timeout_msg,
                trace_summary=state.retry_history,
                messages=messages,
            )
        )
        yield json.dumps({"event": "error", "data": timeout_msg}, ensure_ascii=False)

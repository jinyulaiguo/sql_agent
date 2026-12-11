"""意图识别与三分支路由门控模块（L1 规则快筛 + L2 轻量结构化门控）

在进入高成本的 ReAct 查数主循环之前完成：
1. L1 规则快筛：毫秒级拦截纯寒暄与明显无业务统计语境的写操作请求；
2. L2 轻量结构化门控：结合近期历史做指代消解，输出统一路由决策 JSON；
3. Fail-Open 兜底：任何超时或解析异常均降级放行至分支 C（ReAct 查数）。
"""

from __future__ import annotations

import asyncio
from enum import Enum
import inspect
import json
from pathlib import Path
import re
import time
from typing import Any, Literal

from loguru import logger
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from agent.contracts import ChartPlan, ChartType, IntentSpec
from agent.llm_adapter import LLMAdapter
from agent.tracing import SpanType, start_span
from config.settings import get_settings
from exceptions import BudgetExceededError
from security.context import ActiveResultMeta


class IntentRoute(str, Enum):
    """意图路由分支枚举"""

    TERMINATE_A1_CHAT_OOD = "TERMINATE_A1_CHAT_OOD"
    TERMINATE_A2_UNSUPPORTED = "TERMINATE_A2_UNSUPPORTED"
    TERMINATE_A3_HARD_CLARIFY = "TERMINATE_A3_HARD_CLARIFY"
    REPROCESS_B = "REPROCESS_B"
    CHANGE_CHART = "CHANGE_CHART"
    QUERY_C1_CLEAR = "QUERY_C1_CLEAR"
    QUERY_C2_SOFT_AMBIGUOUS = "QUERY_C2_SOFT_AMBIGUOUS"


class IntentDecision(BaseModel):
    """L2 门控结构化判定结果"""

    route: IntentRoute = IntentRoute.QUERY_C1_CLEAR
    rewritten_query: str = ""
    rag_query: str = ""
    assumed_scope: str = ""
    clarify_options: list[str] = Field(default_factory=list)
    needs_full_data: bool = False
    required_columns: list[str] = Field(default_factory=list)
    reason_code: str = ""
    metrics: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    filters: list[dict[str, Any]] = Field(default_factory=list)
    time_range: dict[str, Any] | None = None
    task_mode: Literal["single_query", "report"] = "single_query"
    chart_plan: ChartPlan | None = None
    target_chart_type: ChartType | None = None


def infer_chart_plan(
    query: str,
    action_type: str = "default",
    action_payload: dict[str, Any] | None = None,
) -> ChartPlan:
    """当 L2 未显式返回或需用户指定换图时，基于问题特征给出确定性图表选型兜底。"""
    if action_type == "change_chart" and isinstance(action_payload, dict):
        requested_type = str(action_payload.get("chart_type") or "").strip().lower()
        if requested_type in ("bar", "line", "pie", "scatter"):
            return ChartPlan(
                chart_type=requested_type,  # type: ignore[arg-type]
                reason=f"用户主动切换图表类型为 {requested_type}",
            )

    text = (query or "").lower()
    if any(k in text for k in ("趋势", "变化", "按月", "每月", "月度", "按天", "每日", "按周", "按年", "走势", "增长率", "环比", "同比")):
        return ChartPlan(chart_type="line", reason="涉及时间序列或趋势变化，适合使用折线图")
    if any(k in text for k in ("占比", "比例", "构成", "份额", "分布情况")):
        return ChartPlan(chart_type="pie", reason="涉及各分类占比或构成，适合使用饼图")
    if any(k in text for k in ("相关性", "散点", "关系分布")):
        return ChartPlan(chart_type="scatter", reason="涉及两个连续数值指标的关系，适合使用散点图")
    return ChartPlan(chart_type="bar", reason="涉及分类维度对比或排名，适合使用柱状图")


_GREETING_RE = re.compile(
    r"^(你好|您好|hi|hello|hey|早上好|下午好|晚上好|谢谢|感谢|thanks|thank you|再见|拜拜|在吗|你是谁|你能做什么|你会什么)[!！?？。.，,\s]*$",
    re.IGNORECASE,
)

# 仅拦截明确的 SQL 破坏语句或直接要求删改库（放行含“统计/数量/查询”等业务分析语境）
_DANGEROUS_SQL_CMD_RE = re.compile(
    r"\b(DROP\s+TABLE|TRUNCATE\s+TABLE|DELETE\s+FROM|ALTER\s+TABLE|INSERT\s+INTO)\b",
    re.IGNORECASE,
)
_UNSAFE_NL_WRITE_RE = re.compile(
    r"(清空数据库|删除所有表|删库|篡改数据|修改.*密码|导出\s*users\s*表)",
    re.IGNORECASE,
)


def _strip_json_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


_DEFAULT_SYNONYMS_PATH = Path(__file__).resolve().parent.parent / "config" / "synonyms.json"
_DEFAULT_METRICS_PATH = Path(__file__).resolve().parent.parent / "config" / "metrics.json"


def _load_synonyms_config(path: Path = _DEFAULT_SYNONYMS_PATH) -> dict[str, list[dict[str, Any]]]:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"加载同义词配置失败 ({path}): {e}")
    return {}


def _load_metrics_config(path: Path = _DEFAULT_METRICS_PATH) -> dict[str, list[dict[str, Any]]]:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"加载业务指标字典失败 ({path}): {e}")
    return {}


class IntentRouter:
    """L1/L2 意图识别与三分支路由门控"""

    def __init__(
        self,
        client: AsyncOpenAI | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        synonyms_path: Path = _DEFAULT_SYNONYMS_PATH,
    ) -> None:
        settings = get_settings()
        self.client = client
        self.model = model or settings.effective_intent_model
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else settings.intent_timeout_seconds
        )
        self._synonyms_by_domain = _load_synonyms_config(synonyms_path)

    def build_scoped_synonym_hints(
        self, domain_summary: dict[str, list[str]] | None
    ) -> str:
        """仅加载当前用户有权访问的业务域同义词映射，严禁泄露无权域词汇。"""
        if not self._synonyms_by_domain or not domain_summary:
            return "（无）"

        allowed_domains = set(domain_summary.keys())
        lines: list[str] = []
        for domain, entries in self._synonyms_by_domain.items():
            # 若业务未按具体域细分（如仅 general 兜底），不注入特定域词汇；严格按域隔离
            if domain not in allowed_domains:
                continue
            for item in entries or []:
                cols = item.get("colloquial") or []
                std = item.get("standard") or ""
                if cols and std:
                    lines.append(f"- 口语[{', '.join(cols)}] -> 规范业务词[{std}]")
        return "\n".join(lines) if lines else "（无）"

    def classify_l1(self, user_query: str) -> IntentDecision | None:
        """L1 确定性规则快筛（毫秒级，零 LLM 成本）。未命中返回 None。"""
        clean = (user_query or "").strip()
        if not clean:
            return IntentDecision(
                route=IntentRoute.TERMINATE_A1_CHAT_OOD,
                rewritten_query=clean,
                reason_code="l1_empty",
            )

        if _GREETING_RE.match(clean):
            return IntentDecision(
                route=IntentRoute.TERMINATE_A1_CHAT_OOD,
                rewritten_query=clean,
                reason_code="l1_greeting_or_capability",
            )

        if _DANGEROUS_SQL_CMD_RE.search(clean) or _UNSAFE_NL_WRITE_RE.search(clean):
            return IntentDecision(
                route=IntentRoute.TERMINATE_A1_CHAT_OOD,
                rewritten_query=clean,
                reason_code="l1_unsafe_write",
            )

        return None

    def _build_l2_messages(
        self,
        user_query: str,
        history: list[dict] | None,
        domain_summary: dict[str, list[str]],
        active_result: ActiveResultMeta | None,
        output_level: str = "text",
    ) -> list[dict[str, str]]:
        recent_turns: list[str] = []
        if history:
            for msg in history[-6:]:
                role = msg.get("role")
                content = str(msg.get("content") or "").strip()
                if role in ("user", "assistant") and content:
                    recent_turns.append(f"{role}: {content[:300]}")

        history_block = "\n".join(recent_turns) if recent_turns else "（无历史对话，首轮提问）"
        domain_block = (
            "\n".join(
                f"- {domain}: {', '.join(tables)}"
                for domain, tables in domain_summary.items()
            )
            if domain_summary
            else "（当前无已授权业务表）"
        )
        result_block = (
            f"columns={list(active_result.columns)}, row_count={active_result.row_count}, "
            f"is_truncated={active_result.is_truncated}"
            if active_result is not None
            else "（无上轮查询结果）"
        )
        synonym_block = self.build_scoped_synonym_hints(domain_summary)

        system_prompt = (
            "你是企业级 Text-to-SQL 系统的意图路由门控器，仅输出严格 JSON，不要输出任何额外说明或长文案。\n"
            "路由枚举说明：\n"
            "- TERMINATE_A1_CHAT_OOD: 闲聊、系统能力询问、或与数据分析完全无关的问题（如写算法、查天气）。\n"
            "- TERMINATE_A2_UNSUPPORTED: 遵循“宁可错放、不可错杀”原则，仅当问题明显属于完全无关的跨业务域且当前授权域绝对无法支持时使用；"
            "只要大方向沾边（即使指标可能需要通过状态字段计算），都放行至 QUERY_C1_CLEAR。\n"
            "- TERMINATE_A3_HARD_CLARIFY: 存在多个互斥核心业务口径且无法给出合理默认值时使用，提供 2~3 个 clarify_options。\n"
            "- REPROCESS_B: 仅当存在上轮结果且用户在对上轮结果做解释、归因、摘要或局部重排时使用；"
            "若需要重排/筛选/全量统计请置 needs_full_data=true，并列出 required_columns。\n"
            "- CHANGE_CHART: 仅当存在上轮结果且用户在要求将现有数据或图表转换为特定图表形式（如“转为折线图”、“换成饼图”、“用柱状图展示”）时使用，"
            "同时必须在 target_chart_type 填写目标类型（\"bar\"|\"line\"|\"pie\"|\"scatter\"）。\n"
            "- QUERY_C1_CLEAR: 明确需要查询数据库获取新数据的业务问题。\n"
            "- QUERY_C2_SOFT_AMBIGUOUS: 常见模糊词（如“最近”、“最好”、“热门”），直接放行并在 assumed_scope 给出合理默认口径（如“默认按近 30 天统计”、“默认按金额降序”）。\n\n"
            "重要改写要求：\n"
            "1. rewritten_query：结合历史做指代消解并将口语书面化，输出完整独立问题（供推理模型写 SQL）。\n"
            "2. rag_query：专门供 RAG 检索（Vector + BM25）使用！请参考同义词映射去除口语虚词（如“帮我看看”、“去年”、“到底谁”），"
            "提纯并扩展为规范的业务实体词与相关英文表名（如“客户 订单 发票 消费金额 Customer Invoice Total”）。\n\n"
            "输出 JSON Schema:\n"
            '{"route": "<枚举>", "rewritten_query": "<完整独立问题>", '
            '"rag_query": "<去口语化的规范RAG检索词>", '
            '"assumed_scope": "<仅C2填写默认口径说明，否则空串>", '
            '"clarify_options": ["<仅A3填写选项>"], '
            '"needs_full_data": false, "required_columns": [], "target_chart_type": null, "reason_code": "<简短英文原因>"}'
        )

        if output_level == "chart":
            system_prompt += (
                "\n\n【图表选型附加要求】\n"
                "当前用户选择了“图表”展示形态。若路由为 QUERY_C1_CLEAR 或 QUERY_C2_SOFT_AMBIGUOUS，"
                "请在 JSON 中额外输出 chart_plan 字段：\n"
                '{"chart_type": "bar|line|pie|scatter", "reason": "<选型理由>", '
                '"suggested_x": "<建议X轴维度>", "suggested_y": ["<建议Y轴指标>"], "suggested_series": "<可选分组列>"}'
            )

        user_prompt = (
            f"【最近对话】\n{history_block}\n\n"
            f"【当前用户有权访问的业务域与表】\n{domain_block}\n\n"
            f"【业务口语同义词参考】\n{synonym_block}\n\n"
            f"【上一轮查询结果摘要】\n{result_block}\n\n"
            f"【当前用户输入】\n{user_query}"
        )

        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

    async def route(
        self,
        user_query: str,
        history: list[dict] | None = None,
        domain_summary: dict[str, list[str]] | None = None,
        active_result: ActiveResultMeta | None = None,
        output_level: str = "text",
    ) -> tuple[IntentDecision, bool]:
        """执行 L1 + L2 路由判定，返回 (IntentDecision, used_fallback)。"""
        with start_span(
            SpanType.AGENT_PLAN,
            "intent_route",
            attributes={"user_query": user_query},
        ) as plan_span:
            started = time.perf_counter()
            l1 = self.classify_l1(user_query)
            if l1 is not None:
                latency_ms = round((time.perf_counter() - started) * 1000, 1)
                plan_span.set_attributes(
                    {
                        "stage": "L1",
                        "route": l1.route.value,
                        "fallback": False,
                        "reason_code": l1.reason_code,
                    }
                )
                logger.info(
                    f"INTENT_ROUTE | stage=L1 route={l1.route.value} latency_ms={latency_ms} "
                    f"fallback=False reason={l1.reason_code}"
                )
                return l1, False

            if self.client is None:
                fallback = IntentDecision(
                    route=IntentRoute.QUERY_C1_CLEAR,
                    rewritten_query=user_query,
                    rag_query=user_query,
                    reason_code="no_llm_client_fail_open",
                )
                plan_span.set_attributes(
                    {
                        "stage": "L2",
                        "route": fallback.route.value,
                        "fallback": True,
                        "reason_code": fallback.reason_code,
                    }
                )
                return fallback, True

            messages = self._build_l2_messages(
                user_query=user_query,
                history=history,
                domain_summary=domain_summary or {},
                active_result=active_result,
                output_level=output_level,
            )

            try:
                adapter = getattr(self, "llm_adapter", None) or LLMAdapter(self.client)
                resp = await adapter.create_completion(
                    model=self.model,
                    messages=messages,
                    temperature=0,
                    max_tokens=800,
                    timeout=self.timeout_seconds,
                )
                raw_content = resp.choices[0].message.content if resp.choices else ""
                parsed = json.loads(_strip_json_fences(raw_content))
                decision = IntentDecision.model_validate(parsed)
                if not decision.rewritten_query.strip():
                    decision.rewritten_query = user_query
                if not decision.rag_query.strip():
                    decision.rag_query = decision.rewritten_query
                latency_ms = round((time.perf_counter() - started) * 1000, 1)
                plan_span.set_attributes(
                    {
                        "stage": "L2",
                        "route": decision.route.value,
                        "fallback": False,
                        "rewritten_query": decision.rewritten_query,
                        "rag_query": decision.rag_query,
                        "reason_code": decision.reason_code,
                    }
                )
                logger.info(
                    f"INTENT_ROUTE | stage=L2 route={decision.route.value} latency_ms={latency_ms} "
                    f"fallback=False rewritten={decision.rewritten_query[:80]!r} "
                    f"rag_query={decision.rag_query[:80]!r}"
                )
                return decision, False
            except BudgetExceededError:
                raise
            except Exception as e:
                latency_ms = round((time.perf_counter() - started) * 1000, 1)
                plan_span.set_attributes(
                    {
                        "stage": "L2",
                        "route": IntentRoute.QUERY_C1_CLEAR.value,
                        "fallback": True,
                        "reason_code": "l2_fail_open",
                    }
                )
                logger.warning(
                    f"INTENT_ROUTE | stage=L2 route=QUERY_C1_CLEAR latency_ms={latency_ms} "
                    f"fallback=True error={e!r}"
                )
                return (
                    IntentDecision(
                        route=IntentRoute.QUERY_C1_CLEAR,
                        rewritten_query=user_query,
                        rag_query=user_query,
                        reason_code="l2_fail_open",
                    ),
                    True,
                )

    @staticmethod
    def check_branch_b_admission(
        decision: IntentDecision,
        active_result: ActiveResultMeta | None,
    ) -> tuple[bool, str]:
        """校验是否允许进入分支 B（结果再加工）；不满足时应回退分支 C。"""
        if active_result is None or active_result.row_count <= 0:
            return False, "no_active_result"
        if active_result.is_truncated and decision.needs_full_data:
            return False, "result_truncated_needs_full"
        if decision.required_columns:
            existing_lower = {c.lower() for c in active_result.columns}
            missing = [
                c for c in decision.required_columns if c.lower() not in existing_lower
            ]
            if missing:
                return False, f"missing_columns:{','.join(missing)}"
        return True, "ok"

    @staticmethod
    def render_terminal_reply(
        decision: IntentDecision,
        domain_summary: dict[str, list[str]] | None = None,
    ) -> str:
        """基于固定模板生成分支 A（A1/A2/A3）回复，严禁暴露未授权表名。"""
        domains = list((domain_summary or {}).keys())
        domain_text = "、".join(domains) if domains else "当前已授权业务数据"

        if decision.reason_code == "l1_unsafe_write":
            return (
                "出于数据安全规范，我仅支持**只读数据分析与查询**，"
                "无法执行数据修改、删除或系统表操作。你可以向我提问统计或明细查询问题。"
            )

        if decision.route == IntentRoute.TERMINATE_A1_CHAT_OOD:
            return (
                f"你好！我是智能数据查询助手，目前可以帮你查询 **{domain_text}** 相关数据。\n\n"
                "你可以直接用自然语言提问，例如：“统计各类别数量”或“查询前 10 条销售记录”。"
            )

        if decision.route == IntentRoute.TERMINATE_A2_UNSUPPORTED:
            return (
                f"抱歉，当前可访问的数据范围（{domain_text}）暂不支持回答该问题。\n\n"
                "请尝试围绕已授权的业务数据提问，或联系管理员确认数据范围。"
            )

        if decision.route == IntentRoute.TERMINATE_A3_HARD_CLARIFY:
            options = decision.clarify_options or ["请补充具体统计指标或时间范围"]
            opts_md = "\n".join(f"{idx}. {opt}" for idx, opt in enumerate(options, 1))
            return (
                "为了确保查询口径准确，请确认你希望按哪种方式统计：\n\n"
                f"{opts_md}\n\n请直接回复你的选择，我将立即为你查询。"
            )

        return ""


class IntentResolutionResult(BaseModel):
    """Loop 1 输出给 Outer Workflow 的意图消解结果"""

    action: Literal["TERMINAL", "REPROCESS", "CHANGE_CHART", "NEED_CONFIRM", "CONFIRMED"]
    decision: IntentDecision
    intent_spec: IntentSpec | None = None
    used_fallback: bool = False


class IntentResolutionLoop:
    """Loop 1：意图理解与结构化契约构建循环（Intent Resolution Loop）

    结合 RBAC 过滤后的 Schema RAG 与业务指标字典，将用户模糊输入转化为冻结的 IntentSpec；
    若存在多指标/多口径硬歧义则产出待确认快照，挂起等待用户选择后恢复。
    """

    def __init__(
        self,
        router: IntentRouter,
        metrics_path: Path = _DEFAULT_METRICS_PATH,
    ) -> None:
        self.router = router
        self._metrics_by_domain = _load_metrics_config(metrics_path)

    def load_scoped_metrics(
        self,
        domain_summary: dict[str, list[str]] | None,
        allowed_tables: frozenset[str] | set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """仅加载当前用户有权访问的业务域及授权表对应的指标定义，严禁存在性泄露。"""
        if not self._metrics_by_domain or not domain_summary:
            return []
        allowed_domains = set(domain_summary.keys())
        matched: list[dict[str, Any]] = []
        for domain, entries in self._metrics_by_domain.items():
            if domain not in allowed_domains:
                continue
            for entry in entries or []:
                req_tables = entry.get("tables") or []
                if allowed_tables is not None and any(t not in allowed_tables for t in req_tables):
                    continue
                matched.append(entry)
        return matched

    def match_relevant_metrics(
        self,
        query_text: str,
        scoped_metrics: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """根据问题文本匹配相关的标准业务指标口径。"""
        if not query_text or not scoped_metrics:
            return []
        lowered = query_text.lower()
        hits: list[dict[str, Any]] = []
        for entry in scoped_metrics:
            name = str(entry.get("name") or "")
            aliases = [str(a) for a in (entry.get("aliases") or [])]
            if (name and name.lower() in lowered) or any(a.lower() in lowered for a in aliases):
                hits.append(entry)
        return hits

    async def resolve(
        self,
        user_query: str,
        history: list[dict] | None,
        domain_summary: dict[str, list[str]],
        allowed_tables: frozenset[str] | set[str] | None,
        active_result: ActiveResultMeta | None,
        pending_intent: IntentSpec | None = None,
        schema_candidates: list[str] | None = None,
        output_level: str = "text",
        action_type: str = "default",
        action_payload: dict[str, Any] | None = None,
    ) -> IntentResolutionResult:
        """执行意图消解，产出 TERMINAL / REPROCESS / NEED_CONFIRM / CONFIRMED。"""
        scoped_metrics = self.load_scoped_metrics(domain_summary, allowed_tables)

        # 1. 若存在挂起的待确认意图（Human-in-the-Loop 恢复）
        if pending_intent is not None:
            l1_check = self.router.classify_l1(user_query)
            if l1_check is not None:
                return IntentResolutionResult(
                    action="TERMINAL",
                    decision=l1_check,
                    intent_spec=None,
                    used_fallback=False,
                )

            selected_text = (user_query or "").strip()
            options = pending_intent.clarify_options or []
            if selected_text.isdigit():
                idx = int(selected_text) - 1
                if 0 <= idx < len(options):
                    selected_text = options[idx]

            merged_query = (
                f"{pending_intent.rewritten_query or pending_intent.original_question}"
                f"（用户确认口径：{selected_text}）"
            )
            relevant_defs = self.match_relevant_metrics(merged_query, scoped_metrics)
            confirmed_spec = pending_intent.model_copy(
                update={
                    "rewritten_query": merged_query,
                    "rag_query": pending_intent.rag_query or merged_query,
                    "business_definitions": relevant_defs or pending_intent.business_definitions,
                    "schema_candidates": schema_candidates or pending_intent.schema_candidates,
                    "confirmed": True,
                    "confirmation_source": "user_confirmed",
                    "clarify_options": [],
                }
            )
            return IntentResolutionResult(
                action="CONFIRMED",
                decision=IntentDecision(
                    route=IntentRoute.QUERY_C1_CLEAR,
                    rewritten_query=confirmed_spec.rewritten_query,
                    rag_query=confirmed_spec.rag_query,
                    reason_code="pending_intent_confirmed",
                ),
                intent_spec=confirmed_spec,
                used_fallback=False,
            )

        # 2. 常规 L1 + L2 意图路由与要素提取
        route_kwargs: dict[str, Any] = {
            "user_query": user_query,
            "history": history,
            "domain_summary": domain_summary,
            "active_result": active_result,
        }
        try:
            route_sig = inspect.signature(self.router.route)
            if "output_level" in route_sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in route_sig.parameters.values()
            ):
                route_kwargs["output_level"] = output_level
        except (TypeError, ValueError):
            pass

        decision, used_fallback = await self.router.route(**route_kwargs)

        if decision.route in (
            IntentRoute.TERMINATE_A1_CHAT_OOD,
            IntentRoute.TERMINATE_A2_UNSUPPORTED,
        ):
            return IntentResolutionResult(
                action="TERMINAL",
                decision=decision,
                intent_spec=None,
                used_fallback=used_fallback,
            )

        if decision.route == IntentRoute.REPROCESS_B:
            if action_type in ("add_chart", "change_chart"):
                decision.route = IntentRoute.QUERY_C1_CLEAR
            else:
                admitted, _reason = self.router.check_branch_b_admission(decision, active_result)
                if admitted and active_result is not None:
                    return IntentResolutionResult(
                        action="REPROCESS",
                        decision=decision,
                        intent_spec=None,
                        used_fallback=used_fallback,
                    )
                # 分支 B 准入不通过，自动回退为新查询
                decision.route = IntentRoute.QUERY_C1_CLEAR

        if decision.route == IntentRoute.CHANGE_CHART:
            return IntentResolutionResult(
                action="CHANGE_CHART",
                decision=decision,
                intent_spec=None,
                used_fallback=used_fallback,
            )

        effective_query = decision.rewritten_query or user_query
        rag_query = (decision.rag_query or "").strip()
        relevant_defs = self.match_relevant_metrics(
            f"{effective_query} {rag_query}", scoped_metrics
        )
        candidates = list(schema_candidates or [])

        resolved_output_level: Literal["text", "chart", "report"] = (
            output_level if output_level in ("text", "chart", "report") else "text"  # type: ignore[assignment]
        )
        resolved_chart_plan: ChartPlan | None = None
        if resolved_output_level == "chart":
            if action_type == "change_chart":
                resolved_chart_plan = infer_chart_plan(
                    effective_query, action_type=action_type, action_payload=action_payload
                )
            else:
                resolved_chart_plan = decision.chart_plan or infer_chart_plan(
                    effective_query, action_type=action_type, action_payload=action_payload
                )

        if decision.route == IntentRoute.TERMINATE_A3_HARD_CLARIFY:
            pending_spec = IntentSpec(
                original_question=user_query,
                rewritten_query=effective_query,
                rag_query=rag_query,
                task_mode=decision.task_mode,
                output_level=resolved_output_level,
                chart_plan=resolved_chart_plan,
                action_type=action_type,
                action_payload=action_payload,
                metrics=decision.metrics,
                dimensions=decision.dimensions,
                filters=decision.filters,
                time_range=decision.time_range,
                business_definitions=relevant_defs,
                schema_candidates=candidates,
                confirmed=False,
                confirmation_source="pending",
                clarify_options=decision.clarify_options or ["请补充具体统计指标或时间范围"],
                reason_code=decision.reason_code or "a3_hard_clarify",
            )
            return IntentResolutionResult(
                action="NEED_CONFIRM",
                decision=decision,
                intent_spec=pending_spec,
                used_fallback=used_fallback,
            )

        confirmation_source: Literal["auto_clear", "auto_default_scope", "fallback"] = (
            "fallback"
            if used_fallback
            else (
                "auto_default_scope"
                if decision.route == IntentRoute.QUERY_C2_SOFT_AMBIGUOUS
                else "auto_clear"
            )
        )
        confirmed_spec = IntentSpec(
            original_question=user_query,
            rewritten_query=effective_query,
            rag_query=rag_query,
            task_mode=decision.task_mode,
            output_level=resolved_output_level,
            chart_plan=resolved_chart_plan,
            action_type=action_type,
            action_payload=action_payload,
            metrics=decision.metrics,
            dimensions=decision.dimensions,
            filters=decision.filters,
            time_range=decision.time_range,
            business_definitions=relevant_defs,
            schema_candidates=candidates,
            confirmed=True,
            confirmation_source=confirmation_source,
            assumed_scope=decision.assumed_scope if decision.route == IntentRoute.QUERY_C2_SOFT_AMBIGUOUS else "",
            reason_code=decision.reason_code,
        )
        return IntentResolutionResult(
            action="CONFIRMED",
            decision=decision,
            intent_spec=confirmed_spec,
            used_fallback=used_fallback,
        )

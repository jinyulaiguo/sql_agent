"""意图识别与三分支路由门控模块（L1 规则快筛 + L2 轻量结构化门控）

在进入高成本的 ReAct 查数主循环之前完成：
1. L1 规则快筛：毫秒级拦截纯寒暄与明显无业务统计语境的写操作请求；
2. L2 轻量结构化门控：结合近期历史做指代消解，输出统一路由决策 JSON；
3. Fail-Open 兜底：任何超时或解析异常均降级放行至分支 C（ReAct 查数）。
"""

from __future__ import annotations

import asyncio
from enum import Enum
import json
from pathlib import Path
import re
import time
from typing import Any

from loguru import logger
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from config.settings import get_settings
from security.context import ActiveResultMeta


class IntentRoute(str, Enum):
    """意图路由分支枚举"""

    TERMINATE_A1_CHAT_OOD = "TERMINATE_A1_CHAT_OOD"
    TERMINATE_A2_UNSUPPORTED = "TERMINATE_A2_UNSUPPORTED"
    TERMINATE_A3_HARD_CLARIFY = "TERMINATE_A3_HARD_CLARIFY"
    REPROCESS_B = "REPROCESS_B"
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


def _load_synonyms_config(path: Path = _DEFAULT_SYNONYMS_PATH) -> dict[str, list[dict[str, Any]]]:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"加载同义词配置失败 ({path}): {e}")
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
            '"needs_full_data": false, "required_columns": [], "reason_code": "<简短英文原因>"}'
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
    ) -> tuple[IntentDecision, bool]:
        """执行 L1 + L2 路由判定，返回 (IntentDecision, used_fallback)。"""
        started = time.perf_counter()
        l1 = self.classify_l1(user_query)
        if l1 is not None:
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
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
            return fallback, True

        messages = self._build_l2_messages(
            user_query=user_query,
            history=history,
            domain_summary=domain_summary or {},
            active_result=active_result,
        )

        try:
            resp = await asyncio.wait_for(
                self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=0,
                    max_tokens=350,
                    stream=False,
                ),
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
            logger.info(
                f"INTENT_ROUTE | stage=L2 route={decision.route.value} latency_ms={latency_ms} "
                f"fallback=False rewritten={decision.rewritten_query[:80]!r} "
                f"rag_query={decision.rag_query[:80]!r}"
            )
            return decision, False
        except Exception as e:
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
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

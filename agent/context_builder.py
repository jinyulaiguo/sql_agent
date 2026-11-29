"""Agent 上下文构建器

负责加载 Few-Shot 示例、构建 System Prompt 与组装对话消息列表。
"""

import json
import os
from typing import Optional

from loguru import logger

from agent.prompts import TEXT_TO_SQL_SYSTEM_PROMPT


class ContextBuilder:
    """Prompt 与多轮对话上下文构建器"""

    def __init__(
        self,
        base_system_prompt: str = TEXT_TO_SQL_SYSTEM_PROMPT,
        few_shot_path: Optional[str] = None,
    ) -> None:
        self.base_system_prompt = base_system_prompt
        if few_shot_path is None:
            current_dir = os.path.dirname(os.path.abspath(__file__))
            few_shot_path = os.path.join(current_dir, "../data/few_shot_examples.json")
        self.few_shot_path = few_shot_path
        self.few_shot_examples = self._load_few_shot_examples()

    def _load_few_shot_examples(self) -> list[dict]:
        """加载 Few-shot 示例"""
        try:
            if os.path.exists(self.few_shot_path):
                with open(self.few_shot_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            logger.warning(f"Few-shot 示例文件不存在: {self.few_shot_path}")
        except Exception as e:
            logger.warning(f"加载 Few-shot 示例失败: {e}")
        return []

    def construct_system_prompt(self) -> str:
        """构建动态 System Prompt（含 Few-shot 示例）"""
        prompt = self.base_system_prompt

        if self.few_shot_examples:
            examples_text = (
                "\n\n参考示例 (Few-shot Examples):\n"
                "<reference_sql_examples note=\"仅参考 SQL 关联与聚合写法，实际查询前仍须先调用 get_schema_tool 确认表结构\">\n"
            )
            for ex in self.few_shot_examples[:2]:
                examples_text += (
                    f"Q: {ex['question']}\n"
                    f"<thought>{ex['thought']}</thought>\n"
                    f"参考SQL: {ex['sql']}\n\n"
                )
            examples_text += "</reference_sql_examples>\n"
            prompt += examples_text

        return prompt

    def build_messages(
        self,
        user_query: str,
        history: Optional[list[dict]] = None,
    ) -> list[dict]:
        """组装发往 LLM 的初始 messages 列表。"""
        if history:
            return history + [{"role": "user", "content": user_query}]

        system_prompt = self.construct_system_prompt()
        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_query},
        ]
